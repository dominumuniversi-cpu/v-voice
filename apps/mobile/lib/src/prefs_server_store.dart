import 'package:shared_preferences/shared_preferences.dart';

import 'device_key_store.dart';
import 'server_store.dart';

/// Хранилище адреса поверх shared_preferences: переживает перезапуск приложения.
///
/// Тонкий адаптер: правила «что сохранять» живут в ServerSettingsKeeper и проверяются тестами
/// без платформенных плагинов.
class PrefsServerStore implements ServerStore {
  PrefsServerStore({this.key = defaultKey});

  static const String defaultKey = 'server_url';

  /// Ключ в хранилище. Кроме адреса здесь живут одиночные решения человека
  /// («доверять сертификату стенда») — тот же адаптер, другой ключ.
  final String key;

  @override
  Future<String?> read() async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getString(key);
  }

  @override
  Future<void> write(String url) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(key, url);
  }
}

/// Хранилище токена устройства. Отдельный ключ, тот же принцип: тонкий адаптер.
class PrefsTokenStore implements ServerStore, DeviceKeyStore {
  static const String key = 'device_token';

  @override
  Future<String?> read() async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getString(key);
  }

  @override
  Future<void> write(String token) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(key, token);
  }
}
