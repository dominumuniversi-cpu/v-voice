"""Живой поток: приём кусков звука и накопленный текст по сессии.

Зачем держать состояние здесь, а не в маршруте: распознаватель узнаёт слова по перекрытию
с предыдущим куском. Если каждый запрос начинать с чистого листа, фразы будут рваться на
стыках, и живой текст станет хуже финального. Поэтому состояние живёт в этом модуле,
а маршрут остаётся тонким.

Правила:
  1. Кусок без сессии не принимается — иначе некуда накапливать.
  2. Провайдер упал — отдаём то, что уже услышали, и честную пометку об обрыве.
  3. Старые сессии вытесняются: телефон может не дослать «конец», и память не должна расти.
"""

from __future__ import annotations

import inspect
import threading
from collections import OrderedDict
import os
from typing import Any, Callable

from .pipeline import SessionState, run_live
from .sessions import is_session_id

# Сколько сессий помним одновременно: длинный разговор идёт одной сессией,
# а забытые телефоном — вылетают по порядку поступления.
MAX_LIVE_SESSIONS = 32


class LiveSessions:
    """Состояние живого распознавания по сессиям, ограниченное по числу."""

    def __init__(self, limit: int = MAX_LIVE_SESSIONS) -> None:
        self._states: OrderedDict[str, SessionState] = OrderedDict()
        # Провайдер потока живёт вместе с сессией. Раньше он создавался на каждый кусок, и
        # живой текст на длинной встрече распознавался по кусочкам с чистого листа: фразы
        # рвались на стыках, а подключение к сервису речи пересоздавалось сотни раз за встречу.
        self._providers: dict[str, Any] = {}
        # Замок на сессию: куски одного разговора приходят параллельно (сеть повторяет запрос,
        # пока предыдущий ещё в работе), и без замка два потока писали в одну очередь
        # распознавателя — текст терялся, а VAD видел звук дважды.
        # Замки РЕКУРСИВНЫЕ: маршрут живого потока держит замок сессии на весь кусок и зовёт
        # push_chunk внутри. С обычным Lock повторный захват вешал запрос навсегда.
        self._locks: dict[str, threading.RLock] = {}
        self._limit = limit

    def lock_for(self, session_id: str) -> threading.RLock:
        """Замок этой сессии. Разные разговоры друг друга не ждут."""
        lock = self._locks.get(session_id)
        if lock is None:
            lock = threading.RLock()
            self._locks[session_id] = lock
        return lock

    def peek(self, session_id: str) -> SessionState | None:
        """Смотрит состояние, НЕ создавая его: проверка не должна плодить пустые сессии."""
        return self._states.get(session_id)

    def state_for(self, session_id: str) -> SessionState:
        """Выдаёт состояние сессии, поднимая её в очередь свежих."""
        state = self._states.get(session_id)
        if state is None:
            state = SessionState()
        else:
            self._states.move_to_end(session_id)
        self._states[session_id] = state
        while len(self._states) > self._limit:
            old, _ = self._states.popitem(last=False)
            self._providers.pop(old, None)
        return state

    def provider_for(self, session_id: str, factory: Callable[[str], Any]) -> Any:
        """Провайдер потока для сессии: один на разговор, а не новый на каждый кусок."""
        provider = self._providers.get(session_id)
        if provider is None:
            # Фабрика сервера — не функция, а готовый распознаватель, собранный на пустом
            # пути. Раньше мы звали его как функцию и на первом же куске получали
            # «объект не вызывается»: живой текст молчал всю встречу.
            provider = factory(session_id) if callable(factory) else factory
            self._providers[session_id] = provider
        return provider

    def forget_provider(self, session_id: str) -> None:
        """Провайдер отказал насовсем — следующий кусок получит свежий."""
        self._providers.pop(session_id, None)

    def drop(self, session_id: str) -> None:
        """Сессия закончилась: освобождаем память сразу, а не когда дойдёт очередь."""
        self._states.pop(session_id, None)
        self._providers.pop(session_id, None)

    def size(self) -> int:
        return len(self._states)


