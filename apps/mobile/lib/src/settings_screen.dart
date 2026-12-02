import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'api_client.dart';
import 'consent_model.dart';
import 'consent_store.dart';
import 'providers_model.dart';
import 'recording_controller.dart';
import 'server_settings.dart';
import 'device_key_store.dart';
import 'server_store.dart';
import 'server_scope.dart';
import 'theme.dart';

/// Экран «Подключение моделей» (FR-24..FR-26).
///
/// Решения интерфейса:
///  - пресеты сверху: человеку проще выбрать намерение («точно / дёшево / приватно»),
///    чем разбираться, чем Speechmatics отличается от Deepgram;
///  - у каждого провайдера короткая честная подпись: где данные, что с качеством, нужен ли ключ;
///  - «Проверить» сначала прогоняет простые правила на телефоне (пустой ключ, пробел, обрезок)
///    и только потом идёт в сеть — так человек получает ответ мгновенно, без ожидания.
class SettingsScreen extends StatefulWidget {
  const SettingsScreen({super.key, this.recorder, this.api, this.initialServerUrl = '', this.store, this.consentStore, this.deviceKeyStore, this.initialDeviceKey = '', this.initialTrustSelfSigned = false, this.trustStore});

  /// Начальное состояние переключателя доверия сертификату (в тестах — из памяти).
  final bool initialTrustSelfSigned;

  /// Контроллер записи: через него нативные части доступны (в том числе отчёт о сбое).
  /// Отдельный параметр, потому что ApiClient — про сеть, а отчёт — про телефон.
  final RecordingController? recorder;

  /// Где хранится доверие сертификату. null — живёт до закрытия экрана (в тестах).
  final ServerStore? trustStore;

  /// Хранилище адреса. Если null — адрес живёт только до закрытия экрана.
  final ServerStore? store;

  /// Клиент сервера. Если null — проверка ключа недоступна (экран работает автономно).
  final ApiClient? api;
  final String initialServerUrl;

  /// Хранилище согласия. null — отзыв не сохранится между запусками (экран в тестах).
  final ConsentStore? consentStore;

  /// Хранилище ключа устройства. null — ключ живёт только до закрытия экрана.
  final DeviceKeyStore? deviceKeyStore;

  /// Ключ, уже сохранённый ранее: показываем, что замок настроен.
  final String initialDeviceKey;

  @override
  State<SettingsScreen> createState() => _SettingsScreenState();
}

class Pair {
  const Pair(this.verdict, this.message);
  final String verdict;
  final String message;
}

class _SettingsScreenState extends State<SettingsScreen> {

  /// Версия, известная из Dart-кода при сборке. Показывается ВСЕГДА: раньше строка
  /// появлялась только если ответил натив, и при молчании платформы человек не видел версии.
  static const String appBuildVersion = '0.4.7 (29)';

  /// Уточнение от платформы (номер сборки и дата). Пусто — платформа не ответила.
  String appVersionText = appBuildVersion;

  /// Что показать после попытки сохранить отчёт о сбое.
  String? reportNote;
  bool reportOk = false;
  String selectedKind = 'asr';
  String? activePreset;
  final Map<String, TextEditingController> keys = {};
  final Map<String, Pair> results = {};
  /// Внешний веб-сервер: доступен из любой сети, адрес не зависит от домашней сети.
  static const String externalVoiceServer = 'https://188.226.71.169/voice/';

  /// Стенд в домашней сети: быстрый, но только из локальной сети.
  static const String localVoiceServer = 'https://192.168.8.49/voice/';

  late TextEditingController server = TextEditingController(text: widget.initialServerUrl);
  /// Ключ устройства: сервер с замком без него отвечает 401.
  late final TextEditingController deviceKey = TextEditingController(text: widget.initialDeviceKey);
  bool busy = false;
  String? serverProblem;
  String? savedNote;
  String? deviceKeyProblemText;
  late bool deviceKeySaved = widget.initialDeviceKey.trim().isNotEmpty;

  /// Доверие самоподписанному сертификату: выключено, пока человек не включил сам.
  late bool trustSelfSigned = widget.initialTrustSelfSigned;

