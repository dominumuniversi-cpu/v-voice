"""Запуск разбора сохранённой записи.

Зачем отдельно от маршрута: маршрут только принимает байты, а здесь — вся последовательность
(найти запись, распознать, разобрать, сохранить). Так проверки могут подставить заранее
записанный звук и синтетический ответ модели, не обращаясь ни к одному внешнему сервису.

Правила:
  1. Нет записи — понятный отказ, а не пустой разбор.
  2. Провайдер упал — разбор не сохраняется частично.
  3. Успех — разбор сохраняется и сразу доступен по тому же идентификатору.
"""

from __future__ import annotations

import re

from dataclasses import dataclass
import struct
from pathlib import Path
from typing import Any, Callable

from .errors import explain_digest_failure, scrub
from .digest_store import DigestStore
from .pipeline import AsrFailure, run_session
from .records import records_dir
from .storage import AudioStore


@dataclass
class JobResult:
    status: int
    body: dict[str, Any]


def _streamed(root: Path, session_id: str) -> Any:
    """Запись, сложенная приёмом потока кусков. Нет файла — None, а не выдумка."""
    from .audio_stream import HEADER_SIZE, StreamState
    from .storage import Stored

    if not session_id or not all(ch.isalnum() or ch in '_-' for ch in session_id):
        return None
    path = Path(root) / (session_id + '.wav')
    if not path.exists() or path.stat().st_size <= HEADER_SIZE:
        return None
    return Stored(path=path, size=path.stat().st_size)


# Меньше половины секунды звука — распознавать нечего. Такая запись — не сбой провайдера.
# Сравнение строгое: ровно половина секунды (16000 байт) — это ещё запись, и она разбирается.
_SILENT_BYTES = 15999

# Заголовок WAV и скорость звука приёма кусками: 16 кГц, моно, 16 бит.
_WAV_HEADER = 44
_BYTES_PER_SECOND = 32000


# С какой громкости окно считается «звуком», а не шумом: пик окна по шкале −1..1.
# Снято с живых замеров: абсолютная тишина даёт 0, пик фона комнаты — около 0,03 (1 % шкалы),
# пик громкой речи и телевизора — 0,2 и выше. Порог ставим на границе слышимого: ниже этого
# в записи нечего распознавать, и росток шума не должен выглядеть разговором.
_LOUD_RMS = 0.03
# Разброс громкости между окнами: у живой речи окна различаются, у ровного гула и трансляции —
# нет. Замеры: проба «шумный зал» — 0,0049 и 0,0049 (1,00), «тихий человек» — 0,0009 и 0,013
# (в 14 раз). Тонкая настройка у порога шума не помогает: разницу несут ГРОМКИЕ окна.
# Доля времени громче шума, после которой это уже разговор, и длина самого длинного такого
# куска. Замеры на живых записях: 25dfe6ac (комната и телевизор) — 41 % и 22 с; речь в
# комнате — 70 %+ и минуты подряд; чистая тишина — 0 % и 0 с. Порог между ними, замерено.
# Постоянный тон (гул, телевизор на одной ноте) — не речь: у живой речи громкость меняется
# от окна к окну в разы. Меряем, какое из громких окон тише самого громкого, в разах.
# С какой длины ровный звук считается фоном, а не громким человеком или сигналом у кассы.
# Телевизор и трансляция идут минутами; короткий громкий ровный звук — это уже событие.
# Окно проверки: 2 секунды. Короткий щелчок не должен выдавать запись за разговор.
_PROBE_WINDOW_S = 2.0


_MARKUP_RE = re.compile(r'\*\*([^*]+)\*\*|__([^_]+)__')


def plain_markup(value: Any) -> Any:
    """Снимает **жирный** и __подчёркнутый__: разметка модели не должна читаться как текст.

    Приёмка нашла в выжимке «Speaker **1**» — человек видел звёздочки в рассказе о разговоре.
    Чистим только то, что отдаём наружу: сохранённый разбор остаётся как был.
    """
    if isinstance(value, str):
        if '**' not in value and '__' not in value:
            return value
        return _MARKUP_RE.sub(lambda m: m.group(1) or m.group(2) or '', value)
    if isinstance(value, list):
        return [plain_markup(item) for item in value]
    if isinstance(value, dict):
        return {key: plain_markup(item) for key, item in value.items()}
    return value


