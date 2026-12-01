#!/usr/bin/env node
/**
 * upload-retry-check.mjs — проверка правила «недоехавший кусок звука не пропускается».
 *
 * Зачем: это единственный дефект этого файла, который не видно ни в логах сервера, ни на экране.
 * Телефон отправлял кусок один раз; если ответа не было, указатель уходил за кусок, на сервере
 * оставалась дыра, а запись с телефона всё равно удалялась как «всё доехало». При час�� разговора
 * на сервере оказывалось полторы минуты. Проверяется по исходникам обеих сторон, потому что
 * Flutter SDK на машине нет, а Kotlin собирается только в CI.
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, '..', '..');

export function readRepo(rel) {
  return readFileSync(join(root, rel), 'utf8');
}

/** Возвращает список нарушений (пустой массив — правило выполнено). */
export function checkSources(sources) {
  const problems = [];
  const need = (name, text, symbol, why) => {
    if (!text.includes(symbol)) problems.push({ file: name, missing: symbol, why });
  };
  const forbid = (name, text, symbol, why) => {
    if (text.includes(symbol)) problems.push({ file: name, forbidden: symbol, why });
  };

  // Экран: один повтор того же куска с тем же смещением, и проход останавливается на отказе.
  const dart = sources.dart;
  need('main.dart', dart, 'var received = await api.appendRecordingAudio(sessionId, chunk, sentFrom);',
    'кусок должен приниматься в переменную: повтор невозможен, если результат сразу проверяется');
  // Первый вызов пишет в объявленную переменную, повтор — случай в переменную через «??».
  // Нужен ровно один: два повторяют уже отправленное, ноль — оставляют молчаливую дыру.
  const repeats = (dart.match(/received = await api\.appendRecordingAudio\(sessionId, chunk, sentFrom\) \?\?/g) || []).length;
  if (repeats !== 1) {
    problems.push({ file: 'main.dart', problem: 'append_retry_count', found: repeats,
      why: 'ровно один повтор того же куска: больше — лишние повторы, меньше — молчаливая дыра' });
  }
  need('main.dart', dart, 'if (api.lastAudioProblem.isNotEmpty) {',
    'отказ сервера с причиной должен останавливать проход, а не крутить тот же кусок');
  // Причина обрыва обязана быть названа: пустая строка неотличима от «ничего не случилось».
  need('api_client.dart', sources.apiClient, 'lastAudioProblem = \'Сервер не ответил — звук пока не ушёл.\';',
    'обрыв связи должен называться причиной, а не пустым полем');

  // Служба записи (Android): тот же повтор и «нет ответа» отдельно от отказа сервера.
  const kt = sources.service;
  const ktRepeat = (kt.match(/sent = postJson\(api \+ "\/api\/v1\/sessions\/" \+ session \+ "\/audio\/append", body\)/g) || []).length;
  // Повтор есть в двух местах: текущий проход и досылка старых записей — по два вызова в каждом.
  if (ktRepeat !== 4) {
    problems.push({ file: 'RecordingService.kt', problem: 'append_calls', found: ktRepeat,
      why: 'два вызова (первый и повтор) в текущем проходе и два в досылке старых записей' });
  }
  // Потолок тела запроса: 5 минут звука в base64 — больше 12 МиБ, и старый потолок отказывал
  // браузеру на пятиминутку (на сервере оставался обрывок). Тело читается ещё и до конца.
  const mainPy = sources.main || '';
  const limit = /MAX_BODY_BYTES\s*=\s*(\d+)\s*\*\s*1024\s*\*\s*1024/.exec(mainPy);
  if (!limit || Number(limit[1]) < 100) {
    problems.push({ file: 'main.py', problem: 'body_limit', found: limit ? limit[1] : 'нет',
      why: 'потолок в 12 МиБ не пропускает пятиминутную запись одним запросом' });
  }
  if (!mainPy.includes('while left > 0:')) {
    problems.push({ file: 'main.py', problem: 'body_read_once',
      why: 'одна read(length) возвращает меньше байт, если тело придёт кусками' });
  }
  need('RecordingService.kt', kt, 'Reply(0, "")',
    'обрыв сети должен возвращаться кодом 0, а не исключением: иначе повтор невозможен');
  need('RecordingService.kt', kt, 'if (sent.code <= 0 || sent.code >= 500) {',
    'повтор допустим только когда ответа нет или сервер упал, а не на любую ошибку');
  forbid('RecordingService.kt', kt, 'val sent = postJson(api + "/api/v1/sessions/" + session + "/audio/append", body)\n            if (sent.code == 409)',
    'одиночный вызов без повтора — это и есть дефект «молча пропущенный кусок»');

  // Сервер: кусок после огромной дыры обязан попасть в файл.
  need('audio_stream.py', sources.stream, 'handle.truncate(need)',
    'дыра больше предела тишиной не заливается, но файл обязан дойти до смещения куска');
  return problems;
}

export function checkRepo() {
  return checkSources({
    dart: readRepo('apps/mobile/lib/main.dart'),
    apiClient: readRepo('apps/mobile/lib/src/api_client.dart'),
    service: readRepo('apps/mobile/android/app/src/main/kotlin/ru/vernadsky/vvoice/RecordingService.kt'),
    stream: readRepo('services/api/vvoice/audio_stream.py'),
    main: readRepo('services/api/main.py'),
  });
}

if (process.argv[1] && process.argv[1].endsWith('upload-retry-check.mjs')) {
  const problems = checkRepo();
  if (!problems.length) console.log('OK: недоехавший кусок звука повторяется, а не пропускается');
  else for (const p of problems) console.log('FAIL ' + JSON.stringify(p));
  process.exit(problems.length ? 1 : 0);
}
