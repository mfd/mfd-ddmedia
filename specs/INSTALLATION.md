# Первая установка на новом сервере

Стандартная структура проекта описана в [README](../README.md).
Нужны новый Ubuntu 24.04, обычный SSH-пользователь с `sudo` и место для медиа.
Для сборки Telegram Bot API нужен запас RAM/swap; для небольшого VPS используется
один поток сборки. GPU на VPS не нужен: разделение дорожек выполняет Modal L4.

## Установить код и зависимости

На своём компьютере:

```bash
git clone https://github.com/mfd/mfd-ddmedia.git
cd mfd-ddmedia
bash bot/scripts/prepare_new_server.sh USER@NEW_IP
```

Либо непосредственно на VPS (каталог `~/mfd-ddmedia` ещё не должен существовать):

```bash
sudo apt-get update
sudo apt-get install -y git
stage=$(mktemp -d)
git clone https://github.com/mfd/mfd-ddmedia.git "$stage/repo"
bash "$stage/repo/bot/scripts/install_new_server.sh"
rm -rf "$stage"
```

Скрипт клонирует репозиторий в `~/mfd-ddmedia`, создаёт `venv`, `data`, `deploy`,
`config/tls`, `telegram-api/*` и `secrets.env` с правами `600`.
В нём автоматически заполняются абсолютные пути пользователя. Службы пока не запускаются.

## BotFather и настройки

Откройте [@BotFather](https://t.me/BotFather), выполните `/newbot`, задайте имя и
username. Полученный токен запишите в `BOT_TOKEN`. Для существующего бота используйте
[перенос данных](MIGRATION.md): новый токен BotFather не требуется.

На VPS:

```bash
cd ~/mfd-ddmedia
nano secrets.env
chmod 600 secrets.env
```

Заполните `BOT_TOKEN`, свой числовой `OWNER_ID`, `TELEGRAM_API_ID` и
`TELEGRAM_API_HASH` из [my.telegram.org](https://my.telegram.org), `PUBLIC_BASE_URL`.
Локальный Bot API: `LOCAL_API_URL=http://127.0.0.1:8081`.
Порт временных ссылок: `LINK_BIND_PORT`, при необходимости `LEGACY_LINK_PORT`.
Настройте DNS и firewall для своего публичного HTTPS-адреса из env.
Токены Яндекс Музыки и Modal необязательны для обычного скачивания.

## Telegram API и TLS

```bash
cd ~/mfd-ddmedia
bash bot/scripts/install_telegram_api.sh
```

Сборка скачивает официальный исходный код Telegram Bot API. На слабом VPS она может
занять значительное время. Бинарник устанавливается в `telegram-api/bin`.

Получите сертификат для своего HTTPS-адреса выбранным ACME-клиентом и установите
полную цепочку в `config/tls/fullchain.pem`, приватный ключ — в
`config/tls/privkey.pem` с правами `600`. Точные пути задаются `TLS_CERT_FILE` и
`TLS_KEY_FILE` в env. Настройте обновление сертификата и перезапуск службы после
обновления. Скрипт не выпускает сертификаты и не меняет DNS автоматически.

## Запуск

```bash
cd ~/mfd-ddmedia
bash bot/scripts/activate_services.sh
systemctl status media-bot.service telegram-bot-api.service --no-pager
journalctl -u media-bot.service -n 40 --no-pager
```

Скрипт проверяет обязательные настройки, генерирует unit-файлы для текущего
пользователя, устанавливает их через `sudo` и включает службы. Все ключи читаются
из одного `~/mfd-ddmedia/secrets.env`. Отправьте боту `/start` и короткую пробную
ссылку, проверьте отправку файла и временную HTTPS-ссылку.

## Modal

Инструкция: [services/modal/worker/README.md](../services/modal/worker/README.md).
CLI ставится в `~/mfd-ddmedia/services/modal/venv`, команды выполняются через
`bash bot/scripts/modal_cli.sh`, который читает общий `secrets.env`.
Учётные данные CLI: `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`;
HTTP-воркер: `MODAL_VOCAL_URL`, `MODAL_VOCAL_TOKEN`.
В облаке Modal хранится необходимая рабочая копия `MODAL_VOCAL_TOKEN` под именем
`API_TOKEN` в секрете `vocal-remover-auth`.
