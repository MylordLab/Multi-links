#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if command -v python3 >/dev/null 2>&1; then
    exec python3 app.py "$@"
elif command -v python >/dev/null 2>&1; then
    exec python app.py "$@"
else
    echo "Erro: Python 3 não encontrado. Instale python3 (e python3-tk no Debian/Ubuntu)." >&2
    exit 1
fi
