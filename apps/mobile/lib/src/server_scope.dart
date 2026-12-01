import 'package:flutter/material.dart';

import 'first_run_screen.dart';
import 'theme.dart';

import 'app_config.dart';
import 'server_settings.dart';
import 'server_store.dart';

/// Адрес сервера, который действует прямо сейчас.
///
/// Зачем: настройка на экране не имела смысла, пока экраны создавали клиент с адресом по умолчанию.
/// Здесь одно место правды: человек сохранил адрес — все экраны работают с ним, без перезапуска.
class ServerScope extends InheritedWidget {
  const ServerScope({
    super.key,
    required this.serverUrl,
    this.deviceToken = '',
    this.trustSelfSigned = false,
    this.storageProblem,
    required this.onChanged,
    this.onTrustChanged,
    required super.child,
  });

  /// Действующий адрес (уже нормализован).
  final String serverUrl;

  /// Токен устройства. Пустой — сервер открыт (режим разработки).
  final String deviceToken;

  /// Принимать самоподписанный сертификат этого адреса (стенд на домашнем компьютере).
  final bool trustSelfSigned;

  /// Настройки не прочитались — приложение работает на умолчаниях, и это не скрывается.
  final String? storageProblem;

  /// Смена адреса: сохраняет и перерисовывает всех, кто читает адрес.
  final Future<void> Function(String) onChanged;

  /// Смена решения о сертификате. null — менять негде (экран открыт автономно, в тестах).
  final Future<void> Function(bool)? onTrustChanged;

  static ServerScope? maybeOf(BuildContext context) => context.dependOnInheritedWidgetOfExactType<ServerScope>();

  /// Клиент API с действующим адресом. Тесты подменяют транспорт внутри AppConfig.
  AppConfig get config => AppConfig(
        serverUrl: serverUrl,
        deviceToken: deviceToken,
        trustSelfSigned: trustSelfSigned,
      );

  @override
  bool updateShouldNotify(ServerScope oldWidget) =>
      oldWidget.serverUrl != serverUrl ||
      oldWidget.deviceToken != deviceToken ||
      oldWidget.trustSelfSigned != trustSelfSigned ||
      oldWidget.storageProblem != storageProblem;
}

/// Загрузка сохранённого адреса при старте: первое, что делает приложение.
///
/// Пока адрес читается, показывается пустой экран — это доли секунды и честнее, чем
/// один такт работать с неверным адресом.
class ServerScopeLoader extends StatefulWidget {
  const ServerScopeLoader({
    super.key,
    required this.store,
    this.tokenStore,
    this.trustStore,
    required this.child,
  });

  final ServerStore store;

  /// Где лежит токен устройства. Не задан — токена нет (так работают тесты).
  final ServerStore? tokenStore;

  /// Где лежит решение о самоподписанном сертификате. Не задан — по умолчанию «не доверять».
  final ServerStore? trustStore;
  final Widget Function(BuildContext context) child;

  @override
  State<ServerScopeLoader> createState() => _ServerScopeLoaderState();
}

class _ServerScopeLoaderState extends State<ServerScopeLoader> {
  String? _url;
  String _token = '';
  bool _trust = false;

  /// Причина, по которой настройки не прочитались. Показывается на главном экране.
  String? _storageProblem;

  /// Та же связка правил, что и на экране настроек: одно место проверки адреса.
  ServerSettingsKeeper get _keeper => ServerSettingsKeeper(
        store: widget.store,
        validate: ServerSettings.problem,
        normalize: ServerSettings.normalize,
      );

  @override
  void initState() {
    super.initState();
    _load();
  }

  /// Сбой хранилища не должен превращаться в пустой экран.
  /// Первая версия читала настройки без защиты: исключение плагина оставляло _url = null,
  /// и приложение «висело» на пустом экране без единого слова о причине (Android, 01.12.2026).
  Future<void> _load() async {
    String url;
    String token = '';
    var trust = false;
    try {
      url = await _keeper.load(AppConfig.defaultServer);
      token = (await widget.tokenStore?.read()) ?? '';
      // '1' — человек разрешил принимать сертификат своего стенда; всё остальное — не разрешил.
      trust = ((await widget.trustStore?.read()) ?? '') == '1';
    } catch (e) {
      // Работаем на умолчаниях и говорим об этом вслух: молчаливое падение режима настроек
      // хуже, чем экран с честной строкой «настройки не прочитались».
      url = AppConfig.defaultServer;
      _storageProblem = e.toString();
    }
    if (mounted) {
      setState(() {
        _url = url;
        _token = token;
        _trust = trust;
      });
    }
  }

  Future<void> _change(String next) async {
    final normalized = ServerSettings.normalize(next);
    await _keeper.save(normalized);
    if (mounted) setState(() => _url = normalized);
  }

  /// Решение о сертификате меняется на лету: перезапуск приложения не нужен.
  Future<void> _setTrust(bool value) async {
    await widget.trustStore?.write(value ? '1' : '0');
    if (mounted) setState(() => _trust = value);
  }

  @override
  Widget build(BuildContext context) {
    final url = _url;
    if (url == null) {
      return const ColoredBox(color: VVTheme.bg);
    }
    // Адреса ещё нет — приложение не должно молча ходить в выдуманный домен и показывать
    // «сервер не ответил». Первый шаг человека — выбрать адрес, и он делается сразу.
    if (url.isEmpty) {
      return FirstRunScreen(onSaved: (raw) => _change(raw));
    }
    return ServerScope(
      serverUrl: url,
      deviceToken: _token,
      trustSelfSigned: _trust,
      storageProblem: _storageProblem,
      onChanged: _change,
      onTrustChanged: _setTrust,
      child: widget.child(context),
    );
  }
}
