"""Живой текст: склейка стрима и порядок «приблизительно -> окончательно».

Пользователь видит серый приблизительный текст, который потом «оседает» в итоговый.
Для разбора LLM берём ТОЛЬКО окончательный текст: volatile может измениться и породить
цитату, которой в итоге не будет (и валидатор её справедливо отбракует).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .providers.fake_asr import Segment
from .vad import VadGate


@dataclass
class LiveBuffer:
    finals: list[Segment] = field(default_factory=list)
    volatile: Segment | None = None
    last_update_s: float = 0.0

    def push(self, segments: list[Segment]) -> None:
        for seg in segments:
            if seg.volatile:
                self.volatile = seg
            else:
                self.finals.append(seg)
                self.volatile = None
            self.last_update_s = max(self.last_update_s, seg.end_s)

    def display_text(self) -> str:
        """Текст для экрана «Слушаю»: окончательное + (приблизительное в кавычках)."""
        final = " ".join(s.text.strip() for s in self.finals).strip()
        approx = (self.volatile.text.strip() if self.volatile else "")
        return (final + " " + approx).strip()


# Куски речи склеиваем до 0,5 с: отдельные 20-мс кадры Whisper не понимает вовсе, и в живом
# окне вместо фраз получались «А» и «На». Склейка возвращает звуку его настоящую длину.
GATE_JOIN_BYTES = 16_000


def gate_chunks(chunks: list[bytes], gate: VadGate) -> tuple[list[bytes], int]:
    """Прогоняет звук через VAD ДО отправки в облако.

    Возвращает (что отправить, сколько кадров отброшено). Главный результат здесь не деньги,
    а приватность и батарея: тишина и шум не уходят с телефона вообще.

    Кадр VAD — 20 мс, а кусок телефона — 100 мс и больше. Раньше целый кусок судился одним
    средним уровнем на весь кусок (и этот средний считался по первым 640 байтам): фраза
    попадала в шум целиком, и живой текст оставался пустым при внятной речи. Теперь кусок
    режется на кадры, и каждый решается отдельно — как и задумано в VadGate.push.
    """
    frame_bytes = frame_size_bytes()
    sent: list[bytes] = []
    dropped = 0
    started = False
    for chunk in chunks:
        for start in range(0, len(chunk), frame_bytes):
            frame = chunk[start:start + frame_bytes]
            # Хвост короче кадра дополняем нулями: 20 мс звука вместо потери последнего слова.
            if len(frame) < frame_bytes:
                frame = frame + b"\x00" * (frame_bytes - len(frame))
            if gate.push(frame):
                if not started:
                    # Преролл — ТОЛЬКО начало реплики. Раньше он досылался и на каждом кадре
                    # после паузы, и один кусок 100 мс превращался в четыре запроса к службе
                    # речи (по 20 мс каждый): живой текст отставал в разы.
                    tail = gate.preroll
                    gate.preroll = []
                    sent.extend(tail)
                    started = True
                sent.append(frame)
            else:
                dropped += 1
                started = False
    # Кадры — это 20 мс. Отправлять их по одному бессмысленно: модель слышит щелчки.
    # Весь звук отдаём отдельно: своему распознаванию нужен поток без дыр и перестановок.
    gate.last_full = gate.take_all()
    return _merge(sent, GATE_JOIN_BYTES), dropped


def _merge(frames: list[bytes], limit: int) -> list[bytes]:
    """Склеивает кадры подряд до limit байт, не теряя ни байта."""
    out: list[bytes] = []
    buf = b''
    for frame in frames:
        buf += frame
        if len(buf) >= limit:
            out.append(buf)
            buf = b''
    if buf:
        out.append(buf)
    return out


def frame_size_bytes() -> int:
    """Байт в одном кадре VAD (20 мс, 16 кГц, 16 бит, моно)."""
    from .vad import FRAME_SAMPLES

    return FRAME_SAMPLES * 2
