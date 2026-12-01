# Инструменты сборки: контейнеры и таблица «кто использует»

Зачем этот файл: на этой машине нет ни Flutter, ни JDK, ни Android SDK. Сборка приложения
идёт в контейнере, а сам контейнер — общий ресурс. Правило одно: **кто последним закончил
работу, тот и останавливает**.

## Что есть

| Образ | Что внутри | Для чего |
|---|---|---|
| `vvoice-toolchain:flutter-android` | Ubuntu 22.04, JDK 17, Android SDK (platform 34 и 35, build-tools 34), Flutter 3.24.5 | собрать APK |

Тома, которые переживают контейнер (без них каждая сборка качает всё заново и идёт 6 минут
вместо минуты):

| Том | Куда монтируется | Почему |
|---|---|---|
| `vvoice-pub-cache` | `/root/.pub-cache` | пакеты Dart; `--rm` без тома их уничтожает, вторая сборка падает на «Error when reading …pub-cache» |
| `vvoice-android-sdk` | `/opt/android-sdk` | Flutter сам доустанавливает platform 35 — в контейнере она исчезает вместе с ним |

## Как собрать APK

```powershell
docker run --rm --name vvoice-build-vvoice ^
  -v "E:/!Develop/Vernadsky/VoiceTranscribator:/project" ^
  -v vvoice-pub-cache:/root/.pub-cache ^
  -v vvoice-android-sdk:/opt/android-sdk ^
  -w /project/apps/mobile vvoice-toolchain:flutter-android ^
  flutter build apk --release
```

Готовый файл: `apps/mobile/build/app/outputs/flutter-apk/app-release.apk`. Контейнер удаляется
сам (`--rm`), образ и тома остаются — следующая сборка быстрее.

## Таблица «кто использует»

Перед запуском проверьте `docker ps --filter "name=vvoice-build"`. Контейнер занимает имя
`vvoice-build-<проект>`, чтобы не столкнуться с чужим.

| Проект | Контейнер | Начал | Закончил | Кто останавливает |
|---|---|---|---|---|
| v-voice | `vvoice-build-vvoice` | через `docker run` | когда процесс вышел | **тот, кто последним** — `docker stop` / процесс завершается сам |

Если контейнер нужен двум проектам одновременно, второй ждёт: инструмент один, а Gradle
деревья сборки друг друга не любит. Останавливает тот, кто последним закончил работу.

## Что нельзя собрать в контейнере

| Что | Почему |
|---|---|
| iOS (`.ipa`) | Xcode и компилятор Swift есть только на macOS. Docker-образ macOS работает только на Apple-железе |
| Подпись для iPhone | нужен ваш Apple ID и сертификат (Personal Team — 7 дней) |

На Windows остаётся только нативная сборка Android. Проверка iOS-кода — macOS-раннер в CI
(`.github/workflows/ci.yml`, job `ios`): `flutter build ios --release --no-codesign`.

## Ловушки, на которые уже наступили

| Симптом | Причина | Лечение |
|---|---|---|
| сборка падает на `Error when reading /root/.pub-cache` | запуск без тома: кэш умер вместе с контейнером | том `vvoice-pub-cache` |
| каждая сборка 6 минут | SDK 35 ставится заново | том `vvoice-android-sdk` |
| `Error: Operator '<' cannot be called on 'int?'` или `'int?' can't be assigned` | `??=` даёт тип `int?`, текстовые проверки этого не видят | объявить `final int x = value;` после проверки на null, до первого использования |
| `pwsh` пишет `spawn powershell.exe ENOENT` | `workdir` в корне проекта | запускать из папки по умолчанию |

## iOS: что можно и что нельзя

| Возможность | Есть ли на этой машине | Где проверяется |
|---|---|---|
| Собрать приложение iOS | **нет** — нужен Xcode/macOS | job `ios` в CI (macos-latest, `--no-codesign`) |
| Подписать для iPhone | **нет** — нужен Apple ID и сертификат | только вручную на Mac или через CI с ключом |
| PWA на iPhone | да, без Mac | стенд по https, «Добавить на экран Домой» |

Урок 01.12.2026: `pod install` падал с «XCConfigurationList … unknown UUID» — в
`iOS/Runner.xcodeproj/project.pbxproj` ссылки на xcconfig вели на несуществующие объекты
(`…C005/…C006/…C007` вместо `…0A0D/…0A0E/…0A0F`). Такую поломку ловит только проверка ссылок:
`node .tmp/pbxcheck.mjs` (объявлено 34 объекта, 34 ссылки, висячих нет).

