"""Playlist parsing, pagination, and durable batch progression."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123:TEST")
os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("DATA_DIR", tempfile.gettempdir())

from media_bot.app import playlist_screen
from media_bot.data.storage import Storage
from media_bot.media import yandex_music


class PlaylistTest(unittest.TestCase):
    def test_new_yandex_playlist_url_and_metadata(self):
        url = "https://music.yandex.ru/playlists/lk.1e5475f5-17b8-413d-8a46-8b8d7b8609a7?utm_source=web"
        self.assertEqual(yandex_music.playlist_reference(url),
                         "lk.1e5475f5-17b8-413d-8a46-8b8d7b8609a7")
        tracks = [SimpleNamespace(id=index, track=SimpleNamespace(
            title=f"Song {index}", artists=[SimpleNamespace(name="Artist")]))
            for index in range(1, 13)]
        fake_client = SimpleNamespace(init=lambda: SimpleNamespace(
            playlist=lambda _uuid: SimpleNamespace(title="Мой плейлист", tracks=tracks)))
        with patch.dict(os.environ, {"YANDEX_MUSIC_TOKEN": "test-token"}), \
             patch("yandex_music.Client", return_value=fake_client):
            info = yandex_music.playlist_metadata(url)
        self.assertEqual(info["track_count"], 12)
        self.assertEqual(info["tracks"][0], {"id": "1", "title": "Song 1", "artist": "Artist"})

        body, buttons = playlist_screen("a" * 32, info)
        self.assertIn("Треков: 12 · Страница 1/2", body)
        self.assertEqual(len([button for row in buttons.inline_keyboard for button in row
                              if button.callback_data and ":track:" in button.callback_data]), 10)
        body, buttons = playlist_screen("a" * 32, info, 1)
        self.assertIn("Страница 2/2", body)
        self.assertEqual(len([button for row in buttons.inline_keyboard for button in row
                              if button.callback_data and ":track:" in button.callback_data]), 2)

    def test_batch_progress_survives_storage_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.sqlite3"
            storage = Storage(path)
            info = {"kind": "yandex_playlist", "title": "Мой плейлист",
                    "tracks": [{"id": str(i), "title": f"Song {i}", "artist": "Artist"}
                               for i in range(1, 13)]}
            card_id = storage.add_card(1, "https://music.yandex.ru/playlists/lk.test", info["title"], info)
            batch_id = storage.start_playlist_batch(storage.get(card_id), "audio:mp3")
            self.assertIsNone(storage.start_playlist_batch(storage.get(card_id), "audio:m4a"))
            batch = storage.playlist_batch(batch_id)
            job_id = storage.add_playlist_job(batch, "https://music.yandex.ru/track/1",
                                              {"title": "Song 1"})
            storage.update(job_id, status="sent")
            storage.db.close()

            storage = Storage(path)
            batch = storage.playlist_batch(batch_id)
            self.assertEqual(batch["last_job_id"], job_id)
            self.assertEqual(batch["next_index"], 1)
            storage.advance_playlist_batch(batch_id, sent=True)
            batch = storage.playlist_batch(batch_id)
            self.assertEqual((batch["sent_count"], batch["failed_count"], batch["next_index"]),
                             (1, 0, 1))
            storage.advance_playlist_batch(batch_id, skipped=True)
            batch = storage.playlist_batch(batch_id)
            self.assertEqual((batch["failed_count"], batch["next_index"]), (1, 2))


if __name__ == "__main__":
    unittest.main()