def push_chunk(
    sessions: LiveSessions,
    session_id: str,
    pcm: bytes,
    *,
    provider_factory: Callable[[str], Any],
    gate: Any = None,
    store: Any = None,
    streams: Any = None,
    rate: int = 0,
    chunk_id: str = '',
) -> tuple[int, dict[str, Any]]:
    """Отправляет кусок в распознавание и возвращает (код, ответ с накопленным текстом)."""
    if not is_session_id(session_id):
        return 400, {"error": "bad_request", "message": "Неверный идентификатор сессии."}
    if not pcm:
        return 400, {"error": "bad_request", "message": "Пустой кусок звука."}
    # Повтор куска: страница даёт каждому куску свой идентификатор. Тот же идентификатор
    # второй раз — это тот же звук (сбой связи, повторная отправка), и второй раз его писать
    # нельзя: иначе разговор удлиняется, а время встречи в ответе «Стоп» становится больше.
    if chunk_id and _seen_chunk(sessions, session_id, chunk_id):
        return 200, {"repeated": True, "message": "Этот кусок уже принят."}
    # Замок рекурсивный: живой маршрут держит его на весь кусок (звук на диске + распознавание)
    # и зовёт push_chunk внутри. С обычным Lock второй же acquire вешал бы запрос навсегда —
    # живой кусок отвечал «stream_busy», а после — 30 секундами ожидания.
    lock = sessions.lock_for(session_id) if hasattr(sessions, "lock_for") else None
    if lock is None:
        state = sessions.state_for(session_id)
        provider = sessions.provider_for(session_id, provider_factory)
        # Без замка сессии живой путь обязан работать так же: звук в файл, потом распознавание.
        _put_any(store, streams, session_id, pcm, rate, chunk_id)
        return _run_and_answer(provider, state, pcm, gate,
                               _file_for(store, session_id, provider, streams))
    # Куски одного разговора идут по очереди: распознаватель общий, и два потока в нём
    # перемешивают слова. Ждём не больше 30 с — зависший кусок не должен держать разговор.
    if not lock.acquire(timeout=30):
        return 503, {"error": "stream_busy",
                     "message": "Предыдущий кусок ещё распознаётся. Попробуйте через секунду."}
    try:
        state = sessions.state_for(session_id)
        provider = sessions.provider_for(session_id, provider_factory)
        # Кусок звука сначала ложится в файл записи, и только потом его читает распознавание:
        # свой Whisper берёт звук с диска, а не сто миллисекунд из запроса.
        _put_any(store, streams, session_id, pcm, rate, chunk_id)
        # Своему распознаванию отдаём записанный файл целиком: в нём весь звук разговора
        # по порядку, и Whisper слышит фразы, а не «А» и «На».
        __file_path = _file_for(store, session_id, provider, streams)
        return _run_and_answer(provider, state, pcm, gate, __file_path)
    finally:
        lock.release()

def _put_any(store: Any, streams: Any, session_id: str, pcm: bytes, rate: int = 0,
             chunk_id: str = '') -> None:
    """Кладёт кусок во все накопители, которые умеют дозапись.

    Оба, а не первый удачный: запись (store) и поток (streams) читают разные части сервиса,
    и кусок, положенный только в один из них, для другого просто не существует. Порядок —
    поток первым: его append дописывает по смещению за миллисекунды, а сохранение целого
    файла на каждый кусок украло бы у разговора секунды.
    """
    for holder in (streams, store):
        if holder is not None and hasattr(holder, 'append'):
            _put_on_disk(holder, session_id, pcm, rate, chunk_id)


