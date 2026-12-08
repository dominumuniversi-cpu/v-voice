"""Whisper через сеть: своё распознавание на нашем сервере, без ключей и облака.

Почему отдельный сервис, а не модель внутри API: модель держит сотни мегабайт памяти,
и в одном процессе с записями она мешала бы всему остальному.

Честная граница: качество Whisper на русском ниже, чем у GigaAM-v3, но GigaAM требует CUDA,
а на нашем сервере видеокарты для него нет. Поэтому здесь Whisper — рабочая замена, а не идеал.
"""

from __future__ import annotations

import base64
import json
import os
import struct
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .fake_asr import Segment

DEFAULT_URL = os.environ.get('VV_ASR_URL', 'http://voice-asr:8090')
TIMEOUT_S = float(os.environ.get('VV_ASR_TIMEOUT', '600'))
# Кусок живого потока ждёт меньше: длинное ожидание рвёт живой текст, а файл всё равно
# разберётся после «Стоп». 25 с — с запасом на 1–2 секунды звука на CPU-Whisper.
STREAM_TIMEOUT_S = float(os.environ.get('VV_ASR_STREAM_TIMEOUT', '90'))


@dataclass
class WhisperAsr:
    """Клиент к микросервису распознавания. Контракт — как у остальных провайдеров речи."""

    base_url: str = DEFAULT_URL
    language: str = 'ru'
    # Что ответил сервис: модель и устройство. Экран говорит этим, где идёт распознавание,
    # вместо того чтобы обещать «Whisper» и молчать о том, какая именно модель поднята.
    model: str = ''
    segments: list[Segment] = field(default_factory=list)
    # Сколько звука уже прогнано потоком: смещения реплик считаются от начала разговора.
    offset_s: float = 0.0

    def stream_file(self, path: str) -> list[Segment]:
        """Живой поток прямо по файлу записи: весь звук по порядку, без пересылки кусками."""
        return self.transcribe_file(path)

    def transcribe_file(self, path: str) -> list[Segment]:
        """Отправляет запись целиком и получает сегменты с временами."""
        with open(path, 'rb') as handle:
            audio = handle.read()
        payload = json.dumps({'audio_base64': base64.b64encode(audio).decode('ascii'),
                              'language': self.language}).encode('utf-8')
        request = urllib.request.Request(self.base_url.rstrip('/') + '/v1/transcribe', data=payload,
                                         headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_S) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            detail = ''
            try:
                detail = json.loads(exc.read().decode('utf-8')).get('message', '')
            except Exception:  # noqa: BLE001 — сообщение уже есть кодом ошибки
                pass
            raise RuntimeError('распознавание не удалось: ' + (detail or str(exc.code))) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError('сервис распознавания недоступен: ' + str(exc.reason)) from exc
        model = str(data.get('model') or '').strip()
        if model:
            self.model = model
        self.segments = [Segment(start_s=float(s.get('start_s', 0.0)), end_s=float(s.get('end_s', 0.0)),
                                 text=str(s.get('text', '')).strip())
                         for s in data.get('segments', []) if str(s.get('text', '')).strip()]
        return self.segments

def _wav_header(pcm_bytes: int, rate: int = 16_000) -> bytes:
    """Заголовок WAV на кусок звука: 44 байта, PCM 16 бит моно.

    Размер в заголовке обязан совпадать с длиной данных. Ошибка здесь тихая: сервис читает
    файл по заголовку и отдаёт модели обрезанный звук — в живом тексте появлялись «На», «А»,
    «3 3 3» вместо фраз, хотя тот же звук, поданный целиком, распознавался правильно.
    """
    data = bytes(pcm_bytes)
    return (b'RIFF' + struct.pack('<I', 36 + len(data)) + b'WAVEfmt '
            + struct.pack('<IHHIIHH', 16, 1, 1, rate, rate * 2, 2, 16)
            + b'data' + struct.pack('<I', len(data)))

