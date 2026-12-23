@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

rem Primeiro usa o mesmo "python" que funciona no Prompt/PATH.
rem Isso evita "py -3" escolher outra instalacao sem Playwright.
where python >nul 2>nul
if !errorlevel!==0 (
    python -c "from playwright.sync_api import sync_playwright" >nul 2>nul
    if !errorlevel!==0 (
        echo [OK] Iniciando com o Python que possui Playwright:
        python -c "import sys; print(sys.executable)"
        python app.py
        goto :end
    )
)

rem Se necessario, procura outra versao registrada que possua Playwright.
where py >nul 2>nul
if !errorlevel!==0 (
    for %%V in (3.14 3.13 3.12 3.11 3.10) do (
        py -%%V -c "from playwright.sync_api import sync_playwright" >nul 2>nul
        if !errorlevel!==0 (
            echo [OK] Iniciando com Python %%V, que possui Playwright:
            py -%%V -c "import sys; print(sys.executable)"
            py -%%V app.py
            goto :end
        )
    )
)

rem Sem Playwright: ainda abre o nucleo zero-pip com o Python disponivel.
where python >nul 2>nul
if !errorlevel!==0 (
    python app.py
    goto :end
)
where py >nul 2>nul
if !errorlevel!==0 (
    py -3 app.py
    goto :end
)

echo [ERRO] Python 3 nao foi encontrado no sistema.
echo Baixe e instale Python 3 em https://www.python.org/downloads/
echo (Marque a opcao "Add Python to PATH" durante a instalacao.)
pause
exit /b 1

:end
if !errorlevel! neq 0 (
    echo.
    echo O app encerrou com erro (codigo !errorlevel!).
    pause
)
endlocal
