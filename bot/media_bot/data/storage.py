from __future__ import annotations

import json
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any


class Storage:
    SETTING_KEYS = frozenset({"auto_download", "apple_compatible", "hide_title", "hide_meta",
                              "hide_description", "collapse_description"})
    DEFAULT_SETTINGS = {"auto_download": 0, "apple_compatible": 1, "hide_title": 0,
                        "hide_meta": 0, "hide_description": 0, "collapse_description": 0}

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                owner_id INTEGER NOT NULL,
                url TEXT NOT NULL,
                title TEXT NOT NULL,
                metadata TEXT NOT NULL,
                selection TEXT NOT NULL,
                status TEXT NOT NULL,
                status_message_id INTEGER,
                status_is_photo INTEGER NOT NULL DEFAULT 0,
                result_message_id INTEGER,
                file_id TEXT,
                file_path TEXT,
                file_size INTEGER,
                token TEXT UNIQUE,
                ready_at INTEGER,
                uploaded_at INTEGER,
                link_expires_at INTEGER,
                delete_after INTEGER,
                error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs(status, created_at);
            CREATE INDEX IF NOT EXISTS jobs_cleanup_idx ON jobs(delete_after);
            CREATE TABLE IF NOT EXISTS prompts (
                owner_id INTEGER PRIMARY KEY,
                action TEXT NOT NULL,
                job_id TEXT NOT NULL,
                options TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS message_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                message_type TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS message_log_user_idx ON message_log(user_id, created_at);
            CREATE TABLE IF NOT EXISTS enabled_groups (
                chat_id INTEGER PRIMARY KEY,
                enabled_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL DEFAULT 'ru',
                auto_download INTEGER NOT NULL DEFAULT 0,
                apple_compatible INTEGER NOT NULL DEFAULT 1,
                hide_title INTEGER NOT NULL DEFAULT 0,
                hide_meta INTEGER NOT NULL DEFAULT 0,
                hide_description INTEGER NOT NULL DEFAULT 0,
                collapse_description INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS approved_users (
                user_id INTEGER PRIMARY KEY,
                approved_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blocked_users (
                user_id INTEGER PRIMARY KEY,
                blocked_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS access_requests (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                requested_at INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS playlist_batches (
                id TEXT PRIMARY KEY,
                source_card_id TEXT NOT NULL UNIQUE,
                owner_id INTEGER NOT NULL,
                requester_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                tracks TEXT NOT NULL,
                selection TEXT NOT NULL,
                next_index INTEGER NOT NULL DEFAULT 0,
                last_job_id TEXT,
                sent_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                failure_streak INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                status_message_id INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
        """)
        job_columns = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
        if "status_is_photo" not in job_columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN status_is_photo INTEGER NOT NULL DEFAULT 0")
        if "requester_id" not in job_columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN requester_id INTEGER")
        if "playlist_batch_id" not in job_columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN playlist_batch_id TEXT")
        batch_columns = {row[1] for row in self.db.execute("PRAGMA table_info(playlist_batches)")}
        if "failure_streak" not in batch_columns:
            self.db.execute("ALTER TABLE playlist_batches ADD COLUMN failure_streak INTEGER NOT NULL DEFAULT 0")
        self.db.commit()
        path.chmod(0o600)

    def add_job(self, owner_id: int, url: str, title: str, metadata: dict[str, Any], selection: str,
                status_message_id: int, requester_id: int | None = None) -> str:
        job_id = uuid.uuid4().hex
        now = int(time.time())
        self.db.execute(
            "INSERT INTO jobs(id,owner_id,url,title,metadata,selection,status,status_message_id,created_at,updated_at,requester_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, owner_id, url, title, json.dumps(metadata, ensure_ascii=False), selection,
             "queued", status_message_id, now, now, requester_id if requester_id is not None else owner_id),
        )
        self.db.commit()
        return job_id

    def add_card(self, owner_id: int, url: str, title: str, metadata: dict[str, Any],
                 status_message_id: int = 0, requester_id: int | None = None) -> str:
        job_id = self.add_job(owner_id, url, title, metadata, "", status_message_id, requester_id)
        self.update(job_id, status="awaiting_selection")
        return job_id

    def update(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = int(time.time())
        names = ", ".join(f"{key}=?" for key in fields)
        self.db.execute(f"UPDATE jobs SET {names} WHERE id=?", (*fields.values(), job_id))
        self.db.commit()

    def get(self, job_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def cached_videos(self, job: sqlite3.Row, info: dict) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT * FROM jobs
               WHERE owner_id=? AND COALESCE(requester_id, owner_id)=? AND id<>?
                 AND status IN ('sent', 'link_only') AND file_path IS NOT NULL AND delete_after>?
                 AND selection LIKE 'video:%'
                 AND (url=? OR json_extract(metadata, '$.webpage_url')=?)
                 AND (selection=? OR ?)
                 AND json_extract(metadata, '$._clip_range') IS NULL
               ORDER BY updated_at DESC LIMIT 12""",
            (job["owner_id"], job["requester_id"] or job["owner_id"], job["id"], int(time.time()),
             job["url"], info.get("webpage_url"), job["selection"], bool(info.get("_clip_range"))),
        ).fetchall()

    def start_playlist_batch(self, card: sqlite3.Row, selection: str) -> str | None:
        if selection not in {"audio:m4a", "audio:mp3"}:
            raise ValueError("Unsupported playlist format")
        batch_id = uuid.uuid4().hex
        now = int(time.time())
        try:
            self.db.execute(
                "INSERT INTO playlist_batches(id,source_card_id,owner_id,requester_id,title,tracks,selection,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (batch_id, card["id"], card["owner_id"], card["requester_id"] or card["owner_id"],
                 card["title"], json.dumps(json.loads(card["metadata"])["tracks"], ensure_ascii=False),
                 selection, now, now),
            )
            self.db.commit()
            return batch_id
        except sqlite3.IntegrityError:
            return None

    def playlist_batch(self, batch_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM playlist_batches WHERE id=?", (batch_id,)).fetchone()

    def active_playlist_batches(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM playlist_batches WHERE status='active' ORDER BY created_at").fetchall()

    def set_playlist_batch_message(self, batch_id: str, message_id: int) -> None:
        self.db.execute("UPDATE playlist_batches SET status_message_id=?,updated_at=? WHERE id=?",
                        (message_id, int(time.time()), batch_id))
        self.db.commit()

    def add_playlist_job(self, batch: sqlite3.Row, url: str, info: dict[str, Any]) -> str:
        job_id = uuid.uuid4().hex
        now = int(time.time())
        self.db.execute(
            "INSERT INTO jobs(id,owner_id,url,title,metadata,selection,status,status_message_id,created_at,updated_at,requester_id,playlist_batch_id) "
            "VALUES(?,?,?,?,?,?,'queued',0,?,?,?,?)",
            (job_id, batch["owner_id"], url, info["title"], json.dumps(info, ensure_ascii=False),
             batch["selection"], now, now, batch["requester_id"], batch["id"]),
        )
        self.db.execute(
            "UPDATE playlist_batches SET last_job_id=?,next_index=next_index+1,updated_at=? WHERE id=?",
            (job_id, now, batch["id"]),
        )
        self.db.commit()
        return job_id

    def advance_playlist_batch(self, batch_id: str, *, sent: bool = False, skipped: bool = False) -> None:
        self.db.execute(
            "UPDATE playlist_batches SET last_job_id=NULL,"
            "next_index=next_index+?,sent_count=sent_count+?,failed_count=failed_count+?,"
            "failure_streak=CASE WHEN ? THEN 0 ELSE failure_streak+1 END,updated_at=? WHERE id=?",
            (int(skipped), int(sent), int(not sent), int(sent), int(time.time()), batch_id),
        )
        self.db.commit()

    def close_playlist_batch(self, batch_id: str, status: str) -> None:
        if status not in {"complete", "cancelled", "paused"}:
            raise ValueError("Invalid playlist batch status")
        self.db.execute("UPDATE playlist_batches SET status=?,updated_at=? WHERE id=?",
                        (status, int(time.time()), batch_id))
        self.db.commit()

    def resume_playlist_batch(self, batch_id: str) -> None:
        self.db.execute("UPDATE playlist_batches SET status='active',failure_streak=0,updated_at=? WHERE id=? AND status='paused'",
                        (int(time.time()), batch_id))
        self.db.commit()

    def enable_group(self, chat_id: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO enabled_groups(chat_id,enabled_at) VALUES(?,?)",
                        (chat_id, int(time.time())))
        self.db.commit()

    def group_enabled(self, chat_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM enabled_groups WHERE chat_id=?", (chat_id,)).fetchone() is not None

    def approved_users(self) -> set[int]:
        return {int(row[0]) for row in self.db.execute("SELECT user_id FROM approved_users")}

    def access_status(self, user_id: int) -> str | None:
        if self.user_is_blocked(user_id):
            return "denied"
        row = self.db.execute("SELECT status FROM access_requests WHERE user_id=?", (user_id,)).fetchone()
        return str(row[0]) if row else None

    def user_is_blocked(self, user_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM blocked_users WHERE user_id=?", (user_id,)).fetchone() is not None

    def access_request(self, user_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT username, first_name FROM access_requests WHERE user_id=?", (user_id,)
        ).fetchone()

    def request_access(self, user_id: int, username: str | None, first_name: str) -> str:
        if self.db.execute("SELECT 1 FROM approved_users WHERE user_id=?", (user_id,)).fetchone():
            return "approved"
        status = self.access_status(user_id)
        if status:
            return status
        self.db.execute(
            "INSERT INTO access_requests(user_id,username,first_name,requested_at,status) "
            "VALUES(?,?,?,?, 'pending')",
            (user_id, username, first_name[:200], int(time.time())),
        )
        self.db.commit()
        return "new"

    def approve_user(self, user_id: int) -> None:
        now = int(time.time())
        self.db.execute("INSERT OR REPLACE INTO approved_users(user_id,approved_at) VALUES(?,?)", (user_id, now))
        self.db.execute("DELETE FROM blocked_users WHERE user_id=?", (user_id,))
        self.db.execute(
            "INSERT INTO access_requests(user_id,requested_at,status) VALUES(?,?,'approved') "
            "ON CONFLICT(user_id) DO UPDATE SET status='approved'",
            (user_id, now),
        )
        self.db.commit()

    def delete_user(self, user_id: int) -> list[Path] | None:
        active = self.db.execute(
            "SELECT 1 FROM jobs WHERE coalesce(requester_id,owner_id)=? "
            "AND status IN ('downloading','processing','uploading') LIMIT 1", (user_id,)
        ).fetchone()
        if active:
            return None
        files = [Path(row[0]) for row in self.db.execute(
            "SELECT file_path FROM jobs WHERE coalesce(requester_id,owner_id)=? AND file_path IS NOT NULL",
            (user_id,),
        )]
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO blocked_users(user_id,blocked_at) VALUES(?,?)",
                            (user_id, int(time.time())))
            self.db.execute("DELETE FROM approved_users WHERE user_id=?", (user_id,))
            self.db.execute("DELETE FROM access_requests WHERE user_id=?", (user_id,))
            self.db.execute("DELETE FROM user_settings WHERE user_id=?", (user_id,))
            self.db.execute("DELETE FROM message_log WHERE user_id=?", (user_id,))
            self.db.execute("DELETE FROM prompts WHERE owner_id=?", (user_id,))
            self.db.execute("DELETE FROM playlist_batches WHERE requester_id=? OR owner_id=?", (user_id, user_id))
            self.db.execute("DELETE FROM jobs WHERE coalesce(requester_id,owner_id)=?", (user_id,))
        return files

    def deny_access(self, user_id: int) -> None:
        self.db.execute("UPDATE access_requests SET status='denied' WHERE user_id=? AND status='pending'",
                        (user_id,))
        self.db.commit()

    def settings(self, user_id: int) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM user_settings WHERE user_id=?", (user_id,)).fetchone()
        if row is None:
            return {"language": "ru", **self.DEFAULT_SETTINGS}
        return dict(row)

    def has_language(self, user_id: int) -> bool:
        return self.db.execute("SELECT 1 FROM user_settings WHERE user_id=?", (user_id,)).fetchone() is not None

    def set_language(self, user_id: int, language: str) -> None:
        if language not in {"ru", "en"}:
            raise ValueError("Unsupported language")
        self.db.execute("INSERT INTO user_settings(user_id,language) VALUES(?,?) "
                        "ON CONFLICT(user_id) DO UPDATE SET language=excluded.language", (user_id, language))
        self.db.commit()

    def toggle_setting(self, user_id: int, key: str) -> bool:
        if key not in self.SETTING_KEYS:
            raise ValueError("Unknown setting")
        self.db.execute("INSERT OR IGNORE INTO user_settings(user_id) VALUES(?)", (user_id,))
        self.db.execute(f"UPDATE user_settings SET {key}=1-{key} WHERE user_id=?", (user_id,))
        self.db.commit()
        return bool(self.settings(user_id)[key])

    def user_files(self, user_id: int, offset: int = 0, limit: int = 8,
                   kind: str = "all") -> list[sqlite3.Row]:
        kind_clause = ("AND selection LIKE 'audio:%'" if kind == "audio" else
                       "AND selection LIKE 'video:%'" if kind == "video" else "")
        return self.db.execute(
            "SELECT * FROM jobs WHERE COALESCE(requester_id, owner_id)=? "
            "AND status IN ('sent','link_only') " + kind_clause +
            " ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset),
        ).fetchall()

    def user_file_count(self, user_id: int, kind: str = "all") -> int:
        kind_clause = ("AND selection LIKE 'audio:%'" if kind == "audio" else
                       "AND selection LIKE 'video:%'" if kind == "video" else "")
        return int(self.db.execute(
            "SELECT count(*) FROM jobs WHERE COALESCE(requester_id, owner_id)=? "
            "AND status IN ('sent','link_only') " + kind_clause,
            (user_id,),
        ).fetchone()[0])

    def clear_user_files(self, user_id: int) -> list[Path]:
        rows = self.db.execute(
            "SELECT id,file_path FROM jobs WHERE COALESCE(requester_id, owner_id)=? "
            "AND status IN ('sent','link_only')", (user_id,)
        ).fetchall()
        paths = [Path(row["file_path"]) for row in rows if row["file_path"]]
        self.db.execute(
            "UPDATE jobs SET status='deleted', file_path=NULL, token=NULL, link_expires_at=NULL, "
            "delete_after=NULL, updated_at=? WHERE COALESCE(requester_id, owner_id)=? "
            "AND status IN ('sent','link_only')", (int(time.time()), user_id),
        )
        self.db.commit()
        return paths

    def next_queued(self) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()

    def queued_count(self) -> int:
        return int(self.db.execute("SELECT count(*) FROM jobs WHERE status='queued'").fetchone()[0])

    def expired_files(self, now: int) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM jobs WHERE file_path IS NOT NULL AND delete_after IS NOT NULL AND delete_after<=?", (now,)).fetchall()

    def by_token(self, token: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM jobs WHERE token=?", (token,)).fetchone()

    def recover(self) -> None:
        now = int(time.time())
        self.db.execute(
            "UPDATE jobs SET status='failed', error='Сервер был перезапущен во время обработки. Нажмите «Скачать заново».', updated_at=? WHERE status IN ('downloading','processing','uploading')",
            (now,),
        )
        self.db.commit()

    def remove_orphaned_job_dirs(self, root: Path) -> int:
        if not root.exists():
            return 0
        retained = {row["id"] for row in self.db.execute(
            "SELECT id FROM jobs WHERE file_path IS NOT NULL"
        )}
        removed = 0
        for entry in root.iterdir():
            if entry.name in retained:
                continue
            if entry.is_symlink():
                entry.unlink()
            elif entry.is_dir():
                shutil.rmtree(entry)
            elif entry.is_file():
                entry.unlink()
            else:
                continue
            removed += 1
        return removed

    def log_message(self, user_id: int, username: str | None, message_type: str, body: str) -> None:
        self.db.execute(
            "INSERT INTO message_log(user_id,username,message_type,body,created_at) VALUES(?,?,?,?,?)",
            (user_id, username, message_type, body[:2000], int(time.time())),
        )
        self.db.commit()

    def prune(self, now: int) -> None:
        cutoff = now - 30 * 86400
        self.db.execute("DELETE FROM message_log WHERE created_at < ?", (cutoff,))
        self.db.execute(
            "DELETE FROM message_log WHERE id NOT IN "
            "(SELECT id FROM message_log ORDER BY id DESC LIMIT 10000)"
        )
        self.db.execute(
            "DELETE FROM jobs WHERE updated_at < ? AND file_path IS NULL "
            "AND status IN ('sent','link_only','failed','cancelled','deleted','awaiting_selection','awaiting_clip_cache')",
            (cutoff,),
        )
        self.db.execute("DELETE FROM prompts WHERE created_at < ?", (now - 86400,))
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def message_stats(self) -> tuple[int, int, int]:
        row = self.db.execute(
            "SELECT count(DISTINCT user_id), count(*), sum(created_at>=?) FROM message_log",
            (int(time.time()) - 7 * 86400,),
        ).fetchone()
        return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)

    def recent_messages(self, offset: int = 0, limit: int = 8) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM message_log ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()

    def history_users(self, offset: int = 0, limit: int = 10) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT user_id, count(*) AS messages, max(created_at) AS last_at, max(id) AS last_id, "
            "(SELECT username FROM message_log latest WHERE latest.user_id=logs.user_id "
            "ORDER BY latest.id DESC LIMIT 1) AS username "
            "FROM message_log logs GROUP BY user_id ORDER BY last_id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()

    def admin_users(self, offset: int = 0, limit: int = 10) -> list[sqlite3.Row]:
        return self.db.execute(
            "WITH known AS ("
            " SELECT user_id FROM access_requests UNION SELECT user_id FROM approved_users"
            " UNION SELECT user_id FROM user_settings UNION SELECT user_id FROM message_log"
            " EXCEPT SELECT user_id FROM blocked_users"
            "), activity AS ("
            " SELECT user_id, count(*) AS messages, max(created_at) AS last_at"
            " FROM message_log GROUP BY user_id"
            ") SELECT known.user_id, COALESCE(r.username,"
            " (SELECT username FROM message_log m WHERE m.user_id=known.user_id"
            " ORDER BY m.id DESC LIMIT 1)) AS username, r.first_name,"
            " CASE WHEN a.user_id IS NOT NULL THEN 'approved'"
            " ELSE COALESCE(r.status, 'known') END AS status,"
            " COALESCE(activity.messages, 0) AS messages, activity.last_at"
            " FROM known LEFT JOIN access_requests r ON r.user_id=known.user_id"
            " LEFT JOIN approved_users a ON a.user_id=known.user_id"
            " LEFT JOIN activity ON activity.user_id=known.user_id"
            " ORDER BY COALESCE(activity.last_at, r.requested_at, a.approved_at, 0) DESC, known.user_id DESC"
            " LIMIT ? OFFSET ?", (limit, offset),
        ).fetchall()

    def history_for_user(self, user_id: int, offset: int = 0,
                         limit: int = 8) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM message_log WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset),
        ).fetchall()

    def remove_temp_files(self) -> int:
        rows = self.db.execute("SELECT id FROM jobs WHERE file_path IS NOT NULL").fetchall()
        self.db.execute(
            "UPDATE jobs SET status=CASE WHEN status IN ('link_only','failed','uploading') THEN 'deleted' ELSE status END, "
            "file_path=NULL, token=NULL, link_expires_at=NULL, delete_after=NULL, updated_at=? "
            "WHERE file_path IS NOT NULL",
            (int(time.time()),),
        )
        self.db.commit()
        return len(rows)

    def set_prompt(self, owner_id: int, action: str, job_id: str, options: dict[str, Any] | None = None) -> None:
        self.db.execute(
            "INSERT INTO prompts(owner_id,action,job_id,options,created_at) VALUES(?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET action=excluded.action,job_id=excluded.job_id,options=excluded.options,created_at=excluded.created_at",
            (owner_id, action, job_id, json.dumps(options or {}), int(time.time())),
        )
        self.db.commit()

    def pop_prompt(self, owner_id: int) -> sqlite3.Row | None:
        row = self.db.execute("SELECT * FROM prompts WHERE owner_id=?", (owner_id,)).fetchone()
        self.db.execute("DELETE FROM prompts WHERE owner_id=?", (owner_id,))
        self.db.commit()
        return row
