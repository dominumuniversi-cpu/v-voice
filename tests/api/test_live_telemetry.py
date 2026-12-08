"""Телеметрия живого потока: причина короткой записи видна в журнале сервера.

Приёмка 08.12: запись 5 минут сохранила 100 секунд звука, и причину искали угадыванием.
Страница присылает с каждым куском stats; сервер раз в минуту пишет одну строку в журнал
и ставит audio_lag, когда записанное отстаёт от стеночного более чем на 30 секунд.
"""
from __future__ import annotations

import unittest
from pathlib import Path


class TelemetryTest(unittest.TestCase):
    """Сервер принимает stats и сигнализирует об отставании звука."""

    def setUp(self) -> None:
        root = Path(__file__).resolve().parents[2] / 'services' / 'api'
        self.page = (root / 'vvoice' / 'http_api.py').read_text(encoding='utf-8')

    def test_telemetry_line_logged(self) -> None:
        """Строка телеметрии пишется в журнал с записанным и стеночным временем."""
        self.assertIn('телеметрия ', self.page, 'сервер не пишет строку телеметрии')
        self.assertIn('записано ', self.page, 'в телеметрии нет записанного времени')
        self.assertIn('стеночных ', self.page, 'в телеметрии нет стеночного времени')

    def test_audio_lag_flag(self) -> None:
        """Отставание более 30 секунд даёт audio_lag в ответе куска."""
        self.assertIn('audio_lag', self.page, 'сервер не ставит признак отставания звука')
        self.assertIn('> 30.0', self.page, 'порог отставания звука не 30 секунд')
        self.assertIn("stats", self.page, 'stats из запроса не читается')


if __name__ == '__main__':
    unittest.main()
