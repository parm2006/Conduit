param(
    [Parameter(Mandatory = $true)]
    [string]$NotesFile,
    [string]$Title,
    [string]$Branch = "main",
    [string]$Remote = "origin",
    [string[]]$AdditionalPushBranches = @(),
    [string]$PythonPath,
    [string]$MakensisPath,
    [string]$SigningToolPath,
    [string[]]$SigningArguments = @(),
    [switch]$Prerelease,
    [switch]$Draft,
    [switch]$SkipBuild,
    [switch]$SkipPush,
    [switch]$DryRun,
    [switch]$AllowUnverifiedBootloader
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $PythonPath) {
    $PythonPath = Join-Path $RepoRoot "venv\Scripts\python.exe"
}
$GitSafeDirectory = $RepoRoot -replace "\\", "/"

function Invoke-NativeQuietCheck {
    param(
        [string]$FilePath,
        [string[]]$ArgumentList
    )

    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $FilePath @ArgumentList 2>&1 | Out-Null
        return $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
}

# Validate release notes path and contents
if (-not (Test-Path -LiteralPath $NotesFile -PathType Leaf)) {
    throw "Release notes file was not found: $NotesFile"
}
$ResolvedNotesFile = (Resolve-Path -LiteralPath $NotesFile).Path
if ((Get-Item -LiteralPath $ResolvedNotesFile).Length -eq 0) {
    throw "Release notes file is empty: $ResolvedNotesFile"
}
$NotesText = Get-Content -LiteralPath $ResolvedNotesFile -Raw -Encoding utf8
if ([string]::IsNullOrWhiteSpace($NotesText)) {
    throw "Release notes file contains only whitespace: $ResolvedNotesFile"
}

if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "Conduit virtual-environment Python was not found: $PythonPath"
}

