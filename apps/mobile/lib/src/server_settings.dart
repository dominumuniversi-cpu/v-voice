/// Адрес сервера: то, что человек вводит один раз в настройках.
///
/// Почему с проверкой: без неё появляется «сервер недоступен» на любой опечатке, и человек
/// не понимает, что виноват не интернет, а забытая буква или лишний слэш в конце.
class ServerSettings {
  ServerSettings({required this.baseUrl, this.deviceToken = ''});

  final String baseUrl;

  /// Токен устройства: сервер пускает только своих. Пустой — сервер открыт (режим разработки).
  final String deviceToken;

  /// Готовые адреса. Выдуманного домена здесь нет намеренно: предлагать адрес, который
  /// никогда не ответит, хуже, чем не предлагать ничего.
  static const List<String> presets = [
    // Единственный рабочий адрес: доступен из любой сети. Внутренние убраны —
    // они работают только дома и снаружи дают «сервер недоступен».
    'https://188.226.71.169/voice/',
  ];

  /// Возвращает причину, если адрес не годится, или null, если всё в порядке.
  static String? problem(String raw) {
    final text = raw.trim();
    if (text.isEmpty) return 'Адрес сервера не заполнен.';
    // Схема не обязательна: человек пишет «188.226.71.169:443», и это не ошибка. Дополняет normalize().
    // Отказ здесь заставлял бы знать про http и https — а знать это ему незачем.
    // Проверяем тот адрес, который реально уйдёт в запросы: «v-voice.ru» без схемы — не ошибка.
    final uri = Uri.tryParse(normalize(text));
    if (uri == null || uri.host.isEmpty) return 'Похоже, в адресе ошибка: не удалось разобрать домен.';
    if (uri.hasQuery || uri.hasFragment) return 'Уберите знак «?» и «#» из адреса сервера.';
    if (!_looksLikeHost(uri.host)) return 'Похоже, в адресе ошибка: не удалось разобрать домен.';
    // Завершающий слэш — не ошибка: normalize() его уберёт. Отказывать здесь значит
    // требовать от человека ручной правки того, что машина правит сама.
    return null;
  }

  /// Похоже ли это на адрес сервера: имя с точкой, localhost или IP.
  /// Проверка узкая: она отсекает случайные слова, но не мешает ни домену, ни адресу
  /// в локальной сети, который человек набирает руками.
  static bool _looksLikeHost(String host) {
    if (host.isEmpty || host.contains(' ')) return false;
    if (host == 'localhost') return true;
    final isIp = host.split('.').every((p) => p.isNotEmpty && int.tryParse(p) != null);
    if (isIp) return true;
    // Адрес в локальной сети или домен: части из латиницы, цифр и дефиса, минимум две.
    final parts = host.split('.');
    if (parts.length < 2) return false;
    for (final part in parts) {
      if (part.isEmpty) return false;
      for (final rune in part.runes) {
        final c = String.fromCharCode(rune);
        final ok = (rune >= 48 && rune <= 57) || (rune >= 97 && rune <= 122) || (rune >= 65 && rune <= 90) || c == '-';
        if (!ok) return false;
      }
    }
    // Последняя часть — не число: «1.2.3.4» уже прошло как IP, а «site.123» — не домен.
    return int.tryParse(parts.last) == null;
  }
  /// Не ошибка, а предупреждение: по HTTP разговор идёт открытым текстом, и всё сказанное
  /// в кафе или офисе может читать посторонний. Запрещать не надо — на своей машине http://localhost
  /// законен и удобен. Но и молчать нельзя: человек иначе не узнает, чем платит за простоту.
  static String? insecureNote(String raw) {
    final uri = Uri.tryParse(raw.trim());
    if (uri == null || uri.scheme != 'http') return null;
    final local = uri.host == 'localhost' || uri.host == '127.0.0.1' || uri.host == '10.0.2.2';
    if (local) return null;
    return 'Адрес без шифрования: звук и расшифровка идут открытым текстом. Для своего компьютера это нормально, для общего Wi-Fi — нет.';
  }

  /// Нормализованный адрес без завершающего слэша — для склейки с путями API.
  static String normalize(String raw) {
    var text = raw.trim();
    // Без схемы считаем https: разговор не должен идти открытым текстом. Человек увидит адрес
    // на экране и поправит на http://, если его сервер живёт по-старому.
    if (text.isNotEmpty && !text.startsWith('http://') && !text.startsWith('https://')) {
      text = 'https://' + text;
    }
    while (text.endsWith('/')) {
      text = text.substring(0, text.length - 1);
    }
    return text;
  }
}
