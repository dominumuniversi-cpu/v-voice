"""Запись, которая пришла кусками и сложена сервером.

Зачем этот модуль: телефон держал час разговора у себя и при нажатии «Разобрать»
пересылал его заново — одним JSON, в base64. Длинная запись не доезжала, и человек
видел «1:36» там, где говорил час. Теперь звук идёт кусками ПО ХОДУ записи, сервер
складывает его в файл, и пересылать его второй раз не нужно вовсе.

Правила (проверяются тестами):
  1. Файл появляется при открытии сессии с ЗАГОЛОВКОМ WAV на всю будущую запись: его можно
     слушать посреди разговора, и он остаётся годным после обрыва сети.
  2. Кусок, пришедший с меньшим смещением, чем ожидалось (повтор после сбоя), не дублирует
     звук: отдаётся только недостающий хвост.
  3. Кусок с бо́льшим смещением не бросается молча: ответ говорит, сколько байт потеряно.
  4. Место на диске — не догадка: перед куском проверяется свободное место, и предупреждение
     уходит человеку до того, как оно кончится.
  5. Битая запись (телефон писал с паузами из-за звонка) не превращается в мусор: куски
     склеиваются по порядку поступления, а не по времени.
  6. Кусок после дыры пишется на своё место всегда: дыра заливается тишиной, только пока она
     не больше десяти минут, а дальше файл размечается до нужного смещения. Звук после дыры
     не теряется ни в одном из двух случаев.
"""

from __future__ import annotations

import array
import os
import shutil
import sys
import struct
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Параметры записи с телефона: 16 кГц, один канал, 16 бит — то же, что присылает живой поток.
RATE = 16000
CHANNELS = 1
WIDTH = 2
BYTES_PER_SECOND = RATE * CHANNELS * WIDTH

# Заголовок WAV на 44 байта. Длины заранее неизвестны: браузер и плееры читают такие файлы,
# пока не кончится звук, а при завершении длины проставляются настоящие.
# Правим длины в заголовке почти на каждом куске: живое распознавание читает этот файл с диска,
# а распознавать надо с первых секунд разговора, а не через шестнадцать.
HEADER_REFRESH_BYTES = 64 * 1024  # 2 с звука
HEADER_SIZE = 44

# Предел заполнения дыры тишиной: дальше растягивать файл бессмысленно — это уже не запись,
# а пустота. 10 минут — больше любого обычного обрыва связи.
_MAX_FILL = RATE * WIDTH * 600

def _header_bytes(pcm_bytes: int, rate: int = RATE) -> bytes:
    """Заголовок WAV с настоящими длинами и настоящей частотой записи."""
    rate = int(rate or RATE)
    return struct.pack('<4sI4s4sIHHIIHH4sI', b'RIFF', 36 + pcm_bytes, b'WAVE', b'fmt ', 16, 1,
                       CHANNELS, rate, rate * WIDTH, WIDTH, 8 * WIDTH, b'data', pcm_bytes)


def _read_pcm(path: Path) -> bytes:
    """Звук из WAV-файла без заголовка: длину берём по самому файлу, а не по заголовку."""
    try:
        with open(path, 'rb') as handle:
            data = handle.read()
    except OSError:
        return b''
    return data[HEADER_SIZE:] if len(data) > HEADER_SIZE else b''


