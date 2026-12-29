import os
import tempfile
import unittest
from io import BytesIO
from zipfile import ZipFile

from PIL import Image as PillowImage
from openpyxl import Workbook, load_workbook
from openpyxl.utils.units import EMU_to_pixels

from document_export import _fit_image_size, _image_cell_bounds, _put_image
from office_pdf_images import prepare_pdf_workbook
from packing_list_export import (
    COMPACT_PRODUCT_TEXT_UNITS,
    _compact_product_text,
)


class DocumentExportImageTests(unittest.TestCase):
    def test_pi2_centers_existing_copies_with_or_without_print_options(self):
        for grid in (None, True):
            book = Workbook()
            sheet = book.active
            sheet['A1'] = 'PI/2'
            sheet.print_area = 'A1:G1'
            sheet.page_margins.top = (12 if grid else 19.1) / 25.4
            sheet.page_margins.header = 0.3 if grid else 0.5
            sheet.print_options.verticalCentered = True if grid else None
            sheet.print_options.gridLines = grid
            out = BytesIO()
            book.save(out)
            fixed = prepare_pdf_workbook(out.getvalue(), pi_layout=True, center_pi2=True)
            result = load_workbook(BytesIO(fixed)).active
            self.assertTrue(result.print_options.horizontalCentered)
            self.assertIs(result.print_options.verticalCentered, False)
            self.assertAlmostEqual(result.page_margins.top * 25.4, 12 if grid else 8)
            self.assertAlmostEqual(result.page_margins.header * 25.4, 7.62 if grid else 4)
            self.assertEqual(result.print_options.gridLines, grid)
            self.assertEqual(result['A1'].value, 'PI/2')

    def test_pi_print_end_ignores_formatted_tail_but_keeps_long_orders(self):
        for last, width in [(37, 'H'), (41, 'G'), (125, 'H')]:
            with self.subTest(last=last):
                wb = Workbook()
                sheet = wb.active
                sheet['A1'] = 'PI'
                sheet[f'A{last - 1}'] = '=SUM(B1:B10)'
                sheet.merge_cells(f'A{last - 1}:{width}{last}')
                sheet.merge_cells(f'A{last + 1}:{width}{last + 1}')
                sheet[f'A{last + 2}'].number_format = '0.00'
                sheet.print_area = f'A1:{width}{last + 2}'
                sheet.page_setup.fitToHeight = 0
                out = BytesIO()
                wb.save(out)
                original = out.getvalue()
                self.assertEqual(prepare_pdf_workbook(original), original)
                fixed = prepare_pdf_workbook(original, pi_layout=True)
                result = load_workbook(BytesIO(fixed)).active
                self.assertTrue(str(result.print_area).endswith(f'${width}${last}'))
                self.assertEqual(result.page_setup.fitToHeight, 0)
                self.assertEqual(result[f'A{last - 1}'].value, '=SUM(B1:B10)')

    def test_compact_packing_product_text_is_truncated_only_when_too_long(self):
        self.assertEqual(
            _compact_product_text('P80 Torch', '8M cable'),
            'P80 Torch / 8M cable',
        )

        truncated = _compact_product_text(
            'Black Wolf P80 plasma cutting torch with extended handle',
            'Extra long product specification for carton label',
        )
        self.assertTrue(truncated.endswith('…'))
        self.assertLessEqual(len(truncated), COMPACT_PRODUCT_TEXT_UNITS)
        self.assertNotIn('Extra long product specification', truncated)

    def test_fit_preserves_wide_image_ratio(self):
        width, height = _fit_image_size(400, 100, 52, 48)

        self.assertAlmostEqual(width / height, 4.0)
        self.assertLessEqual(width, 52)
        self.assertLessEqual(height, 48)

    def test_fit_preserves_tall_image_ratio(self):
        width, height = _fit_image_size(100, 400, 52, 48)

        self.assertAlmostEqual(width / height, 0.25)
        self.assertLessEqual(width, 52)
        self.assertLessEqual(height, 48)

    def test_fit_does_not_enlarge_small_image(self):
        self.assertEqual(
            _fit_image_size(20, 10, 52, 48),
            (20.0, 10.0),
        )

    def test_inserted_image_is_centered_and_stays_inside_cell(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = os.path.join(temp_dir, 'wide.png')
            workbook_path = os.path.join(temp_dir, 'result.xlsx')
            PillowImage.new('RGB', (400, 100), 'red').save(image_path)

            workbook = Workbook()
            sheet = workbook.active
            sheet.column_dimensions['B'].width = 8
            sheet.row_dimensions[16].height = 42
            cell = sheet['B16']
            cell.value = '{{item.image}}'

            _put_image(sheet, cell, 'wide.png', temp_dir)

            self.assertEqual(len(sheet._images), 1)
            workbook.save(workbook_path)

            reloaded_sheet = load_workbook(workbook_path).active
            self.assertEqual(len(reloaded_sheet._images), 1)
            image = reloaded_sheet._images[0]
            anchor = image.anchor
            _, _, cell_width, cell_height = _image_cell_bounds(
                reloaded_sheet, reloaded_sheet['B16']
            )
            rendered_width = EMU_to_pixels(anchor.to.colOff - anchor._from.colOff)
            rendered_height = EMU_to_pixels(anchor.to.rowOff - anchor._from.rowOff)
            offset_x = EMU_to_pixels(anchor._from.colOff)
            offset_y = EMU_to_pixels(anchor._from.rowOff)

            self.assertEqual(anchor._from.col, 1)
            self.assertEqual(anchor._from.row, 15)
            self.assertAlmostEqual(rendered_width / rendered_height, 4.0, delta=0.1)
            self.assertGreaterEqual(offset_x, 0)
            self.assertGreaterEqual(offset_y, 0)
            self.assertLessEqual(offset_x + rendered_width, cell_width)
            self.assertLessEqual(offset_y + rendered_height, cell_height)

    def test_pdf_conversion_fits_wide_photos_without_rewriting_cells_or_images(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            PillowImage.new('RGB', (400, 100), 'red').save(os.path.join(temp_dir, 'wide.png'))
            workbook = Workbook()
            sheet = workbook.active
            sheet.column_dimensions['B'].width = 8
            sheet.row_dimensions[16].height = 42
            sheet['C16'] = 'Product code'
            sheet['D16'] = '=2*3'
            _put_image(sheet, sheet['B16'], 'wide.png', temp_dir)
            original = BytesIO()
            workbook.save(original)

        fixed = prepare_pdf_workbook(original.getvalue())
        with ZipFile(original) as before, ZipFile(BytesIO(fixed)) as after:
            modified = [name for name in before.namelist() if before.read(name) != after.read(name)]
            self.assertEqual(modified, ['xl/drawings/drawing1.xml'])
        anchor = load_workbook(BytesIO(fixed)).active._images[0].anchor
        self.assertEqual((anchor._from.col, anchor.to.col, anchor._from.row, anchor.to.row), (1, 1, 15, 15))
        self.assertLessEqual(EMU_to_pixels(anchor.to.colOff), 53)
        self.assertAlmostEqual((anchor.to.colOff - anchor._from.colOff) /
                               (anchor.to.rowOff - anchor._from.rowOff), 4.0, places=3)


if __name__ == '__main__':
    unittest.main()
