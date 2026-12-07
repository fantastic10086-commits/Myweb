"""Verify that committed order actions appear in the customer's timeline."""
import json
import re
import unittest
import uuid
from datetime import date
from unittest.mock import patch

import security_smoke as fixture
from models import Customer, CustomerFollowUp, PI, Procurement, Product, Supplier, db

application = fixture.application


class CustomerActivityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def setUp(self):
        self.helper = fixture.SecuritySmokeTests()
        self.helper.setUp()
        self.client = self.helper.client
        self.helper.login('alice')
        with application.app.app_context():
            customer = Customer(name='Test timeline customer', salesperson='Alice',
                                follow_up_status='waiting_reply', next_follow_up_date=date(2027, 1, 5))
            db.session.add(customer)
            db.session.commit()
            self.customer_id = customer.id
        self.path = f'/customers/{self.customer_id}'
        self.token = self.helper.token(self.path)

    def activity_count(self, event_type):
        with application.app.app_context():
            return CustomerFollowUp.query.filter_by(customer_id=self.customer_id, event_type=event_type).count()

    def test_order_milestones_and_retries(self):
        page = self.client.get('/pi/create').text
        submission = re.search(r'name="pi_submission_token" value="([^"]+)"', page).group(1)
        with application.app.app_context():
            product_id = Product.query.first().id
        create = dict(csrf_token=self.token, pi_submission_token=submission, customer_id=self.customer_id,
                      salesperson='Alice', notes='Timeline fixture', account_id=self.helper.approved_account,
                      currency='USD', exchange_rate='7', price_terms='FOB', product_order='1',
                      selected_1='on', row_product_1=product_id, qty_1='1', unit_price_1='10')
        with patch.object(application, '_generate_default_pi_documents', side_effect=RuntimeError('test failure')):
            self.assertEqual(self.client.post('/pi/create', data=create).status_code, 200)
        self.assertEqual(self.activity_count('pi_created'), 0)
        with patch.object(application, '_generate_default_pi_documents', return_value=('demo.pdf', 'demo.xlsx')):
            response = self.client.post('/pi/create', data=create)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.client.post('/pi/create', data=create).location, response.location)
        self.assertEqual(self.activity_count('pi_created'), 1)

        pi_id = int(response.location.rsplit('/', 1)[-1])
        order_no = uuid.uuid4().hex

        def pay():
            return self.client.post(f'/pi/{pi_id}/toggle-paid', data={
                'received_on': date.today().isoformat(), 'received_amount': '10', 'fee': '0',
                'order_no': order_no,
                'receiving_account_id': self.helper.approved_account, 'csrf_token': self.token,
                'idempotency_key': 't' * 32, 'attachment': self.helper.image_upload('receipt.png'),
            })
        with patch.object(application, '_dingtalk_report_webhook', return_value=None):
            self.assertEqual(pay().status_code, 302)
            self.assertEqual(pay().status_code, 302)
        self.assertEqual(self.activity_count('payment_recorded'), 1)

        with application.app.app_context():
            pi = db.session.get(PI, pi_id)
            supplier = Supplier(name='Timeline supplier')
            db.session.add(Procurement(pi=pi, pi_item=pi.items[0], supplier=supplier,
                                       quantity=1, unit_price=5, total=5))
            db.session.commit()
        self.client.get('/logout')
        self.helper.login('admin-test')
        token = self.helper.token(self.path)
        headers = {'X-CSRFToken': token}
        for _ in range(2):
            self.assertEqual(self.client.post(f'/api/procurement/{pi_id}/confirm', headers=headers).status_code, 200)
        self.assertEqual(self.activity_count('procurement_confirmed'), 1)

        def dispatch(action, step, **values):
            current = self.client.get(f'/api/pi/{pi_id}/shipping-record').json
            payload = dict(token=str(uuid.uuid4()), version=current['version'], action=action, step=step,
                           freight_forwarder='客户货代', customs_required=False, **values)
            return {'payload': json.dumps(payload)}

        dispatch_url = f'/api/pi/{pi_id}/dispatch'
        self.assertEqual(self.client.post(dispatch_url, data=dispatch('save', 'forwarder'), headers=headers).status_code, 200)
        self.assertEqual(self.client.post(dispatch_url, data=dispatch('confirm_no_expenses', 'expenses'), headers=headers).status_code, 200)
        self.assertEqual(self.activity_count('shipment_recorded'), 0)
        shipped = dispatch('complete', 'shipping', new_batch=True, final_batch=True,
                           shipping_date='2026-12-05', tracking_no='TEST-TRACK-1')
        self.assertEqual(self.client.post(dispatch_url, data=shipped, headers=headers).status_code, 200)
        self.assertEqual(self.client.post(dispatch_url, data=shipped, headers=headers).status_code, 200)
        self.assertEqual(self.activity_count('shipment_recorded'), 1)

        for _ in range(2):
            self.assertEqual(self.client.post(self.path + '/reassign', data={
                'salesperson': 'Bob', 'csrf_token': token,
            }).status_code, 302)
        self.assertEqual(self.activity_count('customer_reassigned'), 1)
        html = self.client.get(self.path).text
        self.assertEqual(html.count('>系统自动</span>'), 5)
        self.assertIn('实收 USD 10.00', html)
        self.assertIn('第 1 批已发货（整单已发货）', html)
        self.assertIn('物流单号 TEST-TRACK-1', html)
        self.assertIn(
            f'href="/pi/{pi_id}" target="_blank" rel="noopener" '
            'class="small d-inline-block mt-1">查看 PI</a>', html,
        )
        with application.app.app_context():
            customer = db.session.get(Customer, self.customer_id)
            self.assertEqual(customer.follow_up_status, 'waiting_reply')
            self.assertEqual(customer.next_follow_up_date, date(2027, 1, 5))
            self.assertIsNone(customer.last_follow_up_at)

    def test_timeline_respects_pi_visibility(self):
        with application.app.app_context():
            restricted_pi = PI(pi_number='TEST-TIMELINE-PRIVATE', customer_id=self.customer_id, salesperson='Bob')
            db.session.add(restricted_pi)
            db.session.flush()
            db.session.add_all([
                CustomerFollowUp(customer_id=self.customer_id, pi_id=restricted_pi.id,
                                 event_type='payment_recorded', content='Restricted payment detail USD 96.72'),
                CustomerFollowUp(customer_id=self.customer_id, content='Manual message'),
            ])
            db.session.commit()
        html = self.client.get(self.path).text
        self.assertIn('Manual message', html)
        self.assertNotIn('Restricted payment detail', html)
        self.client.get('/logout')
        self.helper.login('admin-test')
        self.assertIn('Restricted payment detail USD 96.72', self.client.get(self.path).text)
