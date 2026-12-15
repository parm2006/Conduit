param(
    [ValidatePattern("^[a-p]{32}$")]
    [string]$ExtensionId,
    [ValidateSet("Chrome", "Edge", "All")]
    [string]$Browser = "All",
    [ValidateSet("Register", "Unregister")]
    [string]$Mode = "Register",
    [string]$HostPath
)

$ErrorActionPreference = "Stop"
$HostName = "com.conduit.browser_handoff"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $HostPath) {
    $HostPath = Join-Path $RepoRoot "dist\ConduitBrowserHost.exe"
}
if (-not $ExtensionId) {
    $ManifestSource = Join-Path $RepoRoot "extension\ConduitBrowserHandoff\manifest.json"
    $ManifestObj = Get-Content -LiteralPath $ManifestSource -Raw -Encoding utf8 | ConvertFrom-Json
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
    $Builder = [System.Text.StringBuilder]::new(32)
    for ($i = 0; $i -lt 16; $i++) {
        $b = [int]$Digest[$i]
        [void]$Builder.Append([char](97 + ($b -shr 4)))
        [void]$Builder.Append([char](97 + ($b -band 0x0F)))
    }
    $ExtensionId = $Builder.ToString()
    if ($ExtensionId -notmatch '^[a-p]{32}$') {
        throw "Derived extension ID is invalid: $ExtensionId"
    }
}

$StateDirectory = Join-Path $env:LOCALAPPDATA "Conduit\BrowserHandoff"
$ManifestPath = Join-Path $StateDirectory "$HostName.json"
$Origins = @("chrome-extension://$ExtensionId/")
$Roots = switch ($Browser) {
    "Chrome" { @("HKCU:\Software\Google\Chrome\NativeMessagingHosts") }
    "Edge" { @("HKCU:\Software\Microsoft\Edge\NativeMessagingHosts") }
    "All" { @(
        "HKCU:\Software\Google\Chrome\NativeMessagingHosts",
        "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts"
    ) }
}

if ($Mode -eq "Register") {
    if (-not (Test-Path -LiteralPath $HostPath -PathType Leaf)) {
        throw "Dedicated host executable not found: $HostPath. Run scripts\build_browser_host.ps1 first."
    }
    New-Item -ItemType Directory -Force -Path $StateDirectory | Out-Null
    $ManifestJson = @{
        name = $HostName
        description = "Conduit local browser-handoff host (development)"
        path = (Resolve-Path -LiteralPath $HostPath).Path
        type = "stdio"
        allowed_origins = $Origins
    } | ConvertTo-Json -Depth 3
    [System.IO.File]::WriteAllText($ManifestPath, $ManifestJson, [System.Text.UTF8Encoding]::new($false))
    foreach ($Root in $Roots) {
        $Key = Join-Path $Root $HostName
        New-Item -Path $Key -Force | Out-Null
        Set-ItemProperty -LiteralPath $Key -Name "(default)" -Value $ManifestPath
    }
    Write-Host "Registered development host for $Browser using the exact extension origin $($Origins[0])."
    Write-Host "Manifest: $ManifestPath"
    exit 0
}

foreach ($Root in $Roots) {
    $Key = Join-Path $Root $HostName
    if (Test-Path -LiteralPath $Key) {
        $Current = (Get-ItemProperty -LiteralPath $Key -Name "(default)")."(default)"
        if ($Current -eq $ManifestPath) {
            Remove-Item -LiteralPath $Key -Force
        } else {
            Write-Warning "Left an unowned native-host registration untouched: $Key"
        }
    }
}
if (Test-Path -LiteralPath $ManifestPath) {
    Remove-Item -LiteralPath $ManifestPath -Force
}
Write-Host "Removed this user's Conduit development host registration for $Browser."
