param(
    [string]$MakensisPath,
    [string]$PythonPath,
    [string]$SigningToolPath,
    [string[]]$SigningArguments = @(),
    [switch]$DevelopmentBuild
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DefaultPythonPath = Join-Path $RepoRoot "venv\Scripts\python.exe"
if (-not $PythonPath) {
    $PythonPath = $DefaultPythonPath
}
$InstallerScript = Join-Path $RepoRoot "installer\Conduit.nsi"
$GitSafeDirectory = $RepoRoot -replace "\\", "/"

function Invoke-Checked {
    param(
        [string]$Description,
        [string]$FilePath,
        [string[]]$ArgumentList
    )

    & $FilePath @ArgumentList
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed with exit code $LASTEXITCODE."
    }
}

function Resolve-Makensis {
    if ($MakensisPath) {
        if (-not (Test-Path -LiteralPath $MakensisPath -PathType Leaf)) {
            throw "The supplied MakensisPath does not exist."
        }
        return (Resolve-Path -LiteralPath $MakensisPath).Path
    }

    $command = Get-Command "makensis.exe" -ErrorAction SilentlyContinue
    if ($command) {
        return $command.Source
    }

    $candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "NSIS\makensis.exe"),
        (Join-Path $env:ProgramFiles "NSIS\makensis.exe")
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }

    throw (
        "makensis.exe was not found. Install official NSIS first or pass " +
        "-MakensisPath. This script does not download build tools."
    )
}

