#!/usr/bin/env bash
# Полное удаление tt_sitter (3x-ui не затрагивается).
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Запустите через sudo"; exit 1; }
systemctl disable --now tt-sitter.timer 2>/dev/null || true
rm -f /etc/systemd/system/tt-sitter.service /etc/systemd/system/tt-sitter.timer
systemctl daemon-reload
rm -rf /opt/tt_sitter
id ttsitter &>/dev/null && userdel ttsitter || true
echo "tt_sitter удалён."