Push-Location $RepoRoot
try {
    $ProductVersion = (& $PythonPath -c (
        "from app.version import PRODUCT_VERSION; print(PRODUCT_VERSION)"
    )).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $ProductVersion) {
        throw "Could not read PRODUCT_VERSION from app.version."
    }
    $ExpectedTag = "v$ProductVersion"

    # Validate Prerelease flag matches version string
    $IsPreviewVersion = $ProductVersion.Contains("-")
    if ($IsPreviewVersion -and -not $Prerelease) {
        throw "Version $ProductVersion is a prerelease; pass -Prerelease explicitly."
    }
    if (-not $IsPreviewVersion -and $Prerelease) {
        throw "Stable version $ProductVersion cannot be published with -Prerelease."
    }
    if (-not $Title) {
        $Title = "Conduit $ProductVersion"
    }

    # Verify clean Git worktree, branch, and exact release tag
    $GitStatus = & git -c "safe.directory=$GitSafeDirectory" `
        status --porcelain --untracked-files=all
    if ($LASTEXITCODE -ne 0) {
        throw "Could not inspect Git worktree status."
    }
    if ($GitStatus) {
        throw "Publishing a release requires a clean Git worktree."
    }

    $CurrentBranch = (& git -c "safe.directory=$GitSafeDirectory" `
        branch --show-current).Trim()
    if ($LASTEXITCODE -ne 0 -or $CurrentBranch -ne $Branch) {
        throw "Current Git branch is '$CurrentBranch'; expected '$Branch'."
    }

    $PointingTags = @(& git -c "safe.directory=$GitSafeDirectory" `
        tag --points-at HEAD)
    if ($LASTEXITCODE -ne 0) {
        throw "Could not inspect tags pointing at HEAD."
    }
    $MatchedTag = @($PointingTags | Where-Object { $_ -eq $ExpectedTag }) | Select-Object -First 1
    if ($MatchedTag -ne $ExpectedTag) {
        throw "HEAD must be tagged exactly $ExpectedTag before publishing."
    }

    $MpCmdRun = Join-Path $env:ProgramFiles "Windows Defender\MpCmdRun.exe"
    if (-not (Test-Path -LiteralPath $MpCmdRun -PathType Leaf)) {
        throw "Windows Defender CLI (MpCmdRun.exe) was not found at $MpCmdRun."
    }

    if (-not $DryRun) {
        if (-not (Get-Command "gh" -ErrorAction SilentlyContinue)) {
            throw "GitHub CLI (gh) was not found on PATH."
        }
        $authExit = Invoke-NativeQuietCheck -FilePath "gh" -ArgumentList @("auth", "status")
        if ($authExit -ne 0) {
            throw "GitHub CLI is not authenticated. Run 'gh auth login' first."
        }
    }

    # Verify PyInstaller bootloader has Control Flow Guard (GuardCF = 0x4000)
    if (-not $AllowUnverifiedBootloader) {
        & $PythonPath -c (
            "import pathlib, sys, pefile, PyInstaller; " +
            "p = pathlib.Path(PyInstaller.__file__).parent / 'bootloader' / 'Windows-64bit-intel' / 'runw.exe'; " +
            "pe = pefile.PE(str(p)); " +
            "sys.exit(0 if (p.is_file() and (pe.OPTIONAL_HEADER.DllCharacteristics & 0x4000)) else 1)"
        )
        if ($LASTEXITCODE -ne 0) {
            throw "PyInstaller bootloader runw.exe is missing Control Flow Guard (0x4000). Use the custom MSVC bootloader or pass -AllowUnverifiedBootloader explicitly."
        }
    }

    $BuildDir = Join-Path $RepoRoot "build"
    $DistDir = Join-Path $RepoRoot "dist"
    $ConduitBundleDir = Join-Path $DistDir "Conduit-v$ProductVersion"
    $Executable = Join-Path $ConduitBundleDir "Conduit.exe"
    $Launcher = Join-Path $DistDir "ConduitLauncher.exe"
    $BrowserHost = Join-Path $DistDir "ConduitBrowserHost.exe"
    $Installer = Join-Path $DistDir "Conduit-v$ProductVersion-Setup.exe"
    $WebInstaller = Join-Path $DistDir "ConduitSetup.exe"
    $WebInstallerPin = Join-Path $RepoRoot "installer\web\ConduitSetup.exe.sha256"
    $ReleaseManifest = Join-Path $BuildDir "RELEASE_MANIFEST.txt"
    $ChecksumsFile = Join-Path $DistDir "SHA256SUMS.txt"
    $StreamerDll = Join-Path $RepoRoot "app\bin\conduit_streamer.dll"

    # Build release binaries via build_release.ps1
    if (-not $SkipBuild) {
        $BuildParams = @{
            PythonPath = $PythonPath
        }
        if ($MakensisPath) {
            $BuildParams["MakensisPath"] = $MakensisPath
        }
        if ($SigningToolPath) {
            $BuildParams["SigningToolPath"] = $SigningToolPath
        }
        if ($SigningArguments -and $SigningArguments.Count -gt 0) {
            $BuildParams["SigningArguments"] = $SigningArguments
        }
        & (Join-Path $RepoRoot "scripts\build_release.ps1") @BuildParams
    }

    # Verify native browser host has Control Flow Guard (GuardCF = 0x4000)
    if (-not (Test-Path -LiteralPath $BrowserHost -PathType Leaf)) {
        throw "Required browser host binary is missing: $BrowserHost"
    }
    & $PythonPath -c (
        "import sys, pefile; " +
        "pe = pefile.PE(sys.argv[1]); " +
        "sys.exit(0 if (pe.OPTIONAL_HEADER.DllCharacteristics & 0x4000) else 1)"
    ) $BrowserHost
    if ($LASTEXITCODE -ne 0) {
        throw "ConduitBrowserHost.exe is missing Control Flow Guard (0x4000)."
    }

    # Run mandatory Windows Defender CLI scans on all binaries
    $BinariesToScan = @(
        $Executable,
        $Launcher,
        $BrowserHost,
        $Installer,
        $WebInstaller,
        $StreamerDll
    )
    foreach ($BinaryPath in $BinariesToScan) {
        if (-not (Test-Path -LiteralPath $BinaryPath -PathType Leaf)) {
            throw "Required binary for Windows Defender scan is missing: $BinaryPath"
        }
        $ResolvedBinary = (Resolve-Path -LiteralPath $BinaryPath).Path
        Write-Host "Scanning with MpCmdRun.exe: $ResolvedBinary"
        & $MpCmdRun -Scan -ScanType 3 -File $ResolvedBinary
        if ($LASTEXITCODE -ne 0) {
            throw "Windows Defender scan failed for $ResolvedBinary with exit code $LASTEXITCODE."
        }
    }
    if (-not (Test-Path -LiteralPath $ConduitBundleDir -PathType Container)) {
        throw "Required runtime bundle directory for Windows Defender scan is missing: $ConduitBundleDir"
    }
    $ResolvedBundleDir = (Resolve-Path -LiteralPath $ConduitBundleDir).Path
    Write-Host "Scanning runtime bundle recursively with MpCmdRun.exe: $ResolvedBundleDir"
    & $MpCmdRun -Scan -ScanType 3 -File $ResolvedBundleDir
    if ($LASTEXITCODE -ne 0) {
        throw "Windows Defender scan failed for $ResolvedBundleDir with exit code $LASTEXITCODE."
    }

    # Validate RELEASE_MANIFEST.txt
    if (-not (Test-Path -LiteralPath $ReleaseManifest -PathType Leaf)) {
        throw "Release manifest was not found: $ReleaseManifest"
    }
    $ManifestLines = @(Get-Content -LiteralPath $ReleaseManifest -Encoding utf8)
    foreach ($RequiredLine in @(
        "Version: $ProductVersion",
        "Build kind: release",
        "Observed tag: $ExpectedTag"
    )) {
        if ($ManifestLines -notcontains $RequiredLine) {
            throw "RELEASE_MANIFEST.txt is missing required line '$RequiredLine'."
        }
    }

    # Cross-verify SHA256SUMS.txt against actual files on disk
    if (-not (Test-Path -LiteralPath $ChecksumsFile -PathType Leaf)) {
        throw "Checksums manifest was not found: $ChecksumsFile"
    }
    $ChecksumLines = @(
        Get-Content -LiteralPath $ChecksumsFile -Encoding utf8 |
            Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
    )
    if ($ChecksumLines.Count -eq 0) {
        throw "SHA256SUMS.txt is empty."
    }
    $VerifiedHashes = @{}
    foreach ($Line in $ChecksumLines) {
        if ($Line -notmatch '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
            throw "Malformed line in SHA256SUMS.txt: $Line"
        }
        $ExpectedHash = $Matches[1].ToLowerInvariant()
        $FileName = $Matches[2].Trim()
        $TargetFile = Join-Path $DistDir $FileName
        if (-not (Test-Path -LiteralPath $TargetFile -PathType Leaf)) {
            throw "SHA256SUMS.txt references missing file: $FileName"
        }
        $ActualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $TargetFile).Hash.ToLowerInvariant()
        if ($ActualHash -ne $ExpectedHash) {
            throw "SHA-256 mismatch for ${FileName}: expected $ExpectedHash, got $ActualHash"
        }
        $VerifiedHashes[$FileName] = $ActualHash
    }
    $MandatoryInstallerName = "Conduit-v$ProductVersion-Setup.exe"
    if (-not $VerifiedHashes.ContainsKey($MandatoryInstallerName)) {
        throw "SHA256SUMS.txt does not list mandatory asset: $MandatoryInstallerName"
    }

    # Every release ships the same pinned web installer (stable SmartScreen reputation)
    $PinnedWebInstallerHash = ((Get-Content -LiteralPath $WebInstallerPin -TotalCount 1) -split '\s+')[0].ToLowerInvariant()
    if ($VerifiedHashes["ConduitSetup.exe"] -ne $PinnedWebInstallerHash) {
        throw "dist\ConduitSetup.exe is missing from SHA256SUMS.txt or does not match installer\web\ConduitSetup.exe.sha256."
    }

    # Assemble and verify release assets
    $Assets = @(
        $WebInstaller,
        $Installer,
        $ChecksumsFile
    )
    foreach ($Asset in $Assets) {
        if (-not (Test-Path -LiteralPath $Asset -PathType Leaf) -or (Get-Item -LiteralPath $Asset).Length -eq 0) {
            throw "Release asset is missing or empty: $Asset"
        }
    }

    $PushBranches = @($Branch)
    foreach ($ExtraBranch in $AdditionalPushBranches) {
        if ($ExtraBranch -and ($PushBranches -notcontains $ExtraBranch)) {
            $PushBranches += $ExtraBranch
        }
    }
    $GitPushArgs = @("push", $Remote) + $PushBranches + @($ExpectedTag)

    $GhCreateArgs = @(
        "release", "create", $ExpectedTag,
        "--title", $Title,
        "--notes-file", $ResolvedNotesFile
    )
    if ($Prerelease) {
        $GhCreateArgs += "--prerelease"
    }
    elseif (-not $Draft) {
        $GhCreateArgs += "--latest"
    }
    if ($Draft) {
        $GhCreateArgs += "--draft"
    }
    $GhCreateArgs += $Assets

    if ($DryRun) {
        Write-Host ""
        Write-Host "=== DryRun summary (no remote changes made) ==="
        Write-Host "Tag: $ExpectedTag"
        Write-Host "Title: $Title"
        Write-Host "Prerelease: $([bool]$Prerelease)"
        Write-Host "Draft: $([bool]$Draft)"
        Write-Host "NotesFile: $ResolvedNotesFile"
        if (-not $SkipPush) {
            Write-Host "Would run: git $($GitPushArgs -join ' ')"
        }
        Write-Host "Would run: gh $($GhCreateArgs -join ' ')"
        return
    }

    # Push branch(es) and release tag to remote git repository
    if (-not $SkipPush) {
        $LocalTagSha = (& git -c "safe.directory=$GitSafeDirectory" `
            rev-parse "refs/tags/$ExpectedTag").Trim()
        if ($LASTEXITCODE -ne 0 -or -not $LocalTagSha) {
            throw "Could not resolve local tag object SHA for $ExpectedTag."
        }
        $RemoteTagLines = @(& git -c "safe.directory=$GitSafeDirectory" `
            ls-remote --tags $Remote "refs/tags/$ExpectedTag")
        if ($LASTEXITCODE -ne 0) {
            throw "Could not query remote tag state on $Remote."
        }
        foreach ($RemoteLine in $RemoteTagLines) {
            if ($RemoteLine -match '^([0-9a-fA-F]{40})\s+refs/tags/') {
                $RemoteTagSha = $Matches[1].ToLowerInvariant()
                if ($RemoteTagSha -ne $LocalTagSha.ToLowerInvariant()) {
                    throw "Remote tag $ExpectedTag on $Remote points to $RemoteTagSha (expected $LocalTagSha)."
                }
            }
        }
        & git -c "safe.directory=$GitSafeDirectory" @GitPushArgs
        if ($LASTEXITCODE -ne 0) {
            throw "git push failed with exit code $LASTEXITCODE."
        }
    }

    # Publish GitHub release via gh CLI
    $existingExit = Invoke-NativeQuietCheck -FilePath "gh" -ArgumentList @("release", "view", $ExpectedTag)
    if ($existingExit -eq 0) {
        throw "GitHub release $ExpectedTag already exists."
    }

    & gh @GhCreateArgs
    if ($LASTEXITCODE -ne 0) {
        throw "gh release create failed with exit code $LASTEXITCODE."
    }

    & gh release view $ExpectedTag --json tagName,name,isPrerelease,isDraft,url,assets
    if ($LASTEXITCODE -ne 0) {
        throw "Could not verify published GitHub release $ExpectedTag."
    }
}
finally {
    Pop-Location
}
