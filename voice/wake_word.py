"""
voice/wake_word.py  -  Background "Hey Jarvis" wake-word listener

Pipeline:  mic (parec / arecord / pw-record)  ->  energy VAD  ->  Whisper  ->
           fuzzy match on "jarvis"  ->  focus (or launch) the Jarvis terminal.

Run it standalone (this is what the systemd service does):
    python -m voice.wake_word              # run the listener
    python -m voice.wake_word --diagnose   # step-by-step self test (start here!)

Everything is logged to ~/.jarvis/logs/wake_word.log (and to stderr when run
standalone, so `journalctl --user -u jarvis-wake -f` shows it too).
"""

import os
import re
import sys
import json
import shlex
import time
import shutil
import difflib
import inspect
import logging
import threading
import subprocess
from collections import deque
from pathlib import Path
from typing import Optional, List, Callable

import numpy as np

log = logging.getLogger("jarvis.wake")


def _setup_logging(to_stderr: bool = False, level: int = logging.INFO) -> None:
    if log.handlers:
        if to_stderr and not any(type(h) is logging.StreamHandler for h in log.handlers):
            sh = logging.StreamHandler(sys.stderr)
            sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            log.addHandler(sh)
        return
    log.setLevel(level)
    log.propagate = False
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    try:
        log_dir = Path.home() / ".jarvis" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_dir / "wake_word.log", encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except Exception:
        pass
    if to_stderr:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        log.addHandler(sh)
    if not log.handlers:
        log.addHandler(logging.NullHandler())


WAKE_QUEUE_DIR = Path.home() / ".jarvis" / "wake_queue"


def enqueue_wake_command(command: str) -> Optional[Path]:
    """Atomically queue a spoken command for an already-running Jarvis CLI."""
    cmd = (command or "").strip()
    if not cmd:
        return None
    try:
        WAKE_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
        ts = int(time.time() * 1000)
        tmp = WAKE_QUEUE_DIR / f".cmd_{ts}_{os.getpid()}.tmp"
        dest = WAKE_QUEUE_DIR / f"cmd_{ts}_{os.getpid()}.json"
        tmp.write_text(json.dumps({"command": cmd, "ts": time.time()}), encoding="utf-8")
        tmp.replace(dest)
        return dest
    except Exception:
        log.exception("Failed to enqueue wake command")
        return None


def pop_wake_command() -> Optional[str]:
    """Pop the oldest queued spoken command if one exists."""
    try:
        if not WAKE_QUEUE_DIR.exists():
            return None
        files = sorted(WAKE_QUEUE_DIR.glob("cmd_*.json"))
        for fpath in files:
            try:
                raw = fpath.read_text(encoding="utf-8")
                fpath.unlink(missing_ok=True)
                data = json.loads(raw)
                cmd = (data.get("command") or "").strip()
                if cmd:
                    return cmd
            except Exception:
                try:
                    fpath.unlink(missing_ok=True)
                except Exception:
                    pass
    except Exception:
        pass
    return None


def is_wake_service_running() -> bool:
    """Return True if a standalone wake_word listener process is already running."""
    try:
        import psutil
    except ImportError:
        return False
    me = os.getpid()
    for p in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmd = p.info.get("cmdline") or []
            if p.info["pid"] == me:
                continue
            if any("voice.wake_word" in c or c.endswith("wake_word.py") for c in cmd) and "--diagnose" not in cmd:
                return True
        except Exception:
            continue
    return False