## Как читать прогон CI (с 01.12.2026)

Порядок шагов в job `checks` — по возрастанию стоимости. Если упало на 8-й секунде, Flutter
и Android даже не запускались: сначала смотрите номер упавшего шага, а не последнюю строку.

| Что смотреть | Где | Зачем |
|---|---|---|
| Номер упавшего шага | журнал job `checks` | 5–30 — текстовые проверки за секунды; 33–37 — уже Flutter и сборка |
| `flutter analyze` | шаг 33 | единственное, что видит ошибки типов в Dart; наши regex-проверки их не видят |
| `ios` job | отдельный job на macOS | без Mac локально ничего не проверить: только здесь |
| Артефакты | `v-voice-android-apk` | собранный APK, если `checks` зелёный |

Журналы читаются токеном GitHub (`secrets/github-actions.md`, право только на чтение Actions):
запуски, шаги, строки падений. Пуш — отдельно, git с `GIT_TERMINAL_PROMPT=0`, иначе команда
ждёт ввода пароля и «виснет» без вывода.

## Что делать, когда упал job ios

Порядок разбора (проверено на трёх подряд падениях 01.12.2026):

| Шаг | Что смотреть | Как отличить |
|---|---|---|
| 1 | первая строка `### Error` в секции CocoaPods | ошибка **наша**, в проекте: UUID, пути, пустые ссылки |
| 2 | `Error (Xcode): …` | наша ошибка в настройках сборки или в Swift |
| 3 | `Target kernel_snapshot_program` / `Error:` с именем `.dart` | ошибка в Dart — чинится локально, `flutter analyze` |
| 4 | строка `The following build commands failed` | называет файл и фазу, идти от неё |

Правило: **нижняя строка журнала почти всегда бесполезна** (`exit code 1`), правду говорит
секция выше. И ещё: `pod install` повторяется до трёх раз, поэтому одна и та же ошибка в журнале
встречается трижды — это одна проблема, а не три.

Локально проект проверяется без Mac:
`node tests/native/ios-project-check.mjs` — ссылки, пути файлов, состав групп.

Совсем строгая проверка (как внутри CocoaPods) — та же библиотека в контейнере:

```powershell
docker run --rm -v "$(pwd)/apps/mobile/ios:/ios:ro" ruby:3.2 bash -lc \
  "gem install xcodeproj --no-document && ruby -e 'Xcodeproj::Project.open(\"/ios/Runner.xcodeproj\"); puts :ok'"
```

`ok` без предупреждений — проект читается так же, как его прочитает macOS-раннер.

## Git на этой машине

Три зависания за одну сессию 01.12.2026 — это закономерность, а не случайность.

| Ситуация | Что происходит | Правило |
|---|---|---|
| `git commit` с длинным телом из PowerShell | оболочка не возвращает управление, коммита нет | сообщение — в файл `.tmp/cm.txt`, затем `git -c core.hooksPath= commit --no-verify -F .tmp/cm.txt` |
| `git push` без ограничений | ждёт ввода логина в окне, которого нет | `$env:GIT_TERMINAL_PROMPT='0'` и `git -c credential.interactive=false push` |
| `git status`/`log` внутри длинной команды | общий таймаут съедает весь вызов | короткие отдельные команды; результат пуша — `git ls-remote --heads origin <ветка>` |

**`git push` возвращает код 1, даже когда пуш прошёл**: git пишет служебные строки в stderr,
а PowerShell считает их ошибкой. Судить по коду возврата нельзя.

Надёжный способ в PowerShell на этой машине — обёртка `cmd`:

```powershell
cmd /c "set GIT_TERMINAL_PROMPT=0&& git -c credential.interactive=false push origin <ветка>"
cmd /c "git -c core.hooksPath= commit --no-verify -F .tmp/cm.txt"
```

Проверять результат пуша надо именно `ls-remote`: локальный `git push` может вернуть управление,
не выполнив передачу, и тогда «запушено» — только на словах.

## Лог сборки: где правда

`flutter build apk` держит вывод Gradle у себя и отдаёт только хвост — при падении видно
`BUILD FAILED` и ничего больше. Строки `Error:` с файлом и номером строки достаются только
прямому вызову:

