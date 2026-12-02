"""Verify online workbook access, authenticated saves, and revision-based PDF output."""
from io import BytesIO
from urllib.parse import urlsplit
from unittest import TestCase
from unittest.mock import patch

import jwt
from openpyxl import load_workbook

import security_smoke as fixture
from models import DocumentTemplate, OfficeExportDraft, PI, db


application = fixture.application
EDITOR = 'https://editor.example.test'
PI_ORIGIN = 'https://app.example.test'
SECRET = 'test-only-office-key-0123456789012'


def local_url(url):
    parts = urlsplit(url)
    return parts.path + ('?' + parts.query if parts.query else '')


class OnlineOfficeTests(TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()
        cls.pi_id = fixture.SecuritySmokeTests.alice_pi
        with application.app.app_context():
            cls.template = DocumentTemplate.query.filter_by(code='system-default').one().id

    def setUp(self):
        settings = patch.dict(application.app.config, {
            'ONLINE_OFFICE_URL': EDITOR,
            'ONLINE_OFFICE_PI_ORIGIN': PI_ORIGIN,
            'ONLINE_OFFICE_SECRET': SECRET,
        })
        settings.start()
        self.addCleanup(settings.stop)
        with application.app.app_context():
            OfficeExportDraft.query.delete()
            db.session.commit()
        helper = fixture.SecuritySmokeTests()
        helper.setUp()
        helper.login('alice')
        self.client = helper.client
        self.headers = {'X-CSRFToken': helper.token()}
        self.anon = application.app.test_client()
        self.home = f'/pi/{self.pi_id}/office'

    def open(self):
        response = self.client.post(self.home + '/open', data={'template_id': self.template},
                                    headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text[:500])
        return response.json

    def callback(self, config, fields):
        token = jwt.encode({'payload': {'key': config['document']['key'], **fields},
                            'operation': 'callback'}, SECRET, algorithm='HS256')
        return self.anon.post(local_url(config['editorConfig']['callbackUrl']),
                              headers={'Authorization': f'Bearer {token}'}, json={})

    def test_original_page_and_office_opt_in(self):
        listing = self.client.get('/pi/list').text
        shortcut = f'href="{self.home}" target="_blank" rel="noopener"'
        self.assertLess(listing.index(shortcut), listing.index('装箱单情况'))
        export = self.client.get(f'/pi/{self.pi_id}/export').text
        self.assertIn('在线 Excel 编辑', export)
        self.assertIn(f'href="{self.home}?template_id={self.template}" target="_blank" rel="noopener"', export)
        page = self.client.get(self.home)
        self.assertEqual(page.status_code, 200)
        self.assertIn('原导出页', page.text)
        self.assertNotIn(SECRET, page.text)
        with patch.dict(application.app.config, {'ONLINE_OFFICE_URL': ''}):
            self.assertEqual(self.client.get(self.home).status_code, 404)
            self.assertNotIn(shortcut, self.client.get('/pi/list').text)
            self.assertNotIn('在线 Excel 编辑', self.client.get(f'/pi/{self.pi_id}/export').text)

    def test_save_pdf_and_excel_use_the_same_private_revision(self):
        draft = self.open()
        config = draft['config']
        signed = jwt.decode(config['token'], SECRET, algorithms=['HS256'])
        self.assertEqual(signed['document']['url'], config['document']['url'])
        self.assertEqual(self.open()['config']['document']['key'], config['document']['key'])
        source = local_url(config['document']['url'])
        self.assertEqual(self.anon.get(source.split('?')[0]).status_code, 403)
        original = self.anon.get(source)
        self.assertEqual(original.status_code, 200)
        self.assertTrue(original.cache_control.no_store)

        workbook = load_workbook(BytesIO(original.data))
        workbook.active['A25'] = 'QA export copy'
        edited = BytesIO()
        workbook.save(edited)
        workbook.close()
        changed = edited.getvalue()

        with patch('online_office._api', return_value={'error': 0}) as command:
            pending = self.client.post(draft['saveUrl'], headers=self.headers,
                                       data={'key': config['document']['key']}).json
        self.assertEqual(pending['state'], 'pending')
        self.assertEqual(command.call_args.args[1]['userdata'], pending['requestId'])
        self.assertEqual(self.client.get(draft['outputUrl'] + '?format=xlsx&revision=1').status_code, 409)

        callback_url = local_url(config['editorConfig']['callbackUrl'])
        self.assertEqual(self.anon.post(callback_url, json={'status': 6}).status_code, 403)
        save_result = {'status': 6, 'url': EDITOR + '/cache/edit.xlsx', 'userdata': pending['requestId']}
        with patch('online_office._fetch', return_value=changed) as fetch:
            self.assertEqual(self.callback(config, save_result).json['error'], 0)
            self.assertEqual(self.callback(config, save_result).json['error'], 0)
        fetch.assert_called_once()
        state = self.client.get(draft['statusUrl']).json
        self.assertEqual(state, {'revision': 2, 'requestId': pending['requestId'], 'state': 'saved'})
        self.assertEqual(self.client.get(draft['outputUrl'] + '?format=xlsx&revision=1').status_code, 409)
        self.assertEqual(self.client.get(draft['outputUrl'] + '?format=xlsx&revision=2').data, changed)

        pdf_content = b'%PDF-1.5\nfixture bytes\n%%EOF'
        with patch('online_office._api', return_value={'fileUrl': EDITOR + '/cache/output.pdf'}) as convert:
            with patch('online_office._fetch', return_value=pdf_content):
                pdf = self.client.get(draft['outputUrl'] + '?format=pdf&revision=2')
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.data, pdf_content)
        converter_source = local_url(convert.call_args.args[1]['url'])
        self.assertEqual(self.anon.get(converter_source).data, changed)

        outsider = fixture.SecuritySmokeTests()
        outsider.setUp()
        outsider.login('bob')
        self.assertEqual(outsider.client.get(self.home).status_code, 403)
        self.assertEqual(outsider.client.get(draft['statusUrl']).status_code, 404)
        self.assertEqual(outsider.client.get(draft['outputUrl'] + '?format=xlsx&revision=2').status_code, 404)

        self.assertEqual(self.callback(config, {'status': 4}).json['error'], 0)
        self.assertNotEqual(self.open()['config']['document']['key'], config['document']['key'])
        self.assertEqual(self.anon.get(converter_source).status_code, 403)
        self.assertEqual(self.callback(config, {'status': 2, 'url': EDITOR + '/stale'}).json['error'], 0)
        with application.app.app_context():
            self.assertEqual(db.session.get(PI, self.pi_id).total_amount, 10)
            self.assertEqual(OfficeExportDraft.query.one().workbook, changed)

    def test_external_callback_address_rejected_and_unsaved_copy_preserved(self):
        draft = self.open()
        config = draft['config']
        with patch('online_office._api', return_value={'error': 0}):
            pending = self.client.post(draft['saveUrl'], headers=self.headers,
                                       data={'key': config['document']['key']}).json
        refused = self.callback(config, {'status': 6, 'url': 'https://untrusted.example.test/edited.xlsx',
                                         'userdata': pending['requestId']})
        self.assertEqual(refused.status_code, 502)
        self.assertEqual(self.client.get(draft['statusUrl']).json['revision'], 1)
        self.assertEqual(self.callback(config, {'status': 7, 'userdata': pending['requestId']}).json['error'], 0)
        self.assertEqual(self.client.get(draft['statusUrl']).json['state'], 'failed')

    def test_reset_rebuilds_from_current_pi_and_retires_old_editor(self):
        initial = self.open()
        form = {'template_id': self.template, 'reset_key': initial['config']['document']['key'],
                'reset_revision': initial['revision']}
        with application.app.app_context():
            db.session.get(PI, self.pi_id).notes = 'Latest PI source for test'
            db.session.commit()
        try:
            response = self.client.post(self.home + '/open', data=form, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            rebuilt = response.json
            self.assertEqual(rebuilt['revision'], initial['revision'] + 1)
            self.assertNotEqual(rebuilt['config']['document']['key'], form['reset_key'])
            self.assertEqual(self.client.post(self.home + '/open', data=form, headers=self.headers).status_code, 409)
            edited = self.anon.get(local_url(rebuilt['config']['document']['url'])).data
            book = load_workbook(BytesIO(edited))
            self.assertIn('Latest PI source for test', str(list(book.active.values)))
            book.close()
        finally:
            with application.app.app_context():
                db.session.get(PI, self.pi_id).notes = ''
                db.session.commit()
