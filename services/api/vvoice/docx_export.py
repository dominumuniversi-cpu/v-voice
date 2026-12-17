"""Лекция как документ Word: текст модели превращается в .docx с настоящими заголовками.

Зачем отдельный модуль: форматирование (заголовки, списки, абзацы) — это не про модель,
а про документ. Модель отдаёт свою разметку строками (# , ## , - ), здесь она становится
стилями Word. Библиотека python-docx — из реестра PyPI, ставится через requirements.txt.
"""

from __future__ import annotations

import re
from pathlib import Path


def _clean(text: str) -> str:
    # Снимаем остатки markdown-жирного: «**Стороны**» не должно выглядеть звёздочками в Word.
    return re.sub(r"\*\*([^*]+)\*\*", r"\1", text).strip()


def lecture_to_docx(text: str, path: str | Path) -> Path:
    """Пишет лекцию в .docx. Пустой текст — ошибка: пустой файл отдавать нельзя."""
    from docx import Document  # python-docx: тяжёлый импорт только на этом маршруте

    body = (text or "").strip()
    if not body:
        raise ValueError("lecture_empty")
    doc = Document()
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("# ") and not line.startswith("## "):
            doc.add_heading(_clean(line[2:]), level=0)
        elif line.startswith("## "):
            doc.add_heading(_clean(line[3:]), level=1)
        elif line.startswith("### "):
            doc.add_heading(_clean(line[4:]), level=2)
        elif line.startswith("- "):
            doc.add_paragraph(_clean(line[2:]), style="List Bullet")
        else:
            doc.add_paragraph(_clean(line))
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(target))
    return target