def _put_on_disk(holder: Any, session_id: str, pcm: bytes, rate: int = 0,
                 chunk_id: str = '') -> bool:
    """Кладёт живой кусок в файл записи: поток WAV или собранную запись.

    Возвращает True, если звук действительно лёг в файл. Ошибки не мешают тексту: файл
    прочитается как есть, и живой текст важнее строгости накопителя.
    """
    # У потока и записи разные подписи append: у потока (session_id, pcm, offset) с дозаписью,
    # у записи — сохранение всего файла. Различаем по параметру offset, а не по типу: сервис
    # собирает накопители по-разному, и догадка по классу уже ломала живой текст.
    if holder is None:
        return False
    try:
        start, append = getattr(holder, 'start', None), getattr(holder, 'append', None)
        if callable(append) and inspect.signature(append).parameters.get('offset') is not None:
            # Накопитель потока: у него append(session_id, pcm, offset) и растёт по offset.
            state = start(session_id) if callable(start) else None
            # Смещение — начало текущей части плюс уже записанное в ней. После смены частоты
            # файл начинается заново, и его размер сам по себе шкалу телефона не повторяет:
            # с ним куски новой части падали в «уже записано» и разговор терялся (нашла приёмка).
            try:
                size = max(0, state.path.stat().st_size - 44) if state is not None else 0
            except OSError:
                size = 0
            part = int(getattr(state, 'base', 0) or 0) if state is not None else 0
            shown = part + size
            # Частота, если накопитель её знает: без неё файл объявит 16 кГц, а звук будет 48 —
            # и разговор на 15 минут окажется «на 5».
            if rate > 0:
                append(session_id, pcm, shown, rate=rate)
            else:
                append(session_id, pcm, shown)
            return True
        path = holder.path_for(session_id) if hasattr(holder, 'path_for') else None
        taken = max(0, path.stat().st_size - 44) if path is not None else 0
        holder.append(session_id, pcm, taken)
        return True
    except Exception:
        # Кусок уже в файле или пришёл позже: распознавание прочитает запись как есть.
        return False


def _seen_chunk(sessions: Any, session_id: str, chunk_id: str) -> bool:
    """Был ли такой кусок: True — повтор, писать не нужно.

    Помним последние ключи сессии в памяти: разговор идёт часами, а копится только горстка.
    При перезапуске сервиса память пуста — тогда повтор просто запишется ещё раз, и это
    честнее, чем потерять настоящий кусок.
    """
    limit = 64
    store = getattr(sessions, '_chunk_ids', None)
    if store is None:
        store = {}
        try:
            sessions._chunk_ids = store
        except AttributeError:
            return False
    seen = store.get(session_id)
    if seen is None:
        seen = []
        store[session_id] = seen
    if chunk_id in seen:
        return True
    seen.append(chunk_id)
    if len(seen) > limit:
        del seen[:-limit]
    return False


def _file_for(store: Any, session_id: str, provider: Any, streams: Any = None) -> Any:
    """Файл записи для провайдера, который его читает. Всем прочим — None."""
    if not getattr(provider, 'wants_file', False):
        return None
    for holder in (streams, store):
        path = getattr(holder, 'path_for', None) if holder is not None else None
        if callable(path):
            found = path(session_id)
            if found is not None:
                return found
    return None


def _run_and_answer(provider: Any, state: Any, pcm: bytes, gate: Any,
                    source: Any = None) -> tuple[int, dict[str, Any]]:
    """Один кусок в распознавание и ответ с накопленным текстом.

    source — файл записи на сервере. Своему распознаванию он нужен вместо куска из запроса:
    звук в файле идёт по порядку и дошёл целиком, а кусок — это 100 мс из середины фразы.
    """
    try:
        if source is not None:
            state.live.push(provider.stream_file(str(source)))
        else:
            run_live(provider, state, [pcm], gate=gate)
    except Exception as exc:  # обрыв провайдера не должен стирать уже услышанное
        # Провайдер остаётся за сессией: разговор продолжается, и новое подключение на каждый
        # сбой связи означало бы потерю контекста на стыке фраз.
        return 502, {"error": "stream_failed", "message": str(exc),
                     "text": state.live.display_text()}
    text = state.live.display_text()
    return 200, {"text": text}
