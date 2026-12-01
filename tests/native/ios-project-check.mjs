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

// 5. Базовая конфигурация — как в эталонном проекте Flutter 3.24.5:
// цели Debug/Release указывают на Flutter/Debug.xcconfig и Flutter/Release.xcconfig,
// а подключение подов в них вписывает сам CocoaPods при pod install.
// Если подсунуть ему свои #include, он решает, что конфигурация чужая, и молчит
// о подключении — Xcode падает на 'Flutter/Flutter.h' (проверено на macOS 01.12.2026).
try {
  const iosDir = 'apps/mobile/ios/';
  const pbx = fs.readFileSync(iosDir + 'Runner.xcodeproj/project.pbxproj', 'utf8');
  const bases = [...pbx.matchAll(/baseConfigurationReference = [0-9A-F]{24} \/\* (\w+\.xcconfig) \*\//g)].map((m) => m[1]);
  const wrong = bases.filter((name) => name !== 'Debug.xcconfig' && name !== 'Release.xcconfig');
  if (wrong.length) {
    problems.push('базовая конфигурация не Debug/Release, а ' + [...new Set(wrong)].join(', ') +
        ': CocoaPods не впишет подключение подов');
  }
  for (const cfg of ['Debug', 'Release']) {
    const body = fs.readFileSync(iosDir + 'Flutter/' + cfg + '.xcconfig', 'utf8');
    const lines = body.split('\n').map((l) => l.trim()).filter((l) => l && !l.startsWith('//'));
    const extra = lines.filter((l) => !l.includes('Generated.xcconfig'));
    if (extra.length) {
      problems.push(cfg + '.xcconfig содержит свои включения (' + extra[0].slice(0, 40) +
          '): CocoaPods считает конфигурацию чужой и не подключает поды');
    }
  }
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

// 6. Модули обязаны быть включены у цели Runner.
// Без CLANG_ENABLE_MODULES Clang не разрешает модульные зависимости, и сборка падает
// на 'Unable to resolve module dependency: Flutter' при верной конфигурации CocoaPods.
// Эталон flutter create --platforms=ios это значение ставит; проверено на macOS 01.12.2026.
try {
  const pbx = fs.readFileSync('apps/mobile/ios/Runner.xcodeproj/project.pbxproj', 'utf8');
  const runnerBlocks = [...pbx.matchAll(/buildSettings = \{([\s\S]*?)\n\t\t\t\};/g)]
      .map((m) => m[1])
      .filter((body) => body.includes('INFOPLIST_FILE = Runner/Info.plist;'));
  if (runnerBlocks.length === 0) {
    problems.push('не нашёл настройки цели Runner: INFOPLIST_FILE = Runner/Info.plist');
  }
  for (const body of runnerBlocks) {
    if (!body.includes('CLANG_ENABLE_MODULES = YES;')) {
      problems.push('у цели Runner нет CLANG_ENABLE_MODULES = YES: модуль Flutter не разрешится');
    }
  }
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

// 7. Podfile обязан совпадать по сути с официальным шаблоном Flutter.
// use_frameworks! и use_modular_headers! вместе дают модульные карты: без второй
// Clang не разрешает модуль Flutter и сборка падает на 'Flutter/Flutter.h'.
// Первые две строки шаблон содержит, третьей нет; проверка ловит обе ошибки.
try {
  if (!fs.existsSync('apps/mobile/ios/Podfile')) {
    problems.push('нет apps/mobile/ios/Podfile: без него flutter build ios не соберёт проект');
  }
  const podfile = fs.readFileSync('apps/mobile/ios/Podfile', 'utf8');
  const code = podfile.split('\n').filter((l) => !l.trim().startsWith('#')).join('\n');
  if (!code.includes('use_frameworks!')) {
    problems.push('Podfile без use_frameworks!: это строка официального шаблона Flutter');
  }
  if (!code.includes('use_modular_headers!')) {
    problems.push('Podfile без use_modular_headers!: модуль Flutter не разрешится');
  }
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

// 8. Bridging header обязан подключать GeneratedPluginRegistrant.h.
// AppDelegate.swift зовёт GeneratedPluginRegistrant.register(with: self) — это Objective-C
// класс, и Swift видит его только через bridging header. Раньше правило требовало обратного
// (убрать импорт, чтобы обойти PCH) — и сборка падала с "Cannot find 'GeneratedPluginRegistrant'
// in scope" (прогон 46671856107). Эталон Flutter держит импорт: оставить как в шаблоне.
try {
  const header = fs.readFileSync('apps/mobile/ios/Runner/Runner-Bridging-Header.h', 'utf8');
  const code = header.split('\n').filter((l) => !l.trim().startsWith('//')).join('\n');
  if (!code.includes('#import "GeneratedPluginRegistrant.h"')) {
    problems.push('bridging header не подключает GeneratedPluginRegistrant.h: Swift не увидит класс');
  }
  // Заголовок должен быть ASCII: CocoaPods и Nanaimo на кириллице спотыкаются.
  const bad = [...header].filter((ch) => ch.charCodeAt(0) > 127);
  if (bad.length > 0) problems.push('bridging header содержит не-ASCII символы (' + bad.length + ')');
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

// 9. Фазы сборки вызывают только существующие режимы xcode_backend.sh.
// В Flutter 3.24.5 (packages/flutter_tools/bin/xcode_backend.dart) допустимы:
// build, prepare, thin, embed, embed_and_thin. Режима embed_frameworks НЕТ,
// а без 'build' Dart не собирается и Swift падает на "No such module 'Flutter'".
try {
  const pbx = fs.readFileSync('apps/mobile/ios/Runner.xcodeproj/project.pbxproj', 'utf8');
  const modes = [...pbx.matchAll(/xcode_backend\.sh\\" ([a-z_]+)/g)].map((m) => m[1]);
  const known = ['build', 'prepare', 'thin', 'embed', 'embed_and_thin'];
  for (const mode of modes) {
    if (!known.includes(mode)) {
      problems.push('фаза сборки вызывает xcode_backend.sh с несуществующим режимом: ' + mode);
    }
  }
  if (!modes.includes('build')) {
    problems.push('в проекте нет фазы xcode_backend.sh build: Flutter.framework не подготовится');
  }
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

// 10. Порядок фаз у цели Runner как в эталоне flutter create: скрипт сборки Flutter
// идёт ПЕРВЫМ, иначе Swift компилируется раньше, чем появится Flutter.framework
// ("No such module 'Flutter'"). Embed Frameworks — фаза копирования, не скрипт.
try {
  const pbx = fs.readFileSync('apps/mobile/ios/Runner.xcodeproj/project.pbxproj', 'utf8');
  // Порядок в файле: isa = PBXNativeTarget; … buildConfigurationList … buildPhases = ( … ); … name = Runner;
  const m = pbx.match(/\/\* Runner \*\/ = \{\s*isa = PBXNativeTarget;[\s\S]*?buildPhases = \(([\s\S]*?)\);/);
  if (m) {
    const names = [...m[1].matchAll(/\/\* (.+?) \*\//g)].map((x) => x[1]);
    if (names[0] !== 'Run Script') {
      problems.push('первая фаза цели Runner — ' + names[0] + ', а должно быть Run Script');
    }
    if (!names.includes('Embed Frameworks') || !names.includes('Thin Binary')) {
      problems.push('у цели Runner нет Embed Frameworks или Thin Binary');
    }
  } else {
    problems.push('не нашёл фазы сборки цели Runner');
  }
  const embed = pbx.match(/([0-9A-F]{24}) \/\* Embed Frameworks \*\/ = \{\s*isa = (\w+);/);
  if (embed && embed[2] !== 'PBXCopyFilesBuildPhase') {
    problems.push('Embed Frameworks объявлена как ' + embed[2] + ', а должна быть PBXCopyFilesBuildPhase');
  }
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

// 11. Podfile обязан быть ASCII-only.
// CocoaPods 1.17 на macOS 15 падает на кириллице в комментариях:
// "[!] Dictionary missing value for key \"in\", expected '=' and found \"P\"".
// Ловушка стоит одного прогона CI на каждый такой комментарий (проверено 01.12.2026).
try {
  const podfile = fs.readFileSync('apps/mobile/ios/Podfile', 'utf8');
  const bad = [...podfile].filter((ch) => ch.charCodeAt(0) > 127);
  if (bad.length > 0) {
    problems.push('Podfile содержит не-ASCII символы (' + bad.length + '): CocoaPods не разберёт файл');
  }
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

// 12. Секции проекта сходятся парами Begin/End и в правильном порядке.
// Однажды маркер "/* End PBXShellScriptBuildPhase section */" склеился с текстом
// следующего маркера, и CocoaPods упал с непонятным "Dictionary missing value for key \"in\"" —
// файл перестал быть разбираемым plist, а lenient-проверки этого не заметили.
try {
  const pbx = fs.readFileSync('apps/mobile/ios/Runner.xcodeproj/project.pbxproj', 'utf8');
  const begins = [...pbx.matchAll(/\/\* Begin (PBX\w+) section \*\//g)].map((m) => m[1]);
  const ends = [...pbx.matchAll(/\/\* End (PBX\w+) section \*\//g)].map((m) => m[1]);
  if (begins.join(',') !== ends.join(',')) {
    problems.push('секции проекта не сходятся: begin [' + begins.join(',') + '] против end [' + ends.join(',') + ']');
  }
  // Маркер не должен содержать ничего после "*/" — признак склейки двух строк.
  for (const line of pbx.split('\n')) {
    if (/\/\* (Begin|End) PBX\w+ section \*\/.+/.test(line)) {
      problems.push('мусор после маркера секции: ' + line.trim().slice(0, 80));
      break;
    }
  }
} catch {
  // Урезанная копия без ios/ — не повод считать проект сломанным.
}

// 13. Паритет записи: методы записи Dart обязаны существовать и в Android, и в iOS.
// Иначе кнопка на одной платформе молча ничего не делает. Батарея, догон и сессии — нет:
// это свойства Android-службы, на iOS их не бывает, и Dart это переживает.
try {
  const dart = fs.readFileSync('apps/mobile/lib/src/method_channel_bridge.dart', 'utf8');
  const android = fs.readFileSync('apps/mobile/android/app/src/main/kotlin/ru/vernadsky/vvoice/RecordingChannel.kt', 'utf8');
  const ios = fs.readFileSync('apps/mobile/ios/Runner/RecordingChannel.swift', 'utf8');
  const RECORDING = ['start', 'stop', 'pause', 'resume', 'appVersion', 'saveReport'];
  for (const name of RECORDING) {
    if (!dart.includes("'" + name + "'")) {
      problems.push('метод ' + name + ' не вызывается из Dart, но объявлен обязательным');
      continue;
    }
    if (!android.includes('"' + name + '"')) problems.push('метод ' + name + ' есть в Dart, но не в Android-канале');
    if (!ios.includes('case "' + name + '"')) problems.push('метод ' + name + ' есть в Dart, но не в iOS-канале');
  }
} catch {
  // Урезанная копия без одной из платформ — не повод считать проект сломанным.
}

// 14. Упаковка ios-архива: ditto запускается из каталога, где реально лежит Runner.app.
// Однажды рабочий каталог был build/ios, а .app собирается в build/ios/iphoneos —
// "ditto: Cannot get the real path for source 'Runner.app'" (прогон 46674095220) убил
// задание уже ПОСЛЕ успешной сборки.
try {
  const ci = fs.readFileSync('.github/workflows/ci.yml', 'utf8');
  if (ci.includes('ditto ')) {
    const pack = ci.slice(ci.indexOf('- name: pack ios build'), ci.indexOf('- name: upload ios build'));
    if (!pack.includes('working-directory: apps/mobile/build/ios/iphoneos')) {
      problems.push('шаг упаковки ios: рабочий каталог должен быть build/ios/iphoneos, иначе ditto не найдёт Runner.app');
    }
  }
} catch {
  // Нет CI-файла — не повод считать проект сломанным.
}

if (problems.length) {
  console.error('❌ проект Xcode сломан:');
  for (const p of problems) console.error('  ' + p);
  process.exit(1);
}
console.log('OK: проект Xcode цел — ссылок ' + referenced.size + ', объявлено ' + declared.size);
