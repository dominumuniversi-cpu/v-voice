"""Страница досылает остаток живого потока на «Стоп»: хвост короче секунды не теряется.

Приёмка релиза поймала: 11 секунд разговора давали 4 секунды записи, потому что кусок уходил
только по достижении секунды, а остаток при нажатии «Стоп» выбрасывался целиком.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve()
PAGE = next((candidate for candidate in (
    _HERE.parents[2] / "services" / "api" / "web" / "index.html",  # репозиторий
    _HERE.parents[1].parent / "web" / "index.html",              # контейнер: /app/web/index.html
) if candidate.exists()), None)


class PageTailFlushTest(unittest.TestCase):
    """Код страницы проверяем по тексту: хвост обязан уходить до закрытия приёма."""

    @classmethod
    def setUpClass(cls) -> None:
        if PAGE is None:
            raise unittest.SkipTest("страница не найдена рядом с тестом")
        cls.page = PAGE.read_text(encoding="utf-8")

    def test_stop_flushes_remainder(self) -> None:
        """В stop() остаток буфера отправляется и ожидается перед закрытием."""
        stop = self.page[self.page.index("async function stop("):]
        stop = stop[:stop.index("\nasync function ", 10)]
        self.assertIn("liveBuf.length", stop, "на «Стоп» нет досылки остатка")
        self.assertIn("queueLive(tail)", stop, "остаток не отправляется в поток")
        # Хвост дожидается с пределом времени: зависшая отправка держала «Останавливаю…» вечно.
        self.assertIn("withTimeout(liveChain", stop, "остаток не дожидается перед закрытием")

    def test_buffer_lives_outside_start(self) -> None:
        """Буфер объявлен на уровне страницы: иначе stop() его не видит."""
        self.assertRegex(self.page, r"let liveBuf=\[\], liveFrames=0;")

    def test_start_clears_buffer(self) -> None:
        """Новая запись начинается с чистого буфера."""
        start = self.page[self.page.index("async function start("):]
        self.assertIn("liveBuf=[];liveFrames=0;", start[:6000], "буфер не чистится на старте")

    def test_local_copy_flushed_on_stop(self) -> None:
        """Копия на устройстве дописывается до конца: остаток короче полусекунды."""
        self.assertIn("recorder.flush=flush;", self.page, "нет способа сбросить остаток копии")
        stop = self.page[self.page.index("async function stop("):]
        stop = stop[:stop.index("\nasync function ", 10)]
        # Сброс остатка копии — с пределом времени: зависший flush не должен держать «Стоп» молча.
        self.assertIn("withTimeout(recorder.flush?.()", stop, "на «Стоп» остаток копии не сбрасывается")

    def test_streamed_marker_for_every_copy(self) -> None:
        """Отметка «звук уже на сервере» ставится и копии в OPFS."""
        self.assertIn("else if(lockRec){lockRec.streamBytes+=bytes.length}", self.page)
    def test_opfs_write_uses_object_form(self) -> None:
        """В OPFS пишем только объектом: write(позиция, байты) в Chrome пишет число, а не звук.

        Проверено живьём: write(0, 12 байт) давал файл в 1 байт со значением 48 вместо 12 байт «RIFF».
        Поэтому копия на устройстве оставалась пустой — 7 байт вместо часов звука (нашла приёмка).
        """
        block = self.page[self.page.index("async function writeLocal("):]
        stop_at = block.find("// IndexedDB без библиотек")
        block = block[:stop_at] if stop_at > 0 else block[:4000]
        self.assertNotRegex(block, r"out\.write\(\s*\d", "позиционная запись в OPFS: браузер запишет число")
        self.assertIn("type:'write',position:44+off", block, "звук не пишется объектом с позицией")
        self.assertIn("type:'write',position:0", block, "заголовок не пишется объектом")

    def test_resend_keeps_stream_session(self) -> None:
        """Досылка берёт адрес приёма из карточки записи, а не открывает новую сессию.

        Приёмка раунда 14: если /sessions/open не ответил, адрес приёма нигде не сохранялся,
        и «На сервер» первым нажатием заводила ВТОРУЮ сессию — так появились записи-осколки.
        """
        self.assertIn("recorder.streamSid=liveSession", self.page, "адрес приёма не кладётся в карточку сразу")
        self.assertIn("let sid=card0.streamSid||session;", self.page, "досылка не смотрит в карточку")

    def test_copy_header_is_current(self) -> None:
        """Длина в заголовке копии правится на каждом сбросе.

        Приёмка: заголовок отставал на 10 секунд, и проигрыватель обрезал конец записи.
        """
        block = self.page[self.page.index("async function writeLocal("):]
        block = block[:block.index("async function idbPut") if "async function idbPut" in block else block.index("// IndexedDB без библиотек")]
        self.assertIn("wavHeader(recorder.bytes,rate)", block, "длина копии не проставляется")
        self.assertNotIn("headAt", block, "заголовок правится не каждый раз")
    def test_resend_is_locked(self) -> None:
        """Две досылки одной записи не идут одновременно.

        Приёмка раунда 14: второй таб или устаревшая кнопка запускали передачу параллельно,
        обе видели карточку «ещё не передано» и обе открывали приём — две копии разговора.
        """
        self.assertIn("if(UPLOADING.has(recorderId))", self.page, "нет замка на досылку")
        self.assertIn("finally{UPLOADING.delete(recorderId)}", self.page, "замок не снимается при ошибке")

    def test_no_duplicate_when_already_uploaded(self) -> None:
        """Запись, которую уже передавали, не заводит на сервере вторую копию."""
        self.assertIn("card0.uploaded", self.page, "нет защиты от второй копии разговора")
    def test_new_receive_only_on_gone(self) -> None:
        """Новый приём открывается только по 404/410, а не по любому отказу.

        Приёмка раунда 14: сеть недоступна — ответ пустой, условие «адрес мёртв» сработало,
        и одно нажатие «На сервер» создало вторую копию того же разговора.
        """
        self.assertIn("st.status!==404&&st.status!==410", self.page, "новый приём заводится по любому отказу")
        self.assertNotIn("sd.received>=0&&sd.received!==undefined&&st.status===409", self.page)
    def test_note_is_defined(self) -> None:
        """note() вызывается — значит, обязана быть объявлена."""
        self.assertTrue(re.search(r"function note\s*\(", self.page), "note() не объявлена")


if __name__ == "__main__":
    unittest.main()
