"""Сжатие длинных записей перед отправкой в службы, которые не принимают много звука.

Whisper на своём сервере может тянуть длинный файл, а облачные службы — нет: у Yandex SpeechKit
потолок в один мегабайт на запрос, и часовая встреча в него не влезает. Поэтому длинный звук
ужимается вдвое: остаются громкие куски (там речь) с короткими склейками, а тишина выпадает.
Признаки тишины считаются по огибающей, а не по общему уровню: иначе тихий микрофон целиком
считался бы тишиной и от записи ничего бы не осталось.
"""

from __future__ import annotations

import audioop
import io
import wave

# Окно, по которому решаем «здесь говорят»: 30 мс. Короче — решение дрожит, длиннее — режем слова.
_FRAME_MS = 30
# Порог относительно девятого дециля громкости: он адаптируется к микрофону человека.
_QUIET_RATIO = 0.12
# Сколько оставлять перед и после найденной речи, чтобы не срезать первые и последние слоги.
_PAD_MS = 120
# Минимальная склейка между кусками: рваные склейки дают щелчки и склеивают слова.
_MIN_GAP_MS = 250


def wav_params(data: bytes) -> tuple[int, int, int] | None:
    """(частота, ширина, каналы) из заголовка WAV или None, если это не WAV."""
    try:
        with wave.open(io.BytesIO(data), 'rb') as wav:
            return wav.getframerate(), wav.getsampwidth(), wav.getnchannels()
    except (wave.Error, EOFError):
        return None


def squeeze(data: bytes, *, limit: int, sample_rate: int = 16000) -> tuple[bytes, float, bool]:
    """Ужимает WAV под лимит. Возвращает (звук, коэффициент сжатия, сжалось ли что-то).

    Сначала выкидываем тишину, только потом — если всё ещё не влезает — прореживаем звук вдвое
    до нужной частоты. Так короткая встреча приходит в службу без потерь, а длинная — доходит.
    """
    if len(data) <= limit:
        return data, 1.0, False
    raw = data
    try:
        with wave.open(io.BytesIO(data), 'rb') as wav:
            channels, width, rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
            frames = wav.readframes(wav.getnframes())
            mono = audioop.tomono(frames, width, 0.5, 0.5) if channels > 1 else frames
    except (wave.Error, EOFError, audioop.error):
        return data, 1.0, False
    frame_bytes = max(1, width) * int(rate * _FRAME_MS / 1000)
    levels = [audioop.rms(mono[i:i + frame_bytes], width)
              for i in range(0, len(mono) - frame_bytes + 1, frame_bytes)]
    if not levels:
        return data, 1.0, False
    ordered = sorted(levels)
    loud = ordered[int(len(ordered) * 0.9) - 1 if ordered else 0] or 1
    threshold = max(60, loud * _QUIET_RATIO)
    keep = [level >= threshold for level in levels]
    # Склейки: речь рядом с куском тишины чуть короче минимальной считаем продолжением речи.
    min_gap = max(1, int(_MIN_GAP_MS / _FRAME_MS))
    padded = max(1, int(_PAD_MS / _FRAME_MS))
    filled: list[bool] = []
    for index, speaking in enumerate(keep):
        if speaking:
            for back in range(1, padded + 1):
                if index - back >= 0:
                    keep[index - back] = True
            for forward in range(1, padded + 1):
                if index + forward < len(keep):
                    keep[index + forward] = True
    for index, speaking in enumerate(keep):
        if speaking:
            filled.append(True)
            continue
        before = any(keep[max(0, index - min_gap):index])
        after = any(keep[index:index + min_gap])
        filled.append(before and after)
    if not any(filled):
        return data, 1.0, False
    parts = [mono[index * frame_bytes:(index + 1) * frame_bytes]
             for index, speaking in enumerate(filled) if speaking]
    parts.append(mono[len(filled) * frame_bytes:])
    squeezed = b''.join(parts)
    rate = int(rate)
    while len(squeezed) > limit and rate > 1000:
        halved = audioop.ratecv(squeezed, width, 1, rate, rate // 2, None)[0]
        if len(halved) >= len(squeezed):
            break
        squeezed, rate = halved, rate // 2
    if len(squeezed) >= len(data):
        return data, 1.0, False
    out = io.BytesIO()
    with wave.open(out, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(squeezed)
    return out.getvalue(), round(len(data) / max(1, len(squeezed)), 2), True
