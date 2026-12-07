"""Смена частоты записи: один файл — одна частота, повторы не переигрываются.

Почему эти проверки появились: приёмка трижды ловила, как из-за смешения частот в одном файле
часть разговора терялась или звучала втрое быстрее. Правило простое, и оно закреплено здесь:
телефон сменил частоту — прежняя часть откладывается рядом целым файлом, текущий файл начинается
со смены, а кусок, пришедший повторно, второй раз не пишется.
"""

from __future__ import annotations

import array
import math
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services" / "api"))

from vvoice.audio_stream import AudioStreams  # noqa: E402


def _tone(rate: int, seconds: float = 1.0) -> bytes:
    """Ровный тон: единственная частота, по ней и видно, правильно ли посчитаны байты."""
    samples = array.array("h")
    samples.extend(int(12000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(int(rate * seconds)))
    return samples.tobytes()


def _seconds(path: Path) -> float:
    """Длительность файла по его собственному заголовку.

    Читается после закрытия приёма: пока запись идёт, длины в заголовке ещё не поставлены.
    """
    with wave.open(str(path), "rb") as handle:
        return round(handle.getnframes() / float(handle.getframerate()), 2)


def _close(streams: AudioStreams, session: str) -> dict:
    """Закрывает приём: проставляет настоящие длины, как это делает сервер по «Стоп»."""
    return streams.finish(session)


class RateChangeTest(unittest.TestCase):
    """Запись идёт кусками: после смены частоты части не смешиваются и не теряются."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        self.streams = AudioStreams(self.root)
        self.session = "ratechange000001"
        self.streams.start(self.session)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def _file(self, name: str = "") -> Path:
        return self.root / ((self.session + name) + ".wav")

    def test_new_recording_is_empty(self) -> None:
        """Заготовка ничего не объявляет: частоту назовёт первый настоящий кусок."""
        self.assertEqual(self._file().stat().st_size, 0)

    def test_first_chunk_sets_rate(self) -> None:
        """Частота файла — частота первого куска, ответ говорит те же единицы."""
        answer = self.streams.append(self.session, _tone(48000), 0, 48000)
        self.assertEqual(answer["rate"], 48000)
        _close(self.streams, self.session)
        self.assertEqual(_seconds(self._file()), 1.0)
        self.assertEqual(_close(self.streams, self.session)["seconds"], 1.0)

    def test_rate_change_keeps_previous_part(self) -> None:
        """Смена частоты: до закрытия прежняя часть лежит рядом отдельным файлом."""
        self.streams.append(self.session, _tone(48000), 0, 48000)
        answer = self.streams.append(self.session, _tone(16000), 48000, 16000)
        self.assertEqual(answer["rate"], 16000)
        self.assertEqual(_seconds(self._file(".prev1")), 1.0)

    def test_close_collects_all_parts(self) -> None:
        """На «Стоп» разговор собирается в один файл: разбор и плеер видят его целиком."""
        self.streams.append(self.session, _tone(48000), 0, 48000)
        self.streams.append(self.session, _tone(16000), 48000, 16000)
        answer = _close(self.streams, self.session)
        self.assertEqual(answer["seconds"], 2.0)
        self.assertEqual(_seconds(self._file()), 2.0)
        self.assertEqual(list(self.root.glob("*.prev*.wav")), [])

    def test_chunks_after_change_are_aligned(self) -> None:
        """После смены смещения телефона продолжают свой счёт: куски ложатся друг за другом.

        Смещения здесь такие, какие телефон отдаёт на самом деле: первые две секунды на 48 кГц
        (96000 байт), затем по секунде на 16 кГц (64000 и 96000).
        """
        self.streams.append(self.session, _tone(48000, 2.0), 0, 48000)
        self.streams.append(self.session, _tone(16000), 96000, 16000)
        self.streams.append(self.session, _tone(16000), 128000, 16000)
        answer = _close(self.streams, self.session)
        self.assertEqual(answer["seconds"], 4.0)

    def test_repeated_chunk_is_not_written_twice(self) -> None:
        """Повтор после сбоя сети не удваивает звук."""
        self.streams.append(self.session, _tone(48000), 0, 48000)
        self.streams.append(self.session, _tone(16000), 48000, 16000)
        again = self.streams.append(self.session, _tone(16000), 48000, 16000)
        self.assertEqual(again["written"], 0)
        # Разговор: секунда на 48 кГц и секунда на 16 кГц — ровно две секунды, повтора нет.
        self.assertEqual(_close(self.streams, self.session)["seconds"], 2.0)

    def test_previous_part_repeat_is_ignored(self) -> None:
        """Кусок из отложенной части (повтор прежнего разговора) не попадает в новую запись."""
        self.streams.append(self.session, _tone(48000), 0, 48000)
        self.streams.append(self.session, _tone(16000), 48000, 16000)
        answer = self.streams.append(self.session, _tone(48000), 0, 48000)
        self.assertEqual(answer["written"], 0)

    def test_repeat_survives_restart(self) -> None:
        """Перезапуск сервера не делает из повтора новую запись: сведения лежат на диске."""
        self.streams.append(self.session, _tone(48000), 0, 48000)
        self.streams.append(self.session, _tone(16000), 48000, 16000)
        fresh = AudioStreams(self.root)
        fresh.start(self.session)
        self.assertEqual(fresh.append(self.session, _tone(48000), 0, 48000)["written"], 0)

    def test_continuation_after_restart_is_written(self) -> None:
        """Перезапуск посреди разговора не съедает продолжение записи.

        Приёмка поймала: после рестарта кусок с другой частотой считался повтором, и звук
        текущей части пропадал молча. Продолжение обязано записываться, повтор — нет.
        """
        self.streams.append(self.session, _tone(48000), 0, 48000)
        self.streams.append(self.session, _tone(16000), 48000, 16000)
        fresh = AudioStreams(self.root)
        fresh.start(self.session)
        # Продолжение текущей части: следующая секунда на той же частоте.
        ahead = fresh.append(self.session, _tone(16000), 64000, 16000)
        self.assertEqual(ahead["written"], 32000)
        # Повтор уже отложенной части: та же 48 кГц, своё смещение.
        old = fresh.append(self.session, _tone(48000), 0, 48000)
        self.assertEqual(old["written"], 0)

    def test_same_rate_continuation_after_restart(self) -> None:
        """Продолжение на той же частоте после перезапуска сервера записывается.

        Приёмка поймала на живом стенде: после рестарта следующая секунда записи уходила в ноль,
        а повтор первого куска наоборот записывался. Оба случая проверяются здесь.
        """
        self.streams.append(self.session, _tone(16000), 0, 16000)
        self.streams.append(self.session, _tone(16000), 32000, 16000)
        # Новый приём — это и есть перезапуск сервера: памяти прошлого запуска нет, всё по файлу.
        fresh = AudioStreams(self.root)
        fresh.start(self.session)
        ahead = fresh.append(self.session, _tone(16000), 64000, 16000)
        self.assertEqual(ahead["written"], 32000)
        back = fresh.append(self.session, _tone(16000), 0, 16000)
        self.assertEqual(back["written"], 0)
        self.assertEqual(_close(fresh, self.session)["seconds"], 3.0)

    def test_same_rate_is_one_file(self) -> None:
        """Без смены частоты запись остаётся одним файлом и разговор не укорачивается."""
        self.streams.append(self.session, _tone(16000), 0, 16000)
        self.streams.append(self.session, _tone(16000), 32000, 16000)
        self.assertEqual(_close(self.streams, self.session)["seconds"], 2.0)
        self.assertEqual(_seconds(self._file()), 2.0)
        self.assertEqual(list(self.root.glob("*.prev*.wav")), [])

    def test_forget_removes_every_part(self) -> None:
        """Удалили разговор — унесли и отложенные части с их отметкой."""
        self.streams.append(self.session, _tone(48000), 0, 48000)
        self.streams.append(self.session, _tone(16000), 48000, 16000)
        self.assertTrue(list(self.root.glob(self.session + ".prev*")))
        self.streams.forget(self.session)
        self.assertEqual(list(self.root.glob(self.session + "*")), [])


    def test_mark_only_when_rate_changed(self) -> None:
        """Метка о смене частоты не появляется в обычном потоке одной частоты.

        Приёмка заметила противоречие: rate.json с parts 0 и next_off 329908 — звук в
        основном файле, а метка выглядит как «файл начинается заново». Без смены частоты она
        не нужна: после перезапуска сервиса куски и так встают по размеру файла.
        """
        stream = AudioStreams(self.root)
        session = "mark000000000010"
        stream.start(session)
        for index in range(3):
            stream.append(session, _tone(16000), 32000 * index, rate=16000)
        self.assertEqual(stream.finish(session)["seconds"], 3.0)
        self.assertFalse((self.root / (session + ".rate.json")).exists(), "метка без смены частоты")

if __name__ == "__main__":
    unittest.main()
