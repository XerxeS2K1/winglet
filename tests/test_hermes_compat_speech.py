"""Speech lives in `speech.*` from Hermes v1.1 and in `tools.*` before. Winglet must use whichever exists."""
import contextlib
import importlib.util
import sys
import types

import pytest

from plugin import hermes_api


def _fake(monkeypatch, name, **attrs):
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, mod)


def _gone(monkeypatch, *names):
    for name in names:
        monkeypatch.setitem(sys.modules, name, None)  # an import of it raises ImportError


def _tts(monkeypatch):
    _fake(monkeypatch, "tools.tts_tool", text_to_speech_tool=lambda **kw: "{}",
          _get_provider=lambda cfg: "edge", _load_tts_config=lambda: {})


needs_v11 = pytest.mark.skipif(importlib.util.find_spec("speech") is None, reason="needs Hermes 1.1 speech package")


@needs_v11
def test_real_hermes_1_1_speech_is_available():
    assert hermes_api.speech_available() is True


@needs_v11
def test_real_hermes_1_1_reports_its_speech_to_text_provider(monkeypatch):
    monkeypatch.setattr(hermes_api, "_profile_scope", contextlib.nullcontext)
    import speech.transcription.transcriber as stt
    monkeypatch.setattr(stt, "_load_stt_config", lambda: {"provider": "local"})
    monkeypatch.setattr(stt, "_get_provider", lambda cfg: "local")
    assert hermes_api.SpeechBackend().status()["stt"]["provider"] == "local"


@needs_v11
async def test_real_hermes_1_1_transcribes_through_its_own_function(monkeypatch, tmp_path):
    monkeypatch.setattr(hermes_api, "_profile_scope", contextlib.nullcontext)
    import speech.transcription.transcriber as stt
    monkeypatch.setattr(stt, "transcribe_audio", lambda path, **kw:
                        {"success": True, "transcript": "A spoken question", "provider": "local"})
    result = await hermes_api.SpeechBackend().transcribe(str(tmp_path / "a.wav"), "audio/wav")
    assert result["text"] == "A spoken question"


async def test_older_hermes_layout_still_works(monkeypatch, tmp_path):
    monkeypatch.setattr(hermes_api, "_profile_scope", contextlib.nullcontext)
    _gone(monkeypatch, "speech.voice.mode", "speech.transcription.transcriber")
    _fake(monkeypatch, "tools.voice_mode", transcribe_recording=lambda p: {"success": True, "transcript": "old", "provider": "x"})
    _fake(monkeypatch, "tools.transcription_tools", _get_provider=lambda cfg: "old-stt", _load_stt_config=lambda: {})
    _tts(monkeypatch)
    backend = hermes_api.SpeechBackend()
    assert backend.available() and backend.status()["stt"]["provider"] == "old-stt"
    assert (await backend.transcribe(str(tmp_path / "a.wav"), "audio/wav"))["text"] == "old"


def test_speech_is_unavailable_only_when_both_layouts_lack_it(monkeypatch):
    _gone(monkeypatch, "speech.voice.mode", "tools.voice_mode")
    _tts(monkeypatch)
    assert hermes_api.speech_available() is False
