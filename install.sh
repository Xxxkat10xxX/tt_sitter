#!/usr/bin/env bash
# Установка tt_sitter на Ubuntu.
# Безопасно для 3x-ui: не открывает порты, не трогает ufw/iptables, nginx,
# x-ui/xray и их файлы, не ставит ничего глобально через pip.
# Всё живёт в /opt/tt_sitter под отдельным системным пользователем ttsitter.
#
# Использование:  sudo ./install.sh [ВРЕМЯ]      (по умолчанию 12:00, время сервера)
set -euo pipefail

APP_USER="ttsitter"
APP_DIR="/opt/tt_sitter"
SEND_TIME="${1:-12:00}"
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

[[ $EUID -eq 0 ]] || { echo "Запустите через sudo"; exit 1; }
[[ "$SEND_TIME" =~ ^[0-2][0-9]:[0-5][0-9]$ ]] || { echo "Время в формате ЧЧ:ММ, например 12:00"; exit 1; }

python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || { echo "Нужен Python >= 3.9 (Ubuntu 22.04+)"; exit 1; }

# Не перезаписываем чужие юниты с такими же именами
for u in tt-sitter.service tt-sitter.timer; do
  if [[ -f "/etc/systemd/system/$u" ]] && ! grep -q "tt_sitter" "/etc/systemd/system/$u"; then
    echo "/etc/systemd/system/$u уже существует и не принадлежит tt_sitter — остановка"; exit 1
  fi
done

echo "==> Состояние 3x-ui до установки:"
systemctl is-active x-ui 2>/dev/null || echo "(сервис x-ui не найден — это нормально, если он называется иначе)"

echo "==> Пакеты (python3-venv, xvfb)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
# --no-upgrade: не обновлять уже установленные пакеты
apt-get install -y -qq --no-install-recommends --no-upgrade python3-venv xvfb ca-certificates

echo "==> Пользователь и каталог"
id "$APP_USER" &>/dev/null || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR"/{profile,state,logs,browsers}
install -m 755 "$SRC_DIR/tt_sitter.py" "$SRC_DIR/run.sh" "$APP_DIR/"
install -m 644 "$SRC_DIR/requirements.txt" "$APP_DIR/"
if [[ ! -f "$APP_DIR/config.env" ]]; then
  install -m 600 "$SRC_DIR/config.env.example" "$APP_DIR/config.env"
  NEW_CONFIG=1
fi

echo "==> Python-окружение и Chromium (только внутри $APP_DIR)"
[[ -x "$APP_DIR/venv/bin/python" ]] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
# Системные библиотеки для Chromium (только apt install нужных lib*)
"$APP_DIR/venv/bin/python" -m playwright install-deps chromium \
  || echo "!! install-deps завершился с ошибкой — если браузер не запустится, пришлите вывод"
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
sudo -u "$APP_USER" env PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/browsers" \
  "$APP_DIR/venv/bin/python" -m playwright install chromium

echo "==> systemd"
cat > /etc/systemd/system/tt-sitter.service <<EOF
# tt_sitter
[Unit]
Description=tt_sitter: daily TikTok message
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/run.sh send
TimeoutStartSec=30min
# Низкий приоритет и лимиты — чтобы не мешать 3x-ui/xray
Nice=15
IOSchedulingClass=idle
CPUQuota=60%
MemoryMax=1200M
# Изоляция
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$APP_DIR
EOF

cat > /etc/systemd/system/tt-sitter.timer <<EOF
# tt_sitter
[Unit]
Description=tt_sitter: run daily at $SEND_TIME

[Timer]
OnCalendar=*-*-* $SEND_TIME:00
RandomizedDelaySec=20min
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now tt-sitter.timer

echo "==> Состояние 3x-ui после установки:"
systemctl is-active x-ui 2>/dev/null || true

cat <<EOF

Готово. Дальше:
  1) Укажите ник получателя:   sudo nano $APP_DIR/config.env   (TT_TARGET=...)
  2) Положите cookies на сервер и импортируйте:
       sudo install -o $APP_USER -m 600 cookies.json $APP_DIR/cookies.json
       sudo -u $APP_USER $APP_DIR/run.sh import-cookies $APP_DIR/cookies.json
  3) Проверьте вход:           sudo -u $APP_USER $APP_DIR/run.sh check
  4) Тестовая отправка:        sudo systemctl start tt-sitter.service && journalctl -u tt-sitter -n 50
Следующий запуск:             systemctl list-timers tt-sitter.timer
EOF
[[ -n "${NEW_CONFIG:-}" ]] && echo "(создан новый $APP_DIR/config.env — не забудьте его заполнить)"
exit 0