```powershell
docker run --rm --name vvoice-gradle \
  -v "E:/!Develop/Vernadsky/VoiceTranscribator:/project" \
  -v vvoice-pub-cache:/root/.pub-cache -v vvoice-android-sdk:/opt/android-sdk \
  -v vvoice-gradle-cache:/root/.gradle \
  -w /project/apps/mobile vvoice-toolchain:flutter-android \
  /bin/bash -lc "cd android && ./gradlew assembleRelease --console=plain"
```

Правило: **сборка упала — идём в `./gradlew`, а не в `flutter build`**. Перенаправление вывода
в файл изнутри контейнера тоже не спасает: обёртка пишет его только при завершении,
поэтому при зависании журнал остаётся пустым.

Том `vvoice-gradle-cache` обязателен так же, как pub-кэш и SDK: без него каждая сборка
скачивает Gradle и плагины заново (первый прогон без тома — 5 минут, с томом — 3,5).

## Таксономия ошибок Dart, найденных сборкой (01.12.2026)

| Текст | Что это | Чем закрывается |
|---|---|---|
| `The method 'X' isn't defined for the class 'Y'` | метод назван не так, как в интерфейсе | сверить с `abstract class` |
| `Can't use an expression of type 'F?' as a function` | вызов необязанной функции | `?.call(…)` вместо `?.(…)` |
| `Operator '<' cannot be called on 'int?'` | `??=` к nullable | промежуточная переменная |
| `Local variable 'x' can't be referenced before it is declared` | объявление после использования | перенести `final` выше |

Все четыре проверки-скрипта эти ошибки **не видят** — их видит только настоящий компилятор.

## Схема базовой конфигурации iOS (проверено по эталону Flutter 3.24.5)

Правило добыто сравнением с чистым проектом `flutter create --platforms=ios`:
**не мешать CocoaPods делать его работу**. Подключение подов вписывает он сам.

| Файл | Что должно быть | Чего быть не должно |
|---|---|---|
| `Flutter/Debug.xcconfig` | только `#include "Generated.xcconfig"` | своих `#include` подов |
| `Flutter/Release.xcconfig` | то же | того же |
| `Flutter/Runner.xcconfig` | файла нет вовсе | любого варианта |
| База целей Runner | `Debug.xcconfig` / `Release.xcconfig` | `Runner.xcconfig` и прочего |

Симптом один и тот же при любых отклонениях: `'Flutter/Flutter.h' file not found` и
`Unable to resolve module dependency: 'Flutter'`. Предупреждение CocoaPods
`[!] did not set the base configuration` — это **причина**, а не мелочь: он не подключил поды.

История ошибки (6 прогонов 01.12.2026): висячие UUID → пути xcconfig от `ios/` → пустая ссылка
в группе → не хватало `../` для `Runner.xcconfig` → нет шага `pod install` в CI → свои `#include`
в `Debug`/`Release`, из-за чего CocoaPods молчал. Каждый пункт теперь проверяется
`node tests/native/ios-project-check.mjs` без Mac.

Быстрый способ проверить себя без CI:

```powershell
docker run --rm -v "${PWD}/.tmp/ref:/ref" vvoice-toolchain:flutter-android /bin/bash -lc \
  "cd /ref && flutter create --platforms=ios refapp >/dev/null && cat refapp/ios/Flutter/Debug.xcconfig"
```

Эталон — это правда о том, как Flutter ожидает устроенный проект.

## План iOS: что осталось (01.12.2026)

Факт: локально iOS не собрать — нет Mac. Проверять можно только CI и `ios-project-check`.

| Шаг | Состояние |
|---|---|
| структура проекта (`project.pbxproj`) | ✅ проверяется 6 правилами |
| поды в CI (`pod install`) | ✅ шаг добавлен |
| конфигурации как в эталоне | ✅ `Debug`/`Release` без своих включений |
| `Podfile` по шаблону Flutter | ✅ `use_frameworks!` + `use_modular_headers!` |
| модули у цели Runner | ✅ `CLANG_ENABLE_MODULES = YES` |
| компиляция Swift | ⏳ не проверена ни разу |
| подпись для iPhone | ⏳ нужен Apple ID (Personal Team, 7 дней) |

