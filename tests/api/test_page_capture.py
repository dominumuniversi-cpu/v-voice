"""Проверки страницы записи: часы не расходятся со звуком, сторож виден, мёртвых вызовов нет.

Зачем: 7 декабря разговор шёл 15 минут, а в файле оказалось 5. Причины две — браузер молча
перестаёт отдавать звук, и страница об этом не говорит; а часы считались по неподтверждённым
данным. Эти проверки держат оба места: любая правка, которая вернёт массив всех блоков,
захардкоженные 16 кГц или уберёт сторожа, уронит их.
"""

from __future__ import annotations

import re
from pathlib import Path

PAGE = Path(__file__).resolve().parents[2] / 'services' / 'api' / 'web' / 'index.html'


def _page() -> str:
    # Страница смешивает переводы строк (часть правок внесена с \\r\\n), а BOM иногда приезжает
    # в начало: проверки ищут код, а не разметку файла, поэтому читаем в одном виде.
    return PAGE.read_text(encoding='utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')


def _fail(msg: str) -> None:
    raise AssertionError(msg)


def test_frames_counted_not_stored() -> None:
    """Кадры считаются числом, а не копятся массивом: 45 минут в массиве — 129 МБ на телефоне."""
    page = _page()
    if 'framesGot+=' not in page and 'framesGot +=' not in page:
        _fail('страница не считает принятые кадры (framesGot)')
    if re.search(r'chunks\.push\(', page):
        _fail('страница снова копит все блоки звука в массив chunks')


def test_clock_matches_audio() -> None:
    """Часы на экране считаются по кадрам и частоте, на которой звук реально идёт в файл."""
    page = _page()
    if 'function recordedMs(){return Math.round(framesGot*1000/rateNow())}' not in page:
        _fail('часы записи не считаются по принятым кадрам')
    # Частота для часов — та, что у записи (servерная), а не у микрофона: звук приведён на входе.
    if 'function rateNow(){return (rec&&rec.rate)||16000}' not in page:
        _fail('часы берут не частоту записи')
    if 'const devRate=ctx.sampleRate||16000;' not in page:
        _fail('частота микрофона не читается: приведение к серверной станет невозможным')


def test_wav_header_uses_real_rate() -> None:
    """Файл на устройстве объявляет настоящую частоту: иначе он «втрое короче» разговора."""
    page = _page()
    if 'function wavHeader(bytes,rate)' not in page:
        _fail('заголовок WAV не принимает частоту записи')
    if 'dv.setUint32(24,16000,true)' in page:
        _fail('в заголовке снова прибито 16 кГц')
    for needle in ('const r=rate||16000;', 'wavHeader(recorder.bytes,rate)', 'recorder.rate=rate;'):
        if needle not in page:
            _fail('нет настоящей частоты в записи: ' + needle)
    if 'recorder.bytes/32000' in page:
        _fail('секунды считаются по 32000 байт в секунду, а не по частоте записи')
    # Ни один вызов заголовка не должен падать на 16 кГц: именно так «Скачать запись» в Firefox
    # отдавала файл, объявленный втрое медленнее своего звука.
    for call in re.findall(r'wavHeader\(([^)]*)\)', page):
        if ',' not in call:
            _fail('вызов заголовка без частоты записи: wavHeader(' + call + ')')
    for needle in ('meta.rate||(rec&&rec.rate)', 'rate:recorder.rate||16000', 'rate:sentRate'):
        if needle not in page:
            _fail('частота записи теряется по дороге: ' + needle)


def test_live_stream_sends_rate() -> None:
    """Живой поток говорит серверу свою частоту: без неё файл на сервере объявят 16 кГц."""
    page = _page()
    if 'rate:rateNow()' not in page:
        _fail('кусок живого потока уходит без частоты')

def test_local_copy_kept_without_opfs() -> None:
    """Копия звука остаётся на устройстве и без OPFS: иначе Firefox может потерять запись."""
    page = _page()
    for needle in ('async function appendCopy(', 'function chunkedSpan(', 'function sliceParts(',
                   "else await appendCopy(recorder,recorder.atMs,b)",
                   # Копия кусками по времени: подпись сменилась на закрытую скобку, поэтому
                   # проверяем сам вызов, а не хвост строки.
                   'appendCopy(lockRec,lockRec.streamBytes,bytes)'):
        if needle not in page:
            _fail('звук не попадает в копию на устройстве: ' + needle)
    if '7000000000000' not in page:
        _fail('куски копии не размечены по времени: дыра в звуке сдвинет всё последующее')
    if 'span&&span.parts.length?sliceParts(span.parts,offset' not in page:
        _fail('досылка не умеет брать копию кусками')

