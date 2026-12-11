"""Public exports for the SoundFX cog package."""

from .audio import PCMCache, PCMMixerSource, convert_and_normalize_to_pcm
from .cog import SoundFXCog
from .store import SoundConfigStore
from .utils import parse_message_trigger, parse_standalone_emoji
from .voice import VoiceManager

__all__ = [
    "PCMCache",
    "PCMMixerSource",
    "SoundConfigStore",
    "SoundFXCog",
    "VoiceManager",
    "convert_and_normalize_to_pcm",
    "parse_message_trigger",
    "parse_standalone_emoji",
]
