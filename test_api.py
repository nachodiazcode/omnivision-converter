import unittest
from pathlib import Path
from unittest.mock import patch

from main import (
    clean_metadata_title,
    extract_youtube_video_id,
    sanitize_filename,
)


class ConverterUtilsTest(unittest.TestCase):
    def test_extract_youtube_video_id(self):
        self.assertEqual(
            extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ?t=10"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            extract_youtube_video_id("https://music.youtube.com/watch?v=dQw4w9WgXcQ"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            extract_youtube_video_id("https://www.youtube.com/shorts/dQw4w9WgXcQ"),
            "dQw4w9WgXcQ",
        )
        self.assertIsNone(extract_youtube_video_id("https://example.com/watch?v=dQw4w9WgXcQ"))
        self.assertIsNone(extract_youtube_video_id("http://127.0.0.1:8000/secret"))
        self.assertIsNone(extract_youtube_video_id("file:///etc/passwd"))

    def test_sanitize_filename(self):
        self.assertEqual(
            sanitize_filename("Rick Astley / Never: Gonna? *Give* <You> Up"),
            "Rick Astley Never Gonna Give You Up",
        )
        self.assertEqual(sanitize_filename("...///"), "omnivision-track")

    def test_clean_metadata_title(self):
        self.assertEqual(
            clean_metadata_title("Never Gonna Give You Up (Official Video) (4K Remaster)"),
            "Never Gonna Give You Up",
        )


if __name__ == "__main__":
    unittest.main()
