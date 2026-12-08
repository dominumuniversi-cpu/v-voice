"""Повтор куска в живом потоке по его идентификатору: звук не пишется второй раз.

Приёмка релиза поймала: живой путь присылает смещение «конец записи», поэтому повтор того же
куска считался новой секундой и разговор удлинялся. Теперь клиент даёт куску имя, а сервер
помнит последние имена сессии.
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
from vvoice.live_sessions import LiveSessions, push_chunk  # noqa: E402


class _Provider:
    """Распознаватель-заглушка: текста не даёт, важно только, что звук принят."""

    wants_file = False

    def stream(self, pcm):
        return []


def _tone(rate: int, seconds: float = 1.0, freq: float = 440.0) -> bytes:
    """Ровный тон: одинаковый вызов даёт одинаковые байты, другой freq — другой звук."""
    samples = array.array("h")
    samples.extend(int(12000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(int(rate * seconds)))
    return samples.tobytes()


class ChunkIdRepeatTest(unittest.TestCase):
    """Тот же кусок с тем же именем не удлиняет запись."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        self.streams = AudioStreams(self.root)
        self.sessions = LiveSessions()
        self.session = "chunkid000000001"
        self.streams.start(self.session)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def _push(self, chunk_id: str, rate: int = 16000, freq: float = 440.0) -> dict:
        code, body = push_chunk(self.sessions, self.session, _tone(rate, freq=freq),
                                provider_factory=lambda name: _Provider(),
                                streams=self.streams, rate=rate, chunk_id=chunk_id)
        self.assertEqual(code, 200)
        return body

    def test_repeated_chunk_id_is_not_written(self) -> None:
        """Три куска, затем повтор третьего: длительность остаётся три секунды."""
        # Три РАЗНЫХ куска: сплошной одинаковый тон — это один и тот же звук, а не три секунды
        # разговора, и сервер вправе не различить его с повтором. Разные частоты делают куски разными.
        for index, freq in enumerate((440.0, 550.0, 660.0)):
            self._push("c%d" % index, freq=freq)
        answer = self._push("c2", freq=660.0)
        self.assertTrue(answer.get("repeated"))
        self.assertEqual(self.streams.finish(self.session)["seconds"], 3.0)

    def test_new_chunk_still_lands(self) -> None:
        """Другой кусок с другим именем записывается как обычно."""
        self._push("a1")
        self._push("a1")
        # Название новое и звук новый: сплошной одинаковый тон здесь — законные секунды записи.
        self._push("a2", freq=880)
        self.assertEqual(self.streams.finish(self.session)["seconds"], 2.0)


if __name__ == "__main__":
    unittest.main()