class WakeWordListener:
    """Background listener for 'Hey / Hello Jarvis'."""

    CHUNK_SEC = 0.1            # audio is processed in 100 ms slices
    PREROLL_CHUNKS = 3         # keep 0.3 s before speech starts so "Hey" isn't clipped
    END_SILENCE_CHUNKS = 6     # 0.6 s of silence ends an utterance
    MAX_UTTERANCE_CHUNKS = 90  # allow up to 9 s for "Hey Jarvis <full command>"
    MIN_VOICED_CHUNKS = 3      # ignore clicks / bumps shorter than 0.3 s
    COOLDOWN_SEC = 5.0         # ignore wake words right after a trigger

    # Whisper-tiny/base often mishear the name; these are accepted too.
    _ALIASES = {"travis", "gervais", "gervas", "jarvas", "jarvice"}

    def __init__(
        self,
        config: Optional[dict] = None,
        on_wake_callback: Optional[Callable[[], None]] = None,
        sample_rate: int = 16000,
        energy_threshold: float = 350.0,   # kept for API compatibility (initial value only)
        model_name: str = "base",
    ):
        self.config = config or {}
        self.sample_rate = sample_rate
        self.energy_threshold = energy_threshold
        self.model_name = self.config.get("wake_word_model") or model_name
        self.language = self.config.get("wake_word_language", "en")
        self.prompt = self.config.get("wake_word_prompt", "Hey Jarvis.")
        self.min_energy = float(self.config.get("wake_word_min_energy", 120.0))
        self.match_threshold = float(self.config.get("wake_word_match_threshold", 0.75))
        self.on_wake_callback = on_wake_callback

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._whisper_model = None
        self._model_lock = threading.Lock()
        self._model_retry_at = 0.0
        self._lock = threading.Lock()
        self._is_processing = False
        self._cached_cmd: Optional[List[str]] = None
        self._muted_until = 0.0
        self._last_trigger = 0.0
        self._tts_done_event: Optional[threading.Event] = None

        _setup_logging()

    # ------------------------------------------------------------------ env

    def _get_desktop_env(self) -> dict:
        """Make sure a service/background process can talk to the desktop session."""
        env = dict(os.environ)
        uid = os.getuid()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
        if not env.get("DISPLAY"):
            env["DISPLAY"] = ":0"
        if not env.get("WAYLAND_DISPLAY") and os.path.exists(f"/run/user/{uid}/wayland-0"):
            env["WAYLAND_DISPLAY"] = "wayland-0"
        env.setdefault("XDG_CURRENT_DESKTOP", "GNOME")
        # PulseAudio/PipeWire socket lives here
        env.setdefault("PULSE_SERVER", f"unix:/run/user/{uid}/pulse/native")
        return env

    # ---------------------------------------------------------------- audio

    def _recorder_candidates(self) -> List[List[str]]:
        sr = str(self.sample_rate)
        return [
            # PulseAudio / PipeWire-pulse: follows the *default input* chosen in system settings
            ["parec", f"--rate={sr}", "--channels=1", "--format=s16le"],
            ["arecord", "-D", "default", "-q", "-r", sr, "-c", "1", "-f", "S16_LE", "-t", "raw"],
            ["pw-record", "--rate", sr, "--channels", "1", "--format", "s16", "-"],
            ["arecord", "-q", "-r", sr, "-c", "1", "-f", "S16_LE", "-t", "raw"],
            # hard-coded hardware card last: card 0 is often HDMI / has no capture
            ["arecord", "-D", "plughw:0,0", "-q", "-r", sr, "-c", "1", "-f", "S16_LE", "-t", "raw"],
        ]

    def _find_audio_recorder(self) -> Optional[List[str]]:
        """Return the first recorder command that actually starts and keeps running."""
        env = self._get_desktop_env()
        for cand in self._recorder_candidates():
            if not shutil.which(cand[0]):
                continue
            try:
                p = subprocess.Popen(cand, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
                time.sleep(0.3)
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
                log.debug("recorder %s exited immediately", cand[0])
            except Exception as e:
                log.debug("recorder %s failed: %s", cand[0], e)

        # static fallback (e.g. when probing is impossible)
        for name in ("parec", "pw-record", "arecord"):
            if shutil.which(name):
                for cand in self._recorder_candidates():
                    if cand[0] == name:
                        return cand
        return None

    # -------------------------------------------------------------- whisper

    def _load_whisper_model(self):
        """Load Whisper once. Failures are LOGGED (they used to be swallowed silently)."""
        if self._whisper_model is not None:
            return self._whisper_model
        with self._model_lock:
            if self._whisper_model is not None:
                return self._whisper_model
            if time.time() < self._model_retry_at:
                return None
            try:
                import whisper
                log.info("Loading Whisper model '%s' (first run downloads it - needs internet)...", self.model_name)
                t0 = time.time()
                self._whisper_model = whisper.load_model(self.model_name)
                log.info("Whisper model ready in %.1fs", time.time() - t0)
            except Exception:
                log.exception("Could not load Whisper ('pip install openai-whisper' in the SAME venv the "
                              "service uses; first run also needs internet to download the model)")
                self._model_retry_at = time.time() + 30
        return self._whisper_model

    def _transcribe_float(self, audio: np.ndarray, initial_prompt: Optional[str] = None) -> str:
        model = self._load_whisper_model()
        if model is None:
            return ""
        arr = np.asarray(audio, dtype=np.float32)
        if arr.ndim > 1:
            arr = arr.flatten()
        # Quiet laptop mics: normalise so Whisper gets a healthy signal (cap gain at 20x)
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0
        if 0.0 < peak < 0.5:
            arr = arr * min(0.5 / peak, 20.0)
        # Pass the array directly: no temp wav file and NO ffmpeg dependency.
        result = model.transcribe(
            arr,
            fp16=False,
            language=self.language,
            initial_prompt=initial_prompt,
            condition_on_previous_text=False,
            temperature=0.0,
        )
        # Drop Whisper hallucinations on noise (it loves to echo the prompt)
        segs = result.get("segments") or []
        if segs and all(s.get("no_speech_prob", 0) > 0.6 and s.get("avg_logprob", 0) < -1.0 for s in segs):
            log.debug("ignored likely hallucination: %r", result.get("text"))
            return ""
        return (result.get("text") or "").strip()

    def _transcribe(self, audio_int16: np.ndarray) -> str:
        return self._transcribe_float(
            audio_int16.astype(np.float32) / 32768.0,
            initial_prompt=self.prompt or None,
        )

    def _extract_inline_command(self, text: str) -> str:
        """If user spoke 'Hey Jarvis <command>' in one breath, return <command>."""
        if not text:
            return ""
        wake_re = (
            r"^.*?\b(?:"
            r"jarvis|jervis|jarvus|jarvas|jarvice|travis|gervais|gervas|jar\s+this|"
            r"जार्?विस|जर्विस|जारविस"
            r")\b[,.\s:;!?-]*"
        )
        rem = re.sub(wake_re, "", text.strip(), count=1, flags=re.IGNORECASE).strip()
        if not rem:
            return ""
        words = [w for w in re.split(r"\s+", re.sub(r"[^\w\s]", " ", rem)) if w]
        filler = {"please", "pls", "bro", "buddy", "yes", "yeah", "hello", "hi", "hey"}
        meaningful = [w for w in words if w.lower() not in filler]
        if len(meaningful) >= 2 or (len(meaningful) == 1 and len(meaningful[0]) >= 5):
            return rem
        return ""

    def _capture_followup_command(self) -> str:
        """Wait for greeting TTS to finish, then record and transcribe one spoken command."""
        if self._tts_done_event is not None:
            self._tts_done_event.wait(timeout=5.0)
            time.sleep(0.25)

        self._muted_until = time.time() + 14.0
        try:
            pkg_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            if pkg_root not in sys.path:
                sys.path.insert(0, pkg_root)
            from perception.stt.audio_capture import AudioCapture

            cap = AudioCapture(sample_rate=self.sample_rate)
            audio = cap.record_utterance(
                max_seconds=12.0,
                silence_seconds=1.2,
                min_energy=self.min_energy,
            )
            if audio is None or audio.size == 0:
                return ""
            cmd = self._transcribe_float(audio, initial_prompt=None)
            log.info("follow-up voice command: %r", cmd)
            return cmd
        except Exception:
            log.exception("Failed capturing follow-up voice command")
            return ""
        finally:
            self._muted_until = time.time() + 0.5

    # ------------------------------------------------------------- matching

    def is_wake_phrase(self, text: str) -> bool:
        """True if the transcript contains 'jarvis' (tolerating common mishearings)."""
        if not text:
            return False
        if re.search(r"जार्?विस|जर्विस|जारविस", text):  # check raw text: Devanagari marks aren't \w
            return True
        clean = re.sub(r"[^\w\s]", " ", text.lower())
        words = clean.split()
        # also try adjacent words glued together ("jar this" -> "jarthis")
        candidates = words + [a + b for a, b in zip(words, words[1:])]
        for w in candidates:
            if not 4 <= len(w) <= 9:
                continue
            if w in self._ALIASES:
                return True
            if difflib.SequenceMatcher(None, w, "jarvis").ratio() >= self.match_threshold:
                return True
        return False

    # -------------------------------------------------------------- trigger

    def _jarvis_cli_running(self) -> bool:
        try:
            import psutil
        except ImportError:
            return False
        me = os.getpid()
        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmd = p.info.get("cmdline") or []
                if p.info["pid"] == me or any("wake_word" in c for c in cmd):
                    continue
                is_cli_script = (
                    any(c.endswith("cli.py") for c in cmd)
                    or (any(c.endswith("main.py") for c in cmd) and not any(x in cmd for x in ("start", "detect", "setup", "status")))
                ) and any("jarvis" in c.lower() for c in cmd)
                is_cli_bin = any(os.path.basename(c) in ("jarvis", "jarvis-cli") for c in cmd)
                if is_cli_script or is_cli_bin:
                    return True
            except Exception:
                continue
        return False

    def _first_name(self) -> str:
        name = (self.config.get("user_name") or "").strip()
        return name.split()[0] if name else ""

    def _invoke_wake_callback(self, command: str):
        if not self.on_wake_callback:
            return
        try:
            sig = inspect.signature(self.on_wake_callback)
            if len(sig.parameters) >= 1:
                self.on_wake_callback(command)
            else:
                self.on_wake_callback()
        except Exception:
            log.exception("on_wake_callback failed")

    def trigger_wake(self, inline_command: str = ""):
        """Wake word heard: capture spoken command (if not inline), then deliver to Jarvis CLI."""
        env = self._get_desktop_env()
        first = self._first_name()
        self._last_trigger = time.time()
        log.info("WAKE WORD DETECTED (inline_command=%r)", inline_command)

        command = (inline_command or "").strip()
        if not command:
            self.speak_greeting(f"Hello {first}, I am listening" if first else "Yes, I am listening")
            if self.config.get("capture_voice_command", True):
                command = self._capture_followup_command()

        if self.on_wake_callback:
            self._invoke_wake_callback(command)
            if inline_command:
                self.speak_greeting(f"On it, {first}" if first else "On it")
            return

        # 1) X11 / XWayland: focus an existing window with 'jarvis' in its title
        focused = False
        if shutil.which("wmctrl"):
            try:
                res = subprocess.run(["wmctrl", "-l"], capture_output=True, text=True, timeout=2, env=env)
                if res.returncode == 0:
                    for line in res.stdout.strip().split("\n"):
                        if "jarvis" in line.lower():
                            parts = line.split()
                            if parts:
                                subprocess.run(["wmctrl", "-ia", parts[0]], timeout=2, env=env)
                                focused = True
                                break
            except Exception:
                log.debug("wmctrl focus failed", exc_info=True)

        # 2) GNOME Shell Eval. NOTE: blocked on GNOME >= 41, so only trust it if it says "(true".
        if not focused and shutil.which("gdbus"):
            try:
                js = ('global.display.get_tab_list(0, null).forEach(w => { if (w.get_title()'
                      '.toLowerCase().includes("jarvis")) w.activate(global.get_current_time()); })')
                res = subprocess.run(
                    ["gdbus", "call", "--session", "--dest", "org.gnome.Shell",
                     "--object-path", "/org/gnome/Shell", "--method", "org.gnome.Shell.Eval", js],
                    capture_output=True, text=True, timeout=2, env=env,
                )
                out = getattr(res, "stdout", "") or ""
                focused = isinstance(out, str) and out.strip().startswith("(true")
            except Exception:
                log.debug("gdbus focus failed", exc_info=True)

        # 3) If Jarvis is already running, enqueue spoken command & do NOT spawn another copy.
        if self._jarvis_cli_running():
            if command:
                enqueue_wake_command(command)
                log.info("Queued spoken command for running Jarvis CLI: %r", command)
            elif not focused:
                log.info("Jarvis CLI already running (window can't be focused on Wayland) - not spawning another")
                if shutil.which("notify-send"):
                    try:
                        subprocess.run(["notify-send", "Jarvis", "I'm listening - switch to the Jarvis terminal"],
                                       timeout=2, env=env)
                    except Exception:
                        pass
            if inline_command:
                self.speak_greeting(f"On it, {first}" if first else "On it")
            return

        # 4) Launch a new terminal running Jarvis (passing spoken command if captured)
        if not focused:
            self._launch_terminal(env, command=command)

        if inline_command:
            self.speak_greeting(f"On it, {first}" if first else "On it")

    def _launch_terminal(self, env: dict, command: str = ""):
        pkg_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        python_bin = os.path.join(pkg_root, "venv", "bin", "python")
        if not os.path.exists(python_bin):
            python_bin = sys.executable
        entry_script = os.path.join(pkg_root, "main.py")
        if not os.path.exists(entry_script):
            entry_script = os.path.join(pkg_root, "cli.py")

        cmd_flag = f" --command {shlex.quote(command)}" if command else ""
        # the printf keeps 'jarvis' in the window title so wmctrl can find it later
        cmd_str = (
            f"printf '\\033]0;jarvis\\007'; cd {shlex.quote(pkg_root)} && "
            f"JARVIS_WOKEN=1 {shlex.quote(python_bin)} {shlex.quote(entry_script)} cli{cmd_flag}; exec bash"
        )
        quiet = dict(env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        launchers = [
            ("gnome-terminal", ["gnome-terminal", "--title=jarvis", "--", "bash", "-c", cmd_str]),
            ("kitty", ["kitty", "--title", "jarvis", "bash", "-c", cmd_str]),
            ("konsole", ["konsole", "-e", "bash", "-c", cmd_str]),
            ("xfce4-terminal", ["xfce4-terminal", "--title=jarvis", "-e", f"bash -c \"{cmd_str}\""]),
            ("alacritty", ["alacritty", "--title", "jarvis", "-e", "bash", "-c", cmd_str]),
            ("x-terminal-emulator", ["x-terminal-emulator", "-e", "bash", "-c", cmd_str]),
            ("xterm", ["xterm", "-T", "jarvis", "-e", "bash", "-c", cmd_str]),
        ]
        for binary, argv in launchers:
            if shutil.which(binary):
                try:
                    subprocess.Popen(argv, **quiet)
                    log.info("Launched Jarvis in %s", binary)
                    return
                except Exception:
                    log.exception("Could not launch %s", binary)
        log.error("No supported terminal emulator found to launch Jarvis")

    def speak_greeting(self, message: str):
        """Speak a short confirmation (in a thread). Mic is muted meanwhile so Jarvis can't hear itself."""
        self._muted_until = time.time() + 4.0
        done_ev = threading.Event()
        self._tts_done_event = done_ev

        def _speak():
            try:
                if shutil.which("spd-say"):
                    try:
                        subprocess.run(["spd-say", "-w", "-y", "en", message], timeout=6)
                        return
                    except Exception:
                        pass
                try:
                    import pyttsx3
                    engine = pyttsx3.init()
                    engine.say(message)
                    engine.runAndWait()
                    return
                except Exception:
                    pass
                if shutil.which("espeak"):
                    try:
                        subprocess.run(["espeak", message], timeout=4)
                        return
                    except Exception:
                        pass
                try:
                    sys.stdout.write("\a")
                    sys.stdout.flush()
                except Exception:
                    pass
            finally:
                done_ev.set()

        threading.Thread(target=_speak, daemon=True, name="WakeGreeting").start()

    # ---------------------------------------------------------- listen loop

    def _listen_loop(self):
        chunk_bytes = int(self.sample_rate * self.CHUNK_SEC) * 2  # S16_LE
        env = self._get_desktop_env()

        while self._running:
            cmd = self._cached_cmd or self._find_audio_recorder()
            if not cmd:
                log.warning("No working audio recorder (install pulseaudio-utils / alsa-utils / pipewire). Retrying...")
                time.sleep(5)
                continue
            try:
                self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                              bufsize=chunk_bytes * 8, env=env)
            except Exception:
                log.exception("Could not start recorder %s", cmd)
                self._cached_cmd = None
                time.sleep(2)
                continue

            log.info("Listening via: %s", " ".join(cmd))
            started = time.time()
            self._consume_stream(self._proc, chunk_bytes, skip_wav_header=(cmd[0] == "pw-record"))

            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None
            # Stream died quickly -> re-probe next time; stayed up a while -> reuse the same command
            self._cached_cmd = cmd if time.time() - started > 10 else None
            if self._running:
                log.warning("Audio stream ended; restarting in 1s")
                time.sleep(1)

    def _consume_stream(self, proc: subprocess.Popen, chunk_bytes: int, skip_wav_header: bool = False):
        if skip_wav_header:
            head = proc.stdout.read(44)  # pw-record to stdout prepends a WAV header
            if not head.startswith(b"RIFF"):
                log.debug("pw-record: no WAV header found")

        preroll = deque(maxlen=self.PREROLL_CHUNKS)
        speech: List[np.ndarray] = []
        active = False
        silent = 0
        voiced = 0
        floor: Optional[float] = None
        calib: List[float] = []
        dead_chunks = 0
        last_report = time.time()
        level_acc: List[float] = []

        while self._running and proc.poll() is None:
            raw = proc.stdout.read(chunk_bytes)
            if not raw or len(raw) < chunk_bytes:
                break  # EOF -> recorder died

            samples = np.frombuffer(raw, dtype=np.int16)
            rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))
            level_acc.append(rms)

            # Mic-is-dead detection (muted / wrong source): total digital silence
            dead_chunks = dead_chunks + 1 if rms < 0.5 else 0
            if dead_chunks == 50:
                log.warning("Microphone delivers pure silence for 5s - it is muted or the wrong input is selected")

            # Periodic level report so you can SEE what the mic is doing
            if time.time() - last_report > 60:
                log.info("mic level: avg rms=%.0f max=%.0f  noise floor=%.0f  trigger threshold=%.0f",
                         np.mean(level_acc), np.max(level_acc), floor or 0, self.energy_threshold)
                level_acc.clear()
                last_report = time.time()

            # Ignore audio while Jarvis is speaking / right after a trigger
            if time.time() < self._muted_until:
                speech, active, silent, voiced = [], False, 0, 0
                preroll.clear()
                continue

            # Initial 1s calibration of the room noise floor
            if floor is None:
                calib.append(rms)
                if len(calib) >= 10:
                    floor = min(float(np.mean(calib)), 2000.0)
                    self.energy_threshold = max(self.min_energy, floor * 2.5)
                    log.info("calibrated: noise floor=%.0f -> speech threshold=%.0f", floor, self.energy_threshold)
                preroll.append(samples)
                continue

            threshold = max(self.min_energy, floor * 2.5)
            self.energy_threshold = threshold

            if not active:
                if rms >= threshold:
                    active = True
                    silent = 0
                    voiced = 1
                    speech = list(preroll) + [samples]
                else:
                    floor = 0.98 * floor + 0.02 * rms  # slowly track ambient noise
                    preroll.append(samples)
                continue

            speech.append(samples)
            if rms >= threshold:
                silent = 0
                voiced += 1
            else:
                silent += 1
            if silent >= self.END_SILENCE_CHUNKS or len(speech) >= self.MAX_UTTERANCE_CHUNKS:
                audio = np.concatenate(speech)
                n_voiced = voiced
                speech, active, silent, voiced = [], False, 0, 0
                preroll.clear()
                if n_voiced >= self.MIN_VOICED_CHUNKS:
                    self._async_process_audio(audio)
                else:
                    log.debug("ignored short noise burst (%d chunks)", n_voiced)

    def _async_process_audio(self, audio_data: np.ndarray):
        """Transcribe off-thread so the audio stream is never paused."""
        if self._is_processing:
            log.debug("busy transcribing, dropped one utterance")
            return
        self._is_processing = True

        def _worker():
            try:
                self._process_audio_chunk(audio_data)
            finally:
                self._is_processing = False

        threading.Thread(target=_worker, daemon=True, name="WakeWordWorker").start()

    def _process_audio_chunk(self, audio_data: np.ndarray):
        try:
            text = self._transcribe(audio_data)
        except Exception:
            log.exception("Transcription failed")
            return
        if not text:
            return
        matched = self.is_wake_phrase(text)
        log.info("heard: %r  -> %s", text, "WAKE" if matched else "no match")
        if matched and time.time() - self._last_trigger > self.COOLDOWN_SEC:
            inline_cmd = self._extract_inline_command(text)
            self.trigger_wake(inline_command=inline_cmd)

    # ---------------------------------------------------------- start / stop

    def start(self):
        with self._lock:
            if self._running:
                return
            self._running = True
            threading.Thread(target=self._load_whisper_model, daemon=True, name="WhisperPreload").start()
            self._thread = threading.Thread(target=self._listen_loop, daemon=True, name="JarvisWakeWordListener")
            self._thread.start()
            log.info("Wake word listener started (model=%s, language=%s)", self.model_name, self.language)

    def stop(self):
        with self._lock:
            self._running = False
            if self._proc:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=1.5)
                self._thread = None

    def is_alive(self) -> bool:
        return self._running and bool(self._thread and self._thread.is_alive())