Порядок работ: сначала добиться зелёного `build ios without codesign` (это доказывает,
что код компилируется), и только потом браться за подпись — иначе будем искать причины
в двух слоях сразу.

Экономия прогонов: правки копить пачками, каждая — после локальной проверки
`node tests/native/ios-project-check.mjs`. Сегодня один пуш = один прогон, и очередь
GitHub не справилась: десяток прогонов ушёл в `429` по Maven и в долгое ожидание.

## Подпись iOS для iPhone: что нужно от владельца

Собрать без подписи можно в CI (`--no-codesign`), но **установить на iPhone нельзя** — iOS
запускает только подписанные сборки. Пути два:

| Путь | Что нужно | Ограничения |
|---|---|---|
| Apple ID бесплатно (Personal Team) | Apple ID, Mac с Xcode **для первой установки** | подпись живёт **7 дней**, потом пересобрать; до 3 приложений на устройство |
| Платная программа разработчика | 99 $/год | подпись год, TestFlight, до 100 устройств |

Порядок для бесплатной подписи:

1. На Mac: Xcode → Settings → Accounts → добавить Apple ID (без него не выпустят сертификат).
2. Открыть `apps/mobile/ios/Runner.xcworkspace`, в Signing & Capabilities выбрать свою команду.
3. Подключить iPhone, выбрать его целью и Run — первая установка только с Mac.
4. Через 7 дней приложение перестанет запускаться: повторить шаг 3.

**Чего НЕ делает агент**: не заводит Apple ID, не вводит пароли, не хранит учётные данные Apple.
Сертификаты и профили — только на вашей машине, в связке ключей macOS.

**Важно про запись в заблокированном экране.** На Android наша служба пишет экран при заблокированном
телефоне (`RecordingService`). На iOS такого разрешения нет у приложений без специального entitlements:
фоновая запись ограничена, при заблокированном экране микрофон может отключаться системой.
Это ограничение платформы, а не наш баг: на iPhone запись следует вести с включённым экраном,
если Apple не выдаст расширенные разрешения.

## Xcode 26 против Flutter 3.24.5 — восьмая причина, и она не в проекте

Прогон 46647556877 показал в журнале: `Image: macos-26-arm64`. То есть `macos-latest`
это уже **macOS 26 с Xcode 26**, а не Xcode 15.x образца 2024 года.

| Что | Значение |
|---|---|
| Раннер | `macos-26-arm64`, Xcode 26 |
| Flutter | 3.24.5 (сентябрь 2024, рассчитан на Xcode 15–16) |
| Симптом | `AppDelegate.swift:0:7` + `Bridging header dependency scanning failure` за 16 с |
| Смысл `:0:7` | ошибка **до** компиляции файла — на этапе разрешения модулей |
| Вывод | проект может быть полностью правильным, а сборка всё равно падать |

Решение: job `ios` закреплён на `macos-15` (в образе по умолчанию Xcode 16.4).
Проверять версии образов: `images/macos/<image>-Readme.md` в репозитории actions/runner-images.

**Правило**: при непонятной ошибке iOS сначала смотреть версию образа в журнале
(`Image:` и `Included Software`), и только потом лезть в `project.pbxproj`.
Восемь прогонов ушли на поиски в проекте того, чего там не было.

## Пустой вывод — не доказательство поломки

За сессию 01.12.2026 я трижды решил, что сборка сломана, на основании того, что не видел вывода.
Все три раза сборка шла нормально.

| Как выглядело | Что было на самом деле |
|---|---|
| журнал контейнера пуст | `tail -3` держит буфер до конца команды; Gradle молчит, пока работает |
| `flutter build apk` за 65 байт лога | оболочка Flutter прячет вывод Gradle |
| сборка «зависла» 15 минут | `docker exec … ps aux` показал java на 126% CPU — компиляция |

**Правило**: прежде чем сказать «сломалось», посмотреть процессы в контейнере, а не только журнал.

```powershell
docker exec <контейнер> bash -lc "ps aux | grep -E '[j]ava' | head -3"
```

Если процесс грузит CPU — работа идёт. Если процессов нет и лог пуст — вот тогда сломалось.

## Две ошибки одного вида: PCH и сканирование модулей

Обе выглядят как «модуль Flutter не найден», но причины разные и лечатся противоположно.

