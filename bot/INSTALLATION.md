# Installation / Установка

The repository root contains `bot/`, `services/modal/worker/`, `specs/` and `config.example.env`.
The server root is `~/mfd-ddmedia`; private credentials live in its `secrets.env`.

- [Первая установка на Ubuntu 24.04](../specs/INSTALLATION.md)
- [Объединение каталогов и переезд](../specs/MIGRATION.md)
- [Публикация обновлений](../specs/DEPLOYMENT.md)
- [Modal GPU worker](../services/modal/worker/README.md)

Users request access through `/start`; the owner approves in the admin panel.
The bot stores users, history and jobs in `data/jobs.sqlite3`, media in `data/jobs`,
private logs in `data/logs`, bug reports in `data/bugreports`.
Temporary links expire after two hours; file history is retained for 30 days.
