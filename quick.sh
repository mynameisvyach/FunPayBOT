#!/usr/bin/env bash
set -euo pipefail
if [[ ! -d /run/systemd/system ]]; then
    echo 'Нужен Linux с systemd. Для запуска без службы используйте bash start.sh.' >&2
    exit 1
fi
python_supported() {
    python3 -c 'import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 11))' 2>/dev/null
}
if ! python_supported; then
    if ! command -v apt-get >/dev/null; then
        echo 'Установите Python 3.11+ с модулями venv и ensurepip.' >&2
        exit 1
    fi
    elevate=()
    if (( EUID != 0 )); then elevate=(sudo); fi
    "${elevate[@]}" apt-get update
    "${elevate[@]}" apt-get install -y python3 python3-venv
fi
if ! python_supported; then
    echo 'Установите Python 3.11+ с модулями venv и ensurepip.' >&2
    exit 1
fi
script=$(curl -fsSL https://raw.githubusercontent.com/mynameisvyach/FunPayBOT/main/setup_github.py)
export FUNPAY_QUICK_YES=1
exec python3 -c "$script" "$@"
