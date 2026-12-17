"""Regression tests for the 'display' -> play_youtube bug."""
import unittest
from agent.planner import Planner


class TestMusicIntentFalsePositives(unittest.TestCase):
    def setUp(self):
        self.p = Planner.__new__(Planner)  # _detect_music_intent needs no LLM

    def test_words_containing_play_are_not_music(self):
        for text in (
            "ok write it and save it in display",
            "what is the display resolution",
            "replay it",
            "playlist banao",
            "save it in display folder",
            "write a script to play sounds and save it",
        ):
            self.assertIsNone(self.p._detect_music_intent(text), text)

    def test_real_music_requests_still_work(self):
        self.assertEqual(self.p._detect_music_intent("play tum hi ho"), "tum hi ho")
        self.assertEqual(self.p._detect_music_intent("gana chalao kesariya"), "kesariya")
        self.assertIn("believer", self.p._detect_music_intent("Jarvis play believer on youtube"))


if __name__ == "__main__":
    unittest.main()
