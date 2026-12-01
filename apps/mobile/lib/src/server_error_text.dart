/// Слова для сетевых сбоев, которые человек видит на экране.
///
/// Почему отдельный файл: ошибки TLS в Dart выглядят как «HandshakeException: … (handshake.cc:393)».
/// Человеку это не говорит ничего, а решение у него ровно два: принять сертификат своего стенда
/// или поставить настоящий сертификат. Поэтому причина называется словами, а не классом исключения.
class ServerErrorText {
  const ServerErrorText._();

  /// Сертификат сервера не принят телефоном.
  static const String certificate =
      'Сервер отвечает по https с самоподписанным сертификатом, и телефон ему не доверяет. '
      'Для своего стенда включите «Доверять сертификату сервера» в настройках приложения; '
      'для сервера в интернете нужен настоящий сертификат.';

  /// Узнать по тексту ошибки, что это была проверка сертификата.
  ///
  /// Нужно там, где исключение приходит строкой: транспорт обязан кидать понятную ошибку,
  /// но код транспорта мог быть обойдён (свой клиент в тестах, другая реализация).
  static bool isCertificate(Object error) {
    final s = error.toString();
    return s.contains('CERTIFICATE_VERIFY_FAILED') ||
        s.contains('HandshakeException') ||
        s.contains('self signed certificate');
  }
}

/// Сетевая причина, названная словами. Ловится экраном и показывается как есть.
class TransportProblem implements Exception {
  TransportProblem(this.message);

  final String message;

  @override
  String toString() => message;
}
