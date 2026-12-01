import 'api_client.dart';
import 'http_transport.dart';
import 'server_settings.dart';

/// Конфигурация приложения: адрес сервера и способ получить клиент API.
///
/// Одно место, где решается «куда стучимся». Экраны получают готовый ApiClient и не знают,
/// откуда взялся транспорт: тест подставит заглушку, продакшен — настоящий http.
class AppConfig {
  AppConfig({
    required this.serverUrl,
    this.deviceToken = '',
    HttpTransport? transport,
    this.trustSelfSigned = false,
  }) : _transport = transport ??
            RealHttpTransport(
              baseUrl: ServerSettings.normalize(serverUrl),
              trustSelfSigned: trustSelfSigned,
            );

  /// Адрес по умолчанию: прод-сервер проекта. Меняется на экране настроек.
  static const String defaultServer = '';

  final String serverUrl;
  /// Токен устройства из настроек: сервер без него не пустит, если он не открыт.
  final String deviceToken;

  /// Человек разрешил принимать самоподписанный сертификат этого сервера.
  /// Хранится в настройках и по умолчанию выключен: доверие должно быть решением, а не удобством.
  final bool trustSelfSigned;
  final HttpTransport _transport;

  ApiClient get api => ApiClient(
      transport: _transport,
      baseUrl: ServerSettings.normalize(serverUrl),
      deviceToken: deviceToken,
    );

  /// Проверка адреса: экран настроек показывает причину вместо «сервер недоступен».
  String? get addressProblem => ServerSettings.problem(serverUrl);
}