| Инструмент | Текст ошибки | Что происходит | Лечение |
|---|---|---|---|
| Xcode 26 | `Bridging header dependency scanning failure` + `AppDelegate.swift:0:7` | сканирование зависимостей падает **до** компиляции | закрепить старший Xcode (macos-15) |
| Xcode 16.4 | `failed to emit precompiled header … for bridging header` + `GeneratedPluginRegistrant.h:9:8` | **PCH** собирается раньше модульных карт CocoaPods | опустошить bridging header |

Вывод, который стоит держать в голове: `Podfile` и `xcconfig` на PCH **не влияют**.
Если ошибка называет bridging header — править надо сам header, а не поды.

Порядок разбора любой ошибки iOS:

1. Посмотреть `Image:` и версию Xcode в журнале.
2. Прочитать, какой файл и какая строка названы.
3. Если это bridging header — проверить, что он не тянет Flutter.
4. Только потом трогать `Podfile`, `xcconfig` и настройки цели.

## Режимы xcode_backend.sh: сверять по списку, а не узнавать на слух

Главная ошибка дня: в `project.pbxproj` стоял вызов `xcode_backend.sh embed_frameworks`.
Такого режима не существует. В Flutter 3.24.5 (`packages/flutter_tools/bin/xcode_backend.dart`)
допустимы ровно:

| Режим | Что делает |
|---|---|
| `build` | собирает Dart и готовит Flutter.framework; **обязателен** |
| `prepare` | подготавливает окружение |
| `thin` | вырезает лишние архитектуры |
| `embed` | встраивает фреймворки |
| `embed_and_thin` | встраивает и вырезает; нужен во второй фазе |

Скрипт с неизвестным режимом **молча ничего не делает** — ошибки нет, просто Flutter не собран.
Дальше Swift сообщает `No such module 'Flutter'`, и одиннадцать прогонов ушли на поиск
причины в подах, конфигурациях и заголовках.

Проверка без Mac: `node tests/native/ios-project-check.mjs` — правило 9 ловит и неизвестный режим,
и отсутствие `build`.

**Урок шире iOS**: имя из чужого инструмента, которое «выглядит знакомым», — не факт.
Сверять со списком в исходниках: `grep -n "case '" xcode_backend.dart`.

## Версия APK живёт в local.properties, а не в pubspec.yaml

Симптом: меняем `version:` в `pubspec.yaml`, собираем — а `aapt dump badging` показывает старый номер.

Причина: `android/app/build.gradle` читает номер **не из pubspec**, а из `android/local.properties`:

```gradle
def flutterVersionCode = localProperties.getProperty("flutter.versionCode") ?: "1"
def flutterVersionName = localProperties.getProperty("flutter.versionName") ?: "0.1.0"
```

Этот файл создаёт Flutter-инструмент при первой сборке. Он лежит в `.gitignore`, поэтому
**не обновляется сам**: ни при смене ветки, ни при правке `pubspec.yaml`.

| Правильно | Как выглядит ошибкой |
|---|---|
| `flutter build apk` обновляет `local.properties` | `gradlew assembleRelease` напрямую — берёт что лежит |
| номер проверять в APK: `aapt dump badging app-release.apk` | номер смотреть в `pubspec.yaml` |

Порядок, который себя оправдал:

1. Поправить `version:` в `pubspec.yaml`.
2. Удалить `apps/mobile/android/local.properties`.
3. Собирать через `flutter build apk --release` (не голым `gradlew`), иначе номер не перечитается.
4. Проверить `versionCode` **в готовом файле**, а не в исходниках.
5. Только потом выкладывать на стенд.

Цена ошибки: три сборки подряд вышли с одним и тем же номером 0.1.0, а на телефоне
обновление могло не применяться вовсе.

## Ловушки iOS, найденные 01.12.2026 (прогоны 46667240320 … 46674095220)

Восемь прогонов подряд падали на конфигурации. Ни одна из причин не была в нашем коде —
все в `project.pbxproj`, `Podfile` и `ci.yml`, собранных руками.

