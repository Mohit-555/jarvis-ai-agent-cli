"""
voice package for Jarvis AI Agent
Includes WakeWordListener and voice interaction utilities.
"""

__all__ = ["WakeWordListener", "is_wake_service_running"]


def __getattr__(name: str):
    if name in ("WakeWordListener", "is_wake_service_running"):
        from . import wake_word
        return getattr(wake_word, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
