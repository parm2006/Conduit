param(
    [string]$OutputPath,
    [string]$PythonPath,
    [switch]$SkipDefenderScan
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $PythonPath) {
    $PythonPath = Join-Path $RepoRoot "venv\Scripts\python.exe"
}
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "Conduit virtual-environment Python was not found: $PythonPath"
}

if (-not $OutputPath) {
    $OutputPath = Join-Path $RepoRoot "dist\ConduitBrowserHost.exe"
}
elseif (-not [System.IO.Path]::IsPathRooted($OutputPath)) {
    $OutputPath = [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $OutputPath))
}

$NativeSrc = Join-Path $RepoRoot "native\conduit_browser_host"
$MainCpp = Join-Path $NativeSrc "main.cpp"
if (-not (Test-Path -LiteralPath $MainCpp -PathType Leaf)) {
    throw "Native browser host source file was not found: $MainCpp"
}

$VersionInfo = (& $PythonPath -c (
    "from app.version import PRODUCT_VERSION, FILE_VERSION, FILE_VERSION_STRING; " +
    "print(PRODUCT_VERSION); " +
    "print(','.join(str(x) for x in FILE_VERSION)); " +
    "print(FILE_VERSION_STRING)"
))
if ($LASTEXITCODE -ne 0 -or @($VersionInfo).Count -lt 3) {
    throw "Could not read Conduit version metadata from app.version."
}
$ProductVersion = ([string]$VersionInfo[0]).Trim()
$FileVersionComma = ([string]$VersionInfo[1]).Trim()
$FileVersionString = ([string]$VersionInfo[2]).Trim()

function Resolve-Vcvars64 {
    $candidates = @(
        "C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat",
        "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat",
        "C:\Program Files\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars64.bat",
        "C:\Program Files\Microsoft Visual Studio\2022\Enterprise\VC\Auxiliary\Build\vcvars64.bat",
        "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat",
        "C:\Program Files (x86)\Microsoft Visual Studio\2019\Community\VC\Auxiliary\Build\vcvars64.bat",
        "C:\Program Files (x86)\Microsoft Visual Studio\2019\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return $candidate
        }
    }

    $vswhereCandidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"),
        (Join-Path $env:ProgramFiles "Microsoft Visual Studio\Installer\vswhere.exe")
    )
    foreach ($vswhere in $vswhereCandidates) {
        if ($vswhere -and (Test-Path -LiteralPath $vswhere -PathType Leaf)) {
            $installPath = (& $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath).Trim()
            if ($LASTEXITCODE -eq 0 -and $installPath) {
                $vcvars = Join-Path $installPath "VC\Auxiliary\Build\vcvars64.bat"
                if (Test-Path -LiteralPath $vcvars -PathType Leaf) {
                    return $vcvars
                }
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

$WorkDir = Join-Path $RepoRoot ("build\browser-host-native-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $WorkDir -Force | Out-Null

$RcFile = Join-Path $WorkDir "version.rc"
$ResFile = Join-Path $WorkDir "version.res"
$BuildBat = Join-Path $WorkDir "build.bat"
$PdbIgnored = $OutputPath -replace '\.exe$', '.pdb'

try {
    $RcContent = @"
#include <winver.h>

VS_VERSION_INFO VERSIONINFO
 FILEVERSION $FileVersionComma
 PRODUCTVERSION $FileVersionComma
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
            VALUE "FileDescription", "Conduit browser handoff native host"
            VALUE "FileVersion", "$FileVersionString"
            VALUE "InternalName", "ConduitBrowserHost"
            VALUE "LegalCopyright", "Conduit contributors; GPL-3.0-only"
            VALUE "OriginalFilename", "ConduitBrowserHost.exe"
            VALUE "ProductName", "Conduit"
            VALUE "ProductVersion", "$ProductVersion"
        END
    END
    BLOCK "VarFileInfo"
    BEGIN
        VALUE "Translation", 0x0409, 1200
    END
END
"@
    Set-Content -LiteralPath $RcFile -Value $RcContent -Encoding ASCII

    $BatContent = @"
@echo off
call "$Vcvars" >nul
if errorlevel 1 exit /b %errorlevel%
rc.exe /nologo /fo "$ResFile" "$RcFile"
if errorlevel 1 exit /b %errorlevel%
cl.exe /nologo /O2 /Oi /MT /GS /guard:cf /std:c++17 /EHsc /W4 /DWIN32_LEAN_AND_MEAN /DUNICODE /D_UNICODE /I"$NativeSrc" /Fo"$WorkDir\\" "$MainCpp" "$ResFile" /Fe"$OutputPath" /link /SUBSYSTEM:CONSOLE /GUARD:CF /DYNAMICBASE /HIGHENTROPYVA /NXCOMPAT /OPT:REF /OPT:ICF kernel32.lib
if errorlevel 1 exit /b %errorlevel%
"@
    Set-Content -LiteralPath $BuildBat -Value $BatContent -Encoding ASCII

    Write-Host "Using MSVC environment from: $Vcvars"
    Write-Host "Compiling ConduitBrowserHost.exe..."
    & cmd.exe /c "`"$BuildBat`""
    if ($LASTEXITCODE -ne 0) {
        throw "ConduitBrowserHost.exe compilation failed with exit code $LASTEXITCODE."
    }
    if (-not (Test-Path -LiteralPath $OutputPath -PathType Leaf)) {
        throw "ConduitBrowserHost.exe was not produced at $OutputPath."
    }

    & $PythonPath -c (
        "import sys, pefile; " +
        "pe = pefile.PE(sys.argv[1]); " +
        "sys.exit(0 if (pe.OPTIONAL_HEADER.DllCharacteristics & 0x4000) else 1)"
    ) $OutputPath
    if ($LASTEXITCODE -ne 0) {
        throw "ConduitBrowserHost.exe is missing Control Flow Guard (0x4000)."
    }

    if (-not $SkipDefenderScan) {
        $MpCmdRun = Join-Path $env:ProgramFiles "Windows Defender\MpCmdRun.exe"
        if (-not (Test-Path -LiteralPath $MpCmdRun -PathType Leaf)) {
            throw "Windows Defender CLI (MpCmdRun.exe) was not found at $MpCmdRun."
        }
        Write-Host "Scanning $OutputPath with Windows Defender..."
        & $MpCmdRun -Scan -ScanType 3 -File $OutputPath
        if ($LASTEXITCODE -ne 0) {
            throw "Windows Defender scan failed for $OutputPath with exit code $LASTEXITCODE."
        }
        Write-Host "Windows Defender scan clean (0 threats)."
    }

    $SizeBytes = (Get-Item -LiteralPath $OutputPath).Length
    Write-Host "Successfully built ConduitBrowserHost.exe ($SizeBytes bytes): $OutputPath"
}
finally {
    if (Test-Path -LiteralPath $WorkDir) {
        Remove-Item -LiteralPath $WorkDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
