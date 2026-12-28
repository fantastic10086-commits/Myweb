from datetime import date, datetime
from io import BytesIO
from types import SimpleNamespace
import unittest

from openpyxl import load_workbook
import security_smoke as fixture
from models import db, Payment, PI, FinanceReview
from payroll import month_orders, commission
from receipt_ownership import PIHandover, record_handover


class HandoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def test_transfer_split_backdate_and_second_transfer(self):
        app = fixture.application
        helper = fixture.SecuritySmokeTests()
        helper.setUp()
        helper.login('admin-test')
        customer = fixture.SecuritySmokeTests.alice_customer
        response = helper.client.post(f'/customers/{customer}/reassign', data={
            'salesperson': 'Bob', 'csrf_token': helper.token()})
        self.assertEqual(response.status_code, 302)
        with app.app.app_context():
            pi = PI.query.one()
            self.assertEqual(pi.salesperson, 'Bob')
            event = PIHandover.query.one()
            self.assertEqual(event.previous, 'Alice')
            event.transferred_at = datetime(2026, 12, 9, 18)
            record_handover(pi, 'Carol', datetime(2026, 12, 15))
            pi.salesperson = 'Carol'
            for amount, day, hour in [(10, 9, 20), (20, 10, 17), (30, 10, 19),
                                      (40, 11, 16), (50, 16, 16), (60, None, 19)]:
                receipt = Payment(pi_id=pi.id, amount=amount, performance_usd_rate=1,
                                  created_at=datetime(2026, 12, 9, hour))
                db.session.add(receipt)
                db.session.flush()
                if day:
                    db.session.add(FinanceReview(kind='payment', record_id=receipt.id,
                                                occurred_on=date(2026, 12, day)))
            db.session.commit()
            args = app.performance_receipts, date(2026, 12, 1), date(2026, 12, 31)
            orders = month_orders(*args)
            self.assertEqual({k: v[pi.id]['usd'] for k, v in orders.items()},
                             {'Alice': 30, 'Bob': 130, 'Carol': 50})
            slip = SimpleNamespace(confirmed=commission(list(orders['Alice'].values())))
            remaining = month_orders(*args, slips=[slip])
            self.assertEqual(set(remaining), {'Bob', 'Carol'})
        output = helper.client.get('/sales-stats?export=xlsx&sp=Bob&date_from=2026-12-01&date_to=2026-12-31')
        book = load_workbook(BytesIO(output.data))
        self.assertEqual(book.active['K5'].value, 130)
        self.assertEqual([book.active[f'C{i}'].value for i in range(2, 5)], ['Bob'] * 3)
        book.close()
