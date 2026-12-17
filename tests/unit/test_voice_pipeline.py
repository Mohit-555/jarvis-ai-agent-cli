import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from perception.stt.audio_capture import AudioCapture
from perception.stt.whisper_engine import WhisperEngine
from voice import wake_word
from voice.wake_word import WakeWordListener


class TestVoicePipeline(unittest.TestCase):
    def test_whisper_engine_accepts_dict_or_str(self):
        e_dict = WhisperEngine({"wake_word_model": "base", "stt_model": "tiny"})
        self.assertEqual(e_dict.model_name, "base")

        e_str = WhisperEngine("small")
        self.assertEqual(e_str.model_name, "small")

    def test_whisper_transcribe_array_uses_numpy_directly(self):
        mock_model = MagicMock()
        mock_model.transcribe.return_value = {"text": " take screenshot of vscode "}
        engine = WhisperEngine("base")
        engine._model = mock_model

        audio_int16 = np.array([0, 1000, -1000, 2000], dtype=np.int16)
        text = engine.transcribe_array(audio_int16)
        self.assertEqual(text, "take screenshot of vscode")
        arg0 = mock_model.transcribe.call_args[0][0]
        self.assertIsInstance(arg0, np.ndarray)
        self.assertEqual(arg0.dtype, np.float32)

    def test_audio_capture_subprocess_record_without_sounddevice(self):
        raw_pcm = np.full(1600, 500, dtype=np.int16).tobytes()
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        mock_proc.stdout.read.side_effect = [raw_pcm, b""]

        with patch("perception.stt.audio_capture.find_working_recorder", return_value=["parec", "--rate=16000"]), \
             patch("subprocess.Popen", return_value=mock_proc):
            cap = AudioCapture(sample_rate=16000)
            audio = cap.record(duration=0.1)
            self.assertEqual(audio.dtype, np.float32)
            self.assertEqual(len(audio), 1600)

    def test_extract_inline_command(self):
        listener = WakeWordListener(config={"capture_voice_command": False})
        self.assertEqual(
            listener._extract_inline_command("Hey Jarvis, take a screenshot of VS Code and send to nextgen-ai"),
            "take a screenshot of VS Code and send to nextgen-ai",
        )
        self.assertEqual(
            listener._extract_inline_command("Hello Jarvis open brave"),
            "open brave",
        )
        self.assertEqual(listener._extract_inline_command("Hey Jarvis"), "")
        self.assertEqual(listener._extract_inline_command("Hello Jarvis please"), "")

    def test_wake_queue_enqueue_and_pop(self):
        with tempfile.TemporaryDirectory() as tmp:
            qdir = Path(tmp) / "wake_queue"
            with patch.object(wake_word, "WAKE_QUEUE_DIR", qdir):
                wake_word.enqueue_wake_command("take screenshot of vs code")
                self.assertEqual(wake_word.pop_wake_command(), "take screenshot of vs code")
                self.assertIsNone(wake_word.pop_wake_command())

    @patch("shutil.which", side_effect=lambda c: f"/usr/bin/{c}" if c == "gnome-terminal" else None)
    @patch("subprocess.run")
    @patch("subprocess.Popen")
    @patch.object(WakeWordListener, "_jarvis_cli_running", return_value=False)
    @patch.object(WakeWordListener, "speak_greeting")
    def test_trigger_wake_passes_inline_command_to_terminal(self, mock_speak, mock_cli, mock_popen, mock_run, mock_which):
        listener = WakeWordListener(config={"user_name": "Mohit", "capture_voice_command": False})
        listener.trigger_wake(inline_command="screenshot vs code")
        mock_popen.assert_called_once()
        cmd_joined = " ".join(mock_popen.call_args[0][0])
        self.assertIn("main.py", cmd_joined)
        self.assertIn("--command", cmd_joined)
        self.assertIn("screenshot vs code", cmd_joined)

    def test_main_cli_argparse_does_not_collide_command_dest(self):
        import main as jarvis_main
        with patch.object(jarvis_main, "cmd_cli") as mock_cmd_cli, \
             patch("sys.argv", ["jarvis"]):
            jarvis_main.main()
            args = mock_cmd_cli.call_args[0][0]
            self.assertEqual(args.command, ["cli"])
            self.assertEqual(args.initial_command, "")

        with patch.object(jarvis_main, "cmd_cli") as mock_cmd_cli, \
             patch("sys.argv", ["jarvis", "cli", "--command", "take screenshot"]):
            jarvis_main.main()
            args = mock_cmd_cli.call_args[0][0]
            self.assertEqual(args.command, ["cli"])
            self.assertEqual(args.initial_command, "take screenshot")


if __name__ == "__main__":
    unittest.main()
