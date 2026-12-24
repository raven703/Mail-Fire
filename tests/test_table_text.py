import unittest

from app.table_text import project, SKIP


class TableTests(unittest.TestCase):
    def test_numeric(self):
        for suffix in ('xls', 'xlsx', 'csv', 'ods'):
            text = '12345\t11.12.2025\t23:59\t-23.4%\t=SUM(A1:A5)\t+7 (900) 000-00-00\n' * 100
            view = project(text, 'a.' + suffix)
            self.assertFalse(view)
            self.assertEqual(view.stats['skip_reason'], SKIP)

    def test_context_and_mapping(self):
        text = 'Организация 10 Пароль доступа: 123456\nОрганизация 20 123456'
        view = project(text, 'a.xls', {'table_layout': [[11, 2, 15, 6], [11, 2, 6]], 'table_sheets': ['Доступ']})
        self.assertEqual(view, 'Доступ\nОрганизация Пароль доступа: 123456')
        self.assertEqual(view.original_span(len(view)-6, len(view))['start'], text.index('123456'))

    def test_csv_and_non_table(self):
        text = 'Имя;Сумма;Комментарий\nИван;200;"Пароль доступа: 123456"\nИван;900;=SUM(B1:B2)'
        self.assertEqual(project(text, 'a.csv'), 'Имя Сумма Комментарий\nИван Пароль доступа: 123456')
        self.assertIn('900', project(text, 'a.txt'))

    def test_ods(self):
        text = '<table:table table:name="Люди"><text:p>Иван</text:p><text:p>123</text:p><table:table-cell table:formula="of:=A1"><text:p>Result</text:p></table:table-cell></table:table>'
        self.assertEqual(project(text, 'a.ods'), 'Люди\nИван')

    def test_native_values_and_notes(self):
        import io
        from openpyxl import Workbook
        from openpyxl.comments import Comment
        from app.extraction import extract
        book = Workbook()
        sheet = book.active
        sheet.title = "Счета"
        sheet.append(["ИНН", 7707083893, "=SUM(B1:B2)", "Пароль доступа: 123456"])
        sheet["B1"].comment = Comment("Закрытая информация", "Author")
        raw = io.BytesIO()
        book.save(raw)
        text, state, details = extract(raw.getvalue(), "a.xlsx", use_ocr=False)
        self.assertEqual(state, "ANALYZED")
        self.assertEqual(text, "ИНН 7707083893 =SUM(B1:B2) Пароль доступа: 123456")
        self.assertEqual(project(text, "a.xlsx", details), "Счета\nИНН Пароль доступа: 123456\nЗакрытая информация")
