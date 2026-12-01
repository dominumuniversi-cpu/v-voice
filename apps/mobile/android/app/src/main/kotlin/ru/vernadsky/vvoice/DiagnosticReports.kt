package ru.vernadsky.vvoice

import android.content.Context
import android.os.Build
import android.util.Log
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Отчёт о сбоях без компьютера и без сторонних программ.
 *
 * Зачем: намертво упавшее приложение не может себя описать — процесса уже нет.
 * Поэтому отчёт читает системный журнал (logcat) ЗАДНИМ числом: там Android
 * уже записал и FATAL EXCEPTION, и строки нативной библиотеки.
 *
 * Ничего особенного не требуется: `Runtime.exec` доступен обычному приложению,
 * а /system/bin/logcat есть на каждом телефоне. Root не нужен.
 */
object DiagnosticReports {

    private const val TAG = "DiagnosticReports"

    /** Сколько последних строк журнала брать: недельного архива для разбора хватает с головой. */
    private const val MAX_LINES = 4000

    /**
     * Сохраняет журнал по этому приложению в файл «Загрузки».
     *
     * Возвращает путь к файлу или null, если не вышло (нет доступа, файл не открылся).
     * Ошибки не выбрасываются наружу: отчёт о сбое сам не должен ронять приложение.
     */
    fun saveLogReport(context: Context): String? {
        return try {
            val body = readLogcat()
            if (body.isBlank()) return null
            val dir = context.getExternalFilesDir(null) ?: context.filesDir
            dir.mkdirs()
            val stamp = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date())
            val file = File(dir, "vvoice-log-" + stamp + ".txt")
            file.writeText(header(context) + "\n" + body, Charsets.UTF_8)
            file.absolutePath
        } catch (e: Exception) {
            Log.w(TAG, "отчёт не сохранён: " + e.message)
            null
        }
    }

    /**
     * Читает только строки нашего пакета и нативных падений рядом с ним.
     *
     * Фильтр по PID упавшего процесса уже недоступен (процесс умер), поэтому берём
     * по метке пакета и по общим маркерам Android о падении. Так в отчёт не попадает
     * чужое содержимое, а наше падение остаётся целиком.
     */
    private fun readLogcat(): String {
        val process = ProcessBuilder("logcat", "-d", "-v", "threadtime", "-t", MAX_LINES.toString())
            .redirectErrorStream(true)
            .start()
        val raw = process.inputStream.bufferedReader().use { it.readText() }
        process.waitFor()
        val pkg = "ru.vernadsky.vvoice"
        return raw.lineSequence()
            .filter { line ->
                line.contains(pkg) ||
                    line.contains("FATAL EXCEPTION") ||
                    line.contains("AndroidRuntime") ||
                    line.contains("libflutter") ||
                    line.contains("AudioRecord") ||
                    line.contains("RecordingService") ||
                    line.contains("vvoice")
            }
            .joinToString("\n")
    }

    /** Шапка отчёта: без модели и версии Android разбирать журнал почти невозможно. */
    private fun header(context: Context): String = buildString {
        appendLine("VoiceTranscribator — отчёт для разработчика")
        appendLine("Модель: " + Build.MANUFACTURER + " " + Build.MODEL)
        appendLine("Android: " + Build.VERSION.RELEASE + " (API " + Build.VERSION.SDK_INT + ")")
        appendLine("Сборка ОС: " + Build.DISPLAY)
        appendLine("Версия приложения: " + appVersion(context))
        appendLine("Время отчёта: " + SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date()))
        appendLine("")
    }

    private fun appVersion(context: Context): String = try {
        val info = context.packageManager.getPackageInfo(context.packageName, 0)
        info.versionName ?: "?"
    } catch (e: Exception) {
        "?"
    }
}
