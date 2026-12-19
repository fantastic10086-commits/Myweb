"""Authenticated full-page payment editor checks against an isolated database."""
from datetime import date, datetime
from html.parser import HTMLParser
import json
import re
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from sqlalchemy import select
from werkzeug.security import generate_password_hash

import security_smoke as fixture
from models import Account, AuditLog, Customer, CustomerFile, FinanceReview, PI, Payment, User, db


application = fixture.application


class PageElements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = {}
        self.scripts = []
        self.script_data = {}
        self.current_script = None
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if attributes.get('id'):
            self.elements.setdefault(attributes['id'], []).append((tag, attributes))
        if tag == 'script':
            self.scripts.append(attributes)
            self.current_script = attributes.get('id')

    def handle_endtag(self, tag):
        if tag == 'script':
            self.current_script = None

    def handle_data(self, text):
        if self.current_script:
            self.script_data[self.current_script] = self.script_data.get(self.current_script, '') + text

    def one(self, element_id):
        elements = self.elements.get(element_id, [])
        if len(elements) != 1:
            raise AssertionError('{} occurs {} times'.format(element_id, len(elements)))
        return elements[0][1]


class PaymentPageTests(TestCase):
    @classmethod
    def setUpClass(cls):
        with application.app.app_context():
            password = generate_password_hash('PaymentPageTest123!')
            for name, role, salesperson in (
                    ('admin', 'admin', ''),
                    ('owner', 'salesperson', 'Payment page owner'),
                    ('other', 'salesperson', 'Payment page other')):
                username = 'payment-page-' + name
                db.session.add(User(account=username, username=username, password_hash=password,
                                    role=role, salesperson_name=salesperson, must_change_password=False))
            customer = Customer(name='Payment page buyer', salesperson='Payment page owner')
            account = Account(name='Payment page </script><script>unsafe()</script>', currency='USD')
            cls.pi_number = 'PI-PAYMENT-PAGE'
            pi = PI(pi_number=cls.pi_number, customer=customer, salesperson='Payment page owner',
                    currency='USD', total_amount=100, received_amount=25)
            deleted = PI(pi_number='PI-PAYMENT-PAGE-DELETED', customer=customer,
                         salesperson='Payment page owner', deleted_at=datetime.utcnow())
            db.session.add_all([pi, deleted, account])
            db.session.flush()
            payment = Payment(pi_id=pi.id, amount=25, fee=1.25, order_no='PAYMENT-PAGE-REF',
                              note='First line\nSecond line', attachment='page-receipt.png',
                              receiving_account_id=account.id, receiving_account_name=account.name,
                              receiving_account_currency='USD', performance_usd_rate=1,
                              performance_date=date(2026, 10, 20), created_at=datetime(2026, 11, 24, 5, 56))
            db.session.add(payment)
            db.session.flush()
            db.session.add(FinanceReview(kind='payment', record_id=payment.id,
                                        occurred_on=date(2026, 10, 20), checked=True))
            db.session.commit()
            cls.pi_id, cls.deleted_pi_id = pi.id, deleted.id
            cls.payment_id, cls.account_id = payment.id, account.id

    def setUp(self):
        self.client = application.app.test_client()
        self.path = '/pi/{}/payments'.format(self.pi_id)
        self.api_path = '/api/pi/{}/payments'.format(self.pi_id)

    def as_user(self, name):
        with application.app.app_context():
            user = User.query.filter_by(username='payment-page-' + name).one()
            uid, version = user.id, user.auth_version
        with self.client.session_transaction() as session:
            session['user_id'], session['auth_version'] = uid, version

    def page(self, return_to=None):
        response = self.client.get(self.path, query_string=(
            {'return_to': return_to} if return_to is not None else {}))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response, PageElements(response.get_data(as_text=True))

    def assert_return(self, page, filters):
        destination = urlsplit(page.one('paymentReturnLink')['href'])
        self.assertEqual((destination.scheme, destination.netloc, destination.path), ('', '', '/pi/list'))
        self.assertEqual(destination.fragment, 'pi-row-{}'.format(self.pi_id))
        self.assertEqual(parse_qs(destination.query, keep_blank_values=True), filters)

    def business_snapshot(self):
        with application.app.app_context():
            return {model.__tablename__: tuple(tuple(row) for row in db.session.execute(
                select(model.__table__).order_by(*model.__table__.primary_key)).all())
                for model in (PI, Payment, FinanceReview, Customer, CustomerFile, AuditLog)}

    def new_order(self):
        with application.app.app_context():
            customer = db.session.get(Customer, db.session.get(PI, self.pi_id).customer_id)
            pi = PI(pi_number='PI-PAGE-' + uuid4().hex, customer=customer,
                    salesperson='Payment page owner', currency='USD', total_amount=100)
            db.session.add(pi)
            db.session.commit()
            return pi.id, pi.version

    def token(self):
        response, _ = self.page()
        return re.search(r'<meta name="csrf-token" content="([^"]+)"',
                         response.get_data(as_text=True)).group(1)

    def page_target(self, pi_id, list_target=None):
        return '/pi/{}/payments'.format(pi_id) + ('?' + urlencode({'return_to': list_target})
                                                  if list_target is not None else '')

    def assert_payment_redirect(self, response, pi_id, expected_filters=None):
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        destination = urlsplit(response.location)
        self.assertEqual((destination.scheme, destination.netloc, destination.path),
                         ('', '', '/pi/{}/payments'.format(pi_id)))
        self.assertEqual(destination.fragment, '')
        query = parse_qs(destination.query, keep_blank_values=True)
        if expected_filters is None:
            self.assertEqual(query, {})
            return
        self.assertEqual(set(query), {'return_to'})
        returned_list = urlsplit(query['return_to'][0])
        self.assertEqual((returned_list.scheme, returned_list.netloc, returned_list.path),
                         ('', '', '/pi/list'))
        self.assertEqual(returned_list.fragment, 'pi-row-{}'.format(pi_id))
        self.assertEqual(parse_qs(returned_list.query, keep_blank_values=True), expected_filters)

    def payment_data(self, token):
        return {'csrf_token': token, 'received_on': '2026-10-21', 'received_amount': '5',
                'fee': '0', 'order_no': 'PAGE-' + uuid4().hex,
                'idempotency_key': uuid4().hex, 'receiving_account_id': str(self.account_id),
                'attachment': fixture.SecuritySmokeTests.image_upload(), 'note': 'New page payment'}

    def test_permissions_cover_page_and_its_payment_data(self):
        for path in (self.path, self.api_path):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(urlsplit(response.location).path, '/login')
        self.as_user('other')
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.assertEqual(self.client.get(self.api_path).status_code, 403)
        for name in ('owner', 'admin'):
            self.as_user(name)
            for prefix in ('/pi', '/api/pi'):
                self.assertEqual(self.client.get(prefix + '/999999999/payments').status_code, 404)
                self.assertEqual(self.client.get(prefix + '/{}/payments'.format(self.deleted_pi_id)).status_code, 404)

    def test_page_and_data_reads_do_not_change_financial_or_order_records(self):
        before = self.business_snapshot()
        for name in ('owner', 'admin'):
            self.as_user(name)
            with patch.object(application, 'receipt_performance_snapshot',
                              side_effect=AssertionError('GET must not recalculate receipt exchange rates')):
                response, page = self.page()
                data_response = self.client.get(self.api_path)
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.assertIn('no-store', data_response.headers['Cache-Control'])
            self.assertEqual(data_response.status_code, 200)
            data = data_response.get_json()
            self.assertEqual(data['pi_number'], self.pi_number)
            self.assertEqual(data['received'], 25)
            payment = data['payments'][0]
            self.assertEqual(payment['id'], self.payment_id)
            self.assertEqual(payment['received_on'], '2026-10-20')
            self.assertEqual(payment['registered_at'], '2026-11-24 13:56')
            self.assertEqual(payment['note'], 'First line\nSecond line')
            self.assertEqual(payment['fee'], 1.25)
            self.assertTrue(payment['has_attachment'])
            self.assertTrue(payment['revision'])
            self.assertEqual(page.one('paymentModal')['data-page'], 'true')
            self.assertEqual(page.one('paymentModal')['data-pi-id'], str(self.pi_id))
            self.assert_return(page, {'stage': ['']})
        self.assertEqual(self.business_snapshot(), before)

    def test_return_preserves_filters_and_sort_order_only(self):
        self.as_user('owner')
        filters = {'country': ['巴拉圭'], 'customer_name': ['Buyer & Sons'],
                   'salesperson': ['Payment page owner'], 'stage': [''],
                   'order_status': ['pending', 'partial'], 'date_from': ['2026-11-01'],
                   'payment_reference': ['1104/01'], 'international_freight': ['yes'],
                   'sort': ['updated_at'], 'direction': ['asc']}
        destination = '/pi/list?' + urlencode(dict(filters, next=['https://invalid.example'],
                                                  clear_filters=['1'], page=['99']), doseq=True) + '#untrusted'
        _, page = self.page(destination)
        self.assert_return(page, dict(filters, page=['99']))

    def test_external_malformed_and_non_list_return_urls_have_safe_fallback(self):
        self.as_user('owner')
        for destination in ('https://invalid.example/pi/list?country=China',
                            '//invalid.example/pi/list', '/login', '/pi/list/extra',
                            'https://[invalid', 'javascript:alert(1)', '/pi/list?next=https://invalid.example'):
            with self.subTest(destination=destination):
                _, page = self.page(destination)
                self.assert_return(page, {'stage': ['']})

    def test_standalone_page_and_dialog_share_form_controls(self):
        self.as_user('owner')
        _, page = self.page()
        listing_response = self.client.get('/pi/list', query_string={'pi_number': self.pi_number, 'stage': ''})
        self.assertEqual(listing_response.status_code, 200)
        modal = PageElements(listing_response.get_data(as_text=True))
        self.assertEqual(modal.one('paymentModal')['data-page'], 'false')
        self.assertIn('modal', modal.one('paymentModal')['class'].split())
        self.assertNotIn('modal', page.one('paymentModal')['class'].split())
        self.assertNotIn('paymentFullPageLink', page.elements)
        self.assertIn('paymentFullPageLink', modal.elements)
        for element_id in ('paymentForm', 'payHistory', 'payReceivedOn', 'payAccount', 'payOrderNo',
                           'payAmount', 'payFee', 'payAttachment', 'payNote', 'payAttachmentPreview'):
            self.assertEqual(page.one(element_id), modal.one(element_id), element_id)
        self.assertEqual(page.one('payReceivedOn').get('value', ''), '')
        self.assertIn('required', page.one('payReceivedOn'))
        self.assertEqual(page.one('paymentForm')['enctype'], 'multipart/form-data')
        self.assertIn('preparePaymentSubmit', page.one('paymentForm')['onsubmit'])
        for document in (page, modal):
            accounts = json.loads(document.script_data['paymentAccountsData'])
            account = next(account for account in accounts if account['id'] == self.account_id)
            self.assertEqual(account['name'], 'Payment page </script><script>unsafe()</script>')
            self.assertEqual(account['currency'], 'USD')

    def test_full_page_loads_shared_dependencies_once_in_usable_order(self):
        self.as_user('owner')
        _, page = self.page()
        paths = [urlsplit(script['src']).path for script in page.scripts if script.get('src')]
        dependencies = ['/static/lib/bootstrap.bundle.min.js', '/static/payment_edit.js',
                        '/static/payment_history.js', '/static/payment_panel.js', '/static/payment_live_check.js']
        for path in dependencies:
            self.assertEqual(paths.count(path), 1, path)
        self.assertEqual([paths.index(path) for path in dependencies],
                         sorted(paths.index(path) for path in dependencies))
        for script in page.scripts:
            if urlsplit(script.get('src', '')).path in dependencies:
                self.assertNotIn('async', script)
                self.assertNotIn('defer', script)

    def test_registration_success_and_validation_failures_return_to_full_page(self):
        self.as_user('owner')
        pi_id, _ = self.new_order()
        token = self.token()
        filters = {'country': ['巴拉圭'], 'customer_name': ['Buyer & Sons'],
                   'sort': ['updated_at'], 'direction': ['asc']}
        list_target = '/pi/list?' + urlencode(dict(filters, next=['https://invalid.example']), doseq=True)
        target = self.page_target(pi_id, list_target)
        payload = self.payment_data(token)
        payload['payment_return_to'] = target
        snapshot = dict(performance_usd_rate=1, performance_date=date(2026, 10, 21),
                        performance_reference_date='2026-10-21', performance_source='test')
        with patch.object(application, 'receipt_performance_snapshot', return_value=snapshot), \
                patch.object(application, '_dingtalk_report_webhook', return_value=''):
            response = self.client.post('/pi/{}/toggle-paid'.format(pi_id), data=payload)
        self.assert_payment_redirect(response, pi_id, filters)
        with application.app.app_context():
            payment = Payment.query.filter_by(pi_id=pi_id).one()
            self.assertEqual(payment.amount, 5)
            self.assertEqual(payment.note, 'New page payment')
            self.assertEqual(FinanceReview.query.filter_by(kind='payment', record_id=payment.id).one().occurred_on,
                             date(2026, 10, 21))
        for invalid in ({'received_on': ''}, {'received_on': 'invalid'},
                        {'received_amount': 'bad'}, {'received_amount': '0'},
                        {'received_amount': '500'}, {'note': 'x' * 201}):
            with self.subTest(invalid=invalid):
                payload = self.payment_data(token)
                payload.update(invalid, payment_return_to=target)
                before = self.business_snapshot()
                response = self.client.post('/pi/{}/toggle-paid'.format(pi_id), data=payload)
                self.assert_payment_redirect(response, pi_id, filters)
                self.assertEqual(self.business_snapshot(), before)

    def test_posted_return_target_cannot_leave_current_order_or_inject_list_actions(self):
        self.as_user('owner')
        token = self.token()
        pi_id, version = self.new_order()
        for target in ('https://invalid.example/pi/{}/payments'.format(pi_id),
                       '//invalid.example/pi/{}/payments'.format(pi_id),
                       'https://[invalid', '/pi/list', '', self.path,
                       self.page_target(pi_id, 'https://invalid.example/pi/list'),
                       self.page_target(pi_id, '/admin'),
                       self.page_target(pi_id, '/pi/list/extra')):
            for route, payload in (
                    ('toggle-paid', {'received_on': ''}),
                    ('advance-slip', {'version': version, 'action': 'upload'})):
                with self.subTest(target=target, route=route):
                    response = self.client.post('/pi/{}/{}'.format(pi_id, route), data=dict(
                        payload, csrf_token=token, payment_return_to=target),
                        headers={'Referer': 'https://invalid.example/untrusted'})
                    self.assert_payment_redirect(response, pi_id)
        target = self.page_target(pi_id, '/pi/list?next=https://invalid.example&clear_filters=1') + '&action=delete#bad'
        response = self.client.post('/pi/{}/toggle-paid'.format(pi_id), data={
            'csrf_token': token, 'received_on': '', 'payment_return_to': target})
        self.assert_payment_redirect(response, pi_id, {'stage': ['']})

    def test_advance_slip_submission_and_errors_return_to_page_with_saved_filters(self):
        self.as_user('owner')
        token = self.token()
        pi_id, version = self.new_order()
        filters = {'sort': ['total'], 'direction': ['desc'], 'payment_reference': ['Ref/1']}
        target = self.page_target(pi_id, '/pi/list?' + urlencode(filters, doseq=True))
        for invalid in ({'version': version, 'action': 'upload'},
                        {'version': version + 100, 'action': 'upload'},
                        {'version': version, 'action': 'invalid'},
                        {'version': version, 'action': 'upload', 'note': 'x' * 1001}):
            with self.subTest(invalid=invalid):
                before = self.business_snapshot()
                response = self.client.post('/pi/{}/advance-slip'.format(pi_id), data=dict(
                    invalid, csrf_token=token, payment_return_to=target))
                self.assert_payment_redirect(response, pi_id, filters)
                self.assertEqual(self.business_snapshot(), before)
        response = self.client.post('/pi/{}/advance-slip'.format(pi_id), data={
            'csrf_token': token, 'version': version, 'action': 'upload', 'payment_return_to': target,
            'attachment': fixture.SecuritySmokeTests.image_upload('advance.png'), 'note': 'Page advance slip'})
        self.assert_payment_redirect(response, pi_id, filters)
        with application.app.app_context():
            pi = db.session.get(PI, pi_id)
            self.assertEqual(pi.advance_slip['status'], 'pending')
            self.assertEqual(pi.advance_slip['note'], 'Page advance slip')
            version = pi.version
        denied = self.client.post('/pi/{}/advance-slip'.format(pi_id), data={
            'csrf_token': token, 'version': version, 'action': 'approve', 'payment_return_to': target})
        self.assertEqual(denied.status_code, 403)
        self.as_user('admin')
        approved = self.client.post('/pi/{}/advance-slip'.format(pi_id), data={
            'csrf_token': self.token(), 'version': version, 'action': 'approve', 'payment_return_to': target})
        self.assert_payment_redirect(approved, pi_id, filters)
        self.as_user('other')
        denied = self.client.post('/pi/{}/advance-slip'.format(pi_id), data={
            'csrf_token': token, 'version': version, 'action': 'upload', 'payment_return_to': target})
        self.assertEqual(denied.status_code, 403)

    def test_absent_page_return_field_preserves_original_modal_submit_behavior(self):
        self.as_user('owner')
        token = self.token()
        pi_id, version = self.new_order()
        payment = self.client.post('/pi/{}/toggle-paid'.format(pi_id), data={
            'csrf_token': token, 'received_on': ''})
        self.assertEqual(payment.location, '/pi/list')
        error = self.client.post('/pi/{}/advance-slip'.format(pi_id), data={
            'csrf_token': token, 'version': version, 'action': 'upload'})
        self.assertEqual(error.status_code, 400)
        saved = self.client.post('/pi/{}/advance-slip'.format(pi_id), data={
            'csrf_token': token, 'version': version, 'action': 'upload',
            'attachment': fixture.SecuritySmokeTests.image_upload('modal-advance.png')})
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(saved.location, '/pi/list?payment_status=slip_pending')
