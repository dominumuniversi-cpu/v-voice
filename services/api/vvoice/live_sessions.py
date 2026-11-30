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

from collections import OrderedDict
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
        self._limit = limit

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
            provider = factory(session_id)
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
) -> tuple[int, dict[str, Any]]:
    """Отправляет кусок в распознавание и возвращает (код, ответ с накопленным текстом)."""
    if not is_session_id(session_id):
        return 400, {"error": "bad_request", "message": "Неверный идентификатор сессии."}
    if not pcm:
        return 400, {"error": "bad_request", "message": "Пустой кусок звука."}
    state = sessions.state_for(session_id)
    try:
        provider = sessions.provider_for(session_id, provider_factory)
        run_live(provider, state, [pcm], gate=gate)
    except Exception as exc:  # обрыв провайдера не должен стирать уже услышанное
        # Провайдер остаётся за сессией: разговор продолжается, и новое подключение на каждый
        # сбой связи означало бы потерю контекста на стыке фраз.
        return 502, {"error": "stream_failed", "message": str(exc),
                     "text": state.live.display_text()}
    text = state.live.display_text()
    return 200, {"text": text}
