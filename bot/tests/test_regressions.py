"""Regression checks for public links and cleanup after interrupted downloads."""

from __future__ import annotations

import sys
import asyncio
import tempfile
import time
import unittest
import subprocess
import os
import json
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_bot.web.links import public_filename
from media_bot.media.kinescope import manifest_from_page
from media_bot.i18n import tr
from media_bot.media.downloader import download_media, estimated_size, limit_video_dimension, normalize_media_url
from media_bot.media.downloader import extract_metadata, MediaError, _best_thumbnail, video_from_cache
from yt_dlp.utils import DownloadError
from media_bot.media.filenames import audio_filename
from media_bot.media.ranges import parse_clip_range, split_timed_url
from media_bot.data.storage import Storage
from media_bot.media.url_validation import validate_platform_url
from media_bot.ops.error_log import prune_error_logs
from media_bot.ops.changelog import latest_entry
from media_bot.ops.notify import notification_payload
from media_bot.ops.bug_reports import BugReportStore
from media_bot.media import yandex_music
from media_bot.workers.metadata import _yandex_access_status
from yandex_auth import save_token
from media_bot.app import audio_output_title, available_file_limit, capacity_message, admin_buttons, description_split_at, MAX_JOB_BYTES, MIN_FREE_BYTES
import media_bot.app as app_module