  /// Keeper: одно правило на чтение и запись адреса — то же, что проверено тестами.
  ServerSettingsKeeper? get _keeper => widget.store == null
      ? null
      : ServerSettingsKeeper(
          store: widget.store!,
          validate: ServerSettings.problem,
          normalize: ServerSettings.normalize,
        );

  @override
  void initState() {
    _loadAppVersion();
    super.initState();
    final keeper = _keeper;
    if (keeper != null) {
      keeper.load(widget.initialServerUrl).then((url) {
        if (!mounted) return;
        setState(() => server.text = url);
      });
    }
    // Загрузка моделей сюда НЕ ставится: _client читает ServerScope (InheritedWidget),
    // а обращаться к нему из initState нельзя — Flutter просто выбрасывает исключение.
    // Место для этого — didChangeDependencies, который вызывается сразу после initState.
  }

  /// Первый вход и любая смена адреса сервера: здесь уже можно читать ServerScope.
  bool _modelsRequested = false;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (_modelsRequested) return;
    _modelsRequested = true;
    _loadServerModels();
  }

  @override
  void dispose() {
    for (final c in keys.values) {
      c.dispose();
    }
    server.dispose();
    deviceKey.dispose();
    super.dispose();
  }

  /// Сохранение адреса: сначала проверяем на опечатки, потом принимаем.
  /// Подставляет готовый адрес в поле и сразу сохраняет: лишний шаг «нажмите Сохранить»
  /// после явного выбора сервера только сбивает.
  void _useServer(String url, String label) {
    server.text = url;
    savedNote = 'Выбран сервер: ' + label + '. Адрес сохранён.';
    _saveServer();
  }

  Future<void> _saveServer() async {
    final keeper = _keeper;
    final problem = keeper == null
        ? ServerSettings.problem(server.text)
        : await keeper.save(server.text);
    if (!mounted) return;
    setState(() {
      serverProblem = problem;
      final note = problem == null ? ServerSettings.insecureNote(server.text) : null;
      savedNote = problem == null ? (note ?? 'Адрес сохранён.') : null;
      if (problem == null) {
        // Нормализуем и показываем то, что реально уйдёт в запросы
        server.text = ServerSettings.normalize(server.text);
      }
    });
    // Сохранение действует сразу: без этого адрес менялся бы только после перезапуска.
    if (problem == null) {
      await ServerScope.maybeOf(context)?.onChanged(server.text.trim());
    }
    await _saveDeviceKey();
  }

  /// Сохранение ключа устройства. Пустой ключ — законное «замка нет».

  /// Спрашивает у платформы версию сборки. Ошибку не показываем: без версии
  /// экран работает, а шум в интерфейсе из-за подписи не нужен.
  Future<void> _loadAppVersion() async {
    final version = await widget.recorder?.appVersion();
    if (!mounted || version == null) return;
    setState(() { appVersionText = appBuildVersion + ' / платформа: ' + version; });
  }

  /// Показывает журнал шагов текстом в отдельном окне.
  ///
  /// Зачем окно, а не файл: человеку нужно прислать текст, а не искать путь.
  /// Копирование — кнопкой, чтобы не выделять мышью на телефоне.
  Future<void> _showSteps() async {
    final steps = await widget.recorder?.readSteps();
    if (!mounted) return;
    final text = (steps == null || steps.trim().isEmpty)
        ? 'Журнал пуст: приложение не успело записать ни одного шага.'
        : steps;
    await showDialog<void>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Журнал шагов'),
        content: SingleChildScrollView(
          child: SelectableText(text, style: const TextStyle(fontSize: 12)),
        ),
        actions: [
          TextButton(
            onPressed: () {
              Clipboard.setData(ClipboardData(text: text));
              Navigator.of(ctx).pop();
            },
            child: const Text('Скопировать'),
          ),
          TextButton(onPressed: () => Navigator.of(ctx).pop(), child: const Text('Закрыть')),
        ],
      ),
    );
  }

  /// Сохраняет журнал сбоев в файл и показывает, куда он лёг.
  ///
  /// Ошибку не глотаем: если отчёт не сохранился, человек должен знать,
  /// что файла не будет, а не искать его наугад.
  /// Открывает системный экран ограничений и подсказывает, если диалог не дали.
  Future<void> _allowBackgroundWork() async {
    final recorder = widget.recorder;
    if (recorder == null) return;
    final opened = await recorder.openBatterySettings();
    if (!mounted) return;
    final text = switch (opened) {
      'не_требуется' => 'Уже разрешено: телефон не мешает записи.',
      'диалог' => 'Подтвердите разрешение в окне телефона.',
      'список' => 'Найдите это приложение в списке и разрешите работу в фоне.',
      _ => 'Прошивка не дала открыть настройки. Найдите приложение в настройках телефона.',
    };
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(text)));
  }

  Future<void> _saveReport() async {
    final path = await widget.recorder?.saveReport();
    if (!mounted) return;
    setState(() {
      reportOk = path != null;
      reportNote = path != null
          ? 'Отчёт сохранён: ' + path + '\nОтправьте этот файл разработчику.'
          : 'Отчёт не сохранился: телефон не дал доступ к журналу.';
    });
  }

  Future<void> _saveDeviceKey() async {
    final problem = deviceKeyProblem(deviceKey.text);
    if (problem != null) {
      if (mounted) setState(() => deviceKeyProblemText = problem);
      return;
    }
    final store = widget.deviceKeyStore;
    if (store != null) await store.write(deviceKey.text.trim());
    if (!mounted) return;
    setState(() {
      deviceKeyProblemText = null;
      deviceKeySaved = deviceKey.text.trim().isNotEmpty;
      deviceKey.text = deviceKey.text.trim();
    });
  }

  TextEditingController _keyFor(String id) => keys.putIfAbsent(id, () => TextEditingController());

  /// Клиент действующего адреса: если человек поменял адрес, проверка уйдёт на новый,
  /// а не на тот, что был при открытии экрана.
  ApiClient? get _client => ServerScope.maybeOf(context)?.config.api ?? widget.api;

  /// Состояние моделей на сервере: загружается при открытии экрана.
  /// Показывается словами, а не флагами: человеку нужно понять «работает или нет», а не разбирать JSON.
  Map<String, dynamic>? _serverModels;
  bool _modelsLoading = true;

  Future<void> _loadServerModels() async {
    // Любая ошибка сети — это «состояние неизвестно», а не падение экрана: настройки должны
    // открываться и без сервера, иначе человек останется без возможности исправить адрес.
    Map<String, dynamic>? health;
    try {
      health = await _client?.fetchHealth();
    } catch (_) {
      health = null;
    }
    if (!mounted) return;
    setState(() {
      _serverModels = health;
      _modelsLoading = false;
    });
  }

  /// Что на сервере настроено: без этого человек не знает, подключены ли модели вообще,
  /// и будет искать поле для ключа, которого на телефоне больше нет.
  Widget _serverStatusCard() {
    if (_modelsLoading) {
      return const Text('Проверяю, что подключено на сервере…',
          style: TextStyle(color: VVTheme.inkMuted));
    }
    final models = _serverModels;
    if (models == null) {
      return const Text('Сервер не ответил — подключение моделей неизвестно.',
          style: TextStyle(color: VVTheme.inkMuted));
    }
    final asr = models['asr'] is Map ? Map<String, dynamic>.from(models['asr'] as Map) : null;
    final llm = models['llm'] is Map ? Map<String, dynamic>.from(models['llm'] as Map) : null;
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: VVTheme.surface,
        borderRadius: BorderRadius.circular(12),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(_modelLine('Распознавание речи', asr)),
          const SizedBox(height: 4),
          Text(_modelLine('Понимание разговора', llm)),
          const SizedBox(height: 8),
          const Text('Ключи задаются на сервере и на телефон не попадают.',
              style: TextStyle(fontSize: 12, color: VVTheme.inkMuted)),
        ],
      ),
    );
  }

  /// Подпись про одну модель: что подключено и готово ли. Без ключей и их фрагментов.
  String _modelLine(String title, Map<String, dynamic>? part) {
    if (part == null) return title + ': сервер не ответил';
    final provider = (part['provider'] ?? '').toString();
    final ready = part['ready'] == true;
    final configured = part['configured'] == true;
    final implemented = part['implemented'] != false;
    if (provider.isEmpty) return title + ': не подключена';
    // Три разные правды — три разные фразы. «Ключ не указан» при нереализованном провайдере
    // отправляет человека искать ошибку у себя, хотя её там нет.
    if (!implemented) return title + ': ' + provider + ' — в этой версии ещё не подключена';
    if (!configured) return title + ': ' + provider + ' — ключ не указан';
    if (!ready) return title + ': ' + provider + ' — ключ не принят';
    // Сервер честно сообщает, что живой запрос к провайдеру не делался (key_checked: false).
    // Писать «готово» в этом случае — значит обещать то, чего не проверяли: ключ может быть опечаткой.
    final checked = part['key_checked'] == true;
    if (checked) return title + ': ' + provider + ' — ключ проверен и работает';
    return title + ': ' + provider + ' — настроено; ключ проверится первой записью';
  }

  Future<void> _probe(ProviderInfo info) async {
    final key = _keyFor(info.id).text;
    final local = KeyCheck.problem(info.id, key);
    if (local != null) {
      setState(() => results[info.id] = Pair('rejected', local));
      return;
    }
    final client = _client;
    if (client == null) {
      setState(() => results[info.id] = const Pair('unknown', 'Сначала укажите адрес сервера выше.'));
      return;
    }
    setState(() => busy = true);
    try {
      final (verdict, message) = await client.probe(info.id, key);
      setState(() => results[info.id] = Pair(verdict, message));
    } catch (e) {
      // Сеть — это «неизвестно», а не «ключ плохой». Пометив rejected, мы отправляли человека
      // менять рабочий ключ из-за упавшего интернета.
      setState(() => results[info.id] = Pair('unknown', 'Не удалось проверить: ' + e.toString()));
    } finally {
      setState(() => busy = false);
    }
  }

  /// Сохранение решения о сертификате: сразу в хранилище и сразу в действующую область,
  /// иначе человек включил переключатель, а запросы ещё идут со старым доверием.
  Future<void> _setTrust(bool value) async {
    setState(() => trustSelfSigned = value);
    await widget.trustStore?.write(value ? '1' : '0');
    // ?.call, а не ?.(…): у необязанной функции вызов через точку не компилируется.
    await ServerScope.maybeOf(context)?.onTrustChanged?.call(value);
  }

  @override
  Widget build(BuildContext context) {
    final list = kProviders.where((p) => p.kind == selectedKind).toList();
    return Scaffold(
      backgroundColor: VVTheme.bg,
      appBar: AppBar(backgroundColor: VVTheme.surface, title: const Text('Подключение моделей')),
      body: ListView(
        padding: const EdgeInsets.all(20),
        children: [
          const Text('Сервер', style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600)),
          const SizedBox(height: 6),
          // Готовые адреса: человек не должен знать, где живёт сервер, и вписывать IP руками.
          // Своего адреса нет — поле ниже остаётся для ручного ввода.
          Wrap(
            spacing: 8,
            runSpacing: 8,
            children: [
              OutlinedButton(
                onPressed: () { _useServer(externalVoiceServer, 'Внешний веб-сервер'); },
                child: const Text('Внешний веб-сервер'),
              ),
              OutlinedButton(
                onPressed: () { _useServer(localVoiceServer, 'Стенд в локальной сети'); },
                child: const Text('Стенд в сети'),
              ),
            ],
          ),
          const SizedBox(height: 8),
          _serverStatusCard(),
          const SizedBox(height: 20),
          Row(
            children: [
              Expanded(
                child: TextField(
                  controller: server,
                  keyboardType: TextInputType.url,
                  decoration: InputDecoration(
                    hintText: 'https://…',
                    isDense: true,
                    errorText: serverProblem,
                  ),
                ),
              ),
              const SizedBox(width: 8),
              OutlinedButton(onPressed: () { _saveServer(); }, child: const Text('Сохранить')),
            ],
          ),
          if (savedNote != null)
            Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Text(savedNote!, style: const TextStyle(color: VVTheme.ok, fontSize: 12)),
            ),
          const SizedBox(height: 12),
          // Сертификат стенда. Без этого переключателя телефон честно отказывался говорить
          // с https на самодельном сертификате, а человек видел «HandshakeException» и не знал,
          // что нажать. Оба положения описывают последствие словами, а не терминами.
          SwitchListTile(
            contentPadding: EdgeInsets.zero,
            value: trustSelfSigned,
            onChanged: (v) { _setTrust(v); },
            title: const Text('Доверять сертификату сервера'),
            subtitle: Text(trustSelfSigned
                ? 'Включено: телефон примет самоподписанный сертификат этого адреса. Для стенда на своём компьютере это обычно и нужно.'
                : 'Выключено: телефон требует настоящий сертификат. Для стенда на своём компьютере включите это, иначе запись не отправится.'),
          ),
          const SizedBox(height: 12),
          // Ключ устройства. Без него сервер с замком отвечает 401, и человек видел лишь
          // «не удалось подключиться» — ввести ключ было негде.
          Row(
            children: [
              Expanded(
                child: TextField(
                  controller: deviceKey,
                  obscureText: true,
                  decoration: InputDecoration(
                    labelText: 'Ключ устройства (если сервер с замком)',
                    hintText: 'можно оставить пустым',
                    isDense: true,
                    errorText: deviceKeyProblemText,
                  ),
                ),
              ),
              const SizedBox(width: 8),
              OutlinedButton(onPressed: () { _saveDeviceKey(); }, child: const Text('Сохранить')),
            ],
          ),
          if (deviceKeySaved)
            const Padding(
              padding: EdgeInsets.only(top: 6),
              child: Text('Ключ сохранён.', style: TextStyle(color: VVTheme.ok, fontSize: 12)),
            ),
          const SizedBox(height: 24),
          // Версия на виду: по ней человек понимает, что на телефоне именно новая сборка,
          // а не старая из памяти. Без этого «скачал новую» неотличимо от «скачал ту же».
          SelectableText(
            'Версия приложения: ' + appVersionText,
            style: const TextStyle(fontSize: 12, color: VVTheme.inkMuted),
          ),
          const SizedBox(height: 12),
          // Отчёт о сбое: без компьютера и без adb. Нужен, когда приложение падает
          // так, что не успевает сказать причину само.
          const Text('Если что-то падает', style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600)),
          const SizedBox(height: 6),
          Wrap(
            spacing: 8,
            runSpacing: 8,
            children: [
              OutlinedButton(
                onPressed: () { _saveReport(); },
                child: const Text('Сохранить отчёт для разработчика'),
              ),
              // Журнал текстом: не надо искать файл в проводнике — открывается прямо здесь.
              OutlinedButton(
                onPressed: () { _showSteps(); },
                child: const Text('Показать журнал шагов'),
              ),
              // Снять ограничение фоновой работы: раньше это предлагалось диалогом перед
              // записью — и мешало записи. Здесь его нажимают осознанно и только когда нужно.
              OutlinedButton(
                onPressed: () { _allowBackgroundWork(); },
                child: const Text('Разрешить фоновую работу'),
              ),
            ],
          ),
          if (reportNote != null)
            Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Text(reportNote!, style: TextStyle(color: reportOk ? VVTheme.ok : VVTheme.warn, fontSize: 12)),
            ),
          const SizedBox(height: 24),
          const Text('Что разбирать', style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600)),
          const SizedBox(height: 6),
          // Человек сам решает, чьи слова становятся задачами. По умолчанию — все голоса:
          // на командной встрече иначе коллегам не досталось бы ни одной задачи, и это было бы молча.
          SwitchListTile(
            contentPadding: EdgeInsets.zero,
            value: widget.api?.membersOnly ?? false,
            onChanged: (v) {
              final api = widget.api;
              if (api == null) return;
              setState(() => api.membersOnly = v);
            },
            title: const Text('Разбирать только участников'),
            subtitle: const Text('Чужие голоса останутся в расшифровке, но задач из них не будет.'),
          ),
          const Text('Готовые наборы настроек', style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600)),
          const SizedBox(height: 10),
          Wrap(
            spacing: 8,
            children: kPresets.entries.map((e) {
              final active = activePreset == e.key;
              return ChoiceChip(
                label: Text(e.value['title']!),
                selected: active,
                onSelected: (_) => setState(() => activePreset = e.key),
              );
            }).toList(),
          ),
          if (activePreset != null)
            Padding(
              padding: const EdgeInsets.only(top: 8),
              child: Text(kPresets[activePreset]!['hint']!, style: const TextStyle(color: VVTheme.inkMuted, fontSize: 13)),
            ),
          const SizedBox(height: 24),
          SegmentedButton<String>(
            segments: const [
              ButtonSegment(value: 'asr', label: Text('Распознавание')),
              ButtonSegment(value: 'llm', label: Text('Разбор')),
            ],
            selected: {selectedKind},
            onSelectionChanged: (s) => setState(() => selectedKind = s.first),
          ),
          const SizedBox(height: 16),
          ...list.map(_providerCard),
          const SizedBox(height: 28),
          const Text('Согласие', style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600)),
          const SizedBox(height: 6),
          const Text(
            'Запись возможна только после вашего согласия. Отзыв не стирает расшифровки на сервере, '
            'но новая запись не начнётся, пока вы снова не согласитесь.',
            style: TextStyle(color: VVTheme.inkMuted, fontSize: 13, height: 1.4),
          ),
          const SizedBox(height: 8),
          OutlinedButton(
            onPressed: () => _revokeConsent(context),
            child: const Text('Отозвать согласие'),
          ),
        ],
      ),
    );
  }

  /// Отзыв согласия: запись перестаёт начинаться, пока человек не согласится снова.
  Future<void> _revokeConsent(BuildContext context) async {
    final store = widget.consentStore;
    // Принятой версии нет — значит согласия нет. Пустая версия заодно просит согласие заново,
    // даже если текст когда-нибудь сменится.
    if (store != null) await store.save(ConsentModel(version: '', terms: const []));
    if (!context.mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      const SnackBar(content: Text('Согласие отозвано: новая запись попросит его заново.')),
    );
  }

  Widget _providerCard(ProviderInfo info) {
    final pair = results[info.id];
    return Container(
      margin: const EdgeInsets.only(bottom: 12),
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(color: VVTheme.surface, borderRadius: BorderRadius.circular(14)),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(info.title, style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w600)),
          const SizedBox(height: 4),
          Text(info.note, style: const TextStyle(color: VVTheme.inkMuted, fontSize: 13, height: 1.4)),
          if (info.needsKey) ...[
            const SizedBox(height: 10),
            TextField(
              controller: _keyFor(info.id),
              obscureText: true,
              decoration: const InputDecoration(hintText: 'Ключ доступа', isDense: true),
            ),
            const SizedBox(height: 4),
            // Человек проверяет ключ и должен понимать, что дальше: иначе он думает,
            // что приложение запомнит ключ, и удивляется, почему запись молчит.
            const Text(
              'На телефоне не хранится: «Проверить» отправляет ключ на сервер и ничего не запоминает.',
              style: TextStyle(color: VVTheme.inkMuted, fontSize: 12, height: 1.3),
            ),
            const SizedBox(height: 8),
            Row(
              children: [
                OutlinedButton(
                  onPressed: busy ? null : () => _probe(info),
                  child: const Text('Проверить'),
                ),
                const SizedBox(width: 12),
                if (pair != null)
                  Expanded(
                    child: Text(
                      pair.message,
                      style: TextStyle(
                        fontSize: 12,
                        color: pair.verdict == 'working' ? VVTheme.ok : VVTheme.warn,
                      ),
                    ),
                  ),
              ],
            ),
          ] else
            const Padding(
              padding: EdgeInsets.only(top: 8),
              child: Text('Ключ не нужен: работает на вашем оборудовании.', style: TextStyle(color: VVTheme.ok, fontSize: 13)),
            ),
        ],
      ),
    );
  }
}
