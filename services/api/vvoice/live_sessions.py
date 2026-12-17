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
    offset: int | None = None,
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
        _put_any(store, streams, session_id, pcm, rate, chunk_id, offset)
        return _run_and_answer(provider, state, pcm, gate,
                               _file_for(store, session_id, provider, streams))
    # Куски одного разговора идут по очереди: распознаватель общий, и два потока в нём
    # перемешивают слова. Ждём не больше 30 с — зависший кусок не должен держать разговор.
    if not lock.acquire(timeout=30):
        return 503, {"error": "stream_busy",
                     "message": "Предыдущий кусок ещё распознаётся. Попробуйте через секунду."}
    try:
        state = sessions.state_for(session_id)
        try:
            provider = sessions.provider_for(session_id, provider_factory)
        except Exception as exc:
            # Сборка провайдера упала (нет ключа, нет связи): разбор не состоялся, но разговор
            # уже шёл — живой текст и запись остаются на месте, человек видит 502 с причиной.
            return 502, {"error": "live_provider_failed",
                         "message": "Не удалось запустить распознавание: " + str(exc)[:200],
                         "text": state.live.display_text()}
        # Кусок звука сначала ложится в файл записи, и только потом его читает распознавание:
        # свой Whisper берёт звук с диска, а не сто миллисекунд из запроса.
        _put_any(store, streams, session_id, pcm, rate, chunk_id, offset)
        # Своему распознаванию отдаём записанный файл целиком: в нём весь звук разговора
        # по порядку, и Whisper слышит фразы, а не «А» и «На».
        __file_path = _file_for(store, session_id, provider, streams)
        return _run_and_answer(provider, state, pcm, gate, __file_path)
    finally:
        lock.release()

def _put_any(store: Any, streams: Any, session_id: str, pcm: bytes, rate: int = 0,
             chunk_id: str = '', offset: int | None = None) -> None:
    """Кладёт кусок во все накопители, которые умеют дозапись.

    Оба, а не первый удачный: запись (store) и поток (streams) читают разные части сервиса,
    и кусок, положенный только в один из них, для другого просто не существует. Порядок —
    поток первым: его append дописывает по смещению за миллисекунды, а сохранение целого
    файла на каждый кусок украло бы у разговора секунды.
    """
    for holder in (streams, store):
        if holder is not None and hasattr(holder, 'append'):
            _put_on_disk(holder, session_id, pcm, rate, chunk_id, offset)


def _takes_offset(append: Any) -> bool:
    """Принимает ли append смещение: дозапись разговора куском, а не сохранение целого файла."""
    try:
        signature = inspect.signature(append)
    except (TypeError, ValueError):
        return False
    params = list(signature.parameters.values())
    if any(getattr(p.kind, 'name', '') == 'VAR_POSITIONAL' for p in params):
        return True
    if 'offset' in signature.parameters:
        return True
    kinds = {getattr(p.kind, 'name', '') for p in params}
    positional = [p for p in params if getattr(p.kind, 'name', '') in ('POSITIONAL_ONLY', 'POSITIONAL_OR_KEYWORD')]
    return len(positional) >= 3


def _is_repeat(holder: Any, session_id: str, pcm: bytes) -> bool:
    """Тот же звук, что уже лежит в конце записи: повторная отправка, а не новая речь.

    Зачем: клиент с подписью куска (chunk_id), переславший тот же кусок после сбоя связи,
    раньше клал его второй раз, и разговор становился длиннее, чем был. Смещение «конец
    записи» этого повтора от новой секунды не отличает, а совпадение байт с хвостом файла —
    отличает. Без chunk_id не включаем: сплошной тон без подписи — это настоящие секунды.
    """
    try:
        path = holder.path_for(session_id)
        if path is None or not pcm:
            return False
        size = path.stat().st_size
        if size - 44 < len(pcm):
            return False
        with open(path, 'rb') as handle:
            handle.seek(size - len(pcm))
            return handle.read(len(pcm)) == pcm
    except OSError:
        return False


