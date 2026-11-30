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
"""

from __future__ import annotations

import os
import shutil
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
HEADER_SIZE = 44

# Предел заполнения дыры тишиной: дальше растягивать файл бессмысленно — это уже не запись,
# а пустота. 10 минут — больше любого обычного обрыва связи.
_MAX_FILL = RATE * WIDTH * 600


def wav_header(data_bytes: int = 0) -> bytes:
    """Заголовок WAV: 16 кГц, моно, 16 бит. data_bytes=0 — «длина ещё не известна»."""
    block = CHANNELS * WIDTH
    return (b"RIFF" + struct.pack("<I", max(36 + data_bytes, 36)) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, CHANNELS, RATE, RATE * block, block, WIDTH * 8)
            + b"data" + struct.pack("<I", max(data_bytes, 0)))


@dataclass
class StreamState:
    """Что сервер знает о приёме записи одной сессии."""

    path: Path
    received: int = 0          # сколько байт звука уже лежит в файле
    dropped: int = 0           # сколько пришло раньше срока (повтор), не записано второй раз
    gaps: int = 0              # сколько раз звук приходил с дырой
    gap_bytes: int = 0         # сколько байт потеряно в этих дырах

    def offset(self) -> int:
        """Ожидаемое смещение следующего куска."""
        return self.received


class NoSpace(Exception):
    """Место на диске кончилось. Куском больше запись не продолжить."""

    def __init__(self, free_bytes: int) -> None:
        super().__init__("нет места")
        self.free_bytes = free_bytes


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
                return state
            # Существующий файл — сессия, открытая ранее: продолжаем в него, а не начинаем заново.
            # Заголовок в файле уже есть — это продолжение: считаем звук после него, а не заново.
            # Размер больше заголовка или равен ему — в обоих случаях файл наш, а не чужой.
            if path.exists() and path.stat().st_size >= HEADER_SIZE:
                state = StreamState(path=path, received=max(0, path.stat().st_size - HEADER_SIZE))
            else:
                with open(path, "wb") as handle:
                    handle.write(wav_header(0))
                    handle.flush()
                    os.fsync(handle.fileno())
                state = StreamState(path=path, received=0)
            self._states[session_id] = state
            return state

    def append(self, session_id: str, pcm: bytes, offset: int) -> dict[str, Any]:
        """Дописывает кусок. offset — сколько байт телефон уже отправил ДО этого куска."""
        state = self.start(session_id)
        with self._lock:
            written = 0
            if offset < 0:
                # Отрицательное смещение не бывает осмысленным: это испорченный запрос.
                raise ValueError("offset")
            if offset > state.received:
                # Дыра: часть звука до сервера не дошла (обрыв ровно посреди потока).
                # Кусок всё равно пишем НА ЕГО МЕСТО, а промежуток заполняем тишиной. Иначе звук
                # встанет раньше, чем звучал, и все следующие реплики съедут во времени.
                hole = offset - state.received
                if len(pcm) > hole:
                    # Дыру, которую этот же кусок и закрывает, заполняем всегда: без неё звук
                    # встанет не на своё место. Настоящую пропажу (кусок короче дыры) — только
                    # в разумных пределах: растягивать час тишины в файл незачем.
                    filler = b"\x00\x00" * (hole // 2)
                    with open(state.path, "ab") as handle:
                        handle.write(filler)
                        handle.flush()
                        os.fsync(handle.fileno())
                    state.received += len(filler)
                elif hole < _MAX_FILL:
                    with open(state.path, "ab") as handle:
                        handle.write(b"\x00\x00" * (hole // 2))
                        handle.flush()
                        os.fsync(handle.fileno())
                    state.received += (hole // 2) * 2
                state.gap_bytes += max(0, offset - state.received)
                state.gaps += 1
            elif offset + len(pcm) <= state.received:
                # Кусок целиком уже есть: повтор после сбоя сети. Второй раз те же слова не пишем.
                state.dropped += len(pcm)
                return self._answer(state, written=0, gap=0)
            else:
                # Перекрытие: пишем только то, чего ещё нет.
                skip = max(0, state.received - offset)
                pcm = pcm[skip:]
            if not pcm:
                return self._answer(state, written=0, gap=0)
            # Место проверяем здесь, а не только на входе: пока идёт встреча, диск может кончиться,
            # и тогда кусок должен вернуться человеку отказом, а не оборвать запись наполовину.
            free = self.free_bytes()
            if free < len(pcm):
                raise NoSpace(free)
            with open(state.path, "ab") as handle:
                handle.write(pcm)
                handle.flush()
                # Сразу на диск: телефон может исчезнуть, а мы обязаны отдать то, что уже слышали.
                os.fsync(handle.fileno())
            state.received += len(pcm)
            written = len(pcm)
            return self._answer(state, written=written, gap=max(0, offset - state.received + written))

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
        }

    def finish(self, session_id: str) -> dict[str, Any]:
        """Завершает приём: проставляет настоящие длины в заголовке."""
        state = self.start(session_id)
        with self._lock:
            try:
                size = state.path.stat().st_size
                data = size - HEADER_SIZE
                with open(state.path, "r+b") as handle:
                    handle.seek(0)
                    handle.write(wav_header(max(0, data)))
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                # Файл цел, только длины в заголовке остались нулевыми: звук это не портит,
                # а прочитать его всё равно можно. Обещать «всё хорошо» здесь нельзя.
                return {"finished": False, "received": state.received,
                        "message": "Звук сохранён, но заголовок не удалось дописать."}
            return {
                "finished": True,
                "received": state.received,
                "seconds": round(state.received / BYTES_PER_SECOND, 1),
                "gaps": state.gaps,
                "gap_bytes": state.gap_bytes,
                "repeated_bytes": state.dropped,
            }

    def state(self, session_id: str) -> StreamState | None:
        return self._states.get(session_id)

    def forget(self, session_id: str) -> bool:
        """Сессия закрылась. Возвращает True, если на диске была её запись — тогда файл стёрт.

        Файл убирается вместе с состоянием: иначе удалённый разговор оставался бы на сервере
        звуком, который человек попросил убрать.
        """
        self._states.pop(session_id, None)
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
