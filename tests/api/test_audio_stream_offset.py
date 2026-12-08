"""Смещение куска от клиента: сервер кладёт звук по месту клиента, а не «в конец».

Зачем: страница присылала «конец записи» как позицию куска, и каждый потерянный кусок
сдвигал все следующие — разговор удлинялся, время реплик уезжало. Теперь клиент знает,
откуда кусок в ег�� записи (offset), и сервер обязан этому верить: дыра остаётся дырой,
перекрытие пишется только хвостом, а кусок «позади записи» отвергается ответом 409.
"""

from __future__ import annotations

import array
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services" / "api"))

from vvoice.audio_stream import AudioStreams, OffsetBehind  # noqa: E402

RATE = 16000


def _tone(seconds: float, freq: float = 440.0, rate: int = RATE) -> bytes:
    """Ровный тон заданной длины: длину куска видно по байтам, повтор — по совпадению."""
    samples = array.array("h")
    samples.extend(int(12000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(int(rate * seconds)))
    return samples.tobytes()


class OffsetTest(unittest.TestCase):
    """Клиент говорит, где кусок живёт в его записи; сервер кладёт его туда."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.streams = AudioStreams(Path(self._dir.name))
        self.session = "offsettest00001"
        self.streams.start(self.session)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_gap_stays_gap(self) -> None:
        """Кусок потерялся: следующий встаёт по своему месту, дыра остаётся тишиной.

        Это главная причина «записано 4 минуты вместо 3»: сервер дописывал куски в конец,
        и потерянный отрезок не оставлял дыры, а удлинял разговор.
        """
        self.streams.append(self.session, _tone(1.0, 440), 0, rate=RATE)
        # Второй кусок потерян; третий знает, что он в записи на 2-й секунде.
        answer = self.streams.append(self.session, _tone(1.0, 660), 2 * RATE * 2, rate=RATE)
        self.assertEqual(answer["gaps"], 1)
        self.assertEqual(answer["gap_bytes"], RATE * 2)
        end = self.streams.finish(self.session)
        self.assertEqual(end["seconds"], 3.0)
        self.assertEqual(end["gaps"], 1)

    def test_overlap_tail_only(self) -> None:
        """Перекрытие пишется только хвостом: повтор начала не удваивает длительность."""
        first = _tone(2.0, 440)
        self.streams.append(self.session, first, 0, rate=RATE)
        # Второй кусок начинается на секунду раньше конца первого: ложится только его вторая секунда.
        second = _tone(2.0, 660)
        answer = self.streams.append(self.session, second, RATE * 2, rate=RATE)
        self.assertEqual(answer["written"], RATE * 2)
        self.assertEqual(self.streams.finish(self.session)["seconds"], 3.0)

    def test_offset_behind_refused(self) -> None:
        """Кусок позади записи отвергается, а файл не меняется: старый кусок не затирает новый.

        Отказ возможен только когда шкала части уже задана при открытии приёма: иначе приём
        открывается с началом шкалы первого пришедшего куска (так живёт телефон с /audio/start).
        """
        self.streams.begin_part(self.session)
        # Новый звук под своим именем: тот же звук признаётся повтором до всякой проверки места.
        self.streams.append(self.session, _tone(1.0, 440), RATE * 2, rate=RATE)
        before = self.streams.path_for(self.session).stat().st_size
        with self.assertRaises(OffsetBehind) as raised:
            self.streams.append(self.session, _tone(1.0, 660), 0, rate=RATE)
        self.assertEqual(raised.exception.received, RATE * 2)
        self.assertEqual(self.streams.path_for(self.session).stat().st_size, before)

    def test_legacy_client_without_offset_still_writes(self) -> None:
        """Старый клиент без смещения пишет куски подряд — путь без смещения не сломан."""
        self.streams.append(self.session, _tone(1.0, 440), 0, rate=RATE)
        answer = self.streams.append(self.session, _tone(1.0, 550), RATE * 2, rate=RATE)
        self.assertEqual(answer["written"], RATE * 2)
        self.assertEqual(self.streams.finish(self.session)["seconds"], 2.0)


if __name__ == "__main__":
    unittest.main()
