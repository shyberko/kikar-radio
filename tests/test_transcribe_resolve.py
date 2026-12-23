#!/usr/bin/env python3
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import transcribe  # noqa: E402


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.catalog = json.loads((ROOT / "data" / "catalog.json").read_text(encoding="utf-8"))

    def test_catalog_page_link(self):
        resolved = transcribe.resolve_source(
            "https://www.kikar.co.il/kipot-shchorot/kippot-headlines",
            self.catalog,
        )
        self.assertEqual(resolved["resolvedBy"], "catalog")
        self.assertEqual(
            resolved["mediaUrl"],
            "https://stream.kikar.co.il/c1b37d53-ee95-4c56-ae90-e58dd13d6297/play_480p.mp4",
        )
        self.assertTrue(resolved["title"])

    def test_direct_media(self):
        url = "https://stream.kikar.co.il/c1b37d53-ee95-4c56-ae90-e58dd13d6297/play_480p.mp4"
        resolved = transcribe.resolve_source(url, {"items": []})
        self.assertEqual(resolved["resolvedBy"], "direct")
        self.assertEqual(resolved["mediaUrl"], url)

    def test_rejects_foreign_host(self):
        with self.assertRaises(transcribe.TranscribeError):
            transcribe.resolve_source("https://example.com/video.mp4", {"items": []})

    def test_extract_from_html(self):
        html = '''
        <script type="application/ld+json">
        {"@type":"VideoObject","contentUrl":"https://stream.kikar.co.il/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/play_480p.mp4","name":"כותרת"}
        </script>
        '''
        extracted = transcribe.extract_media_from_html(html)
        self.assertEqual(
            extracted["mediaUrl"],
            "https://stream.kikar.co.il/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/play_480p.mp4",
        )
        self.assertEqual(extracted["title"], "כותרת")

    def test_gemini_words_and_chunk_offset(self):
        payload = {
            "steps": [
                {
                    "content": [
                        {
                            "text": "שלום לכיפות שחורות",
                            "annotations": [
                                {
                                    "type": "word_info",
                                    "text": "שלום",
                                    "start_offset": "0.2s",
                                    "end_offset": "0.6s",
                                },
                                {
                                    "type": "word_info",
                                    "text": "לכיפות",
                                    "start_offset": "0.6s",
                                    "end_offset": "1.1s",
                                },
                            ],
                        }
                    ]
                }
            ]
        }
        text, words = transcribe.words_from_gemini(payload)
        self.assertIn("שלום", text)
        segments = transcribe.group_words(words, offset=1500)
        self.assertEqual(segments[0]["start"], 1500.2)
        self.assertIn("שלום", segments[0]["text"])

    def test_limit_error_detection(self):
        self.assertTrue(transcribe.is_limit_error(429, "rate limit"))
        self.assertTrue(transcribe.is_limit_error(400, "request too large"))
        self.assertFalse(transcribe.is_limit_error(401, "invalid key"))


if __name__ == "__main__":
    unittest.main()