def _put_on_disk(holder: Any, session_id: str, pcm: bytes, rate: int = 0,
                 chunk_id: str = '', offset: int | None = None) -> bool:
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
        # Признак накопителя потока: у его append есть дозапись, то есть четыре аргумента
        # (session_id, pcm, смещение, [частота]). Догадка по НАЗВАНИЮ параметра уже ломалась:
        # у страницы и телефона третий аргумент называется по-своему, и append шёл запасным
        # путём. Число аргументов одинаково у всех, кто умеет дозапись.
        if callable(append) and _takes_offset(append):
            # Накопитель потока: у него append(session_id, pcm, offset) и растёт по offset.
            # Состояние смотрим, не заводя приём: start() каждый раз выставляет «принято» по
            # размеру файла, и счётчик приёма обнулялся прямо на этом чтении (проверено тестом).
            # peek_state() — тот же взгляд, но без побочных действий.
            _peek = getattr(holder, 'peek_state', None) or getattr(holder, 'current', None) or getattr(holder, 'state', None)
            state = _peek(session_id) if callable(_peek) else (
                start(session_id) if callable(start) else None)
            # Смещение клиента — настоящая шкала записи, и оно главнее догадки по размеру файла.
            # Догадка «начало части плюс размер» знает только то, что дошло до сервера: если
            # кусок потерялся, все следующие ложились на его место и в файле появлялись лишние
            # байты (разговор удлинялся, а время реплик уезжало). Клиент знает, откуда кусок в
            # его записи, и повтор его будет опознан по смещению, а не по размеру файла.
            # Клиент без смещения (страница и телефон до этой правки) присылает только звук.
            # Повтор куска узнаём до всякой арифметики: тот же звук под тем же именем — это
            # пересылка после сбоя связи, а не новая секунда разговора. Иначе повтор удлинял
            # запись («записал 3 минуты, а в файле 4»). Нужна подпись куска (chunk_id):
            # без неё сплошной тон — это настоящие секунды записи, а не повтор.
            if offset is None and chunk_id and _is_repeat(holder, session_id, pcm):
                return True, None
            if offset is not None:
                shown = max(0, int(offset))
            else:
                # Смещение — начало текущей части плюс уже записанное в ней. После смены частоты
                # файл начинается заново, и его размер сам по себе шкалу телефона не повторяет:
                # с ним куски новой части падали в «уже записано» и разговор терялся (нашла приёмка).
                # Ориентир — тот, где заканчивается запись СЕЙЧАС: «принято» живёт в памяти,
                # а файл растёт на диске, и после перечитывания отрезка они расходятся.
                try:
                    path = holder.path_for(session_id)
                    size = max(0, path.stat().st_size - 44) if path is not None else 0
                except (OSError, AttributeError, TypeError):
                    size = 0
                part = int(getattr(state, 'base', 0) or 0) if state is not None else 0
                shown = part + size
            if offset is not None:
                # Шкала частей заводится ОДИН РАЗ при открытии приёма. Двигать её на каждом
                # куске нельзя: точка отсчёта уезжала вперёд, и кусок с прежним смещением
                # выглядел «позади записи» (сервер отвечал 409 на законный кусок).
                _part = getattr(holder, 'begin_part', None)
                if state is not None and not getattr(state, 'opened', False) and callable(_part):
                    _part(session_id)
            # Частота, если накопитель её знает: без неё файл объявит 16 кГц, а звук будет 48 —
            # и разговор на 15 минут окажется «на 5».
            if rate > 0:
                answer = append(session_id, pcm, shown, rate=rate)
            else:
                answer = append(session_id, pcm, shown)
            # Сколько принято на самом деле — наружу: по этому числу клиент без подписи offset
            # узнаёт следующее место в своей записи (тогда его не досочиняем).
            _got = int(answer.get('received') or 0) if isinstance(answer, dict) else 0
            return True, (_got or None)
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
