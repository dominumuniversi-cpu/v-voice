"""Живой поток страницы: кусок за куском, без потерь и без повторов.

Почему эта проверка появилась: приёмка релиза поймала, что путь страницы (/stream) терял
звук после смены частоты — 3 секунды на 48 кГц и 6 на 16 кГц давали 4 секунды записи вместо 9.
Тесты батч-приёма этого не видели: они зовут append() напрямую со смещениями из своей шкалы,
а страница идёт через _put_on_disk и шкалу накопителя.
"""

from __future__ import annotations

import array
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services" / "api"))

from vvoice.audio_stream import AudioStreams  # noqa: E402
from vvoice.live_sessions import _put_on_disk  # noqa: E402


def _tone(rate: int, seconds: float = 1.0) -> bytes:
    """Ровный тон: по нему видно, сколько звука легло в файл."""
    samples = array.array("h")
    samples.extend(int(12000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(int(rate * seconds)))
    return samples.tobytes()


class LiveStreamDiskTest(unittest.TestCase):
    """Страница присылает куски подряд — файл обязан расти ровно на их длину."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        self.streams = AudioStreams(self.root)
        self.session = "livestream000001"
        self.streams.start(self.session)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_every_chunk_lands(self) -> None:
        """Девять секунд подряд: каждая проходит в файл, ни одна не считается повтором."""
        for index in range(9):
            self.assertTrue(_put_on_disk(self.streams, self.session, _tone(16000), 16000), index)
        self.assertEqual(self.streams.finish(self.session)["seconds"], 9.0)

    def test_rate_change_keeps_sound(self) -> None:
        """Смена частоты посреди живого разговора: три секунды на 48 кГц и шесть на 16."""
        for _ in range(3):
            _put_on_disk(self.streams, self.session, _tone(48000), 48000)
        for _ in range(6):
            _put_on_disk(self.streams, self.session, _tone(16000), 16000)
        answer = self.streams.finish(self.session)
        self.assertEqual(answer["seconds"], 9.0)
        self.assertEqual(answer["repeated_bytes"], 0)

    def test_repeat_is_not_written_twice(self) -> None:
        """Телефон переслал тот же кусок: второй раз звук не пишется."""
        _put_on_disk(self.streams, self.session, _tone(16000), 16000)
        _put_on_disk(self.streams, self.session, _tone(16000), 16000)
        self.assertEqual(self.streams.finish(self.session)["seconds"], 2.0)


if __name__ == "__main__":
    unittest.main()
