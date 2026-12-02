package ru.vernadsky.vvoice

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import androidx.annotation.NonNull
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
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
        installCrashHandler();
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

    /// Пишет стек необработанного исключения в журнал до того, как процесс упадёт.
    ///
    /// Зачем: без этого вылет оставлял только «приложение закрылось» — ни места, ни причины,
    /// и ни человек на телефоне, ни я на компьютере не могли сказать, что случилось.
    @Suppress("PrivatePropertyName")
    private fun installCrashHandler() {
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, error ->
            try {
                CrashLog.step(
                    applicationContext,
                    "ПАДЕНИЕ в потоке " + thread.name + ": " + error.javaClass.name + ": " + error.message,
                )
                // Верхние 12 строк стека: хватает, чтобы увидеть, кто первым сломался.
                error.stackTrace.take(12).forEach { frame ->
                    CrashLog.step(applicationContext, "  " + frame.toString())
                }
            } catch (ignored: Throwable) {
                // Журнал может быть недоступен (нет места, нет прав) — падение всё равно
                // должно произойти штатно, иначе появится цикл.
            }
            previous?.uncaughtException(thread, error)
        }
    }

    override fun configureFlutterEngine(@NonNull flutterEngine: FlutterEngine) {
        CrashLog.step(applicationContext, "configureFlutterEngine")
        super.configureFlutterEngine(flutterEngine)
        CrashLog.step(applicationContext, "плагины Flutter подключены")
        RecordingChannel(this, flutterEngine.dartExecutor.binaryMessenger)
        RecordingChannel.attach(applicationContext, flutterEngine.dartExecutor.binaryMessenger)
        CrashLog.step(applicationContext, "канал записи зарегистрирован")
        // Запрос не здесь: в configureFlutterEngine активность ещё не видима, и Android 13+
        // может молча отбросить запрос. Просим в onResume (см. askPermissions).
        CrashLog.step(applicationContext, "канал записи готов, разрешения спросим в onResume")
    }

    override fun onResume() {
        super.onResume()
        CrashLog.step(applicationContext, "MainActivity.onResume")
        askPermissions()
    }

    /// Просит микрофон и уведомления, когда экран уже виден.
    ///
    /// Почему не в configureFlutterEngine: там активность ещё не показана, и часть прошивок
    /// отбрасывает запрос молча. Человек нажимает «Слушаю» — а разрешения нет, и непонятно почему.
    /// Запрос повторяется при возвращении в приложение: отказ не должен закрывать дорогу навсегда.
    /// Разрешения, спрошенные в этом запуске. Android 13+ после отказа может не показывать
    /// диалог вовсе — вызов повторялся бы при каждом onResume и выглядел как «окно появляется снова».
    private val askedThisRun = HashSet<String>()

    private fun askPermissions() {
        val missing = ArrayList<String>()
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) missing.add(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        ) missing.add(Manifest.permission.POST_NOTIFICATIONS)
        missing.removeAll(askedThisRun)
        if (missing.isEmpty()) return
        askedThisRun.addAll(missing)
        CrashLog.step(applicationContext, "спрашиваем разрешения: " + missing.joinToString(","))
        ActivityCompat.requestPermissions(this, missing.toTypedArray(), REQ_PERMISSIONS)
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != REQ_PERMISSIONS) return
        // Пишем результат в журнал: без этого отказ выглядит как «микрофон не включился сам».
        for (i in permissions.indices) {
            val granted = i < grantResults.size && grantResults[i] == PackageManager.PERMISSION_GRANTED
            CrashLog.step(applicationContext, "разрешение " + permissions[i] + ": " + if (granted) "да" else "нет")
        }
    }

    companion object { private const val REQ_PERMISSIONS = 1001 }
}