# ---------------------------------------------------------------- diagnose

def _read_seconds(cmd: List[str], seconds: float, env: dict, sample_rate: int) -> np.ndarray:
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    want = int(seconds * sample_rate) * 2
    buf = b""
    t0 = time.time()
    try:
        while len(buf) < want and time.time() - t0 < seconds + 3:
            data = p.stdout.read(min(3200, want - len(buf)))
            if not data:
                break
            buf += data
    finally:
        p.terminate()
    err = b""
    try:
        err = p.stderr.read() or b""
    except Exception:
        pass
    if cmd[0] == "pw-record" and buf.startswith(b"RIFF"):
        buf = buf[44:]
    if not buf:
        raise RuntimeError(f"{cmd[0]} produced no audio. stderr: {err.decode(errors='ignore').strip()[:300]}")
    return np.frombuffer(buf[: len(buf) // 2 * 2], dtype=np.int16)


def diagnose() -> int:
    _setup_logging(to_stderr=False)
    ok = lambda s: print(f"  [ OK ] {s}")
    bad = lambda s: print(f"  [FAIL] {s}")
    info = lambda s: print(f"  [ .. ] {s}")
    cfg = {}
    try:
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
        from core.config import load_config
        cfg = load_config()
    except Exception as e:
        info(f"could not load Jarvis config ({e}); using defaults")
    l = WakeWordListener(config=cfg)
    problems = 0

    print("\n1. Python packages")
    try:
        import whisper  # noqa: F401
        ok("openai-whisper importable")
    except Exception as e:
        bad(f"whisper not importable in THIS python ({sys.executable}): {e}")
        problems += 1

    print("\n2. Microphone tools")
    found = [c for c in ("parec", "arecord", "pw-record") if shutil.which(c)]
    if found:
        ok("found: " + ", ".join(found))
    else:
        bad("none of parec / arecord / pw-record installed  ->  sudo apt install pulseaudio-utils alsa-utils")
        return 1

    print("\n3. Which recorder works")
    cmd = l._find_audio_recorder()
    if not cmd:
        bad("every recorder exited immediately (mic busy / no input device). Check Settings > Sound > Input")
        return 1
    ok("using: " + " ".join(cmd))

    print("\n4. Mic level  -  stay SILENT for 2 seconds...")
    env = l._get_desktop_env()
    try:
        quiet = _read_seconds(cmd, 2, env, l.sample_rate)
        floor = float(np.sqrt(np.mean(quiet.astype(np.float32) ** 2)))
        ok(f"room noise rms = {floor:.0f}")
        if floor < 0.5:
            bad("pure digital silence: mic is muted or the wrong input device is selected")
            problems += 1
    except Exception as e:
        bad(str(e))
        return 1

    print("\n5. Now say  'Hey Jarvis'  (recording 4 seconds)...")
    time.sleep(0.5)
    try:
        clip = _read_seconds(cmd, 4, env, l.sample_rate)
    except Exception as e:
        bad(str(e))
        return 1
    peak_rms = max(float(np.sqrt(np.mean(clip[i:i + 1600].astype(np.float32) ** 2)))
                   for i in range(0, len(clip) - 1600, 1600))
    thr = max(l.min_energy, floor * 2.5)
    ok(f"loudest 100ms rms = {peak_rms:.0f}   (trigger threshold would be {thr:.0f})")
    if peak_rms < thr:
        bad("your voice is below the trigger threshold -> raise mic volume, or set "
            "'wake_word_min_energy' lower in ~/.jarvis/config.json")
        problems += 1

    print(f"\n6. Whisper ('{l.model_name}') transcription")
    try:
        t0 = time.time()
        text = l._transcribe(clip)
        ok(f"Whisper heard: {text!r}  ({time.time() - t0:.1f}s)")
        if l.is_wake_phrase(text):
            ok("MATCHES the wake word - detection works")
        else:
            bad("did not match 'jarvis'. Try the 'base' or 'small' model (config: wake_word_model)")
            problems += 1
    except Exception as e:
        bad(f"transcription failed: {e!r}")
        problems += 1

    print("\n7. Terminal launch")
    for t in ("gnome-terminal", "kitty", "konsole", "xfce4-terminal", "alacritty", "xterm"):
        if shutil.which(t):
            ok(f"terminal available: {t}")
            break
    else:
        bad("no supported terminal emulator found")
        problems += 1
    if os.environ.get("XDG_SESSION_TYPE") == "wayland":
        info("Wayland session: window focusing is limited, Jarvis will not spawn duplicate terminals")

    print("\nRESULT:", "all checks passed" if not problems else f"{problems} problem(s) found - fix the [FAIL] lines above")
    return 1 if problems else 0


if __name__ == "__main__":
    if "--diagnose" in sys.argv:
        sys.exit(diagnose())

    _setup_logging(to_stderr=True)
    cfg = {}
    try:
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
        from core.config import load_config
        cfg = load_config()
    except Exception as e:
        log.warning("Could not load Jarvis config: %s", e)

    listener = WakeWordListener(config=cfg)
    listener.start()
    print("Jarvis wake word listener running. Say 'Hey Jarvis'. Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping...")
        listener.stop()
