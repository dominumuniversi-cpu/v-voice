"""Разбор по ходу разговора: пункты из окончательного текста живого потока.

Зачем отдельно от `/analyze`: разбор по «Стоп» ждёт весь файл и всю модель. На длинной встрече
человеку нужны задачи и решения по мере разговора, а не через два часа. Дешёвая выжимка
(выжимка целиком — по «Стоп») здесь строится из накопленного окончательного текста с частотой
не чаще `MIN_GAP_S`, и только из новых слов: те же реплики второй раз не разбираются.

Правила:
  1. Смотрим ТОЛЬКО окончательный текст. Приблизительный может измениться и породить цитату,
     которой в итоге не будет — валидатор её справедливо отбросит.
  2. Первый разбор — не раньше `MIN_CHARS` символов: из «ну» и «ага» задач не выходит.
  3. Модель не настроена или отказала — отдаём накопленное и говорим, что именно сломалось,
     а не делаем вид, что всё хорошо.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

# Сколько новых букв накопить, прежде чем звать модель: меньше — это ещё не мысль.
MIN_CHARS = 160
# Не чаще одной просьбы в минуту: длинная встреча не должна стоить как сто коротких.
MIN_GAP_S = 45.0


@dataclass
class LiveDigest:
    """Что уже разобрано в живом разговоре."""
    items: list[dict[str, Any]] = field(default_factory=list)
    summary: list[str] = field(default_factory=list)
    last_s: float = 0.0
    consumed: int = 0
    calls: int = 0
    errors: list[str] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        """Ответ для телефона: пункты, краткая выжимка, состояние."""
        return {"items": self.items, "summary": self.summary, "calls": self.calls,
                "partial": True, "errors": list(self.errors[-3:])}


def maybe_update(state: Any, *, call_llm: Callable[[str, str], dict[str, Any]] | None = None,
                 min_chars: int = MIN_CHARS, min_gap_s: float = MIN_GAP_S,
                 now: float | None = None, force: bool = False) -> bool:
    """Обновляет разбор, если накопилось достаточно нового текста. True — модель звали."""
    digest = _digest_of(state)
    text = _final_text(state)
    fresh = text[digest.consumed:].strip()
    if len(fresh) < min_chars and not force:
        return False
    stamp = time.time() if now is None else now
    if not force and digest.last_s and stamp - digest.last_s < min_gap_s:
        return False
    if call_llm is None:
        digest.errors.append('llm_unavailable: модель не настроена')
        return False
    digest.last_s = stamp
    digest.consumed = len(text)
    digest.calls += 1
    try:
        answer = _ask(call_llm, fresh)
    except Exception as exc:  # отказ модели не должен стирать уже собранное
        digest.errors.append(str(exc))
        return False
    for item in answer.get("items") or []:
        if _known(digest.items, item):
            continue
        digest.items.append(item)
    for line in answer.get("summary") or []:
        line = str(line).strip()
        if line and line not in digest.summary:
            digest.summary.append(line)
    # Живая выжимка коротка: three-пять строк — это то, что человек прочтёт между репликами.
    digest.summary = digest.summary[-5:]
    return True


def _ask(call_llm: Callable[[str, str], dict[str, Any]], fresh: str) -> dict[str, Any]:
    """Спрашивает модель про новые реплики и разбирает ответ в два списка.

    Модель зовётся так же, как в полном разборе: call_llm(system, user). Раньше разные
    места проекта звали её по-разному, и проводка ломалась на первом же вызове.
    """
    system = "Ты слушаешь разговор вживую и ведёшь короткий список дел глазами участника."
    answer = call_llm(system, _PROMPT + fresh[:6000])
    if not isinstance(answer, dict):
        return {}
    items = answer.get('items')
    if not isinstance(items, list):
        items = []
    summary = answer.get('summary')
    if isinstance(summary, str):
        summary = [summary]
    if not isinstance(summary, list):
        summary = []
    return {'items': [i for i in items if isinstance(i, dict)], 'summary': summary}


def _known(items: list[dict[str, Any]], item: dict[str, Any]) -> bool:
    """Тот же пункт второй раз — не добавляем: на стыках кусков LLM повторяет мысль."""
    title = str(item.get("title") or "").strip().lower()
    if not title:
        return True
    for have in items:
        if str(have.get("title") or "").strip().lower() == title:
            return True
    return False


def _digest_of(state: Any) -> LiveDigest:
    digest = getattr(state, 'live_digest', None)
    if digest is None:
        digest = LiveDigest()
        setattr(state, 'live_digest', digest)
    return digest


def _final_text(state: Any) -> str:
    live = getattr(state, 'live', None)
    if live is None:
        return ''
    return " ".join(seg.text.strip() for seg in live.finals).strip()


_PROMPT = (
    "Ниже — НОВЫЕ реплики, начиная с последнего разбора. "
    "Верни строгий JSON: {\"items\": [{\"kind\": \"task|meeting|reminder|note\", \"title\": \"...\", "
    "\"quote\": \"...\"}], \"summary\": [\"одна-две строки сути\"]}. "
    "Только то, что прямо сказано в этих репликах; цитата — дословная часть текста. "
    "Если новых мыслей нет — пустые списки.\n\nРеплики:\n"
)