if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "Conduit virtual-environment Python was not found."
}
Push-Location $RepoRoot
try {
    $ProductVersion = (& $PythonPath -c (
        "from app.version import PRODUCT_VERSION; print(PRODUCT_VERSION)"
    )).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $ProductVersion) {
        throw "Could not read the canonical Conduit product version."
    }
    $ExpectedTag = "v$ProductVersion"
    $BuildDirectory = Join-Path $RepoRoot "build"
    $DistDirectory = Join-Path $RepoRoot "dist"
    $ConduitBundleDir = Join-Path $DistDirectory "Conduit-v$ProductVersion"
    $ConduitInternalDir = Join-Path $ConduitBundleDir "_internal"
    $ConduitExecutable = Join-Path $ConduitBundleDir "Conduit.exe"
    $RuntimeInstallInclude = Join-Path $BuildDirectory "conduit-runtime-install.nsh"
    $RuntimeUninstallInclude = Join-Path $BuildDirectory "conduit-runtime-uninstall.nsh"
    $LauncherExecutable = Join-Path $DistDirectory "ConduitLauncher.exe"
    $BrowserHostExecutable = Join-Path $DistDirectory "ConduitBrowserHost.exe"
    $InstallerExecutable = Join-Path $DistDirectory "Conduit-v$ProductVersion-Setup.exe"
    $ReleaseManifest = Join-Path $BuildDirectory "RELEASE_MANIFEST.txt"
    $BuildCommitFile = Join-Path $BuildDirectory "BUILD_COMMIT.txt"
    $Checksums = Join-Path $DistDirectory "SHA256SUMS.txt"
    # The web installer is built once and pinned so its SmartScreen reputation carries across releases.
    $WebInstallerSource = Join-Path $RepoRoot "installer\web\ConduitSetup.exe"
    $WebInstallerPin = Join-Path $RepoRoot "installer\web\ConduitSetup.exe.sha256"
    $WebInstallerExecutable = Join-Path $DistDirectory "ConduitSetup.exe"

    # git status --porcelain
    $GitStatus = & git -c "safe.directory=$GitSafeDirectory" `
        status --porcelain --untracked-files=all
    if ($LASTEXITCODE -ne 0) {
        throw "Could not inspect the Git worktree."
    }
    if (-not $DevelopmentBuild -and $GitStatus) {
        throw "Release builds require a clean Git worktree."
    }
    $CurrentCommit = (& git -c "safe.directory=$GitSafeDirectory" `
        rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $CurrentCommit) {
        throw "Could not identify the release commit."
    }
    # git tag --points-at HEAD
    $PointingTags = @(& git -c "safe.directory=$GitSafeDirectory" `
        tag --points-at HEAD)
    if ($LASTEXITCODE -ne 0) {
        throw "Could not inspect the release tag."
    }
    $CurrentTag = @(
        $PointingTags | Where-Object { $_ -eq $ExpectedTag }
    ) | Select-Object -First 1
    if (-not $DevelopmentBuild -and $CurrentTag -ne $ExpectedTag) {
        throw "Release HEAD must be tagged exactly $ExpectedTag."
    }
    if ($DevelopmentBuild) {
        Write-Warning "Development build: clean-worktree and exact-tag gates are disabled."
    }

    $ResolvedMakensis = Resolve-Makensis
    $NsisLicense = Join-Path (Split-Path $ResolvedMakensis -Parent) "COPYING"
    if (-not (Test-Path -LiteralPath $NsisLicense -PathType Leaf)) {
        throw "The installed NSIS COPYING file was not found."
    }
    if (-not (Test-Path -LiteralPath $BuildDirectory -PathType Container)) {
        New-Item -ItemType Directory -Path $BuildDirectory | Out-Null
    }
    if (-not (Test-Path -LiteralPath $DistDirectory -PathType Container)) {
        New-Item -ItemType Directory -Path $DistDirectory | Out-Null
    }

    # remove stale release outputs
    if (Test-Path -LiteralPath $ConduitExecutable) {
        Remove-Item -LiteralPath $ConduitExecutable -Force
    }
    if (Test-Path -LiteralPath $ConduitBundleDir) {
        Remove-Item -LiteralPath $ConduitBundleDir -Recurse -Force
    }
    if (Test-Path -LiteralPath $InstallerExecutable) {
        Remove-Item -LiteralPath $InstallerExecutable -Force
    }
    foreach ($Output in @(
        $LauncherExecutable,
        $BrowserHostExecutable,
        $WebInstallerExecutable,
        $ReleaseManifest,
        $BuildCommitFile,
        $Checksums,
        $RuntimeInstallInclude,
        $RuntimeUninstallInclude,
        (Join-Path $DistDirectory "THIRD_PARTY_NOTICES.txt"),
        (Join-Path $DistDirectory "RELEASE_MANIFEST.txt")
    )) {
        if (Test-Path -LiteralPath $Output) {
            Remove-Item -LiteralPath $Output -Force
        }
    }
    foreach ($Pattern in @("Conduit-v*", "Conduit-v*-source.zip", "ConduitBrowserHandoff-v*.zip")) {
        Get-ChildItem -LiteralPath $DistDirectory -Filter $Pattern -ErrorAction SilentlyContinue |
            Remove-Item -Recurse -Force
    }

    # generate app icon
    Invoke-Checked -Description "Application icon generation" -FilePath $PythonPath -ArgumentList @(
        "scripts\generate_app_icon.py"
    )

    # compileall
    Invoke-Checked -Description "Python compilation" -FilePath $PythonPath -ArgumentList @(
        "-m", "compileall", "-q", "app", "tests", "run.py"
    )

    # unittest
    Invoke-Checked -Description "Automated test suite" -FilePath $PythonPath -ArgumentList @(
        "-m", "unittest", "discover", "-s", "tests", "-q"
    )

    # git diff --check
    Invoke-Checked -Description "Git whitespace check" -FilePath "git" -ArgumentList @(
        "-c", "safe.directory=$GitSafeDirectory", "diff", "--check"
    )

    # generate_third_party_notices.py
    Invoke-Checked -Description "Third-party notice generation" -FilePath $PythonPath -ArgumentList @(
        "scripts\generate_third_party_notices.py",
        "--output",
        "build\THIRD_PARTY_NOTICES.txt",
        "--nsis-license",
        $NsisLicense
    )
    $notices = Join-Path $RepoRoot "build\THIRD_PARTY_NOTICES.txt"
    if (
        -not (Test-Path -LiteralPath $notices -PathType Leaf) -or
        (Get-Item -LiteralPath $notices).Length -eq 0
    ) {
        throw "Third-party notices were not generated."
    }

    # Embed short 7-character Git commit SHA for Settings display.
    $ShortCommit = $CurrentCommit.Substring(0, 7).ToLowerInvariant()
    [System.IO.File]::WriteAllText($BuildCommitFile, $ShortCommit, (New-Object System.Text.UTF8Encoding($false)))

    # PyInstaller
    Invoke-Checked -Description "Conduit executable build" -FilePath $PythonPath -ArgumentList @(
        "-m", "PyInstaller", "--clean", "--noconfirm", "Conduit.spec"
    )
    if (-not (Test-Path -LiteralPath $ConduitExecutable -PathType Leaf)) {
        throw "Conduit.exe was not produced."
    }
    if (-not (Test-Path -LiteralPath $ConduitInternalDir -PathType Container)) {
        throw "Conduit _internal runtime directory was not produced."
    }
    # Verify frozen bundle
    Invoke-Checked -Description "Frozen bundle module audit" -FilePath $PythonPath -ArgumentList @(
        "scripts\verify_frozen_bundle.py",
        "--pyz-toc",
        (Join-Path $BuildDirectory "Conduit\PYZ-00.toc"),
        "--internal-dir",
        $ConduitInternalDir
    )
    Invoke-Checked -Description "Runtime NSIS manifest generation" -FilePath $PythonPath -ArgumentList @(
        "scripts\generate_runtime_nsis.py",
        "--internal-dir",
        $ConduitInternalDir,
        "--install-out",
        $RuntimeInstallInclude,
        "--uninstall-out",
        $RuntimeUninstallInclude
    )
    foreach ($IncludeFile in @($RuntimeInstallInclude, $RuntimeUninstallInclude)) {
        if (
            -not (Test-Path -LiteralPath $IncludeFile -PathType Leaf) -or
            (Get-Item -LiteralPath $IncludeFile).Length -eq 0
        ) {
            throw "Generated NSIS runtime include was not produced: $IncludeFile"
        }
    }

    # --conduit-firewall-helper
    $smoke = Start-Process `
        -FilePath $ConduitExecutable `
        -ArgumentList @(
            "--conduit-firewall-helper",
            "inspect",
            "--base-port",
            "28903"
        ) `
        -WindowStyle Hidden `
        -Wait `
        -PassThru
    if ($smoke.ExitCode -notin @(0, 3, 4)) {
        throw "Packaged helper exit code $($smoke.ExitCode) is invalid."
    }

    # Frozen runtime self-test
    $SelfTestResult = Join-Path $BuildDirectory "conduit-self-test.txt"
    Remove-Item -LiteralPath $SelfTestResult -Force -ErrorAction SilentlyContinue
    $selfTest = Start-Process `
        -FilePath $ConduitExecutable `
        -ArgumentList @(
            "--conduit-self-test",
            "--result-file",
            $SelfTestResult
        ) `
        -WindowStyle Hidden `
        -Wait `
        -PassThru
    $selfTestText = if (Test-Path -LiteralPath $SelfTestResult -PathType Leaf) {
        Get-Content -LiteralPath $SelfTestResult -Raw -Encoding utf8
    } else {
        ""
    }
    if ($selfTest.ExitCode -ne 0 -or $selfTestText -notmatch "CONDUIT_SELF_TEST_OK") {
        throw "Packaged runtime self-test failed (exit code $($selfTest.ExitCode)): $selfTestText"
    }

    if ($SigningToolPath) {
        if (-not (Test-Path -LiteralPath $SigningToolPath -PathType Leaf)) {
            throw "The supplied SigningToolPath does not exist."
        }
        Invoke-Checked -Description "Conduit executable signing" -FilePath $SigningToolPath -ArgumentList (
            @($SigningArguments) + @($ConduitExecutable)
        )
    }

    # Build native browser handoff host
    & (Join-Path $PSScriptRoot "build_browser_host.ps1") `
        -OutputPath $BrowserHostExecutable `
        -PythonPath $PythonPath `
        -SkipDefenderScan
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $BrowserHostExecutable -PathType Leaf)) {
        throw "ConduitBrowserHost.exe build failed."
    }
    $SmokePipe = "\\.\pipe\ConduitBrowserHandoffTest-smoke-" + [guid]::NewGuid().ToString("N")
    Invoke-Checked -Description "Browser host smoke test" -FilePath $PythonPath -ArgumentList @(
        "-c",
        "import io, json, struct, subprocess, sys; " +
        "from app.browser_handoff.native_host import read_message; " +
        "p = json.dumps({'type':'browser_handoff_hello','browser_instance_id':'smoke'}, separators=(',',':')).encode('utf-8'); " +
        "r = subprocess.run([sys.argv[1], '--conduit-pipe', sys.argv[2]], input=struct.pack('<I', len(p))+p, capture_output=True, timeout=5); " +
        "assert r.returncode == 0, f'rc={r.returncode} err={r.stderr!r}'; " +
        "msg = read_message(io.BytesIO(r.stdout)); " +
        "assert msg == {'type':'browser_handoff_error','reason':'bridge_disconnected'}, msg",
        $BrowserHostExecutable,
        $SmokePipe
    )
    if ($SigningToolPath) {
        Invoke-Checked -Description "Conduit browser host signing" -FilePath $SigningToolPath -ArgumentList (
            @($SigningArguments) + @($BrowserHostExecutable)
        )
    }

    # Stage browser handoff extension
    & (Join-Path $PSScriptRoot "build_browser_extension.ps1") -SkipZip
    if ($LASTEXITCODE -ne 0) {
        throw "Browser handoff extension staging failed."
    }
    $StagedHostManifest = Join-Path $BuildDirectory "browser-handoff\com.conduit.browser_handoff.json"
    $StagedExtManifest = Join-Path $BuildDirectory "browser-handoff-extension\manifest.json"
    if (-not (Test-Path -LiteralPath $StagedHostManifest -PathType Leaf)) {
        throw "Staged browser native host manifest was not created: $StagedHostManifest"
    }
    if (-not (Test-Path -LiteralPath $StagedExtManifest -PathType Leaf)) {
        throw "Staged browser extension manifest was not created: $StagedExtManifest"
    }

    # Build the searchable, non-elevated entry point before installer assembly.
    Invoke-Checked -Description "Conduit launcher build" -FilePath $ResolvedMakensis -ArgumentList @(
        "/V3", "installer\ConduitLauncher.nsi"
    )
    if ($SigningToolPath) {
        Invoke-Checked -Description "Conduit launcher signing" -FilePath $SigningToolPath -ArgumentList (
            @($SigningArguments) + @($LauncherExecutable)
        )
    }

    # makensis
    Invoke-Checked -Description "NSIS installer build" -FilePath $ResolvedMakensis -ArgumentList @(
        "/V3", "/DCONDUIT_RELEASE_BUILD=1", $InstallerScript
    )
    if (-not (Test-Path -LiteralPath $InstallerExecutable -PathType Leaf)) {
        throw "The Conduit installer was not produced."
    }

    if ($SigningToolPath) {
        Invoke-Checked -Description "Conduit installer signing" -FilePath $SigningToolPath -ArgumentList (
            @($SigningArguments) + @($InstallerExecutable)
        )
    }

    # Copy the pinned web installer. It is never rebuilt or signed here.
    $PinnedWebInstallerHash = ((Get-Content -LiteralPath $WebInstallerPin -TotalCount 1) -split '\s+')[0].ToLowerInvariant()
    $ActualWebInstallerHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $WebInstallerSource).Hash.ToLowerInvariant()
    if ($PinnedWebInstallerHash -notmatch '^[0-9a-f]{64}$' -or $ActualWebInstallerHash -ne $PinnedWebInstallerHash) {
        throw "installer\web\ConduitSetup.exe does not match its pinned SHA-256."
    }
    Copy-Item -LiteralPath $WebInstallerSource -Destination $WebInstallerExecutable -Force

    $pyInstallerVersion = & $PythonPath -m PyInstaller "--version"
    $nsisVersion = & $ResolvedMakensis "/VERSION"
    $pythonVersion = & $PythonPath --version
    $dependencies = & $PythonPath -m pip freeze --all
    if ($LASTEXITCODE -ne 0) {
        throw "Could not record the release dependency graph."
    }
    $buildKind = if ($DevelopmentBuild) { "development" } else { "release" }
    @(
        "Conduit release manifest",
        "Version: $ProductVersion",
        "Build kind: $buildKind",
        "Git commit: $CurrentCommit",
        "Expected tag: $ExpectedTag",
        "Observed tag: $CurrentTag",
        "Python: $pythonVersion",
        "PyInstaller: $pyInstallerVersion",
        "NSIS: $nsisVersion",
        "",
        "Installed Python distributions:",
        $dependencies
    ) | Set-Content -LiteralPath $ReleaseManifest -Encoding utf8

    $HashedArtifacts = @(
        $InstallerExecutable,
        $WebInstallerExecutable
    )
    $HashLines = foreach ($Artifact in $HashedArtifacts) {
        $Hash = Get-FileHash -Algorithm SHA256 -LiteralPath $Artifact
        "$($Hash.Hash.ToLowerInvariant())  $([IO.Path]::GetFileName($Artifact))"
    }
    $HashLines | Set-Content -LiteralPath $Checksums -Encoding ascii

    Write-Host "PyInstaller: $pyInstallerVersion"
    Write-Host "NSIS: $nsisVersion"
    Write-Host "Commit: $CurrentCommit"
    Write-Host "Executable: $ConduitExecutable"
    Write-Host "BrowserHost: $BrowserHostExecutable"
    Write-Host "Installer: $InstallerExecutable"
    Write-Host "Web installer: $WebInstallerExecutable"
    Write-Host "Manifest: $ReleaseManifest"
    Write-Host "Checksums: $Checksums"
}
finally {
    Pop-Location
}
