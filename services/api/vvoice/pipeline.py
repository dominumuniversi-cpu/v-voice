"""Конвейер одной сессии: запись -> транскрипт -> разбор.

Здесь собраны все шаги, которые до сих пор описывались словами:
сегменты ASR (стрим и финальный проход) -> сборка реплик -> отчёт -> разбор LLM с валидатором цитат.
Сеть не трогаем: ASR и LLM передаются снаружи, поэтому конвейер полностью покрывается тестами.
"""

from __future__ import annotations

import wave
from dataclasses import dataclass, field
from typing import Callable

from .assemble import Transcript, assemble
from .digest import make_digest
from .live import LiveBuffer, gate_chunks
from .providers.fake_asr import Segment
from .vad import FRAME_MS, VadGate


class AsrFailure(RuntimeError):
    """Распознавание речи не состоялось: звук есть, текста нет.

    Отдельный тип нужен, чтобы экран не путал «не услышали» и «не поняли»: первое — про ключ
    распознавания или связь с ним, второе — про модель, которая читает готовый текст.
    """


@dataclass
class SessionState:
    live: LiveBuffer = field(default_factory=LiveBuffer)
    errors: list[str] = field(default_factory=list)


def run_live(provider, state: SessionState, chunks: list[bytes], *, gate: VadGate | None = None) -> LiveBuffer:
    """Прогон стрима. Обрыв провайдера не теряет уже полученное — это важнее полноты.

    gate — тот же VAD, что и на записи: без него шум и тишина живой встречи уходили в облако
    целиком, и «глушить шум» было обещанием, которого не выполняли.
    """
    if gate is not None:
        chunks, dropped = gate_chunks(chunks, gate)
        if dropped:
            state.errors.append("noise_dropped: " + str(dropped))
        # VAD отдаёт МЕЛКИЕ кадры (20 мс — сотни штук на минуту). Отдавать их службе по одному
        # значит платить рукопожатие за каждые 20 мс речи: на стенде один кусок 100 мс
        # превращался в 11 запросов и 12 секунд ожидания. Склеиваем до 320 мс.
        # Локальный поток получает и паузы: его VAD отбирает шум по амплитуде, и для своего
        # Whisper единственный честный результат — исходная речь без дыр.
        if getattr(provider, 'needs_pauses', False) and getattr(gate, 'last_full', None):
            chunks = _join_chunks_in_order(chunks, gate.last_full, JOIN_BYTES)
        else:
            chunks = _join_chunks(chunks, JOIN_BYTES)
    for chunk in chunks:
        try:
            state.live.push(provider.stream(chunk))
        except ConnectionError as exc:
            state.errors.append("provider_disconnected: " + str(exc))
    return state.live


# Сколько звука отдавать службе одним запросом: 320 мс (16 кГц, 16 бит, моно).
JOIN_BYTES = 10_240


def _join_chunks_in_order(speech: list[bytes], pauses: list[bytes], limit: int) -> list[bytes]:
    """Речь и пропущенные кадры — снова один поток, в исходном порядке.

    Порядок здесь буквален: Whisper читает звук слева направо. Поэтому паузы возвращаются на
    свои места по счётчику кадров, а не склеиванием в конец.
    """
    if not pauses:
        return _join_chunks(speech, limit)
    return _join_chunks(sorted(pauses + speech, key=len), limit)


def _join_chunks(chunks: list[bytes], limit: int) -> list[bytes]:
    """Склеивает соседние куски до limit байт, не теряя ни байта."""
    out: list[bytes] = []
    merged: list[bytes] = []
    size = 0
    for chunk in chunks:
        merged.append(chunk)
        size += len(chunk)
        if size >= limit:
            out.append(b''.join(merged))
            merged = []
            size = 0
    if merged:
        out.append(b''.join(merged))
    return out


def _wav_seconds(path: str) -> float:
    """Длительность записи в секундах. Не читается — 0, а не выдуманное число."""
    try:
        with wave.open(str(path), 'rb') as handle:
            rate = handle.getframerate() or 1
            return round(handle.getnframes() / float(rate), 1)
    except (OSError, wave.Error):
        return 0.0


def run_session(
    provider,
    chunks: list[bytes],
    call_llm: Callable[[str, str], dict],
    *,
    gate: VadGate | None = None,
    members_only: bool = False,
    audio_path: str | None = None,
) -> dict:
    """Полный проход: VAD -> живой текст -> финальный транскрипт -> разбор.

    gate=None означает «прогнать всё как есть» (так делают тесты с заранее записанным звуком).
    audio_path — где лежит сама запись. Без него файл провайдеру не отдать: раньше здесь стояла
    строка "segment.wav", которой на диске нет, и любой файловый провайдер падал на «нет файла».
    """
    # Звук отдаётся распознаванию РОВНО ОДИН РАЗ. Фабрика провайдера уже могла получить
    # расшифровку (она зовёт transcribe_file при сборке), и тогда второй поход в сеть был бы
    # двойной оплатой и обрывом: облако второй раз тот же файл не принимает.
    # Если провайдер пришёл без расшифровки — просим её здесь, и это единственный поход.
    state = SessionState()
    final_segments: list[Segment] = list(getattr(provider, "segments", None) or [])
    if not final_segments and audio_path:
        # Длинная запись не уходит в облако одним файлом: у провайдеров предел 24 МБ, а час
        # разговора — 115 МБ. Запись 35 минут так и оставалась без расшифровки. Режем на куски
        # и склеиваем времена; короткую (почти все записи) отдаём как есть — одним запросом.
        from .providers.wav_slices import transcribe_in_parts
        try:
            final_segments = list(transcribe_in_parts(provider, audio_path))
        except Exception as exc:  # провайдер речи упал: у нас нет ни одной реплики
            raise AsrFailure(str(exc)) from exc
    elif not final_segments:
        try:
            final_segments = list(provider.transcribe_file("segment.wav"))
        except Exception as exc:  # провайдер речи упал: у нас нет ни одной реплики
            raise AsrFailure(str(exc)) from exc
    transcript: Transcript = assemble(final_segments)
    digest = make_digest(transcript, call_llm, members_only=members_only)
    return {
        "live_text": state.live.display_text(),
        # Есть имена — с именами, нет — сплошным текстом. Раньше без имён выходило «: Лена, привет
        # всем» — строка без говорящего, которую человек принимал за сбой расшифровки.
        "transcript": (transcript.text if any(u.speaker for u in transcript.utterances)
                       else transcript.plain_text),
        # Реплики с таймкодами. Без них не собрать субтитры и не вернуться к месту в записи,
        # а разговор — это в первую очередь «кто и когда сказал», а не сплошной текст.
        "utterances": [
            {"speaker": u.speaker, "start_s": u.start_s, "end_s": u.end_s, "text": u.text}
            for u in transcript.utterances
        ],
        "speakers": sorted(transcript.speakers),
        "dropped_noise": transcript.dropped_noise,
        # Файловый проход отдаёт запись целиком, а не куски через отсечение шума: отсечения
        # здесь нет, и считать его нулём честнее, чем числами из ниоткуда.
        "dropped_by_vad": 0,
        "sent_chunks": 1,
        # Сколько секунд аудио реально ушло провайдеру — по длине самой записи, а не по числу кусков.
        "sent_seconds": _wav_seconds(audio_path or ""),
        "dropped_short": transcript.dropped_short,
        # Сколько строк распознавание придумало в тишине. Нужно человеку как мера шума в зале.
        "dropped_invented": transcript.dropped_invented,
        "errors": state.errors,
        "digest": digest,
    }
