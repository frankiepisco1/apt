"""Run: python -m unittest discover tests"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402
from watcher import Matcher, Telegram  # noqa: E402

M = Matcher(yaml.safe_load((ROOT / "config.yaml").read_text()))

HOT = [
    "Hearing/Vision set-aside unit available",
    "1BR · Vision/Hearing · $1,450",
    "Vision/Hearing",                                  # HDC adaptation field
    "TLK MANOR - Fill Vacancy (VH) 10.26.26.pdf",      # HDC PDF name
    "Units set aside for H/V applicants",
    "This unit is reserved for hearing impaired households",
    "Preference for visually impaired applicants",
    "Audio/Visual accessible unit",
    "one member with either a mobility impairment and/or a visual or hearing impairment",  # AHG live text
    "applicants with mobility impairments and/or those with either visual or hearing impairments",
    "Apartment adapted for vision and hearing disabilities",
    "Hearing & Vision units",
    "Deaf or hard of hearing household member",
    "2 units set aside for persons with vision disability",
    "accessible units for hearing",
]

NOT_HOT = [
    "Global Vision, Local Wisdom, Your Perfect Real Estate Partner.",   # ACJ homepage
    "VISION/MISSION",
    "Our Vision",
    "Our mission and vision for the neighborhood",
    "A public hearing will be held on December 3",
    "Mobility Adapted",                                # HDC: mobility only
    "SR – Senior, MI – Mobility",                      # TFC: no vision/hearing
    "Television and visual arts studio in the lobby",
    "Window blinds included",
]


class HotTests(unittest.TestCase):
    def test_hot(self):
        for t in HOT:
            with self.subTest(t=t):
                self.assertIsNotNone(M.hot_match(t), t)

    def test_not_hot(self):
        for t in NOT_HOT:
            with self.subTest(t=t):
                self.assertIsNone(M.hot_match(t), t)

    def test_classify(self):
        self.assertEqual(M.classify("553W30 at 553 W. 30th Street, New York, NY 10001 | "
                                    "visual or hearing impairments"), "hot")
        self.assertEqual(M.classify("Global Vision. 100 Main St, Brooklyn, NY 11201"), "area")
        self.assertEqual(M.classify("Vision/Hearing unit, 917 Westchester Ave, Bronx, NY 10459"),
                         "other_borough")


class TelegramChunkTests(unittest.TestCase):
    def test_chunks_keep_lines_whole(self):
        text = "\n".join(f'• <a href="https://x.com/{i}">Site {i}</a>: thin page' for i in range(400))
        parts = Telegram.chunks(text)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertLessEqual(len(p), Telegram.LIMIT)
            self.assertEqual(p.count("<a "), p.count("</a>"))
        self.assertEqual("\n".join(parts), text)


if __name__ == "__main__":
    unittest.main()
