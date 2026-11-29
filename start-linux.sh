#!/bin/sh
# Открывает окно поиска по переписке Telegram в браузере.
cd "$(dirname "$0")" || exit 1
exec python3 tgsearch.py --gui
