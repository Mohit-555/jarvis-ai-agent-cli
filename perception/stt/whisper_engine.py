import os
import tempfile
import threading

import numpy as np

_WHISPER_MODEL = {}
_MODEL_LOCK = threading.Lock()


class WhisperEngine:
    def __init__(self, model_name=None):
        if isinstance(model_name, dict):
            model_name = (
                model_name.get("wake_word_model")
                or model_name.get("stt_model")
                or "base"
            )
        self.model_name = str(model_name) if model_name else "tiny"
        self._model = None

    def _load_model(self):
        if self._model is not None:
            return self._model
        with _MODEL_LOCK:
            if self.model_name in _WHISPER_MODEL:
                self._model = _WHISPER_MODEL[self.model_name]
                return self._model
            try:
                import whisper
                model = whisper.load_model(self.model_name)
                _WHISPER_MODEL[self.model_name] = model
                self._model = model
                return model
            except Exception as e:
                raise RuntimeError(f"Failed to load whisper model: {e}")

    def transcribe(self, audio_path, language=None, initial_prompt=None):
        model = self._load_model()
        result = model.transcribe(
            audio_path,
            fp16=False,
            language=language,
            initial_prompt=initial_prompt,
            condition_on_previous_text=False,
            temperature=0.0,
        )
        return (result.get("text") or "").strip()

    def transcribe_array(self, audio_array, language=None, initial_prompt=None):
        model = self._load_model()
        arr = np.asarray(audio_array)
        if arr.dtype == np.int16:
            arr = arr.astype(np.float32) / 32768.0
        else:
            arr = arr.astype(np.float32)
        if arr.ndim > 1:
            arr = arr.flatten()
        # Normalize quiet laptop mic recordings gently (max 20x)
        peak = float(np.max(np.abs(arr))) if arr.size else 0.0
        if 0.0 < peak < 0.5:
            arr = arr * min(0.5 / peak, 20.0)
        result = model.transcribe(
            arr,
            fp16=False,
            language=language,
            initial_prompt=initial_prompt,
            condition_on_previous_text=False,
            temperature=0.0,
        )
        return (result.get("text") or "").strip()
