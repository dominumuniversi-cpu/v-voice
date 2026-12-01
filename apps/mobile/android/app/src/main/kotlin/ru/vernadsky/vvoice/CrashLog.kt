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

    /// Метка начала запуска. По ней режем файл: терять надо целые запуски, а не половину строки.
    const val MARK = "=== запуск"

    /// Дописывает строку шага. Ошибки записи глотаем: журнал не должен ронять приложение.
    fun step(context: Context, what: String) {
        try {
            write(logFile(context), what, Date(), MAX_BYTES)
        } catch (_: Throwable) {
        }
    }

    /// Каталог журнала: внешний каталог приложения (виден файловому менеджеру),
    /// а если его нет — внутренний, лишь бы запись не пропала.
    fun logDir(context: Context): File = context.getExternalFilesDir(null) ?: context.filesDir

    /// Сам файл журнала. Отдельно от записи — чтобы тест мог подставить временный каталог.
    fun buildFile(dir: File): File = File(dir, FILE_NAME)

    /// Файл журнала для этого контекста.
    fun logFile(context: Context): File = buildFile(logDir(context))

    /**
     * Записывает строку в файл. Вынесено из step(), потому что здесь вся суть:
     * без теста на эту функцию нельзя утверждать, что после вылета останется хоть что-то.
     */
    fun write(file: File, what: String, at: Date, maxBytes: Long = MAX_BYTES) {
        file.parentFile?.mkdirs()
        // Файл не должен расти без предела. Режем по границе запусков: так в журнале
        // остаются целые запуски, и видно, с чего началось падение, а не обрывок строки.
        if (file.exists() && file.length() > maxBytes) {
            val kept = trimToRuns(file.readText(), (maxBytes / 2).toInt())
            file.writeText(kept)
        }
        file.appendText(stamp.format(at) + "  " + what + "\n")
    }

    /// Оставляет последние целые запуски, укладываясь в лимит. Вынесено для теста.
    fun trimToRuns(text: String, limit: Int): String {
        if (text.length <= limit) return text
        val starts = Regex("(?m)^\\d{2}:\\d{2}:\\d{2}\\.\\d{3}  " + Regex.escape(MARK)).findAll(text)
            .map { it.range.first }.toList()
        // Берём самый ранний запуск, с которого хвост ещё помещается.
        for (start in starts) {
            if (text.length - start <= limit) return text.substring(start)
        }
        return if (starts.isEmpty()) text.takeLast(limit) else text.substring(starts.last())
    }

    /// Текст журнала целиком. Пустая строка — журнала нет или он пуст.
    ///
    /// Зачем в приложении: искать файл в проводнике телефона — лишний шаг, на котором человек
    /// сдаётся. Кнопка «Показать журнал» отдаёт тот же текст прямо на экран.
    fun read(context: Context, tailBytes: Int = 16 * 1024): String {
        return try {
            val file = logFile(context)
            if (!file.exists()) return ""
            val text = file.readText()
            // Хвост, а не весь файл: интересны последние шаги перед вылетом.
            if (text.length <= tailBytes) text else "...\n" + text.takeLast(tailBytes)
        } catch (_: Throwable) {
            ""
        }
    }

    /// Отмечает начало нового запуска: так в журнале видно границу «до вылета / после».
    fun start(context: Context, version: String) {
        step(context, MARK + " " + version + " ===")
    }

    /// Путь к журналу — показываем человеку, чтобы он знал, что присылать.
    fun path(context: Context): String =
        logFile(context).absolutePath
}