@dataclass
class LiveWhisper:
    """Живой поток на своём Whisper: режет звук на фразы по тишине, а не по таймеру.

    Почему окно, а не один кусок: Whisper на 2 секундах ничего не узнаёт («пусто»), на 10 —
    начинает, а реплика живёт дольше одного куска. Поэтому звук копится в окно, и распознаётся
    только когда наступила пауза в речи или окно переросло MAX_WINDOW_S. Так же устроены
    WhisperLive и подобные: сегментация по тишине, затем распознавание накопленного окна.

    Хвост окна переносится в следующее: фразу не рвём на стыке. Накопленное окно целиком лежит
    не дольше MAX_WINDOW_S, поэтому память длинной встречи не растёт.
    """

    base_url: str = DEFAULT_URL
    language: str = 'ru'
    # Копится, пока не станет тихо.
    # Только bytes и числа: bytearray в поле dataclass не копируется, и два разговора писали бы
    # звук в общий буфер — один и тот же кусок распознавался бы дважды.
    window: bytes = b''
    # Начало текущего окна: смещения реплик считаются от него, а не от последнего куска.
    offset_s: float = 0.0
    window_start_s: float = 0.0
    silent_bytes: int = 0
    model: str = ''
    # Звуковой хвост прошлого окна: единственный честный контекст для Whisper.
    tail: bytes = b''

    # Живому Whisper нужны паузы: дыры в окне он слышит как обрывки слов.
    needs_pauses: bool = True
    # Живое распознавание читает файл записи целиком: кусок из запроса — это 100 мс из
    # середины фразы, и на нём Whisper узнаёт «А» и «На» вместо речи.
    wants_file: bool = True

    def stream_file(self, path: str) -> list[Segment]:
        """Живой поток прямо по файлу записи: весь звук по порядку, без пересылки кусками."""
        return WhisperAsr(base_url=self.base_url, language=self.language).transcribe_file(path)

    def stream(self, pcm: bytes) -> list[Segment]:
        """Кусок живого потока; распознаёт окно, если наступила пауза или окно велико."""
        if not pcm:
            return []
        if not self.window:
            self.window_start_s = self.offset_s
        self.window += bytes(pcm)
        start = self.window_start_s
        self.offset_s += len(pcm) / 32000.0
        self.silent_bytes = self.silent_bytes + len(pcm) if _is_quiet(pcm) else 0

        # Тишину не отправляем вовсе: окно из одних пауз модель всё равно не прочтёт, а время
        # на CPU-Whisper — секунды, и они стоят дороже, чем ожидание настоящей речи.
        if len(self.window) <= self.silent_bytes:
            return []
        # Окно короткое — только если фраза явно закончена: пауза не меньше 1,2 с.
        pause = self.silent_bytes >= PAUSE_BYTES
        too_long = len(self.window) >= MAX_WINDOW_BYTES
        # Минимум звука: на 1–2 секундах Whisper отвечает пустым, и ждать его нет смысла.
        # Но верхнее окно снимает и этот порог: иначе 3–8 секунд РЕЧИ без паузы никогда не
        # распознаются («щелчок и минута тишины» — живая проба, на которой не было ни слова),
        # и человек видит пустой экран, хотя говорит нормально.
        if not (pause or too_long) or (len(self.window) < MIN_SPEECH_BYTES and not too_long):
            return []
        # Окно целиком — одно распознавание. Подсказка о теме из текста делала хуже: Whisper
        # начинал «слышать» слова подсказки вместо речи. Единственный честный контекст — сам
        # звук: хвост прошлого окна идёт в следующее, слова на стыке не рвутся.
        audio = self.tail + bytes(self.window)
        tail = audio[-OVERLAP_BYTES:] if len(audio) > OVERLAP_BYTES else audio
        found = _recognize(self.base_url, audio, self.language, start)
        if not found:
            # Модель на этом окне не разобрала ни слова. Окно НЕ выбрасываем: звук остаётся
            # началом следующего, и фраза ещё будет услышана. Раньше окно стиралось, и
            # 3–8 секунд речи без паузы уходили в никуда — человек говорил в пустоту.
            self.tail = tail
            return []
        self.tail = tail
        self.window = b''
        self.silent_bytes = 0
        # Смещения считаем от начала ОКНА, а не после переноса хвоста: иначе реплики
        # съезжают вперёд (замер: «12.6» там, где звучало «0.4»).
        return found


# 0,6 с тишины достаточно, чтобы считать фразу законченной; 20 с — потолок окна, чтобы
# Whisper не разбирал минуту за раз и текст успевал за разговором.
# Паузу считаем по половине секунды, но живой кусок с телефона бывает 100–200 мс, и порог
# должен набираться из нескольких тихих кусков: 4 тихих куска по 100 мс — это ещё пауза.
# Пауза 1,2 с — это конец мысли. Меньшие паузы в живой речи постоянны, и окно
# закрывалось на 1–2 секундах: в таком огрызке Whisper узнаёт «А» и «На» вместо фраз.
PAUSE_BYTES = 16_000 * 2 * 1.2
# Окно не короче 8 секунд. Замер 05.12.2026 на стенде: на 4 секундах звука Whisper отвечает
# пустотой за 0,0–2,7 с (вырожденный пустой ответ), на тех же 8 секундах — настоящей речью.
# Короче не значит быстрее: получается тишина. Долгая задержка на непрерывной речи — это цена
# CPU-модели small, а не размер окна.
MAX_WINDOW_BYTES = 16_000 * 2 * 8
# 3 с — минимум, на котором Whisper уверенно узнаёт фразу; на 1–2 с он почти всегда
# отвечает пустым или одним словом-артефактом.
MIN_SPEECH_BYTES = 16_000 * 2 * 3
# 1 с звука из прошлого окна: слова на стыке распознаются правильно.
OVERLAP_BYTES = 16_000 * 2
# Перекрытие: последняя реплика не рвётся посередине слова.


def _is_quiet(pcm: bytes, threshold: int = 200) -> bool:
    """Тихая ли половина секунды: средняя амплитуда ниже порога."""
    if len(pcm) < 320:
        return False
    count = len(pcm) // 2
    sample = struct.unpack('<%dh' % count, pcm[:count * 2])
    return sum(abs(x) for x in sample) / count < threshold


def _recognize(base_url: str, audio: bytes, language: str, start_s: float) -> list[Segment]:
    """Один запрос к сервису распознавания на накопленное окно.

    """
    payload = json.dumps({'audio_base64': base64.b64encode(_wav_header(len(audio)) + audio).decode('ascii'),
                          'language': language}).encode('utf-8')
    request = urllib.request.Request(base_url.rstrip('/') + '/v1/transcribe', data=payload,
                                     headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=STREAM_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        raise ConnectionError('распознавание окна не удалось: ' + str(exc.code)) from exc
    except urllib.error.URLError as exc:
        raise ConnectionError('сервис распознавания недоступен: ' + str(exc.reason)) from exc
    out: list[Segment] = []
    for item in data.get('segments', []):
        text = str(item.get('text', '')).strip()
        if not text:
            continue
        out.append(Segment(start_s=start_s + float(item.get('start_s', 0.0)),
                           end_s=start_s + float(item.get('end_s', 0.0)), text=text))
    return out
