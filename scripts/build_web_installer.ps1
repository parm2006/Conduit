param(
    [string]$OutputPath,
    [switch]$SkipDefenderScan
)

# Builds the stable Conduit web installer (ConduitSetup.exe).
# Only rebuild it when its source changes: every rebuilt binary must be
# submitted to Microsoft again. Releases ship the committed, pinned copy in
# installer\web\ (see installer\web\ConduitSetup.exe.sha256).

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $OutputPath) {
    $OutputPath = Join-Path $RepoRoot "build\ConduitSetup.exe"
}
elseif (-not [System.IO.Path]::IsPathRooted($OutputPath)) {
    $OutputPath = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $OutputPath))
}

$NativeSrc = Join-Path $RepoRoot "native\conduit_web_installer"
$MainCpp = Join-Path $NativeSrc "main.cpp"
$Manifest = Join-Path $NativeSrc "ConduitSetup.manifest"
$Icon = Join-Path $RepoRoot "app\assets\app_icon.ico"
foreach ($Required in @($MainCpp, $Manifest, $Icon)) {
    if (-not (Test-Path -LiteralPath $Required -PathType Leaf)) {
        throw "Web installer input was not found: $Required"
    }
}

function Resolve-Vcvars64 {
    $candidates = @(
        "C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat",
        "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat",
        "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return $candidate
        }
    }
    $vswhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
    if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
        $installPath = (& $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath)
        if ($LASTEXITCODE -eq 0 -and $installPath) {
            $vcvars = Join-Path $installPath.Trim() "VC\Auxiliary\Build\vcvars64.bat"
            if (Test-Path -LiteralPath $vcvars -PathType Leaf) {
                return $vcvars
            }
        }
    }
    throw "Visual C++ build environment (vcvars64.bat) was not found."
}

$Vcvars = Resolve-Vcvars64
$OutputDir = Split-Path -Path $OutputPath -Parent
if (-not (Test-Path -LiteralPath $OutputDir -PathType Container)) {
    New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
}
$WorkDir = Join-Path $RepoRoot ("build\web-installer-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $WorkDir -Force | Out-Null
$RcFile = Join-Path $WorkDir "setup.rc"
$ResFile = Join-Path $WorkDir "setup.res"
$BuildBat = Join-Path $WorkDir "build.bat"

try {
    $IconForRc = $Icon -replace '\\', '\\'
    $RcContent = @"
#include <winver.h>

1 ICON "$IconForRc"

VS_VERSION_INFO VERSIONINFO
 FILEVERSION 1,0,0,0
 PRODUCTVERSION 1,0,0,0
 FILEFLAGSMASK VS_FFI_FILEFLAGSMASK
 FILEFLAGS 0x0L
 FILEOS VOS_NT_WINDOWS32
 FILETYPE VFT_APP
 FILESUBTYPE 0x0L
BEGIN
    BLOCK "StringFileInfo"
    BEGIN
        BLOCK "040904B0"
        BEGIN
            VALUE "CompanyName", "Conduit contributors"
            VALUE "FileDescription", "Conduit web installer"
            VALUE "FileVersion", "1.0.0.0"
            VALUE "InternalName", "ConduitSetup"
            VALUE "LegalCopyright", "Conduit contributors; GPL-3.0-only"
            VALUE "OriginalFilename", "ConduitSetup.exe"
            VALUE "ProductName", "Conduit"
            VALUE "ProductVersion", "1.0.0.0"
        END
    END
    BLOCK "VarFileInfo"
    BEGIN
        VALUE "Translation", 0x0409, 1200
    END
END
"@
    Set-Content -LiteralPath $RcFile -Value $RcContent -Encoding ASCII

    # /Brepro keeps the output byte-for-byte reproducible for the same toolchain.
    $BatContent = @"
@echo off
call "$Vcvars" >nul
if errorlevel 1 exit /b %errorlevel%
rc.exe /nologo /fo "$ResFile" "$RcFile"
if errorlevel 1 exit /b %errorlevel%
cl.exe /nologo /O2 /Oi /MT /GS /sdl /guard:cf /Brepro /std:c++17 /EHsc /W4 /WX /permissive- /DUNICODE /D_UNICODE /Fo"$WorkDir\\" "$MainCpp" "$ResFile" /Fe"$OutputPath" /link /Brepro /SUBSYSTEM:WINDOWS /GUARD:CF /DYNAMICBASE /HIGHENTROPYVA /NXCOMPAT /OPT:REF /OPT:ICF /MANIFEST:EMBED /MANIFESTINPUT:"$Manifest" /MANIFESTUAC:"level='asInvoker' uiAccess='false'" winhttp.lib bcrypt.lib comctl32.lib shell32.lib ole32.lib user32.lib kernel32.lib
if errorlevel 1 exit /b %errorlevel%
"@
    Set-Content -LiteralPath $BuildBat -Value $BatContent -Encoding ASCII

    Write-Host "Compiling ConduitSetup.exe with $Vcvars..."
    & cmd.exe /c "`"$BuildBat`""
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $OutputPath -PathType Leaf)) {
        throw "ConduitSetup.exe compilation failed with exit code $LASTEXITCODE."
    }

    if (-not $SkipDefenderScan) {
        $MpCmdRun = Join-Path $env:ProgramFiles "Windows Defender\MpCmdRun.exe"
        & $MpCmdRun -Scan -ScanType 3 -File $OutputPath
        if ($LASTEXITCODE -ne 0) {
            throw "Windows Defender scan failed for $OutputPath with exit code $LASTEXITCODE."
        }
    }

    $Hash = (Get-FileHash -LiteralPath $OutputPath -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Host "Built ConduitSetup.exe ($((Get-Item -LiteralPath $OutputPath).Length) bytes) SHA-256 $Hash"
}
finally {
    if (Test-Path -LiteralPath $WorkDir) {
        Remove-Item -LiteralPath $WorkDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