def _declared_seconds(path: Path) -> float:
    """Сколько секунд обещает заголовок WAV. 0 — заголовок не читается."""
    try:
        import wave
        with wave.open(str(path), "rb") as handle:
            return handle.getnframes() / float(handle.getframerate() or 1)
    except Exception:  # noqa: BLE001 — битый файл: решает обычный путь
        return 0.0


def _read_seconds(path: Path) -> float:
    """Сколько секунд звука реально лежит в файле (может быть меньше обещанного)."""
    try:
        size = Path(path).stat().st_size - 44
        import wave
        with wave.open(str(path), "rb") as handle:
            rate = handle.getframerate() or 16000
            channels = handle.getnchannels() or 1
            width = handle.getsampwidth() or 2
        return max(0.0, size) / float(rate * channels * width)
    except Exception:  # noqa: BLE001
        return 0.0


def _disk_size(path: Path, declared: int) -> int:
    """Настоящий размер файла записи; если файла нет — заявленный размер."""
    try:
        return Path(path).stat().st_size or int(declared or 0)
    except OSError:
        return int(declared or 0)


def _audio_fingerprint(stored: Any) -> dict[str, Any]:
    """Отпечаток записи: сколько в ней звука и когда она собрана.

    Зачем: разбор хранится под именем сессии, а имя сессии можно переиспользовать (страницу
    переустановили, запись собрали заново). Без отпечатка человек видел бы старую выжимку от
    прежнего разговора как ответ на новую запись — такое нашла приёмка.
    """
    stamp: dict[str, Any] = {}
    try:
        if getattr(stored, 'size', None) is not None:
            stamp['size'] = int(stored.size)
        path = getattr(stored, 'path', None)
        if path is not None and Path(path).exists():
            stat = Path(path).stat()
            stamp['size'] = int(stat.st_size)
            stamp['mtime'] = int(stat.st_mtime)
    except OSError:
        pass
    return stamp


def _same_audio(digest: Any, stamp: dict[str, Any]) -> bool:
    """Разбор относится к этой же записи? Нет отпечатка в разборе — считаем «да»."""
    if not isinstance(digest, dict) or not stamp:
        return True
    have = digest.get('audio')
    if not isinstance(have, dict) or not have:
        return True
    return have.get('size') == stamp.get('size') and have.get('mtime', have.get('size')) == stamp.get('mtime', have.get('size'))


def _mark_silent(path: Path) -> None:
    """Оставляет рядом с записью отметку «звука с микрофона не было».

    Отметка — файл рядом с записью, а не поле в базе: журнал читает каталог записей,
    и так она доедет до человека без миграций.
    """
    try:
        (path.parent / (path.stem + '.silent')).write_text('mic', encoding='utf-8')
    except OSError:
        pass


def _drop_mark(path: Path) -> None:
    """Снимает отметку «звука не было», если проверка её не подтвердила."""
    try:
        (path.parent / (path.stem + '.silent')).unlink()
    except OSError:
        pass


def _was_silent(path: Path) -> bool:
    """Есть ли отметка «микрофон ничего не слышал» рядом с записью."""
    try:
        return (path.parent / (path.stem + '.silent')).exists()
    except OSError:
        return False


def _mic_was_silent(path: Path) -> bool:
    """В записи ни одного окна громче слышимого порога: разговора за это время не было.

    Говорим только то, что видно: тишина. Правила «ровный звук» и «громко дольше N секунд»
    пробовали — на приёмке они объявили тихий разговор пустым и заперли человеку разбор.
    Поэтому всё, где хоть что-то слышно, уходит в обычный разбор: лучше «речь не найдена»,
    чем запрет открывать настоящий разговор.
    """
    try:
        import wave
        promise = _declared_seconds(path)
        with wave.open(str(path), "rb") as handle:
            window = int((handle.getframerate() or 16000) * _PROBE_WINDOW_S)
            while True:
                raw = handle.readframes(window)
                if not raw or not len(raw):
                    break
                samples = memoryview(raw).cast('h')
                if not len(samples):
                    break
                # Пик окна: у любого живого голоса он заметно выше порога, у тишины его нет.
                level = max(max(samples), -min(samples)) / 32768.0
                if level > _LOUD_RMS:
                    return False
        # Дошли до конца: ни одно окно не громче порога. Но если файл короче, чем обещает его
        # заголовок, звук мог потеряться при записи — это не тишина, разбираем обычным путём.
        if promise and _read_seconds(path) + 0.5 < promise:
            return False
        return True
    except Exception:  # noqa: BLE001 — не смогли прочитать звук: решает обычный путь
        return False