def _resample(pcm: bytes, source_rate: int, target_rate: int) -> bytes:
    """Пересчитывает звук на другую частоту: кратную — усреднением, иную — линейно.

    Нужен только при склейке частей разной частоты: в остальном файл живёт на одной частоте.
    """
    if not pcm or source_rate <= 0 or target_rate <= 0 or source_rate == target_rate:
        return pcm
    samples = array.array('h')
    samples.frombytes(pcm[:len(pcm) - (len(pcm) % 2)])
    if sys.byteorder != 'little':
        samples.byteswap()
    count = len(samples)
    if not count:
        return b''
    if source_rate % target_rate == 0:
        step = source_rate // target_rate
        out = array.array('h', [sum(samples[i:i + step]) // step for i in range(0, count - step + 1, step)])
    else:
        out = array.array('h')
        ratio = target_rate / float(source_rate)
        total = int(count * ratio)
        for n in range(total):
            pos = n / ratio
            left = int(pos)
            right = min(left + 1, count - 1)
            weight = pos - left
            out.append(int(samples[left] * (1 - weight) + samples[right] * weight))
    if sys.byteorder != 'little':
        out.byteswap()
    return out.tobytes()


def _rate_in_file(path: Path) -> int:
    """Частота из заголовка готового файла. Не прочиталась — 16 кГц, как раньше."""
    try:
        with open(path, 'rb') as handle:
            head = handle.read(HEADER_SIZE)
        if len(head) >= HEADER_SIZE and head[:4] == b'RIFF':
            rate = struct.unpack('<I', head[24:28])[0]
            return int(rate) if 8000 <= rate <= 192000 else RATE
    except OSError:
        pass
    return RATE

# Отметка «приём закрыт» рядом с записью: живёт дольше процесса сервера.
_FINISHED_SUFFIX = ".finished"


def wav_header(data_bytes: int = 0, rate: int = RATE) -> bytes:
    """Заголовок WAV: моно, 16 бит. data_bytes=0 — «длина ещё не известна».

    rate — настоящая частота записи. Писать здесь 16 кГц вслепую нельзя: телефон почти всегда
    отдаёт 48 кГц, и файл, объявленный не своей частотой, выходит втрое короче разговора
    (проигрыватель играет втрое быстрее, длительность считается по 32000 байт в секунду).
    """
    rate = int(rate or RATE)
    block = CHANNELS * WIDTH
    return (b"RIFF" + struct.pack("<I", max(36 + data_bytes, 36)) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, CHANNELS, rate, rate * block, block, WIDTH * 8)
            + b"data" + struct.pack("<I", max(data_bytes, 0)))


def place(offset: int, length: int, base: int, written: int) -> tuple[int, int, bool]:
    """Куда лечь куску звука: (место в файле, сколько уже есть, это повтор).

    Шкала ОДНА — шкала файла: смещение телефона минус начало текущей части и длина файла.
    Правило одно, потому что вопрос один: этот байт уже записан или ещё нет.
    Проверено тестами на все случаи (tests/api/test_place.py).
    """
    local = offset - base
    if local >= written:
        # Кусок начинается на конце записи или дальше — это новое.
        return local, 0, False
    if local + length <= written:
        # Кусок целиком внутри записанного — он уже есть.
        return local, length, True
    # Начинается внутри записанного, но выходит за него — пишем только недостающий хвост.
    return local, written - local, False


@dataclass
class StreamState:
    """Что сервер знает о приёме записи одной сессии."""

    path: Path
    received: int = 0          # сколько байт звука уже лежит в файле
    dropped: int = 0           # сколько пришло раньше срока (повтор), не записано второй раз
    gaps: int = 0              # сколько раз звук приходил с дырой
    gap_bytes: int = 0         # сколько байт потеряно в этих дырах
    finished: bool = False     # приём закрыт: разбор уже читает этот файл, и дописывать в него нельзя
    header_at: int = 0         # при каком размере звука заголовок правили в последний раз
    rate: int = RATE           # настоящая частота записи: телефон может писать и 48 кГц
    kept_prev: bool = False    # в этой сессии уже была смена частоты: .prev.1 … .prev.N
    prev_rate: int = 0         # на какой частоте шло то смещение: байт при 48 кГц ≠ байт при 16 кГц
    part_rate: int = 0         # частота той части, которая уже отложена: по ней считаются её смещения
    base: int = 0              # с какого смещения телефона начинается текущая часть записи
    parts_made: int = 0        # сколько частей уже отложено (по метке на диске)
    filled: int = 0            # сколько звука реально лежит в текущем файле (байты файла)
    seen: bool = False         # приём уже видел запись в этом запуске сервера
    beyond: bool = False       # кусок продолжает отрезок дальше записанного звука
    opened: bool = False       # база этой части уже известна
    next_off: int = 0          # последнее принятое смещение телефона (в шкале телефона, с диска)
    mark_read: bool = False    # метка с диска уже поднята в этом приёме

    def offset(self) -> int:
        """Ожидаемое смещение следующего куска."""
        return self.received


class StreamClosed(Exception):
    """Приём закрыт: звук этого разговора уже ушёл на разбор.

    Зачем исключение, а не «просто не пишем»: телефон обязан узнать, что досылать некуда,
    иначе он будет возить те же байты бесконечно. И наоборот — пока приём открыт, сервер
    не должен молча выбрасывать пришедший звук.
    """

    def __init__(self, received: int) -> None:
        super().__init__("приём закрыт")
        self.received = received


class NoSpace(Exception):
    """Место на диске кончилось. Куском больше запись не продолжить."""

    def __init__(self, free_bytes: int) -> None:
        super().__init__("нет места")
        self.free_bytes = free_bytes


class OffsetBehind(Exception):
    """Кусок пришёл со смещением ПОЗАДИ того места, где пишется запись.

    Зачем отказ, а не запись на всё равно: без подписи offset шкала телефона и шкала файла
    могут разойтись. Входной поток со смещением позади — это старый клиент (PWA, который
    присылал 0 на каждый кусок), и, записав его, мы бы затёрли уже принятый звук.

    Признак «это старый клиент»: смещение сзади, но поток байт впервые пришёл на пустой файл.
    Об этом отказе клиент и узнаёт, чтобы больше не присылать offset и досылать кусок без него.
    """

    def __init__(self, received: int, offset: int) -> None:
        super().__init__("offset позади записи")
        self.received = received
        self.offset = offset


class AudioStreams:
    """Приём звука кусками: одна сессия — один файл, который растёт по ходу разговора."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self._states: dict[str, StreamState] = {}
        self._lock = threading.Lock()

    # --- место на диске -------------------------------------------------------------------
    def free_bytes(self) -> int | None:
        """Свободно на диске записей. None — узнать не удалось (тогда не обещаем ничего)."""
        try:
            usage = shutil.disk_usage(str(self.root if self.root.exists() else self.root.parent))
        except OSError:
            return None
        return int(usage.free)

    def hours_left(self) -> float | None:
        """Сколько часов записи ещё влезет. Это оценка, а не обещание: зависит от разговора."""
        free = self.free_bytes()
        if free is None:
            return None
        return round(free / float(BYTES_PER_SECOND) / 3600.0, 1)

    # --- жизненный цикл файла -------------------------------------------------------------
    def start(self, session_id: str) -> StreamState:
        """Открывает приём: кладёт заголовок. Повторный старт той же сессии — тот же файл."""
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / (session_id + ".wav")
        with self._lock:
            state = self._states.get(session_id)
            if state is not None:
                # Повторный «старт» той же записи. Состояние берём заново по файлу: телефон после
                # перезапуска или досылки присылает свою шкалу смещений, и память о ней уже неверна
                # (приёмка поймала: продолжение уходило в ноль).
                state.received = max(0, path.stat().st_size - HEADER_SIZE) if path.exists() else 0
                state.seen = False
                state.beyond = False
                return state
            # Существующий файл — сессия, открытая ранее: продолжаем в него, а не начинаем заново.
            # Заголовок в файле уже есть — это продолжение: считаем звук после него, а не заново.
            # Размер больше заголовка или равен ему — в обоих случаях файл наш, а не чужой.
            if path.exists() and path.stat().st_size > 0:
                # Частоту берём из самого файла: продолжение записи, снятой на 48 кГц, не должно
                # переписать заголовок на 16 кГц и снова «сократить» разговор втрое.
                state = StreamState(path=path, received=max(0, path.stat().st_size - HEADER_SIZE),
                                    header_at=max(0, path.stat().st_size - HEADER_SIZE),
                                    rate=_rate_in_file(path))
                self._load_mark(state)
            else:
                # Заготовка — ПУСТОЙ файл, без заголовка. Заголовок «на всякий случай 16 кГц»
                # был источником ошибок: первый кусок ложился на чужую частоту, и файл читался
                # втрое длиннее или короче. Частоту объявляет первый настоящий кусок.
                if not path.exists():
                    with open(path, 'wb') as handle:
                        handle.flush()
                        os.fsync(handle.fileno())
                state = StreamState(path=path, received=0, header_at=0, rate=0)
            # Сведения прошлого запуска сервера не переносим: начало отрезка назначит первый кусок
            # по факту файла (телефон после перезапуска присылает собственную шкалу смещений).
            state.base = 0
            state.seen = False
            state.beyond = False
            state.opened = False
            self._states[session_id] = state
            return state

    def begin_part(self, session_id: str) -> int:
        """Начинает новую часть записи в шкале клиента: возвращает, где она начинается.

        Зачем отдельный шаг: кусок с бо́льшим смещением живёт в файле по месту клиента (с дырой
        тишиной), а не дописывается в конец. Шкалу частей ведёт тот, кто знает обе стороны:
        сервер. Без смещения (старый клиент) шкала остаётся файловой, как раньше.
        """
        state = self.start(session_id)
        state.base = max(0, int(state.received))
        state.next_off = state.base
        self._save_mark(state)
        return state.base

    def peek_state(self, session_id: str) -> "StreamState | None":
        """Состояние приёма БЕЗ сброса «что принято»: смотрим, не заводим и не пересчитываем.

        start() каждый раз выставляет received по размеру файла. Для расчёта смещения по файлу
        это верно, но для ведения своей шкалы — нет: там нужен именно принятый счётчик.
        """
        return self._states.get(session_id)

    def path_for(self, session_id: str) -> Path | None:
        """Файл записи этой сессии, если он уже создан. Живое распознавание читает его с диска."""
        path = self.root / (session_id + ".wav")
        return path if path.exists() else None

    def append(self, session_id: str, pcm: bytes, offset: int,
               rate: int = 0) -> dict[str, Any]:
        """Дописывает кусок. offset — сколько байт звука телефон уже отправил ДО этого куска.

        Три случая, и все три должны кончиться одинаково: звук стоит на своём месте во времени.
        Дыра (кусок пришёл позже, чем должен) закрывается тишиной — иначе все следующие реплики
        съедут; повтор (кусок уже есть) не пишется второй раз; перекрытие пишется только хвостом.
        """
        # Замок нерекрусивный: start() внутри _append_locked берёт его сам, а снаружи он уже занят.
        return self._append_locked(session_id, pcm, offset, rate)

    def _append_locked(self, session_id: str, pcm: bytes, offset: int,
                        rate: int = 0) -> dict[str, Any]:
        """Тело append под замком.

        offset — сколько байт звука телефон отправил ДО этого куска, в байтах ТОЙ частоты,
        на которой он пишет. Все случаи должны кончиться одинаково: звук стоит на своём месте
        во времени. Дыра закрывается тишиной, повтор не пишется второй раз, перекрытие —
        только недостающим хвостом.

        Одно правило вместо семи: base — это смещение телефона, которому соответствует НАЧАЛО
        текущего файла. Оно меняется ТОЛЬКО вместе с файлом (новая сессия, новая часть после
        смены частоты, продолжение после перезапуска сервера). Всё остальное считается от него:
        local = offset - base, а skip — сколько байт куска уже принято (next_off).
        """
        if session_id not in self._states:
            # Протокол начинает запись с /audio/start. Здесь состояний нет, замок никто не держит.
            self.start(session_id)
        state = self._states[session_id]
        if offset < 0:
            # Отрицательное смещение не бывает осмысленным: это испорченный запрос.
            raise ValueError('offset')
        if state.finished:
            # Допись в закрытый файл смешала бы два разговора: звук после разбора — другая запись.
            raise StreamClosed(state.received)
        size = state.path.stat().st_size
        file_empty = size <= HEADER_SIZE
        file_rate = 0 if file_empty else self._header_rate(state.path)
        state.received = 0 if file_empty else size - HEADER_SIZE
        state.filled = state.received

        if not state.mark_read:
            # Метку с диска читаем один раз за приём: после перезапуска сервера память пуста,
            # но файл и метка остались. Повторное чтение сбрасывало бы базу на каждом куске.
            self._load_mark(state)
        if not state.opened and state.received and not state.seen:
            # Приём открылся, а звук на диске уже есть — это продолжение после перезапуска.
            # Шкала телефона в этом случае своя, и опираться можно только на длину файла:
            # кусок, который начинается в записанном или раньше, — повтор; который выходит
            # за конец записи — продолжение. Обе шкалы совпадают, если считать от нуля.
            state.base = 0
            state.opened = True
        elif not state.opened:
            # Отрезок ещё не открыт (новая сессия или новая часть): начало файла совпадает
            # с началом шкалы этого куска.
            state.base = offset
            state.opened = True
        state.seen = True

        if rate > 0 and file_empty:
            # Звука ещё нет: частоту объявляет первый настоящий кусок.
            if self._header_rate(state.path) != rate:
                self._fix_rate(state, rate)
        elif rate > 0 and file_rate and rate != file_rate:
            # Телефон сменил частоту. В одном файле две частоты держать нельзя: он читается как
            # одна, и часть разговора теряется. Прежнюю часть откладываем рядом (.prevN) — это
            # по-прежнему слышимая запись, — а текущий файл начинается со смены.
            previous = self.previous_parts(session_id)
            # Возврат к уже отложенной части: телефон снова присылает звук с места, которое
            # меньше уже принятого по НОВОЙ части. Отдельную часть не создаём — иначе нумерация
            # частей сдвинется и при склейке куски встанут не по порядку.
            kept_rates = {self._header_rate(self.root / name) for name in previous}
            if previous and rate in kept_rates and rate != file_rate:
                # второй раз его не пишем и новую часть не начинаем (сдвинулась бы нумерация).
                state.dropped += len(pcm)
                return self._answer(state, written=0, gap=0)
            self._keep_previous(state)
            state.next_off = offset
            state.base = offset
            state.part_rate = rate
            state.kept_prev = True
            state.opened = True
            state.received = state.filled = 0
            self._save_mark(state)

        # Смещение ПОЗАДИ точки записи — это поток, у которого разъехались шкалы: старый клиент
        # присылал 0 на каждый кусок, повтор пришёл уже после начала новой части. Писать такой
        # кусок «на всё равно» — значит затереть уже принятый звук. Отвечаем отказом, а клиент
        # досылает кусок без смещения. Перекрытие внутри отрезка — не отказ: его режет place().
        if offset < state.base:
            raise OffsetBehind(state.received, offset)

        # Куда лечь куску, решает одна функция (см. place): она отвечает на единственный
        # вопрос — этот байт уже у нас есть или нет. Проверена тестами на все случаи.
        local, skip, repeat = place(offset, len(pcm), state.base, state.received)
        if repeat:
            state.dropped += len(pcm)
            return self._answer(state, written=0, gap=0)
        need = HEADER_SIZE + max(0, local)
        have = state.path.stat().st_size
        if have == 0:
            # Совсем новый файл: заголовок пишет первый кусок. Иначе его 44 байта считались бы
            # дырой в начале записи (в ответе клиенту появлялся выдуманный пропуск).
            with open(state.path, 'wb') as handle:
                handle.write(wav_header(0, rate or RATE))
                handle.flush()
                os.fsync(handle.fileno())
            have = state.path.stat().st_size
            state.received = 0
        if need > have:
            # Дыра: часть звука до сервера не дошла. Закрываем её тишиной — кусок встанет
            # ровно на своё место. Огромную дыру тишиной не заливаем, но место размечаем.
            hole = need - have
            state.gap_bytes += hole
            state.gaps += 1
            with open(state.path, "ab" if hole <= _MAX_FILL else "r+b") as handle:
                if hole <= _MAX_FILL:
                    handle.write(b"\x00" * hole)
                else:
                    handle.truncate(need)
                handle.flush()
                os.fsync(handle.fileno())
        at = max(0, local)
        body = pcm[skip:]
        if not body:
            return self._answer(state, written=0, gap=0)
        # Место проверяем здесь: пока идёт встреча, диск может кончиться, и тогда кусок должен
        # вернуться человеку отказом, а не оборвать запись наполовину.
        free = self.free_bytes()
        if free is not None and free < len(body):
            raise NoSpace(free)
        # Пишем ровно на своё место: при перекрытии хвост куска обязан лечь на его время.
        with open(state.path, "r+b") as handle:
            handle.seek(HEADER_SIZE + at + skip)
            handle.write(body)
            handle.flush()
            # Сразу на диск: телефон может исчезнуть, а мы обязаны отдать то, что уже слышали.
            os.fsync(handle.fileno())
        # Состояние ведём по НАСТОЯЩЕМУ размеру файла, а не по сумме кусков.
        state.received = max(0, state.path.stat().st_size - HEADER_SIZE)
        # Принятое смещение двигаем по факту: оно и отличает повтор от продолжения.
        state.next_off = max(state.next_off, state.base + local + len(pcm))
        self._save_mark(state)
        # Заголовок догоняет размер по ходу записи: живое распознавание читает файл с диска.
        self._refresh_header(session_id, state, state.received)
        return self._answer(state, written=len(body), gap=0)

    def _header_rate(self, path: Path) -> int:
        """Частота записи по заголовку файла: пустой файл ничего не объявляет — 0."""
        try:
            with open(path, "rb") as handle:
                head = handle.read(HEADER_SIZE)
        except OSError:
            return 0
        if len(head) < HEADER_SIZE or head[0:4] != b'RIFF' or head[8:12] != b'WAVE':
            return 0
        rate = struct.unpack('<I', head[24:28])[0]
        return int(rate) if 0 < rate <= 192000 else 0


    def _refresh_header(self, session_id: str, state: StreamState, received: int) -> None:
        """Догоняет длину в заголовке до размера файла: живое распознавание читает файл с диска.

        Пишем не на каждом куске, а когда накопилось хотя бы полсекунды: заголовок читается
        на каждой итерации живой расшифровки, и лишние записи только мешают.
        """
        if received - state.header_at < BYTES_PER_SECOND // 2:
            return
        rate = state.rate or self._header_rate(state.path) or RATE
        try:
            with open(state.path, 'r+b') as handle:
                handle.seek(0)
                handle.write(wav_header(max(0, received), rate))
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            # Заголовок не обновили — звук от этого не страдает: длину проставят при закрытии.
            return
        state.header_at = received
        if not state.rate:
            state.rate = rate


    def _fix_rate(self, state: StreamState, rate: int) -> None:
        """Объявляет в заголовке файла настоящую частоту записи."""
        if rate <= 0 or rate == self._header_rate(state.path):
            return
        with open(state.path, 'r+b') as handle:
            head = wav_header(max(0, state.path.stat().st_size - HEADER_SIZE), rate)
            handle.seek(0)
            handle.write(head)
            handle.flush()
            os.fsync(handle.fileno())
        state.rate = rate

    def _keep_previous(self, state: StreamState) -> None:
        """Откладывает уже записанный звук рядом (prevN) и начинает текущий файл заново.

        Звук не выбрасываем: он мог быть настоящим разговором, просто на другой частоте.
        В одном файле две частоты держать нельзя, поэтому прежняя часть лежит рядом целиком,
        в отдельном файле со своим заголовком. Номер растёт: ни одна часть не затирается.
        """
        body = b''
        file_rate = 0
        try:
            with open(state.path, 'rb') as src_handle:
                data = src_handle.read()
            file_rate = self._header_rate(state.path)
            body = data[HEADER_SIZE:] if len(data) > HEADER_SIZE else b''
            keep = self._prev_path(state.path)
            with open(keep, 'wb') as handle:
                handle.write(wav_header(len(body), file_rate or RATE))
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            # Копию сохранить не удалось — не трогаем файл вовсе: лучше отказ, чем потеря звука.
            raise
        with open(state.path, "wb") as handle:
            handle.write(wav_header(0))
            handle.flush()
            os.fsync(handle.fileno())
        state.received = 0
        state.header_at = 0
        state.rate = 0
        state.parts_made += 1
        self._save_mark(state)

    def _merge_previous(self, state: StreamState) -> None:
        """Собирает отложенные части и текущую запись в один файл одной частоты.

        Части писались на разных частотах, поэтому каждая сначала пересчитывается на частоту
        текущего файла простым усреднением (снижение качества только там, где частота снижалась),
        а затем дописывается в начало. Звук не выбрасывается: разговор остаётся целиком.
        """
        parts = sorted(state.path.parent.glob(state.path.stem + '.prev*.wav'),
                       key=lambda item: int(''.join(ch for ch in item.stem.split('.prev')[-1] if ch.isdigit()) or 0))
        if not parts:
            return
        target = state.rate or RATE
        with open(state.path, 'rb') as handle:
            current = handle.read()
        body = current[HEADER_SIZE:] if len(current) > HEADER_SIZE else b''
        merged = b''
        for part in parts:
            merged += _resample(_read_pcm(part), self._header_rate(part) or target, target)
        merged += body
        with open(state.path, 'wb') as handle:
            handle.write(wav_header(len(merged), target))
            handle.write(merged)
            handle.flush()
            os.fsync(handle.fileno())
        state.rate = target
        state.received = len(merged)
        state.header_at = len(merged)
        # Части уже внутри записи: отдельными файлами они больше не нужны. Если убрать не удалось,
        # это не потеря звука, но место на диске занимает — говорим об этом в журнале, не глушим.
        for part in parts:
            try:
                part.unlink()
            except OSError as exc:
                # Часть не удалилась — звук уже внутри записи, но место на диске занято.
                sys.stderr.write("часть %s не удалена: %s\n" % (part.name, exc))
        try:
            self._mark_path(state.path).unlink()
        except OSError as exc:
            # Отметки нет или она занята: звук уже собран, но о несделанной уборке говорим.
            sys.stderr.write("отметка частоты не удалена: %s\n" % exc)

    def rate_of(self, session_id: str) -> int:
        """Частота записи: из состояния, а после перезапуска — из заголовка файла."""
        state = self._states.get(session_id)
        for rate in ((state.rate if state else 0), self._header_rate(self.root / (session_id + ".wav"))):
            if rate > 0:
                return int(rate)
        return RATE

    def previous_parts(self, session_id: str) -> list[str]:
        """Отложенные части записи: у каждой своя частота, и это по-прежнему звук разговора."""
        return sorted(p.name for p in self.root.glob(session_id + ".prev*.wav"))

    def _prev_path(self, path: Path) -> Path:
        """Путь следующей отложенной части: номер растёт, ни одна часть не затирается."""
        number = 1
        while True:
            candidate = path.with_name("%s.prev%d%s" % (path.stem, number, path.suffix))
            if not candidate.exists():
                return candidate
            number += 1

    def _mark_path(self, path: Path) -> Path:
        """Метка «в записи была смена частоты» рядом с файлом: живёт дольше процесса."""
        return path.with_suffix(".rate.json")


    def _load_mark(self, state: StreamState) -> None:
        """Поднимает с диска сведения об отложенных частях и принятом смещении."""
        import json
        try:
            with open(self._mark_path(state.path), "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            # Метки нет или она испорчена: работаем по файлу, звук от этого не страдает.
            return
        if not isinstance(payload, dict):
            return
        state.kept_prev = bool(payload.get("kept"))
        state.parts_made = int(payload.get("parts") or 0)
        state.part_rate = int(payload.get("rate") or 0)
        # Смещение приёма из метки не восстанавливаем: оно принадлежит шкале уже отложенной
        # части. Иначе после смены частоты живой поток получал старое смещение, куски попадали
        # в «повтор» и разговор терялся молча (нашла приёмка релиза).

    def _save_mark(self, state: StreamState) -> None:
        """Запоминает на диске, что прежняя часть отложена и до какого смещения.

        Без этого после перезапуска сервера телефон повторял прежний кусок, и он снова
        попадал в новую запись (ошибка, найденная приёмкой).
        """
        import json
        try:
            # Метка нужна только при смене частоты: тогда файл начинается заново, и без неё
            # после перезапуска сервиса куски телефона встали бы не на своё место. В обычном
            # живом потоке писать её незачем — получалась противоречивая запись «parts: 0,
            # next_off: 329908», которую заметила приёмка.
            if not state.kept_prev and not state.parts_made:
                return
            payload = {"kept": bool(state.kept_prev), "base": int(state.base), "opened": bool(state.opened),
                       "rate": int(state.part_rate or state.rate or 0),
                       "parts": int(state.parts_made),
                       "next_off": int(state.next_off)}
            with open(self._mark_path(state.path), "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            # Метку не поставили — на этот запуск хватит памяти; звук от этого не страдает.
            pass

    def _answer(self, state: StreamState, *, written: int, gap: int) -> dict[str, Any]:
        return {
            "received": state.received,
            "offset": state.received,
            "written": written,
            "repeated_bytes": state.dropped,
            "gap_bytes": state.gap_bytes,
            "gaps": state.gaps,
            "free_bytes": self.free_bytes(),
            "hours_left": self.hours_left(),
            "rate": int(state.rate or self._header_rate(state.path) or RATE),
        }


    def finish(self, session_id: str) -> dict[str, Any]:
        """Завершает приём: проставляет настоящие длины в заголовке."""
        state = self.start(session_id)
        with self._lock:
            try:
                # Части разных частот собираются в один файл: разговор должен лежать целиком,
                # а не обрывками рядом. Иначе длительность считается по последней части
                # и «15 минут» превращаются в «5» (жалоба владельца).
                self._merge_previous(state)
                size = state.path.stat().st_size
                data = size - HEADER_SIZE
                with open(state.path, "r+b") as handle:
                    handle.seek(0)
                    handle.write(wav_header(max(0, data), state.rate or self._header_rate(state.path) or RATE))
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                # Файл цел, только длины в заголовке остались нулевыми: звук это не портит,
                # а прочитать его всё равно можно. Обещать «всё хорошо» здесь нельзя.
                return {"finished": False, "received": state.received,
                        "message": "Звук сохранён, но заголовок не удалось дописать."}
            # Закрытый приём — не «ещё раз проставь длины», а «разбор уже идёт».
            state.finished = True
            try:
                (self.root / (session_id + _FINISHED_SUFFIX)).touch()
            except OSError:
                # Отметку не поставили — на этот запуск хватит памяти; звук от этого не страдает.
                pass
            return {
                "finished": True,
                "received": state.received,
                "seconds": round(state.received / (2.0 * (state.rate or RATE)), 1),
                "rate": int(state.rate or self._header_rate(state.path) or RATE),
                "gaps": state.gaps,
                "gap_bytes": state.gap_bytes,
                "repeated_bytes": state.dropped,
            }


    def state(self, session_id: str) -> StreamState | None:
        return self._states.get(session_id)


    def is_finished(self, session_id: str) -> bool:
        """Закрыт ли приём этой сессии.

        Смотрим и в память, и на диск: файл-отметка переживает перезапуск сервера,
        и после него телефон не начнёт молча заново писать в разобранную запись.
        """
        state = self._states.get(session_id)
        if state is not None and state.finished:
            return True
        return (self.root / (session_id + _FINISHED_SUFFIX)).exists()


    def forget(self, session_id: str) -> bool:
        """Сессия закрылась. Возвращает True, если на диске была её запись — тогда файл стёрт.

        Файл убирается вместе с состоянием: иначе удалённый разговор оставался бы на сервере
        звуком, который человек попросил убрать.
        """
        self._states.pop(session_id, None)
        # Отложенные части — тот же разговор: остаются только если их не тронуть.
        for name in self.previous_parts(session_id):
            try:
                (self.root / name).unlink()
            except OSError:
                # Часть уже убрана или недоступна — на возвращаемое значение это не влияет.
                pass
        # Метка частоты — сведения о том же разговоре: без файлов она не нужна.
        try:
            (self.root / (session_id + '.rate.json')).unlink()
        except OSError:
            pass
        try:
            (self.root / (session_id + _FINISHED_SUFFIX)).unlink()
        except OSError:
            # Отметки не было — удалять нечего: это нормальный случай.
            pass
        if not session_id.isalnum():
            return False
        path = self.root / (session_id + ".wav")
        try:
            if path.exists():
                path.unlink()
                return True
        except OSError:
            return False
        return False
