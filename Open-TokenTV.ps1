$ErrorActionPreference = 'Stop'
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
& (Join-Path $PSScriptRoot 'Start-TokenTV.ps1')
Start-Process 'http://127.0.0.1:8787/'
