"""Разбор длинной записи: звук отдаётся распознаванию кусками, а не одним файлом.

Зачем: провайдеры принимают файл до 24 МБ (25 МБ у OpenAI), а час разговора в нашем
формате — 115 МБ. Запись 35 минут (56 МБ) не уходила никуда: сервер отвечал
«запись больше 24 МБ: провайдер такой файл не примет», и человек видел пустую
расшифровку, хотя звук лежал целым. Режем запись на куски по несколько минут и
склеиваем времена реплик — без ограничения по длине разговора.
"""
from __future__ import annotations

import io
import os
import wave
from dataclasses import replace
from typing import Any

# Куски по 8 минут: 16000 Гц × 2 байта × 480 с = 15,4 МБ — запас есть и до 24 МБ, и до 25 МБ.
# Меньше нельзя: короткий кусок рвёт фразу на стыке. Больше — упираемся в предел провайдера.
SLICE_S = 8 * 60


def split_wav(data: bytes, slice_s: int = SLICE_S) -> list[tuple[bytes, float]]:
    """Режет WAV на куски того же формата. Возвращает пары (кусок, сдвиг в секундах)."""
    with wave.open(io.BytesIO(data), 'rb') as handle:
        params = handle.getparams()
        frames = handle.getnframes()
        rate = handle.getframerate() or 1
        step = max(1, int(rate * slice_s))
        out: list[tuple[bytes, float]] = []
        at = 0
        while at < frames:
            handle.setpos(at)
            part = handle.readframes(min(step, frames - at))
            if not part:
                break
            buf = io.BytesIO()
            with wave.open(buf, 'wb') as piece:
                piece.setnchannels(params.nchannels)
                piece.setsampwidth(params.sampwidth)
                piece.setframerate(params.framerate)
                piece.writeframes(part)
            out.append((buf.getvalue(), at / float(rate)))
            at += step
    return out


def _shift(segments: Any, seconds: float) -> list[Any]:
    """Сдвигает времена реплик куска: человеку нужны минуты ОТ НАЧАЛА РАЗГОВОРА."""
    out = []
    for segment in segments or []:
        try:
            # Заменяем только время: голос, уверенность и пометку шума провайдер уже проставил.
            moved = replace(segment, start_s=float(segment.start_s) + seconds,
                            end_s=float(segment.end_s) + seconds)
        except (AttributeError, TypeError):
            continue
        out.append(moved)
    return out


def transcribe_in_parts(provider: Any, path: str, slice_s: int = SLICE_S) -> list[Any]:
    """Расшифровывает запись по частям и склеивает реплики со временем от начала."""
    with open(path, 'rb') as handle:
        data = handle.read()
    pieces = split_wav(data, slice_s)
    if len(pieces) <= 1:
        return list(provider.transcribe_file(path))
    tmp = str(path) + '.slice.wav'
    merged: list[Any] = []
    try:
        for chunk, shift in pieces:
            # Куски отдаём тем же путём, что и целый файл: провайдер не должен знать о нарезке.
            # Файл к тому же не придётся передавать в провайдера через огромный base64.
            with open(tmp, 'wb') as handle:
                handle.write(chunk)
            merged.extend(_shift(provider.transcribe_file(tmp), shift))
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return merged
