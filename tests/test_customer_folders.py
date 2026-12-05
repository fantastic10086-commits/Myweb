"""Customer folders can be created and used only within a customer's file library."""
from io import BytesIO
import unittest
from urllib.parse import parse_qs, urlsplit

import security_smoke as fixture
from models import AuditLog, CustomerFile, CustomerFolder, db


class CustomerFolderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def setUp(self):
        self.helper = fixture.SecuritySmokeTests()
        self.helper.setUp()
        self.helper.login('alice')
        self.client = self.helper.client
        self.customer_id = self.helper.alice_customer
        self.path = f'/customers/{self.customer_id}'
        self.token = self.helper.token(self.path)

    def create_folder(self, name):
        return self.client.post(self.path + '/folders', data={'name': name, 'csrf_token': self.token})

    def upload(self, destination, filename):
        return self.client.post(self.path + '/files', data={
            'csrf_token': self.token, 'destination': destination,
            'files': (BytesIO(b'customer file'), filename),
        })

    def test_owner_creates_and_uploads_to_a_named_folder(self):
        response = self.create_folder('  客户资质  ')
        self.assertEqual(response.status_code, 302)
        target = urlsplit(response.location)
        self.assertEqual(target.fragment, 'customer-files')
        folder_id = int(parse_qs(target.query)['customer_folder'][0])
        detail = self.client.get(response.location).text
        self.assertIn(f'value="folder:{folder_id}" selected', detail)
        self.assertIn('此文件夹暂无文件', detail)

        response = self.upload(f'folder:{folder_id}', 'certificate.txt')
        self.assertEqual(response.status_code, 302)
        self.assertIn(f'customer_folder={folder_id}', response.location)
        self.assertEqual(self.upload('', 'general.txt').status_code, 302)
        self.assertEqual(self.upload(f'pi:{self.helper.alice_pi}', 'for-order.txt').status_code, 302)

        with fixture.application.app.app_context():
            files = {item.original_name: item for item in CustomerFile.query.filter_by(customer_id=self.customer_id)}
            self.assertEqual(files['certificate.txt'].folder_id, folder_id)
            self.assertIsNone(files['certificate.txt'].pi_id)
            self.assertIsNone(files['general.txt'].folder_id)
            self.assertEqual(files['for-order.txt'].pi_id, self.helper.alice_pi)
            self.assertIsNone(files['for-order.txt'].folder_id)
            self.assertIsNotNone(AuditLog.query.filter_by(entity_type='customer_folder', entity_id=folder_id).first())
            file_id = files['certificate.txt'].id
        self.assertEqual(self.client.get(f'/customer-files/{file_id}?download=1').data, b'customer file')
        self.client.get('/logout')
        self.helper.login('bob')
        self.assertEqual(self.client.get(f'/customer-files/{file_id}').status_code, 403)

    def test_duplicate_and_invalid_names(self):
        self.assertEqual(self.create_folder('Shipping documents').status_code, 302)
        duplicate = self.create_folder(' shipping documents ')
        self.assertIn('同名文件夹已存在', self.client.get(duplicate.location).text)
        invalid = self.create_folder('one/two')
        self.assertIn('请输入', self.client.get(invalid.location).text)
        with fixture.application.app.app_context():
            self.assertEqual(CustomerFolder.query.filter_by(customer_id=self.customer_id)
                             .filter(CustomerFolder.name.ilike('shipping documents')).count(), 1)
            self.assertIsNone(CustomerFolder.query.filter_by(customer_id=self.customer_id, name='one/two').first())

    def test_folder_cannot_be_created_or_used_for_another_customer(self):
        other_customer = self.helper.bob_customer
        with fixture.application.app.app_context():
            other_folder = CustomerFolder(customer_id=other_customer, name='Private folder')
            db.session.add(other_folder)
            db.session.commit()
            folder_id = other_folder.id

        self.assertEqual(self.client.post(f'/customers/{other_customer}/folders', data={
            'csrf_token': self.token, 'name': 'Forbidden folder',
        }).status_code, 403)
        self.assertEqual(self.upload(f'folder:{folder_id}', 'forged.txt').status_code, 400)
        self.assertEqual(self.upload('folder:9999999999999999999', 'invalid.txt').status_code, 400)
        with fixture.application.app.app_context():
            self.assertIsNone(CustomerFile.query.filter_by(original_name='forged.txt').first())
