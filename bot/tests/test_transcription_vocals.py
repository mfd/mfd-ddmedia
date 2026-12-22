import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from media_bot.integrations.modal_vocals import VocalTestError, unpack_transcription_vocals


class TranscriptionVocalsTests(unittest.TestCase):
    def test_extracts_only_expected_lossless_stem(self):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, 'w') as archive:
            archive.writestr('vocals.flac', b'fixture')
        with tempfile.TemporaryDirectory() as directory:
            path = unpack_transcription_vocals(payload.getvalue(), Path(directory))
            self.assertEqual(path.name, 'vocals.flac')
            self.assertEqual(path.read_bytes(), b'fixture')

    def test_rejects_unexpected_archive_paths(self):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, 'w') as archive:
            archive.writestr('../vocals.flac', b'fixture')
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(VocalTestError):
                unpack_transcription_vocals(payload.getvalue(), Path(directory))
