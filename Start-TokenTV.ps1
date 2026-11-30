$ErrorActionPreference = 'Stop'
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$env:PYTHONUTF8 = '1'
$tokenTvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$tokenTvData = Join-Path $env:USERPROFILE '.config\token-tv'
$tokenTvConfig = Join-Path $tokenTvData 'config.json'

if (-not (Test-Path -LiteralPath $tokenTvConfig)) {
    throw 'TokenTV 설정 파일이 없습니다. 먼저 계정 설정을 완료해 주세요.'
}

$tokenTvCodex = Get-Command codex -ErrorAction SilentlyContinue
if (-not $tokenTvCodex) {
    $tokenTvBin = Join-Path $env:LOCALAPPDATA 'OpenAI\Codex\bin'
    $tokenTvCodexExe = Get-ChildItem -LiteralPath $tokenTvBin -Filter codex.exe -Recurse -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($tokenTvCodexExe) {
        $env:PATH = $tokenTvCodexExe.DirectoryName + ';' + $env:PATH
    }
}
$env:PATH = (Join-Path $env:USERPROFILE '.local\bin') + ';' + $env:PATH

try {
    $tokenTvHealth = Invoke-RestMethod -Uri 'http://127.0.0.1:8787/health' -TimeoutSec 2
} catch {
    $tokenTvHealth = $null
}
if ($tokenTvHealth.status -ne 'ok') {
    $tokenTvLog = Join-Path $tokenTvData ('run-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
    $tokenTvProcess = Start-Process -FilePath $tokenTvPython -ArgumentList @(
        '-u', '-m', 'token_tv', 'run', '--config', ('"' + $tokenTvConfig + '"')
    ) -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput ($tokenTvLog + '.out.log') -RedirectStandardError ($tokenTvLog + '.err.log')
    Set-Content -LiteralPath (Join-Path $tokenTvData 'process-id.txt') -Value $tokenTvProcess.Id -Encoding utf8
    Write-Output ('TokenTV 실행: PID ' + $tokenTvProcess.Id)
}
Write-Output '대시보드: http://127.0.0.1:8787'