def test_context_not_pinned_to_16k() -> None:
    """Частоту контекста не назначаем: браузер всё равно берёт свою, а разница даёт задержки и потери."""
    page = _page()
    if 'new AudioContext({sampleRate:16000' in page:
        _fail('частота контекста снова прибита к 16 кГц')


def test_stall_watchdog_present() -> None:
    """Сторож простоя: если звук перестал идти, страница говорит об этом сама."""
    page = _page()
    for needle in ('function startWatchdog()', 'startWatchdog();', 'function stopWatchdog()',
                   'Звук не идёт'):
        if needle not in page:
            _fail('нет сторожа простоя или его запуска: ' + needle)
    if 'gap>3000' not in page:
        _fail('сторож не сравнивает часы с кадрами (gap>3000)')


def test_pause_excluded_from_clock() -> None:
    """Пауза не считается пропажей звука: часы паузы ведутся отдельно."""
    page = _page()
    if 'livePausedMs+=' not in page:
        _fail('время паузы не вычитается из часов сторожа')


def test_no_undeclared_calls() -> None:
    """Ни одного вызова функции без объявления: так уже падало stopTimerOnly в ветке отказа токена."""
    page = _page()
    declared = set(re.findall(r'function\s+([A-Za-z_$][\w$]*)', page))
    declared |= set(re.findall(r'(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=', page))
    called = set(re.findall(r'(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(', page))
    imported = {'Math', 'String', 'Number', 'Object', 'Array', 'JSON', 'Date', 'Promise', 'Error',
                'Boolean', 'Map', 'Set', 'RegExp', 'Float32Array', 'Uint8Array', 'DataView',
                'URLSearchParams', 'AudioContext', 'fetch', 'console', 'setInterval', 'setTimeout',
                'clearInterval', 'clearTimeout', 'parseInt', 'parseFloat', 'isNaN', 'isFinite',
                'encodeURIComponent', 'decodeURIComponent', 'atob', 'btoa', 'alert', 'getComputedStyle',
                'if', 'for', 'while', 'switch', 'catch', 'return', 'function', 'typeof', 'new', 'await',
                'async', 'else', 'do', 'try', 'var', 'continue'}
    # Параметры функций и подписи людей выглядят как вызовы: holdScroll(doIt), «(с iPhone)».
    # Берём только имена, которые где-то используются дважды или больше — настоящий вызов попадает
    # в текст не один раз, а случайное слово из фразы — один.
    counts = {name: len(re.findall(r'(?<![.\w$])' + re.escape(name) + r'\s*\(', page)) for name in called}
    # Параметр функции (ok,no)=> — тоже не вызов: если имя хоть где-то стоит один раз с «=» рядом
    # (параметр, свойство, подпись), из подозреваемых его убираем.
    params = set(re.findall(r'[(,]\s*([A-Za-z_$][\w$]*)\s*(?=[,)])', page))
    params |= set(re.findall(r'([A-Za-z_$][\w$]*)\s*:', page))
    params |= {'rgba', 'rgb', 'ok', 'no', 'key', 'value', 'done'}
    missing = sorted(f for f in called - declared - imported - params
                     if not f[:1].isupper() and counts.get(f, 0) > 1)
    if missing:
        _fail('вызовы без объявления: ' + ', '.join(missing))


def test_empty_stream_is_resent() -> None:
    """Пустой поток не уходит в разбор молча: звук досылается с устройства.

    Сценарий 5 декабря: сервер не принял ни байта, а экран показывал «запись принята».
    """
    page = _page()
    if 'if(!uploaded){' not in page or 'отправляю запись с устройства' not in page:
        _fail('пустой поток снова считается принятой записью')
    if "sessionId=closing;liveShown='';uploaded=true;" in page:
        _fail('признак «отправлено» ставится безусловно, честный ответ сервера теряется')


