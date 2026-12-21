[CmdletBinding()]
param(
    [string]$DistDir,
    [switch]$AllowUnsigned
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$versionSource = Join-Path $repoRoot "src\league_cast_assist\__init__.py"
$versionText = Get-Content -LiteralPath $versionSource -Raw
if ($versionText -notmatch '__version__\s*=\s*["'']([^"'']+)["'']') {
    throw "Could not read __version__ from $versionSource"
}
$expectedVersion = $Matches[1]
if (-not $DistDir) { $DistDir = Join-Path $repoRoot "dist" }
$distPath = (Resolve-Path -LiteralPath $DistDir).Path

$expectedFiles = @(
    @{ Name = "updater.exe"; OriginalName = "updater.exe" },
    @{ Name = "LeagueCastAssist.exe"; OriginalName = "LeagueCastAssist.exe" }
)

$failures = [System.Collections.Generic.List[string]]::new()

foreach ($expected in $expectedFiles) {
    $path = Join-Path $distPath $expected.Name
    Write-Host "=== $path"
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        $failures.Add("$($expected.Name): file is missing")
        Write-Host "  MISSING"
        continue
    }

    $item = Get-Item -LiteralPath $path
    $info = $item.VersionInfo
    $checks = [ordered]@{
        CompanyName      = @($info.CompanyName, "LeagueCastAssist contributors")
        ProductName      = @($info.ProductName, "LeagueCastAssist")
        FileDescription  = @($info.FileDescription, $null)
        OriginalFilename = @($info.OriginalFilename, $expected.OriginalName)
        FileVersion      = @($info.FileVersion, $expectedVersion)
        ProductVersion   = @($info.ProductVersion, $expectedVersion)
    }
    foreach ($field in $checks.Keys) {
        $actual, $wanted = $checks[$field]
        if ([string]::IsNullOrWhiteSpace($actual)) {
            $failures.Add("$($expected.Name): $field is empty")
            Write-Host "  FAIL $field is empty"
        } elseif ($null -ne $wanted -and $actual -ne $wanted) {
            $failures.Add("$($expected.Name): $field is '$actual', expected '$wanted'")
            Write-Host "  FAIL $field='$actual' (expected '$wanted')"
        } else {
            Write-Host "  OK   $field='$actual'"
        }
    }

    $signature = Get-AuthenticodeSignature -LiteralPath $path
    if ($signature.Status -eq "Valid") {
        Write-Host "  OK   Authenticode signature is valid"
        if ($null -eq $signature.TimeStamperCertificate) {
            $message = "$($expected.Name): signature has no timestamp"
            if ($AllowUnsigned) {
                Write-Host "  WARN $message"
            } else {
                $failures.Add($message)
                Write-Host "  FAIL $message"
            }
        } else {
            Write-Host "  OK   Signature is timestamped"
        }
    } elseif ($AllowUnsigned) {
        Write-Host "  WARN Unsigned or untrusted signature ($($signature.Status)); allowed by -AllowUnsigned"
    } else {
        $failures.Add("$($expected.Name): Authenticode status is $($signature.Status)")
        Write-Host "  FAIL Authenticode status is $($signature.Status)"
    }

    Write-Host "  SHA256=$((Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLowerInvariant())"
}

if ($failures.Count -gt 0) {
    Write-Host ""
    Write-Host "Release verification FAILED:"
    $failures | ForEach-Object { Write-Host " - $_" }
    exit 1
}

Write-Host ""
Write-Host "Release verification passed for LeagueCastAssist $expectedVersion."
exit 0
