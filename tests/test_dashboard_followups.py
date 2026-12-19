from datetime import date, timedelta
import unittest

import security_smoke as fixture
from models import Customer, CustomerFollowUp, db


class DashboardFollowUps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def setUp(self):
        self.h = fixture.SecuritySmokeTests()
        self.h.setUp()
        self.h.login('alice')
        self.client = self.h.client
        self.data = dict(csrf_token=self.h.token('/'), contacted_at=date.today().isoformat(),
                         content='首页记录', customer_id=self.h.alice_customer)

    def test_scope_and_validation(self):
        result = self.client.get('/api/follow-ups/customers?q=Bob').get_json()
        self.assertEqual(result['items'], [])
        self.assertEqual(self.client.post('/follow-ups', data=dict(
            self.data, customer_id=self.h.bob_customer)).status_code, 403)
        for invalid in [dict(content=' '), dict(contacted_at='bad'), dict(contacted_at='')]:
            response = self.client.post('/follow-ups', data=dict(self.data, **invalid))
            self.assertEqual(response.location, '/')
        with fixture.application.app.app_context():
            self.assertIsNone(CustomerFollowUp.query.filter_by(content='首页记录').first())

    def test_overdue_and_date(self):
        with fixture.application.app.app_context():
            buyer = Customer(name='Home Test', country='Brazil', salesperson='Alice',
                             next_follow_up_date=date.today()-timedelta(days=8))
            db.session.add(buyer)
            db.session.commit()
            buyer_id = buyer.id
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('Home Test · ', html)
        self.assertIn('逾期 8 天', html)
        chosen = date.today() - timedelta(days=1)
        response = self.client.post('/follow-ups', data=dict(
            self.data, customer_id=buyer_id, contacted_at=chosen.isoformat(), content='昨日联系'))
        self.assertEqual(response.location, '/')
        with fixture.application.app.app_context():
            entry = CustomerFollowUp.query.filter_by(customer_id=buyer_id).one()
            self.assertEqual(entry.content, '昨日联系')
            self.assertEqual(entry.contacted_at.date(), chosen)
            self.assertEqual(db.session.get(Customer, buyer_id).next_follow_up_date,
                             entry.next_follow_up_date)
        self.assertNotIn('逾期 8 天', self.client.get('/').get_data(as_text=True))

    def test_owner_visible_only_on_admin_dashboard(self):
        with fixture.application.app.app_context():
            for owner, days in [('Alice', 0), ('Bob', 1)]:
                db.session.add(Customer(name=f'Reminder {owner}', salesperson=owner,
                                        next_follow_up_date=date.today()-timedelta(days=days)))
            db.session.commit()
        sales = self.client.get('/').text
        self.assertIn('Reminder Alice', sales)
        self.assertNotIn('Reminder Bob', sales)
        self.assertNotIn('title="负责业务员"', sales)
        self.h.login('admin-test')
        admin = self.client.get('/').text
        for owner in ('Alice', 'Bob'):
            self.assertIn(f'Reminder {owner}', admin)
            self.assertIn(f'业务员</span>{owner}</span>', admin)
