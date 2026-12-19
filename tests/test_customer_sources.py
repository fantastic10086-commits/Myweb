from datetime import datetime
import unittest
import security_smoke as fixture
from models import Customer, FieldOption, Payment, db


class SourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def setUp(self):
        self.h = fixture.SecuritySmokeTests()
        self.h.setUp()
        self.h.login('alice')
        self.client = self.h.client
        with fixture.application.app.app_context():
            self.source = FieldOption.query.filter_by(field_key='customer_source', value='展会').one().id

    def post(self, url, **values):
        return self.client.post(url, data=dict(csrf_token=self.h.token('/'), **values))

    def test_forms_and_scope(self):
        for url in ['/customers/add', f'/customers/{self.h.alice_customer}/edit',
                    f'/customers/{self.h.alice_customer}/profile', '/pi/create', f'/pi/{self.h.alice_pi}/edit']:
            self.assertIn('name="source_id"', self.client.get(url).text, url)
        self.assertEqual(self.post('/customers/add', name='Show buyer', contacts_json='[{"name":"Amy"}]', source_id=self.source).status_code, 302)
        self.assertIn('Show buyer', self.client.get(f'/customers?source={self.source}').text)
        self.assertNotIn('Show buyer', self.client.get('/customers?source=none').text)
        self.assertEqual(self.post('/api/customers/add', name='Fast', contact_person='Joe', source_id=self.source).status_code, 200)
        with fixture.application.app.app_context():
            buyer = Customer.query.filter_by(name='Fast').one()
            self.assertEqual(buyer.source_id, self.source)
            path = f'/customers/{buyer.id}/profile'
            version = buyer.version
            invalid = FieldOption.query.filter_by(field_key='price_terms').first().id
        self.assertEqual(self.post(path, name='Fast', source_id=invalid, version=version).status_code, 400)
        self.assertEqual(self.post(path, name='Fast', source_id='', version=version).status_code, 200)
        self.assertIn('Fast', self.client.get('/customers?source=none').text)
        self.assertEqual(self.post('/field-options/add', field_key='customer_source', value='custom').status_code, 403)

    def test_management(self):
        self.h.login('admin-test')
        self.assertIn('id="customer_source"', self.client.get('/field-management').text)
        self.post('/field-options/add', field_key='customer_source', value='Sample')
        with fixture.application.app.app_context():
            key = FieldOption.query.filter_by(field_key='customer_source', value='Sample').one().id
            db.session.add(Customer(name='Sample buyer', source_id=key))
            db.session.commit()
        self.post(f'/field-options/{key}/edit', value='Updated')
        self.post(f'/field-options/{key}/delete')
        with fixture.application.app.app_context():
            self.assertEqual(Customer.query.filter_by(name='Sample buyer').one().source_option.value, 'Updated')

    def test_channel_totals(self):
        self.h.login('admin-test')
        with fixture.application.app.app_context():
            buyer = db.session.get(Customer, self.h.alice_customer)
            buyer.source_id = self.source
            buyer.created_at = datetime(2023, 12, 31, 17)
            db.session.add(Customer(name='No deal', source_id=self.source, created_at=datetime(2024, 1, 2)))
            for amount in (100, 27):
                db.session.add(Payment(pi_id=self.h.alice_pi, amount=amount,
                                       created_at=datetime(2024, 1, 10)))
            db.session.commit()
        page = self.client.get(f'/admin/analysis?date_from=2024-01-01&date_to=2024-01-31&source={self.source}')
        self.assertIn('127.00', page.text)
        self.assertIn('<td>2</td><td>1</td><td>50.0%</td>', page.text)
