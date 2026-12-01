package ru.vernadsky.vvoice

import android.Manifest
import androidx.annotation.NonNull
import androidx.core.app.ActivityCompat
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine

/**
 * Единственная Activity: хостит Flutter и регистрирует канал записи.
 *
 * Важно для Android 12+: старт сервиса записи возможен только пока Activity видима
 * (после `onPause` — уже фон). Поэтому кнопка «Слушаю» живёт именно здесь.
 */
class MainActivity : FlutterActivity() {

    override fun onCreate(savedInstanceState: android.os.Bundle?) {
        // Пока журнал не начат, падение на старте пропадает бесследно.
        CrashLog.start(applicationContext, AppInfo.version(applicationContext))
        CrashLog.step(applicationContext, "MainActivity.onCreate")
        super.onCreate(savedInstanceState)
        CrashLog.step(applicationContext, "MainActivity.onCreate: Flutter создан")
        // Первый кадр — момент, когда Dart строит экран. Если он падает, последняя строка
        // журнала укажет на этот шаг, а не на «приложение почему-то закрылось».
        window.decorView.post {
            CrashLog.step(applicationContext, "первый кадр: экран построен")
        }
    }

    override fun configureFlutterEngine(@NonNull flutterEngine: FlutterEngine) {
        CrashLog.step(applicationContext, "configureFlutterEngine")
        super.configureFlutterEngine(flutterEngine)
        CrashLog.step(applicationContext, "плагины Flutter подключены")
        RecordingChannel(this, flutterEngine.dartExecutor.binaryMessenger)
        RecordingChannel.attach(applicationContext, flutterEngine.dartExecutor.binaryMessenger)
        CrashLog.step(applicationContext, "канал записи зарегистрирован")
        ActivityCompat.requestPermissions(
            this,
            arrayOf(Manifest.permission.RECORD_AUDIO, Manifest.permission.POST_NOTIFICATIONS),
            REQ_PERMISSIONS
        )
        CrashLog.step(applicationContext, "запрошены разрешения")
    }

    override fun onResume() {
        super.onResume()
        CrashLog.step(applicationContext, "MainActivity.onResume")
    }

    companion object { private const val REQ_PERMISSIONS = 1001 }
}
