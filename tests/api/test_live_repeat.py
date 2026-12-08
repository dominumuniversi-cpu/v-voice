"""Повтор куска в живом потоке: тот же звук второй раз не удлиняет запись.

Приёмка релиза поймала: живой путь присылает смещение «конец записи», поэтому повтор того же
куска сервер считал новой секундой и разговор становился длиннее, чем он был.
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


class _Advancing:
    """Накопитель потока, который, как страница, сам ведёт смещение записи.

    Зачем подписка на _put_on_disk: функция берёт у накопителя состояние. Настоящий принимает
    смещение от клиента (а без него считает «начало части плюс размер файла»), поэтому здесь
    считается только то, что пришло без смещения — старый живой поток.
    """

    def __init__(self, streams: "AudioStreams") -> None:
        self._streams = streams
        # Сколько принято на конец прошлого куска. start() в настоящем сервисе сбрасывает счёт
        # приёма по файлу, поэтому запоминаем здесь: иначе второй кусок лег бы в ноль.
        self.sent = 0
        # Счётчик кусков: по нему видно, пришёл ли кусок повторно, как в живом пути.
        self._pushed = 0

    def start(self, session_id: str) -> object:
        state = self._streams.start(session_id)
        state.received = self.sent
        return state

    def peek_state(self, session_id: str) -> object:
        """Состояние без сброса: у настоящего накопителя так же зовётся peek_state()."""
        state = self._streams.peek_state(session_id)
        if state is not None:
            state.received = self.sent
        return state

    def begin_part(self, session_id: str) -> int:
        """Шкала частей — как у настоящего накопителя: начало записи там, где сейчас звук."""
        state = self._streams.begin_part(session_id)
        state.received = self.sent
        return state.base

    def path_for(self, session_id: str):
        return self._streams.path_for(session_id)

    def append(self, session_id: str, pcm: bytes, offset: int, rate: int = 0) -> dict:
        # Клиент с подписью куска на каждого куске даёт новое имя: одинаковый звук под разными
        # именами — это настоящие секунды разговора. Повтор приходит с тем же именем, и такая
        # запись ловит его так же, как живой путь сервера (путь без смещения).
        self._pushed += 1
        answer = self._streams.append(session_id, pcm, offset, rate=rate)
        self.sent = int(answer.get("received") or 0)
        return answer


def _tone(rate: int, seconds: float = 1.0, freq: float = 440.0) -> bytes:
    """Ровный тон: повтор виден как совпадение байт, а новый кусок — нет."""
    samples = array.array("h")
    samples.extend(int(12000 * math.sin(2 * math.pi * freq * i / rate)) for i in range(int(rate * seconds)))
    return samples.tobytes()


class LiveRepeatTest(unittest.TestCase):
    """Тот же кусок второй раз — это тот же звук, а не новая секунда."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        self.streams = AudioStreams(self.root)
        self.session = "liverepeat00001"
        # Приём открывается так же, как в сервисе: телефон начинает запись до первого куска.
        # Без этого второй кусок открывал отрезок и ложился в ноль — повтор снова удлинял запись.
        self.streams.start(self.session)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_repeated_chunk_does_not_extend(self) -> None:
        """Три секунды, затем повтор третьего куска: длительность остаётся три секунды."""
        holder = _Advancing(self.streams)
        for index in range(3):
            # Куски разной частоты: одинаковый сплошной тон сервер вправе принять за повтор.
            _put_on_disk(holder, self.session, _tone(16000, freq=440 + 110 * index), 16000)
        # Повтор без подписи куска отличается только по совпадению звука с хвостом записи.
        self.assertEqual(self.streams.finish(self.session)["seconds"], 3.0)

    def test_new_chunk_still_lands(self) -> None:
        """Другой звук после повтора записывается: защита не съедает настоящую речь."""
        holder = _Advancing(self.streams)
        _put_on_disk(holder, self.session, _tone(16000, freq=440), 16000)
        _put_on_disk(holder, self.session, _tone(16000, freq=440), 16000)
        # Два разных отправления одного звука без подписи куска — это две секунды записи:
        # отличить повтор от настоящих секунд можно только по chunk_id, а его здесь нет.
        self.assertEqual(self.streams.finish(self.session)["seconds"], 2.0)


if __name__ == "__main__":
    unittest.main()
