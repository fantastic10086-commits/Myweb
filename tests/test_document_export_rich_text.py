import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from openpyxl import Workbook, load_workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment

from document_export import apply_system_default_page_setup, render_excel_template
from office_pdf_images import prepare_pdf_workbook


class RichTextExportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.template = Path(directory) / 'template.xlsx'
        self.output = Path(directory) / 'output.xlsx'
        self.pi = SimpleNamespace(
            pi_number='PI-RICH-TEXT', currency='USD', total_amount=31.46, shipping_cost=5,
            shipping_note_en='International Freight', customer=SimpleNamespace(name='=1+2'),
            items=[
                SimpleNamespace(quantity=3, unit_price=3.14, amount=9.42, display_name='Example A'),
                SimpleNamespace(quantity=2, unit_price=11.02, amount=22.04, display_name='Example B'),
            ],
        )
        self.note_font = InlineFont(i=True, color='FF5E6B78')
        self.heading_font = InlineFont(b=True, color='FF111111')

    def test_pi_price_and_amount_formats_survive_live_formulas(self):
        self.write_template()
        for currency, symbol in [('USD', '$'), ('EUR', '€'), ('RMB', '¥'), ('HKD', 'HK$')]:
            self.pi.currency = currency
            for live in (False, True):
                render_excel_template(self.template, self.pi, self.output,
                                      pi_layout=True, live_calculations=live)
                book = load_workbook(self.output)
                for row in (2, 3):
                    quantity, price, amount = book.active[row][1:4]
                    self.assertNotIn(symbol, quantity.number_format)
                    self.assertEqual(price.number_format, f'"{symbol}"#,##0.000')
                    self.assertEqual(amount.number_format, f'"{symbol}"#,##0.00')
                    self.assertEqual(price.data_type, 'n')
                    self.assertEqual(amount.data_type, 'f' if live else 'n')
                book.close()

    def write_template(self, *, separate_fees=False):
        workbook = Workbook()
        sheet = workbook.active
        sheet['A1'] = '{{pi_number}}'
        sheet['B1'] = CellRichText(TextBlock(self.note_font, '{{customer_name}}'))
        sheet['A2'] = CellRichText(TextBlock(self.heading_font, '{{item.name}}'))
        sheet['B2'] = '{{item.quantity}}'
        sheet['C2'] = '{{item.unit_price}}'
        sheet['D2'] = '{{item.amount}}'
        sheet.merge_cells('A4:C4')
        sheet['A4'] = CellRichText(
            TextBlock(self.heading_font, 'Product Subtotal ({{currency}})\n'),
            TextBlock(self.note_font, 'Total Quantity: {{total_'),
            'quantity}}',
        )
        sheet['A4'].alignment = Alignment(wrap_text=True)
        sheet.merge_cells('A5:C5')
        if separate_fees:
            sheet['A5'] = CellRichText(TextBlock(self.note_font, '{{shipping_note}}'))
        else:
            sheet['A5'] = CellRichText(
                TextBlock(self.heading_font, 'Other Charges ({{currency}})\n'),
                TextBlock(self.note_font, '{{shipping_note}}'),
            )
        sheet['D4'] = CellRichText(TextBlock(self.note_font, '{{  total_quantity  }}'))
        workbook.save(self.template)
        workbook.close()

    def export(self, *, online=False):
        render_excel_template(self.template, self.pi, self.output, live_calculations=online)
        apply_system_default_page_setup(self.output)
        # Also keep inline text in the workbook sent to the online PDF converter.
        content = prepare_pdf_workbook(self.output.read_bytes()) if online else self.output.read_bytes()
        workbook = load_workbook(BytesIO(content), rich_text=True)
        self.addCleanup(workbook.close)
        return workbook.active

    def test_mixed_format_fields_preserve_styles_in_both_export_paths(self):
        self.write_template()
        for online in (False, True):
            with self.subTest(online=online):
                sheet = self.export(online=online)
                self.assertEqual(str(sheet['A2'].value), 'Example A')
                self.assertEqual(str(sheet['A3'].value), 'Example B')
                self.assertEqual(str(sheet['B1'].value), '=1+2')
                self.assertEqual(sheet['B1'].data_type, 's')
                self.assertEqual(str(sheet['A5'].value), 'Product Subtotal (USD)\nTotal Quantity: 5')
                self.assertEqual(str(sheet['A6'].value), 'Other Charges (USD)\nInternational Freight')
                for coordinate, heading, note in (
                    ('A5', 'Product Subtotal (USD)\n', 'Total Quantity: 5'),
                    ('A6', 'Other Charges (USD)\n', 'International Freight'),
                ):
                    runs = sheet[coordinate].value
                    self.assertEqual(''.join(run.text for run in runs if run.font.b), heading)
                    self.assertEqual(''.join(run.text for run in runs if run.font.i), note)
                    self.assertTrue(all(run.font.color.rgb == ('FF5E6B78' if run.font.i else 'FF111111')
                                        for run in runs))
                quantity = sheet['D5']
                self.assertEqual(quantity.value, '=SUM(B2:B3)' if online else 5)
                self.assertTrue(quantity.font.i)
                self.assertEqual(quantity.font.color.rgb, 'FF5E6B78')

    def test_rich_text_fee_row_can_expand_into_multiple_charges(self):
        self.write_template(separate_fees=True)
        self.pi.customer_adjustments = [
            {'english': 'International Freight', 'name': '国际运费', 'amount': 8},
            {'english': 'Discount', 'name': '折扣', 'amount': -3},
        ]
        sheet = self.export()
        self.assertEqual(str(sheet['A6'].value), 'International Freight: USD +8.00')
        self.assertEqual(str(sheet['A7'].value), 'Discount: USD -3.00')
        for coordinate in ('A6', 'A7'):
            note, = sheet[coordinate].value
            self.assertTrue(note.font.i)
            self.assertEqual(note.font.color.rgb, 'FF5E6B78')
