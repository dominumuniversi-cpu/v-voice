package ru.vernadsky.vvoice

import android.content.Context
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Журнал шагов приложения на случай, когда оно падает до любого нажатия.
 *
 * Зачем: системный журнал читается только у живого приложения. Если вылет происходит
 * на старте, кнопку «Сохранить отчёт» нажать некому — и причина пропадает. Здесь каждая
 * строка сбрасывается на диск сразу, поэтому после вылета файл остаётся и его можно
 * прислать разработчику.
 *
 * Файл: <внешний каталог приложения>/vvoice-steps.txt — рядом с записями, виден
 * любому файловому менеджеру и не требует root.
 */
object CrashLog {

    private const val FILE_NAME = "vvoice-steps.txt"
    private const val MAX_BYTES = 512 * 1024L

    private val stamp = SimpleDateFormat("HH:mm:ss.SSS", Locale.US)

    /// Дописывает строку шага. Ошибки записи глотаем: журнал не должен ронять приложение.
    fun step(context: Context, what: String) {
        try {
            val file = File(context.getExternalFilesDir(null) ?: context.filesDir, FILE_NAME)
            // Файл не должен расти без предела: старая часть уже не нужна.
            if (file.length() > MAX_BYTES) file.writeText("")
            val line = stamp.format(Date()) + "  " + what + "\n"
            file.appendText(line)
        } catch (_: Throwable) {
        }
    }

    /// Отмечает начало нового запуска: так в журнале видно границу «до вылета / после».
    fun start(context: Context, version: String) {
        step(context, "=== запуск " + version + " ===")
    }

    /// Путь к журналу — показываем человеку, чтобы он знал, что присылать.
    fun path(context: Context): String =
        File(context.getExternalFilesDir(null) ?: context.filesDir, FILE_NAME).absolutePath
}
