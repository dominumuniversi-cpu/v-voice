#!/usr/bin/env node
/**
 * Гайд: ни одна ссылка в проекте Xcode не висит в пустоте.
 *
 * Зачем: 01.12.2026 `pod install` падал с «attempted to initialize an object with unknown UUID».
 * project.pbxproj — обычный plist-текст, и ссылки в нём легко перепутать: сборка тогда останавливается
 * на macOS-раннере, а локально это не видно вовсе (Xcode есть только на Mac). Проверка ловит
 * именно это: каждое 24-символьное имя объекта должно быть объявлено в этом же файле.
 */
import fs from 'node:fs';

const path = 'apps/mobile/ios/Runner.xcodeproj/project.pbxproj';
const text = fs.readFileSync(path, 'utf8');
const problems = [];

// 1. Все ссылки обязаны иметь объявление. Без этого CocoaPods не читает проект вовсе.
const declared = new Set();
for (const m of text.matchAll(/^\t\t([0-9A-F]{24})[^=]*=/gm)) declared.add(m[1]);
const referenced = new Set(text.match(/\b[0-9A-F]{24}\b/g) || []);
const missing = [...referenced].filter((id) => !declared.has(id));
if (missing.length) {
  problems.push('ссылки на несуществующие объекты: ' + missing.join(', '));
}

// 2. Скобки должны сходиться: обрезанный файл Xcode отвергает так же жёстко.
let depth = 0;
for (const ch of text) {
  if (ch === '{') depth += 1;
  else if (ch === '}') depth -= 1;
  if (depth < 0) break;
}
if (depth !== 0) problems.push('скобки не сходятся — файл обрезан');

// 3. Обязательные куски целиком: без них сборка падает уже в Xcode, а не в CocoaPods.
for (const [name, marker] of [
  ['цель сборки Runner', 'PBXNativeTarget'],
  ['список конфигураций', 'XCConfigurationList'],
  ['настройки приложения', 'INFOPLIST_FILE = Runner/Info.plist;'],
]) {
  if (!text.includes(marker)) problems.push('нет обязательного раздела: ' + name);
}

if (problems.length) {
  console.error('❌ проект Xcode сломан:');
  for (const p of problems) console.error('  ' + p);
  process.exit(1);
}
console.log('OK: проект Xcode цел — ссылок ' + referenced.size + ', объявлено ' + declared.size);