def _bytes_per_second(path: Path) -> int:
    """Сколько байт в секунде записи: по настоящей частоте из заголовка, иначе 32 000.

    Нужно журналу: запись с 48 кГц при счёте «32000 байт в секунду» выглядела втрое длиннее,
    и человек читал «звука 0:21» у семисекундного разговора (нашла приёмка).
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(_WAV_HEADER)
        if len(head) >= _WAV_HEADER and head[:4] == b"RIFF":
            rate = struct.unpack("<I", head[24:28])[0]
            if 8000 <= rate <= 192000:
                return int(rate) * 2
    except OSError:
        pass
    return _BYTES_PER_SECOND


def _mmss(seconds: float) -> str:
    """Секунды как мин:сс — человек сверяет это со временем разговора, а не с байтами."""
    total = int(max(0.0, seconds))
    return str(total // 60) + ":" + ("0" + str(total % 60) if total % 60 < 10 else str(total % 60))


def _streamed_span(session_id: str) -> str:
    """Где начинается и кончается звук собранного потоком файла, одной строкой.

    Почему отдельно: дыра в начале записи (телефон не дослал первые минуты) не видна ни
    по размеру файла, ни по расшифровке — там просто тишина. В журнале она должна называться.
    """
    try:
        path = records_dir() / (session_id + ".wav")
        if not path.exists():
            return ""
        body = path.read_bytes()[_WAV_HEADER:]
        if not body:
            return "звука нет"
        # Дыра заливается ровно нулями по два байта (PCM16). Тихая речь и гул комнаты дают
        # ненулевые байты, поэтому поиск от края показывает, с какой секунды звук реально есть.
        first = next((i for i in range(0, len(body), 2) if body[i:i + 2] != b"\x00\x00"), -1)
        if first < 0:
            return "одна тишина"
        last = len(body) - next((i for i in range(0, len(body), 2)
                                 if body[len(body) - 2 - i:len(body) - i] != b"\x00\x00"), 0)
        per_second = _bytes_per_second(path) if path is not None else _BYTES_PER_SECOND
        return "звук с " + _mmss(first / per_second) + " по " + _mmss(last / per_second)
    except Exception:  # журнал не должен мешать разбору
        return ""


def _log_analyze(session_id: str, stored: Any) -> None:
    """Печатает в журнал, сколько звука доехало до разбора и с какой минуты он начинается.

    Зачем: у сборки прошли все шаги приёма, но звук в файле кончался на первой минуте. Без
    этой строки такое кажется сбоем разбора, а на деле это недоставленный звук.
    """
    try:
        seconds = max(0, stored.size - _WAV_HEADER) / float(_bytes_per_second(stored.path))
        # Расхождение часов и звука: человек говорит «записал 10 минут», а в файле две. Если в
        # заголовке заявлено больше звука, чем лежит в данных, файл пришёл обрезанным — это и есть
        # первый признак, что запись на устройстве короче, чем думал человек.
        declared = ""
        try:
            head = stored.path.read_bytes()[:_WAV_HEADER]
            if len(head) == _WAV_HEADER:
                import struct

                declared_bytes = struct.unpack("<I", head[40:44])[0] if head[:4] == b"RIFF" else 0
                if declared_bytes > stored.size - _WAV_HEADER:
                    declared = (" (в заголовке заявлено " + _mmss(declared_bytes / float(_BYTES_PER_SECOND))
                                + " — файл пришёл обрезанным)")
        except Exception:  # журнал не должен мешать разбору
            declared = ""
        print("[stream] разбор " + session_id + ": звука " + _mmss(seconds)
              + " (" + str(stored.size) + " байт) " + _streamed_span(session_id) + declared)
    except Exception:  # журнал не должен мешать разбору
        pass


def analyze(
    session_id: str,
    *,
    store: AudioStore | None,
    digests: DigestStore | None,
    provider_factory: Callable[[Path], Any],
    call_llm: Callable[[str, str], dict],
    gate: Any = None,
    members_only: bool = False,
    mode: str | None = None,
) -> JobResult:
    """Разбор записи: mode=None — старый полный проход, иначе один режим из modes.MODES."""
    # Любой неожиданный сбой разбора — это ответ 502 с причиной, а не оборванное соединение.
    # Без этой сетки исключение вылетало из обработчика, и человек получал от прокси пустую
    # страницу Bad Gateway вместо слов и сохранённой записи.
    try:
        return _analyze(session_id, store=store, digests=digests, provider_factory=provider_factory,
                        call_llm=call_llm, gate=gate, members_only=members_only, mode=mode)
    except Exception as exc:  # noqa: BLE001 — разбор не должен ронять соединение
        return JobResult(502, dict({"error": "digest_failed", "kind": "internal",
                                    "detail": scrub(str(exc) or type(exc).__name__)[:300]},
                                   **explain_digest_failure(exc)))


def _transcript_from_cached(cached: dict) -> "Transcript | None":
    """Transcript из сохранённого разбора: другой режим не должен платить за ASR второй раз."""
    from .assemble import Transcript, Utterance

    utts = cached.get("utterances") or []
    rebuilt = []
    for u in utts:
        if not isinstance(u, dict):
            continue
        try:
            rebuilt.append(Utterance(speaker=str(u.get("speaker") or ""),
                                     start_s=float(u.get("start_s") or 0.0),
                                     end_s=float(u.get("end_s") or 0.0),
                                     text=str(u.get("text") or "")))
        except (TypeError, ValueError):
            continue
    return Transcript(utterances=rebuilt) if rebuilt else None


def _analyze_mode(
    mode: str,
    session_id: str,
    stored: Any,
    stamp: dict,
    digests: DigestStore,
    provider_factory: Callable[[Path], Any],
    call_llm: Callable[[str, str], dict],
    members_only: bool,
) -> JobResult:
    """Один режим разбора: ASR — один раз на запись, LLM — один раз на кнопку."""
    from .modes import MODES, run_mode

    if mode not in MODES:
        return JobResult(400, {"error": "bad_mode",
                                "message": "Такого режима разбора нет: " + mode})
    cached = digests.load(session_id)
    transcript = None
    if cached is not None and _same_audio(cached, stamp):
        transcript = _transcript_from_cached(cached)
    if transcript is None or not transcript.utterances:
        try:
            provider = provider_factory(stored.path)
        except Exception as exc:
            return JobResult(502, dict({"error": "asr_failed", "kind": "asr",
                                        "detail": scrub(str(exc))[:300]},
                                       **explain_digest_failure(exc)))
        from .assemble import assemble
        from .pipeline import AsrFailure
        from .providers.wav_slices import transcribe_in_parts

        try:
            segments = list(getattr(provider, "segments", None) or [])
            if not segments:
                segments = list(transcribe_in_parts(provider, stored.path))
            transcript = assemble(segments)
        except AsrFailure as exc:
            return JobResult(502, dict({"error": "asr_failed", "kind": "asr",
                                        "message": "Не удалось распознать речь: сервис распознавания "
                                                   "не ответил или отказал.",
                                        "detail": scrub(str(exc))[:300]}))
        except Exception as exc:
            return JobResult(502, dict({"error": "digest_failed"}, **explain_digest_failure(exc)))
    cached_modes = (cached or {}).get("modes") or {}
    if mode in cached_modes:
        return JobResult(200, plain_markup(dict(cached_modes[mode], mode=mode, cached=True,
                                                 message="Этот разбор уже готов: показываю сохранённый.")))
    try:
        result = run_mode(mode, transcript, call_llm, members_only=members_only)
    except Exception as exc:
        return JobResult(502, dict({"error": "digest_failed"}, **explain_digest_failure(exc)))
    if mode == "lecture":
        from .docx_export import lecture_to_docx
        from .records import records_dir

        try:
            path = lecture_to_docx(str(result.get("lecture") or ""),
                                   records_dir() / (session_id + ".docx"))
            result["lecture_file"] = path.name
        except Exception as exc:
            return JobResult(502, dict({"error": "lecture_failed",
                                        "message": "Не удалось собрать документ Word.",
                                        "detail": scrub(str(exc))[:200]}))
    saved = dict(cached) if cached is not None else {}
    if stamp:
        saved["audio"] = stamp
    if transcript.utterances and not saved.get("utterances"):
        # Расшифровка сохраняется рядом: следующие кнопки прочитают её без повторного ASR.
        saved["utterances"] = [{"speaker": u.speaker, "start_s": u.start_s, "end_s": u.end_s,
                                "text": u.text} for u in transcript.utterances]
        saved["transcript"] = transcript.text
    modes = dict(saved.get("modes") or {})
    modes[mode] = {key: value for key, value in result.items() if key != "mode"}
    saved["modes"] = modes
    digests.save(session_id, saved)
    return JobResult(200, plain_markup(dict(result, cached=False)))


def _analyze(
    session_id: str,
    *,
    store: AudioStore | None,
    digests: DigestStore | None,
    provider_factory: Callable[[Path], Any],
    call_llm: Callable[[str, str], dict],
    gate: Any = None,
    members_only: bool = False,
    mode: str | None = None,
) -> JobResult:
    """Тело разбора. Звать только через analyze: здесь может упасть что угодно."""
    if digests is None:
        return JobResult(503, {"error": "storage_unavailable",
                                "message": "Сервер не настроен хранить записи и разборы."})
    # Запись могла быть собрана из кусков: тогда в хранилище целых файлов её нет, но файл на диске есть.
    # Раньше этот путь срабатывал только без хранилища вовсе, а на сервере хранилище есть всегда —
    # и собранная запись отвечала «такой сессии нет».
    stored = store.find(session_id) if store is not None else None
    if stored is None:
        stored = _streamed(records_dir(), session_id)
    if stored is None:
        return JobResult(404, {"error": "session_not_found",
                                "message": "Записи с таким идентификатором нет."})
    _stamp = _audio_fingerprint(stored)
    # Режимная кнопка: здесь полный проход не нужен — человек просил одно, а не всё сразу.
    # Ветка стоит ДО проверки полного кэша: иначе готовый разбор целиком отвечал бы и на «задачи»,
    # и на «лекцию», и человек никогда не увидел бы результат своей кнопки.
    if mode is not None:
        return _analyze_mode(mode, session_id, stored, _stamp, digests,
                             provider_factory, call_llm, members_only)
    _cached = digests.load(session_id)
    if _cached is not None and _same_audio(_cached, _stamp):
        # Запись та же, разбор готов: ждать и платить нечего.
        return JobResult(200, plain_markup(dict(_cached, cached=True,
                                                 message="Эта запись уже разобрана: показываю готовый разбор.")))
    # Метка разбора — оно длиннее заголовка без звука, поэтому «с какой минуты пришёл звук».
    _log_analyze(session_id, stored)
    # Проверяем ОДИН раз и сразу запоминаем: разбор тринадцати минут — это секунды чтения,
    # а повторный прогон на каждое открытие записи уже уронил процесс по памяти на приёмке.
    # Решает звук, а не отметка: отметка только избавляет от повторного чтения того же файла,
    # но размер сверяем с самим файлом — иначе спорная пара «размер от одного, путь от другого»
    # молча получает вердикт (приёмка показала такой прогон).
    _marked = _was_silent(stored.path)
    _real_size = _disk_size(stored.path, stored.size)
    _silent_now = _real_size > _SILENT_BYTES and _mic_was_silent(stored.path)
    if _marked and not _silent_now:
        # Отметку поставило прежнее (ошибочное) правило: человеку она врёт, и разбор запирает.
        _drop_mark(stored.path)
    if _silent_now and not _marked:
        # Отметка для журнала: человек должен увидеть это в списке, а не искать причину наугад.
        _mark_silent(stored.path)
    if stored.size <= _SILENT_BYTES or _silent_now:
        # Пустая запись — это не сбой сервиса распознавания: распознавать нечего. Отвечаем как
        # о негодной записи (4xx), иначе человек ищет поломку провайдера там, где её нет.
        # Второй случай — запись долгая, а микрофон не слышал ничего: человеку об этом надо
        # сказать словами, а не «распознавание не нашло речи».
        if stored.size > _SILENT_BYTES:
            return JobResult(422, {"error": "audio_silent",
                                   "message": "В записи нет звука с микрофона: всё это время было тихо. "
                                              "Рядом с телефоном было громко? Тогда звук не доходил до телефона — "
                                              "проверьте микрофон и не выключайте экран во время записи."})
        return JobResult(422, {"error": "audio_empty",
                                "message": "Запись пустая или почти пустая — распознавать нечего. Включите микрофон и запишите разговор."})
    ready = digests.load(session_id)
    if ready is not None:
        # Повторный разбор стоит денег: уже посчитанное отдаём как есть.
        return JobResult(200, dict(ready, cached=True))
    # Распознавание речи и понимание разговора ломаются по-разному и чинятся в разных местах:
    # ключ ASR, ключ модели, лимит. Раньше оба случая давали одно сообщение «не удалось связаться
    # с моделью или сервисом распознавания», и человек не знал, какой из двух ключей проверять.
    try:
        provider = provider_factory(stored.path)
    except Exception as exc:
        # Провайдер получается с ключом и адресом — частые причины тут «ключ не принят» и «нет связи».
        return JobResult(502, dict({"error": "asr_failed", "kind": "asr", "detail": scrub(str(exc))[:300]},
                                   **explain_digest_failure(exc)))
    try:
        result = run_session(provider, [], call_llm, gate=gate, members_only=members_only,
                             audio_path=stored.path)
    except AsrFailure as exc:
        # Речь не распознали — это не «непонятый разговор», а отсутствие текста вообще.
        return JobResult(502, dict({"error": "asr_failed", "kind": "asr",
                                    "message": "Не удалось распознать речь: сервис распознавания не ответил "
                                               "или отказал. Запись сохранена — звук на месте, разбор можно повторить.",
                                    "detail": scrub(str(exc))[:300]}))
    except Exception as exc:  # разбор не должен ронять сервер и не должен сохраняться частично
        # str(exc) не годится для экрана: там бывает URL с ключом и текст из чужой библиотеки.
        # Наружу — фраза человека и вид сбоя, техническая подробность — вычищенной.
        return JobResult(502, dict({"error": "digest_failed"}, **explain_digest_failure(exc)))
    # Сохраняем и отдаём САМ разбор, а не обёртку конвейера. Раньше сюда попадал весь result
    # (с live_text, transcript, digest внутри), и /digest возвращал объект, у которого нет summary:
    # экран разбора показывал пустоту при полностью успешном разборе.
    # Разбор кладём наверх, а реплики и текст держим рядом: /transcript берёт из этого же файла
    # (без utterances скачивание расшифровки нечем наполнить), а /digest отдаёт разбор без обёртки.
    digest = result.get("digest", result)
    # Разбор кладём наверх ответа, а не под ключом digest: телефон читает разбор из верхних
    # полей ответа на /analyze. Раньше верх оставался сырым результатом конвейера, и экран
    # показывал пустую выжимку при успешном разборе (сохранённый /digest при этом был полон).
    if isinstance(digest, dict) and result is not digest:
        top = dict(result)
        top.update(digest)
        result = top
    # Готовый разбор не затираем: пока считался этот, разбор мог появиться из другого запроса,
    # и перезапись молча отняла бы у человека уже показанный результат (нашла приёмка).
    _ready = digests.load(session_id)
    if _ready is not None and _same_audio(_ready, _stamp):
        return JobResult(200, plain_markup(dict(_ready, cached=True, message="Разбор уже готов: показываю сохранённый.")))
    if isinstance(digest, dict):
        saved = dict(digest)
        if _stamp:
            saved['audio'] = _stamp
        for key in ("transcript", "utterances", "speakers"):
            if key in result:
                saved.setdefault(key, result[key])
        digests.save(session_id, saved)
    else:
        digests.save(session_id, digest)
    return JobResult(200, plain_markup(result))
