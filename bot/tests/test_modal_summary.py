import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from media_bot.integrations.modal_summary import split_text
from media_bot.integrations.modal_vocals import cache_vocals, cached_vocals


class SummaryTests(unittest.TestCase):
    def test_split_preserves_lines_and_bounds(self):
        parts = split_text('00:01 — Решение\n' * 1000)
        self.assertTrue(all(0 < len(part) <= 10000 for part in parts))
        self.assertEqual(''.join(parts).count('Решение'), 1000)

    def test_cache_uses_exact_file_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'voice.mp3'
            source.write_bytes(b'vocals')
            cache_vocals(root, 'telegram-id', source)
            self.assertEqual(asyncio.run(cached_vocals(root, 'telegram-id', 120)).read_bytes(), b'vocals')
            self.assertIsNone(asyncio.run(cached_vocals(root, 'different-id', 120)))

    def test_old_preview_is_not_reused_for_longer_track(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = 'a' * 32
            folder = root / 'modal-tests'
            (folder / key).mkdir(parents=True)
            (folder / key / 'original.mp3').write_bytes(b'original')
            (folder / key / 'vocals.mp3').write_bytes(b'vocals')
            (folder / (key + '.json')).write_text(json.dumps({'file_id': 'id', 'expires_at': time.time() + 60}))
            with patch('media_bot.integrations.modal_vocals.audio_duration', new=AsyncMock(return_value=60)):
                self.assertIsNone(asyncio.run(cached_vocals(root, 'id', 180)))
                self.assertEqual(asyncio.run(cached_vocals(root, 'id', 60)), folder / key / 'vocals.mp3')
