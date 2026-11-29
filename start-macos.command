#!/bin/bash
# Двойной щелчок по этому файлу открывает окно поиска по переписке Telegram в браузере.
cd "$(dirname "$0")" || exit 1
clear
python3 tgsearch.py --gui
