param(
    [string]$Tail = '400'
)
# Собирает журнал со стенда и раскладывает его по смыслу: сначала строки приёма звука,
# потом отказы и падения, потом всё остальное. Пишет в .tmp\stand-<время>.log проекта.
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$outDir = Join-Path $root '.tmp'
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$path = Join-Path $outDir ('stand-' + $stamp + '.log')
$raw = & docker logs --tail $Tail voice-app 2>&1 | Out-String
$raw | Out-File -FilePath $path -Encoding UTF8
$lines = $raw -split [Environment]::NewLine
$stream = @($lines | Where-Object { $_.Contains('[stream]') })
$errors = @($lines | Where-Object { $_ -match 'Traceback|rror|отказ|507|409|500' })
Write-Output ('Журнал: ' + $path)
Write-Output ('Строк [stream]: ' + $stream.Count + ', строк с ошибками: ' + $errors.Count)
Write-Output ''
Write-Output '--- приём звука (последние 40) ---'
$stream | Select-Object -Last 40 | ForEach-Object { Write-Output $_ }
if ($errors.Count -gt 0) {
    Write-Output ''
    Write-Output '--- ошибки и отказы (последние 20) ---'
    $errors | Select-Object -Last 20 | ForEach-Object { Write-Output $_ }
}
