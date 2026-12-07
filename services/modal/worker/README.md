# Разделение аудио на Modal

Воркер принимает один аудиофайл и возвращает `stems.zip` с двумя файлами:
`vocals.mp3` (вокал) и `instrumental.mp3` (инструментал), оба MP3 320k.
Используется BS-RoFormer `model_bs_roformer_ep_317_sdr_12.9755.ckpt` на GPU L4.
Веса и конфигурация модели скачиваются при сборке образа в `/models`;
при запуске контейнера модель один раз загружается в память.

Все команды ниже выполняются из каталога `mfd.ddmedia`, рядом с `bot/`,
`specs/` и `services/`.

## 1. Аккаунт и расходы

1. Зарегистрируйтесь на [modal.com](https://modal.com/signup) и создайте workspace.
2. Выберите Starter: тариф без абонентской платы включает **$30 compute-кредитов
   в месяц** для GPU, CPU и памяти. Условия проверены 8 декабря 2026 года;
   актуальные значения указаны на [странице тарифов](https://modal.com/pricing).
3. В **Settings → Usage & Billing** установите **Spend limit = $0** и сохраните.
   Это лимит собственных расходов после применения кредитов. Workspace budget
   ограничивает общее потребление до вычета кредитов; это другая настройка.
   Подробнее: [лимиты расходов](https://modal.com/docs/guide/budgets).
4. Modal может потребовать платёжный метод при регистрации:
   [правила оплаты](https://modal.com/docs/guide/billing).

Контейнер останавливается после короткого простоя (`scaledown_window=5`).
Это снижает расход GPU в ожидании; время запуска, загрузки модели в GPU и
обработки аудио всё равно учитывается. При исчерпании доступных кредитов и
лимите $0 новые платные вычисления останавливаются.

## 2. CLI и авторизация

Нужен Python 3.12. Создайте локальное окружение и установите Modal:

```bash
python3.12 -m venv services/modal/venv
source services/modal/venv/bin/activate
pip install modal "fastapi[standard]" python-multipart python-dotenv
modal setup
python bot/scripts/import_modal_credentials.py
```

`modal setup` откроет браузер для входа в аккаунт и выбора workspace.
FFmpeg, CUDA-зависимости и audio-separator устанавливаются в удалённом образе.

## 3. Токен доступа

Создайте длинный случайный токен, например `openssl rand -hex 32`,
сохраните его в менеджере паролей и создайте секрет в том же workspace:

```bash
bash bot/scripts/modal_cli.sh secret create vocal-remover-auth API_TOKEN="<твой_токен>"
```

Замените `<твой_токен>` реальным значением. Этот токен нужен для HTTP-запросов
к воркеру; он отличается от учётных данных CLI Modal и токена Telegram-бота.
Не добавляйте токен в исходный код или Git.

## 4. Деплой

```bash
bash bot/scripts/modal_cli.sh deploy services/modal/worker/modal_vocal_remover.py
```

Первый деплой установит зависимости и скачает веса модели при сборке образа.
Дождитесь завершения и скопируйте URL, который напечатает Modal. Обычно он имеет вид:

```text
https://<workspace>--mfd-ddmedia-vocal-remover-vocalremover-separate.modal.run
```

Используйте фактический URL из вывода команды: Modal может сократить длинное имя.
Повторный деплой выполняется той же командой. Ресурсы и параметры сервиса:
Python 3.12, GPU L4, простой 5 секунд, таймаут выполнения 300 секунд.

## 5. Проверка через curl

Подставьте URL и тот же токен, который записан в секрете:

```bash
export MODAL_VOCAL_URL="https://<URL-из-modal-deploy>"
export MODAL_VOCAL_TOKEN="<твой_токен>"

curl --fail-with-body --show-error \
  --connect-timeout 30 --max-time 360 \
  -H "Authorization: Bearer ${MODAL_VOCAL_TOKEN}" \
  -F "file=@test.mp3" \
  "${MODAL_VOCAL_URL}" \
  --output stems.zip

unzip -l stems.zip
unzip stems.zip -d stems
```

Положите `test.mp3` в текущий каталог или укажите свой путь после `file=@`.
Для первого запроса используйте короткую запись: холодный старт включает загрузку
модели в GPU. Длинное аудио может не уложиться в 300 секунд.

Успешный ответ: HTTP 200 и `application/zip`. Неверный или отсутствующий Bearer-токен:
401; пустой файл: 400; отсутствующее multipart-поле `file`: 422;
ошибка декодирования или разделения: 500. При неуспехе `curl` возвращает ненулевой
код, а файл `stems.zip` может содержать JSON с ошибкой вместо ZIP.
Технические подробности смотрите в логах приложения в панели Modal.

## 6. Настройки основного бота

В закрытом env-файле бота задайте:

```dotenv
MODAL_VOCAL_URL=https://<URL-из-modal-deploy>
MODAL_VOCAL_TOKEN=<тот-же-токен-что-в-секрете-API_TOKEN>
```

Общий файл `~/mfd-ddmedia/secrets.env` лежит рядом с корневым `config.example.env`.
Там же хранятся `MODAL_TOKEN_ID` и `MODAL_TOKEN_SECRET` для CLI.
После `modal setup` скрипт импорта переносит учётные данные из `~/.modal.toml`
в общий env и удаляет отдельный конфиг после проверки доступа. Значения должны загружаться в окружение службы бота;
после изменения перезапустите службу.

Эти два файла создают отдельный HTTP-сервис. Для вызова из бота его обработчик
должен прочитать переменные, отправить multipart-запрос с Bearer-токеном и
обработать ZIP. Само добавление переменных эту интеграцию не включает.

## Файлы и параллельные запросы

Временные входные и выходные файлы живут в `TemporaryDirectory()` и удаляются
после ответа или ошибки. ZIP формируется в памяти. Запросы к одной модели
последовательны, чтобы настройки выходной директории не пересекались;
Modal может создать дополнительные контейнеры при нагрузке.

Документация: [Modal Web Functions](https://modal.com/docs/guide/webhooks),
[lifecycle hooks](https://modal.com/docs/guide/lifecycle-functions),
[audio-separator](https://github.com/nomadkaraoke/python-audio-separator).

## Подтверждённая проверка

8 декабря 2026 года выполнен деплой с VPS в workspace `adobaspam2`:
`https://adobaspam2--mfd-ddmedia-vocal-remover-vocalremover-separate.us-east.modal.run`.
В HTTP-запросе отправлен 12-секундный фрагмент [архивной записи Caruso](https://commons.wikimedia.org/wiki/File:La_Donna_E_Mobile_Rigoletto.ogg).
Получен HTTP 200 и ZIP с двумя разными, успешно декодируемыми MP3-файлами
`vocals.mp3` / `instrumental.mp3`, 320000 бит/с, длительность 12.04 секунды.
Первый запрос занял около 30 секунд. Проверены также 401 при неверном токене
и 400 при пустом файле. Это проверка работоспособности; качество изоляции вокала
зависит от конкретного исходника. Явно установлен `audioread`, который требуется
внутри audio-separator, но больше не приходит транзитивно с новыми librosa.
