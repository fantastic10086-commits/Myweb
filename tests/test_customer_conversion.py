"""Persist cumulative-deal classification without overwriting chosen categories."""
import json
import os
import re
import unittest
import uuid
from datetime import date, datetime
from io import BytesIO

from openpyxl import Workbook

import security_smoke as fixture
from customer_classification import promote_customer_with_deal, reconcile_customer_types
from customer_history import HEADERS, history_values
from models import AuditLog, Customer, CustomerType, Payment, PI, db


application = fixture.application


class CustomerConversionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()

    def setUp(self):
        self.helper = fixture.SecuritySmokeTests()
        self.helper.setUp()
        self.helper.login('admin-test')
        self.client = self.helper.client
        self.prefix = 'CONVERSION-' + uuid.uuid4().hex
        self.customer_ids = []
        self.custom_type_ids = []
        self.preview_paths = []
        with application.app.app_context():
            self.types = {
                row.code: row.id for row in CustomerType.query.filter(
                    CustomerType.code.isnot(None)
                ).all()
            }

    def tearDown(self):
        with application.app.app_context():
            db.session.rollback()
            for customer_id in self.customer_ids:
                customer = db.session.get(Customer, customer_id)
                if customer:
                    db.session.delete(customer)
            if self.customer_ids:
                AuditLog.query.filter(
                    AuditLog.entity_type == 'customer',
                    AuditLog.entity_id.in_(self.customer_ids),
                ).delete(synchronize_session=False)
            db.session.flush()
            for type_id in self.custom_type_ids:
                customer_type = db.session.get(CustomerType, type_id)
                if customer_type:
                    db.session.delete(customer_type)
            db.session.commit()
        for path in self.preview_paths:
            if os.path.exists(path):
                os.remove(path)

    def customer(self, suffix='', code='potential', **values):
        with application.app.app_context():
            fields = dict(
                name=self.prefix + suffix,
                salesperson='Alice',
                contact_person='Test contact',
                customer_type_id=self.types[code],
                priority_level=code if code in ('key', 'invalid') else 'normal',
            )
            fields.update(values)
            customer = Customer(**fields)
            db.session.add(customer)
            db.session.commit()
            self.customer_ids.append(customer.id)
            return customer.id

    def conversion_logs(self, customer_id):
        return AuditLog.query.filter(
            AuditLog.entity_type == 'customer',
            AuditLog.entity_id == customer_id,
            AuditLog.summary.contains('自动归类'),
        ).order_by(AuditLog.id).all()

    def history_post(self, customer_id, amount, version=None):
        if version is None:
            with application.app.app_context():
                version = db.session.get(Customer, customer_id).version
        path = f'/customers/{customer_id}/history'
        return self.client.post(path, data={
            'csrf_token': self.helper.token(path),
            'version': version,
            'historical_deal_usd': amount,
            'historical_deal_cutoff': '2026-09-17',
            'historical_deal_note': 'Legacy USD orders',
            'exclude_system_orders': '1',
        })

    def import_preview(self, rows):
        workbook = Workbook()
        workbook.active.title = '历史成交额'
        workbook.active.append(list(HEADERS))
        for row in rows:
            workbook.active.append(row)
        output = BytesIO()
        workbook.save(output)
        workbook.close()
        output.seek(0)
        response = self.client.post('/customers/history/import', data={
            'csrf_token': self.helper.token('/customers/history/import'),
            'file': (output, 'conversion-history.xlsx'),
        })
        self.assertEqual(response.status_code, 200)
        match = re.search(r'name="preview_token" value="([a-f0-9]+)"', response.text)
        self.assertIsNotNone(match, response.text)
        token = match.group(1)
        self.preview_paths.append(application._history_preview_path(token))
        return token

    def import_confirm(self, token):
        return self.client.post('/customers/history/import', data={
            'csrf_token': self.helper.token('/customers/history/import'),
            'action': 'confirm',
            'preview_token': token,
            'exclude_system_orders': '1',
        })

    def test_history_only_promotes_persisted_type_and_visible_filters(self):
        customer_id = self.customer()
        with application.app.app_context():
            old_version = db.session.get(Customer, customer_id).version
        self.helper.login('alice')
        response = self.history_post(customer_id, '1234.56')
        self.assertEqual(response.status_code, 302, response.text)
        with application.app.app_context():
            customer = db.session.get(Customer, customer_id)
            self.assertEqual(customer.customer_type_id, self.types['converted'])
            self.assertEqual(customer.customer_type_option.code, 'converted')
            self.assertEqual(customer.customer_type, 'converted')
            self.assertEqual(customer.total_deal_usd, 0)
            self.assertEqual(customer.cumulative_deal_usd, 1234.56)
            self.assertEqual(customer.historical_deal_cutoff, date(2026, 9, 17))
            self.assertEqual(customer.version, old_version + 1)
            payload = customer.to_dict()
            self.assertEqual(payload['customer_type_id'], self.types['converted'])
            self.assertEqual(payload['customer_type_name'], customer.customer_type_option.name)
            self.assertEqual(payload['cumulative_deal_usd'], 1234.56)
            logs = self.conversion_logs(customer_id)
            self.assertEqual(len(logs), 1)
            self.assertEqual((logs[0].action, logs[0].username), ('update', 'alice'))
            self.assertEqual(json.loads(logs[0].before_json)['customer_type_id'], self.types['potential'])
            self.assertEqual(json.loads(logs[0].after_json)['customer_type_id'], self.types['converted'])
            type_name = customer.customer_type_label
        detail = self.client.get(f'/customers/{customer_id}')
        self.assertEqual(detail.status_code, 200)
        self.assertIn(f'bg-success">{type_name}</span>', detail.text)
        for category in ('converted', str(self.types['converted'])):
            listing = self.client.get('/customers', query_string={
                'search': self.prefix, 'customer_type': category, 'deal_min': 1000,
            })
            self.assertEqual(listing.status_code, 200)
            self.assertIn(f'id="customer-row-{customer_id}"', listing.text)
            self.assertIn('$1234.56', listing.text)
        potential = self.client.get('/customers', query_string={
            'search': self.prefix, 'customer_type': self.types['potential'],
        })
        self.assertNotIn(f'id="customer-row-{customer_id}"', potential.text)
        self.helper.login('bob')
        self.assertEqual(self.client.get(f'/customers/{customer_id}/history').status_code, 403)
        self.helper.login('alice')
        self.assertEqual(self.history_post(customer_id, '0').status_code, 302)
        with application.app.app_context():
            customer = db.session.get(Customer, customer_id)
            self.assertEqual(customer.cumulative_deal_usd, 0)
            self.assertEqual(customer.customer_type_id, self.types['converted'])
            self.assertEqual(len(self.conversion_logs(customer_id)), 1)

    def test_history_update_preserves_specialist_types_and_zero_potential(self):
        with application.app.app_context():
            custom = CustomerType(name=self.prefix + '-specialist')
            db.session.add(custom)
            db.session.commit()
            custom_id = custom.id
            self.custom_type_ids.append(custom_id)
        cases = [
            (self.customer('-key', code='key'), self.types['key'], '250'),
            (self.customer('-invalid', code='invalid'), self.types['invalid'], '250'),
            (self.customer('-custom', customer_type_id=custom_id), custom_id, '250'),
            (self.customer('-zero'), self.types['potential'], '0'),
        ]
        for customer_id, type_id, amount in cases:
            with self.subTest(type_id=type_id):
                self.assertEqual(self.history_post(customer_id, amount).status_code, 302)
                with application.app.app_context():
                    customer = db.session.get(Customer, customer_id)
                    self.assertEqual(customer.customer_type_id, type_id)
                    self.assertEqual(customer.customer_type_option.id, type_id)
                    self.assertEqual(customer.historical_deal_usd, float(amount))
                    self.assertEqual(self.conversion_logs(customer_id), [])

    def test_startup_backfill_is_idempotent_and_preserves_other_data(self):
        with application.app.app_context():
            custom = CustomerType(name=self.prefix + '-custom')
            db.session.add(custom)
            db.session.commit()
            custom_id = custom.id
            self.custom_type_ids.append(custom_id)
        preserved = dict(
            historical_deal_cutoff=date(2024, 12, 31),
            historical_deal_note='Original history note',
            follow_up_status='waiting_reply',
            next_follow_up_date=date(2026, 12, 15),
            last_follow_up_at=datetime(2026, 8, 4, 9, 30),
            created_at=datetime(2023, 4, 2, 10, 15),
        )
        promoted = [
            self.customer('-history', historical_deal_usd=100, **preserved),
            self.customer('-system', total_deal_usd=40, **preserved),
            self.customer('-both', historical_deal_usd=100, total_deal_usd=40, **preserved),
        ]
        untouched = [
            self.customer('-zero', **preserved),
            self.customer('-key', code='key', historical_deal_usd=100, **preserved),
            self.customer('-invalid', code='invalid', historical_deal_usd=100, **preserved),
            self.customer('-custom', customer_type_id=custom_id, historical_deal_usd=100, **preserved),
            self.customer('-deleted', historical_deal_usd=100, deleted_at=datetime(2026, 1, 1), **preserved),
            self.customer('-converted-zero', code='converted', **preserved),
        ]
        unchanged_fields = [*preserved, 'historical_deal_usd', 'total_deal_usd', 'priority_level', 'deleted_at']
        with application.app.app_context():
            before = {
                cid: {field: getattr(db.session.get(Customer, cid), field)
                      for field in [*unchanged_fields, 'version', 'customer_type_id']}
                for cid in promoted + untouched
            }
            application._ensure_customer_types()
            for cid in promoted + untouched:
                customer = db.session.get(Customer, cid)
                for field in unchanged_fields:
                    self.assertEqual(getattr(customer, field), before[cid][field], (cid, field))
                if cid in promoted:
                    self.assertEqual(customer.customer_type_id, self.types['converted'])
                    self.assertEqual(customer.customer_type_option.code, 'converted')
                    self.assertEqual(customer.version, before[cid]['version'] + 1)
                    self.assertEqual(len(self.conversion_logs(cid)), 1)
                    self.assertEqual(self.conversion_logs(cid)[0].username, 'system')
                else:
                    self.assertEqual(customer.customer_type_id, before[cid]['customer_type_id'])
                    self.assertEqual(customer.version, before[cid]['version'])
                    self.assertEqual(self.conversion_logs(cid), [])
            first_versions = {cid: db.session.get(Customer, cid).version for cid in promoted + untouched}
            application._ensure_customer_types()
            self.assertEqual(reconcile_customer_types(), 0)
            db.session.commit()
            self.assertEqual(first_versions, {
                cid: db.session.get(Customer, cid).version for cid in promoted + untouched
            })
            for cid in promoted:
                self.assertEqual(len(self.conversion_logs(cid)), 1)

    def test_renamed_disabled_builtin_remains_the_target(self):
        customer_id = self.customer()
        with application.app.app_context():
            target = db.session.get(CustomerType, self.types['converted'])
            original = target.name, target.active
            target.name = self.prefix + '-renamed'
            target.active = False
            db.session.commit()
        try:
            self.assertEqual(self.history_post(customer_id, '20').status_code, 302)
            with application.app.app_context():
                application._ensure_customer_types()
                customer = db.session.get(Customer, customer_id)
                self.assertEqual(customer.customer_type_id, self.types['converted'])
                self.assertEqual(customer.to_dict()['customer_type_name'], self.prefix + '-renamed')
                self.assertFalse(customer.customer_type_option.active)
                self.assertEqual(len(self.conversion_logs(customer_id)), 1)
        finally:
            with application.app.app_context():
                target = db.session.get(CustomerType, self.types['converted'])
                target.name, target.active = original
                db.session.commit()

    def test_helper_stages_classification_and_audit_in_callers_transaction(self):
        customer_id = self.customer()
        with application.app.app_context():
            customer = db.session.get(Customer, customer_id)
            version = customer.version
            application._apply_customer_history(
                customer, history_values(99, '2026-09-17', 'Pending'), 'Rollback test'
            )
            self.assertEqual(customer.customer_type_id, self.types['converted'])
            self.assertEqual(customer.customer_type_option.code, 'converted')
            db.session.flush()
            self.assertEqual(len(self.conversion_logs(customer_id)), 1)
            db.session.rollback()
            customer = db.session.get(Customer, customer_id)
            self.assertEqual(customer.customer_type_id, self.types['potential'])
            self.assertEqual(customer.customer_type_option.code, 'potential')
            self.assertEqual(customer.historical_deal_usd, 0)
            self.assertEqual(customer.version, version)
            self.assertEqual(AuditLog.query.filter_by(entity_type='customer', entity_id=customer_id).count(), 0)

            customer.historical_deal_usd = 15
            db.session.commit()
            version = customer.version
            self.assertEqual(reconcile_customer_types(), 1)
            db.session.flush()
            db.session.rollback()
            customer = db.session.get(Customer, customer_id)
            self.assertEqual(customer.customer_type_id, self.types['potential'])
            self.assertEqual(customer.historical_deal_usd, 15)
            self.assertEqual(customer.version, version)
            self.assertEqual(self.conversion_logs(customer_id), [])

    def test_stale_history_version_cannot_change_amount_type_or_audit(self):
        customer_id = self.customer()
        with application.app.app_context():
            customer = db.session.get(Customer, customer_id)
            stale_version = customer.version
            customer.notes = 'Changed after opening history form'
            db.session.commit()
            current_version = customer.version
        response = self.history_post(customer_id, '500', version=stale_version)
        self.assertEqual(response.status_code, 200)
        self.assertIn('客户已被更新', response.text)
        with application.app.app_context():
            customer = db.session.get(Customer, customer_id)
            self.assertEqual(customer.version, current_version)
            self.assertEqual(customer.historical_deal_usd, 0)
            self.assertEqual(customer.customer_type_id, self.types['potential'])
            self.assertEqual(AuditLog.query.filter_by(entity_type='customer', entity_id=customer_id).count(), 0)

    def test_import_conflict_rolls_back_first_row_promotion_and_audit(self):
        first = self.customer('-first')
        second = self.customer('-second')
        rows = [[first, self.prefix + '-first', 100, '2026-09-17', 'First'],
                [second, self.prefix + '-second', 200, '2026-09-17', 'Second']]
        token = self.import_preview(rows)
        with application.app.app_context():
            other = db.session.get(Customer, second)
            other.notes = 'Changed after preview'
            db.session.commit()
            versions = {cid: db.session.get(Customer, cid).version for cid in (first, second)}
        response = self.import_confirm(token)
        self.assertEqual(response.status_code, 200)
        self.assertIn('未保存任何记录', response.text)
        with application.app.app_context():
            for cid in (first, second):
                customer = db.session.get(Customer, cid)
                self.assertEqual(customer.historical_deal_usd, 0)
                self.assertEqual(customer.customer_type_id, self.types['potential'])
                self.assertEqual(customer.version, versions[cid])
                self.assertEqual(AuditLog.query.filter_by(entity_type='customer', entity_id=cid).count(), 0)
        token = self.import_preview(rows)
        self.assertEqual(self.import_confirm(token).status_code, 302)
        with application.app.app_context():
            for cid, amount in ((first, 100), (second, 200)):
                customer = db.session.get(Customer, cid)
                self.assertEqual(customer.historical_deal_usd, amount)
                self.assertEqual(customer.total_deal_usd, 0)
                self.assertEqual(customer.customer_type_id, self.types['converted'])
                self.assertEqual(customer.version, versions[cid] + 1)
                self.assertEqual(len(self.conversion_logs(cid)), 1)

    def test_system_payments_promote_and_zero_correction_does_not_demote(self):
        customer_id = self.customer()
        with application.app.app_context():
            customer = db.session.get(Customer, customer_id)
            pi = PI(pi_number=self.prefix, customer_id=customer_id, salesperson='Alice',
                    currency='USD', exchange_rate=7, total_amount=500)
            payment = Payment(pi=pi, amount=80, fee=5, performance_usd_rate=1)
            db.session.add_all([pi, payment])
            db.session.commit()
            original_version = customer.version
            application._recalculate_customer_deal(customer)
            self.assertEqual(customer.customer_type_id, self.types['converted'])
            self.assertEqual(customer.customer_type_option.code, 'converted')
            db.session.commit()
            self.assertEqual(customer.total_deal_usd, 85)
            self.assertEqual(customer.historical_deal_usd, 0)
            self.assertEqual(customer.version, original_version + 1)
            self.assertEqual(len(self.conversion_logs(customer_id)), 1)
            payment.deleted_at = datetime.utcnow()
            application._recalculate_customer_deal(customer)
            db.session.commit()
            self.assertEqual(customer.total_deal_usd, 0)
            self.assertEqual(customer.customer_type_id, self.types['converted'])
            self.assertEqual(len(self.conversion_logs(customer_id)), 1)
        self.assertEqual(self.history_post(customer_id, '0').status_code, 302)
        with application.app.app_context():
            customer = db.session.get(Customer, customer_id)
            self.assertEqual(customer.cumulative_deal_usd, 0)
            self.assertEqual(customer.customer_type_id, self.types['converted'])
            self.assertFalse(promote_customer_with_deal(customer))
            self.assertEqual(len(self.conversion_logs(customer_id)), 1)

    def test_admin_edit_cannot_save_positive_customer_as_potential(self):
        customer_id = self.customer(code='key', historical_deal_usd=10)
        path = f'/customers/{customer_id}/edit'
        with application.app.app_context():
            original_version = db.session.get(Customer, customer_id).version
        response = self.client.post(path, data={
            'csrf_token': self.helper.token(path), 'version': original_version,
            'name': self.prefix, 'salesperson': 'Alice',
            'contacts_json': json.dumps([{'name': 'Test contact', 'is_default': True}]),
            'customer_type_id': self.types['potential'], 'notes': 'Edited profile',
        })
        self.assertEqual(response.status_code, 302, response.text)
        with application.app.app_context():
            customer = db.session.get(Customer, customer_id)
            self.assertEqual(customer.customer_type_id, self.types['converted'])
            self.assertEqual(customer.customer_type_option.code, 'converted')
            self.assertEqual(customer.historical_deal_usd, 10)
            self.assertEqual(customer.notes, 'Edited profile')
            self.assertGreater(customer.version, original_version)
            logs = self.conversion_logs(customer_id)
            self.assertEqual(len(logs), 1)
            before = json.loads(logs[0].before_json)
            self.assertEqual(before['customer_type_id'], self.types['potential'])
            self.assertEqual(before['customer_type_name'], db.session.get(CustomerType, self.types['potential']).name)
            edit_log = AuditLog.query.filter(
                AuditLog.entity_type == 'customer', AuditLog.entity_id == customer_id,
                AuditLog.summary.startswith('修改客户：'),
            ).one()
            self.assertEqual(json.loads(edit_log.before_json)['customer_type_id'], self.types['key'])


if __name__ == '__main__':
    unittest.main()
