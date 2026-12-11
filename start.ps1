# Starts mcsync. Run it through play.bat (or: powershell -ExecutionPolicy Bypass -File .\start.ps1).
# Reloads PATH first, so tools installed after this window opened are found,
# and updates mcsync itself from GitHub when this folder is a git clone.
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
            [Environment]::GetEnvironmentVariable("Path", "User")
Set-Location $PSScriptRoot

if ((Test-Path .git) -and (Get-Command git -ErrorAction SilentlyContinue)) {
    $env:GIT_TERMINAL_PROMPT = "0"
    git pull --ff-only --quiet 2>$null
    if ($LASTEXITCODE -ne 0) { Write-Host "(Could not update mcsync from GitHub; using this copy.)" }
    Remove-Item Env:GIT_TERMINAL_PROMPT
}

$python = $null
foreach ($line in @("py -3", "python")) {
    $candidate = $line -split " "
    $cmd = Get-Command $candidate[0] -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") {
        $python = @($cmd.Source) + @($candidate | Select-Object -Skip 1)
        break
    }
}
if (-not $python) {
    Write-Host "Python not found. Run setup.bat first."
    exit 1
}
$exe = $python[0]
$pyArgs = @($python | Select-Object -Skip 1)
& $exe @pyArgs mcsync.py @args
exit $LASTEXITCODE