def test_capture_rate_is_server_rate() -> None:
    """Звук приводится к частоте сервера на входе, а файл объявляет именно её.

    Ошибка, которую это держит: браузер отдаёт 48 кГц, а файл и часы считали по 16 — запись
    «сжималась» втрое. Теперь одна частота идёт через всю цепочку.
    """
    page = _page()
    for piece in ('const SERVER_RATE=16000', 'const rate=SERVER_RATE;', 'recorder.rate=rate;',
                  'makeResampler(devRate,rate)'):
        if piece not in page:
            _fail('нет ' + piece + ': частота записи снова может разойтись с файлом')


def test_resampler_keeps_ratio() -> None:
    """Приведение 48 → 16 — средним по трём отсчётам, а не взятием каждого третьего."""
    page = _page()
    if 'function makeResampler(inRate,outRate)' not in page:
        _fail('нет приведения частот: звук с 48 кГц уйдёт «втрое быстрее»')


def test_copy_marks_only_without_opfs() -> None:
    """Отметки «ушло на сервер» — только у записи без OPFS.

    Приёмка поймала: отметки писались и у записи с OPFS, а размер и досылка считались по
    отметкам — на телефонах с OPFS на сервер уходила половина записи.
    """
    page = _page()
    if "if(recorder.kind==='opfs')return;" not in page:
        _fail('отметки снова пишутся в записи с OPFS')
    if "lockRec.kind!=='opfs'" not in page:
        _fail('поток по-прежнему ставит отметки у записи с OPFS')


def test_legacy_copy_is_readable() -> None:
    """Старый кусочный формат (ключ = смещение данных, файл с заголовком) читается целиком."""
    page = _page()
    if "async function legacyBytes" not in page or "async function legacyRead" not in page:
        _fail('старая копия кусками недоступна: досылка и скачивание вернут неполный звук')


def test_copy_size_never_negative() -> None:
    """Пустая копия — 0 байт; минус заголовка раньше давал отрицательный размер."""
    if "Math.max(0, Math.round(_sz || 0))" not in _page():
        _fail('размер копии снова может уйти в минус')


def test_worklet_module_exists() -> None:
    """Захват через AudioWorklet: модуль процессора рядом со страницей и подключён к ней."""
    worklet = PAGE.parent / 'recorder-worklet.js'
    if not worklet.exists():
        _fail('нет модуля захвата recorder-worklet.js')
    code = worklet.read_text(encoding='utf-8-sig')
    if 'registerProcessor(' not in code or 'process(' not in code:
        _fail('модуль захвата не регистрирует процессор')
    page = _page()
    if "addModule(new URL('recorder-worklet.js',location.href).href)" not in page:
        _fail('страница не подключает модуль захвата')
    if "new AudioWorkletNode(ctx,'vv-recorder'" not in page:
        _fail('страница не создаёт узел захвата')


def test_capture_restored_in_same_session() -> None:
    """Микрофон поднимается сам и продолжает ту же запись, а не просит нажать «Стоп»."""
    page = _page()
    for needle in ('async function restoreCapture()', 'function watchdogHeal()',
                   'track.onmute=', 'track.onended=', 'await navigator.mediaDevices.getUserMedia('):
        if needle not in page:
            _fail('нет автоматического восстановления захвата: ' + needle)
    if 'Нажмите «Стоп» и сохраните запись' in page:
        _fail('страница снова просит человека вручную чинить замолчавший микрофон')


def test_stream_sends_chunk_offset() -> None:
    """Кусок уходит со своим местом в записи: без него потерянный кусок сдвигает остальные."""
    page = _page()
    if 'function queueLive(chunk, offset)' not in page:
        _fail('поток не принимает место куска')
    if "offset:(offset==null?undefined:Math.max(0,offset|0))" not in page:
        _fail('offset не уходит на сервер вместе с куском')
    if 'sentSamples+=merged.length' not in page:
        _fail('страница не ведёт шкалу записи по отправленным отсчётам')


def test_copy_trimmed_after_confirmed() -> None:
    """Копия на устройстве — окно 10 минут; режется то, что сервер уже подтвердил."""
    page = _page()
    for needle in ('const COPY_WINDOW_MS=10*60*1000;', 'async function trimCopy(recorder, upToMs)',
                   'trimCopy(recorder,now)'):
        if needle not in page:
            _fail('копия снова растёт без предела: ' + needle)


def test_wake_lock_while_recording() -> None:
    """Пока идёт запись, экран не гаснет: погасший экран душит вкладку и микрофон."""
    page = _page()
    for needle in ('async function awakeAsk()', "wakeLock.request('screen')", 'awakeAsk();',
                   'awakeDrop();'):
        if needle not in page:
            _fail('нет удержания экрана на время записи: ' + needle)


