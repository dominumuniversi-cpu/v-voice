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
import nodePath from 'node:path';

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



// 2. Внутри списков проекта не бывает строк, которые не являются ссылкой на объект:
// такая строка молча выбрасывается, и группа остаётся пустой (CocoaPods падал на этом).
for (const m of text.matchAll(/children = \(([\s\S]*?)\);/g)) {
  for (const line of m[1].split('\n')) {
    const item = line.trim().replace(/,$/, '');
    if (!item) continue;
    if (!/^[0-9A-F]{24}( \/\*.*\*\/)?$/.test(item)) {
      problems.push('в списке группы ссылка не-UUID: ' + item.slice(0, 40));
    }
  }
}

// 3. Скобки должны сходиться: обрезанный файл Xcode отвергает так же жёстко.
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

// 4. Пути файлов должны указывать на существующие файлы. Группа `Configs` не имеет своего
// каталога, поэтому её пути считаются от ios/: «Debug.xcconfig» Xcode ищет в ios/, а файл
// лежит в ios/Flutter/. Именно на этом macOS-раннер падал с «Unable to open base configuration».
{
  const iosDir = nodePath.dirname(nodePath.dirname(path));
  for (const m of text.matchAll(/path = ([^;]+); sourceTree = "<group>"; \};/g)) {
    const file = m[1].trim();
    if (!/\.(xcconfig|plist|swift|m|h|storyboard|pbxproj)$/.test(file)) continue;
    const fromIos = nodePath.join(iosDir, file);
    const fromRunner = nodePath.join(iosDir, 'Runner', file);
    // Путь вида ../Flutter/... отсчитывается от каталога группы, поэтому проверяем
    // и вариант «от ios/Runner», и вариант «от ios».
    if (!fs.existsSync(fromIos) && !fs.existsSync(fromRunner)) {
      problems.push('файл из проекта не найден: ' + file);
    }
  }
}

// 4. В CI перед сборкой Swift обязателен шаг подготовки зависимостей Flutter.
// Без него Xcode падает на '#import <Flutter/Flutter.h>', и повтор не помогает:
// он идёт в том же незавершённом состоянии проекта (проверено на macOS 01.12.2026).
try {
  const flow = fs.readFileSync('.github/workflows/ci.yml', 'utf8');
  const start = flow.indexOf('\n  ios:');
  // Комментарии убираем: строка «# pod install ...» в пояснении иначе считается шагом CI.
  const iosJob = (start >= 0 ? flow.slice(start) : '')
      .split('\n')
      .filter((line) => !line.trimStart().startsWith('#'))
      .join('\n');
  if (iosJob && !/pod install/.test(iosJob)) {
    problems.push('в job ios нет шага pod install: Flutter.framework не успеет появиться');
  }
  if (iosJob && !/flutter precache --ios/.test(iosJob)) {
    problems.push('в job ios нет flutter precache --ios: зависимости iOS могут отсутствовать');
  }
} catch {
  // Workflow может отсутствовать (например, в копии без .github) — это не повод считать проект сломанным.
}

// 5. Подключение CocoaPods обязано быть достижимо из базовой конфигурации Runner.
// У проекта своя базовая конфигурация, и CocoaPods её не перезаписывает — молча.
// Правильная схема: база = Runner.xcconfig, он подключает Debug/Release.xcconfig
// (или напрямую Pods-Runner.*.xcconfig), а те — Generated.xcconfig с путями к SDK.
try {
  const iosDir = 'apps/mobile/ios/';
  const pbx = fs.readFileSync(iosDir + 'Runner.xcodeproj/project.pbxproj', 'utf8');
  const runnerCfg = fs.readFileSync(iosDir + 'Flutter/Runner.xcconfig', 'utf8');
  const baseIsRunner = /baseConfigurationReference = [0-9A-F]{24} \/\* Runner\.xcconfig \*\//.test(pbx);
  if (baseIsRunner) {
    // База — Runner.xcconfig: он обязан дотянуться до подключения подов через Debug/Release.
    const reachesPods =
      runnerCfg.includes('#include "Debug.xcconfig"') ||
      runnerCfg.includes('#include "Release.xcconfig"') ||
      runnerCfg.includes('Pods-Runner.debug.xcconfig') ||
      runnerCfg.includes('Pods-Runner.release.xcconfig');
    if (!reachesPods) {
      problems.push('Runner.xcconfig — база цели, но не подключает Debug/Release с CocoaPods: модуль Flutter не найдётся');
    }
  } else {
    // База — сразу Debug/Release: тогда подключение подов должно быть в них.
    for (const cfg of ['Debug', 'Release']) {
      const body = fs.readFileSync(iosDir + 'Flutter/' + cfg + '.xcconfig', 'utf8');
      if (!/(Flutter|Pods-Runner)[/]/.test(body)) {
        problems.push(cfg + '.xcconfig не подключает CocoaPods: модуль Flutter не найдётся');
      }
    }
  }
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

if (problems.length) {
  console.error('❌ проект Xcode сломан:');
  for (const p of problems) console.error('  ' + p);
  process.exit(1);
}
console.log('OK: проект Xcode цел — ссылок ' + referenced.size + ', объявлено ' + declared.size);
