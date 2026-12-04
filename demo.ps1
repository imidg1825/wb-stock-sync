<#
.SYNOPSIS
    Запускает циклический демонстрационный режим wb-stock-sync.
    Синтетические данные, локальная имитация API, без .env и без внешнего WB.
    Статусная страница: http://127.0.0.1:8082
#>

& (Join-Path $PSScriptRoot '.venv\Scripts\python.exe') (Join-Path $PSScriptRoot 'demo.py')
exit $LASTEXITCODE