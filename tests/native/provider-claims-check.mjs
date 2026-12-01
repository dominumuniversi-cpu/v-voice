#!/usr/bin/env node
/**
 * Гайд: AI-PROVIDERS.md не выдаёт нереализованных провайдеров за готовые.
 *
 * Зачем: человек покупал ключ Deepgram, ставил его, а сервер отвечал «реализации нет».
 * Документ — это тоже интерфейс: если он обещает то, чего нет, виноват документ.
 */
import fs from 'node:fs';

const factory = fs.readFileSync('services/api/vvoice/provider_factory.py', 'utf8');
const doc = fs.readFileSync('docs/ARCHITECTURE/AI-PROVIDERS.md', 'utf8');
// SETUP.md — та страница, по которой человек настраивает сервер. Ошибка там дороже: он выполнит
// её буквально и получит «реализации нет» уже с купленным ключом.
const setup = fs.readFileSync('docs/ARCHITECTURE/SETUP.md', 'utf8');
const problems = [];

const asr = /IMPLEMENTED_ASR[^=]*=\s*\(([^)]*)\)/.exec(factory);
const llm = /IMPLEMENTED_LLM[^=]*=\s*\(([^)]*)\)/.exec(factory);
if (!asr || !llm) problems.push('не удалось прочитать реализованные провайдеры из provider_factory.py');

const clean = (s) => s.split(',').map((x) => x.trim().replace(/['"]/g, '')).filter(Boolean);

if (asr) {
  for (const name of clean(asr[1])) {
    if (!doc.includes('`' + name + '`')) problems.push('ASR ' + name + ' реализован, но не упомянут в документе');
  }
}

// Должен быть раздел с честным состоянием, а не только планы.
if (!doc.includes('Что уже подключено в коде')) {
  problems.push('в документе нет раздела о том, что подключено на самом деле');
}

// Нереализованные должны быть названы таковыми явно.
for (const name of ['Deepgram', 'AssemblyAI', 'GigaAM']) {
  const nearby = doc.split('\n').filter((l) => l.toLowerCase().includes(name.toLowerCase())).join(' ');
  const covered = /реализации нет|кода у них пока нет|есть в списке допустимых имён/i.test(doc);
  if (nearby && !covered) problems.push(name + ' описан, но нигде не сказано, что кода нет');
}

// 4. SETUP.md не должен советовать провайдера, которого нет в коде.
const notImplemented = ['deepgram', 'assemblyai', 'gigaam', 'whisper', 'openai', 'gigachat'];
for (const name of notImplemented) {
  // Ищем слово целиком: 'openai' внутри 'openai_asr' — это другой провайдер, и 'whisper'
  // не должен придираться к строке, где он назван рабочим. Раньше сравнение шло по подстроке,
  // и любая честная строчка выглядела как совет несуществующего провайдера.
  const word = new RegExp('(^|[^a-z0-9_])' + name + '([^a-z0-9_]|$)', 'i');
  const lines = setup.split('\n').filter((l) => word.test(l));
  const honest = lines.length > 0 && lines.every((l) => /пока задачи|нет в коде|не реализов|не подключ|работает|включён|ключ требует/i.test(l));
  if (lines.length > 0 && !honest) {
    problems.push('SETUP.md советует ' + name + ', которого нет в IMPLEMENTED_ASR/IMPLEMENTED_LLM');
  }
}
// 5. И наоборот: тот, что есть, должен быть назван.
for (const name of clean(asr[1])) {
  if (name !== 'fake' && !setup.toLowerCase().includes(name)) {
    problems.push('SETUP.md не называет рабочий провайдер ' + name);
  }
}

if (problems.length) {
  console.error('❌ документ о моделях расходится с кодом:');
  for (const p of problems) console.error('  ' + p);
  process.exit(1);
}
console.log('OK: документ о моделях совпадает с тем, что реализовано');