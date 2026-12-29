"""Verify online master editing and publication in an isolated application."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urljoin, urlsplit

import jwt
from openpyxl import load_workbook

import security_smoke as fixture
from models import AuditLog, DocumentTemplate, OfficeTemplateDraft, PI, db
from template_office import CUSTOMS_FIELDS_PLUGIN, FIELDS_PLUGIN

app = fixture.application.app
EDITOR = 'https://editor.example.test'
ORIGIN = 'https://app.example.test'
SECRET = 'fixture-only-office-key-012345678901234'


def local_url(url):
    parts = urlsplit(url)
    return parts.path + ('?' + parts.query if parts.query else '')


class TemplateOfficeTests(TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def setUp(self):
        self.enterContext(patch.dict(app.config, {
            'ONLINE_OFFICE_URL': EDITOR, 'ONLINE_OFFICE_PI_ORIGIN': ORIGIN,
            'ONLINE_OFFICE_SECRET': SECRET,
        }))
        with app.app_context():
            OfficeTemplateDraft.query.delete()
            db.session.commit()
        helper = fixture.SecuritySmokeTests()
        helper.setUp()
        helper.login('admin-test')
        self.client = helper.client
        self.csrf = {'X-CSRFToken': helper.token()}
        self.anon = app.test_client()
        with app.app_context():
            template = DocumentTemplate.query.filter_by(code='system-default').one()
            self.template_id = template.id
            self.base_filename = template.filename

    def open_template(self, template_id=None):
        url = f'/document-templates/{template_id or self.template_id}/office/open'
        result = self.client.post(url, headers=self.csrf)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json

    def callback(self, draft, fields, workbook):
        config = draft['config']
        url = local_url(config['editorConfig']['callbackUrl'])
        payload = {'key': config['document']['key'], **fields}
        token = jwt.encode({'payload': payload, 'operation': 'callback'}, SECRET, algorithm='HS256')
        with patch('online_office._fetch', return_value=workbook):
            return self.anon.post(url, json={}, headers={'Authorization': f'Bearer {token}'})

    def publish(self, draft, revision, password='AdminPass123!'):
        return self.client.post(draft['publishUrl'], headers=self.csrf, data={
            'current_password': password, 'key': draft['config']['document']['key'], 'revision': revision,
        })

    def workbook_for(self, draft):
        return load_workbook(BytesIO(self.anon.get(local_url(draft['config']['document']['url'])).data))

    def test_publication_updates_the_master_and_next_pi_export(self):
        draft = self.open_template()
        workbook = self.workbook_for(draft)
        workbook.create_sheet('字段验收')['A1'] = '{{customer_name}}'
        changed = BytesIO()
        workbook.save(changed)
        workbook.close()
        config = draft['config']
        callback = local_url(config['editorConfig']['callbackUrl'])
        self.assertEqual(self.anon.post(callback, json={'status': 2}).status_code, 403)
        with patch('online_office._api', return_value={'error': 0}):
            result = self.client.post(draft['saveUrl'], headers=self.csrf, data={'key': config['document']['key']})
        self.assertEqual(result.json['state'], 'pending')
        self.assertEqual(self.publish(draft, draft['revision']).status_code, 409)
        receipt = {'status': 6, 'url': f'{EDITOR}/files/template.xlsx', 'userdata': result.json['requestId']}
        self.assertEqual(self.callback(draft, receipt, changed.getvalue()).json, {'error': 0})
        saved = self.client.get(draft['statusUrl']).json
        self.assertEqual(saved['revision'], draft['revision'] + 1)
        self.assertEqual(self.publish(draft, saved['revision'], 'wrong password').status_code, 403)
        with app.app_context():
            self.assertEqual(db.session.get(DocumentTemplate, self.template_id).filename, self.base_filename)

        self.assertEqual(self.publish(draft, saved['revision']).status_code, 200)
        with app.app_context(), TemporaryDirectory() as directory:
            template = db.session.get(DocumentTemplate, self.template_id)
            new_name = template.filename
            try:
                self.assertNotEqual(new_name, self.base_filename)
                pi = db.session.get(PI, fixture.SecuritySmokeTests.alice_pi)
                content = fixture.application._build_online_export_workbook(pi, template, directory, {})
                exported = load_workbook(BytesIO(content))
                self.assertEqual(exported['字段验收']['A1'].value, 'Alice Customer')
                exported.close()
                self.assertGreater(AuditLog.query.filter_by(entity_type='document_template',
                                                             entity_id=self.template_id).count(), 0)
            finally:
                template.filename = self.base_filename
                db.session.commit()
                (Path(app.config['DOCUMENT_TEMPLATE_DIR']) / new_name).unlink()

    def test_reopen_ignores_unpublished_edits_and_late_callbacks(self):
        first = self.open_template()
        key = first['config']['document']['key']
        workbook = self.workbook_for(first)
        original = workbook.active['A50'].value
        workbook.active['A50'] = 'unpublished'
        changed = BytesIO()
        workbook.save(changed)
        workbook.close()
        payload = {'status': 2, 'url': f'{EDITOR}/file.xlsx'}
        self.assertEqual(self.callback(first, payload, changed.getvalue()).status_code, 200)
        url = f'/document-templates/{self.template_id}/office/open'
        reconnect = self.client.post(url, headers=self.csrf, data={'refresh_key': key}).json
        self.assertEqual(self.workbook_for(reconnect).active['A50'].value, 'unpublished')
        reopened = self.open_template()
        old_key = reconnect['config']['document']['key']
        self.assertNotEqual(old_key, reopened['config']['document']['key'])
        self.assertEqual(self.client.post(url, headers=self.csrf,
                                         data={'refresh_key': old_key}).status_code, 409)
        self.assertEqual(self.callback(reconnect, payload, changed.getvalue()).status_code, 200)
        self.assertEqual(self.publish(reconnect, reconnect['revision']).status_code, 409)
        self.assertEqual(self.workbook_for(reopened).active['A50'].value, original)

    def test_invalid_draft_and_changed_master_cannot_be_published(self):
        draft = self.open_template()
        workbook = self.workbook_for(draft)
        workbook.active['A50'] = '{{unknown_field}}'
        changed = BytesIO()
        workbook.save(changed)
        workbook.close()
        self.assertEqual(self.callback(draft, {'status': 2, 'url': f'{EDITOR}/file.xlsx'},
                                       changed.getvalue()).status_code, 200)
        revision = self.client.get(draft['statusUrl']).json['revision']
        self.assertEqual(self.publish(draft, revision).status_code, 400)
        reopened = self.open_template()
        self.assertNotEqual(draft['config']['document']['key'], reopened['config']['document']['key'])
        self.assertNotEqual(self.workbook_for(reopened).active['A50'].value, '{{unknown_field}}')
        with app.app_context():
            master = db.session.get(DocumentTemplate, self.template_id)
            self.assertEqual(master.filename, self.base_filename)
            master.filename = 'concurrent-update.xlsx'
            db.session.commit()
        try:
            self.assertEqual(self.publish(reopened, reopened['revision']).status_code, 409)
        finally:
            with app.app_context():
                db.session.get(DocumentTemplate, self.template_id).filename = self.base_filename
                db.session.commit()

    def test_permissions_and_field_panel_configuration(self):
        home = f'/document-templates/{self.template_id}/office'
        self.assertEqual(self.anon.get(home).status_code, 302)
        viewer = fixture.SecuritySmokeTests()
        viewer.setUp()
        viewer.login('alice')
        self.assertEqual(viewer.client.get(home).status_code, 403)
        listing = self.client.get('/document-templates').text
        self.assertIn(f'href="{home}"', listing)
        draft = self.open_template()
        config = draft['config']
        plugins = config['editorConfig']['plugins']
        self.assertEqual(plugins['autostart'], [FIELDS_PLUGIN])
        source = local_url(config['document']['url'])
        self.assertEqual(self.anon.get(source).status_code, 200)
        self.assertEqual(self.anon.get(source.split('?')[0]).status_code, 403)
        plugin = self.anon.get(local_url(plugins['pluginsData'][0]))
        self.assertEqual(plugin.headers['Access-Control-Allow-Origin'], EDITOR)
        panel = self.anon.get(local_url(urljoin(plugins['pluginsData'][0], plugin.json['variations'][0]['url'])))
        self.assertIn(f'data-office="{EDITOR}"', panel.text)
        self.assertIn(f'data-guid="{FIELDS_PLUGIN}"', panel.text)
        self.assertNotIn('/sdkjs-plugins/v1/plugins.js', panel.text)
        self.assertNotIn("'unsafe-eval'", panel.headers['Content-Security-Policy'])
        self.assertIn('id="fieldList"', panel.text)
        self.assertIn('data-field="delivery_time"', panel.text)
        self.assertIn('data-field="customer_name"', panel.text)
        self.assertIn('data-field="item.quantity"', panel.text)
        self.assertIn(f'frame-ancestors {ORIGIN} {EDITOR}', panel.headers['Content-Security-Policy'])
        self.assertNotIn('X-Frame-Options', panel.headers)
        with app.app_context():
            ids = [(template.id, template.template_type) for template in DocumentTemplate.query.filter(
                DocumentTemplate.template_type.in_(['packing_a4', 'packing_compact', 'customs']))]
        self.assertEqual(len(ids), 3)
        for template_id, template_type in ids:
            other_config = self.open_template(template_id)['config']
            if template_type == 'customs':
                plugins = other_config['editorConfig']['plugins']
                self.assertEqual(plugins['autostart'], [CUSTOMS_FIELDS_PLUGIN])
                config = self.anon.get(local_url(plugins['pluginsData'][0])).json
                panel_url = urljoin(plugins['pluginsData'][0], config['variations'][0]['url'])
                self.assertIn('data-field="box.net_weight"', self.anon.get(local_url(panel_url)).text)
            else:
                self.assertNotIn('plugins', other_config['editorConfig'])

    def test_customs_field_template_can_be_published_and_rendered(self):
        with app.app_context():
            master = DocumentTemplate.query.filter_by(code='customs').one()
            template_id, base_filename = master.id, master.filename
        draft = self.open_template(template_id)
        workbook = self.workbook_for(draft)
        self.assertEqual(workbook.sheetnames, ['报关单', '发票', '装箱单', '申报要素', '合同'])
        self.assertEqual(workbook['报关单']['A4'].value, '{{company_name_cn}}')
        workbook['报关单']['O1'] = '{{customer_name}}'
        workbook['报关单']['O18'] = '{{goods.quantity}}'
        changed = BytesIO()
        workbook.save(changed)
        workbook.close()
        self.assertEqual(self.callback(draft, {'status': 2, 'url': f'{EDITOR}/file.xlsx'},
                                       changed.getvalue()).status_code, 200)
        revision = self.client.get(draft['statusUrl']).json['revision']
        self.assertEqual(self.publish(draft, revision).status_code, 200)
        reopened = self.open_template(template_id)
        self.assertEqual(self.workbook_for(reopened)['报关单']['O1'].value, '{{customer_name}}')
        with app.app_context():
            try:
                master = db.session.get(DocumentTemplate, template_id)
                pi = db.session.get(PI, fixture.SecuritySmokeTests.alice_pi)
                from customs_export import build_customs_snapshot, generate_customs_workbook
                content = generate_customs_workbook(pi, None, {}, fixture.application._template_file_path(master))
                book = load_workbook(BytesIO(content))
                self.assertEqual(book['报关单']['O1'].value, 'Alice Customer')
                self.assertEqual(book['报关单']['O18'].value, 1)
                self.assertEqual(book['合同']['A6'].value, 'CHANGZHOU KLISTA INTERNATIONAL TRADE CO., LTD.')
                book.close()
                snapshot = build_customs_snapshot(pi, {})
                snapshot['groups'].append(dict(snapshot['groups'][0], name_cn='第二品名', quantity=3, amount=30))
                snapshot['product_total'] += 30
                snapshot['boxes'] = [{
                    'box_no': '1', 'carton_count': 2, 'net_weight': 3, 'gross_weight': 4,
                    'length_cm': 20, 'width_cm': 10, 'height_cm': 5, 'volume_cbm': .001,
                    'items': [{'product_name': '第一项', 'quantity': 1, 'unit': '件'},
                              {'product_name': '第二项', 'quantity': 3, 'unit': '件'}],
                }]
                content = generate_customs_workbook(pi, None, {'_confirmed_snapshot': snapshot},
                                                    fixture.application._template_file_path(master))
                book = load_workbook(BytesIO(content))
                self.assertEqual(book['报关单']['O19'].value, 3)
                self.assertEqual(book['申报要素']['B17'].value, '第二品名')
                self.assertEqual(book['装箱单']['E17'].value, 8)
                self.assertIn('A17:A18', {str(merged) for merged in book['装箱单'].merged_cells.ranges})
                book.close()
            finally:
                master.filename = base_filename
                db.session.commit()
