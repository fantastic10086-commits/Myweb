from datetime import date, datetime
import unittest

import security_smoke as fixture
from models import Customer, PI, Payment, FinanceReview, db
from sales_analysis import summarize


class AnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()
        with fixture.application.app.app_context():
            pi = PI.query.one()
            pi.customer.country = 'Brazil'
            other = PI(pi_number='B-02', salesperson='Bob',
                       customer_id=fixture.SecuritySmokeTests.bob_customer)
            db.session.add(other)
            db.session.flush()
            payment = Payment(pi_id=pi.id, amount=200, performance_usd_rate=1.25,
                              created_at=datetime(2023, 2, 1))
            db.session.add_all([
                payment,
                Payment(pi_id=pi.id, amount=50, created_at=datetime(2024, 3, 31, 17)),
                Payment(pi_id=other.id, amount=100, created_at=datetime(2024, 4, 2)),
                Payment(pi_id=pi.id, amount=300, deleted_at=datetime.utcnow()),
            ])
            db.session.flush()
            db.session.add(FinanceReview(kind='payment', record_id=payment.id,
                                         occurred_on=date(2024, 3, 31)))
            db.session.commit()

    def setUp(self):
        self.h = fixture.SecuritySmokeTests()
        self.h.setUp()
        self.client = self.h.client
        self.h.login('admin-test')

    def test_report(self):
        response = self.client.get('/admin/analysis?date_from=2024-03-31&date_to=2024-04-02&unit=quarter')
        self.assertEqual(response.status_code, 200)
        for text in ('400.00', '300.00', '75.0%', '2024 Q1', '2024 Q2', '巴西', '未填写', 'Bob Customer'):
            self.assertIn(text, response.text)
        with fixture.application.app.app_context():
            query, _ = fixture.application.performance_receipts()
            result = summarize(query, 'month', '', '')
            self.assertEqual(len(result['total'].orders), 2)
            self.assertEqual(result['market_count'], 1)
            self.assertEqual(result['total'].receipts, 3)

    def test_filters(self):
        page = self.client.get('/admin/analysis?date_from=&date_to=2024-03-31&country=Brazil&sp=Alice')
        self.assertIn('250.00', page.text)
        self.assertNotIn('Bob Customer', page.text)
        self.assertIn('没有回款记录', self.client.get('/admin/analysis?date_from=2025-01-01').text)
        self.assertEqual(self.client.get('/admin/analysis?date_from=2024-03-01&date_to=2024-01-01').status_code, 302)

    def test_admin_only(self):
        self.assertIn('分析中心', self.client.get('/').text)
        self.h.login('alice')
        self.assertNotIn('分析中心', self.client.get('/').text)
        self.assertEqual(self.client.get('/admin/analysis').status_code, 403)
