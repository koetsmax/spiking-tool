# Full release entry point: bump the version, commit it, create the tag and push.
# Same parameters as scripts/release.ps1 of Ashen Macros. Nothing is built here: client.exe is
# built on GitHub when the tag arrives. The work is done by release.py, which takes the same
# options and also runs without PowerShell:
#     python scripts/release.py -Bump rev -Prerelease
param(
    [ValidateSet("none", "train", "rev")]
    [string]$Bump = "none",
    [switch]$Prerelease,
    [switch]$SkipInstaller,
    [switch]$SkipPush,
    [switch]$SkipTag
)

$ErrorActionPreference = "Stop"
$Python = if (Get-Command python -ErrorAction SilentlyContinue) { "python" } else { "python3" }
$Arguments = @((Join-Path $PSScriptRoot "release.py"), "-Bump", $Bump)
if ($Prerelease) { $Arguments += "-Prerelease" }
if ($SkipInstaller) { $Arguments += "-SkipInstaller" }
if ($SkipPush) { $Arguments += "-SkipPush" }
if ($SkipTag) { $Arguments += "-SkipTag" }

& $Python @Arguments
exit $LASTEXITCODE
