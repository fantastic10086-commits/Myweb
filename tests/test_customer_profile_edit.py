"""Inline customer edits retain record permissions, audit, and version checks."""
import json
import unittest

import security_smoke as fixture
from models import AuditLog, Customer, PI, db


class CustomerProfileEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def setUp(self):
        self.helper = fixture.SecuritySmokeTests()
        self.helper.setUp()
        self.helper.login('alice')
        self.client = self.helper.client
        self.customer_id = self.helper.alice_customer
        self.path = f'/customers/{self.customer_id}/profile'
        self.token = self.helper.token()

    def post_profile(self, fields):
        return self.client.post(self.path, data=fields, headers={'X-CSRFToken': self.token})

    def test_inline_edit_updates_contact_and_preserves_order_snapshot(self):
        with fixture.application.app.app_context():
            customer = db.session.get(Customer, self.customer_id)
            order = db.session.get(PI, self.helper.alice_pi)
            order.contact_snapshot = {'name': 'Original order contact'}
            customer.historical_deal_usd = 50
            db.session.commit()
            version = customer.version

        form = self.client.get(self.path)
        self.assertEqual(form.status_code, 200)
        self.assertTrue(form.cache_control.no_store)
        response = self.post_profile({
            'version': version, 'name': '<New customer>', 'country': 'India',
            'contacts_json': json.dumps([{
                'id': 'new-contact', 'name': 'New client contact', 'phone': '+1 202-555-0142',
                'email': 'customer@example.test', 'is_default': True,
            }]),
            'salesperson': 'Bob', 'historical_deal_usd': '1000',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('&lt;New customer&gt;', response.json['summary'])
        detail = self.client.get(f'/customers/{self.customer_id}')
        self.assertEqual(detail.status_code, 200)
        for html in (response.json['summary'], detail.get_data(as_text=True)):
            self.assertEqual(html.count('customer@example.test'), 1)
            self.assertEqual(html.count('+1 202-555-0142'), 1)
        with fixture.application.app.app_context():
            customer = db.session.get(Customer, self.customer_id)
            self.assertEqual((customer.name, customer.country, customer.phone),
                             ('<New customer>', '印度', '+1 202-555-0142'))
            self.assertEqual((customer.salesperson, customer.historical_deal_usd), ('Alice', 50))
            self.assertEqual(db.session.get(PI, self.helper.alice_pi).contact_snapshot['name'], 'Original order contact')
            event = AuditLog.query.filter_by(entity_type='customer', entity_id=self.customer_id, action='update').first()
            self.assertEqual(json.loads(event.after_json)['version'], version + 1)

    def test_customer_list_shows_first_available_default_contact_method(self):
        methods = {
            'phone': '+1 202-555-0101', 'whatsapp': '+1 202-555-0102',
            'email': 'person@example.test', 'wechat': 'example-wechat',
        }
        remaining = methods.copy()
        for field in (*methods, None):
            with self.subTest(field=field):
                with fixture.application.app.app_context():
                    customer = db.session.get(Customer, self.customer_id)
                    customer.contacts = [
                        {'name': 'Other Contact', 'phone': '+1 202-555-0199', 'is_default': False},
                        {'name': 'Default Contact', 'is_default': True, **remaining},
                    ]
                    db.session.commit()
                response = self.client.get('/customers')
                self.assertEqual(response.status_code, 200)
                row_start = f'id="customer-row-{self.customer_id}"'
                row = response.get_data(as_text=True).split(row_start, 1)[1].split('</tr>', 1)[0]
                self.assertIn('Default Contact', row)
                self.assertNotIn('+1 202-555-0199', row)
                for key, value in methods.items():
                    self.assertEqual(value in row, key == field)
                remaining.pop(field, None)

    def test_stale_and_invalid_posts_keep_the_saved_customer(self):
        with fixture.application.app.app_context():
            customer = db.session.get(Customer, self.customer_id)
            version = customer.version
            previous_notes = customer.notes
        self.assertEqual(self.post_profile({'version': version - 1, 'name': 'Stale'}).status_code, 409)
        self.assertEqual(self.post_profile({
            'version': version, 'name': 'Invalid contact', 'notes': 'Unsaved',
            'contacts_json': '[{"name":""}]',
        }).status_code, 400)
        with fixture.application.app.app_context():
            customer = db.session.get(Customer, self.customer_id)
            self.assertEqual((customer.notes, customer.version), (previous_notes, version))

    def test_outside_account_and_missing_csrf_cannot_edit(self):
        path = f'/customers/{self.helper.bob_customer}/profile'
        self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(self.client.post(path, headers={'X-CSRFToken': self.token}).status_code, 403)
        self.assertEqual(self.client.post(self.path, data={'name': 'No token'}).status_code, 400)
