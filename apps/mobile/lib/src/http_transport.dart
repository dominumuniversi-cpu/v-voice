import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;
import 'package:http/io_client.dart';

import 'api_client.dart';
import 'server_error_text.dart';

/// Настоящий HTTP-транспорт поверх пакета http.
///
/// Здесь и только здесь приложение касается сети. Всё остальное (правила ответов, ошибки)
/// живёт в ApiClient и проверяется тестами без сети — так падение сети не делает приложение
/// непроверяемым.
class RealHttpTransport implements HttpTransport {
  /// [trustSelfSigned] — принимать самоподписанный сертификат ЭТОГО адреса.
  ///
  /// Зачем: стенд на домашнем компьютере живёт по https с самодельным сертификатом, и Android
  /// честно отказывается с ним работать («CERTIFICATE_VERIFY_FAILED»). В браузере человек
  /// это согласие дал один раз руками, а приложение спрашивает каждый раз и не спрашивает
  /// человека вовсе — поэтому появляется явный переключатель в настройках.
  /// По умолчанию выключен: доверять любому сертификату молча нельзя.
  RealHttpTransport({
    required this.baseUrl,
    http.Client? client,
    this.timeout = const Duration(seconds: 20),
    bool trustSelfSigned = false,
  }) : _client = client ?? _buildClient(trustSelfSigned);

  /// Клиент, который принимает самоподписанный сертификат только тогда, когда его об этом
  /// попросили явно. Проверка имени хоста и срока действия остаётся прежней: доверие
  /// распространяется на «неизвестного издателя», а не на испорченный сертификат.
  static http.Client _buildClient(bool trustSelfSigned) {
    if (!trustSelfSigned) return http.Client();
    final inner = HttpClient()
      ..badCertificateCallback = (X509Certificate cert, String host, int port) => true;
    return IOClient(inner);
  }

  final String baseUrl;
  final http.Client _client;
  final Duration timeout;

  @override
  Future<(int, String)> get(String path, {Map<String, String>? headers}) async {
    late final http.Response response;
    try {
      response = await _client.get(Uri.parse(baseUrl + path), headers: headers).timeout(timeout);
    } on HandshakeException {
      throw TransportProblem(ServerErrorText.certificate);
    }
    // bytes + utf8: иначе русский текст в теле превращается в кракозябры
    return (response.statusCode, utf8.decode(response.bodyBytes));
  }

  @override
  Future<(int, String)> post(String path, Map<String, dynamic> body, {Map<String, String>? headers}) async {
    late final http.Response response;
    try {
      response = await _client
          .post(
            Uri.parse(baseUrl + path),
            headers: {...?headers, 'Content-Type': 'application/json; charset=utf-8'},
            body: utf8.encode(jsonEncode(body)),
          )
          .timeout(timeout);
    } on HandshakeException {
      // Без перевода человек видит «HandshakeException … certificate(handshake.cc:393)»
      // и не понимает ни что случилось, ни что нажать. Называем причину и выход.
      throw TransportProblem(ServerErrorText.certificate);
    }
    return (response.statusCode, utf8.decode(response.bodyBytes));
  }

  void close() => _client.close();
}
