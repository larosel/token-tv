$ErrorActionPreference = 'Stop'
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$tokenTvPidFile = Join-Path $env:USERPROFILE '.config\token-tv\process-id.txt'
if (Test-Path -LiteralPath $tokenTvPidFile) {
    $tokenTvProcessId = [int](Get-Content -LiteralPath $tokenTvPidFile -Encoding utf8)
    $tokenTvProcess = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $tokenTvProcessId)
    $tokenTvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if ($tokenTvProcess -and $tokenTvProcess.ExecutablePath -eq $tokenTvPython -and $tokenTvProcess.CommandLine -match '-m token_tv run') {
        & taskkill.exe /PID $tokenTvProcessId /T /F | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw 'TokenTV 프로세스를 종료하지 못했습니다.'
        }
        Write-Output 'TokenTV를 종료했습니다.'
    }
    Remove-Item -LiteralPath $tokenTvPidFile
}
