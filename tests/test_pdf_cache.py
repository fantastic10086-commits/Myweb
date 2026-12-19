from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
import security_smoke as fixture
from models import PI, db
from pdf_cache import PdfCache

app = fixture.application


class PdfReuseTests(TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def test_limits_and_expiry(self):
        cache = PdfCache(max_bytes=10, lifetime=5)
        with patch('pdf_cache.monotonic', return_value=0):
            cache.put('a', b'%PDF-1')
            cache.put('b', b'%PDF-2')
            self.assertIsNone(cache.get('a'))
            self.assertEqual(cache.get('b'), b'%PDF-2')
        with patch('pdf_cache.monotonic', return_value=6):
            self.assertIsNone(cache.get('b'))

    def test_save_view_and_content_changes(self):
        helper = fixture.SecuritySmokeTests()
        helper.setUp()
        helper.login('alice')
        url = f'/pi/{helper.alice_pi}/download'
        conversions = []

        def convert(xlsx, pdf):
            conversions.append(Path(xlsx).read_bytes())
            Path(pdf).write_bytes(f'%PDF-{len(conversions)}'.encode())

        def view(number):
            with helper.client.get(url + '?inline=1') as response:
                self.assertTrue(response.cache_control.no_store)
                self.assertEqual(response.data, f'%PDF-{number}'.encode())

        with TemporaryDirectory() as tmp, patch.object(app, 'pdf_cache', PdfCache()), \
                patch.object(app, 'convert_excel_to_pdf', side_effect=convert), \
                patch.object(app, 'render_excel_template', wraps=app.render_excel_template) as render:
            with app.app.app_context():
                pi = db.session.get(PI, helper.alice_pi)
                template = Path(tmp) / 'master.xlsx'
                template.write_bytes(Path(app._template_file_path(app._export_template())).read_bytes())
                _, xlsx = app._generate_default_pi_documents(pi)
                self.assertEqual(render.call_count, 1)
                self.assertEqual((Path(app.app.config['PDF_DIR']) / xlsx).read_bytes(), conversions[0])
            view(1)
            with helper.client.get(url) as download:
                self.assertEqual(download.data, b'%PDF-1')
                self.assertIn('attachment', download.headers['Content-Disposition'])
            with app.app.app_context():
                pi = db.session.get(PI, helper.alice_pi)
                pi.notes = 'New terms'
                db.session.commit()
            view(2)
            with app.app.app_context():
                pi = db.session.get(PI, helper.alice_pi)
                pi.customer.notes = 'New instruction'
                db.session.commit()
            view(3)
            image = Path(app.app.config['UPLOAD_DIR']) / 'cache-test.png'
            Image.new('RGB', (10, 10), 'blue').save(image)
            with app.app.app_context():
                db.session.get(PI, helper.alice_pi).items[0].image_override = image.name
                db.session.commit()
            view(4)
            Image.new('RGB', (10, 10), 'red').save(image)
            view(5)
            with patch.object(app, '_template_file_path', return_value=str(template)):
                view(5)
                app.create_placeholder_template(str(template))
                view(6)
            helper.login('bob')
            self.assertEqual(helper.client.get(url).status_code, 403)
