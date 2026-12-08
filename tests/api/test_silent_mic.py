"""Тесты «разговор был, а микрофон молчал» и быстрого повторного разбора.

Запуск: python -m pytest tests/api -q
Почему отдельный файл: 7 декабря 13 минут разговора записались как 133 секунды комнаты и
телевизора, а человек искал поломку в файле. Теперь сервер сам говорит об этом словами.
"""
from __future__ import annotations

import struct
import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services" / "api"))

from vvoice.job import _mic_was_silent  # noqa: E402


def _wav(path: Path, seconds: float, amp: int, rate: int = 48000) -> Path:
    """Запись на заданное время: amp=0 — тишина, иначе ровный тон такой громкости."""
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        if amp == 0:
            handle.writeframes(bytes(seconds * rate * 2))
        else:
            tone = b"".join(struct.pack("<h", (1 if i % 40 < 20 else -1) * amp) for i in range(rate))
            handle.writeframes(tone * int(seconds))


def test_clean_silence_is_reported(tmp_path):
    assert _mic_was_silent(_wav(tmp_path / "tishina.wav", 12, 0)) is True


def test_real_speech_is_not_reported(tmp_path):
    assert _mic_was_silent(_wav(tmp_path / "rech.wav", 12, 12000)) is False


def test_quiet_voice_is_not_reported(tmp_path):
    # Тихий человек в комнате: приёмка поймала, что «ровный звук» заперел такой разговор.
    # Теперь любой слышимый звук уходит в обычный разбор, и «тишины» здесь нет.
    assert _mic_was_silent(_wav(tmp_path / "tiho.wav", 30, 2600)) is False


def test_background_below_hearing_threshold_is_silence(tmp_path):
    # Фон 1 % шкалы (замер: пик 0,009 при пороге 0,03) — неслышимый, это и есть тишина.
    assert _mic_was_silent(_wav(tmp_path / "fon.wav", 30, 300)) is True


def test_background_at_hearing_threshold_is_not_silence(tmp_path):
    # Фон 3 % шкалы и громче — уже слышно: запись уходит в обычный разбор, а не в «пустую».
    assert _mic_was_silent(_wav(tmp_path / "slyshno.wav", 30, 1000)) is False


def test_unreadable_file_does_not_claim_silence(tmp_path):
    broken = tmp_path / "slomanno.wav"
    broken.write_bytes(b"not a wav")
    assert _mic_was_silent(broken) is False