class BotRegressions(unittest.TestCase):
    def test_video_cache_only_uses_full_unexpired_files_of_the_same_requester(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Storage(Path(directory) / "jobs.sqlite3")
            url = "https://youtu.be/12345678901"
            canonical = "https://www.youtube.com/watch?v=12345678901"
            info = {"webpage_url": canonical}
            clip = {**info, "_clip_range": [3, 5]}
            job_id = data.add_job(1, url, "Test", clip, "video:360", 1, requester_id=2)
            for requester, metadata, expiry in [(2, info, 9999999999), (3, info, 9999999999),
                                                (2, clip, 9999999999), (2, info, 1)]:
                cached_id = data.add_job(1, canonical, "Test", metadata, "video:720", 2, requester_id=requester)
                data.update(cached_id, status="sent", file_path=str(cached_id), delete_after=expiry)
            matches = data.cached_videos(data.get(job_id), clip)
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]["selection"], "video:720")

    def test_video_cache_cuts_original_file_and_skips_a_lower_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / "source.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=640x480:d=3",
                 "-c:v", "libx264", str(source)], check=True)
            output = folder / "output"
            output.mkdir()
            self.assertIsNone(video_from_cache(source, output, "video:720", (1, 2),
                                               1_000_000, True, None, None))
            result = video_from_cache(source, output, "video:360", (1, 2), 1_000_000, True, None, None)
            self.assertIsNotNone(result)
            actual = subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_entries", "stream=height:format=duration",
                 "-of", "json", str(result)])
            metadata = json.loads(actual)
            self.assertEqual(metadata["streams"][0]["height"], 360)
            self.assertAlmostEqual(float(metadata["format"]["duration"]), 1.0, delta=0.1)
            self.assertTrue(source.is_file())

    def test_clip_offers_different_cached_resolution_before_queueing(self):
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            data = Storage(data_dir / "jobs.sqlite3")
            url = "https://youtu.be/12345678901"
            source_id = data.add_job(1, url, "Video", {}, "video:720", 10)
            source = data_dir / "jobs" / source_id / "video.mp4"
            source.parent.mkdir(parents=True)
            source.touch()
            data.update(source_id, status="sent", file_path=str(source), delete_after=9999999999)
            clip = data.add_job(1, url, "Clip", {"_clip_range": [3, 5]}, "video:360", 11)
            fake_bot = SimpleNamespace(send_message=AsyncMock())
            with (
                patch.object(app_module, "storage", data, create=True),
                patch.object(app_module, "DATA_DIR", data_dir),
                patch.object(app_module, "bot", fake_bot, create=True),
                patch.object(app_module, "queue_event") as event,
                patch.object(app_module, "probe_cached_video", return_value={
                    "streams": [{"codec_type": "video", "width": 1280, "height": 720}],
                    "format": {"duration": "30"}}),
            ):
                asyncio.run(app_module.queue_clip_or_offer_cache(clip, "ru"))
            self.assertEqual(data.get(clip)["status"], "awaiting_clip_cache")
            rows = fake_bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([row[0].text for row in rows], ["Из кеша · 720p", "Скачать · 360p", "Отмена"])
            event.set.assert_not_called()

    def test_best_thumbnail_chooses_largest_resolution(self):
        info = {"thumbnail": "https://cdn.example.com/default.jpg", "thumbnails": [
            {"url": "https://cdn.example.com/small.jpg", "width": 320, "height": 180},
            {"url": "https://cdn.example.com/large.jpg", "width": 1080, "height": 1920},
            {"url": "https://cdn.example.com/invalid.jpg", "width": 0, "height": 0},
        ]}
        self.assertEqual(_best_thumbnail(info), "https://cdn.example.com/large.jpg")

    def test_latest_changelog_entry_uses_newest_version_not_first_heading(self):
        contents = "=== 2026.11.15.05.09 ===\nold\n\n=== 2026.11.15.20.00 ===\nnew\n"
        self.assertEqual(latest_entry(contents), ("2026.11.15.20.00", "new"))

    def test_deployment_notice_includes_direct_changelog_link(self):
        payload = notification_payload(
            "1", "done", show_changes=True,
            changelog_url="https://example.test/CHANGELOG.txt",
        )
        keyboard = json.loads(payload["reply_markup"])["inline_keyboard"]
        self.assertEqual(keyboard[0][0]["callback_data"], "changelog:latest")
        self.assertEqual(keyboard[1][0]["url"], "https://example.test/CHANGELOG.txt")

    def test_admin_delete_user_revokes_access_and_removes_user_records(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "bot.sqlite")
            storage.approve_user(222)
            storage.set_language(222, "en")
            storage.log_message(222, "user", "text", "hello")
            job = storage.add_job(222, "https://youtube.com/watch?v=abcdefghijk", "video",
                                  {"id": "abcdefghijk"}, "video:360", 1, requester_id=222)
            stored = Path(directory) / "jobs" / job / "video.mp4"
            stored.parent.mkdir(parents=True)
            stored.write_bytes(b"video")
            storage.update(job, status="sent", file_path=str(stored))
            files = storage.delete_user(222)
            self.assertEqual(files, [stored])
            self.assertTrue(storage.user_is_blocked(222))
            self.assertEqual(storage.admin_users(), [])
            self.assertEqual(storage.history_for_user(222), [])
            self.assertIsNone(storage.get(job))
            storage.db.close()

    def test_admin_delete_user_waits_for_active_download(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "bot.sqlite")
            job = storage.add_job(223, "https://youtube.com/watch?v=abcdefghijk", "video",
                                  {"id": "abcdefghijk"}, "video:360", 1, requester_id=223)
            storage.update(job, status="downloading")
            self.assertIsNone(storage.delete_user(223))
            self.assertFalse(storage.user_is_blocked(223))
            storage.db.close()

    def test_clip_range_supports_hour_timestamps(self):
        self.assertEqual(parse_clip_range("01:03:03-01:05:03"), (3783, 3903))
        self.assertEqual(parse_clip_range("1:03:03-1:05:03"), (3783, 3903))
        with self.assertRaises(ValueError):
            parse_clip_range("1:06:35-1:05:51")

    def test_timed_url_suffix(self):
        url = "https://www.youtube.com/watch?v=Hq4BDqiwETE"
        self.assertEqual(split_timed_url(f"{url} 0:35-1:11"), (url, (35, 71)))
        self.assertEqual(split_timed_url(url), (url, None))
        with self.assertRaises(ValueError):
            split_timed_url(f"{url} 0:35-1:99")

    def test_timed_clip_selects_video_or_best_audio_by_service(self):
        video = {"formats": [{"height": 360, "width": 640, "vcodec": "avc1", "acodec": "none"}]}
        audio = {"formats": [{"vcodec": "none", "acodec": "mp3", "abr": 320}]}
        self.assertEqual(app_module.timed_clip_selection(
            "https://www.youtube.com/watch?v=Hq4BDqiwETE", video), ("video:360", None))
        self.assertEqual(app_module.timed_clip_selection(
            "https://music.yandex.ru/track/123", audio), ("audio:mp3", 320))
        self.assertEqual(app_module.timed_clip_selection(
            "https://www.instagram.com/reel/Example/",
            {"formats": [{"vcodec": "h264", "acodec": "aac"}]}), ("video:best", None))

    def test_timed_video_is_reduced_to_360p(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "lavfi", "-i", "testsrc=size=640x480:rate=5",
                            "-t", "1", "-threads", "1", "-pix_fmt", "yuv420p", str(source)],
                           check=True, capture_output=True, timeout=30)
            target = limit_video_dimension(source, 360)
            result = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                     "stream=width,height", "-of", "json", str(target)],
                                    check=True, capture_output=True, text=True, timeout=30)
            stream = json.loads(result.stdout)["streams"][0]
            self.assertEqual((stream["width"], stream["height"]), (480, 360))

    def test_timed_url_queues_video_without_format_card(self):
        url = "https://www.youtube.com/watch?v=Hq4BDqiwETE"
        info = {"title": "Видео", "duration": 120, "formats": [
            {"height": 360, "width": 640, "vcodec": "avc1", "acodec": "none",
             "size": 900_000_000, "tbr": 600},
        ]}
        waiting = SimpleNamespace(message_id=99, edit_text=AsyncMock(), delete=AsyncMock())
        message = SimpleNamespace(text=f"{url} 0:35-1:11", message_id=42,
                                  chat=SimpleNamespace(type="private", id=1),
                                  from_user=SimpleNamespace(id=1), answer=AsyncMock(return_value=waiting))
        fake_storage = MagicMock()
        fake_storage.pop_prompt.return_value = None
        fake_storage.queued_count.return_value = 0
        fake_storage.settings.return_value = {"language": "ru"}
        fake_storage.add_job.return_value = "clip-job"
        fake_storage.get.return_value = {"selection": "video:360", "metadata": '{"_clip_range":[35,71]}'}
        with patch.object(app_module, "storage", fake_storage, create=True), \
             patch.object(app_module, "chat_allowed", return_value=True), \
             patch.object(app_module, "maintenance_active", return_value=False), \
             patch.object(app_module, "disk_critical", return_value=False), \
             patch.object(app_module, "fetch_metadata", new=AsyncMock(return_value=info)), \
             patch.object(app_module, "change_status", new=AsyncMock()), \
             patch.object(app_module, "available_file_limit", return_value=1_000_000_000), \
             patch.object(app_module, "queue_event") as event:
            asyncio.run(app_module.receive_url(message))
        args = fake_storage.add_job.call_args.args
        self.assertEqual(args[4], "video:360")
        self.assertEqual(args[3]["_clip_range"], [35, 71])
        self.assertEqual(args[3]["duration"], 36)
        self.assertEqual(args[3]["_clip_max_dimension"], 360)
        self.assertIsNone(args[3]["formats"][0]["size"])
        event.set.assert_called_once()

    def test_yandex_timed_clip_keeps_best_source_bitrate(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            variant = SimpleNamespace(bitrate_in_kbps=320, get_direct_link=lambda timeout: "https://music.example/audio")
            track = SimpleNamespace(duration_ms=120_000)

            def stream(_url, target, *_args):
                target.write_bytes(b"complete source")

            def media_command(args, **_kwargs):
                if args[0] == "ffprobe":
                    return SimpleNamespace(stdout="120\n")
                Path(args[-1]).write_bytes(b"clip")
                return SimpleNamespace(stdout="")

            with patch.object(yandex_music, "_track", return_value=track), \
                 patch.object(yandex_music, "_full_mp3_variants", return_value=[variant]), \
                 patch.object(yandex_music, "_download_stream", side_effect=stream), \
                 patch.object(yandex_music.shutil, "disk_usage", return_value=SimpleNamespace(free=10**9)), \
                 patch.object(yandex_music.subprocess, "run", side_effect=media_command) as run:
                result = yandex_music.download("https://music.yandex.ru/track/1", "audio:mp3",
                                               folder, 10**8, 10**7, 10**8, clip_range=(35, 71))
            self.assertEqual(result.name, "yandex-clip.mp3")
            self.assertFalse((folder / "yandex-source.mp3").exists())
            self.assertIn("320k", run.call_args.args[0])
            self.assertEqual(run.call_args.args[0][run.call_args.args[0].index("-t") + 1], "36")

    def test_timed_yandex_url_queues_mp3(self):
        url = "https://music.yandex.ru/track/1"
        info = {"title": "Песня", "duration": 120,
                "formats": [{"vcodec": "none", "acodec": "mp3", "abr": 320,
                             "size": 5_000_000}]}
        waiting = SimpleNamespace(message_id=99, edit_text=AsyncMock(), delete=AsyncMock())
        message = SimpleNamespace(text=f"{url} 0:35-1:11", message_id=42,
                                  chat=SimpleNamespace(type="private", id=1),
                                  from_user=SimpleNamespace(id=1), answer=AsyncMock(return_value=waiting))
        fake_storage = MagicMock()
        fake_storage.pop_prompt.return_value = None
        fake_storage.queued_count.return_value = 0
        fake_storage.settings.return_value = {"language": "ru"}
        fake_storage.add_job.return_value = "clip-job"
        fake_storage.get.return_value = {"selection": "audio:mp3"}
        with patch.object(app_module, "storage", fake_storage, create=True), \
             patch.object(app_module, "chat_allowed", return_value=True), \
             patch.object(app_module, "maintenance_active", return_value=False), \
             patch.object(app_module, "disk_critical", return_value=False), \
             patch.object(app_module, "fetch_metadata", new=AsyncMock(return_value=info)), \
             patch.object(app_module, "change_status", new=AsyncMock()), \
             patch.object(app_module, "available_file_limit", return_value=1_000_000_000):
            asyncio.run(app_module.receive_url(message))
        args = fake_storage.add_job.call_args.args
        self.assertEqual(args[4], "audio:mp3")
        self.assertEqual(args[3]["_mp3_quality"], 320)
        self.assertEqual(args[3]["_clip_range"], [35, 71])

    def test_instagram_metadata_retries_three_times_with_status(self):
        waiting = SimpleNamespace(edit_text=AsyncMock())
        failure = MediaError("Instagram не отдал данные ролика.", code="instagram_retryable")
        with patch.object(app_module, "_fetch_metadata_locked",
                          new=AsyncMock(side_effect=[failure, failure, {"id": "reel"}])) as fetch, \
             patch.object(app_module.asyncio, "sleep", new=AsyncMock()) as sleep:
            result = asyncio.run(app_module.fetch_metadata(
                "https://www.instagram.com/reel/Example/", waiting, "ru"))
        self.assertEqual(result, {"id": "reel"})
        self.assertEqual(fetch.await_count, 3)
        self.assertEqual(sleep.await_count, 2)
        self.assertIsNone(fetch.await_args_list[0].args[3])
        self.assertIsNotNone(fetch.await_args_list[1].args[3])
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [20, 40])
        self.assertIn("2 из 3 через 20 секунд", waiting.edit_text.await_args_list[0].args[0])
        self.assertIn("3 из 3 через 40 секунд", waiting.edit_text.await_args_list[1].args[0])

    def test_instagram_final_429_error_is_shown_to_user(self):
        failure = MediaError("Instagram не отдал данные ролика. Попробуйте позже.",
                             diagnostic="HTTP Error 429: Too Many Requests",
                             code="instagram_retryable")
        with patch.object(app_module, "_fetch_metadata_locked",
                          new=AsyncMock(side_effect=[failure, failure, failure])), \
             patch.object(app_module.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(MediaError) as raised:
                asyncio.run(app_module.fetch_metadata("https://www.instagram.com/reel/Example/"))
        self.assertEqual(str(raised.exception),
                         "Instagram не отдал данные ролика. Попробуйте позже.\n--\nHTTP 429 Too Many Requests")

    def test_instagram_login_error_is_not_retried(self):
        failure = MediaError("Нужен вход в аккаунт")
        with patch.object(app_module, "_fetch_metadata_locked",
                          new=AsyncMock(side_effect=failure)) as fetch, \
             patch.object(app_module.asyncio, "sleep", new=AsyncMock()) as sleep:
            with self.assertRaises(MediaError):
                asyncio.run(app_module.fetch_metadata(
                    "https://www.instagram.com/stories/example/123/"))
        self.assertEqual(fetch.await_count, 1)
        sleep.assert_not_awaited()

    def test_completed_video_edit_opens_clip_flow(self):
        info = {"formats": [{"width": 640, "height": 360, "vcodec": "h264", "acodec": "aac", "ext": "mp4"}]}
        row = {"owner_id": 1, "requester_id": 1, "status": "sent",
               "selection": "video:360", "metadata": json.dumps(info)}
        fake_storage = SimpleNamespace(get=lambda _job_id: row,
                                       settings=lambda _user_id: {"language": "ru"},
                                       set_prompt=MagicMock())
        message = SimpleNamespace(chat=SimpleNamespace(id=1), answer=AsyncMock())
        query = SimpleNamespace(data="videoedit:job1", from_user=SimpleNamespace(id=1),
                                message=message, answer=AsyncMock())
        with patch.object(app_module, "storage", fake_storage, create=True), \
             patch.object(app_module, "callback_allowed", return_value=True):
            asyncio.run(app_module.video_edit_button(query))
            self.assertTrue(message.answer.await_args.kwargs["reply_markup"].inline_keyboard)
            query.data = "clipfmt:job1:v360"
            asyncio.run(app_module.request_clip_range(query))
        self.assertEqual(fake_storage.set_prompt.call_args.args[:3], (1, "clip_range", "job1"))
        self.assertEqual(fake_storage.set_prompt.call_args.args[3]["selection"], "video:360")

    def test_access_approval_shows_saved_name_and_username(self):
        fake_storage = SimpleNamespace(
            access_status=lambda _user_id: "pending",
            access_request=lambda _user_id: {"first_name": "Имя <Тест>", "username": "example_user"},
            approve_user=MagicMock(),
        )
        message = SimpleNamespace(chat=SimpleNamespace(type="private"), edit_text=AsyncMock())
        query = SimpleNamespace(data="access:approve:123", from_user=SimpleNamespace(id=1),
                                message=message, answer=AsyncMock())
        with patch.object(app_module, "storage", fake_storage, create=True), \
             patch.object(app_module, "bot", SimpleNamespace(send_message=AsyncMock()), create=True), \
             patch.object(app_module, "is_owner", return_value=True), \
             patch.object(app_module, "APPROVED_USER_IDS", set()):
            asyncio.run(app_module.access_decision_callback(query))
        self.assertEqual(message.edit_text.await_args.args[0],
                         "Доступ одобрен для Имя &lt;Тест&gt; (@example_user) (ID 123).")
        self.assertEqual(message.edit_text.await_args.kwargs["parse_mode"], "HTML")

    def test_instagram_metadata_retries_with_browser_client(self):
        first = MagicMock()
        first.__enter__.return_value.extract_info.side_effect = DownloadError("temporary API refusal")
        second = MagicMock()
        second.__enter__.return_value.extract_info.return_value = {
            "id": "DfhmcZcIzjw", "title": "Reel", "formats": []}
        with patch("media_bot.media.downloader.socket.getaddrinfo", return_value=[
                (None, None, None, None, ("8.8.8.8", 443))]), \
             patch("media_bot.media.downloader.yt_dlp.YoutubeDL", side_effect=[first, second]) as ytdl:
            info = extract_metadata("https://www.instagram.com/reel/DfhmcZcIzjw/")
        self.assertEqual(info["id"], "DfhmcZcIzjw")
        self.assertEqual(ytdl.call_args_list[1].args[0]["impersonate"].client, "chrome")

    def test_instagram_failure_keeps_both_attempts_in_diagnostic(self):
        first = MagicMock()
        first.__enter__.return_value.extract_info.side_effect = DownloadError("first refusal")
        second = MagicMock()
        second.__enter__.return_value.extract_info.side_effect = DownloadError("second refusal")
        with patch("media_bot.media.downloader.socket.getaddrinfo", return_value=[
                (None, None, None, None, ("8.8.8.8", 443))]), \
             patch("media_bot.media.downloader.yt_dlp.YoutubeDL", side_effect=[first, second]):
            with self.assertRaises(MediaError) as raised:
                extract_metadata("https://www.instagram.com/reel/DfhmcZcIzjw/")
        self.assertIn("first refusal", raised.exception.diagnostic)
        self.assertIn("second refusal", raised.exception.diagnostic)

    def test_instagram_story_login_error_is_specific(self):
        first = MagicMock()
        first.__enter__.return_value.extract_info.side_effect = DownloadError("You need to log in")
        second = MagicMock()
        second.__enter__.return_value.extract_info.side_effect = DownloadError("You need to log in")
        with patch("media_bot.media.downloader.socket.getaddrinfo", return_value=[
                (None, None, None, None, ("8.8.8.8", 443))]), \
             patch("media_bot.media.downloader.yt_dlp.YoutubeDL", side_effect=[first, second]):
            with self.assertRaises(MediaError) as raised:
                extract_metadata("https://www.instagram.com/stories/piano.skill/4027359548557527039/")
        self.assertIn("нужен вход в аккаунт", str(raised.exception))
        self.assertIn("You need to log in", raised.exception.diagnostic)

    def test_audio_caption_keeps_metadata_without_video_description(self):
        info = {"webpage_url": "https://example.com/video", "thumbnail": "https://cdn.example.com/full.jpg",
                "upload_date": "20260320",
                "duration": 172, "view_count": 685700, "like_count": 35200,
                "comment_count": 1500, "channel_follower_count": 18700,
                "description": "Barajatr is out now\nDirected by someone"}
        row = {"metadata": json.dumps(info), "requester_id": 1, "owner_id": 1,
               "selection": "audio:m4a", "title": "dudeontheguitar x dododowson - Barajatr",
               "url": "https://example.com/video"}
        fake_storage = SimpleNamespace(settings=lambda _user_id: {
            "hide_title": 0, "hide_meta": 0, "hide_description": 0,
            "collapse_description": 0})
        with patch.object(app_module, "storage", fake_storage, create=True):
            caption, rest = app_module.result_caption(row, int(2.7 * 1024**2))
            video_caption, video_rest = app_module.result_caption(
                {**row, "selection": "video:720"}, int(2.7 * 1024**2))
        self.assertIn("Mar 20, 2026 · 00:02:52", caption)
        self.assertIn("35.2K likes · 1.5K comments", caption)
        self.assertIn("<code>example.com → Telegram</code>", caption)
        self.assertIn('<a href="https://cdn.example.com/full.jpg">#</a>', caption)
        self.assertNotIn("685.7K views", caption)
        self.assertNotIn("18.7K subscribers", caption)
        self.assertIn("<i>M4A [2.7 МБ]</i>", caption)
        self.assertNotIn("Barajatr is out now", caption)
        self.assertEqual(rest, "")
        self.assertIn("Barajatr is out now", video_caption + video_rest)
        self.assertNotIn("Ссылка на файл", video_caption)

        with patch.object(app_module, "storage", fake_storage, create=True):
            clip_caption, clip_rest = app_module.result_caption(
                {**row, "selection": "video:720", "title": "Barajatr [00:35–01:11]",
                 "metadata": json.dumps({**info, "_clip_range": [35, 71], "duration": 36})},
                int(2.7 * 1024**2))
        self.assertIn("Barajatr [00:35–01:11]", clip_caption)
        self.assertIn("00:00:36", clip_caption)
        self.assertNotIn("Barajatr is out now", clip_caption)
        self.assertEqual(clip_rest, "")

    def test_youtube_source_line_is_plain_text(self):
        info = {"webpage_url": "https://www.youtube.com/watch?v=Hq4BDqiwETE",
                "_clip_range": [35, 71], "duration": 36}
        row = {"metadata": json.dumps(info), "requester_id": 1, "owner_id": 1,
               "selection": "video:360", "title": "Видео [00:35–01:11]", "url": info["webpage_url"]}
        fake_storage = SimpleNamespace(settings=lambda _user_id: {
            "hide_title": 0, "hide_meta": 0, "hide_description": 0,
            "collapse_description": 0})
        with patch.object(app_module, "storage", fake_storage, create=True):
            caption, _ = app_module.result_caption(row, 2_000_000)
        self.assertIn("\nYouTube → Telegram\n", caption)
        self.assertNotIn("<code>YouTube → Telegram</code>", caption)
        with patch.object(app_module, "storage", fake_storage, create=True):
            long_caption, _ = app_module.result_caption(
                {**row, "title": "Очень длинное название " * 12 + "[00:35–01:11]"}, 2_000_000)
        self.assertIn("[00:35–01:11]", long_caption)
        status_row = {**row, "status": "downloading", "status_message_id": None}
        fake_storage = SimpleNamespace(get=lambda _job_id: status_row,
                                       update=MagicMock(), settings=fake_storage.settings)
        fake_bot = SimpleNamespace(send_message=AsyncMock(
            return_value=SimpleNamespace(message_id=10)))
        with patch.object(app_module, "storage", fake_storage, create=True), \
             patch.object(app_module, "bot", fake_bot, create=True), \
             patch.object(app_module, "is_owner", return_value=True):
            asyncio.run(app_module.change_status("job", "В очереди", force=True))
        self.assertFalse(any(entity.type == "code" for entity in
                             fake_bot.send_message.await_args.kwargs["entities"]))

    def test_video_chapters_are_plain_timestamps_and_keep_the_source_title_link(self):
        url = "https://www.youtube.com/watch?v=Hq4BDqiwETE"
        row = {"metadata": json.dumps({"description": "04:57 - Глава & детали", "webpage_url": url}),
               "requester_id": 1, "owner_id": 1, "selection": "video:360", "title": "Видео", "url": url}
        fake_storage = SimpleNamespace(settings=lambda _user_id: {
            "hide_title": 0, "hide_meta": 0, "hide_description": 0, "collapse_description": 0})
        with patch.object(app_module, "storage", fake_storage, create=True):
            caption, _ = app_module.result_caption(row, 2_000_000)
            document_caption, _ = app_module.result_caption(row, 2_000_000, video_document=True)
        self.assertIn(f'<a href="{url}">', caption)
        self.assertIn("04:57 - Глава &amp; детали", caption)
        self.assertNotIn("t=297s", caption)
        self.assertIn("t=297s", document_caption)

    def test_youtube_bot_gate_has_specific_download_error(self):
        ydl = MagicMock()
        ydl.__enter__.return_value.extract_info.side_effect = DownloadError(
            "Sign in to confirm you're not a bot")
        with tempfile.TemporaryDirectory() as directory, \
             patch("media_bot.media.downloader.yt_dlp.YoutubeDL", return_value=ydl):
            with self.assertRaises(MediaError) as raised:
                download_media("https://www.youtube.com/watch?v=Hq4BDqiwETE", "video:360",
                               Path(directory), 10**8, 10**7, 10**8,
                               lambda *_: None, lambda: False, clip_range=(35, 71))
        self.assertIn("подтверждение входа", str(raised.exception))

    def test_admin_users_include_pending_approved_and_message_only_users(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = Storage(Path(directory) / "bot.sqlite")
            storage.request_access(101, "pending_user", "Pending")
            storage.request_access(102, "approved_user", "Approved")
            storage.approve_user(102)
            storage.db.execute(
                "INSERT INTO message_log(user_id,username,message_type,body,created_at) VALUES(?,?,?,?,?)",
                (103, "message_user", "text", "hello", int(time.time())),
            )
            storage.db.commit()
            rows = {row["user_id"]: row for row in storage.admin_users()}
            self.assertEqual(rows[101]["status"], "pending")
            self.assertEqual(rows[102]["status"], "approved")
            self.assertEqual(rows[103]["username"], "message_user")
            self.assertEqual(rows[103]["messages"], 1)
            self.assertEqual(len(storage.admin_users(0, 2)), 2)

    def test_maintenance_notice_only_for_download_request(self):
        message = SimpleNamespace(
            chat=SimpleNamespace(type="private", id=1),
            from_user=SimpleNamespace(id=1),
            text="https://example.com/video", answer=AsyncMock(),
        )
        fake_storage = SimpleNamespace(settings=lambda _user_id: {"language": "ru"})
        with patch.object(app_module, "storage", fake_storage, create=True), \
             patch.object(app_module, "maintenance_active", return_value=True):
            asyncio.run(app_module.receive_url(message))
        message.answer.assert_awaited_once_with(tr("ru", "maintenance_download"))

    def test_yandex_access_status_distinguishes_refusal_from_other_network_errors(self):
        for status in (401, 403, 451):
            error = RuntimeError("metadata failed")
            error.__cause__ = RuntimeError(f"Unavailable ({status}): response")
            self.assertEqual(_yandex_access_status(error), str(status))
        error = RuntimeError("metadata failed")
        error.__cause__ = RuntimeError("Too Many Requests (429): response")
        self.assertIsNone(_yandex_access_status(error))

    def test_yandex_access_alert_is_limited_to_once_per_day(self):
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        fake_storage = SimpleNamespace(settings=lambda _user_id: {"language": "ru"})
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(app_module, "bot", fake_bot, create=True), \
                 patch.object(app_module, "storage", fake_storage, create=True), \
                 patch.object(app_module, "OWNER_ID", 1), \
                 patch.object(app_module, "YANDEX_ACCESS_ALERT_FILE", Path(directory) / "alert"):
                asyncio.run(app_module.notify_yandex_access_problem())
                asyncio.run(app_module.notify_yandex_access_problem())
        fake_bot.send_message.assert_awaited_once()

    def test_bug_report_photo_is_saved_as_open_ticket(self):
        with tempfile.TemporaryDirectory() as directory:
            store = BugReportStore(Path(directory) / "bugreports")
            message = SimpleNamespace(
                chat=SimpleNamespace(type="private", id=1),
                from_user=SimpleNamespace(id=1),
                caption="Повторяется прогресс #bugreport",
                photo=[SimpleNamespace(file_id="photo-id", file_size=5)],
                document=None,
                message_id=25,
                answer=AsyncMock(),
            )

            async def download(_file_id, destination):
                Path(destination).write_bytes(b"image")

            fake_bot = SimpleNamespace(download=AsyncMock(side_effect=download))
            fake_storage = SimpleNamespace(settings=lambda _user_id: {"language": "ru"})
            with patch.object(app_module, "bug_reports", store), \
                 patch.object(app_module, "storage", fake_storage, create=True), \
                 patch.object(app_module, "bot", fake_bot, create=True), \
                 patch.object(app_module, "OWNER_ID", 1):
                asyncio.run(app_module.receive_bug_report_media(message))
            report = store.list("open")[0]
            self.assertEqual(report["ticket"], "BR-000001")
            self.assertEqual(store.description(1), "Повторяется прогресс")
            self.assertEqual((store.folder(1) / "screenshot.jpg").read_bytes(), b"image")
            self.assertIn("BR-000001", message.answer.await_args.args[0])

    def test_bug_report_photo_needs_only_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            store = BugReportStore(Path(directory) / "bugreports")
            message = SimpleNamespace(
                chat=SimpleNamespace(type="private", id=1),
                from_user=SimpleNamespace(id=1), caption="#bugreport",
                photo=[SimpleNamespace(file_id="photo-id", file_size=5)], document=None,
                message_id=26, answer=AsyncMock(),
            )

            async def download(_file_id, destination):
                Path(destination).write_bytes(b"image")

            fake_bot = SimpleNamespace(download=AsyncMock(side_effect=download))
            fake_storage = SimpleNamespace(settings=lambda _user_id: {"language": "ru"})
            with patch.object(app_module, "bug_reports", store), \
                 patch.object(app_module, "storage", fake_storage, create=True), \
                 patch.object(app_module, "bot", fake_bot, create=True), \
                 patch.object(app_module, "OWNER_ID", 1):
                asyncio.run(app_module.receive_bug_report_media(message))
                heading, listing = app_module.bug_report_list_screen("ru", "active", 0)
            self.assertEqual(store.description(1), "")
            self.assertIn("BR-000001", message.answer.await_args.args[0])
            self.assertIn("Без описания", listing.inline_keyboard[0][0].text)

    def test_bug_report_list_shows_status_emoji(self):
        with tempfile.TemporaryDirectory() as directory:
            store = BugReportStore(Path(directory) / "bugreports")
            for status in ("open", "in_progress", "closed"):
                report = store.create_pending(status, chat_id=1, message_id=1)
                (store.folder(report["number"]) / "screenshot.jpg").write_bytes(b"image")
                store.finalize(report["number"], "screenshot.jpg")
                store.set_status(report["number"], status)
            with patch.object(app_module, "bug_reports", store):
                _, listing = app_module.bug_report_list_screen("ru", "all", 0)
            labels = [row[0].text for row in listing.inline_keyboard[:3]]
        self.assertTrue(any(label.startswith("🔴 ") for label in labels))
        self.assertTrue(any(label.startswith("🟡 ") for label in labels))
        self.assertTrue(any(label.startswith("✅ ") for label in labels))

    def test_admin_bug_report_view_has_status_controls(self):
        with tempfile.TemporaryDirectory() as directory:
            store = BugReportStore(Path(directory) / "bugreports")
            report = store.create_pending("Прогресс дублируется", chat_id=1, message_id=2)
            (store.folder(1) / "screenshot.jpg").write_bytes(b"image")
            store.finalize(report["number"], "screenshot.jpg")
            with patch.object(app_module, "bug_reports", store):
                heading, listing = app_module.bug_report_list_screen("ru", "active", 0)
                detail = app_module.bug_report_detail_screen("ru", 1, "active", 0)
            self.assertIn("Открыто: 1", heading)
            self.assertIn("BR-000001", listing.inline_keyboard[0][0].text)
            self.assertIsNotNone(detail)
            callbacks = [button.callback_data for row in detail[1].inline_keyboard for button in row]
            self.assertIn("adm:bug_set:1:in_progress:active:0", callbacks)
            self.assertIn("adm:bug_set:1:closed:active:0", callbacks)
            self.assertIn("adm:bug_photo:1", callbacks)

    def test_extra_description_replies_to_original_video(self):
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(app_module, "bot", fake_bot, create=True):
            asyncio.run(app_module.send_description_continuation(123, "04:57 - Глава\n" + "слово " * 850, 456))
        self.assertGreater(len(fake_bot.send_message.await_args_list), 1)
        for call in fake_bot.send_message.await_args_list:
            self.assertEqual(call.args[0], 123)
            self.assertEqual(call.kwargs["reply_parameters"].message_id, 456)
        self.assertTrue(fake_bot.send_message.await_args_list[0].args[1].startswith("04:57 - Глава"))

    def test_long_description_keeps_next_timing_line_together(self):
        description = "Первый абзац\n11:00 Почему это случилось\n12:30 Следующая тема"
        cut = description_split_at(description, 20)
        self.assertEqual(description[:cut].rstrip(), "Первый абзац")
        self.assertTrue(description[cut:].startswith("11:00 Почему"))

    def test_long_video_description_moves_timestamps_into_caption_for_in_telegram_seeking(self):
        promo = "\n".join(f"Рекламная ссылка {i} — https://example.com/promo-{i}" for i in range(18))
        chapters = "\n".join([
            "00:00 Ох уж эта Нефть",
            "10:32 Божественная интеграция",
            "13:22 Глава 1. Патент US 11.203",
            "30:02 Мегабожественная интеграция",
            "01:22:32 Глава 4. Фактор боли",
            "04:31:53 Глава 9. Перевернуть стол",
        ])
        footer = "11.59. Реклама. Рекламодатель ПАО Сбербанк."
        description = f"{promo}\n\n{chapters}\n\n{footer}"
        url = "https://www.youtube.com/watch?v=Hq4BDqiwETE"
        row = {"metadata": json.dumps({"description": description, "webpage_url": url}),
               "requester_id": 1, "owner_id": 1, "selection": "video:360", "title": "Видео", "url": url}
        fake_storage = SimpleNamespace(settings=lambda _user_id: {
            "hide_title": 0, "hide_meta": 0, "hide_description": 0, "collapse_description": 0})
        with patch.object(app_module, "storage", fake_storage, create=True):
            caption, rest = app_module.result_caption(row, 2_000_000)
        for stamp in ("00:00 Ох уж эта Нефть", "30:02 Мегабожественная интеграция", "04:31:53 Глава 9. Перевернуть стол"):
            self.assertIn(stamp, caption)
            self.assertNotIn(stamp, rest)
        self.assertIn("Рекламная ссылка 0", rest)
        self.assertIn(footer, rest)
        self.assertNotIn("Рекламная ссылка 0", caption)

    def test_split_description_preserves_order_when_timestamps_already_fit(self):
        description = "00:00 Начало\n05:10 Середина\n\n" + ("Длинное описание. " * 40)
        first, rest = app_module.split_description_for_caption(description, 120, prioritize_timestamps=True)
        self.assertTrue(first.startswith("00:00 Начало\n05:10 Середина\n\nДлинное описание."))
        self.assertIn("Длинное описание.", rest)

    def test_split_description_splits_overflowing_timestamps_on_line_boundary(self):
        timings = [f"{i:02d}:00 Глава номер {i}" for i in range(10)]
        description = "Вступление " * 20 + "\n" + "\n".join(timings)
        first, rest = app_module.split_description_for_caption(description, 60, prioritize_timestamps=True)
        self.assertEqual(first, "\n".join(timings[:3]))
        self.assertTrue(rest.startswith("\n".join(timings[3:])))
        self.assertIn("Вступление", rest)

    def test_status_reports_active_transcription_and_download_work(self):
        with patch.object(app_module, "current_job", None), \
             patch.dict(app_module.active_external_tasks, {}, clear=True):
            self.assertEqual(app_module.active_work_label(), "нет")
            app_module.active_external_tasks["transcription"] = "распознавание (Видео)"
            self.assertEqual(app_module.active_work_label(), "распознавание (Видео)")
        with patch.object(app_module, "current_job", "job42"), \
             patch.dict(app_module.active_external_tasks, {"transcription": "распознавание (Видео)"}, clear=True):
            self.assertEqual(app_module.active_work_label(), "job42, распознавание (Видео)")

    def test_yandex_admin_button_uses_short_status_in_both_languages(self):
        for language, connected, disconnected in (
            ("ru", "🎵 Яндекс Музыка · подключена", "🎵 Яндекс Музыка · не подключена"),
            ("en", "🎵 Yandex Music · connected", "🎵 Yandex Music · not connected"),
        ):
            with patch.dict(os.environ, {"YANDEX_MUSIC_TOKEN": "test-token"}):
                self.assertIn(connected, [button.text for row in admin_buttons(language).inline_keyboard for button in row])
            with patch.dict(os.environ, {"YANDEX_MUSIC_TOKEN": ""}):
                self.assertIn(disconnected, [button.text for row in admin_buttons(language).inline_keyboard for button in row])

    def test_download_capacity_distinguishes_file_limit_from_disk_reserve(self):
        configured = available_file_limit(MAX_JOB_BYTES + MIN_FREE_BYTES + 1)
        self.assertEqual(configured, MAX_JOB_BYTES)
        self.assertIn("по настройке сервера", capacity_message(configured + 1, configured))
        disk_limited = available_file_limit(MIN_FREE_BYTES + 500 * 1024**2)
        self.assertEqual(disk_limited, 500 * 1024**2)
        self.assertIn("с учётом резерва диска", capacity_message(disk_limited + 1, disk_limited))

    def test_audio_filenames_transliterate_title_and_do_not_add_codec_digits(self):
        self.assertEqual(audio_filename("Туган тел", ".mp3"), "Tugan_tel.mp3")
        self.assertEqual(audio_filename("Туган тел", ".m4a"), "Tugan_tel.m4a")

    def test_audio_output_title_uses_artist_track_format_once(self):
        row = {"title": "Лучшая девушка в СССР", "selection": "audio:m4a"}
        info = {"channel": "Messer Fur Frau Muller"}
        self.assertEqual(audio_output_title(row, info),
                         "Messer Fur Frau Muller - Лучшая девушка в СССР")
        row["title"] = "Messer Fur Frau Muller - Лучшая девушка в СССР"
        self.assertEqual(audio_output_title(row, info),
                         "Messer Fur Frau Muller - Лучшая девушка в СССР")

    def test_audio_reedit_replaces_previous_compact_range(self):
        row = {"title": "Антоха МС - БРЕХНЯ (МУЗ.ЛИТ) – [0114-0129m]"}
        info = {"_audio_edit": {"start": 74, "end": 89}}
        self.assertEqual(audio_output_title(row, info),
                         "Антоха МС - БРЕХНЯ (МУЗ.ЛИТ) – [0114-0129m]")

    def test_yandex_card_and_download_status_show_artist_before_track(self):
        info = {"title": "Драма (песня из к/ф «Сегодня, завтра, навсегда»)",
                "channel": "Grisha Urgant", "duration": 242,
                "webpage_url": "https://music.yandex.ru/track/1", "formats": []}
        expected = "Grisha Urgant - Драма (песня из к/ф «Сегодня, завтра, навсегда»)"
        card = app_module.card_text(info)
        self.assertIn(expected, card)
        self.assertEqual(card.count("Grisha Urgant"), 1)
        row = {"title": info["title"], "metadata": json.dumps(info), "selection": "audio:mp3",
               "requester_id": 1, "owner_id": 1, "url": info["webpage_url"],
               "status": "downloading", "status_message_id": None}
        fake_storage = SimpleNamespace(get=lambda _job_id: row, update=MagicMock())
        fake_bot = SimpleNamespace(send_message=AsyncMock(
            return_value=SimpleNamespace(message_id=10)))
        with patch.object(app_module, "storage", fake_storage, create=True), \
             patch.object(app_module, "bot", fake_bot, create=True), \
             patch.object(app_module, "is_owner", return_value=True):
            asyncio.run(app_module.change_status("job", f"{info['title']}\n\nФормат: MP3\nСкачивание", force=True))
        args, kwargs = fake_bot.send_message.await_args
        self.assertTrue(args[1].startswith(expected + "\nЯндекс Музыка → Telegram\n\nФормат: MP3"))
        self.assertEqual(kwargs["entities"][0].length,
                         len(expected.encode("utf-16-le")) // 2)
        self.assertFalse(any(entity.type == "code" for entity in kwargs["entities"]))

    def test_card_links_hash_to_preview_and_hides_author_and_views(self):
        info = {"title": "Пост", "webpage_url": "https://www.instagram.com/reel/abc/",
                "thumbnail": "https://cdn.example.com/large.jpg", "view_count": 1234,
                "channel": "Автор", "channel_follower_count": 9999,
                "formats": [{"height": 720, "width": 1280, "vcodec": "h264",
                             "acodec": "aac", "ext": "mp4", "filesize": 1000}]}
        card = app_module.card_text(info)
        self.assertIn('<a href="https://cdn.example.com/large.jpg">#</a>', card)
        self.assertNotIn("views", card)
        self.assertNotIn("Автор", card)
        self.assertNotIn("subscribers", card)

    def test_twitch_card_only_offers_timed_clip(self):
        info = {"webpage_url": "https://www.twitch.tv/videos/2933626360",
                "formats": [{"height": 720, "width": 1280, "vcodec": "h264",
                             "acodec": "aac", "ext": "mp4"}]}
        buttons = app_module.card_buttons("twitch-job", info)
        self.assertEqual(len(buttons.inline_keyboard), 1)
        self.assertEqual(buttons.inline_keyboard[0][0].callback_data, "clip:twitch-job")

    def test_yandex_download_stream_writes_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "track.mp3"
            response = MagicMock()
            response.status_code = 200
            response.headers = {"Content-Length": "6"}
            response.iter_content.return_value = iter([b"abc", b"def"])
            session = MagicMock()
            session.get.return_value.__enter__.return_value = response
            session.__enter__.return_value = session
            events = []
            with patch.object(yandex_music.requests, "Session", return_value=session), \
                 patch.object(yandex_music.socket, "getaddrinfo", return_value=[
                     (2, 1, 6, "", ("93.184.216.34", 443))]):
                yandex_music._download_stream("https://music.example/track.mp3", target,
                                              10, 0, lambda size, total: events.append((size, total)))
            self.assertEqual(target.read_bytes(), b"abcdef")
            self.assertEqual(events, [(3, 6), (6, 6)])
            self.assertTrue(session.get.call_args.kwargs["stream"])

    def test_device_token_is_saved_in_private_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secrets.env"
            path.write_text("BOT_TOKEN=fake\nYANDEX_MUSIC_TOKEN=old\n")
            path.chmod(0o600)
            save_token(path, "new-token")
            self.assertEqual(path.read_text(), "BOT_TOKEN=fake\nYANDEX_MUSIC_TOKEN=new-token\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_audio_edit_worker_converts_an_existing_file(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("FFmpeg is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wav"
            result = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                     "-f", "lavfi", "-i", "sine=frequency=440:duration=2", str(source)],
                                    capture_output=True, check=True)
            output_dir = root / "output"
            result = subprocess.run([sys.executable, "-m", "media_bot.workers.audio_edit",
                                     str(source), str(output_dir), "mp3", "128", "0", "1"],
                                    cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True)
            event = json.loads(result.stdout.strip())
            self.assertEqual(event["type"], "result")
            self.assertTrue(Path(event["path"]).is_file())
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                    "-of", "default=noprint_wrappers=1:nokey=1", event["path"]],
                                   capture_output=True, text=True, check=True)
            self.assertLess(float(probe.stdout), 1.2)

    def test_yandex_track_links_and_full_track_metadata(self):
        self.assertEqual(yandex_music.track_reference(
            "https://music.yandex.ru/album/19091827/track/94284540?utm_source=share"),
            ("94284540", "19091827"))
        with self.assertRaises(ValueError):
            yandex_music.track_reference("https://music.yandex.ru/album/19091827")
        track = SimpleNamespace(
            id=94284540, title="Песня", duration_ms=120000, cover_uri="avatars.yandex.net/get/%%",
            artists=[SimpleNamespace(name="Исполнитель")],
            get_cover_url=lambda size: f"https://covers.example/{size}",
            get_download_info=lambda: [SimpleNamespace(codec="mp3", preview=True, bitrate_in_kbps=128),
                                       SimpleNamespace(codec="mp3", preview=False, bitrate_in_kbps=320)],
        )
        with patch.object(yandex_music, "_track", return_value=track):
            info = yandex_music.metadata("https://music.yandex.ru/track/94284540")
        self.assertEqual(info["title"], "Песня")
        self.assertEqual(info["formats"][0]["abr"], 320)
        self.assertEqual(info["duration"], 120)

    def test_yandex_preview_only_is_rejected(self):
        track = SimpleNamespace(get_download_info=lambda: [
            SimpleNamespace(codec="mp3", preview=True, bitrate_in_kbps=128)])
        with patch.object(yandex_music, "_track", return_value=track):
            with self.assertRaisesRegex(ValueError, "ознакомительный"):
                yandex_music.metadata("https://music.yandex.ru/track/94284540")

    def test_worker_protocol_ignores_unstructured_stdout(self):
        script = ('from media_bot.workers.protocol import protocol_stream; '
                  'import os; output = protocol_stream(); '
                  'os.write(1, b"[download] noisy progress\\n"); '
                  'print("{\\"type\\":\\"result\\"}", file=output, flush=True)')
        result = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), '{"type":"result"}')

    def test_error_log_removes_files_older_than_two_days(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            logs = root / "logs"
            logs.mkdir()
            old = logs / "workers-2020-01-01.log"
            new = logs / "workers-2026-10-25.log"
            active = logs / "errors.log"
            for path in (old, new, active):
                path.write_text("error")
            now = time.time()
            os.utime(old, (now - 3 * 86400, now - 3 * 86400))
            self.assertEqual(prune_error_logs(root, now), 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
            self.assertTrue(active.exists())

    def test_locales_include_menu_and_settings(self):
        for language in ("ru", "en"):
            self.assertIn("MFD.ddmedia", tr(language, "welcome"))
            self.assertTrue(tr(language, "menu_files"))
            self.assertTrue(tr(language, "clear_confirm"))

    def test_kinescope_signed_manifest_is_decoded(self):
        uuid = "6064076b-42e9-4e0d-b4ff-a812315bb4bb"
        page = (f'<meta content="https://kinescope.io/{uuid}/master.m3u8?'
                'expires=1793000055\\u0026sign=abc123\\u0026token=">')
        self.assertEqual(manifest_from_page(page),
                         f"https://kinescope.io/{uuid}/master.m3u8?expires=1793000055&sign=abc123&token=")

    def test_kinescope_is_accepted_but_other_hosts_are_not(self):
        self.assertIsNone(validate_platform_url(
            "https://kinescope.io/embed/cUmPgygUktYyShib8WqSzZ?t=0"))
        self.assertIsNotNone(validate_platform_url("https://127.0.0.1/watch?v=1"))

    def test_vk_live_link_resolves_to_recording_by_id(self):
        url = normalize_media_url("https://vkvideo.ru/live-60417195_456239107?from=share")
        self.assertEqual(url, "https://vk.com/video-60417195_456239107")
        self.assertIsNone(validate_platform_url(url))

    def test_hls_video_size_is_estimated_from_variant_bitrate(self):
        info = {"duration": 2860, "formats": [
            {"height": 480, "width": 854, "ext": "mp4", "vcodec": "avc1.4D401F",
             "acodec": "none", "size": None, "tbr": 54.88},
        ]}
        self.assertGreater(estimated_size(info, "video:480"), 18 * 1024**2)

    def test_video_estimate_prefers_measured_size_at_same_resolution(self):
        info = {"duration": 3061, "formats": [
            {"height": 1080, "width": 1920, "ext": "mp4", "vcodec": "avc1.640028",
             "acodec": "none", "size": None, "tbr": 4714},
            {"height": 1080, "width": 1920, "ext": "mp4", "vcodec": "avc1.640028",
             "acodec": "none", "size": 1_092_746_894, "tbr": 2856},
            {"height": None, "width": None, "ext": "m4a", "vcodec": "none",
             "acodec": "mp4a.40.2", "size": 49_533_543, "abr": 129},
        ]}
        self.assertEqual(estimated_size(info, "video:1080"), 1_142_280_437)

    def test_public_filename_supports_best_and_portrait(self):
        row = {"title": "Test", "selection": "video:720:portrait",
               "token": "a" * 32, "file_path": "/tmp/media.mp4"}
        self.assertEqual(public_filename(row), f"Test_{'a' * 32}_720_portraitp.mp4")
        row["selection"] = "video:best"
        self.assertEqual(public_filename(row), f"Test_{'a' * 32}_bestp.mp4")

    def test_audio_public_filename_includes_transliterated_artist_and_track(self):
        row = {"title": "Лучшая девушка в СССР", "selection": "audio:m4a",
               "metadata": json.dumps({"channel": "Messer Fur Frau Muller"}),
               "token": "a" * 32, "file_path": "/tmp/audio.m4a"}
        self.assertEqual(public_filename(row),
                         f"Messer_Fur_Frau_Muller-Luchshaya_devushka_v_SSSR_{'a' * 32}_m4a.m4a")

        # Metadata sometimes already contains the artist in the title; do not repeat it.
        row["title"] = "Messer Fur Frau Muller - Лучшая девушка в СССР"
        self.assertEqual(public_filename(row),
                         f"Messer_Fur_Frau_Muller-Luchshaya_devushka_v_SSSR_{'a' * 32}_m4a.m4a")

    def test_orphan_cleanup_preserves_ready_file_and_prunes_old_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Storage(root / "jobs.sqlite3")
            files = root / "jobs"
            files.mkdir()
            keep_id = store.add_job(1, "https://youtu.be/abcdefghijk", "Test", {}, "video:720", 1)
            keep_dir = files / keep_id
            keep_dir.mkdir()
            keep_file = keep_dir / "media.mp4"
            keep_file.write_bytes(b"ready")
            store.update(keep_id, file_path=str(keep_file), status="sent")
            orphan = files / "interrupted"
            orphan.mkdir()
            (orphan / "partial.mp4").write_bytes(b"partial")
            self.assertEqual(store.remove_orphaned_job_dirs(files), 1)
            self.assertTrue(keep_file.exists())
            self.assertFalse(orphan.exists())

            store.log_message(1, None, "text", "old")
            store.db.execute("UPDATE message_log SET created_at=?", (int(time.time()) - 31 * 86400,))
            store.db.commit()
            store.prune(int(time.time()))
            self.assertEqual(store.db.execute("SELECT count(*) FROM message_log").fetchone()[0], 0)
            store.db.close()

    def test_history_is_grouped_by_user_and_files_are_private(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Storage(Path(directory) / "jobs.sqlite3")
            store.log_message(101, "alice", "text", "first")
            store.log_message(202, "bob", "text", "private")
            store.log_message(101, "alice", "text", "latest")
            users = store.history_users()
            self.assertEqual([(row["user_id"], row["messages"]) for row in users],
                             [(101, 2), (202, 1)])
            self.assertEqual([row["body"] for row in store.history_for_user(101)],
                             ["latest", "first"])
            self.assertEqual(len(store.history_for_user(202)), 1)
            first = store.add_job(101, "https://youtu.be/abcdefghijk", "Alice file", {},
                                  "video:720", 1, requester_id=101)
            second = store.add_job(-999, "https://youtu.be/abcdefghijk", "Bob file", {},
                                   "video:720", 1, requester_id=202)
            store.update(first, status="sent")
            store.update(second, status="sent")
            self.assertEqual([row["title"] for row in store.user_files(101)], ["Alice file"])
            self.assertEqual([row["title"] for row in store.user_files(202)], ["Bob file"])
            store.clear_user_files(101)
            self.assertEqual(store.user_file_count(101), 0)
            self.assertEqual(store.user_file_count(202), 1)
            store.set_language(101, "en")
            self.assertEqual(store.settings(101)["language"], "en")
            self.assertFalse(store.toggle_setting(101, "apple_compatible"))
            store.db.close()


if __name__ == "__main__":
    unittest.main()
