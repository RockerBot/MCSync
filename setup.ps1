# One-time setup for a new player. Run it through setup.bat.
# Installs Python if needed, then hands over to "mcsync.py setup", which asks for the
# invite code and installs/checks everything else (Tailscale, rclone, Git, Java, firewall).
Set-Location $PSScriptRoot

function Update-SessionPath {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
}

function Find-Python {
    # The "python" in WindowsApps is only a shortcut to the Microsoft Store: skip it.
    foreach ($line in @("py -3", "python")) {
        $candidate = $line -split " "
        $cmd = Get-Command $candidate[0] -ErrorAction SilentlyContinue
        if (-not $cmd -or $cmd.Source -like "*WindowsApps*") { continue }
        $extra = @($candidate | Select-Object -Skip 1)
        & $cmd.Source @extra -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) { return , (@($cmd.Source) + $extra) }
    }
    return $null
}

Update-SessionPath
$python = Find-Python
if (-not $python) {
    Write-Host "Installing Python (Windows may ask for permission)..."
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host "winget is missing. Install Python 3 from python.org, then run setup.bat again."
        exit 1
    }
    winget install --id Python.Python.3.12 --exact --silent --accept-package-agreements --accept-source-agreements
    Update-SessionPath
    $python = Find-Python
    if (-not $python) {
        Write-Host "Python was installed but can't be found yet. Close this window and run setup.bat again."
        exit 1
    }
}

$exe = $python[0]
$pyArgs = @($python | Select-Object -Skip 1)
& $exe @pyArgs mcsync.py setup @args
exit $LASTEXITCODE
