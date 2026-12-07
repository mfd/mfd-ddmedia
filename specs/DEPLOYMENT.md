# Обновление MFD.ddmedia

Структура установки: [README](../README.md). Первый запуск: [INSTALLATION](INSTALLATION.md).
Ключи находятся только в `~/mfd-ddmedia/secrets.env`; данные — в `data/`,
TLS — в `config/tls/`. Эти каталоги не входят в пакет обновления.

Из корня локальной копии репозитория:

```bash
DEPLOY_HOST=USER@SERVER bash bot/publish.sh
```

Для настроенного SSH-имени `mfd-bot` переменную можно не задавать.
Скрипт упакует `bot`, `services/modal/worker`, `specs`, шаблон env и README,
загрузит архив в `~/mfd-ddmedia/deploy`, выполнит тесты в отдельной копии,
проверит отсутствие активных загрузок, заменит только исходный код и перезапустит
бота через sudo. При ошибке после замены восстановит предыдущий `bot/`.
Секреты не копируются при деплое и не заменяются. Успешный деплой удаляет временный
архив, staging и предыдущую копию кода; ключи и данные сохраняются.

Изменение unit-файлов применяется отдельно:

```bash
cd ~/mfd-ddmedia
bash bot/scripts/activate_services.sh
```

Проверка:

```bash
systemctl is-active media-bot.service telegram-bot-api.service
journalctl -u media-bot.service -n 40 --no-pager
```

Проверьте версию в `/admin`, короткую загрузку и временную ссылку.
Яндекс Музыка подключается через `/admin` → Яндекс Музыка; токен записывается
в тот же корневой `secrets.env`. Запасной вариант:

```bash
cd ~/mfd-ddmedia
BOT_ENV_FILE="$PWD/secrets.env" venv/bin/python bot/yandex_auth.py
```

Modal деплоится отдельно: [инструкция](../services/modal/worker/README.md). Его переменные
добавляются в общий env. Наличие endpoint само по себе не добавляет кнопку разделения
в интерфейс бота.
