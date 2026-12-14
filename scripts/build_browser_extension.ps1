param(
    [string]$OutputDirectory,
    [string]$ManifestOutputPath,
    [switch]$SkipZip
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Source = Join-Path $RepoRoot "extension\ConduitBrowserHandoff"
$BuildRoot = Join-Path $RepoRoot "build"
if (-not $OutputDirectory) {
    $OutputDirectory = Join-Path $BuildRoot "browser-handoff-extension"
}
if (-not $ManifestOutputPath) {
    $ManifestOutputPath = Join-Path $BuildRoot "browser-handoff\com.conduit.browser_handoff.json"
}
$ZipPath = Join-Path $BuildRoot "ConduitBrowserHandoff-dev.zip"
$ShippingFiles = @(
    "manifest.json",
    "background.js",
    "open_window.js",
    "protocol.js",
    "snapshot.js",
    "url_policy.js",
    "popup.html",
    "popup.js"
)
# This allowlist deliberately excludes tests, the diagnostic probe, and
# node_modules; manifest.json is copied directly at the unpacked-folder root.

if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
    throw "The ConduitBrowserHandoff source directory is missing."
}

$ManifestRaw = Get-Content -LiteralPath (Join-Path $Source "manifest.json") -Raw -Encoding utf8
$ManifestObj = $ManifestRaw | ConvertFrom-Json
$KeyBase64 = [string]$ManifestObj.key
if ([string]::IsNullOrWhiteSpace($KeyBase64)) {
    throw "Extension manifest.json is missing a pinned 'key' field."
}
$KeyBytes = [System.Convert]::FromBase64String($KeyBase64)
$Sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    $Digest = $Sha256.ComputeHash($KeyBytes)
}
finally {
    $Sha256.Dispose()
}
$ExtensionIdBuilder = [System.Text.StringBuilder]::new(32)
for ($i = 0; $i -lt 16; $i++) {
    $ByteVal = [int]$Digest[$i]
    [void]$ExtensionIdBuilder.Append([char](97 + ($ByteVal -shr 4)))
    [void]$ExtensionIdBuilder.Append([char](97 + ($ByteVal -band 0x0F)))
}
$ExtensionId = $ExtensionIdBuilder.ToString()
if ($ExtensionId -notmatch '^[a-p]{32}$') {
    throw "Derived extension ID is invalid: $ExtensionId"
}

New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
foreach ($Name in $ShippingFiles) {
    $Input = Join-Path $Source $Name
    if (-not (Test-Path -LiteralPath $Input -PathType Leaf)) {
        throw "Required shipping file is missing: $Name"
    }
    Copy-Item -LiteralPath $Input -Destination (Join-Path $OutputDirectory $Name) -Force
}

$Inventory = @(Get-ChildItem -LiteralPath $OutputDirectory -File | ForEach-Object Name | Sort-Object)
if (Compare-Object -ReferenceObject ($ShippingFiles | Sort-Object) -DifferenceObject $Inventory) {
    throw "The developer extension folder contains stale or missing files. Delete only this folder and rebuild."
}

$ManifestDir = Split-Path -Path $ManifestOutputPath -Parent
if (-not (Test-Path -LiteralPath $ManifestDir -PathType Container)) {
    New-Item -ItemType Directory -Force -Path $ManifestDir | Out-Null
}
$HostManifestJson = @{
    name = "com.conduit.browser_handoff"
    description = "Conduit local browser-handoff host"
    path = "ConduitBrowserHost.exe"
    type = "stdio"
    allowed_origins = @("chrome-extension://$ExtensionId/")
} | ConvertTo-Json -Depth 3
[System.IO.File]::WriteAllText($ManifestOutputPath, $HostManifestJson, [System.Text.UTF8Encoding]::new($false))

if (-not $SkipZip) {
    if (-not (Test-Path -LiteralPath $BuildRoot -PathType Container)) {
        New-Item -ItemType Directory -Path $BuildRoot | Out-Null
    }
    Compress-Archive -Path (Join-Path $OutputDirectory "*") -DestinationPath $ZipPath -Force
    Write-Host "Portable ZIP (not for Load unpacked): $ZipPath"
}

Write-Host "Unpacked folder: $OutputDirectory"
Write-Host "Pinned extension ID: $ExtensionId"
Write-Host "Native host manifest: $ManifestOutputPath"
