package ru.vernadsky.vvoice

import java.io.File
import java.util.Date
import kotlin.test.AfterTest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/**
 * Проверка журнала шагов без телефона.
 *
 * Зачем тест: журнал — единственное, что останется после вылета приложения.
 * Если он пишет не туда, не сбрасывает на диск или не переживает перезапуск,
 * человек снова пришлёт «приложение закрылось» без подробностей.
 */
class CrashLogTest {

    private val dir = File(System.getProperty("java.io.tmpdir"), "vvoice-crashlog-test")

    @AfterTest
    fun clean() {
        dir.deleteRecursively()
    }

    @Test
    fun `строка шага дописывается и остаётся на диске`() {
        val file = CrashLog.buildFile(dir)
        CrashLog.write(file, "первый шаг", Date(0))
        CrashLog.write(file, "второй шаг", Date(1000))

        val lines = file.readLines()
        assertEquals(2, lines.size, "оба шага должны сохраниться")
        assertTrue(lines[0].endsWith("первый шаг"), "первая строка — первый шаг: ${lines[0]}")
        assertTrue(lines[1].endsWith("второй шаг"), "вторая строка — второй шаг: ${lines[1]}")
    }

    @Test
    fun `в строке есть время — по нему видно, до вылета она или после`() {
        val file = CrashLog.buildFile(dir)
        CrashLog.write(file, "шаг", Date(0))
        val line = file.readText()
        // Формат HH:mm:ss.SSS и два пробела перед текстом шага.
        assertTrue(Regex("^\\d{2}:\\d{2}:\\d{2}\\.\\d{3}  шаг\\n$").matches(line), "неожиданный формат: $line")
    }

    @Test
    fun `файл не растёт бесконечно — старая часть стирается`() {
        val file = CrashLog.buildFile(dir)
        CrashLog.write(file, "старое", Date(0), maxBytes = 10)
        CrashLog.write(file, "новое", Date(1000), maxBytes = 10)
        CrashLog.write(file, "свежее", Date(2000), maxBytes = 10)

        val text = file.readText()
        assertTrue(text.contains("свежее"), "последний шаг обязан остаться: $text")
        assertTrue(file.length() <= 120, "файл не должен расти: ${file.length()} байт")
    }

    @Test
    fun `при переполнении остаются целые запуски, а не обрывок строки`() {
        val file = CrashLog.buildFile(dir)
        for (i in 1..6) {
            CrashLog.write(file, CrashLog.MARK + " v" + i + " ===", Date(i * 1000L), maxBytes = 200)
            CrashLog.write(file, "шаг " + i, Date(i * 1000L), maxBytes = 200)
        }
        val lines = file.readLines()
        assertTrue(lines.isNotEmpty(), "журнал не должен обнулиться целиком")
        // Первый сохранённый запуск обязан быть целым: метка, а не середина.
        assertTrue(lines.first().contains(CrashLog.MARK), "файл начинается с середины запуска: ${lines.first()}")
        assertTrue(file.length() <= 400, "файл не должен расти: ${file.length()} байт")
    }

    @Test
    fun `каталог создаётся сам — иначе первый запуск потерял бы журнал`() {
        val nested = File(dir, "a/b/c")
        val file = CrashLog.buildFile(nested)
        CrashLog.write(file, "шаг", Date(0))
        assertTrue(file.exists(), "файл обязан появиться вместе с каталогами")
    }
}