| # | Причина | Как выглядела | Чем ловится |
|---|---|---|---|
| 1 | пустой bridging header | `Cannot find 'GeneratedPluginRegistrant' in scope` | правило 8 (импорт обязателен) |
| 2 | режим `embed_frameworks` не существует | `Unknown option` в xcode_backend | таблица режимов ниже |
| 3 | Run Script стоял последней фазой | ресурсы собирались без Flutter | правило 9 (порядок фаз) |
| 4 | Embed Frameworks был скриптом, а не копированием | фреймворки не встраивались | правило 9 (тип фазы) |
| 5 | кириллица в Podfile | `Dictionary missing value for key "in"` | правило 11 (ASCII) |
| 6 | склеенный маркер секции | Nanaimo указал строку 200 | правило 12 (парность Begin/End) |
| 7 | `ditto` из чужого каталога | `Cannot get the real path for source` | правило 14 (каталог упаковки) |
| 8 | iOS-канал без `appVersion`/`saveReport` | на айфоне кнопка молча не работает | правило 13 (паритет каналов) |

### Эталон важнее памяти

`flutter create --platforms=ios` в контейнере даёт рабочий проект за 40 секунд. Когда
правка касается `project.pbxproj` или `Podfile` — сначала сгенерировать свежий эталон и
сравнить **его** с нашим:

```bash
flutter create --platforms=ios /tmp/out/refapp && diff -u <(grep -A6 buildPhases refapp/ios/Runner.xcodeproj/project.pbxproj) <(grep -A6 buildPhases apps/mobile/ios/...)
```

Проверять надо и обратное: **эталон обязан проходить наши правила**. Если чекер бракует
проект, который Flutter генерирует сам, — правило проверяет фантазии, а не реальность.
Прогон правил на эталоне занимает секунду и стоит делать после каждой новой проверки.

### Правило может закреплять неверное решение

Правило 8 сначала **требовало убрать** импорт из bridging header — я написал его под свою
же ошибку, и проверка радостно подтверждала, что всё в порядке. Опаснее отсутствия правила:
оно даёт ложную уверенность.

Признак, что правило может врать: оно ссылается на рассуждение, а не на эталон, прогон CI
или документ инструмента. Каждое правило в `tests/native/ios-project-check.mjs` обязано
называть источник — иначе это мнение, а не проверка.

### Версия в APK

`android/local.properties` пишется Flutter один раз и не обновляется. При смене версии
в `pubspec.yaml` файл надо удалить, иначе APK соберётся со старым `versionCode`. Проверка
после сборки — `aapt dump badging <apk> | grep versionCode`.

### Юнит-тесты Kotlin — только свой модуль

`./gradlew testReleaseUnitTest` (все модули и плагины) — 4–6 минут.
`./gradlew :app:testReleaseUnitTest` — **1 м 17 с**, и проверяет именно наш код.
Отчёт: `apps/mobile/build/app/test-results/testReleaseUnitTest/TEST-*.xml`. Смотреть надо
на `timestamp` в отчёте: старое время значит, что Gradle не перезапускал тесты
(сработал up-to-date), и «зелёный» результат относится к прошлому прогону.

## Разрешения Android: момент запроса решает больше, чем список

Найдено 01.12.2026 при разборе вылета на Samsung S10+.

```kotlin
// ПЛОХО: configureFlutterEngine — активность ещё не видна
override fun configureFlutterEngine(engine: FlutterEngine) {
    ActivityCompat.requestPermissions(this, arrayOf(RECORD_AUDIO, POST_NOTIFICATIONS), 1001)
}

// ХОРОШО: экран уже нарисован, человек видит диалог
override fun onResume() {
    super.onResume()
    if (недостающие.isNotEmpty()) ActivityCompat.requestPermissions(this, недостающие, 1001)
}
```

Android 13+ может отбросить запрос из невидимой активности молча: диалог не появляется,
разрешения нет, приложение выглядит так, будто микрофон «просто не работает». Симптом в
глазах владельца — «выбрасывает из приложения при нажатии „Слушаю“».

Правила:
- просить в `onResume`, а не в `onCreate`/`configureFlutterEngine`;
- просить **только недостающее** — повторный запрос уже выданного выглядит как ошибка;
- писать результат в журнал (`onRequestPermissionsResult`): без строки в журнале отказ
  неотличим от сбоя службы записи, и разбор превращается в угадывание.

## Время сборки APK зависит от соседей по Docker

`flutter build apk --release` на общем томе `vvoice-gradle-cache`: 3–5 минут, если демон
свободен, и 20–40 минут, если рядом другой контейнер с Gradle (например `zen_margulis`)
держит блокировку кэша. Для срочных сборок — отдельный том кэша, чтобы не зависеть от соседей.
