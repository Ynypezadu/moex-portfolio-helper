#!/usr/bin/env bash
# deploy_vps.sh — установка/обновление инвест-агента на Ubuntu 24.04 (1 CPU / 1 GB RAM).
# Запускать от root или через sudo из папки проекта.

set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-$(pwd)}"
SERVICE_NAME="invest-agent.service"
USER_NAME="${USER_NAME:-${SUDO_USER:-invest}}"
APP_DIR="/opt/invest-agent"

log() { echo "[deploy] $*"; }

cd "$PROJECT_DIR"

# 1. Проверяем и создаём swap (критично для 1 GB RAM)
if ! swapon --show=NAME --noheadings | grep -q '^/swapfile'; then
    log "Создаём /swapfile 1.5 GB..."
    fallocate -l 1.5G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1536
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    if ! grep -q '^/swapfile' /etc/fstab; then
        echo '/swapfile none swap sw 0 0' >> /etc/fstab
    fi
    log "Swap подключён."
else
    log "/swapfile уже существует."
fi

# 2. Базовые зависимости
log "Обновляем пакеты и ставим python3-venv..."
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip curl

# 3. Копируем проект в /opt (если запущено из исходников)
if [[ "$PROJECT_DIR" != "$APP_DIR" ]]; then
    log "Копируем проект в $APP_DIR..."
    mkdir -p "$APP_DIR"
    rsync -a --delete \
        --exclude '.env' \
        --exclude 'agent.db*' \
        --exclude '*.db' \
        --exclude '.venv' \
        --exclude '.git' \
        --exclude 'research' \
        --exclude 'docs' \
        --exclude 'test_*.py' \
        --exclude '*.docx' \
        "$PROJECT_DIR/" "$APP_DIR/"
    # Без запасного cp: он скопировал бы и локальную базу поверх серверной
fi

cd "$APP_DIR"
chown -R "$USER_NAME":"$USER_NAME" "$APP_DIR" || true

# 4. Проверяем .env
if [[ ! -f .env ]]; then
    log "Копируем .env.example в .env — заполните их перед стартом!"
    cp .env.example .env
fi

# 5. Создаём виртуальное окружение и ставим зависимости
if [[ ! -d .venv ]]; then
    log "Создаём .venv..."
    python3 -m venv .venv
fi
log "Устанавливаем Python-зависимости..."
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

# 6. Ограничиваем права на .env
chmod 600 .env 2>/dev/null || true
chown "$USER_NAME":"$USER_NAME" .env 2>/dev/null || true

# 7. systemd-сервис (uvicorn только на 127.0.0.1 — снаружи nginx)
cat > "/etc/systemd/system/$SERVICE_NAME" <<EOF
[Unit]
Description=MOEX Portfolio Helper
After=network.target

[Service]
Type=simple
User=${USER_NAME}
Group=${USER_NAME}
WorkingDirectory=/opt/invest-agent
Environment=PYTHONUNBUFFERED=1
Environment=SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
EnvironmentFile=/opt/invest-agent/.env
ExecStart=/opt/invest-agent/.venv/bin/uvicorn run:app --host 127.0.0.1 --port 8000 --workers 1
Restart=on-failure
RestartSec=10

# Ограничения ресурсов для слабого VPS (1 CPU / 1 GB RAM)
MemoryMax=512M
CPUQuota=80%
TasksMax=50

[Install]
WantedBy=multi-user.target
EOF

# Drop-in: явный loopback (дублирует ExecStart — удобно править без правки unit)
mkdir -p "/etc/systemd/system/${SERVICE_NAME}.d"
cp "$PROJECT_DIR/deploy/invest-agent.service.d/10-loopback.conf" \
   "/etc/systemd/system/${SERVICE_NAME}.d/10-loopback.conf" 2>/dev/null \
  || cat > "/etc/systemd/system/${SERVICE_NAME}.d/10-loopback.conf" <<'DROPIN'
[Service]
ExecStart=
ExecStart=/opt/invest-agent/.venv/bin/uvicorn run:app --host 127.0.0.1 --port 8000 --workers 1
DROPIN

# Создаём пользователя, если нужно
if ! id -u "$USER_NAME" >/dev/null 2>&1; then
    log "Создаём пользователя $USER_NAME..."
    useradd -r -s /usr/sbin/nologin -d "$APP_DIR" "$USER_NAME"
fi
chown -R "$USER_NAME":"$USER_NAME" "$APP_DIR"

# 7б. nginx (если установлен): каноничный reverse-proxy на loopback
if command -v nginx >/dev/null 2>&1; then
    log "Ставим пример nginx → 127.0.0.1:8000 (проверьте TLS и server_name)..."
    mkdir -p /etc/nginx/sites-available /etc/nginx/sites-enabled
    if [[ -f "$PROJECT_DIR/deploy/nginx-autemn.conf.example" ]]; then
        cp "$PROJECT_DIR/deploy/nginx-autemn.conf.example" /etc/nginx/sites-available/autemn.conf
    fi
    if [[ ! -e /etc/nginx/sites-enabled/autemn.conf ]] && [[ -f /etc/nginx/sites-available/autemn.conf ]]; then
        ln -s /etc/nginx/sites-available/autemn.conf /etc/nginx/sites-enabled/autemn.conf || true
    fi
    nginx -t && systemctl reload nginx || log "nginx -t не прошёл — настройте TLS вручную по deploy/nginx-autemn.conf.example"
else
    log "nginx не найден: uvicorn слушает только 127.0.0.1:8000. Поставьте nginx и конфиг из deploy/nginx-autemn.conf.example"
fi

# 8. Запускаем сервис
log "Перезагружаем systemd и запускаем сервис..."
systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"

# Сторож: раз в час проверяет агента и пишет в Telegram только при поломке
( crontab -u "$USER_NAME" -l 2>/dev/null | grep -v watchdog.py; echo "47 * * * * cd /opt/invest-agent && .venv/bin/python watchdog.py >/dev/null 2>&1" ) | crontab -u "$USER_NAME" -

sleep 2
if systemctl is-active --quiet "$SERVICE_NAME"; then
    log "Сервис $SERVICE_NAME запущен (loopback :8000)."
    log "Снаружи открывайте через nginx (HTTPS). Локально: curl -u user:pass http://127.0.0.1:8000/"
    log "Проверьте статус: systemctl status $SERVICE_NAME"
else
    log "ОШИБКА: сервис не запустился. Смотрите журнал: journalctl -u $SERVICE_NAME -n 50"
    exit 1
fi
