"""Isolated new-PI search, permission and restoration checks."""
from datetime import datetime
import unittest

import security_smoke as fixture
from models import Customer, db


class PiCustomerSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()
        with fixture.application.app.app_context():
            for n in range(32):
                db.session.add(Customer(name=f'Buyer {n:02}', salesperson='Alice',
                                        country='Brazil', contact_person='Óscar',
                                        address='Delivery only', notes='Private instructions'))
            db.session.add_all([
                Customer(name='Buyer hidden', salesperson='Bob'),
                Customer(name='Buyer removed', salesperson='Alice', deleted_at=datetime.utcnow()),
                Customer(name='Literal 10%_off', salesperson='Alice'),
            ])
            db.session.commit()
            cls.last_id = Customer.query.filter_by(name='Buyer 31').one().id

    def setUp(self):
        self.h = fixture.SecuritySmokeTests()
        self.h.setUp()
        self.h.login('alice')
        self.client = self.h.client

    def search(self, q, offset=0):
        response = self.client.get('/api/pi/customer-search', query_string=dict(q=q, offset=offset))
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response.headers['Cache-Control'])
        return response.get_json()

    def test_initial_page_only_contains_selected_customer(self):
        page = self.client.get('/pi/create').text
        self.assertNotIn('Buyer 31', page)
        self.assertNotIn('Private instructions', page)
        selected = self.client.get(f'/pi/create?customer_id={self.last_id}').text
        self.assertIn('Buyer 31', selected)
        self.assertIn('Private instructions', selected)
        self.assertNotIn('Buyer 30', selected)
        self.assertEqual(self.client.get(f'/pi/create?customer_id={self.h.bob_customer}').status_code, 403)

    def test_scoped_pages_and_literal_matching(self):
        first = self.search('buyer')
        last = self.search('buyer', 30)
        self.assertTrue(first['has_more'])
        self.assertFalse(last['has_more'])
        self.assertEqual([c['name'] for c in first['items'] + last['items']],
                         [f'Buyer {n:02}' for n in range(32)])
        self.assertEqual(len(self.search('%_')['items']), 1)
        self.assertEqual(self.search('óSCAR')['items'], first['items'])
        self.assertEqual(self.search('巴西')['items'], first['items'])
        self.assertNotIn('email', first['items'][0])
        self.assertEqual(self.search('Bob Customer')['items'], [])
        self.h.login('admin-test')
        self.assertEqual(len(self.search('Bob Customer')['items']), 1)
        self.assertEqual(self.search('Buyer removed')['items'], [])
        anonymous = fixture.application.app.test_client().get('/api/pi/customer-search')
        self.assertIn(anonymous.status_code, (302, 401, 403))

    def test_draft_and_failed_submit_preserve_selection(self):
        data = dict(customer_id=self.last_id, csrf_token=self.h.token('/pi/create'))
        draft = self.client.post('/pi/drafts/save', data=data).get_json()
        for page in (self.client.get('/pi/create?draft_id=' + str(draft['id'])),
                     self.client.post('/pi/create', data=data)):
            self.assertEqual(page.status_code, 200)
            self.assertIn('Buyer 31', page.text)
            self.assertNotIn('Buyer 30', page.text)
