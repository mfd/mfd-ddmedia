# MFD.ddmedia

Repository root contains `bot/`, `services/modal/worker/` and `specs/`.
Follow `bot/AGENTS.md` when changing the Telegram bot.
Server layout and operations are defined in `specs/INSTALLATION.md`,
`specs/MIGRATION.md` and `specs/DEPLOYMENT.md`.
Never commit runtime data, credentials, private TLS keys or environment files.
The server's authoritative credentials file is `<project root>/secrets.env`.