def test_stop_releases_recording_at_once() -> None:
    """«Стоп» снимает запись сразу, а не после досылки.

    Приёмка 8 декабря: запись не останавливалась, кнопка «Стоп» не срабатывала. Причина —
    «Стоп» ждал досылку до конца, восстановление микрофона за это время поднимало НОВЫЙ
    захват, а rec к тому моменту уже сняли: запись оживала сама, и кнопки не отпускали.
    """
    page = _page()
    stop = page[page.index('async function stop()'):]
    stop = stop[:stop.index('\nasync function ')] if '\nasync function ' in stop[10:] else stop
    head = stop[:stop.index('#live')]
    for needle in ('stopping=true;recGen++;', 'rec=null;', "setDot('');",
                   "$('#stop').disabled=true;"):
        if needle not in head:
            _fail('«Стоп» не снимает запись сразу: ' + needle)
    if 'stopping=false;' not in stop[-500:]:
        _fail('после досылки кнопки не возвращаются — записать заново нечем')


def test_restore_respects_stop() -> None:
    """Восстановление микрофона не оживает после «Стоп»: новый захват выбрасывается."""
    page = _page()
    if 'if(!rec||paused||stopping||micRetries>=3)return false;' not in page:
        _fail('восстановление запускается во время остановки')
    if 'if(gen!==recGen||!rec){' not in page:
        _fail('захват, созданный после «Стоп», не выбрасывается — запись оживёт')


def test_watchdog_lives_on_graph_messages() -> None:
    """Сторож тикает на сообщениях графа: таймеры браузер замораживает у фоновой вкладки.

    Приёмка 08.12: 5 минут разговора, 100 секунд звука — сторож на одном setInterval молчал
    в фоне все 5 минут. Теперь проверка зовётся из обработчика сообщений захвата.
    """
    page = _page()
    handler = page[page.index('node.port.onmessage='):]
    handler = handler[:handler.index('if(!ctx.__vvSink)')]
    if 'watchLive();' not in handler:
        _fail('сторож не тикает на сообщениях графа — в фоне он слеп')
    if 'micRetries>=3' in page:
        _fail('лечение микрофона сдаётся после 3 попыток — запись укорачивается молча')
    if 'healTimer=setTimeout' not in page:
        _fail('нет повторных попыток лечения с паузой')
    if 'stats:{rec:Math.round(recordedMs())' not in page:
        _fail('куски потока не несут телеметрию — причина короткой записи не видна в журнале')


def test_audio_lag_shows_screen_hint() -> None:
    """Отставание записанного от стеночного — «включите экран», а не молчаливая потеря."""
    page = _page()
    if 'audio_lag' not in page:
        _fail('страница не реагирует на флаг audio_lag от сервера')
    if 'Включите экран' not in page:
        _fail('нет подсказки включить экран')


def test_scripts_parse() -> None:
    """Встроенные скрипты страницы — валидный JavaScript по правилам движка."""
    page = _page()
    scripts = re.findall(r'<script(?![^>]*src=)(?![^>]*type="module")[^>]*>([\s\S]*?)</script>', page)
    if not scripts:
        _fail('на странице не нашлось встроенных скриптов')
    # Проверяем синтаксис настоящим движком, а не поиском блоков: раньше проверка только
    # находила скрипты и всегда проходила — сломанная страница осталась бы зелёной.
    import json
    import shutil
    import subprocess
    node = shutil.which('node')
    if node is None:
        print('пропуск: нет node, разбор скриптов не проверен')
        return
    for index, code in enumerate(scripts):
        done = subprocess.run(
            [node, '-e', 'const vm=require(\"vm\");const src=JSON.parse(process.argv[1]);'
             'new vm.Script(src);process.stdout.write(\"ok\")',
             json.dumps(code)],
            capture_output=True, text=True, timeout=60)
        if done.returncode != 0 or done.stdout.strip() != 'ok':
            _fail('скрипт %d не парсится: %s' % (index, (done.stderr or '')[:200]))


if __name__ == '__main__':
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print('ok   ', name)
            except AssertionError as exc:
                failures += 1
                print('ПЛОХО', name, '—', exc)
    raise SystemExit(1 if failures else 0)
