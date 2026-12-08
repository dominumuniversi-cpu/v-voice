"""Длинная запись расшифровывается кусками: предел провайдера — не предел разговора.

Приёмка 8 декабря: запись 35 минут (56 МБ) осталась без расшифровки — сервер отвечал
«запись больше 24 МБ: провайдер такой файл не примет». Звук был цел, а окно разбора
показывало пустоту, и человек решил, что записи нет.
"""
from __future__ import annotations

import array
import math
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'services' / 'api'))

from vvoice.providers.fake_asr import Segment  # noqa: E402
from vvoice.providers.wav_slices import SLICE_S, split_wav, transcribe_in_parts  # noqa: E402

RATE = 16000


def _wav(path: Path, seconds: float, rate: int = RATE) -> Path:
    """Ровный тон заданной длины: длина записи видна по файлу и по временам реплик."""
    samples = array.array('h')
    samples.extend(int(12000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(int(rate * seconds)))
    with wave.open(str(path), 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    return path


class _Recorder:
    """Провайдер-пустышка: помнит, какие файлы ему давали, и отвечает репликой по файлу."""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def transcribe_file(self, path: str) -> list[Segment]:
        with wave.open(path, 'rb') as handle:
            seconds = handle.getnframes() / float(handle.getframerate())
        self.calls.append(round(seconds))
        return [Segment(start_s=0.5, end_s=min(seconds, 1.5), text='реплика')]


class LongRecordingTest(unittest.TestCase):
    """Запись любой длины разбирается: режем на куски и склеиваем время."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.dir = Path(self._dir.name)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_short_recording_is_one_request(self) -> None:
        """Короткая запись — один запрос, как раньше: нарезка не удорожает обычный разговор."""
        path = _wav(self.dir / 'short.wav', 30)
        provider = _Recorder()
        segments = transcribe_in_parts(provider, str(path))
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(round(segments[0].start_s, 1), 0.5)

    def test_long_recording_is_sliced_and_times_shifted(self) -> None:
        """Длинная запись идёт кусками, а время реплик считается от начала разговора."""
        path = _wav(self.dir / 'long.wav', SLICE_S * 2 + 30)
        provider = _Recorder()
        segments = transcribe_in_parts(provider, str(path))
        self.assertEqual(len(provider.calls), 3)
        self.assertEqual(provider.calls, [SLICE_S, SLICE_S, 30])
        # Третья реплика идёт из третьего куска: её время сдвинуто на две полные части.
        self.assertAlmostEqual(segments[-1].start_s, SLICE_S * 2 + 0.5, places=1)

    def test_slices_keep_format(self) -> None:
        """Кусок — настоящий WAV того же формата: провайдер не должен замечать нарезку."""
        path = _wav(self.dir / 'two.wav', SLICE_S + 10)
        pieces = split_wav(path.read_bytes())
        self.assertEqual(len(pieces), 2)
        with wave.open(__import__('io').BytesIO(pieces[1][0]), 'rb') as handle:
            self.assertEqual(handle.getframerate(), RATE)
            self.assertEqual(handle.getnchannels(), 1)
            self.assertEqual(handle.getsampwidth(), 2)
        self.assertAlmostEqual(pieces[1][1], float(SLICE_S), places=3)


if __name__ == '__main__':
    unittest.main()
