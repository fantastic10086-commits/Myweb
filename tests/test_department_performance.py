"""The current team's ranking never broadens receipt or Excel access."""
from datetime import date, datetime
from io import BytesIO
import unittest

from openpyxl import load_workbook

import security_smoke as fixture
from models import AuditLog, Department, DepartmentMember, FinanceReview, Payment, PI, User, db

application = fixture.application


class DepartmentPerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()
        with application.app.app_context():
            cls.department_id = Department.query.filter_by(name='外贸部').one().id
            other = Department(name='国内部')
            db.session.add(other)
            db.session.flush()
            cls.other_id = other.id
            cls.alice = User.query.filter_by(username='alice').one().id
            cls.bob = User.query.filter_by(username='bob').one().id
            extra = [
                User(account='former-login', username='Former Member', salesperson_name='Former',
                     password_hash='fixture', must_change_password=False),
                User(account='outsider-login', username='Outsider', salesperson_name='Outsider',
                     password_hash='fixture', must_change_password=False),
                User(account='operations-login', username='Operations', salesperson_name='',
                     password_hash='fixture', must_change_password=False),
                User(account='duplicate-login', username='Duplicate', salesperson_name='Bob',
                     password_hash='fixture', must_change_password=False),
                User(account='zero-login', username='Zero', salesperson_name='Zero Sales',
                     password_hash='fixture', must_change_password=False),
            ]
            db.session.add_all(extra)
            db.session.flush()
            former, outsider, operations, duplicate, zero = extra
            cls.outsider, cls.operations, cls.duplicate = outsider.id, operations.id, duplicate.id
            for user_id, department_id, name, start, end in [
                (cls.alice, cls.department_id, 'Alice', date(2025, 2, 1), None),
                (cls.bob, cls.department_id, 'Bob', date(2025, 2, 10), None),
                (zero.id, cls.department_id, 'Zero Sales', date(2025, 2, 10), None),
                (former.id, cls.department_id, 'Former', date(2025, 2, 1), date(2025, 3, 1)),
                (outsider.id, cls.other_id, 'Outsider', date(2025, 2, 1), None),
            ]:
                db.session.add(DepartmentMember(user_id=user_id, department_id=department_id,
                                                salesperson_name=name, starts_on=start, ends_on=end))
            for owner, number, arrived, amount, rate, deleted in [
                ('Alice', 'TEAM-ALICE', date(2025, 2, 1), 100, 1, False),
                ('Alice', 'TEAM-ALICE-OLD', date(2025, 1, 31), 7, 1, False),
                ('Bob', 'TEAM-BOB', date(2025, 2, 10), 300, .5, False),
                ('Bob', 'TEAM-BOB-OLD', date(2025, 2, 9), 999, 1, False),
                ('Bob', 'TEAM-BOB-FALLBACK', None, 25, 1, False),
                ('Bob', 'TEAM-BOB-DELETED', date(2025, 2, 12), 999, 1, True),
                ('Former', 'TEAM-FORMER', date(2025, 2, 28), 39, 1, False),
                ('Former', 'TEAM-FORMER-AFTER', date(2025, 3, 1), 999, 1, False),
                ('Outsider', 'TEAM-OUTSIDER', date(2025, 2, 12), 81, 1, False),
            ]:
                pi = PI(pi_number=number, salesperson=owner, currency='USD', total_amount=1000,
                        customer_id=(fixture.SecuritySmokeTests.alice_customer if owner == 'Alice'
                                     else fixture.SecuritySmokeTests.bob_customer))
                db.session.add(pi)
                db.session.flush()
                payment = Payment(pi_id=pi.id, amount=amount, performance_usd_rate=rate,
                                  order_no=number + '-FLOW',
                                  created_at=datetime(2025, 2, 9, 17),
                                  deleted_at=datetime(2025, 2, 15) if deleted else None)
                db.session.add(payment)
                db.session.flush()
                if arrived:
                    db.session.add(FinanceReview(kind='payment', record_id=payment.id, occurred_on=arrived))
            db.session.commit()

    def setUp(self):
        self.helper = fixture.SecuritySmokeTests()
        self.helper.setUp()
        self.client = self.helper.client
        self.filters = {'department': self.department_id, 'date_from': '2025-01-01', 'date_to': '2025-03-31'}

    def login_id(self, user_id):
        with application.app.app_context():
            version = db.session.get(User, user_id).auth_version
        with self.client.session_transaction() as state:
            state['user_id'], state['auth_version'] = user_id, version

    def excel(self, **filters):
        response = self.client.get('/sales-stats', query_string={**self.filters, **filters, 'export': 'xlsx'})
        self.assertEqual(response.status_code, 200)
        return load_workbook(BytesIO(response.data))

    def test_admin_filter_and_excel_use_current_roster_and_receipt_dates(self):
        self.helper.login('admin-test')
        page = self.client.get('/sales-stats', query_string=self.filters).text
        for value in ('$1281.00', 'TEAM-ALICE-OLD-FLOW', 'TEAM-BOB-OLD-FLOW', 'Zero Sales', '客户数'):
            self.assertIn(value, page)
        for number in ('TEAM-BOB-DELETED', 'TEAM-FORMER', 'TEAM-OUTSIDER'):
            self.assertNotIn(number, page)
        book = self.excel(sp='Bob')
        rows = list(book.active.values)[1:-1]
        self.assertEqual({row[0] for row in rows}, {'TEAM-BOB', 'TEAM-BOB-FALLBACK', 'TEAM-BOB-OLD'})
        self.assertEqual(dict(book['筛选说明'].values)['部门'], '外贸部')

    def test_peer_lands_on_original_team_ranking_with_own_details_and_export(self):
        self.helper.login('alice')
        filters = {key: value for key, value in self.filters.items() if key != 'department'}
        page = self.client.get('/sales-stats', query_string={**filters, 'sp': 'Bob'})
        self.assertTrue(page.cache_control.private)
        self.assertTrue(page.cache_control.no_store)
        for value in ('回款排名（全款和部分回款）', '外贸部', '$1174.00', '$107.00', '$1281.00',
                      'TEAM-ALICE-OLD-FLOW', '我的实际到账明细', 'Zero Sales', '$0.00'):
            self.assertIn(value, page.text)
        for value in ('TEAM-BOB', 'Bob Customer', 'TEAM-FORMER', 'Former Member', 'TEAM-OUTSIDER',
                      'salesperson=Bob', '客户数', '有回款的 PI 数量', '成员业绩', 'id="salesDepartment"'):
            self.assertNotIn(value, page.text)
        self.assertLess(page.text.index('$1174.00'), page.text.index('$107.00'))
        rows = list(self.excel(sp='Bob').active.values)[1:-1]
        self.assertEqual([row[0] for row in rows], ['TEAM-ALICE', 'TEAM-ALICE-OLD'])
        self.assertEqual(self.client.get('/admin/departments/').status_code, 403)
        self.assertEqual(self.client.get('/sales-stats', query_string={
            'department': self.other_id, 'export': 'xlsx',
        }).status_code, 403)
        fallback = self.client.get('/sales-stats', query_string={'department': self.other_id}, follow_redirects=True)
        self.assertNotIn('TEAM-OUTSIDER', fallback.text)
        self.assertIn('$1174.00', fallback.text)
        cleared = self.client.get('/sales-stats?clear_filters=1', follow_redirects=True)
        self.assertIn('$1281.00', cleared.text)

    def test_department_management_checks_overlap_and_keeps_history(self):
        self.helper.login('admin-test')
        root = f'/admin/departments/{self.department_id}'
        other = f'/admin/departments/{self.other_id}'
        csrf = self.helper.token(root)
        self.assertEqual(self.client.post(root+'/members', data={
            'user_id': self.operations, 'starts_on': '2025-01-01',
        }).status_code, 400)
        self.client.post(root+'/members', data={
            'user_id': [self.duplicate, self.operations], 'starts_on': '2025-02-10', 'csrf_token': csrf,
        })
        with application.app.app_context():
            self.assertFalse(DepartmentMember.query.filter(DepartmentMember.user_id.in_(
                [self.duplicate, self.operations])).count())
        self.client.post(root+'/members', data={
            'user_id': self.operations, 'starts_on': '2025-02-10', 'csrf_token': csrf,
        })
        with application.app.app_context():
            member_id = DepartmentMember.query.filter_by(user_id=self.operations).one().id
        self.client.post(root+f'/members/{member_id}/end', data={
            'ends_on': '2025-03-01', 'csrf_token': csrf,
        })
        self.client.post(other+'/members', data={
            'user_id': self.operations, 'starts_on': '2025-03-01', 'csrf_token': csrf,
        })
        with application.app.app_context():
            first = db.session.get(DepartmentMember, member_id)
            self.assertEqual(first.ends_on, date(2025, 3, 1))
            self.assertEqual(DepartmentMember.query.filter_by(user_id=self.operations).count(), 2)
            self.assertEqual(AuditLog.query.filter_by(entity_type='department_member', entity_id=member_id).count(), 2)
        self.login_id(self.operations)
        self.assertEqual(self.client.get('/sales-stats', query_string={
            'department': self.department_id, 'export': 'xlsx',
        }).status_code, 403)
        page = self.client.get('/sales-stats', query_string={**self.filters, 'department': self.other_id})
        self.assertNotIn('$81.00', page.text)
        self.assertNotIn('成员业绩', page.text)
        self.assertNotIn('TEAM-OUTSIDER', page.text)
        self.assertEqual(list(self.excel(department=self.other_id).active.values)[1:-1], [])


if __name__ == '__main__':
    unittest.main()
