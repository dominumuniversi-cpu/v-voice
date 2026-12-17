"""Разбор по режимам: одна кнопка — один промпт — один платный проход модели.

Зачем отдельно от make_digest: старый полный разбор гонял модель один раз на всё и был
обязательной частью «Расшифровать». Теперь человек сам решает, что ему нужно: каждый режим —
свой промпт, свой результат и свой кэш в хранилище разборов. Повторное нажатие той же кнопки
на той же записи денег не тратит.

Лекция — особый режим: модель отвечает готовым текстом (не JSON), он превращается в .docx.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from .digest import Transcript, load_system_prompt, members_only_flag, _question_text, _lead_colon
from .digest_store import DigestStore
from .evidence import validate_digest
from .errors import scrub

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"

# Режимы, доступные кнопкам. Ключ — то, что шлёт страница в {"mode": "..."}.
MODES = ("summary", "tasks", "decisions", "lecture")


def _prompt_path(mode: str) -> Path:
    return PROMPT_DIR / (mode + "_ru.md")


def mode_prompt(mode: str) -> str:
    """Системный промпт режима. Нет файла — это ошибка сборки, а не пустой ответ модели."""
    return load_system_prompt(_prompt_path(mode))


# Что модель возвращает в каждом режиме и что кладётся в хранилище.
_EMPTY = {
    "summary": {"topic": "", "summary": []},
    "tasks": {"items": []},
    "decisions": {"decisions": [], "open_questions": []},
    "lecture": {"lecture": ""},
}


def _mode_transcript_text(transcript: Transcript) -> str:
    text = transcript.text
    if len(text) > 24000:
        text = text[:24000]
    return text


def _user_prompt(mode: str, transcript: Transcript) -> str:
    parts = ["Расшифровка разговора:", _mode_transcript_text(transcript)]
    if mode == "lecture":
        parts += ["", "Напиши лекцию по этой расшифровке."]
    else:
        parts += ["", "Разбери разговор и верни JSON по схеме из системного промпта."]
    return "\n".join(parts)


def _strip_fence(raw: str) -> str:
    """Снимает markdown-обёртку \`\`\`json ... \`\`\`, если модель её прислала."""
    text = raw.strip()
    if text.startswith("\u0060\u0060\u0060"):
        text = re.sub(r"^\u0060{3}(?:json)?\s*", "", text)
        text = re.sub(r"\u0060{3}\s*$", "", text)
    return text.strip()


def run_mode(
    mode: str,
    transcript: Transcript,
    call_llm: Callable[[str, str], dict],
    *, members_only: bool = False,
) -> dict[str, Any]:
    """Один проход модели по режиму. Ответ нормализуется под схему режима."""
    if mode not in MODES:
        raise ValueError("unknown_mode")
    raw = call_llm(mode_prompt(mode), _user_prompt(mode, transcript))
    if mode == "lecture":
        text = str(raw if isinstance(raw, str) else (raw.get("lecture") or raw.get("text") or "")).strip()
        if not text:
            return dict(_EMPTY[mode], mode=mode)
        return {"mode": mode, "lecture": text}
    if isinstance(raw, str):
        try:
            raw = json.loads(_strip_fence(raw))
        except ValueError:
            return dict(_EMPTY[mode], mode=mode)
    if not isinstance(raw, dict):
        return dict(_EMPTY[mode], mode=mode)
    out: dict[str, Any] = {"mode": mode}
    foreign, _ = members_only_flag(raw.get("participants") or []) if mode != "lecture" else (set(), False)
    if mode == "summary":
        out["topic"] = str(raw.get("topic") or "").strip()
        out["summary"] = [str(s).strip() for s in (raw.get("summary") or []) if str(s).strip()][:7]
    elif mode == "tasks":
        checked = validate_digest({"items": raw.get("items") or []}, transcript.text)
        out["items"] = checked["items"]
        out["rejected"] = checked["rejected"]
    elif mode == "decisions":
        out["decisions"] = [_lead_colon(str(s)).strip() for s in (raw.get("decisions") or []) if str(s).strip()]
        out["open_questions"] = [_lead_colon(_question_text(q)).strip() for q in (raw.get("open_questions") or []) if _question_text(q)]
    return out
