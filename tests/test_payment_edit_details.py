"""Exercise historical receipt edits against an isolated database and uploads."""
import os
import unittest
import uuid
from datetime import date, datetime
from io import BytesIO
from unittest.mock import patch

import security_smoke as fixture
from models import Account, AuditLog, CustomerFile, FinanceReview, Payment, PI, PIItem, Product, db


class PaymentEditDetailsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()
        with fixture.application.app.app_context():
            usd = Account(name='Alternate USD', currency='USD')
            rmb = Account(name='RMB account', currency='RMB')
            db.session.add_all([usd, rmb])
            db.session.commit()
            cls.usd_account_id, cls.rmb_account_id = usd.id, rmb.id

    def setUp(self):
        self.h = fixture.SecuritySmokeTests()
        self.h.setUp()
        self.h.login('alice')
        with fixture.application.app.app_context():
            pi = PI(pi_number='PI-EDIT-' + uuid.uuid4().hex[:12], customer_id=self.h.alice_customer,
                    salesperson='Alice', currency='USD', exchange_rate=7, total_amount=100,
                    shipping_completed=True, shipping_date=date(2026, 11, 1), shipping_tracking_no='KEEP')
            db.session.add(pi)
            db.session.flush()
            db.session.add(PIItem(pi_id=pi.id, product_id=Product.query.first().id,
                                  quantity=1, unit_price=100, amount=100))
            self.old_filename = uuid.uuid4().hex + '.png'
            self.old_bytes = self.h.image_upload()[0].getvalue()
            self.old_path = os.path.join(fixture.application.app.config['UPLOAD_DIR'], self.old_filename)
            with open(self.old_path, 'wb') as old_file:
                old_file.write(self.old_bytes)
            ref = 'EDIT-' + uuid.uuid4().hex
            payment = Payment(pi_id=pi.id, amount=100, fee=0, order_no=ref, order_no_normalized=ref.casefold(),
                receiving_account_id=self.h.approved_account, receiving_account_name='Approved',
                receiving_account_currency='USD', attachment=self.old_filename, note='Original note',
                created_at=datetime(2026, 11, 2, 3), performance_date=date(2026, 11, 1),
                performance_usd_rate=1, performance_reference_date='2026-11-01', performance_source='USD原币')
            db.session.add(payment)
            db.session.flush()
            db.session.add(FinanceReview(kind='payment', record_id=payment.id, occurred_on=date(2026, 11, 1),
                                         checked=True, checked_by='admin-test', checked_at=datetime.utcnow()))
            fixture.application._recalculate_pi_payments(pi)
            db.session.commit()
            self.pi_id, self.pid, self.original_reference = pi.id, payment.id, ref
        self.url = '/api/pi/{}/payments/{}/edit'.format(self.pi_id, self.pid)
        self.headers = {'X-CSRFToken': self.h.token('/pi/list?stage=&transition=')}

    def history(self):
        return self.h.client.get('/api/pi/{}/payments'.format(self.pi_id)).get_json()

    def payload(self, **fields):
        data = dict(reason='更正凭证及登记内容', revision=self.history()['payments'][0]['revision'])
        data.update(fields)
        return data

    def post(self, **fields):
        return self.h.client.post(self.url, json=self.payload(**fields), headers=self.headers)

    def test_all_registration_fields_and_audit_are_updated(self):
        new_reference = ' UPDATED ' + uuid.uuid4().hex
        with patch.object(fixture.application, 'receipt_performance_snapshot', side_effect=AssertionError('rate stays frozen')):
            response = self.post(amount=90, fee=10, received_on='2026-11-01', order_no=new_reference,
                                 receiving_account_id=self.usd_account_id, note='尾款\n手续费由我方承担')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.json['shipping_payment_shortfall'])
        history = self.history()
        self.assertTrue(history['pi_number'].startswith('PI-EDIT-'))
        self.assertTrue(history['shipping_has_records'])
        self.assertTrue(all(a['currency'] == 'USD' for a in history['receiving_accounts']))
        self.assertIn(self.usd_account_id, [a['id'] for a in history['receiving_accounts']])
        payment = history['payments'][0]
        self.assertEqual(payment['amount'], 90)
        self.assertEqual(payment['fee'], 10)
        self.assertEqual(payment['receiving_account_name'], 'Alternate USD')
        self.assertEqual(payment['note'], '尾款\n手续费由我方承担')
        self.assertEqual(payment['order_no'], new_reference.strip())
        changes = {c['label']: c for c in payment['edits'][0]['changes']}
        self.assertEqual(changes['备注']['before'], 'Original note')
        self.assertEqual(changes['到账账户']['after'], 'Alternate USD')
        with fixture.application.app.app_context():
            saved = db.session.get(Payment, self.pid)
            self.assertEqual(saved.order_no_normalized, ''.join(new_reference.split()).casefold())
            self.assertEqual(saved.attachment, self.old_filename)
            self.assertFalse(FinanceReview.query.filter_by(kind='payment', record_id=self.pid).one().checked)
            self.assertEqual(saved.pi.shipping_tracking_no, 'KEEP')

    def test_omitted_fields_and_legacy_missing_date_are_preserved(self):
        with fixture.application.app.app_context():
            review = FinanceReview.query.filter_by(kind='payment', record_id=self.pid).one()
            review.occurred_on = None
            payment = db.session.get(Payment, self.pid)
            payment.receiving_account_id = None
            payment.performance_date = date(2026, 11, 2)
            db.session.commit()
        with patch.object(fixture.application, 'receipt_performance_snapshot', side_effect=AssertionError('no financial edit')):
            response = self.post(note='')
        self.assertEqual(response.status_code, 200, response.data)
        payment = self.history()['payments'][0]
        self.assertEqual(payment['note'], '')
        self.assertEqual(payment['received_on'], '')
        self.assertEqual(payment['amount'], 100)
        self.assertEqual(payment['order_no'], self.original_reference)
        self.assertEqual(payment['receiving_account_name'], 'Approved')
        self.assertEqual(payment['created_at'], '2026-11-02 03:00')
        with fixture.application.app.app_context():
            self.assertEqual(db.session.get(Payment, self.pid).attachment, self.old_filename)

    def test_replacement_receipts_are_archived_audited_and_protected(self):
        from PIL import Image
        new_image = BytesIO()
        Image.new('RGB', (5, 6), '#123456').save(new_image, format='PNG')
        new_bytes = new_image.getvalue()
        new_image.seek(0)
        response = self.h.client.post(self.url, data=dict(self.payload(note='新凭证'), attachment=(new_image, 'replacement.png')),
                                      headers=self.headers, content_type='multipart/form-data')
        self.assertEqual(response.status_code, 200, response.data)
        event = self.history()['payments'][0]['edits'][0]
        before_url, after_url = event['before_attachment_url'], event['after_attachment_url']
        self.assertTrue(before_url)
        self.assertTrue(after_url)
        self.assertEqual(self.h.client.get(before_url).data, self.old_bytes)
        self.assertEqual(self.h.client.get(after_url).data, new_bytes)
        self.assertEqual(self.h.client.get('/payments/{}/attachment'.format(self.pid)).data, new_bytes)
        self.assertEqual(self.h.client.get(before_url + '&thumbnail=1').status_code, 200)
        with open(self.old_path, 'rb') as old_file:
            self.assertEqual(old_file.read(), self.old_bytes)
        with fixture.application.app.app_context():
            files = CustomerFile.query.filter_by(pi_id=self.pi_id, note='回款凭证').all()
            self.assertEqual(len(files), 2)
        self.assertEqual(self.h.client.get(before_url.replace('version=before', 'version=wrong')).status_code, 404)
        self.assertEqual(self.h.client.get('/payments/{}/attachment?edit_id=999999&version=before'.format(self.pid)).status_code, 404)
        self.assertIn('no-store', self.h.client.get(before_url).headers['Cache-Control'])
        self.h.login('bob')
        self.assertEqual(self.h.client.get(before_url).status_code, 403)
        self.assertEqual(self.h.client.get(after_url).status_code, 403)
        self.h.login('admin-test')
        self.assertEqual(self.h.client.get(before_url).status_code, 200)

    def test_invalid_details_do_not_mutate_record(self):
        invalid_fields = [dict(order_no=' '), dict(order_no='x' * 201), dict(note='x' * 201),
            dict(fee=-1), dict(fee='NaN'), dict(fee=1.001), dict(receiving_account_id=self.rmb_account_id),
            dict(receiving_account_id=999999), dict(receiving_account_id='invalid'), dict(received_on=''),
            dict(reason=''), dict(amount=101)]
        revision = self.history()['payments'][0]['revision']
        for fields in invalid_fields:
            response = self.post(**fields)
            self.assertEqual(response.status_code, 400, (fields, response.data))
            self.assertEqual(self.history()['payments'][0]['revision'], revision)
        response = self.h.client.post(self.url, json=['invalid'], headers=self.headers)
        self.assertEqual(response.status_code, 400)

    def test_duplicate_reference_is_checked_globally_and_current_reference_is_allowed(self):
        reference = 'DUPLICATE-' + uuid.uuid4().hex
        with fixture.application.app.app_context():
            db.session.add(Payment(pi_id=self.h.alice_pi, amount=1, order_no=reference,
                                   order_no_normalized=reference.casefold()))
            db.session.commit()
        response = self.post(order_no=' ' + reference.lower() + ' ')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('流水号', response.json['error'])
        self.assertEqual(self.post(order_no=self.original_reference, note='保留原流水号').status_code, 200)

    def test_invalid_images_preserve_original_and_leave_no_uploads(self):
        upload_dir = fixture.application.app.config['UPLOAD_DIR']
        filenames = set(os.listdir(upload_dir))
        for image_data, filename in [(b'not an image', 'bad.png'), (b'', 'empty.png'),
                                      (b'x' * (12 * 1024 * 1024 + 1), 'large.png'), (b'data', 'bad.pdf')]:
            response = self.h.client.post(self.url, data=dict(self.payload(note='不得保存'),
                attachment=(BytesIO(image_data), filename)), headers=self.headers, content_type='multipart/form-data')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertEqual(set(os.listdir(upload_dir)), filenames)
            self.assertEqual(self.history()['payments'][0]['note'], 'Original note')

    def test_failed_save_removes_new_receipt_and_keeps_old(self):
        upload_dir = fixture.application.app.config['UPLOAD_DIR']
        filenames = set(os.listdir(upload_dir))
        payload = dict(self.payload(note='不能保存'), attachment=self.h.image_upload('new.png'))
        with patch.object(fixture.application.db.session, 'commit', side_effect=fixture.application.StaleDataError('conflict')):
            response = self.h.client.post(self.url, data=payload, headers=self.headers, content_type='multipart/form-data')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(set(os.listdir(upload_dir)), filenames)
        self.assertEqual(self.history()['payments'][0]['note'], 'Original note')
        with fixture.application.app.app_context():
            self.assertEqual(db.session.get(Payment, self.pid).attachment, self.old_filename)
            self.assertEqual(AuditLog.query.filter_by(entity_type='payment', entity_id=self.pid, action='update').count(), 0)

    def test_date_change_reprices_but_failed_rate_lookup_keeps_record(self):
        snapshot = dict(performance_usd_rate=1, performance_date=date(2026, 10, 15),
                        performance_reference_date='2026-10-15', performance_source='USD原币')
        payload = self.payload(received_on='2026-10-15', note='日期更正', amount=80)
        with patch.object(fixture.application, 'receipt_performance_snapshot', side_effect=ValueError('offline')):
            response = self.h.client.post(self.url, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.history()['payments'][0]['note'], 'Original note')
        with patch.object(fixture.application, 'receipt_performance_snapshot', return_value=snapshot) as quote:
            response = self.h.client.post(self.url, json=payload, headers=self.headers)
            quote.assert_called_once_with('USD', date(2026, 10, 15))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.json['shipping_payment_shortfall'])
        self.assertEqual(self.history()['payments'][0]['received_on'], '2026-10-15')


if __name__ == '__main__':
    unittest.main()
