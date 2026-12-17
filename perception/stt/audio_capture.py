import os
import shutil
import subprocess
import time
from collections import deque
from typing import List, Optional

import numpy as np

try:
    import sounddevice as sd
    _HAS_SOUNDDEVICE = True
except Exception:
    _HAS_SOUNDDEVICE = False


def _desktop_env() -> dict:
    env = dict(os.environ)
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("PULSE_SERVER", f"unix:/run/user/{uid}/pulse/native")
    return env


def find_working_recorder(sample_rate: int = 16000) -> Optional[List[str]]:
    """Probe native Linux audio recorders and return the first working command."""
    sr = str(sample_rate)
    candidates = [
        ["parec", f"--rate={sr}", "--channels=1", "--format=s16le"],
        ["arecord", "-D", "default", "-q", "-r", sr, "-c", "1", "-f", "S16_LE", "-t", "raw"],
        ["pw-record", "--rate", sr, "--channels", "1", "--format", "s16", "-"],
        ["arecord", "-q", "-r", sr, "-c", "1", "-f", "S16_LE", "-t", "raw"],
        ["arecord", "-D", "plughw:0,0", "-q", "-r", sr, "-c", "1", "-f", "S16_LE", "-t", "raw"],
    ]
    env = _desktop_env()
    for cand in candidates:
        if not shutil.which(cand[0]):
            continue
        try:
            p = subprocess.Popen(cand, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            time.sleep(0.2)
            alive = p.poll() is None
            try:
                p.terminate()
                if p.stdout:
                    p.stdout.close()
                p.wait(timeout=0.5)
            except Exception:
                pass
            if alive:
                return cand
        except Exception:
            continue
    return None


class AudioCapture:
    def __init__(self, sample_rate: int = 16000):
        self.sample_rate = sample_rate
        self._stream = None

    def record(self, duration: float = 5.0, sample_rate: Optional[int] = None) -> np.ndarray:
        sr = sample_rate or self.sample_rate
        cmd = find_working_recorder(sr)
        if cmd:
            want_bytes = int(duration * sr) * 2
            env = _desktop_env()
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            buf = b""
            try:
                if cmd[0] == "pw-record":
                    p.stdout.read(44)
                deadline = time.time() + duration + 3.0
                while len(buf) < want_bytes and time.time() < deadline:
                    chunk = p.stdout.read(min(3200, want_bytes - len(buf)))
                    if not chunk:
                        break
                    buf += chunk
            finally:
                try:
                    p.terminate()
                    if p.stdout:
                        p.stdout.close()
                    p.wait(timeout=0.5)
                except Exception:
                    pass
            if buf:
                samples = np.frombuffer(buf[: len(buf) // 2 * 2], dtype=np.int16)
                return samples.astype(np.float32) / 32768.0

        if _HAS_SOUNDDEVICE:
            audio = sd.rec(int(duration * sr), samplerate=sr, channels=1, dtype="float32")
            sd.wait()
            return audio.flatten()

        raise RuntimeError("No working audio capture backend found (parec/arecord/pw-record/sounddevice)")

    def record_utterance(
        self,
        max_seconds: float = 12.0,
        silence_seconds: float = 1.2,
        min_energy: float = 120.0,
        sample_rate: Optional[int] = None,
    ) -> Optional[np.ndarray]:
        """Record one spoken utterance, stopping automatically after `silence_seconds` of trailing silence."""
        sr = sample_rate or self.sample_rate
        cmd = find_working_recorder(sr)
        if not cmd:
            if _HAS_SOUNDDEVICE:
                return self.record(duration=min(5.0, max_seconds), sample_rate=sr)
            raise RuntimeError("No working audio capture backend found")

        chunk_sec = 0.1
        chunk_bytes = int(sr * chunk_sec) * 2
        preroll = deque(maxlen=4)
        speech: List[np.ndarray] = []
        active = False
        silent_chunks = 0
        voiced_chunks = 0
        calib: List[float] = []
        floor: Optional[float] = None
        end_silence_chunks = max(3, int(silence_seconds / chunk_sec))
        max_chunks = int(max_seconds / chunk_sec)
        wait_speech_chunks = int(min(7.0, max_seconds) / chunk_sec)

        env = _desktop_env()
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=chunk_bytes * 8, env=env)
        try:
            if cmd[0] == "pw-record":
                p.stdout.read(44)
            for idx in range(max_chunks):
                if p.poll() is not None:
                    break
                raw = p.stdout.read(chunk_bytes)
                if not raw or len(raw) < chunk_bytes:
                    break
                samples = np.frombuffer(raw, dtype=np.int16)
                rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))

                if floor is None:
                    calib.append(rms)
                    if len(calib) >= 5:
                        floor = min(float(np.mean(calib)), 2000.0)
                    preroll.append(samples)
                    continue

                threshold = max(min_energy, floor * 2.3)
                if not active:
                    if rms >= threshold:
                        active = True
                        voiced_chunks = 1
                        silent_chunks = 0
                        speech = list(preroll) + [samples]
                    else:
                        floor = 0.98 * floor + 0.02 * rms
                        preroll.append(samples)
                        if idx >= wait_speech_chunks:
                            break
                else:
                    speech.append(samples)
                    if rms >= threshold:
                        silent_chunks = 0
                        voiced_chunks += 1
                    else:
                        silent_chunks += 1
                    if silent_chunks >= end_silence_chunks:
                        break
        finally:
            try:
                p.terminate()
                if p.stdout:
                    p.stdout.close()
                p.wait(timeout=0.5)
            except Exception:
                pass

        if voiced_chunks < 2 or not speech:
            return None
        audio_int16 = np.concatenate(speech)
        return audio_int16.astype(np.float32) / 32768.0

    def start_stream(self, callback, sample_rate=None, blocksize=1024):
        if not _HAS_SOUNDDEVICE:
            raise RuntimeError("sounddevice not installed")
        sr = sample_rate or self.sample_rate
        self._stream = sd.InputStream(
            samplerate=sr,
            channels=1,
            dtype="float32",
            blocksize=blocksize,
            callback=lambda indata, frames, time_info, status: callback(indata.copy()),
        )
        self._stream.start()

    def stop(self):
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
