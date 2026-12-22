"""Check that both supported audio containers retain artist and title tags."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3
from mutagen.mp4 import MP4, MP4Cover

from media_bot.media.tags import audio_tag_values, write_audio_tags


class AudioTagsTest(unittest.TestCase):
    def test_artist_falls_back_to_channel_for_video_audio(self):
        self.assertEqual(audio_tag_values(
            {"channel": "YouTube creator", "track": "Song"}, "Video title"),
            {"title": "Song", "artist": "YouTube creator", "album": ""})

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    def test_tags_are_written_to_mp3_and_m4a(self):
        info = {"artist": "Grisha Urgant", "track": "Драма", "album": "Саундтрек"}
        with tempfile.TemporaryDirectory() as directory:
            cover = Path(directory) / "cover.jpg"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                            "-i", "color=c=red:s=64x64:d=1", "-frames:v", "1", str(cover)],
                           check=True, capture_output=True)
            expected_cover = cover.read_bytes()
            for extension, codec in (("mp3", "libmp3lame"), ("m4a", "aac")):
                path = Path(directory) / f"track.{extension}"
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                                "-i", "anullsrc=r=44100:cl=mono", "-t", "0.2", "-c:a", codec,
                                str(path)], check=True, capture_output=True)
                write_audio_tags(path, info, "Fallback", cover_path=cover)
                tags = EasyID3(path) if extension == "mp3" else MP4(path)
                keys = ("title", "artist", "album") if extension == "mp3" else ("\xa9nam", "\xa9ART", "\xa9alb")
                self.assertEqual([tags[key][0] for key in keys], ["Драма", "Grisha Urgant", "Саундтрек"])
                if extension == "mp3":
                    pictures = ID3(path).getall("APIC")
                    self.assertEqual(len(pictures), 1)
                    self.assertEqual(pictures[0].mime, "image/jpeg")
                    self.assertEqual(pictures[0].data, expected_cover)
                else:
                    covers = tags["covr"]
                    self.assertEqual(len(covers), 1)
                    self.assertEqual(covers[0].imageformat, MP4Cover.FORMAT_JPEG)
                    self.assertEqual(bytes(covers[0]), expected_cover)


if __name__ == "__main__":
    unittest.main()
