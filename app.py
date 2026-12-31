from currencies import seed_currencies, currency_allowed, currency_options, register_currency_management
from fx_rates import receipt_performance_snapshot, payment_to_usd
from currency_utils import currency_symbol, to_usd as currency_to_usd, to_rmb as currency_to_rmb, positive_rate
"""
Flask PI Management System
Foreign Trade Proforma Invoice Generator
Run with: python app.py
"""

from country_names import country_filter_options, english_country, normalize_country
import os
import sys
import uuid
import hashlib
import zipfile
import subprocess
import base64
import shutil
import copy
import time
import threading
import sqlite3
import tempfile
import math
import json
import re
import ssl
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from types import SimpleNamespace
from datetime import datetime, date, timedelta
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, send_file, jsonify, current_app, session, make_response,
    g, has_request_context, abort
)
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import event, func, case, or_, and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.exc import StaleDataError
from receipt_ownership import before_handover, latest_handover, record_handover, receipt_owner
from models import (
    db, Currency, PINumberSequence, PICreateSubmission, Customer, CustomerType, CustomerFollowUp, CustomerFile, CustomerFolder, Product, PI, PIItem, PIDraft, Salesperson, User, Account,
    FieldOption, Payment, FinanceReview, Expense, Supplier, Procurement, ProcurementAttachment, AuditLog, DispatchSubmission, PayrollProfile, PayrollSlip,
    DocumentTemplate, PackingList, PackingBatch, PackingBox, PackingItem, ShippingBatch,
    CustomsDocument, CustomsRevision, TranslationCache,
)
import order_archive  # Register transactional order attachment archival.
from customer_classification import promote_customer_with_deal, reconcile_customer_types
from shipping_batches import migrate_shipping_batches, ensure_batches, legacy_batch, sync_summary, batch_snapshot
from payroll import migrate_payroll_accounts, register_payroll
from departments import (
    department_choices, department_salespeople, department_today, department_totals,
    register_departments, seed_default_department,
)
from online_office import migrate_office_draft_versions, online_office_enabled, register_online_office
from list_preferences import FILTERS as LIST_FILTERS, register_filter_reset
from order_list_sorting import order_page, sort_order_list
from order_activity import effective_order_updates
from pdf_cache import pdf_cache
from pdf_generator import generate_pi_pdf
from excel_generator import generate_pi_excel
from document_export import (
    PLACEHOLDER_GROUPS, TemplateError, pdf_render_key,
    _company_name, _company_address,
    convert_excel_to_pdf,
    create_placeholder_template,
    render_excel_template, validate_template,
)
import export_filenames
from export_filenames import order_filename
from supplier_statement_pdf import generate_supplier_statement
from procurement_export import generate_supplier_purchase_order
from packing_list_export import (
    apply_packing_template_style,
    generate_compact_packing_list_pdf,
    generate_compact_packing_list_workbook,
    generate_packing_list_workbook,
)
from customs_export import (
    CUSTOMS_TEMPLATE_CODE, CUSTOMS_TEMPLATE_PATH, build_customs_snapshot,
    customs_field_template_bytes, customs_packing_boxes, generate_customs_workbook, validate_customs_template,
)
from customer_history import DEFAULT_CUTOFF, FIELDS as HISTORY_FIELDS, history_values, preview_workbook
from customer_adjustments import has_international_freight

# ── Configuration ────────────────────────────────────────────────────
# Detect the app root directory (where this file lives)
APP_ROOT = os.path.dirname(os.path.abspath(__file__))
SYSTEM_DEFAULT_TEMPLATE_FILENAME = 'system-default.xlsx'
SYSTEM_DEFAULT_TEMPLATE_SOURCE = os.path.join(
    APP_ROOT, 'assets', 'system_default_pi_template.xlsx'
)
QISUO_LEGACY_TEMPLATE_FILENAME = 'qisuo-legacy.xlsx'
QISUO_LEGACY_TEMPLATE_SOURCE = os.path.join(
    APP_ROOT, 'assets', 'qisuo_legacy_pi_template.xlsx'
)
PACKING_TEMPLATE_DEFINITIONS = {
    'packing-a4': ('标准完整装箱单', 'packing_a4.xlsx', 'packing_a4'),
    'packing-compact-100x150': (
        '精简 100×150 装箱单', 'packing_compact_100x150.xlsx', 'packing_compact'
    ),
}

# Legacy performance rate is kept only for pre-snapshot migration compatibility.
DEFAULT_BUSINESS_EXCHANGE_RATE = 6.5
PERFORMANCE_EXCHANGE_RATE = 7.0

PRODUCT_CUSTOMS_DEFAULTS = {
    'customs_hs_code': '8515900090',
    'customs_name_cn': '焊割设备配件',
    'customs_name_en': 'Welding & Cutting Equipment Parts',
    'customs_unit': '件',
    'customs_brand_type': '无品牌',
    'customs_brand': '无品牌',
    'customs_preferential': '无',
    'customs_purpose': '用于焊接及等离子切割设备的导电、连接、夹持和气流控制等',
    'customs_origin_country': '中国',
    'customs_domestic_source': '常州其他',
    'customs_tax_exemption': '照章征税',
    'customs_elements': '',
}
PRODUCT_CUSTOMS_FIELDS = tuple(PRODUCT_CUSTOMS_DEFAULTS)
PRODUCT_AUDIT_FIELDS = (
    'name', 'chinese_name', 'product_code', 'specification',
    'unit_price', 'unit_price_rmb', 'unit_weight_kg', 'notes', 'image', 'active',
) + PRODUCT_CUSTOMS_FIELDS

_TRANSLATION_UPSTREAM_LOCK = threading.Lock()


class TranslationUnavailable(Exception):
    """Raised when every configured translation provider is unavailable."""


def _translation_source_key(text):
    normalized = unicodedata.normalize('NFKC', text or '')
    return ' '.join(normalized.casefold().split())


def _translation_request_json(url, *, data=None, headers=None, timeout=8):
    request_headers = {'User-Agent': 'PI-Manager/1.0'}
    request_headers.update(headers or {})
    request_object = urllib.request.Request(url, data=data, headers=request_headers)
    context = ssl.create_default_context()
    last_error = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request_object, timeout=timeout, context=context) as response:
                return json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code != 429 and exc.code < 500:
                break
            if attempt == 0:
                retry_after = exc.headers.get('Retry-After', '') if exc.headers else ''
                try:
                    delay = min(max(float(retry_after), 0.25), 2.0)
                except (TypeError, ValueError):
                    delay = 0.5
                time.sleep(delay)
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt == 0:
                time.sleep(0.25)
    raise TranslationUnavailable() from last_error


def _translate_with_google_cloud(text, api_key):
    payload = urllib.parse.urlencode({
        'q': text, 'source': 'en', 'target': 'zh-CN', 'format': 'text',
    }).encode('utf-8')
    url = 'https://translation.googleapis.com/language/translate/v2?key=' + urllib.parse.quote(api_key)
    data = _translation_request_json(
        url, data=payload,
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
    )
    translated = data.get('data', {}).get('translations', [{}])[0].get('translatedText', '')
    if not translated:
        raise TranslationUnavailable()
    return translated, 'google-cloud'


def _translate_with_mymemory(text):
    query = {'q': text, 'langpair': 'en|zh-CN'}
    contact = os.environ.get('MYMEMORY_EMAIL', '').strip()
    if contact:
        query['de'] = contact
    url = 'https://api.mymemory.translated.net/get?' + urllib.parse.urlencode(query)
    data = _translation_request_json(url)
    translated = data.get('responseData', {}).get('translatedText', '')
    status = data.get('responseStatus', 200)
    if not translated or str(status) != '200':
        raise TranslationUnavailable()
    return translated, 'mymemory'


def _translate_product_name(text):
    providers = []
    google_key = os.environ.get('GOOGLE_TRANSLATE_API_KEY', '').strip()
    if google_key:
        providers.append(lambda: _translate_with_google_cloud(text, google_key))
    providers.append(lambda: _translate_with_mymemory(text))
    for provider in providers:
        try:
            return provider()
        except TranslationUnavailable:
            continue
    raise TranslationUnavailable()

CUSTOMS_DOCUMENT_FIELDS = (
    'export_customs', 'transport_mode', 'vehicle_voyage', 'bill_no',
    'trade_country', 'destination_country', 'destination_port',
    'departure_port', 'export_date', 'declaration_date',
    'supervision_mode', 'exemption_nature', 'license_no', 'packing_type',
    'accompanying_documents', 'marks_notes', 'declaration_agent',
    'customs_freight_amount', 'customs_insurance_amount',
    'customs_misc_amount',
)
CUSTOMS_DOCUMENT_REQUIRED_FIELDS = (
    'trade_country', 'destination_country', 'export_date', 'declaration_date',
    'supervision_mode', 'packing_type',
)
CUSTOMS_DOCUMENT_LABELS = {
    'export_customs': '出境关别',
    'transport_mode': '运输方式',
    'vehicle_voyage': '运输工具及航次',
    'bill_no': '提运单号',
    'trade_country': '贸易国（地区）',
    'destination_country': '运抵国（地区）',
    'destination_port': '指运港',
    'departure_port': '离境口岸',
    'export_date': '出口日期',
    'declaration_date': '申报日期',
    'supervision_mode': '监管方式',
    'exemption_nature': '征免性质',
    'license_no': '许可证号',
    'packing_type': '运输包装种类',
    'accompanying_documents': '随附单证及编号',
    'marks_notes': '标记唛码及备注',
    'declaration_agent': '申报人员',
}


def _apply_product_customs_form(product, form):
    """Apply a complete customs profile from a product form."""
    if 'unit_weight_kg' in form:
        try:
            raw_weight = str(form.get('unit_weight_kg') or '').strip()
            product.unit_weight_kg = _nonnegative_float(raw_weight, '单重（kg）') if raw_weight else None
        except ValueError as exc:
            return False, str(exc)
    values = {}
    for field, default_value in PRODUCT_CUSTOMS_DEFAULTS.items():
        submitted = form.get(field)
        values[field] = (
            str(submitted).strip() if submitted is not None else default_value
        )
    required = [field for field in PRODUCT_CUSTOMS_FIELDS if field != 'customs_elements']
    missing = [field for field in required if not values[field]]
    if missing:
        return False, '报关资料必填字段不能为空。'
    if not re.fullmatch(r'\d{10}', values['customs_hs_code']):
        return False, 'HS 编码必须是 10 位数字。'
    for field, value in values.items():
        setattr(product, field, value)
    return True, ''


def _customs_document_data(form, existing=None):
    """Return the stable, explicitly supported customs form payload."""
    data = dict(existing or {})
    for field in CUSTOMS_DOCUMENT_FIELDS:
        data[field] = (form.get(field) or '').strip()
    data['other_charges_treatment'] = (
        'allocated'
        if any(data.get(field) for field in (
            'customs_freight_amount', 'customs_insurance_amount',
            'customs_misc_amount',
        ))
        else 'exclude'
    )
    return data


def _validate_customs_charge_allocation(pi, data):
    """Validate how PI other charges are split across customs fee fields."""
    field_labels = {
        'customs_freight_amount': '运费',
        'customs_insurance_amount': '保险费',
        'customs_misc_amount': '杂费',
    }
    amounts = {}
    errors = []
    for field, label in field_labels.items():
        raw = (data.get(field) or '').strip()
        try:
            value = float(raw or 0)
        except (TypeError, ValueError):
            errors.append(f'{label}必须填写有效金额。')
            continue
        if not math.isfinite(value):
            errors.append(f'{label}必须填写有效金额。')
            continue
        if field != 'customs_misc_amount' and value < 0:
            errors.append(f'{label}不能为负数。')
        amounts[field] = round(value, 2)

    if errors:
        return errors

    other_charges = round(float(pi.other_charges or 0), 2)
    declared_total = round(sum(amounts.values()), 2)
    if other_charges > 0:
        if amounts['customs_misc_amount'] < 0:
            errors.append('PI 其他费用为正数时，杂费不能填写负数。')
        elif declared_total > other_charges + 0.005:
            errors.append('运费、保险费和杂费合计不能超过 PI 其他费用。')
    elif other_charges < 0:
        if amounts['customs_freight_amount'] or amounts['customs_insurance_amount']:
            errors.append('PI 其他费用为折扣时，只能作为负数杂费处理。')
        elif amounts['customs_misc_amount'] > 0:
            errors.append('PI 其他费用为折扣时，杂费应填写负数。')
        elif declared_total < other_charges - 0.005:
            errors.append('报关杂费不能超过 PI 折扣金额。')
    elif declared_total:
        errors.append('本 PI 没有其他费用，不能分配报关运费、保险费或杂费。')
    return errors


def _customs_missing_products(pi):
    required = tuple(
        field for field in PRODUCT_CUSTOMS_FIELDS
        if field != 'customs_elements'
    )
    missing = []
    for item in pi.items:
        product = item.product
        if not product:
            missing.append(f'明细 #{item.id}（产品已不存在）')
            continue
        absent = [
            field for field in required
            if not str(getattr(product, field, '') or '').strip()
        ]
        if absent or not re.fullmatch(
            r'\d{10}', str(product.customs_hs_code or '').strip()
        ):
            missing.append(product.name or f'产品 #{product.id}')
    return missing


def _customs_packing_hint(pi):
    packing = pi.packing_list
    if not packing or not packing.is_completed or not packing.boxes:
        return '装箱资料待补充，可先保存草稿并导出。'
    if any(
        min(box.net_weight or 0, box.gross_weight or 0,
            box.length_cm or 0, box.width_cm or 0, box.height_cm or 0) <= 0
        for box in packing.boxes
    ):
        return '装箱单重量或尺寸待补充，可先保存草稿并导出。'
    return ''


def _customs_data_from_document(document):
    if not document or not document.data_json:
        return {}
    try:
        value = json.loads(document.data_json)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _customs_packing_outdated(pi, document, data):
    if not document or document.status != 'confirmed':
        return False
    snapshot = data.get('_confirmed_snapshot') or {}
    return (
        not pi.packing_list or not pi.packing_list.is_completed
        or snapshot.get('boxes') != customs_packing_boxes(pi)
    )

MANAGED_FIELD_LABELS = {
    'customer_source': '客户来源',
    'shipping_note': '客户费用/折扣类型',
    'expense_category': '订单真实成本类别',
    'price_terms': '贸易条款',
    'delivery_time': '交货期',
    'freight_forwarder': '货代',
}
MANAGED_FIELDS_WITH_ENGLISH = {'shipping_note'}

import blob_sync

_LOGIN_ATTEMPTS = {}
_ACCOUNT_LOOKUPS = {}
_LOGIN_LOCK = threading.Lock()

@event.listens_for(Engine, 'connect')
def _set_sqlite_pragmas(dbapi_connection, connection_record):
    if dbapi_connection.__class__.__module__.startswith('sqlite3'):
        dbapi_connection.create_function('pi_casefold', 1, lambda value: (value or '').casefold())
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.execute('PRAGMA busy_timeout=30000')
        cursor.close()


@event.listens_for(PI, 'before_update')
def _touch_pi_updated_at(mapper, connection, pi):
    """Timestamp real business edits, not cache generation or no-op saves."""
    from sqlalchemy import inspect
    state = inspect(pi)
    # Shipment handling may deliberately set a timestamp; historical callers
    # can also supply one without having it silently replaced by today's date.
    if state.attrs.updated_at.history.has_changes():
        return
    ignored = {'id', 'created_at', 'updated_at', 'version', 'pdf_path', 'excel_path'}
    if any(state.attrs[column.key].history.has_changes()
           for column in mapper.column_attrs if column.key not in ignored):
        pi.updated_at = datetime.utcnow()

def _migrate_db():
    """Auto-add missing columns to existing tables without data loss."""
    from sqlalchemy import inspect, text
    inspector = inspect(db.engine)
    pi_columns_before = (
        {c['name'] for c in inspector.get_columns('pis')}
        if inspector.has_table('pis') else set()
    )
    pi_exchange_rate_was_missing = 'exchange_rate' not in pi_columns_before
    expected = {
        'customers': {'source_id': ('INTEGER REFERENCES field_options(id)', 'NULL'),
                      'contacts': ('JSON', 'NULL'), 'historical_deal_usd': ('FLOAT', '0'), 'historical_deal_cutoff': ('DATE', 'NULL'), 'historical_deal_note': ('TEXT', "''"), 'salesperson': 'VARCHAR(100)', 'created_at': 'DATETIME', 'total_deal_usd': 'FLOAT', 'image': 'VARCHAR(500)', 'customer_type_id': ('INTEGER REFERENCES customer_types(id)', 'NULL'), 'priority_level': ('VARCHAR(20)', "'normal'"), 'follow_up_status': ('VARCHAR(20)', "'needs_followup'"), 'next_follow_up_date': ('DATE', 'NULL'), 'last_follow_up_at': ('DATETIME', 'NULL'), 'deleted_at': ('DATETIME', 'NULL'), 'version': ('INTEGER', '1')},
        'products': {
            'image': 'VARCHAR(500)',
            'chinese_name': 'VARCHAR(200)',
            'unit_price_rmb': 'FLOAT',
            'unit_weight_kg': ('FLOAT', 'NULL'),
            'active': ('BOOLEAN', '1'),
            'customs_hs_code': ('VARCHAR(20)', "'8515900090'"),
            'customs_name_cn': ('VARCHAR(200)', "'焊割设备配件'"),
            'customs_name_en': ('VARCHAR(200)', "'Welding & Cutting Equipment Parts'"),
            'customs_unit': ('VARCHAR(30)', "'件'"),
            'customs_brand_type': ('VARCHAR(100)', "'无品牌'"),
            'customs_brand': ('VARCHAR(100)', "'无品牌'"),
            'customs_preferential': ('VARCHAR(100)', "'无'"),
            'customs_purpose': ('TEXT', "'用于焊接及等离子切割设备的导电、连接、夹持和气流控制等'"),
            'customs_origin_country': ('VARCHAR(100)', "'中国'"),
            'customs_domestic_source': ('VARCHAR(100)', "'常州其他'"),
            'customs_tax_exemption': ('VARCHAR(100)', "'照章征税'"),
            'customs_elements': ('TEXT', "''"),
        },
        'pis': {'currency_usd_rate': ('FLOAT', 'NULL'), 'currency_rmb_rate': ('FLOAT', 'NULL'), 'eur_usd_rate': ('FLOAT', 'NULL'), 'eur_rmb_rate': ('FLOAT', 'NULL'), 'fx_reference_date': ('VARCHAR(10)', "''"), 'fx_source': ('VARCHAR(100)', "''"), 'customer_adjustments': ('JSON', 'NULL'), 'dispatch_no_expenses': ('BOOLEAN', '0'), 'freight_forwarder': ('VARCHAR(200)', "''"), 'shipping_paused': ('BOOLEAN', '0'), 'advance_slip': ('JSON', 'NULL'), 'advance_payment_required': ('BOOLEAN', '0'), 'contact_snapshot': ('JSON', 'NULL'), 'bank_receiving_account_id': ('INTEGER', 'NULL'), 'salesperson': 'VARCHAR(100)', 'currency': 'VARCHAR(3)', 'exchange_rate': ('FLOAT', '6.5'), 'company': 'VARCHAR(50)', 'excel_path': 'VARCHAR(500)', 'paid': 'BOOLEAN', 'received_amount': 'FLOAT', 'shipping_address': 'TEXT', 'shipping_note_en': 'TEXT', 'price_terms': 'VARCHAR(200)', 'delivery_time': 'VARCHAR(200)', 'bank_beneficiary_name': 'VARCHAR(300)', 'bank_account_no': 'VARCHAR(100)', 'bank_country_region': 'VARCHAR(100)', 'bank_beneficiary_address': 'TEXT', 'bank_name': 'VARCHAR(200)', 'bank_address': 'TEXT', 'bank_swift_code': 'VARCHAR(50)', 'bank_code': 'VARCHAR(50)', 'bank_branch_code': 'VARCHAR(50)', 'bank_currency': 'VARCHAR(3)', 'actual_shipping_cost': 'FLOAT', 'procurement_confirmed': 'BOOLEAN', 'shipping_completed': ('BOOLEAN', '0'), 'shipping_date': ('DATE', 'NULL'), 'shipping_tracking_no': ('VARCHAR(200)', "''"), 'shipping_record_note': ('TEXT', "''"), 'shipping_attachment': ('VARCHAR(500)', "''"), 'shipping_recorded_at': ('DATETIME', 'NULL'), 'shipping_recorded_by': ('VARCHAR(100)', "''"), 'procurement_status': ('VARCHAR(20)', "'未回款'"), 'customs_required': ('BOOLEAN', 'NULL'), 'customs_note': ('TEXT', "''"), 'customs_recorded_at': ('DATETIME', 'NULL'), 'customs_recorded_by': ('VARCHAR(100)', "''"), 'updated_at': ('DATETIME', 'NULL'), 'deleted_at': ('DATETIME', 'NULL'), 'version': ('INTEGER', '1')},
        'salespersons': {'phone': 'VARCHAR(50)', 'email': 'VARCHAR(200)', 'dingtalk_user_id': 'VARCHAR(100)'},
        'payments': {'performance_usd_rate': ('FLOAT', 'NULL'), 'performance_date': ('DATE', 'NULL'), 'performance_reference_date': ('VARCHAR(10)', "''"), 'performance_source': ('VARCHAR(100)', "''"),
            'order_no': 'VARCHAR(200)',
            'order_no_normalized': 'VARCHAR(200)',
            'idempotency_key': 'VARCHAR(64)',
            'receiving_account_id': ('INTEGER', 'NULL'),
            'receiving_account_name': ('VARCHAR(200)', "''"),
            'receiving_account_currency': ('VARCHAR(3)', "''"),
            'attachment': ('VARCHAR(500)', "''"),
            'deleted_at': ('DATETIME', 'NULL'),
        },
        'expenses': {'attachment': 'VARCHAR(500)'},
        'accounts': {
            'country_region': 'VARCHAR(100)',
            'beneficiary_address': 'TEXT',
            'bank_address': 'TEXT',
            'bank_code': 'VARCHAR(50)',
            'branch_code': 'VARCHAR(50)',
        },
        'field_options': {'english_value': 'VARCHAR(200)'},
        'pi_items': {'unit_weight_kg': ('FLOAT', 'NULL'), 'image_override': ('VARCHAR(500)', 'NULL'), 'name_override': ('VARCHAR(200)', 'NULL'), 'spec_override': ('VARCHAR(200)', 'NULL'), 'code_override': ('VARCHAR(200)', 'NULL'), 'sort_order': ('INTEGER', '0')},
        'suppliers': {'company_name': ('VARCHAR(300)', "''"), 'tax_number': ('VARCHAR(100)', "''")},
        'procurements': {
            'product_name_snapshot': ('VARCHAR(200)', 'NULL'),
            'product_code_snapshot': ('VARCHAR(200)', 'NULL'),
            'specification_snapshot': ('VARCHAR(200)', 'NULL'),
            'image_snapshot': ('VARCHAR(500)', 'NULL'),
            'chinese_name_snapshot': ('VARCHAR(200)', 'NULL'),
        },
        'packing_lists': {},  # tables auto-created by create_all
        'packing_batches': {},
        'packing_boxes': {
            'shipment_batch_id': ('INTEGER', 'NULL'),
            'carton_count': ('INTEGER', '1'),
        },
        'packing_items': {'note': 'VARCHAR(500)'},
        'customs_documents': {},
        'customs_revisions': {},
        'customer_follow_ups': {'event_type': ('VARCHAR(32)', 'NULL'),
                                'pi_id': ('INTEGER REFERENCES pis(id) ON DELETE SET NULL', 'NULL')},
        'customer_files': {'folder_id': ('INTEGER REFERENCES customer_folders(id)', 'NULL')},
        'users': {
            'account': ('VARCHAR(100)', "''"),
            'active': ('BOOLEAN', '1'),
            'must_change_password': ('BOOLEAN', '1'),
            'auth_version': ('INTEGER', '1'),
        },
    }
    for table, columns in expected.items():
        if not inspector.has_table(table): continue
        existing_cols = {c['name'] for c in inspector.get_columns(table)}
        for col_name, col_info in columns.items():
            if col_name not in existing_cols:
                # col_info can be a string (type only, DEFAULT '') or a tuple (type, default_sql)
                if isinstance(col_info, tuple):
                    col_type, col_default = col_info
                else:
                    col_type, col_default = col_info, "''"
                try:
                    db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type} DEFAULT {col_default}"))
                    db.session.commit()
                except Exception:
                    db.session.rollback()
    if inspector.has_table('customers'):
        db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_customers_source_id ON customers(source_id)'))
        # SQLite cannot add an indexed foreign-key column through create_all()
        # once the table already exists, so preserve list-filter performance on
        # upgraded databases as well as fresh installs.
        db.session.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_customers_customer_type_id
            ON customers(customer_type_id)
        """))
        db.session.commit()
    if inspector.has_table('users'):
        # Keep every existing user able to sign in after introducing a
        # separate login account.  Existing usernames become the initial
        # account and administrators may change them later.
        db.session.execute(text("""
            UPDATE users
               SET account = username
             WHERE account IS NULL OR trim(account) = ''
        """))
        db.session.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_users_account_nocase
            ON users(account COLLATE NOCASE)
        """))
        db.session.commit()
    if inspector.has_table('products'):
        # Fill only missing customs values. This upgrades all historical
        # products without overwriting any exception already maintained.
        for field, default_value in PRODUCT_CUSTOMS_DEFAULTS.items():
            if not default_value:
                continue
            db.session.execute(text(
                f"UPDATE products SET {field} = :value "
                f"WHERE {field} IS NULL OR trim(CAST({field} AS TEXT)) = ''"
            ), {'value': default_value})
        db.session.commit()
    # Earlier releases added nullable datetime columns with an empty-string
    # default. SQLAlchemy correctly expects either NULL or an ISO datetime, so
    # normalize the legacy empty values before ORM queries read them.
    for table in ('customers', 'pis', 'payments'):
        if inspector.has_table(table) and 'deleted_at' in {c['name'] for c in inspector.get_columns(table)}:
            db.session.execute(text(
                f"UPDATE {table} SET deleted_at = NULL "
                "WHERE deleted_at IS NOT NULL AND trim(CAST(deleted_at AS TEXT)) = ''"
            ))
    if inspector.has_table('pis'):
        db.session.execute(text("""
            UPDATE pis SET updated_at = created_at
             WHERE updated_at IS NULL
        """))
        # Existing PIs did not previously carry a rate.  Snapshot the current
        # system default once during migration, then only repair invalid rows.
        default_business_rate = _get_exchange_rate()
        if pi_exchange_rate_was_missing:
            db.session.execute(
                text("UPDATE pis SET exchange_rate = :rate"),
                {'rate': default_business_rate},
            )
        else:
            db.session.execute(text("""
                UPDATE pis
                   SET exchange_rate = :rate
                 WHERE exchange_rate IS NULL OR exchange_rate <= 0
            """), {'rate': default_business_rate})
        db.session.execute(text("""
            UPDATE pis
               SET shipping_completed = 1
             WHERE coalesce(received_amount, 0) > 0
               AND coalesce(procurement_confirmed, 0) = 1
               AND procurement_status IN ('已发货', '已完成', '发货完成')
        """))
        # Payment, procurement and shipment records are independent business
        # facts. Startup migrations must never silently roll back downstream
        # records because a payment changed or a legacy row is incomplete.
        db.session.execute(text("""
            UPDATE pis
               SET procurement_status = CASE
                   WHEN coalesce(shipping_completed, 0) = 1 THEN '发货完成'
                   WHEN coalesce(procurement_confirmed, 0) = 1 THEN '采购完成'
                   WHEN procurement_status = '部分采购' THEN '部分采购'
                   ELSE '待采购'
               END
        """))
    db.session.commit()
    migrate_shipping_batches()
    if all(inspector.has_table(table) for table in ('packing_lists', 'packing_batches', 'packing_boxes')):
        # Every historical packing list becomes shipment batch 1.  Boxes keep
        # their identity and are only linked to the new batch container.
        db.session.execute(text("""
            INSERT INTO packing_batches (
                packing_list_id, batch_no, status, packing_date,
                planned_shipping_date, shipping_date,
                shipping_address, contact_name, contact_phone,
                shipping_requirements, tracking_no, created_at, updated_at
            )
            SELECT pl.id, 1,
                   CASE WHEN coalesce(pi.shipping_completed, 0) = 1
                        THEN 'shipped' ELSE pl.status END,
                   pl.packing_date, NULL, pi.shipping_date,
                   coalesce(pi.shipping_address, ''),
                   coalesce(c.contact_person, ''), coalesce(c.phone, ''),
                   coalesce(pi.shipping_record_note, ''),
                   coalesce(pi.shipping_tracking_no, ''),
                   pl.created_at, pl.updated_at
              FROM packing_lists pl
              JOIN pis pi ON pi.id = pl.pi_id
              LEFT JOIN customers c ON c.id = pi.customer_id
             WHERE NOT EXISTS (
                 SELECT 1 FROM packing_batches pb
                  WHERE pb.packing_list_id = pl.id
             )
        """))
        db.session.execute(text("""
            UPDATE packing_boxes
               SET shipment_batch_id = (
                   SELECT pb.id FROM packing_batches pb
                    WHERE pb.packing_list_id = packing_boxes.packing_list_id
                    ORDER BY pb.batch_no LIMIT 1
               )
             WHERE shipment_batch_id IS NULL
        """))
        db.session.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_packing_batches_list_no
            ON packing_batches(packing_list_id, batch_no)
        """))
        db.session.commit()
    # Backfill normalized payment references before enforcing uniqueness.  The
    # production database was checked for duplicates before this migration.
    if inspector.has_table('payments'):
        db.session.execute(text("""
            UPDATE payments
               SET order_no_normalized = lower(replace(replace(replace(trim(order_no), ' ', ''), char(9), ''), char(10), ''))
             WHERE coalesce(order_no_normalized, '') = '' AND trim(coalesce(order_no, '')) <> ''
        """))
        db.session.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_payments_order_no_active
            ON payments(order_no_normalized)
            WHERE deleted_at IS NULL AND order_no_normalized IS NOT NULL AND order_no_normalized <> ''
        """))
        db.session.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_payments_idempotency_key
            ON payments(idempotency_key)
            WHERE idempotency_key IS NOT NULL AND idempotency_key <> ''
        """))
        db.session.commit()

    # Related-row lookups and activity joins on existing SQLite installations.
    for table in ('payments', 'expenses', 'procurements', 'pi_items'):
        if inspector.has_table(table):
            db.session.execute(text(f'CREATE INDEX IF NOT EXISTS ix_{table}_order_lookup ON {table}(pi_id)'))
    if inspector.has_table('audit_logs'):
        db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_audit_order_activity '
                            'ON audit_logs(entity_type, action, entity_id, created_at)'))
    db.session.commit()

    # Stage legacy values until the explicit, backed-up history repricing job runs.
    if all(inspector.has_table(table) for table in ('customers', 'pis', 'payments')):
        db.session.execute(text("""
            UPDATE payments SET performance_usd_rate = (
                SELECT CASE WHEN upper(coalesce(pi.currency, 'USD')) = 'RMB' THEN 1.0 / :rate
                    WHEN upper(pi.currency) = 'EUR' THEN pi.eur_usd_rate
                    WHEN upper(pi.currency) NOT IN ('USD','RMB','EUR') THEN pi.currency_usd_rate ELSE 1.0 END
                FROM pis pi WHERE pi.id = payments.pi_id),
                performance_source = '历史汇率（保留）'
            WHERE performance_usd_rate IS NULL
        """), {'rate': PERFORMANCE_EXCHANGE_RATE})
        db.session.execute(text("""
            UPDATE customers SET total_deal_usd = round(coalesce((
                SELECT sum(t.usd_total * CASE WHEN t.raw_total > 0 THEN
                    min(t.raw_total, max(coalesce(pi.total_amount,0) + coalesce(pi.shipping_cost,0),0)) / t.raw_total
                    ELSE 0 END)
                FROM pis pi JOIN (
                    SELECT pi_id, sum(coalesce(amount,0) + coalesce(fee,0)) raw_total,
                        sum((coalesce(amount,0) + coalesce(fee,0)) * performance_usd_rate) usd_total
                    FROM payments WHERE deleted_at IS NULL GROUP BY pi_id
                ) t ON t.pi_id = pi.id
                WHERE pi.customer_id = customers.id AND pi.deleted_at IS NULL
            ),0),2)
        """))
        db.session.commit()


# Company info — edit these to match your business
COMPANY_CONFIG = {
    'name': 'CHANGZHOU KLISTA INTERNATIONAL TRADE CO., LTD.',
    'address': 'No. 158 Jinchuang Road, Yaoguan Town, Changzhou City, China',
    'phone': '+86 17712333882',
    'email': 'fantastic10086@gmail.com',
    'dingtalk_webhook': '',  # DingTalk robot webhook URL
}


SETTINGS_FILE = os.environ.get('SETTINGS_FILE', os.path.join(APP_ROOT, 'settings.json'))

def _load_settings():
    import json as _json
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, 'r') as f:
                return _json.load(f)
        except Exception:
            pass
    return {}

def _save_settings(data):
    import json as _json
    settings_dir = os.path.dirname(SETTINGS_FILE) or '.'
    os.makedirs(settings_dir, exist_ok=True)
    # Atomic replacement prevents a crash during save from leaving a truncated
    # credentials file.  Restrictive permissions keep service secrets private.
    fd, tmp_path = tempfile.mkstemp(prefix='.settings-', dir=settings_dir, text=True)
    try:
        with os.fdopen(fd, 'w') as f:
            _json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, SETTINGS_FILE)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

def _get_exchange_rate():
    """Quotation default is fixed independently of receipt performance rates."""
    return DEFAULT_BUSINESS_EXCHANGE_RATE



def _eur_snapshot(form, currency, previous=None):
    # Legacy EUR field names remain supported while all additional currencies
    # use generic per-PI conversion fields.
    result = dict(eur_usd_rate=None, eur_rmb_rate=None, currency_usd_rate=None,
                  currency_rmb_rate=None, fx_reference_date='', fx_source='')
    if currency in ('USD','RMB'):
        return result
    keys = ('eur_usd_rate','eur_rmb_rate') if currency == 'EUR' else ('currency_usd_rate','currency_rmb_rate')
    for key in keys:
        fallback = getattr(previous,key,None) if previous and previous.currency == currency else None
        result[key] = positive_rate(form.get(key,fallback))
    reference_date = form.get('fx_reference_date',getattr(previous,'fx_reference_date','') or '')[:10]
    if reference_date:
        datetime.strptime(reference_date,'%Y-%m-%d')
    result.update(fx_reference_date=reference_date,
                  fx_source=form.get('fx_source',getattr(previous,'fx_source','') or '手动填写')[:100])
    return result


CUSTOMER_TYPE_DEFAULTS = (
    # `code` remains stable for compatibility with the former fixed
    # priority_level values. Administrators may rename these visible labels.
    ('potential', '潜在客户', 10, 'followup_days_potential', 7),
    ('converted', '成交客户', 20, 'followup_days_converted', 30),
    ('key', '重点客户', 30, 'followup_days_key', 7),
    ('invalid', '无效客户', 40, None, None),
)


def _configured_follow_up_days(settings, key, fallback):
    """Read a legacy follow-up setting safely while seeding customer types."""
    try:
        value = int(settings.get(key, fallback))
    except (TypeError, ValueError):
        value = fallback
    return max(1, min(value, 365))


def _ensure_customer_types():
    """Seed built-in types and reconcile potential customers with deal history."""
    settings = _load_settings()
    types_by_code = {}
    for code, name, sort_order, setting_key, fallback_days in CUSTOMER_TYPE_DEFAULTS:
        customer_type = CustomerType.query.filter_by(code=code).first()
        if not customer_type:
            days = (
                _configured_follow_up_days(settings, setting_key, fallback_days)
                if setting_key else None
            )
            customer_type = CustomerType(
                code=code,
                name=name,
                sort_order=sort_order,
                active=True,
                default_follow_up_days=days,
            )
            db.session.add(customer_type)
        types_by_code[code] = customer_type
    db.session.flush()

    # Fill legacy unassigned categories, retaining explicitly chosen priorities.
    for customer in Customer.query.filter(Customer.customer_type_id.is_(None)).all():
        if customer.priority_level == 'invalid':
            code = 'invalid'
        elif customer.priority_level == 'key':
            code = 'key'
        elif customer.cumulative_deal_usd > 0:
            code = 'converted'
        else:
            code = 'potential'
        customer.customer_type_id = types_by_code[code].id
    db.session.flush()
    reconcile_customer_types()
    db.session.commit()


def _pi_exchange_rate(pi):
    """Return the immutable-per-PI USD→RMB rate, with a safe legacy fallback."""
    try:
        rate = float(getattr(pi, 'exchange_rate', None))
    except (TypeError, ValueError):
        rate = 0
    return rate if math.isfinite(rate) and rate > 0 else _get_exchange_rate()

def _setting_enabled(settings, key, default=True):
    """Read a persisted on/off setting while keeping legacy installs enabled."""
    value = settings.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {'1', 'true', 'yes', 'on'}


def _maintenance_state(settings=None):
    """Return the persisted maintenance status shown to non-admin users."""
    settings = settings if settings is not None else _load_settings()
    return {
        'enabled': _setting_enabled(settings, 'maintenance_enabled', default=False),
        'message': (settings.get('maintenance_message') or '系统正在升级维护，请稍后再试。').strip(),
        'until': (settings.get('maintenance_until') or '').strip(),
    }


def _get_webhook(settings=None):
    """Get DingTalk webhook URL from settings file or env."""
    settings = settings if settings is not None else _load_settings()
    return settings.get('dingtalk_webhook', COMPANY_CONFIG.get('dingtalk_webhook', '')).strip()


def _dingtalk_report_webhook(salesperson_name, settings=None):
    """Choose the report group; Shu Kei has an optional dedicated robot."""
    settings = settings if settings is not None else _load_settings()
    if not _setting_enabled(settings, 'dingtalk_report_enabled'):
        return ''
    default_webhook = _get_webhook(settings)
    normalized_name = ''.join((salesperson_name or '').casefold().split())
    if normalized_name == 'shukei':
        return (settings.get('dingtalk_shu_kei_webhook', '') or '').strip() or default_webhook
    return default_webhook


def _send_dingtalk(title, text, webhook=None):
    """Send a markdown message to DingTalk via webhook."""
    import json as _json
    from urllib import request as _req
    if webhook is None:
        webhook = _get_webhook()
    if not webhook:
        return False
    payload = _json.dumps({
        'msgtype': 'markdown',
        'markdown': {'title': title, 'text': text},
    }).encode('utf-8')
    try:
        # Verify DingTalk's TLS certificate using the system CA store.
        import ssl as _ssl
        ctx = _ssl.create_default_context()
        _req.urlopen(_req.Request(webhook, data=payload, headers={'Content-Type': 'application/json'}), timeout=10, context=ctx)
        return True
    except Exception:
        return False


_DT_CACHE = {'token': '', 'expires': 0, 'unionid': {}}

def _dingtalk_token():
    """Get DingTalk access_token using AppKey/AppSecret."""
    import json as _json, time as _time
    from urllib import request as _req
    settings = _load_settings()
    appkey = settings.get('dingtalk_appkey', '')
    appsecret = settings.get('dingtalk_appsecret', '')
    if not appkey or not appsecret:
        return ''
    now = _time.time()
    if _DT_CACHE['token'] and _DT_CACHE['expires'] > now:
        return _DT_CACHE['token']
    try:
        import ssl as _ssl
        ctx = _ssl.create_default_context()
        url = f'https://oapi.dingtalk.com/gettoken?appkey={appkey}&appsecret={appsecret}'
        resp = _req.urlopen(_req.Request(url), timeout=10, context=ctx)
        data = _json.loads(resp.read().decode('utf-8'))
        if data.get('errcode') == 0:
            _DT_CACHE['token'] = data['access_token']
            _DT_CACHE['expires'] = now + data.get('expires_in', 7200) - 300
            return _DT_CACHE['token']
    except Exception:
        pass
    return ''


def _dingtalk_userid_to_unionid(user_id):
    """Convert DingTalk userid to unionid using the user/get API."""
    import json as _json
    from urllib import request as _req
    import ssl as _ssl

    # Check cache
    cached = _DT_CACHE['unionid'].get(user_id)
    if cached:
        return cached

    token = _dingtalk_token()
    if not token or not user_id:
        return ''

    try:
        ctx = _ssl.create_default_context()
        url = f'https://oapi.dingtalk.com/user/get?access_token={token}&userid={user_id}'
        resp = _req.urlopen(_req.Request(url), timeout=10, context=ctx)
        data = _json.loads(resp.read().decode('utf-8'))
        if data.get('errcode') == 0:
            unionid = data.get('unionid', '')
            if unionid:
                _DT_CACHE['unionid'][user_id] = unionid
                return unionid
    except Exception:
        pass
    return ''


def _dingtalk_create_task(executor_user_ids, subject, description):
    """Create a DingTalk task (待办).

    executor_user_ids: list of DingTalk userids. First one used as creator.
    The function auto-converts userid → unionid internally.
    """
    import json as _json, time as _time
    from urllib import request as _req

    if not executor_user_ids:
        return ''

    # Convert all userids to unionids (dedup, keep order)
    union_ids = []
    seen = set()
    for uid in executor_user_ids:
        if not uid:
            continue
        u = _dingtalk_userid_to_unionid(uid)
        if u and u not in seen:
            union_ids.append(u)
            seen.add(u)
    if not union_ids:
        return ''

    token = _dingtalk_token()
    if not token:
        return ''

    payload = {
        'sourceId': f'pi_manager_{int(_time.time() * 1000)}',
        'subject': subject[:200],
        'description': description[:4000],
        'creatorId': union_ids[0],
        'executorIds': union_ids,
    }

    try:
        import ssl as _ssl
        ctx = _ssl.create_default_context()
        url = f'https://api.dingtalk.com/v1.0/todo/users/{union_ids[0]}/tasks?operatorId={union_ids[0]}'
        data = _json.dumps(payload).encode('utf-8')
        req = _req.Request(url, data=data, method='POST')
        req.add_header('Content-Type', 'application/json')
        req.add_header('x-acs-dingtalk-access-token', token)
        resp = _req.urlopen(req, timeout=15, context=ctx)
        result = _json.loads(resp.read().decode('utf-8'))
        if result.get('id'):
            return result['id']
    except Exception:
        pass
    return ''


def _dingtalk_send_notification(user_ids, title, text):
    """Send a work notification (工作通知) to DingTalk users via the enterprise app.

    user_ids: single user_id string or list of user_id strings.
    """
    import json as _json
    from urllib import request as _req
    import ssl as _ssl

    settings = _load_settings()
    agent_id = settings.get('dingtalk_agent_id', '').strip()
    if not agent_id or not user_ids:
        return False

    # Support both single user_id and list of user_ids
    if isinstance(user_ids, list):
        user_id_str = ','.join([u for u in user_ids if u])
    else:
        user_id_str = user_ids
    if not user_id_str:
        return False

    token = _dingtalk_token()
    if not token:
        return False

    payload = {
        'agent_id': agent_id,
        'userid_list': user_id_str,
        'msg': {
            'msgtype': 'markdown',
            'markdown': {
                'title': title[:50],
                'text': text[:4000],
            }
        }
    }

    try:
        ctx = _ssl.create_default_context()
        url = 'https://oapi.dingtalk.com/topapi/message/corpconversation/asyncsend_v2?access_token=' + token
        data = _json.dumps(payload).encode('utf-8')
        req = _req.Request(url, data=data, method='POST')
        req.add_header('Content-Type', 'application/json')
        resp = _req.urlopen(req, timeout=15, context=ctx)
        result = _json.loads(resp.read().decode('utf-8'))
        return result.get('errcode') == 0
    except Exception:
        pass
    return False


def _dingtalk_send_file(user_ids, filepath):
    """Upload and send a file (PDF) to DingTalk users via work notification.

    user_ids: single user_id string or list of user_id strings.
    filepath: absolute path to the file to send.
    """
    import json as _json
    from urllib import request as _req
    import ssl as _ssl

    if not user_ids or not filepath or not os.path.exists(filepath):
        return False

    settings = _load_settings()
    agent_id = settings.get('dingtalk_agent_id', '').strip()
    if not agent_id:
        return False

    token = _dingtalk_token()
    if not token:
        return False

    # Upload the file to DingTalk media
    media_id = _dingtalk_upload_media(token, filepath)
    if not media_id:
        return False

    # Re-fetch token (upload may have refreshed it)
    token = _dingtalk_token()
    if not token:
        return False

    # Support both single user_id and list
    if isinstance(user_ids, list):
        user_id_str = ','.join([u for u in user_ids if u])
    else:
        user_id_str = user_ids
    if not user_id_str:
        return False

    try:
        ctx = _ssl.create_default_context()
        url = 'https://oapi.dingtalk.com/topapi/message/corpconversation/asyncsend_v2?access_token=' + token
        payload = {
            'agent_id': agent_id,
            'userid_list': user_id_str,
            'msg': {
                'msgtype': 'file',
                'file': {'media_id': media_id}
            }
        }
        data = _json.dumps(payload).encode('utf-8')
        req = _req.Request(url, data=data, method='POST')
        req.add_header('Content-Type', 'application/json')
        resp = _req.urlopen(req, timeout=15, context=ctx)
        result = _json.loads(resp.read().decode('utf-8'))
        return result.get('errcode') == 0
    except Exception:
        pass
    return False


def _dingtalk_upload_media(token, filepath):
    """Upload a file to DingTalk, return media_id."""
    import json as _json
    from urllib import request as _req

    import ssl as _ssl
    ctx = _ssl.create_default_context()

    # Read file directly since we know it's a PDF
    try:
        with open(filepath, 'rb') as f:
            file_data = f.read()
    except Exception:
        return ''

    boundary = '----FormBoundary7MA4YWxk'
    body = []
    body.append('--' + boundary)
    body.append('Content-Disposition: form-data; name="media"; filename="pi.pdf"')
    body.append('Content-Type: application/pdf')
    body.append('')
    # Add bytes
    body_bytes = []
    for line in body:
        body_bytes.append(line.encode('utf-8'))
    body_bytes.append(file_data)
    body_bytes.append(('--' + boundary + '--').encode('utf-8'))
    full_body = b'\r\n'.join(body_bytes)

    url = f'https://oapi.dingtalk.com/media/upload?access_token={token}&type=file'
    req = _req.Request(url, data=full_body)
    req.add_header('Content-Type', 'multipart/form-data; boundary=' + boundary)
    try:
        resp = _req.urlopen(req, timeout=30, context=ctx)
        result = _json.loads(resp.read().decode('utf-8'))
        if result.get('errcode') == 0:
            return result.get('media_id', '')
    except Exception:
        pass
    return ''


def _seed_products_from_csv():
    """Seed products from bundled CSV files on first startup."""
    import csv, re
    for fname in ['产品信息202606111_1.csv', '产品信息202606111_2.csv', '产品信息202606111_3.csv']:
        csv_path = os.path.join(APP_ROOT, fname)
        if not os.path.exists(csv_path):
            continue
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.reader(f)
            next(reader)
            for row in reader:
                try:
                    name = (row[0] or '').strip().replace('\n', ' ').replace('\r', '')[:200]
                    if not name: continue
                    code = (row[1] or '').strip()[:100]
                    spec = (row[2] or '').strip()[:200]
                    price_str = (row[5] or '').strip()
                    price = 0.0
                    if price_str:
                        nums = re.findall(r'[\d.]+', price_str.replace(',', ''))
                        if nums:
                            try: price = float(nums[0])
                            except: pass
                    db.session.add(Product(name=name, product_code=code, specification=spec, unit_price=price))
                except Exception:
                    pass
    db.session.commit()


def _seed_customers_from_csv():
    """Seed customers from bundled CSV file on first startup."""
    import csv
    csv_path = os.path.join(APP_ROOT, 'CUSTOMER_EXPORT_56677547_1_1781157273.csv')
    if not os.path.exists(csv_path):
        return
    count = 0
    with open(csv_path, 'r', encoding='utf-8') as f:
        reader = csv.reader(f)
        next(reader)
        for row in reader:
            try:
                name = (row[0] or '').strip()
                if not name or name.startswith('NA_') or name.startswith('nocompany_'):
                    contact = (row[3] or '').strip()
                    name = contact if (contact and not contact.startswith('NA_')) else f'Customer_{row[2]}'
                contact_person = (row[3] or '').strip()[:100]
                email = (row[4] or '').strip() if len(row) > 4 else ''
                salesperson = (row[5] or '').strip() if len(row) > 5 else ''
                country = (row[6] or '').strip() if len(row) > 6 else ''
                address = (row[7] or '').strip() if len(row) > 7 else ''
                phone_raw = (row[9] or '').strip() if len(row) > 9 else ''
                phone = ''
                if phone_raw:
                    for p in phone_raw.replace("'", '').split(';'):
                        p = p.strip().strip('"+').strip()
                        if p and any(c.isdigit() for c in p):
                            phone = p[:50]; break
                deal_str = row[-1].strip() if row[-1] else '0'
                try:
                    total_deal = float(deal_str) if deal_str else 0.0
                except ValueError:
                    total_deal = 0.0
                name = name.replace('&amp;', '&')[:200]
                db.session.add(Customer(
                    name=name, country=country, contact_person=contact_person,
                    email=email, phone=phone, address=address,
                    salesperson=salesperson, total_deal_usd=total_deal,
                ))
                count += 1
                if count % 500 == 0: db.session.commit()
            except Exception:
                pass
    db.session.commit()


def _ensure_system_default_template(app_instance):
    """Install or migrate the protected system template to editable Excel."""
    template = DocumentTemplate.query.filter_by(code='system-default').first()
    template_dir = app_instance.config['DOCUMENT_TEMPLATE_DIR']
    current_path = ''
    if template and template.template_type == 'xlsx' and template.filename:
        filename = os.path.basename(template.filename)
        if filename == template.filename:
            current_path = os.path.join(template_dir, filename)

    # Preserve an administrator-replaced source file across every restart.
    # The built-in filename itself is safe to refresh during an application
    # upgrade so newly supported placeholders become available in production.
    if current_path and os.path.isfile(current_path):
        if os.path.basename(current_path) == SYSTEM_DEFAULT_TEMPLATE_FILENAME:
            if not os.path.isfile(SYSTEM_DEFAULT_TEMPLATE_SOURCE):
                raise RuntimeError('Built-in system default Excel template is missing.')
            validate_template(SYSTEM_DEFAULT_TEMPLATE_SOURCE)
            shutil.copy2(SYSTEM_DEFAULT_TEMPLATE_SOURCE, current_path)
            validate_template(current_path)
        template.active = True
        db.session.commit()
        return template

    if not os.path.isfile(SYSTEM_DEFAULT_TEMPLATE_SOURCE):
        raise RuntimeError('Built-in system default Excel template is missing.')
    validate_template(SYSTEM_DEFAULT_TEMPLATE_SOURCE)

    installed_path = os.path.join(template_dir, SYSTEM_DEFAULT_TEMPLATE_FILENAME)
    if not os.path.isfile(installed_path):
        shutil.copy2(SYSTEM_DEFAULT_TEMPLATE_SOURCE, installed_path)
    validate_template(installed_path)

    if not template:
        template = DocumentTemplate(
            name='系统默认 PI 模板',
            code='system-default',
            template_type='xlsx',
            filename=SYSTEM_DEFAULT_TEMPLATE_FILENAME,
            active=True,
            is_default=DocumentTemplate.query.filter_by(is_default=True).count() == 0,
            notes='与系统默认 PDF 同版式，可下载编辑后替换。',
            created_by='system',
        )
        db.session.add(template)
    else:
        template.template_type = 'xlsx'
        template.filename = SYSTEM_DEFAULT_TEMPLATE_FILENAME
        template.active = True
        if not template.notes or '无需上传' in template.notes:
            template.notes = '与系统默认 PDF 同版式，可下载编辑后替换。'
    db.session.commit()
    return template


def _ensure_qisuo_legacy_template(app_instance):
    """Install the optional QISUO legacy layout without changing the default."""
    if not os.path.isfile(QISUO_LEGACY_TEMPLATE_SOURCE):
        return None
    validate_template(QISUO_LEGACY_TEMPLATE_SOURCE)
    template = DocumentTemplate.query.filter_by(code='qisuo-legacy').first()
    template_dir = app_instance.config['DOCUMENT_TEMPLATE_DIR']
    current_path = ''
    if template and template.template_type == 'xlsx' and template.filename:
        filename = os.path.basename(template.filename)
        if filename == template.filename:
            current_path = os.path.join(template_dir, filename)

    # An administrator may replace this template later.  Keep that uploaded
    # copy. Refresh only the known built-in filename during upgrades.
    if current_path and os.path.isfile(current_path):
        if os.path.basename(current_path) == QISUO_LEGACY_TEMPLATE_FILENAME:
            shutil.copy2(QISUO_LEGACY_TEMPLATE_SOURCE, current_path)
            validate_template(current_path)
        template.active = True
        template.is_default = False
        db.session.commit()
        return template

    if not current_path or not os.path.isfile(current_path):
        installed_path = os.path.join(template_dir, QISUO_LEGACY_TEMPLATE_FILENAME)
        if not os.path.isfile(installed_path):
            shutil.copy2(QISUO_LEGACY_TEMPLATE_SOURCE, installed_path)
        validate_template(installed_path)
        if not template:
            template = DocumentTemplate(
                name='QISUO 旧版格式',
                code='qisuo-legacy',
                template_type='xlsx',
                filename=QISUO_LEGACY_TEMPLATE_FILENAME,
                active=True,
                is_default=False,
                notes='QISUO 旧版 Excel 单据，可下载编辑后替换。',
                created_by='system',
            )
            db.session.add(template)
        else:
            template.template_type = 'xlsx'
            template.filename = QISUO_LEGACY_TEMPLATE_FILENAME
            template.active = True
            template.is_default = False
    db.session.commit()
    return template


def _ensure_trade_contract_template(app_instance):
    """Install the optional contract once, preserving administrator replacements."""
    source = os.path.join(APP_ROOT, 'assets', 'trade_contract_template.xlsx')
    validate_template(source)
    template = DocumentTemplate.query.filter_by(code='trade-contract').first()
    filename = 'trade-contract.xlsx'
    if template:
        # Preserve template activation/default decisions and custom uploads.
        if template.filename != filename:
            return template
    destination = os.path.join(app_instance.config['DOCUMENT_TEMPLATE_DIR'], filename)
    shutil.copy2(source, destination)
    if not template:
        template = DocumentTemplate(
            name='进出口贸易合同（中英双语）', code='trade-contract',
            template_type='xlsx', filename=filename, active=True,
            is_default=False, created_by='system',
            notes='合同号使用 PI 编号；保险固定由卖方承担。',
        )
        db.session.add(template)
    db.session.commit()
    return template


def _validate_packing_template(path, compact=False):
    """Validate a packing master without accepting macros or arbitrary files."""
    from openpyxl import load_workbook
    try:
        workbook = load_workbook(path, read_only=True, data_only=False)
        sheet = workbook.active
        if compact and (sheet.max_column < 6 or sheet.max_row < 11):
            raise TemplateError('100×150 装箱单模板结构不完整。')
        if not compact and (sheet.max_column < 14 or sheet.max_row < 12):
            raise TemplateError('标准装箱单模板结构不完整。')
        workbook.close()
    except TemplateError:
        raise
    except Exception as exc:
        raise TemplateError(f'无法读取装箱单模板：{exc}') from exc


def _ensure_packing_templates(app_instance):
    """Install editable packing masters while preserving admin replacements."""
    template_dir = app_instance.config['DOCUMENT_TEMPLATE_DIR']
    for code, (name, asset_name, template_type) in PACKING_TEMPLATE_DEFINITIONS.items():
        source_path = os.path.join(APP_ROOT, 'assets', asset_name)
        if not os.path.isfile(source_path):
            raise RuntimeError(f'Built-in packing template is missing: {asset_name}')
        compact = template_type == 'packing_compact'
        _validate_packing_template(source_path, compact)
        template = DocumentTemplate.query.filter_by(code=code).first()
        if template and template.filename:
            current_path = os.path.join(template_dir, os.path.basename(template.filename))
            # Uploaded UUID filenames are administrator replacements and survive upgrades.
            if os.path.isfile(current_path) and template.filename != asset_name:
                continue
        installed_path = os.path.join(template_dir, asset_name)
        shutil.copy2(source_path, installed_path)
        if not template:
            template = DocumentTemplate(code=code, name=name, created_by='system')
            db.session.add(template)
        template.template_type = template_type
        template.filename = asset_name
        template.active = True
        template.is_default = False
        template.notes = (
            '每箱一页，白底黑字，显示 PI、业务员、品名、规格和尺寸重量。'
            if compact else '完整字段版式，适合归档和常规打印。'
        )
    db.session.commit()


def _ensure_customs_template():
    from sqlalchemy.dialects.sqlite import insert

    db.session.execute(insert(DocumentTemplate).values(
        code=CUSTOMS_TEMPLATE_CODE, name='报关资料 Excel',
        template_type='customs', created_by='system',
    ).on_conflict_do_nothing(index_elements=['code']))
    db.session.commit()


def _migrate_contact_snapshots():
    from sqlalchemy import text
    for row in db.session.execute(text("SELECT id, contact_person, email, phone FROM customers WHERE contacts IS NULL")).mappings().all():
        entries = []
        if row['contact_person'] or row['email'] or row['phone']:
            entries = [{'id': 'legacy', 'name': row['contact_person'] or '',
                        'email': row['email'] or '', 'phone': row['phone'] or '',
                        'position': '', 'whatsapp': '', 'wechat': '', 'note': '', 'is_default': True}]
        db.session.execute(text("UPDATE customers SET contacts=:value WHERE id=:id AND contacts IS NULL"),
                           {'id': row['id'], 'value': json.dumps(entries, ensure_ascii=False)})
    for row in db.session.execute(text("SELECT p.id, c.contact_person, c.email, c.phone FROM pis p LEFT JOIN customers c ON c.id=p.customer_id WHERE p.contact_snapshot IS NULL")).mappings().all():
        snapshot = {'name': row['contact_person'] or '', 'email': row['email'] or '',
                    'phone': row['phone'] or '', 'position': '', 'whatsapp': '', 'wechat': '', 'note': ''}
        db.session.execute(text("UPDATE pis SET contact_snapshot=:value WHERE id=:id AND contact_snapshot IS NULL"),
                           {'id': row['id'], 'value': json.dumps(snapshot, ensure_ascii=False)})
    db.session.commit()


def create_app():
    app = Flask(__name__)
    secret_key = os.environ.get('SECRET_KEY', '').strip()
    if secret_key == 'replace-with-a-long-random-value':
        secret_key = ''
    if not secret_key:
        if os.environ.get('FLASK_ENV') == 'production':
            raise RuntimeError('SECRET_KEY must be set in production')
        secret_key = 'development-only-change-before-production'
    app.config['SECRET_KEY'] = secret_key
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.environ.get('SESSION_COOKIE_SECURE', '0') == '1',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        WTF_CSRF_TIME_LIMIT=12 * 60 * 60,
        ONLINE_OFFICE_URL=os.environ.get('ONLINE_OFFICE_URL', '').strip().rstrip('/'),
        ONLINE_OFFICE_PI_ORIGIN=os.environ.get('ONLINE_OFFICE_PI_ORIGIN', '').strip().rstrip('/'),
        ONLINE_OFFICE_SECRET=os.environ.get('ONLINE_OFFICE_SECRET', '').strip(),
    )
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    CSRFProtect(app)

    # Database — use env var DATABASE_DIR for Vercel, default to instance/
    db_dir = os.environ.get('DATABASE_DIR', os.path.join(APP_ROOT, 'instance'))
    db_path = os.path.join(db_dir, 'pi_manager.db')
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'connect_args': {'timeout': 30}}
    app.config['TEMPLATES_AUTO_RELOAD'] = os.environ.get('FLASK_ENV') != 'production'

    # PDF output directory — use env var PDF_DIR for Vercel
    pdf_dir = os.environ.get('PDF_DIR', os.path.join(APP_ROOT, 'pdf'))
    app.config['PDF_DIR'] = pdf_dir
    upload_dir = os.environ.get('UPLOAD_DIR', os.path.join(APP_ROOT, 'static', 'uploads'))
    app.config['UPLOAD_DIR'] = upload_dir
    document_template_dir = os.path.join(upload_dir, 'document_templates')
    app.config['DOCUMENT_TEMPLATE_DIR'] = document_template_dir
    backup_dir = os.environ.get('BACKUP_DIR', os.path.join(APP_ROOT, 'backups'))
    app.config['BACKUP_DIR'] = backup_dir
    app.config['MAX_CONTENT_LENGTH'] = int(os.environ.get('MAX_UPLOAD_MB', '32')) * 1024 * 1024
    os.makedirs(pdf_dir, exist_ok=True)
    os.makedirs(upload_dir, exist_ok=True)
    os.makedirs(document_template_dir, exist_ok=True)
    os.makedirs(backup_dir, exist_ok=True)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)

    # Restore database from Vercel Blob if available
    blob_sync.init_db(db_path)

    db.init_app(app)

    with app.app_context():
        with db.engine.connect() as connection:
            connection.exec_driver_sql('PRAGMA journal_mode=WAL')
        migrate_payroll_accounts(db.engine)
        migrate_office_draft_versions(db.engine)
        db.create_all()
        _migrate_db()
        seed_currencies()
        seed_default_department()
        _migrate_contact_snapshots()
        _ensure_customer_types()

        # The built-in design is a real editable Excel source.  Excel download
        # and PDF conversion both use this same file, so their layouts match.
        _ensure_system_default_template(app)
        _ensure_qisuo_legacy_template(app)
        _ensure_trade_contract_template(app)
        _ensure_packing_templates(app)
        _ensure_customs_template()

        # Seed default salespersons
        default_sp = [
            ('Shu Kei', '+86 17712333882', 'fantastic10086@gmail.com', '01075605503423165909'),
            ('Limon', '+86 15301506008', 'limon@qisuowelding.com', '0302320103321509442'),
            ('Kristi', '+86 18112500618', 'kristi@qisuowelding.com', '03236802374626412929'),
            ('Lu Yan', '+86 18019696608', 'luyan@qisuowelding.com', '0354364226451227898'),
            ('Yuna', '', '', ''),
            ('Delia', '', '', ''),
            ('Bai.', '', '', ''),
            ('Ma jilan', '', '', '036944123839016306'),
            ('QinQin', '18118336008', '', '2248391749772992006'),
        ]
        for name, phone, email, dt_uid in default_sp:
            if not Salesperson.query.filter_by(name=name).first():
                db.session.add(Salesperson(name=name, phone=phone, email=email, dingtalk_user_id=dt_uid))
        db.session.commit()

        # Seed default accounts (by name, won't overwrite existing)
        default_accounts = [
            ('克利斯达-农行', 'CHANGZHOU KLISTA INTERNATIONAL TRADE CO.LTD', 'AGRICULTURAL BANK OF CHINA H.O.BEIJING', '10618114040004700', 'ABOCCNBJ', 'klista', 'USD'),
            ('QISUO-花旗', 'Changzhou Q1 Suo Welding And Cutting Equipment Co., Ltd.', 'CITIBANK N. A. HONG KONG BRANCH', '39740000004173', 'CITIHKHXXXX', 'qisuo', 'USD'),
            ('姜舒棋的支付宝', 'CHANGZHOU KLISTA INTERNATIONAL TRADE CO.LTD', 'Alipay', '17712333882', '', 'klista', 'RMB'),
            ('姜舒棋的微信', 'CHANGZHOU KLISTA INTERNATIONAL TRADE CO.LTD', 'Wechat', '17712333882', '', 'klista', 'RMB'),
            ('戚所-阿里链接', 'Changzhou Q1 Suo Welding And Cutting Equipment Co., Ltd.', 'Alibaba', '', '', 'qisuo', 'USD'),
            ('克利斯达-阿里链接', 'CHANGZHOU KLISTA INTERNATIONAL TRADE CO.LTD', 'Alibaba', '', '', 'klista', 'USD'),
        ]
        for name, co_name, bank_name, acct_no, swift, brand, currency in default_accounts:
            if not Account.query.filter_by(name=name).first():
                db.session.add(Account(name=name, company_name=co_name, bank_name=bank_name, account_no=acct_no, swift_code=swift, brand=brand, currency=currency))
        db.session.commit()

        # Customer-facing PI adjustments and internal order costs are two
        # independent concepts.  A PI adjustment changes the amount charged to
        # the customer and therefore needs an English label for exported
        # documents.  An expense is an internal cost and only affects profit.
        default_shipping_notes = [
            ('运费', 'Freight'),
            ('国际运费', 'International Freight'),
            ('国内运费', 'Domestic Freight'),
            ('折扣', 'Discount'),
            ('样品费', 'Sample Fee'),
            ('手续费', 'Handling Fee'),
            ('其他调整', 'Other Adjustment'),
        ]
        legacy_shipping_notes = [
            row[0].strip() for row in
            db.session.query(PI.shipping_note).filter(
                PI.shipping_note.isnot(None), PI.shipping_note != ''
            ).distinct().all()
            if row[0] and row[0].strip()
        ]
        shipping_note_english = dict(default_shipping_notes)
        shipping_note_values = [value for value, _english in default_shipping_notes]
        for position, value in enumerate(shipping_note_values + legacy_shipping_notes, 1):
            option = FieldOption.query.filter_by(
                field_key='shipping_note', value=value
            ).first()
            if not option:
                option = FieldOption(
                    field_key='shipping_note', value=value,
                    english_value=shipping_note_english.get(value, value),
                    sort_order=position * 10,
                )
                db.session.add(option)
            elif not (option.english_value or '').strip():
                option.english_value = shipping_note_english.get(value, value)

        if not FieldOption.query.filter_by(field_key='_seed', value='customer_source').first():
            from sqlalchemy.dialects.sqlite import insert
            sources = ['阿里巴巴国际站', '中国制造网', '独立站', 'Google 搜索', 'Facebook',
                       'WhatsApp', '展会', '老客户介绍', '主动开发', '其他']
            rows = [dict(field_key='customer_source', value=name, sort_order=i * 10)
                    for i, name in enumerate(sources, 1)]
            rows.append(dict(field_key='_seed', value='customer_source', sort_order=0))
            db.session.execute(insert(FieldOption).values(rows).on_conflict_do_nothing())
            db.session.commit()

        if not FieldOption.query.filter_by(field_key='_seed', value='freight_forwarder').first():
            for position, value in enumerate(['客户货代', '上海夏梅', '深圳彭女士'], 1):
                db.session.add(FieldOption(field_key='freight_forwarder', value=value, sort_order=position * 10))

            db.session.add(FieldOption(field_key='_seed', value='freight_forwarder'))

        default_expense_categories = [
            '实际运费', '报关费', '保险费', '平台服务费',
            '仓储费', '检验费', '其他成本',
        ]
        legacy_expense_categories = [
            row[0].strip() for row in
            db.session.query(Expense.category).filter(
                Expense.category.isnot(None), Expense.category != ''
            ).distinct().all()
            if row[0] and row[0].strip()
        ]
        for position, value in enumerate(
            default_expense_categories + legacy_expense_categories, 1
        ):
            if not FieldOption.query.filter_by(
                field_key='expense_category', value=value
            ).first():
                db.session.add(FieldOption(
                    field_key='expense_category', value=value,
                    sort_order=position * 10,
                ))

        default_price_terms = [
            'EXW Changzhou', 'FOB Shanghai', 'CFR', 'CIF', 'DAP', 'DDP',
        ]
        default_delivery_times = [
            '7-15 days after receipt of payment',
            '15-20 days after receipt of payment',
            '20-30 days after receipt of payment',
        ]
        for field_key, values in (
            ('price_terms', default_price_terms),
            ('delivery_time', default_delivery_times),
        ):
            for position, value in enumerate(values, 1):
                if not FieldOption.query.filter_by(
                    field_key=field_key, value=value
                ).first():
                    db.session.add(FieldOption(
                        field_key=field_key, value=value,
                        sort_order=position * 10,
                    ))
        db.session.commit()

        # Store the English label on each PI as a historical snapshot.  Editing
        # a field option later must not silently change an issued document.
        english_by_value = {
            option.value: (option.english_value or option.value)
            for option in FieldOption.query.filter_by(
                field_key='shipping_note'
            ).all()
        }
        for pi in PI.query.filter(
            PI.shipping_note.isnot(None), PI.shipping_note != '',
            (PI.shipping_note_en.is_(None)) | (PI.shipping_note_en == ''),
        ).all():
            pi.shipping_note_en = english_by_value.get(pi.shipping_note, pi.shipping_note)
        db.session.commit()

        # Seed default customers from CSV (only if empty)
        if Customer.query.count() == 0:
            _seed_customers_from_csv()

        # Seed default products from CSV (only if empty)
        if Product.query.count() == 0:
            _seed_products_from_csv()

        # Never create accounts with a known default password.
        default_users = []
        if User.query.count() == 0:
            initial_password = os.environ.get('INITIAL_ADMIN_PASSWORD', '').strip()
            if len(initial_password) < 10:
                raise RuntimeError('INITIAL_ADMIN_PASSWORD (10+ characters) is required for an empty database')
            default_users.append(('admin', 'admin', initial_password, 'admin', ''))
        for account, uname, pwd, role, sp in default_users:
            if not User.query.filter_by(account=account).first():
                db.session.add(User(
                    account=account,
                    username=uname,
                    password_hash=generate_password_hash(pwd),
                    role=role,
                    salesperson_name=sp,
                    must_change_password=True,
                ))
        db.session.commit()

    @event.listens_for(db.session, 'after_commit')
    def _mark_db_dirty_after_commit(session_):
        if has_request_context():
            g.db_dirty = True

    # Auto-sync database to Vercel Blob after write requests
    @app.after_request
    def _sync_to_blob(response):
        blob_enabled = bool(os.environ.get('BLOB_READ_WRITE_TOKEN', '').strip())
        if blob_enabled and getattr(g, 'db_dirty', False) and 200 <= response.status_code < 400:
            db_path = os.environ.get('DATABASE_DIR', os.path.join(APP_ROOT, 'instance'))
            db_path = os.path.join(db_path, 'pi_manager.db')
            if not blob_sync.sync_db(db_path):
                error = blob_sync.get_last_error()
                current_app.logger.error('Database changed but Blob sync failed: %s', error)
                message = 'Database saved locally, but cloud persistence failed.'
                if error:
                    message = f'{message} {error}'
                flash(message, 'danger')
        return response

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        if request.endpoint != 'template_office.field_panel' or response.status_code != 200:
            response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        # Cache application assets and derived product thumbnails in the
        # browser.  They contain no customer or financial data and their URLs
        # are stable, so forcing them through the server on every page made the
        # authenticated application unnecessarily slow.
        if request.endpoint == 'static':
            response.headers['Cache-Control'] = 'public, max-age=3600, must-revalidate'
            response.headers.pop('Pragma', None)
            response.headers.pop('Expires', None)
        elif (request.endpoint == 'customer_file_thumbnail'
              or (request.endpoint == 'uploaded_product_thumbnail'
                  and not getattr(g, 'private_pi_image', False))):
            response.headers['Cache-Control'] = 'private, max-age=604800, immutable'
            response.headers.pop('Pragma', None)
            response.headers.pop('Expires', None)
            response.vary.add('Cookie')
        # Business pages, JSON responses, original uploads and generated files
        # can contain customer and financial data.  Keep those out of caches.
        elif session.get('user_id'):
            response.headers['Cache-Control'] = 'private, no-store, max-age=0, must-revalidate'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
        if request.is_secure:
            response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
        return response

    return app


app = create_app()

@app.errorhandler(StaleDataError)
def handle_stale_data(_error):
    db.session.rollback()
    flash('其他用户已先保存该记录，系统已阻止旧页面覆盖新数据。', 'warning')
    return redirect(request.referrer or url_for('index'))

@app.before_request
def enforce_password_change():
    if 'user_id' not in session:
        return None
    user = get_current_user()
    if not user or not user.active or session.get('auth_version') != user.auth_version:
        session.clear()
        return redirect(url_for('login'))
    if request.endpoint in {'profile', 'logout', 'static'}:
        return None
    if user and user.must_change_password:
        flash('请先修改临时密码后再继续使用。', 'warning')
        return redirect(url_for('profile'))
    return None


@app.before_request
def enforce_maintenance_mode():
    state = _maintenance_state()
    if not state['enabled']:
        return None
    if request.endpoint in {
        'static', 'favicon', 'login', 'login_account_name', 'logout',
        'maintenance_page',
    }:
        return None
    if is_admin():
        return None
    return render_template('maintenance.html', maintenance=state), 503


@app.route('/maintenance')
def maintenance_page():
    state = _maintenance_state()
    if not state['enabled'] or is_admin():
        return redirect(url_for('index'))
    return render_template('maintenance.html', maintenance=state), 503


# ── Helper ─────────────────────────────────────────────────────────────
@app.context_processor
def pi_submission_context():
    from customer_adjustments import adjustment_rows
    if request.endpoint == 'pi_create':
        return {'pi_submission_token': request.form.get('pi_submission_token', '') or uuid.uuid4().hex, 'adjustment_rows': adjustment_rows}
    return {'adjustment_rows': adjustment_rows}


def _generate_pi_number():
    """Reserve the next daily number under SQLite's transaction write lock."""
    from sqlalchemy import text
    day = date.today().strftime('%Y%m%d')
    prefix = f'PI-{day}-'
    # This write serializes allocation across all workers, including PI copies.
    db.session.execute(text('INSERT OR IGNORE INTO pi_number_sequences (day, last_number) VALUES (:day, 0)'), {'day': day})
    sequence = db.session.get(PINumberSequence, day, populate_existing=True)
    existing = db.session.query(PI.pi_number).filter(PI.pi_number.like(prefix + '%')).all()
    last = max([int(number[len(prefix):]) for number, in existing if number[len(prefix):].isdigit()] or [0])
    sequence.last_number = max(sequence.last_number, last) + 1
    db.session.flush()
    return f'{prefix}{sequence.last_number:03d}'


def _reserve_pi_submission():
    from sqlalchemy import text
    token = request.form.get('pi_submission_token', '').strip()
    if not token:
        # Old browser tabs have no token: identical legacy payloads share a key.
        payload = {k: request.form.getlist(k) for k in sorted(request.form) if k != 'csrf_token'}
        token = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', token):
        abort(400, description='提交标识无效，请重新打开新建页面。')
    owner = get_current_user().id
    db.session.execute(text('INSERT OR IGNORE INTO pi_create_submissions (token, owner_id, created_at) VALUES (:token, :owner, :created)'),
                       {'token': token, 'owner': owner, 'created': datetime.utcnow()})
    submission = db.session.get(PICreateSubmission, token, populate_existing=True)
    if submission.owner_id != owner:
        abort(409, description='提交标识已使用，请重新打开新建页面。')
    return submission


def _parse_customer_adjustments(form, previous=None):
    from customer_adjustments import adjustment_rows
    raw = form.get('customer_adjustments_json')
    if raw is None:
        return None
    try:
        entries = json.loads(raw)
    except (ValueError, TypeError):
        raise ValueError('费用明细格式无效。')
    if not isinstance(entries, list) or len(entries) > 30:
        raise ValueError('客户费用/折扣最多30条。')
    old = {row['name']: row for row in adjustment_rows(previous)} if previous else {}
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('费用明细格式无效。')
        try:
            amount = float(entry.get('amount', 0))
        except (TypeError, ValueError):
            raise ValueError('费用金额必须为有效数字。')
        if not math.isfinite(amount):
            raise ValueError('费用金额必须为有效数字。')
        amount = round(amount, 2)
        if not amount:
            continue
        name = str(entry.get('name', '')).strip()
        if not name:
            raise ValueError('每条非零费用都必须选择类型。')
        name = _managed_field_value('shipping_note', name, name if name in old else '')
        english = _managed_field_english('shipping_note', name, name if name in old else '', old.get(name, {}).get('english', ''))
        rows.append({'name': name, 'english': english or name, 'amount': amount})
    return rows


def _apply_customer_adjustment_rows(pi, rows):
    if rows is not None:
        pi.customer_adjustments = rows
        pi.shipping_cost = round(sum(row['amount'] for row in rows), 2)
        pi.shipping_note = rows[0]['name'] if rows else ''
        pi.shipping_note_en = rows[0]['english'] if rows else ''


def _nonnegative_float(value, field_name):
    try:
        number = float(str(value or '0').strip() or '0')
    except (TypeError, ValueError):
        raise ValueError(f'{field_name}必须是有效数字。')
    if not math.isfinite(number) or number < 0:
        raise ValueError(f'{field_name}不能为负数或无效值。')
    return number

def _signed_float(value, field_name):
    """Parse a finite signed amount; negative adjustments represent discounts."""
    try:
        number = float(str(value or '0').strip() or '0')
    except (TypeError, ValueError):
        raise ValueError(f'{field_name}必须是有效数字。')
    if not math.isfinite(number):
        raise ValueError(f'{field_name}必须是有效数字。')
    return number

def _positive_int(value, field_name):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f'{field_name}必须是整数。')
    if number <= 0:
        raise ValueError(f'{field_name}必须大于 0。')
    return number

def _pi_unit_price(value):
    return float(Decimal(str(value)).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP))


def _pi_line_amount(price, quantity):
    return float((Decimal(str(price)) * quantity).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _submitted_pi_items(form, allow_inactive_ids=None, allowed_image_sources=None):
    """Load selected products in the explicit order maintained by the UI."""
    allow_inactive_ids = set(allow_inactive_ids or ())
    product_ids = []
    seen = set()

    # Numeric object keys in JavaScript are enumerated by numeric value, not by
    # click order.  The PI forms therefore submit a separate ordered id list.
    # Keep the selected_* fallback for old clients and saved browser pages.
    raw_order = str(form.get('product_order', '') or '').strip()
    if raw_order:
        ordered_values = []
        if raw_order.startswith('['):
            try:
                parsed = json.loads(raw_order)
                ordered_values = parsed if isinstance(parsed, list) else []
            except (TypeError, ValueError, json.JSONDecodeError):
                ordered_values = []
        else:
            ordered_values = raw_order.split(',')
        for value in ordered_values:
            try:
                product_id = int(value)
            except (TypeError, ValueError):
                continue
            if (
                product_id != 0
                and product_id not in seen
                and form.get(f'selected_{product_id}') == 'on'
            ):
                seen.add(product_id)
                product_ids.append(product_id)

    for key in form.keys():
        if not key.startswith('selected_') or form.get(key) != 'on':
            continue
        try:
            product_id = int(key[len('selected_'):])
        except (TypeError, ValueError):
            continue
        if product_id != 0 and product_id not in seen:
            seen.add(product_id)
            product_ids.append(product_id)

    row_ids = product_ids
    row_products = {}
    for row_id in row_ids:
        try:
            row_products[row_id] = int(form.get(f'row_product_{row_id}', row_id))
        except (TypeError, ValueError):
            abort(400)
    product_ids = list(set(row_products.values()))
    products_by_id = {}
    # Chunk the lookup so even unusually large PIs stay below SQLite's bound
    # parameter limit.  Normal PIs execute only one small query.
    for start in range(0, len(product_ids), 500):
        chunk = product_ids[start:start + 500]
        for product in Product.query.filter(Product.id.in_(chunk)).all():
            if product.active or product.id in allow_inactive_ids:
                products_by_id[product.id] = product

    selected_items = []
    total_amount = 0.0
    for row_id in row_ids:
        product_id = row_products[row_id]
        product = products_by_id.get(product_id)
        if not product:
            continue
        try:
            quantity = int(form.get(f'qty_{row_id}', '1').strip() or '1')
        except (AttributeError, TypeError, ValueError):
            quantity = 1
        weight_key = f'unit_weight_kg_{row_id}'
        try:
            raw_weight = str(form.get(weight_key) or '').strip()
            unit_weight_kg = (_nonnegative_float(raw_weight, '单重（kg）') if raw_weight else None) if weight_key in form else product.unit_weight_kg
        except ValueError as exc:
            abort(400, description=str(exc))
        unit_price_raw = form.get(f'unit_price_{row_id}', '')
        try:
            unit_price = _nonnegative_float(
                unit_price_raw if str(unit_price_raw or '').strip() else product.unit_price,
                '产品单价',
            )
        except ValueError:
            continue
        if quantity <= 0:
            continue
        name = form.get(f'item_name_{row_id}')
        spec = form.get(f'item_spec_{row_id}')
        if name is not None:
            name = name.strip()
            if not name or len(name) > 200:
                abort(400, description='PI 产品名称不能为空且不能超过 200 个字符。')
        if spec is not None:
            spec = spec.strip()
            if len(spec) > 200:
                abort(400, description='PI 产品规格不能超过 200 个字符。')
        code = form.get(f'item_code_{row_id}')
        if code is not None:
            code = code.strip()
            if len(code) > 200:
                abort(400, description='PI 产品编码不能超过 200 个字符。')
        image_mode = form.get(f'item_image_mode_{row_id}', 'keep')
        image_source = form.get(f'item_image_source_{row_id}', '') or ''
        if image_mode not in {'keep', 'catalog', 'clear'}:
            abort(400, description='产品图片操作无效。')
        if image_source and image_source not in (allowed_image_sources or set()):
            abort(400, description='不能引用其他 PI 的产品图片。')
        image_file = request.files.get(f'item_image_file_{row_id}') if has_request_context() else None
        if image_file and image_file.filename:
            _validate_pi_item_image(image_file)
        else:
            image_file = None
        unit_price = _pi_unit_price(unit_price)
        amount = _pi_line_amount(unit_price, quantity)
        selected_items.append({
            'row_id': row_id,
            'product': product,
            'item_id': form.get(f'row_item_{row_id}', type=int) if hasattr(form, 'get') else None,
            'explicit_row': f'row_product_{row_id}' in form,
            'sort_order': len(selected_items),
            'image_mode': image_mode, 'image_source': image_source, 'image_file': image_file,
            'name_override': name,
            'spec_override': spec,
            'code_override': code,
            'unit_weight_kg': unit_weight_kg,
            'weight_submitted': weight_key in form,
            'quantity': quantity,
            'unit_price': unit_price,
            'amount': amount,
        })
        total_amount += amount
    return selected_items, round(total_amount, 2)

BANK_SNAPSHOT_FIELDS = (
    'bank_beneficiary_name', 'bank_account_no', 'bank_country_region',
    'bank_beneficiary_address', 'bank_name', 'bank_address',
    'bank_swift_code', 'bank_code', 'bank_branch_code', 'bank_currency',
)


def _apply_bank_snapshot(pi, account, freeform='', preserve_existing=False):
    """Apply a complete, historical receiving-account snapshot to one PI."""
    if account:
        pi.bank_receiving_account_id = account.id
        pi.bank_info = account.bank_info()
        for field, value in account.snapshot().items():
            setattr(pi, field, value)
        return
    if is_admin():
        pi.bank_info = (freeform or '').strip() or (
            pi.bank_info if preserve_existing else ''
        )
        if not preserve_existing:
            pi.bank_receiving_account_id = None
            for field in BANK_SNAPSHOT_FIELDS:
                setattr(pi, field, '')


def _legacy_account_bank_info(account):
    """Return the short bank text generated by releases before full snapshots."""
    parts = []
    if account.bank_name:
        parts.append(account.bank_name)
    if account.account_no:
        parts.append(f'A/C: {account.account_no}')
    if account.swift_code:
        parts.append(f'SWIFT: {account.swift_code}')
    return '\n'.join(parts)

def _normalized_bank_text(value):
    """Ignore transport newline differences, never changes to bank content."""
    return (value or '').replace('\r\n', '\n').replace('\r', '\n').strip()


def _matching_account_for_pi(pi, accounts=None):
    """Return the account originally saved on the PI when it still exists."""
    account_id = getattr(pi, 'bank_receiving_account_id', None)
    if account_id:
        return accounts.get(account_id) if accounts is not None else db.session.get(Account, account_id)
    pi_currency = (pi.currency or 'USD').upper()
    saved_bank_info = _normalized_bank_text(pi.bank_info)
    saved_account_no = (getattr(pi, 'bank_account_no', '') or '').strip()
    candidates = []
    pool = (accounts.values() if accounts is not None else
            Account.query.filter_by(currency=pi_currency).order_by(Account.name).all())
    for account in pool:
        if account.currency != pi_currency:
            continue
        if saved_account_no and saved_account_no == (account.account_no or '').strip():
            saved_bank = (getattr(pi, 'bank_name', '') or '').strip()
            saved_beneficiary = (getattr(pi, 'bank_beneficiary_name', '') or '').strip()
            if saved_bank and saved_bank != (account.bank_name or '').strip():
                continue
            if saved_beneficiary and saved_beneficiary != (account.company_name or '').strip():
                continue
            candidates.append(account)
        elif saved_bank_info and saved_bank_info in {
            _normalized_bank_text(account.bank_info()), _normalized_bank_text(_legacy_account_bank_info(account))
        }:
            candidates.append(account)
    return candidates[0] if len(candidates) == 1 else None


def _account_brands_from_form(form):
    values = form.getlist('brand')
    if not values or any(b not in {'klista', 'qisuo'} for b in values):
        raise ValueError('请至少选择一个有效的所属品牌。')
    return ','.join(b for b in ('klista', 'qisuo') if b in values)


def _validate_export_account_brand(export_pi, template=None):
    account = _matching_account_for_pi(export_pi)
    if not account:
        raise ValueError('无法确认当前收款账户，请选择收款账户；旧账户不存在或信息不唯一时需先完善账户。')
    # Verify the outward bank text still belongs to the saved bank group.
    # Account edits may change current metadata; reconstruct the historical
    # snapshot instead of comparing it to the current account details.
    if any(getattr(export_pi, field, '') for field in BANK_SNAPSHOT_FIELDS):
        snapshot = Account(**{
            field: getattr(export_pi, bank_field, '') or ''
            for field, bank_field in (
                ('company_name', 'bank_beneficiary_name'), ('account_no', 'bank_account_no'),
                ('country_region', 'bank_country_region'), ('beneficiary_address', 'bank_beneficiary_address'),
                ('bank_name', 'bank_name'), ('bank_address', 'bank_address'),
                ('swift_code', 'bank_swift_code'), ('bank_code', 'bank_code'),
                ('branch_code', 'bank_branch_code'), ('currency', 'bank_currency'),
            )
        })
    else:
        snapshot = account
    if _normalized_bank_text(export_pi.bank_info) not in {
        _normalized_bank_text(snapshot.bank_info()), _normalized_bank_text(_legacy_account_bank_info(snapshot))
    }:
        raise ValueError('银行信息与已关联收款账户快照不一致，禁止预览和导出。请通过收款账户选择整组切换。')
    if not account.brands:
        raise ValueError('收款账户未设置所属品牌，请先在收款账户管理中补充品牌。')
    if export_pi.company not in account.brands:
        raise ValueError(f'公司抬头 {str(export_pi.company).upper()} 与收款账户“{account.name}”所属品牌（{account.brand_label}）不一致，禁止预览和导出。请更换抬头或收款账户。')
    expected = _company_name(SimpleNamespace(company=export_pi.company))
    normalize = lambda value: ''.join(c for c in value.casefold() if c.isalnum())
    if normalize(_company_name(export_pi)) != normalize(expected):
        raise ValueError('当前公司名称与所选公司抬头不一致，禁止预览和导出。请恢复所选公司的标准名称。')
    if template and template.template_type == 'xlsx':
        from openpyxl import load_workbook
        workbook = load_workbook(_template_file_path(template), read_only=True, data_only=False)
        try:
            # Existing company headers are in the first six rows. Detect fixed
            # KLISTA/QISUO titles in uploaded sources, alongside dynamic headers.
            for row in workbook.active.iter_rows(min_row=1, max_row=6):
                for cell in row:
                    text = str(cell.value or '').casefold()
                    fixed_brands = [brand for brand in ('klista', 'qisuo') if brand in text]
                    if any(brand != export_pi.company for brand in fixed_brands):
                        raise ValueError('模板顶部包含与所选公司不一致的固定抬头，禁止预览和导出。请更换模板或使用动态公司抬头。')
        finally:
            workbook.close()



def _normalize_payment_reference(value):
    return ''.join(str(value or '').split()).casefold()

def _snapshot(obj, fields):
    result = {}
    for field in fields:
        value = getattr(obj, field, None)
        if isinstance(value, (datetime, date)):
            value = value.isoformat()
        result[field] = value
    return result

def _audit(action, entity_type, entity_id=None, summary='', before=None, after=None):
    """Add an append-only audit event to the current database transaction."""
    user = get_current_user() if has_request_context() else None
    db.session.add(AuditLog(
        user_id=user.id if user else None,
        username=user.username if user else 'system',
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        summary=summary[:300],
        before_json=json.dumps(before or {}, ensure_ascii=False, default=str),
        after_json=json.dumps(after or {}, ensure_ascii=False, default=str),
        ip_address=(request.remote_addr or '')[:64] if has_request_context() else '',
    ))

def _require_current_password(*, flash_error=True):
    user = get_current_user()
    password = request.form.get('current_password', '')
    if not user or not check_password_hash(user.password_hash, password):
        if flash_error:
            flash('当前登录密码不正确。', 'danger')
        return False
    return True

def _submitted_version(obj):
    try:
        return int(request.form.get('version', '0'))
    except (TypeError, ValueError):
        return 0

def _active_payments(pi_id):
    return Payment.query.filter_by(pi_id=pi_id).filter(Payment.deleted_at.is_(None)).order_by(Payment.created_at).all()

def _recalculate_pi_payments(pi):
    """Recalculate payment aggregates without changing downstream records."""
    payments = _active_payments(pi.id)
    total_paid = sum(p.amount + (p.fee or 0) for p in payments)
    pi.received_amount = round(sum(p.amount for p in payments), 2)
    pi.paid = round(total_paid, 2) >= round(pi.grand_total, 2)
    pi.version = (pi.version or 1) + 1
    return total_paid

def _recalculate_customer_deal(customer):
    pis = PI.query.filter_by(customer_id=customer.id).filter(PI.deleted_at.is_(None)).all()
    total = 0.0
    for pi in pis:
        received_with_fee = sum(
            (payment.amount or 0) + (payment.fee or 0)
            for payment in pi.active_payments
        )
        # A customer cannot receive more deal credit from one PI than the
        # amount invoiced, even when an overpayment or fee crosses the total.
        deal_amount = min(max(received_with_fee, 0), max(pi.grand_total, 0))
        usd_total = sum(payment_to_usd(p, pi, (p.amount or 0) + (p.fee or 0))
                        for p in pi.active_payments)
        total += usd_total * (deal_amount / received_with_fee) if received_with_fee > 0 else 0
    customer.total_deal_usd = round(total, 2)
    promote_customer_with_deal(customer, audit=_audit)

def _validate_pi_item_image(file):
    from PIL import Image
    ext = os.path.splitext(secure_filename(file.filename or ''))[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.gif', '.webp'}:
        abort(400, description='产品图片仅支持 JPG、PNG、WebP、GIF。')
    file.stream.seek(0, 2)
    size = file.stream.tell()
    file.stream.seek(0)
    if size > 12 * 1024 * 1024:
        abort(400, description='单张产品图片最大 12 MB。')
    try:
        with Image.open(file.stream) as image:
            if image.width * image.height > 25_000_000:
                raise ValueError('Image dimensions are too large')
            image.verify()
    except Exception:
        abort(400, description='产品图片文件无效或尺寸过大。')
    finally:
        file.stream.seek(0)


def _apply_pi_item_image(item, submitted):
    file = submitted.get('image_file')
    if file:
        filename = _save_upload(file)
        if not filename:
            abort(400, description='产品图片保存失败。')
        item.image_override = filename
    elif submitted.get('image_mode') == 'catalog':
        item.image_override = None
    elif submitted.get('image_mode') == 'clear':
        item.image_override = ''
    elif submitted.get('image_source'):
        item.image_override = submitted['image_source']


def _can_access_pi_item_image(filename):
    if any(filename in _draft_images(draft) for draft in PIDraft.query.filter_by(owner_id=get_current_user().id).all()):
        return True
    return any(item.pi.deleted_at is None and can_access_pi(item.pi) for item in PIItem.query.filter_by(image_override=filename).all())


def _save_upload(file):
    """Save an uploaded file and return the filename."""
    if not file or file.filename == '':
        return ''
    filename = secure_filename(file.filename)
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.gif', '.webp'):
        return ''
    unique_name = f"{uuid.uuid4().hex}{ext}"
    target = os.path.join(current_app.config['UPLOAD_DIR'], unique_name)
    file.save(target)
    try:
        from PIL import Image
        with Image.open(target) as image:
            image.verify()
        with Image.open(target) as image:
            if image.width * image.height > 25_000_000:
                raise ValueError('Image dimensions are too large')
    except Exception:
        if os.path.exists(target):
            os.remove(target)
        return ''
    return unique_name


CUSTOMER_FILE_MIME_TYPES = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
    '.gif': 'image/gif', '.webp': 'image/webp', '.pdf': 'application/pdf',
    '.doc': 'application/msword',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xls': 'application/vnd.ms-excel',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.ppt': 'application/vnd.ms-powerpoint',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.txt': 'text/plain', '.csv': 'text/csv', '.zip': 'application/zip',
}
CUSTOMER_FILE_MAX_BYTES = 20 * 1024 * 1024


def _customer_file_original_name(filename):
    name = os.path.basename(str(filename or '').replace('\\', '/')).strip()
    name = re.sub(r'[\x00-\x1f\x7f]', '', name)
    return name[:255]


def _validate_customer_file(file):
    """Validate a private customer document before it enters managed storage."""
    original_name = _customer_file_original_name(file.filename)
    extension = os.path.splitext(original_name)[1].lower()
    if not original_name or extension not in CUSTOMER_FILE_MIME_TYPES:
        raise ValueError('仅支持图片、PDF、Word、Excel、PPT、TXT、CSV 和 ZIP 文件。')
    try:
        file.stream.seek(0, os.SEEK_END)
        size = file.stream.tell()
        file.stream.seek(0)
    except (AttributeError, OSError):
        raise ValueError(f'{original_name} 无法读取。')
    if size <= 0:
        raise ValueError(f'{original_name} 是空文件。')
    if size > CUSTOMER_FILE_MAX_BYTES:
        raise ValueError(f'{original_name} 超过单个文件 20 MB 限制。')

    try:
        if extension in {'.jpg', '.jpeg', '.png', '.gif', '.webp'}:
            from PIL import Image
            with Image.open(file.stream) as image:
                if image.width * image.height > 40_000_000:
                    raise ValueError('图片尺寸过大')
                image.verify()
        elif extension == '.pdf':
            if file.stream.read(5) != b'%PDF-':
                raise ValueError('PDF 文件头无效')
        elif extension in {'.docx', '.xlsx', '.pptx', '.zip'}:
            if not zipfile.is_zipfile(file.stream):
                raise ValueError('压缩文档结构无效')
            file.stream.seek(0)
            with zipfile.ZipFile(file.stream) as archive:
                infos = archive.infolist()
                if len(infos) > 2000 or sum(info.file_size for info in infos) > 200 * 1024 * 1024:
                    raise ValueError('压缩文档展开内容过大')
                if extension != '.zip' and '[Content_Types].xml' not in archive.namelist():
                    raise ValueError('Office 文档结构无效')
        elif extension in {'.doc', '.xls', '.ppt'}:
            if file.stream.read(8) != b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
                raise ValueError('旧版 Office 文档结构无效')
        elif extension in {'.txt', '.csv'}:
            sample = file.stream.read(min(size, 8192))
            if b'\x00' in sample:
                raise ValueError('文本文件包含无效二进制内容')
    except ValueError:
        raise
    except Exception:
        raise ValueError(f'{original_name} 文件内容无效或已损坏。')
    finally:
        file.stream.seek(0)
    return original_name, extension, size, CUSTOMER_FILE_MIME_TYPES[extension]


def _save_customer_file(file, extension):
    stored_name = f'{uuid.uuid4().hex}{extension}'
    target = os.path.join(current_app.config['UPLOAD_DIR'], stored_name)
    file.save(target)
    return stored_name

def _remove_upload(filename):
    """Remove one app-managed upload without allowing path traversal."""
    safe_name = secure_filename(filename or '')
    if not safe_name or safe_name != filename:
        return
    path = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if os.path.isfile(path):
        os.remove(path)

def _copy_product_image(filename):
    """Copy a product image so the new product owns a separate file."""
    safe_name = secure_filename(filename or '')
    if not safe_name or safe_name != filename:
        return ''
    source_path = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if not os.path.isfile(source_path):
        return ''
    extension = os.path.splitext(safe_name)[1].lower()
    new_name = f'{uuid.uuid4().hex}{extension}'
    shutil.copy2(source_path, os.path.join(current_app.config['UPLOAD_DIR'], new_name))
    return new_name

def _remove_product_image_if_unused(filename):
    """Delete an image only after no product record points to it."""
    safe_name = secure_filename(filename or '')
    if not safe_name or safe_name != filename:
        return
    if (Product.query.filter_by(image=safe_name).first()
            or PIItem.query.filter_by(image_override=safe_name).first()
            or Procurement.query.filter_by(image_snapshot=safe_name).first()):
        return
    try:
        _remove_upload(safe_name)
    except OSError:
        # The database change is already committed. A leftover orphan is safer
        # than turning a successful product operation into a visible failure.
        pass
    thumbnail_path = _product_thumbnail_path(safe_name)
    try:
        if os.path.isfile(thumbnail_path):
            os.remove(thumbnail_path)
    except OSError:
        pass

def _product_reference_count(product_id):
    """Count every historical PI item that references the product."""
    return PIItem.query.filter_by(product_id=product_id).count()

def _retire_or_delete_product(product):
    """Disable referenced products; hard-delete only products never used by a PI."""
    reference_count = _product_reference_count(product.id)
    before = _snapshot(product, ['name', 'product_code', 'image', 'active'])
    if reference_count:
        product.active = False
        _audit(
            'disable', 'product', product.id,
            f'停用产品：{product.name}（关联 {reference_count} 条 PI 明细）',
            before=before,
            after=_snapshot(product, ['name', 'product_code', 'image', 'active']),
        )
        return 'disabled', reference_count, ''

    image_filename = product.image or ''
    _audit(
        'delete', 'product', product.id, f'删除未被引用的产品：{product.name}',
        before=before,
    )
    db.session.delete(product)
    return 'deleted', 0, image_filename

def _product_thumbnail_path(filename):
    stem = os.path.splitext(filename)[0]
    return os.path.join(current_app.config['UPLOAD_DIR'], '.thumbs', f'{stem}.webp')

def _ensure_product_thumbnail(filename, source_path):
    """Create a small cached derivative without modifying the original image."""
    thumb_path = _product_thumbnail_path(filename)
    try:
        if (os.path.isfile(thumb_path)
                and os.path.getmtime(thumb_path) >= os.path.getmtime(source_path)):
            return thumb_path
        from PIL import Image, ImageOps
        os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
        temp_path = f'{thumb_path}.{uuid.uuid4().hex}.tmp'
        try:
            with Image.open(source_path) as source:
                image = ImageOps.exif_transpose(source)
                if image.mode not in ('RGB', 'RGBA'):
                    image = image.convert('RGBA' if 'transparency' in image.info else 'RGB')
                image.thumbnail((320, 320), Image.Resampling.LANCZOS)
                image.save(temp_path, format='WEBP', quality=82, method=4)
            os.replace(temp_path, thumb_path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        return thumb_path
    except Exception:
        current_app.logger.warning('Could not create product thumbnail for %s', filename)
        return source_path

ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png', 'gif', 'webp'}


# ── Auth helpers ─────────────────────────────────────────────────────

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user or not user.active or session.get('auth_version') != user.auth_version:
            session.clear()
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def get_current_user():
    if 'current_user' not in g:
        user_id = session.get('user_id')
        g.current_user = db.session.get(User, user_id) if user_id else None
    return g.current_user

def is_admin():
    user = get_current_user()
    return bool(user and user.active and user.role == 'admin')

def current_salesperson_name():
    user = get_current_user()
    return user.salesperson_name if user and user.active else ''


def _find_user_by_account(account):
    """Look up an account without making login identifiers case-sensitive."""
    account = (account or '').strip()
    if not account:
        return None
    return User.query.filter(func.lower(User.account) == account.lower()).first()


def _valid_account(account):
    """Reject empty, overly long or control-character login identifiers."""
    return bool(
        account
        and len(account) <= 64
        and not re.search(r'[\x00-\x1f\x7f]', account)
    )


def _allow_account_lookup(client_ip):
    """Limit anonymous display-name lookups to reduce account enumeration."""
    now = time.time()
    cutoff = now - 60
    with _LOGIN_LOCK:
        recent = [stamp for stamp in _ACCOUNT_LOOKUPS.get(client_ip, []) if stamp >= cutoff]
        if len(recent) >= 20:
            _ACCOUNT_LOOKUPS[client_ip] = recent
            return False
        recent.append(now)
        _ACCOUNT_LOOKUPS[client_ip] = recent
    return True

def admin_required(f):
    @wraps(f)
    @login_required
    def decorated(*args, **kwargs):
        if not is_admin():
            abort(403)
        return f(*args, **kwargs)
    return decorated

def can_access_customer(customer):
    return is_admin() or (
        bool(current_salesperson_name()) and
        customer.salesperson == current_salesperson_name()
    )

def can_access_pi(pi):
    return is_admin() or (
        bool(current_salesperson_name()) and
        pi.salesperson == current_salesperson_name()
    )

def require_customer_access(customer):
    if getattr(customer, 'deleted_at', None) is not None:
        abort(404)
    if not can_access_customer(customer):
        abort(403)
    return customer

def require_pi_access(pi):
    if getattr(pi, 'deleted_at', None) is not None:
        abort(404)
    if not can_access_pi(pi):
        abort(403)
    return pi

def filter_by_user(query, model, salesperson_field='salesperson'):
    """Filter query by current user's salesperson if not admin."""
    if hasattr(model, 'deleted_at'):
        query = query.filter(getattr(model, 'deleted_at').is_(None))
    if is_admin():
        return query
    sp = current_salesperson_name()
    if sp and hasattr(model, salesperson_field):
        return query.filter(getattr(model, salesperson_field) == sp)
    return query.filter(db.false())


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Auth
# ═══════════════════════════════════════════════════════════════════════

@app.route('/favicon.ico')
def favicon():
    """兼容仍会固定请求 /favicon.ico 的浏览器。"""
    return send_file(os.path.join(app.static_folder, 'favicon.ico'), mimetype='image/x-icon', max_age=3600)


@app.route('/login', methods=['GET', 'POST'])
def login():
    login_account = ''
    if request.method == 'POST':
        client_ip = request.remote_addr or 'unknown'
        now = time.time()
        with _LOGIN_LOCK:
            failures, blocked_until = _LOGIN_ATTEMPTS.get(client_ip, (0, 0))
        if blocked_until > now:
            flash('登录失败次数过多，请稍后再试。', 'danger')
            return render_template('login.html', login_account=login_account), 429
        # Keep accepting the old field name for a short compatibility window,
        # but always authenticate against the new account column.
        login_account = request.form.get(
            'account', request.form.get('username', '')
        ).strip()
        password = request.form.get('password', '')
        user = _find_user_by_account(login_account)
        if user and user.active and check_password_hash(user.password_hash, password):
            # Stop this browser's old subscription before switching accounts.
            from web_push import disable_session_web_push
            disable_session_web_push()
            # Clear any pre-login state to prevent session fixation.
            session.clear()
            session['user_id'] = user.id
            session['username'] = user.username
            session['role'] = user.role
            session['salesperson_name'] = user.salesperson_name
            session['auth_version'] = user.auth_version
            session.permanent = True
            with _LOGIN_LOCK:
                _LOGIN_ATTEMPTS.pop(client_ip, None)
            flash(f'欢迎，{user.username}！', 'success')
            return redirect(url_for('profile' if user.must_change_password else 'index'))
        # Use one message for wrong, missing and disabled accounts so the login
        # endpoint does not disclose account status.
        flash('账号或密码错误。', 'danger')
        with _LOGIN_LOCK:
            failures += 1
            _LOGIN_ATTEMPTS[client_ip] = (failures, now + 900 if failures >= 5 else 0)
    return render_template('login.html', login_account=login_account)


@app.route('/login/account-name', methods=['POST'])
def login_account_name():
    """Return the display name used by the login form's read-only preview."""
    client_ip = request.remote_addr or 'unknown'
    if not _allow_account_lookup(client_ip):
        return jsonify({'ok': False, 'username': '', 'message': '查询过于频繁，请稍后再试。'}), 429
    payload = request.get_json(silent=True) or {}
    account = str(payload.get('account', '')).strip()
    user = _find_user_by_account(account) if _valid_account(account) else None
    if not user or not user.active:
        return jsonify({'ok': False, 'username': ''})
    return jsonify({'ok': True, 'username': user.username})


@app.route('/logout')
def logout():
    from web_push import disable_session_web_push
    disable_session_web_push()
    session.clear()
    flash('已安全退出。', 'info')
    return redirect(url_for('login'))


@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    user = get_current_user()
    sp = None
    if not is_admin() and user.salesperson_name:
        sp = Salesperson.query.filter_by(name=user.salesperson_name).first()
        # Auto-create salesperson record if missing
        if not sp:
            sp = Salesperson(name=user.salesperson_name)
            db.session.add(sp)
            db.session.commit()

    if request.method == 'POST':
        action = request.form.get('action', '')
        if action == 'change_password':
            current_pw = request.form.get('current_password', '').strip()
            new_pw = request.form.get('new_password', '').strip()
            confirm_pw = request.form.get('confirm_password', '').strip()
            if not current_pw or not new_pw:
                flash('请填写所有密码字段。', 'danger')
            elif not check_password_hash(user.password_hash, current_pw):
                flash('当前密码不正确。', 'danger')
            elif len(new_pw) < 10:
                flash('新密码至少需要 10 个字符。', 'danger')
            elif new_pw != confirm_pw:
                flash('两次输入的新密码不一致。', 'danger')
            else:
                user.password_hash = generate_password_hash(new_pw)
                user.must_change_password = False
                user.auth_version += 1
                db.session.commit()
                # Keep this freshly authenticated password-change session valid;
                # every other session still carries the old version.
                session['auth_version'] = user.auth_version
                flash('密码修改成功。', 'success')
                return redirect(url_for('profile'))
            return redirect(url_for('profile'))
        elif sp:
            sp.phone = request.form.get('phone', '').strip()
            sp.email = request.form.get('email', '').strip()
            sp.notes = request.form.get('notes', '').strip()
            db.session.commit()
            flash('个人资料已更新。', 'success')
            return redirect(url_for('profile'))

    # Stats for salesperson
    stats = None
    pi_list = []
    if sp:
        saved_pi_rate = func.coalesce(
            func.nullif(PI.exchange_rate, 0), PERFORMANCE_EXCHANGE_RATE
        )
        stats = db.session.query(
            func.count(PI.id).label('pi_count'),
            func.coalesce(func.sum(
                db.case(
                    (PI.currency == 'RMB', (PI.total_amount + func.coalesce(PI.shipping_cost, 0)) / saved_pi_rate),
                    (PI.currency == 'EUR', (PI.total_amount + func.coalesce(PI.shipping_cost, 0)) * PI.eur_usd_rate),
                    (PI.currency.notin_(['USD','RMB','EUR']), (PI.total_amount + func.coalesce(PI.shipping_cost,0)) * PI.currency_usd_rate),
                    else_=(PI.total_amount + func.coalesce(PI.shipping_cost, 0))
                )
            ), 0).label('total_amount'),
        ).filter(PI.salesperson == sp.name, PI.deleted_at.is_(None)).first()
        pi_list = PI.query.options(joinedload(PI.customer)).filter_by(salesperson=sp.name).filter(PI.deleted_at.is_(None)).order_by(PI.created_at.desc()).limit(10).all()

    return render_template('profile.html', sp=sp, stats=stats, pi_list=pi_list)


@app.route('/admin/center')
@admin_required
def admin_center():
    return render_template('admin_center.html')


@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings_page():
    """Admin settings — DingTalk webhook & app config."""
    if not is_admin():
        flash('仅管理员可操作。', 'danger')
        return redirect(url_for('profile'))

    if request.method == 'POST':
        settings = _load_settings()
        import json as _json
        if request.form.get('settings_action') == 'maintenance':
            message = request.form.get('maintenance_message', '').strip()
            until = request.form.get('maintenance_until', '').strip()
            if len(message) > 300:
                flash('维护提示不能超过 300 个字符。', 'danger')
                return redirect(url_for('settings_page'))
            if until:
                try:
                    datetime.strptime(until, '%Y-%m-%dT%H:%M')
                except ValueError:
                    flash('预计恢复时间格式不正确。', 'danger')
                    return redirect(url_for('settings_page'))
            enabled = bool(request.form.get('maintenance_enabled'))
            before = _maintenance_state(settings)
            settings['maintenance_enabled'] = '1' if enabled else '0'
            settings['maintenance_message'] = message or '系统正在升级维护，请稍后再试。'
            settings['maintenance_until'] = until
            _save_settings(settings)
            _audit(
                'maintenance_on' if enabled else 'maintenance_off',
                'system_settings', summary='开启系统维护模式' if enabled else '关闭系统维护模式',
                before=before, after=_maintenance_state(settings),
            )
            db.session.commit()
            flash('维护模式已开启，普通用户暂时无法进入系统。' if enabled else '维护模式已关闭，系统已恢复正常访问。', 'warning' if enabled else 'success')
            return redirect(url_for('settings_page'))
        webhook = request.form.get('dingtalk_webhook', '').strip()
        shu_kei_webhook = request.form.get('dingtalk_shu_kei_webhook', '').strip()
        appkey = request.form.get('dingtalk_appkey', '').strip()
        appsecret = request.form.get('dingtalk_appsecret', '').strip()
        agent_id = request.form.get('dingtalk_agent_id', '').strip()
        default_execs = request.form.getlist('default_executors')
        if webhook:
            settings['dingtalk_webhook'] = webhook
        if shu_kei_webhook:
            settings['dingtalk_shu_kei_webhook'] = shu_kei_webhook
        if appkey:
            settings['dingtalk_appkey'] = appkey
        if appsecret:
            settings['dingtalk_appsecret'] = appsecret
        if agent_id:
            settings['dingtalk_agent_id'] = agent_id
        settings['dingtalk_report_enabled'] = '1' if request.form.get('dingtalk_report_enabled') else '0'
        settings['dingtalk_task_enabled'] = '1' if request.form.get('dingtalk_task_enabled') else '0'
        settings['dingtalk_default_executors'] = _json.dumps(default_execs)
        settings['exchange_rate'] = str(DEFAULT_BUSINESS_EXCHANGE_RATE)
        raw_waiting_days = request.form.get(
            'followup_days_waiting', settings.get('followup_days_waiting', '3')
        ).strip()
        try:
            waiting_days = int(raw_waiting_days)
        except ValueError:
            flash('等待客户回复默认跟进天数必须是整数。', 'danger')
            return redirect(url_for('settings_page'))
        if waiting_days < 1 or waiting_days > 365:
            flash('等待客户回复默认跟进天数必须在 1 到 365 天之间。', 'danger')
            return redirect(url_for('settings_page'))
        settings['followup_days_waiting'] = str(waiting_days)
        _save_settings(settings)
        flash('设置已保存。', 'success')
        return redirect(url_for('settings_page'))

    settings = _load_settings()
    import json as _json
    # Get salespersons with DT user IDs for default executor selection
    dt_sps = Salesperson.query.filter(Salesperson.dingtalk_user_id != '').filter(Salesperson.dingtalk_user_id.isnot(None)).all()
    default_execs = _json.loads(settings.get('dingtalk_default_executors', '[]'))
    return render_template('settings.html',
                           # Never render stored secrets back into HTML.  Blank
                           # fields mean "keep current value" on POST.
                           dingtalk_webhook='',
                           dingtalk_shu_kei_webhook='',
                           dingtalk_appkey=settings.get('dingtalk_appkey', ''),
                           dingtalk_appsecret='',
                           dingtalk_agent_id=settings.get('dingtalk_agent_id', ''),
                           exchange_rate=_get_exchange_rate(),
                           followup_days_waiting=settings.get('followup_days_waiting', '3'),
                           webhook_ok=bool(settings.get('dingtalk_webhook')),
                           shu_kei_webhook_ok=bool(settings.get('dingtalk_shu_kei_webhook')),
                           report_enabled=_setting_enabled(settings, 'dingtalk_report_enabled'),
                           task_enabled=_setting_enabled(settings, 'dingtalk_task_enabled'),
                           task_ok=bool(settings.get('dingtalk_appkey') and settings.get('dingtalk_appsecret')),
                           maintenance=_maintenance_state(settings),
                           dt_sps=dt_sps,
                           default_execs=default_execs)


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Dashboard
# ═══════════════════════════════════════════════════════════════════════

@app.route('/')
@login_required
def index():
    cust_q = filter_by_user(Customer.query, Customer, 'salesperson')
    customer_count = cust_q.count()
    today = date.today()
    follow_up_today = cust_q.filter(
        Customer.follow_up_status != 'paused', Customer.next_follow_up_date == today
    ).order_by(Customer.next_follow_up_date, Customer.name).limit(20).all()
    follow_up_overdue = cust_q.filter(
        Customer.follow_up_status != 'paused', Customer.next_follow_up_date < today
    ).order_by(Customer.next_follow_up_date, Customer.name).limit(20).all()
    product_count = Product.query.filter(Product.active.is_(True)).count()
    pi_q = filter_by_user(PI.query, PI, 'salesperson')
    pi_count = pi_q.count()
    recent_candidates = pi_q.with_entities(PI.id, PI.created_at, PI.updated_at).all()
    recent_updates = effective_order_updates(recent_candidates)
    recent_pis = sorted(recent_candidates,
                        key=lambda pi: (recent_updates.get(pi.id) or datetime.min, pi.id),
                        reverse=True)[:5]
    recent_pis = _load_order_page(pi_q.options(joinedload(PI.customer)), recent_pis)
    return render_template('index.html',
                           customer_count=customer_count,
                           product_count=product_count,
                           pi_count=pi_count,
                           recent_pis=recent_pis,
                           order_updated_at={pi.id: recent_updates[pi.id] + timedelta(hours=8)
                                             if recent_updates.get(pi.id) else None for pi in recent_pis},
                           follow_up_today=follow_up_today,
                           follow_up_overdue=follow_up_overdue,
                           today=today)


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Customers
# ═══════════════════════════════════════════════════════════════════════

CUSTOMER_FOLLOW_UP_STATUSES = {
    'needs_followup': '需要跟进',
    'waiting_reply': '等待客户回复',
    'paused': '暂不跟进',
}

CUSTOMER_ACTIVITY_LABELS = {
    'customer_reassigned': '转交客户',
    'pi_created': '新建 PI',
    'payment_recorded': 'PI 回款',
    'procurement_confirmed': '采购完成',
    'shipment_recorded': 'PI 发货',
}


def _record_customer_activity(customer_id, event_type, content, *, pi_id=None):
    """Record an activity in the same transaction as the business action."""
    db.session.add(CustomerFollowUp(
        customer_id=customer_id, event_type=event_type, pi_id=pi_id,
        content=content, created_by=get_current_user().username,
    ))


def _record_pi_shipment_activity(pi, shipping_date, tracking_no, *, batch_number=None):
    description = '已发货' if batch_number is None else f'第 {batch_number} 批已发货'
    if batch_number is not None and pi.shipping_completed:
        description += '（整单已发货）'
    details = [f'{pi.pi_number} {description}']
    if shipping_date:
        details.append(f'发货日期 {shipping_date:%Y-%m-%d}')
    if tracking_no:
        details.append(f'物流单号 {tracking_no}')
    _record_customer_activity(pi.customer_id, 'shipment_recorded', ' · '.join(details), pi_id=pi.id)


def _customer_types_query():
    return CustomerType.query.order_by(CustomerType.sort_order, CustomerType.id)


def _default_customer_type():
    potential = CustomerType.query.filter_by(code='potential', active=True).first()
    return potential or _customer_types_query().filter(CustomerType.active.is_(True)).first()


def _customer_type_is_invalid(customer):
    customer_type = getattr(customer, 'customer_type_option', None)
    if customer_type:
        return customer_type.code == 'invalid'
    return customer.priority_level == 'invalid'


def _customer_type_from_request(customer=None):
    """Select a valid type, ignoring forged type changes from sales accounts."""
    if not is_admin():
        return (customer.customer_type_option if customer else None) or _default_customer_type()

    raw_id = request.form.get('customer_type_id', '').strip()
    if not raw_id:
        return (customer.customer_type_option if customer else None) or _default_customer_type()
    try:
        customer_type_id = int(raw_id)
    except ValueError:
        raise ValueError('请选择有效的客户类型。')
    customer_type = CustomerType.query.get(customer_type_id)
    if not customer_type:
        raise ValueError('所选客户类型不存在。')
    if not customer_type.active and (
        not customer or customer.customer_type_id != customer_type.id
    ):
        raise ValueError('所选客户类型已停用，请选择启用中的类型。')
    return customer_type


def _sync_legacy_customer_priority(customer):
    """Keep the retired flag useful if an older backup is ever reopened."""
    code = customer.customer_type_option.code if customer.customer_type_option else None
    customer.priority_level = code if code in {'key', 'invalid'} else 'normal'


def _customer_list_return_url():
    fallback = url_for('customer_list')
    raw = request.form.get('return_to', request.args.get('return_to', ''))
    try:
        target = urllib.parse.urlsplit(raw)
    except ValueError:
        return fallback
    if target.scheme or target.netloc or target.path != fallback:
        return fallback
    query = urllib.parse.parse_qs(target.query)
    keys = sorted(LIST_FILTERS['customer_list'])
    values = {key: query[key][-1] for key in keys if key in query}
    anchor = target.fragment if re.fullmatch(r'customer-row-[0-9]+', target.fragment) else None
    return url_for('customer_list', _anchor=anchor, **values)


def _customer_source_id(customer=None):
    if 'source_id' not in request.form:
        return customer.source_id if customer else None
    raw = request.form['source_id'].strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdigit() and len(raw) <= 18:
        option = FieldOption.query.filter_by(field_key='customer_source', id=int(raw)).first()
        if option:
            return option.id
    raise ValueError('客户来源无效，请重新选择。')


def _render_customer_form(customer, editing):
    default_customer_type = _default_customer_type()
    return render_template(
        'customer_form.html', customer=customer, editing=editing,
        source_options=_field_options('customer_source'),
        return_to=_customer_list_return_url(),
        customer_type_options=_customer_types_query().all(),
        default_customer_type_id=default_customer_type.id if default_customer_type else None,
        default_customer_type_name=default_customer_type.name if default_customer_type else '未设置',
    )


def _follow_up_default_days(customer, status='needs_followup'):
    if status == 'paused' or _customer_type_is_invalid(customer):
        return None
    settings = _load_settings()
    if status == 'waiting_reply':
        setting_key, fallback = 'followup_days_waiting', 3
    elif customer.customer_type_option:
        # A blank default in type management means that this type does not
        # auto-suggest a next follow-up date. Users may still choose one
        # manually when recording an individual contact.
        days = customer.customer_type_option.default_follow_up_days
        if days is None:
            return None
        try:
            return max(1, min(int(days), 365))
        except (TypeError, ValueError):
            return None
    else:
        setting_key = (
            'followup_days_key' if customer.priority_level == 'key' else
            'followup_days_converted' if customer.cumulative_deal_usd > 0 else
            'followup_days_potential'
        )
        fallback = {'followup_days_key': 7, 'followup_days_converted': 30,
                    'followup_days_potential': 7}[setting_key]
    try:
        value = int(settings.get(setting_key, fallback))
    except (TypeError, ValueError):
        value = fallback
    return max(1, min(value, 365))


def _customer_type_label(customer):
    return customer.customer_type_label


def _filter_list_department(query, salesperson):
    if not is_admin():
        return query, [], None
    today = department_today()
    departments = department_choices(True, None, today)
    department_id = request.args.get('department', type=int)
    department = next((item for item in departments if item.id == department_id), None)
    if department is not None:
        query = query.filter(salesperson.in_(department_salespeople(department.id, today)))
    return query, departments, department


def _read_country_filter(country_query):
    value = normalize_country(request.args.get('country', ''))
    options, matches = country_filter_options(
        (row[0] for row in country_query.distinct()), value,
    )
    return value, options, matches


@app.route('/customers')
@login_required
def customer_list():
    search = request.args.get('search', '').strip()
    sort = request.args.get('sort', '').strip()
    sp_filter = request.args.get('sp', '').strip()
    deal_min_str = request.args.get('deal_min', '').strip()
    deal_max_str = request.args.get('deal_max', '').strip()
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    customer_type = request.args.get('customer_type', '').strip()
    follow_filter = request.args.get('follow', '').strip()
    contact_filter = request.args.get('has_contact', '')
    notes_filter = request.args.get('has_notes', '')

    cumulative = func.coalesce(Customer.total_deal_usd, 0) + func.coalesce(Customer.historical_deal_usd, 0)
    customer_type_options = _customer_types_query().all()
    source = request.args.get('source', '').strip()
    source_options = _field_options('customer_source')
    query = filter_by_user(Customer.query, Customer, 'salesperson')
    if source == 'none':
        query = query.filter(Customer.source_id.is_(None))
    elif source:
        if source not in {str(option.id) for option in source_options}:
            abort(400)
        query = query.filter(Customer.source_id == int(source))
    country_filter, country_options, country_matches = _read_country_filter(
        query.with_entities(Customer.country)
    )
    if country_filter:
        query = query.filter(Customer.country.in_(country_matches))
    query, departments, department = _filter_list_department(query, Customer.salesperson)
    if search:
        query = query.filter(
            db.or_(
                Customer.name.ilike(f'%{search}%'),
                Customer.country.ilike(f'%{search}%'),
                Customer.contact_person.ilike(f'%{search}%'),
                Customer.email.ilike(f'%{search}%'),
            )
        )
    if sp_filter:
        query = query.filter(Customer.salesperson == sp_filter)
    if customer_type:
        selected_customer_type = next(
            (item for item in customer_type_options if str(item.id) == customer_type),
            None,
        )
        # Keep saved links from the original fixed four types working.
        if not selected_customer_type:
            selected_customer_type = next(
                (item for item in customer_type_options if item.code == customer_type),
                None,
            )
        if selected_customer_type:
            customer_type = str(selected_customer_type.id)
            query = query.filter(Customer.customer_type_id == selected_customer_type.id)
    today = date.today()
    if follow_filter == 'today':
        query = query.filter(Customer.follow_up_status != 'paused', Customer.next_follow_up_date == today)
    elif follow_filter == 'overdue':
        query = query.filter(Customer.follow_up_status != 'paused', Customer.next_follow_up_date < today)
    elif follow_filter == 'waiting_reply':
        query = query.filter(Customer.follow_up_status == 'waiting_reply')
    elif follow_filter == 'paused':
        query = query.filter(Customer.follow_up_status == 'paused')
    if contact_filter in ('yes', 'no'):
        # Match Customer.contact_entries, including older single-contact records.
        has_contact = case(
            (func.json_type(Customer.contacts) == 'array', func.json_array_length(Customer.contacts) > 0),
            else_=or_(func.coalesce(Customer.contact_person, '') != '',
                      func.coalesce(Customer.phone, '') != '', func.coalesce(Customer.email, '') != ''),
        )
        query = query.filter(has_contact if contact_filter == 'yes' else ~has_contact)
    if notes_filter in ('yes', 'no'):
        has_notes = func.trim(func.coalesce(Customer.notes, ''), ' \t\r\n\v\f\u00a0\u3000') != ''
        query = query.filter(has_notes if notes_filter == 'yes' else ~has_notes)
    if deal_min_str:
        try:
            query = query.filter(cumulative >= float(deal_min_str))
        except ValueError:
            pass
    if deal_max_str:
        try:
            query = query.filter(cumulative <= float(deal_max_str))
        except ValueError:
            pass
    if date_from:
        try:
            query = query.filter(Customer.created_at >= datetime.strptime(date_from, '%Y-%m-%d'))
        except ValueError:
            pass
    if date_to:
        try:
            query = query.filter(Customer.created_at <= datetime.strptime(date_to, '%Y-%m-%d'))
        except ValueError:
            pass

    if sort == 'deal_desc':
        query = query.order_by(cumulative.desc())
    elif sort == 'deal_asc':
        query = query.order_by(cumulative.asc())
    else:
        query = query.order_by(Customer.created_at.desc())

    # Pagination
    page = request.args.get('page', 1, type=int)
    per_page = 50
    total = query.count()
    total_pages = max(1, (total + per_page - 1) // per_page)
    if page < 1: page = 1
    if page > total_pages: page = total_pages

    # Totals for current filter
    filter_total_deal = query.with_entities(func.coalesce(func.sum(cumulative), 0)).scalar() or 0

    customers = query.options(joinedload(Customer.source_option)).limit(per_page).offset((page - 1) * per_page).all()
    return render_template('customers.html', source=source, source_options=source_options, customers=customers, search=search, sort=sort,
                           sp_filter=sp_filter, deal_min=deal_min_str, deal_max=deal_max_str,
                           country_filter=country_filter, country_options=country_options,
                           departments=departments, department=department,
                           date_from=date_from, date_to=date_to, page=page,
                           customer_type=customer_type, follow_filter=follow_filter, today=today,
                           contact_filter=contact_filter, notes_filter=notes_filter,
                           customer_type_options=customer_type_options,
                           total_pages=total_pages, total=total,
                           filter_total_deal=filter_total_deal)


def _apply_customer_history(customer, values, source):
    fields = [*HISTORY_FIELDS, 'customer_type_id', 'version']
    before = _snapshot(customer, fields)
    for field, value in values.items():
        setattr(customer, field, value)
    customer.version = (customer.version or 1) + 1
    promote_customer_with_deal(customer, audit=_audit)
    _audit('update', 'customer', customer.id, f'{source}：{customer.name}',
           before=before, after=_snapshot(customer, fields))


@app.route('/customers/<int:id>/history', methods=['GET', 'POST'])
@login_required
def customer_history_edit(id):
    customer = Customer.query.get_or_404(id)
    require_customer_access(customer)
    values = {
        'historical_deal_usd': customer.historical_deal_usd or 0,
        'historical_deal_cutoff': date.today().isoformat(),
        'historical_deal_note': customer.historical_deal_note or '',
    }
    if request.method == 'POST':
        values = {field: request.form.get(field, '') for field in HISTORY_FIELDS}
        try:
            if _submitted_version(customer) != (customer.version or 1):
                raise ValueError('客户已被更新，请刷新页面核对后重新保存。')
            if request.form.get('exclude_system_orders') != '1':
                raise ValueError('请确认历史金额已扣除新系统内的订单，避免重复累计。')
            parsed = history_values(values['historical_deal_usd'], values['historical_deal_cutoff'], values['historical_deal_note'])
            _apply_customer_history(customer, parsed, '修改历史成交额（USD）')
            db.session.commit()
            flash('历史成交额已保存，回款、利润和业绩报表保持原口径。', 'success')
            return redirect(url_for('customer_edit', id=id, return_to=_customer_list_return_url()))
        except (ValueError, StaleDataError) as exc:
            db.session.rollback()
            flash(str(exc) if isinstance(exc, ValueError) else '客户已被更新，请刷新重试。', 'danger')
    return render_template('customer_history_edit.html', customer=customer, values=values, return_to=_customer_list_return_url())


@app.route('/customers/history/template.xlsx')
@admin_required
def customer_history_template():
    return send_file(os.path.join(APP_ROOT, 'assets', 'customer_history_template.xlsx'),
                     as_attachment=True, download_name='客户历史成交额模板.xlsx')


@app.route('/customers/history/customer-ids.csv')
@admin_required
def customer_history_ids():
    import csv
    from io import StringIO
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(['客户编号', '客户名称', '国家', '业务员'])
    def csv_text(value):
        value = str(value or '')
        return "'" + value if value.startswith(('=', '+', '-', '@', '\t', '\r')) else value
    for customer in Customer.query.filter(Customer.deleted_at.is_(None)).order_by(Customer.id).all():
        writer.writerow([customer.id, csv_text(customer.name), csv_text(customer.country), csv_text(customer.salesperson)])
    return send_file(BytesIO(output.getvalue().encode('utf-8-sig')), as_attachment=True,
                     download_name='客户编号对照.csv', mimetype='text/csv')


def _history_preview_path(token):
    if not re.fullmatch(r'[a-f0-9]{32}', str(token or '')):
        raise ValueError('导入预览已失效，请重新上传。')
    return os.path.join(tempfile.gettempdir(), 'pi-history-' + token + '.json')


@app.route('/customers/history/import', methods=['GET', 'POST'])
@admin_required
def customer_history_import():
    entries, errors, token = [], [], None
    if request.method == 'POST':
        try:
            if request.form.get('action') == 'confirm':
                token = request.form.get('preview_token')
                if token != session.get('history_preview_token'):
                    raise ValueError('导入预览已失效，请重新上传。')
                path = _history_preview_path(token)
                with open(path, encoding='utf-8') as handle:
                    preview = json.load(handle)
                if preview['user_id'] != session.get('user_id') or time.time() - preview['created'] > 1800:
                    raise ValueError('导入预览已过期，请重新上传。')
                if request.form.get('exclude_system_orders') != '1':
                    raise ValueError('请确认历史金额已扣除新系统内的订单。')
                entries = preview['entries']
                for row in entries:
                    customer = db.session.get(Customer, row['id'])
                    if customer is None or customer.deleted_at is not None or customer.version != row['version']:
                        raise ValueError(f"客户 {row['name']} 已变更，请重新上传预览。全部记录均未保存。")
                    values = history_values(row['historical_deal_usd'], row['historical_deal_cutoff'], row['historical_deal_note'])
                    _apply_customer_history(customer, values, '批量导入历史成交额（USD）')
                db.session.commit()
                os.remove(path)
                session.pop('history_preview_token', None)
                flash(f'已更新 {len(entries)} 位客户的历史成交额；金额按覆盖保存，不重复相加。', 'success')
                return redirect(url_for('customer_list'))
            uploaded = request.files.get('file')
            if not uploaded or not uploaded.filename.lower().endswith('.xlsx'):
                raise ValueError('请上传填写好的 .xlsx 模板。')
            content = uploaded.stream.read(5 * 1024 * 1024 + 1)
            if len(content) > 5 * 1024 * 1024:
                raise ValueError('文件不能超过 5 MB。')
            with zipfile.ZipFile(BytesIO(content)) as archive:
                if sum(info.file_size for info in archive.infolist()) > 30 * 1024 * 1024:
                    raise ValueError('文件解压后过大，请分批上传。')
            customers = Customer.query.filter(Customer.deleted_at.is_(None)).all()
            entries, errors = preview_workbook(BytesIO(content), customers)
            if not errors:
                token = uuid.uuid4().hex
                path = _history_preview_path(token)
                with open(path, 'x', encoding='utf-8') as handle:
                    os.chmod(path, 0o600)
                    json.dump({'user_id': session.get('user_id'), 'created': time.time(), 'entries': entries}, handle, ensure_ascii=False)
                previous = session.get('history_preview_token')
                if previous:
                    old_path = _history_preview_path(previous)
                    if os.path.isfile(old_path):
                        os.remove(old_path)
                session['history_preview_token'] = token
        except (ValueError, OSError, zipfile.BadZipFile, StaleDataError) as exc:
            db.session.rollback()
            errors = [str(exc) if isinstance(exc, ValueError) else '文件无法读取或预览已失效，请重新上传有效模板。']
            token = None
        except Exception:
            db.session.rollback()
            current_app.logger.exception('History import preview failed')
            errors = ['文件内容无法读取，请检查模板格式。']
            token = None
    return render_template('customer_history_import.html', entries=entries, errors=errors,
                           preview_token=token, default_cutoff=DEFAULT_CUTOFF)


def _pi_customer_contact_filter(keyword):
    """Match customer names, all current contact names and the PI contact snapshot."""
    contacts = func.json_each(Customer.contacts).table_valued('key', 'value').alias('search_contacts')
    contact_match = (
        select(1).select_from(contacts)
        .where(func.json_extract(contacts.c.value, '$.name').contains(keyword, autoescape=True))
        .correlate(Customer).exists()
    )
    return or_(
        PI.customer.has(or_(
            Customer.name.contains(keyword, autoescape=True),
            Customer.contact_person.contains(keyword, autoescape=True),
            contact_match,
        )),
        func.json_extract(PI.contact_snapshot, '$.name').contains(keyword, autoescape=True),
    )


def _customer_contacts_from_form(customer):
    raw = request.form.get('contacts_json')
    if raw is None:
        raw = json.dumps(list(customer.contact_entries))
    try:
        entries = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError('联系人资料格式无效。')
    if not isinstance(entries, list) or len(entries) > 50:
        raise ValueError('每个客户最多保存 50 位联系人。')
    limits = {'name': 100, 'position': 100, 'phone': 50, 'whatsapp': 50, 'email': 200, 'wechat': 100, 'note': 1000}
    result = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('联系人资料格式无效。')
        item = {key: str(entry.get(key) or '').strip() for key in limits}
        if not item['name']:
            raise ValueError('每位联系人的姓名都必须填写。')
        if any(len(item[key]) > limit for key, limit in limits.items()):
            raise ValueError('联系人字段超过允许长度，请缩短后保存。')
        identity = str(entry.get('id') or uuid.uuid4().hex)
        if len(identity) > 64 or identity in seen:
            raise ValueError('联系人标识重复或无效。')
        seen.add(identity)
        item.update(id=identity, is_default=entry.get('is_default') is True)
        result.append(item)
    if not result:
        raise ValueError('请至少添加一位联系人并填写姓名。')
    default = next((item for item in result if item['is_default']), result[0] if result else None)
    for item in result:
        item['is_default'] = item is default
    return result


def _apply_customer_contacts(customer, entries):
    customer.contacts = entries
    default = next((item for item in entries if item.get('is_default')), entries[0] if entries else {})
    customer.contact_person = default.get('name', '')
    customer.email = default.get('email', '')
    customer.phone = default.get('phone', '')


CUSTOMER_PROFILE_FIELDS = ('name', 'country', 'address', 'notes')
CUSTOMER_CONTACT_FIELDS = ('contacts', 'contact_person', 'email', 'phone')


def _apply_customer_profile(customer, *, partial=False):
    for field in CUSTOMER_PROFILE_FIELDS:
        if not partial or field in request.form:
            setattr(customer, field, request.form.get(field, '').strip())


def _pi_contact_selection(customer, pi=None):
    selected = request.form.get('contact_id', '')
    if pi and selected in ('', '__snapshot__') and pi.customer_id == customer.id:
        return dict(pi.contact_info)
    entries = customer.contact_entries
    if not selected:
        return dict(next((c for c in entries if c.get('is_default')), entries[0] if entries else {}))
    contact = next((c for c in entries if c['id'] == selected), None)
    if contact is None:
        raise ValueError('所选联系人已删除或不属于当前客户，请重新选择。')
    return dict(contact)


@app.route('/api/customers/<int:id>/contacts')
@login_required
def api_customer_contacts(id):
    customer = Customer.query.get_or_404(id)
    require_customer_access(customer)
    return jsonify({'contacts': customer.contact_entries})


@app.route('/customers/add', methods=['GET', 'POST'])
@login_required
def customer_add():
    if request.method == 'POST':
        image_file = request.files.get('image')
        customer = Customer(
            name=request.form.get('name', '').strip(),
            country=request.form.get('country', '').strip(),
            contact_person=request.form.get('contact_person', '').strip(),
            email=request.form.get('email', '').strip(),
            phone=request.form.get('phone', '').strip(),
            address=request.form.get('address', '').strip(),
            salesperson=(request.form.get('salesperson', '').strip() if is_admin()
                         else current_salesperson_name()),
            image=_save_upload(image_file) if image_file else '',
            notes=request.form.get('notes', '').strip(),
            follow_up_status=(request.form.get('follow_up_status', 'needs_followup').strip()
                              if request.form.get('follow_up_status', 'needs_followup').strip() in CUSTOMER_FOLLOW_UP_STATUSES else 'needs_followup'),
        )
        try:
            customer.source_id = _customer_source_id()
            customer.customer_type_option = _customer_type_from_request()
        except ValueError as exc:
            flash(str(exc), 'danger')
            return _render_customer_form(customer, editing=False)
        if not customer.customer_type_option:
            flash('请先在客户类型管理中启用至少一个客户类型。', 'danger')
            return _render_customer_form(customer, editing=False)
        _sync_legacy_customer_priority(customer)
        if not customer.name:
            flash('客户名称不能为空。', 'danger')
            return _render_customer_form(customer, editing=False)
        if not customer.salesperson:
            flash('请选择业务员。', 'danger')
            return _render_customer_form(customer, editing=False)
        try:
            _apply_customer_contacts(customer, _customer_contacts_from_form(customer))
        except ValueError as exc:
            flash(str(exc), 'danger')
            return _render_customer_form(customer, editing=False)
        db.session.add(customer)
        db.session.flush()
        _audit('create', 'customer', customer.id, f'新增客户：{customer.name}',
               after=_snapshot(customer, ['name', 'country', 'source_id', 'contact_person', 'email', 'phone', 'salesperson', 'customer_type_id', 'priority_level']))
        db.session.commit()
        flash('客户添加成功。', 'success')
        return redirect(url_for('customer_list'))
    return _render_customer_form(None, editing=False)


@app.route('/customers/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def customer_edit(id):
    customer = Customer.query.get_or_404(id)
    require_customer_access(customer)
    if request.method == 'POST':
        if _submitted_version(customer) != (customer.version or 1):
            db.session.rollback()
            flash('该客户已被其他人修改，已重新加载最新版本，请核对后再次提交。', 'warning')
            return redirect(url_for('customer_edit', id=id, return_to=_customer_list_return_url()))
        try:
            contact_entries = _customer_contacts_from_form(customer)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return _render_customer_form(customer, editing=True)
        audit_fields = (*CUSTOMER_PROFILE_FIELDS, 'source_id', *CUSTOMER_CONTACT_FIELDS, 'salesperson', 'image',
                        'customer_type_id', 'priority_level', 'follow_up_status', 'next_follow_up_date', 'version')
        before = _snapshot(customer, audit_fields)
        _apply_customer_profile(customer)
        _apply_customer_contacts(customer, contact_entries)
        if is_admin():
            customer.salesperson = request.form.get('salesperson', '').strip()
        follow_up_status = request.form.get('follow_up_status', 'needs_followup').strip()
        try:
            customer.source_id = _customer_source_id(customer)
            customer.customer_type_option = _customer_type_from_request(customer)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return _render_customer_form(customer, editing=True)
        if not customer.customer_type_option:
            flash('请先在客户类型管理中启用至少一个客户类型。', 'danger')
            return _render_customer_form(customer, editing=True)
        _sync_legacy_customer_priority(customer)
        customer.follow_up_status = follow_up_status if follow_up_status in CUSTOMER_FOLLOW_UP_STATUSES else 'needs_followup'
        next_date = request.form.get('next_follow_up_date', '').strip()
        try:
            customer.next_follow_up_date = datetime.strptime(next_date, '%Y-%m-%d').date() if next_date else None
        except ValueError:
            flash('下次联系日期格式无效。', 'danger')
            return _render_customer_form(customer, editing=True)
        if _customer_type_is_invalid(customer) or customer.follow_up_status == 'paused':
            customer.next_follow_up_date = None
        if not customer.name:
            flash('客户名称不能为空。', 'danger')
            return _render_customer_form(customer, editing=True)
        if not customer.salesperson:
            flash('请选择业务员。', 'danger')
            return _render_customer_form(customer, editing=True)
        previous_image = customer.image
        image_file = request.files.get('image')
        if image_file and image_file.filename:
            new_image = _save_upload(image_file)
            if new_image:
                customer.image = new_image
        elif request.form.get('remove_image') == '1':
            customer.image = ''
        customer.version = (customer.version or 1) + 1
        promote_customer_with_deal(customer, audit=_audit)
        db.session.flush()
        _audit('update', 'customer', customer.id, f'修改客户：{customer.name}', before=before,
               after=_snapshot(customer, audit_fields))
        db.session.commit()
        if previous_image and previous_image != customer.image:
            try:
                _remove_upload(previous_image)
            except OSError:
                current_app.logger.warning('Could not clean up previous image for customer %s', id, exc_info=True)
        flash('客户更新成功。', 'success')
        return redirect(_customer_list_return_url())
    return _render_customer_form(customer, editing=True)


@app.route('/customers/<int:id>/profile', methods=['GET', 'POST'])
@login_required
def customer_profile_edit(id):
    customer = require_customer_access(db.get_or_404(Customer, id))
    return_to = _customer_list_return_url()
    if request.method == 'GET':
        response = make_response(render_template(
            '_customer_inline_form.html', customer=customer, return_to=return_to,
            source_options=_field_options('customer_source'),
        ))
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    stale_message = '该客户已被其他人修改。请保留未保存的内容，取消后重新打开编辑。'
    if _submitted_version(customer) != (customer.version or 1):
        return jsonify(error=stale_message), 409
    name = request.form.get('name', '').strip()
    if not name or len(name) > 200:
        return jsonify(error='客户名称不能为空，且最多 200 个字符。'), 400
    if len(request.form.get('country', '').strip()) > 100:
        return jsonify(error='国家 / 地区最多 100 个字符。'), 400
    try:
        source_id = _customer_source_id(customer)
        contacts = _customer_contacts_from_form(customer) if 'contacts_json' in request.form else None
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    audit_fields = (*CUSTOMER_PROFILE_FIELDS, 'source_id', *CUSTOMER_CONTACT_FIELDS, 'version')
    before = _snapshot(customer, audit_fields)
    customer.source_id = source_id
    _apply_customer_profile(customer, partial=True)
    if contacts is not None:
        _apply_customer_contacts(customer, contacts)
    customer.version = (customer.version or 1) + 1
    try:
        _audit('update', 'customer', customer.id, f'修改客户：{customer.name}', before=before,
               after=_snapshot(customer, audit_fields))
        db.session.commit()
    except StaleDataError:
        db.session.rollback()
        return jsonify(error=stale_message), 409
    return jsonify(name=customer.name, summary=render_template(
        '_customer_info_summary.html', customer=customer, return_to=return_to,
    ))


@app.route('/api/customers/add', methods=['POST'])
@login_required
def api_customer_add():
    """AJAX endpoint — add a customer and return JSON."""
    name = request.form.get('name', '').strip()
    if not name:
        return jsonify({'success': False, 'error': '客户名称不能为空。'}), 400

    salesperson = (request.form.get('salesperson', '').strip() if is_admin()
                   else current_salesperson_name())
    if not salesperson:
        return jsonify({'success': False, 'error': '必须指定业务员。'}), 400
    if is_admin() and not Salesperson.query.filter_by(name=salesperson).first():
        return jsonify({'success': False, 'error': '请选择有效的业务员。'}), 400

    customer_type = _default_customer_type()
    if not customer_type:
        return jsonify({'success': False, 'error': '请先由管理员启用至少一个客户类型。'}), 409
    customer = Customer(
        name=name,
        country=request.form.get('country', '').strip(),
        contact_person=request.form.get('contact_person', '').strip(),
        email=request.form.get('email', '').strip(),
        phone=request.form.get('phone', '').strip(),
        address=request.form.get('address', '').strip(),
        salesperson=salesperson,
        notes=request.form.get('notes', '').strip(),
        customer_type_option=customer_type,
    )
    _sync_legacy_customer_priority(customer)
    try:
        customer.source_id = _customer_source_id()
        _apply_customer_contacts(customer, _customer_contacts_from_form(customer))
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    db.session.add(customer)
    db.session.flush()
    _audit('create', 'customer', customer.id, f'快速新增客户：{customer.name}', after=_snapshot(customer, ['name', 'country', 'source_id', 'contact_person', 'email', 'phone', 'salesperson']))
    db.session.commit()

    return jsonify({
        'success': True,
        'customer': customer.to_dict(),
    })


@app.route('/api/customers/<int:id>/copy', methods=['POST'])
@login_required
def api_customer_copy(id):
    """Duplicate a customer with same info."""
    original = Customer.query.get_or_404(id)
    require_customer_access(original)
    new_customer = Customer(
        name=original.name + ' (Copy)',
        contacts=copy.deepcopy(original.contact_entries),
        country=original.country,
        source_id=original.source_id,
        contact_person=original.contact_person,
        email=original.email,
        phone=original.phone,
        address=original.address,
        salesperson=original.salesperson,
        notes=original.notes,
        image=original.image,
        customer_type_option=_default_customer_type(),
    )
    _sync_legacy_customer_priority(new_customer)
    db.session.add(new_customer)
    db.session.flush()
    _audit('create', 'customer', new_customer.id, f'复制客户：{original.name}', after=_snapshot(new_customer, ['name', 'country', 'source_id', 'contact_person', 'email', 'phone', 'salesperson']))
    db.session.commit()
    return jsonify({
        'success': True,
        'customer': new_customer.to_dict(),
    })


@app.route('/customers/<int:id>')
@login_required
def customer_detail(id):
    customer = Customer.query.get_or_404(id)
    require_customer_access(customer)
    pi_number = request.args.get('pi_number', '').strip()
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    product = request.args.get('product', '').strip()
    amount_min = request.args.get('amount_min', '').strip()
    amount_max = request.args.get('amount_max', '').strip()

    all_pis = PI.query.options(
        joinedload(PI.items).joinedload(PIItem.product)
    ).filter_by(customer_id=id).filter(PI.deleted_at.is_(None)).order_by(
        PI.issue_date.desc(), PI.created_at.desc(), PI.id.desc()
    ).all()

    # Build a read-only purchase history from the customer's saved PI rows.
    # Product ids keep renamed products grouped together while the most recent
    # PI row supplies the customer-facing name, specification, code and image.
    product_history = {}
    for pi in all_pis:
        purchase_date = pi.issue_date or (pi.created_at.date() if pi.created_at else None)
        purchase_sort_key = (
            purchase_date or date.min,
            pi.created_at or datetime.min,
            pi.id or 0,
        )
        for item in pi.items:
            key = item.product_id
            summary = product_history.get(key)
            if summary is None:
                summary = {
                    'product_id': item.product_id,
                    'name': item.display_name or '-',
                    'specification': item.display_specification or '',
                    'code': item.display_code or '',
                    'image': item.display_image or '',
                    'quantity': 0,
                    'order_ids': set(),
                    'latest_date': purchase_date,
                    'latest_unit_price': item.unit_price or 0,
                    'latest_currency': pi.currency or 'USD',
                    'latest_pi_id': pi.id,
                    'latest_pi_number': pi.pi_number,
                    '_latest_key': purchase_sort_key,
                }
                product_history[key] = summary
            summary['quantity'] += item.quantity or 0
            summary['order_ids'].add(pi.id)
            if purchase_sort_key > summary['_latest_key']:
                summary.update({
                    'name': item.display_name or '-',
                    'specification': item.display_specification or '',
                    'code': item.display_code or '',
                    'image': item.display_image or '',
                    'latest_date': purchase_date,
                    'latest_unit_price': item.unit_price or 0,
                    'latest_currency': pi.currency or 'USD',
                    'latest_pi_id': pi.id,
                    'latest_pi_number': pi.pi_number,
                    '_latest_key': purchase_sort_key,
                })

    purchased_products = []
    for summary in product_history.values():
        summary['order_count'] = len(summary.pop('order_ids'))
        summary.pop('_latest_key', None)
        purchased_products.append(summary)
    purchased_products.sort(
        key=lambda row: (row['latest_date'] or date.min, row['name'].lower()),
        reverse=True,
    )

    query = PI.query.options(
        joinedload(PI.items).joinedload(PIItem.product)
    ).filter_by(customer_id=id).filter(PI.deleted_at.is_(None))

    if pi_number:
        query = query.filter(PI.pi_number.contains(pi_number))
    if date_from:
        try:
            d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
            query = query.filter(PI.issue_date >= d_from)
        except ValueError:
            pass
    if date_to:
        try:
            d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
            query = query.filter(PI.issue_date <= d_to)
        except ValueError:
            pass
    if amount_min:
        try:
            query = query.filter((PI.total_amount + func.coalesce(PI.shipping_cost, 0)) >= float(amount_min))
        except ValueError:
            pass
    if amount_max:
        try:
            query = query.filter((PI.total_amount + func.coalesce(PI.shipping_cost, 0)) <= float(amount_max))
        except ValueError:
            pass
    if product:
        query = query.join(PI.items).join(PIItem.product).filter(
            Product.name.ilike(f'%{product}%')
        ).distinct()

    pis = query.order_by(PI.created_at.desc()).all()
    follow_up_query = CustomerFollowUp.query.filter_by(customer_id=id)
    if not is_admin():
        accessible_pis = filter_by_user(PI.query, PI, 'salesperson').filter_by(customer_id=id).with_entities(PI.id)
        follow_up_query = follow_up_query.filter(or_(
            CustomerFollowUp.event_type.is_(None),
            CustomerFollowUp.event_type == 'customer_reassigned',
            CustomerFollowUp.pi_id.in_(accessible_pis.statement),
        ))
    follow_ups = follow_up_query.order_by(
        CustomerFollowUp.contacted_at.desc(), CustomerFollowUp.id.desc()
    ).all()
    suggested_days = _follow_up_default_days(customer, customer.follow_up_status)
    suggested_date = date.today() + timedelta(days=suggested_days) if suggested_days else None
    follow_up_defaults = {
        status: _follow_up_default_days(customer, status)
        for status in CUSTOMER_FOLLOW_UP_STATUSES
    }
    active_files = CustomerFile.query.filter_by(customer_id=id).filter(
        CustomerFile.deleted_at.is_(None)
    ).order_by(CustomerFile.created_at.desc(), CustomerFile.id.desc()).all()
    customer_folders = CustomerFolder.query.filter_by(customer_id=id).order_by(CustomerFolder.name).all()
    folder_files = {folder.id: [] for folder in customer_folders}
    general_files = []
    archived_pi_files = []
    pi_files = {}
    active_pi_ids = {pi.id for pi in all_pis}
    for customer_file in active_files:
        if customer_file.pi_id in active_pi_ids:
            pi_files.setdefault(customer_file.pi_id, []).append(customer_file)
        elif customer_file.pi_id is None:
            folder_files.get(customer_file.folder_id, general_files).append(customer_file)
        else:
            archived_pi_files.append(customer_file)
    resp = make_response(render_template('customer_detail.html', customer=customer, pis=pis,
                                          return_to=_customer_list_return_url(),
                                          all_pi_count=len(all_pis),
                                          latest_deal_date=(all_pis[0].issue_date if all_pis else None),
                                          purchased_products=purchased_products,
                                          customer_folder_pis=all_pis,
                                          general_files=general_files, pi_files=pi_files,
                                          customer_folders=customer_folders, folder_files=folder_files,
                                          selected_customer_folder=request.args.get('customer_folder', type=int),
                                          archived_pi_files=archived_pi_files,
                                          customer_file_count=len(active_files),
                                          follow_ups=follow_ups, suggested_date=suggested_date,
                                          customer_activity_labels=CUSTOMER_ACTIVITY_LABELS,
                                          accessible_pi_ids={pi.id for pi in all_pis if can_access_pi(pi)},
                                          activity_time_offset=timedelta(hours=8),
                                          customer_type_label=_customer_type_label(customer),
                                          today=date.today(),
                                          follow_up_defaults=follow_up_defaults,
                                          pi_number=pi_number, date_from=date_from, date_to=date_to,
                                          product=product, amount_min=amount_min, amount_max=amount_max))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


@app.route('/customers/<int:id>/follow-ups', methods=['POST'])
@login_required
def customer_follow_up_add(id):
    return _save_customer_follow_up(id, url_for('customer_detail', id=id, _anchor='follow-ups'))


@app.post('/follow-ups')
@login_required
def dashboard_follow_up():
    customer_id = request.form.get('customer_id', type=int)
    if not customer_id or not request.form.get('contacted_at', '').strip():
        flash('请选择客户和跟进日期。', 'danger')
        return redirect(url_for('index'))
    return _save_customer_follow_up(customer_id, url_for('index'))


def _save_customer_follow_up(id, destination):
    customer = Customer.query.get_or_404(id)
    require_customer_access(customer)
    content = request.form.get('content', '').strip()
    status = request.form.get('status', 'needs_followup').strip()
    if not content:
        flash('请填写本次沟通内容。', 'danger')
        return redirect(destination)
    if status not in CUSTOMER_FOLLOW_UP_STATUSES:
        flash('请选择有效的跟进状态。', 'danger')
        return redirect(destination)
    contacted_text = request.form.get('contacted_at', '').strip()
    try:
        contacted_at = datetime.strptime(contacted_text, '%Y-%m-%d') if contacted_text else datetime.utcnow()
    except ValueError:
        flash('联系日期格式无效。', 'danger')
        return redirect(destination)
    next_text = request.form.get('next_follow_up_date', '').strip()
    if status == 'paused' or _customer_type_is_invalid(customer):
        next_date = None
    elif next_text:
        try:
            next_date = datetime.strptime(next_text, '%Y-%m-%d').date()
        except ValueError:
            flash('下次联系日期格式无效。', 'danger')
            return redirect(destination)
    else:
        days = _follow_up_default_days(customer, status)
        next_date = contacted_at.date() + timedelta(days=days) if days else None
    follow_up = CustomerFollowUp(
        customer_id=customer.id, content=content, status=status,
        contacted_at=contacted_at, next_follow_up_date=next_date,
        created_by=current_salesperson_name() or session.get('username', ''),
    )
    customer.follow_up_status = status
    customer.next_follow_up_date = next_date
    customer.last_follow_up_at = contacted_at
    db.session.add(follow_up)
    db.session.flush()
    _audit('create', 'customer_follow_up', follow_up.id,
           f'客户跟进：{customer.name}', after={
               'customer_id': customer.id, 'status': status,
               'contacted_at': contacted_at.isoformat(),
               'next_follow_up_date': next_date.isoformat() if next_date else None,
           })
    db.session.commit()
    flash('跟进记录已保存。', 'success')
    return redirect(destination)


@app.post('/customers/<int:id>/folders')
@login_required
def customer_folder_create(id):
    customer = require_customer_access(db.get_or_404(Customer, id))
    return_to = _customer_list_return_url()
    name = request.form.get('name', '').strip()
    if not name or len(name) > 100 or any(char in '/\\' or not char.isprintable() for char in name):
        flash('请输入 1 至 100 字的文件夹名称，名称中不能包含斜杠或控制字符。', 'danger')
        return redirect(url_for('customer_detail', id=id, return_to=return_to, _anchor='customer-files'))

    folder = CustomerFolder(customer_id=customer.id, name=name)
    db.session.add(folder)
    try:
        db.session.flush()
        _audit('create', 'customer_folder', folder.id, f'新建客户子文件夹：{name}',
               after={'customer_id': customer.id, 'name': name})
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        folder = CustomerFolder.query.filter_by(customer_id=id, name=name).first()
        if folder is None:
            raise
        flash('同名文件夹已存在，已为你选中。', 'warning')
    else:
        flash(f'已创建文件夹“{name}”。', 'success')
    return redirect(url_for('customer_detail', id=id, return_to=return_to,
                            customer_folder=folder.id, _anchor='customer-files'))


def _customer_file_upload_destination(customer_id):
    destination = request.form.get('destination')
    # Retain uploads from forms opened before the destination selector changed.
    pi_id = request.form.get('pi_id', type=int) if destination is None else None
    folder = None
    if destination:
        match = re.fullmatch(r'(pi|folder):([1-9][0-9]{0,18})', destination)
        if not match or int(match[2]) > 2**63 - 1:
            abort(400, description='请选择有效的存入文件夹。')
        if match[1] == 'folder':
            folder = CustomerFolder.query.filter_by(id=int(match[2]), customer_id=customer_id).first()
            if folder is None:
                abort(400, description='请选择该客户名下的有效子文件夹。')
        else:
            pi_id = int(match[2])
    pi = None
    if pi_id:
        pi = PI.query.filter_by(id=pi_id, customer_id=customer_id, deleted_at=None).first()
        if pi is None:
            abort(400, description='请选择该客户名下的有效 PI 文件夹。')
    return pi, folder


@app.route('/customers/<int:id>/files', methods=['POST'])
@login_required
def customer_file_upload(id):
    customer = Customer.query.get_or_404(id)
    require_customer_access(customer)
    pi, folder = _customer_file_upload_destination(id)
    folder_url = url_for('customer_detail', id=id, customer_folder=folder.id if folder else None,
                         return_to=_customer_list_return_url() if request.form.get('return_to') else None,
                         _anchor='customer-files')
    uploads = [item for item in request.files.getlist('files') if item and item.filename]
    if not uploads:
        flash('请选择要上传的文件。', 'danger')
        return redirect(folder_url)
    if len(uploads) > 8:
        flash('每次最多上传 8 个文件。', 'danger')
        return redirect(folder_url)

    note = request.form.get('note', '').strip()
    if len(note) > 300:
        flash('文件说明不能超过 300 个字符。', 'danger')
        return redirect(folder_url)

    validated = []
    try:
        for upload in uploads:
            validated.append((upload, *_validate_customer_file(upload)))
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(folder_url)

    saved_names = []
    try:
        for upload, original_name, extension, size, mime_type in validated:
            stored_name = _save_customer_file(upload, extension)
            saved_names.append(stored_name)
            record = CustomerFile(
                customer_id=customer.id, pi_id=pi.id if pi else None, folder=folder,
                stored_name=stored_name, original_name=original_name,
                mime_type=mime_type, size_bytes=size, note=note,
                created_by=current_salesperson_name() or session.get('username', ''),
            )
            db.session.add(record)
            db.session.flush()
            _audit('create', 'customer_file', record.id,
                   f'上传客户文件：{customer.name} / {original_name}', after={
                       'customer_id': customer.id, 'pi_id': record.pi_id,
                       'folder_id': record.folder_id,
                       'original_name': original_name, 'size_bytes': size,
                   })
        db.session.commit()
    except Exception:
        db.session.rollback()
        for stored_name in saved_names:
            _remove_upload(stored_name)
        raise
    folder_name = folder.name if folder else (pi.pi_number if pi else '客户资料')
    flash(f'已上传 {len(validated)} 个文件到“{folder_name}”。', 'success')
    return redirect(folder_url)


@app.route('/api/pi/<int:pi_id>/customs-attachments', methods=['GET','POST'])
@login_required
def customs_attachments(pi_id):
    pi = PI.query.filter_by(id=pi_id).filter(PI.deleted_at.is_(None)).first_or_404()
    require_pi_access(pi)
    require_customer_access(pi.customer)
    if request.method == 'POST':
        uploads = [f for f in request.files.getlist('files') if f.filename]
        if not uploads or len(uploads) > 8:
            return jsonify(error='请选择文件，每次最多8个。'),400
        try:
            validated = [(f,*_validate_customer_file(f)) for f in uploads]
        except ValueError as exc:
            return jsonify(error=str(exc)),400
        saved = []
        try:
            for f,name,ext,size,mime in validated:
                stored = _save_customer_file(f,ext); saved.append(stored)
                record = CustomerFile(customer_id=pi.customer_id,pi_id=pi.id,stored_name=stored,
                    original_name=name,mime_type=mime,size_bytes=size,note='报关资料',
                    created_by=get_current_user().username)
                db.session.add(record);db.session.flush()
                _audit('create','customer_file',record.id,'上传报关资料到订单文件夹',
                       after=dict(customer_id=pi.customer_id,pi_id=pi.id,original_name=name,size_bytes=size))
            db.session.commit()
        except Exception:
            db.session.rollback()
            for name in saved:_remove_upload(name)
            raise
    files = CustomerFile.query.filter_by(pi_id=pi.id,customer_id=pi.customer_id,note='报关资料').filter(
        CustomerFile.deleted_at.is_(None)).order_by(CustomerFile.created_at.desc()).all()
    response = jsonify(files=[dict(name=f.original_name,size=f.size_label,
        url=url_for('customer_file_view',id=f.id),download_url=url_for('customer_file_view',id=f.id,download=1)) for f in files],
        folder_url=url_for('customer_detail',id=pi.customer_id,_anchor='customer-files'))
    response.headers['Cache-Control']='private, no-store'
    return response


@app.route('/api/pi/<int:pi_id>/procurement-attachments', methods=['GET', 'POST'])
@admin_required
def procurement_attachments(pi_id):
    pi = PI.query.filter_by(id=pi_id).filter(PI.deleted_at.is_(None)).first_or_404()
    if request.method == 'POST':
        uploads = [f for f in request.files.getlist('files') if f and f.filename]
        if not uploads or len(uploads) > 8:
            return jsonify(error='请选择文件，每次最多 8 个。'), 400
        try:
            validated = [(f, *_validate_customer_file(f)) for f in uploads]
            if sum(item[3] for item in validated) > 30 * 1024 * 1024:
                raise ValueError('每批附件合计不能超过 30 MB，请分批上传。')
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

        saved_names = []
        try:
            for upload, name, extension, size, mime in validated:
                stored_name = 'procurement_' + uuid.uuid4().hex + extension
                # Track the name before writing, so rollback also removes partial writes.
                saved_names.append(stored_name)
                upload.save(os.path.join(current_app.config['UPLOAD_DIR'], stored_name))
                record = ProcurementAttachment(
                    pi_id=pi.id, stored_name=stored_name,
                    original_name=name, mime_type=mime, size_bytes=size,
                    created_by=get_current_user().username,
                )
                db.session.add(record)
                db.session.flush()
                _audit('create', 'procurement_attachment', record.id, '上传采购附件',
                       after=dict(pi_id=pi.id, original_name=name, size_bytes=size))
            db.session.commit()
        except Exception:
            db.session.rollback()
            for stored_name in saved_names:
                _remove_upload(stored_name)
            raise

    return _procurement_attachments_response(pi.id)


def _procurement_attachments_response(pi_id):
    files = ProcurementAttachment.query.filter_by(pi_id=pi_id).filter(
        ProcurementAttachment.deleted_at.is_(None),
    ).order_by(
        ProcurementAttachment.created_at.desc(), ProcurementAttachment.id.desc(),
    ).all()
    response = jsonify(
        files=[dict(
            id=f.id, name=f.original_name, size=f.size_label,
            is_image=f.is_image,
            url=url_for('procurement_attachment_view', id=f.id),
            thumbnail_url=(url_for('procurement_attachment_thumbnail', id=f.id) if f.is_image else ''),
            download_url=url_for('procurement_attachment_view', id=f.id, download=1),
            delete_url=url_for('procurement_attachment_delete', id=f.id),
        ) for f in files],
    )
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _procurement_attachment_record(id):
    return ProcurementAttachment.query.join(PI).filter(
        ProcurementAttachment.id == id,
        ProcurementAttachment.deleted_at.is_(None), PI.deleted_at.is_(None),
    ).first_or_404()


def _procurement_attachment_path(record):
    safe_name = secure_filename(record.stored_name or '')
    if not safe_name or safe_name != record.stored_name:
        abort(404)
    path = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if not os.path.isfile(path):
        abort(404)
    return path


@app.route('/procurement-attachments/<int:id>')
@admin_required
def procurement_attachment_view(id):
    record = _procurement_attachment_record(id)
    return send_file(
        _procurement_attachment_path(record),
        mimetype=record.mime_type or 'application/octet-stream',
        as_attachment=(request.args.get('download') == '1'
                       or not (record.is_image or record.mime_type == 'application/pdf')),
        download_name=record.original_name, conditional=True,
    )


@app.route('/procurement-attachments/<int:id>/thumbnail')
@admin_required
def procurement_attachment_thumbnail(id):
    record = _procurement_attachment_record(id)
    if not record.is_image:
        abort(404)
    return send_file(_ensure_product_thumbnail(record.stored_name,
                                               _procurement_attachment_path(record)), conditional=True)


@app.route('/procurement-attachments/<int:id>/delete', methods=['POST'])
@admin_required
def procurement_attachment_delete(id):
    record = _procurement_attachment_record(id)
    record.deleted_at = datetime.utcnow()
    _audit('soft_delete', 'procurement_attachment', record.id, '删除采购附件', before=dict(
        pi_id=record.pi_id, original_name=record.original_name, stored_name=record.stored_name,
    ))
    db.session.commit()
    return _procurement_attachments_response(record.pi_id)


@app.route('/customer-files/<int:id>')
@login_required
def customer_file_view(id):
    record = CustomerFile.query.filter_by(id=id).filter(CustomerFile.deleted_at.is_(None)).first_or_404()
    customer = Customer.query.get_or_404(record.customer_id)
    require_customer_access(customer)
    safe_name = secure_filename(record.stored_name or '')
    if not safe_name or safe_name != record.stored_name:
        abort(404)
    path = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if not os.path.isfile(path):
        abort(404)
    download = request.args.get('download') == '1' or not record.is_previewable
    return send_file(
        path, mimetype=record.mime_type or 'application/octet-stream',
        as_attachment=download, download_name=record.original_name,
        conditional=True,
    )


@app.route('/customer-files/<int:id>/thumbnail')
@login_required
def customer_file_thumbnail(id):
    """Serve a private thumbnail for an image in a customer's file library."""
    record = CustomerFile.query.filter_by(id=id).filter(CustomerFile.deleted_at.is_(None)).first_or_404()
    customer = Customer.query.get_or_404(record.customer_id)
    require_customer_access(customer)
    if not (record.mime_type or '').startswith('image/'):
        abort(404)
    safe_name = secure_filename(record.stored_name or '')
    if not safe_name or safe_name != record.stored_name:
        abort(404)
    source_path = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if not os.path.isfile(source_path):
        abort(404)
    return send_file(
        _ensure_product_thumbnail(safe_name, source_path),
        conditional=True,
        max_age=604800,
    )


@app.route('/customer-files/<int:id>/delete', methods=['POST'])
@login_required
def customer_file_delete(id):
    record = CustomerFile.query.filter_by(id=id).filter(CustomerFile.deleted_at.is_(None)).first_or_404()
    customer = Customer.query.get_or_404(record.customer_id)
    require_customer_access(customer)
    if record.pi_id and (record.mime_type or '').startswith('image/') and not is_admin():
        abort(403)
    record.deleted_at = datetime.utcnow()
    _audit('soft_delete', 'customer_file', record.id,
           f'删除客户文件：{customer.name} / {record.original_name}', before={
               'customer_id': customer.id, 'pi_id': record.pi_id,
               'original_name': record.original_name, 'stored_name': record.stored_name,
           })
    db.session.commit()
    flash('文件已移除。', 'success')
    return redirect(url_for('customer_detail', id=customer.id, customer_folder=record.folder_id,
                            _anchor='customer-files'))


def performance_receipts():
    """Active receipts and their shared performance date for stats and payroll."""
    received_on = func.coalesce(FinanceReview.occurred_on, func.date(Payment.created_at, '+8 hours'))
    query = (db.session.query(Payment, PI, received_on.label('received_on'), receipt_owner(received_on))
             .join(PI, Payment.pi_id == PI.id)
             .outerjoin(FinanceReview, and_(FinanceReview.kind == 'payment', FinanceReview.record_id == Payment.id))
             .options(joinedload(PI.customer))
             .filter(Payment.deleted_at.is_(None), PI.deleted_at.is_(None), Payment.amount > 0,
                     received_on.isnot(None)))
    return query, received_on


@app.get('/admin/analysis')
@admin_required
def analysis_center():
    from sqlalchemy.orm import Load
    from sales_analysis import ranges, summarize

    shortcuts = ranges(department_today())
    unit = request.args.get('unit', 'month')
    units = {'day': '日', 'month': '月', 'quarter': '季度', 'year': '年'}
    if unit not in units:
        abort(400)
    country = normalize_country(request.args.get('country', ''))
    sp = request.args.get('sp', '').strip()
    start, end = shortcuts['今年']
    if 'date_from' in request.args or 'date_to' in request.args:
        try:
            start, end = (date.fromisoformat(request.args[key]) if request.args.get(key) else None
                          for key in ('date_from', 'date_to'))
            if start and end and start > end:
                raise ValueError
        except ValueError:
            flash('日期范围无效，请检查开始和结束日期。', 'warning')
            return redirect(url_for('analysis_center'))
    sources = {str(item.id): item.value for item in _field_options('customer_source')}
    sources['none'] = '未填写'
    source = request.args.get('source', '')
    if source and source not in sources:
        abort(400)
    cohort = db.session.query(Customer.id, Customer.source_id, Customer.country, Customer.salesperson).filter(
        Customer.deleted_at.is_(None))
    created = func.date(Customer.created_at, '+8 hours')
    query, received = performance_receipts()
    if start:
        cohort = cohort.filter(created >= start)
        query = query.filter(received >= start)
    if end:
        cohort = cohort.filter(created <= end)
        query = query.filter(received <= end)
    rows = query.options(
        Load(Payment).load_only(Payment.amount, Payment.performance_usd_rate),
        Load(PI).load_only(PI.customer_id, PI.salesperson, PI.currency, PI.eur_usd_rate,
                           PI.currency_usd_rate, PI.exchange_rate),
        joinedload(PI.customer).load_only(Customer.name, Customer.country, Customer.deleted_at, Customer.source_id),
    )
    return render_template('analysis_center.html', shortcuts=shortcuts, start=start, end=end,
                           units=units, unit=unit, country=country, sp=sp,
                           sources=sources, source=source,
                           **summarize(rows, unit, country, sp, cohort=cohort, source=source))


@app.route('/sales-stats')
@login_required
def sales_stats():
    """Performance by each receipt's actual arrival date and salesperson."""
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    preset = request.args.get('preset', '').strip()
    sp_filter = list(dict.fromkeys(v.strip() for v in request.args.getlist('sp') if v.strip()))
    department_filter = request.args.get('department', '').strip()
    exporting = request.args.get('export') == 'xlsx'
    admin = is_admin()
    viewer = get_current_user()
    today = department_today()
    departments = department_choices(admin, viewer.id, today)
    department = next((item for item in departments if str(item.id) == department_filter), None)
    if department_filter and department is None:
        if exporting:
            abort(403)
        flash('当前无法查看该部门，已清除部门筛选。', 'warning')
        return redirect(url_for('sales_stats', department='', sp=sp_filter or [''],
                                date_from=date_from, date_to=date_to, preset=preset))
    if department is None and not admin:
        department = next((item for item in departments if item.share_performance), None)
    team_view = bool(department and department.share_performance and not admin)
    if team_view:
        sp_filter = []

    # Apply preset date ranges
    if preset == 'this_month':
        date_from = today.replace(day=1).strftime('%Y-%m-%d')
        date_to = today.strftime('%Y-%m-%d')
    elif preset == 'last_month':
        first_of_this_month = today.replace(day=1)
        last_of_last_month = first_of_this_month - timedelta(days=1)
        date_from = last_of_last_month.replace(day=1).strftime('%Y-%m-%d')
        date_to = last_of_last_month.strftime('%Y-%m-%d')
    elif preset == 'this_year':
        date_from = today.replace(month=1, day=1).strftime('%Y-%m-%d')
        date_to = today.strftime('%Y-%m-%d')

    receipts, receipt_date = performance_receipts()
    owner = receipt_owner(receipt_date)
    if sp_filter:
        receipts = receipts.filter(owner.in_(sp_filter))
    for value, lower in ((date_from, True), (date_to, False)):
        try:
            boundary = datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            continue
        receipts = receipts.filter(receipt_date >= boundary if lower
                                   else receipt_date <= boundary)
    department_names = []
    if department is not None:
        department_names = [name for name in department_salespeople(department.id, today)
                            if not sp_filter or name in sp_filter]
        receipts = receipts.filter(owner.in_(department_names))
    team_stats = department_totals(receipts, department_names, owner) if team_view and not exporting else None
    if not admin:
        receipts = receipts.filter(owner == viewer.salesperson_name
                                   if viewer.salesperson_name else False)
    rows = receipts.order_by(receipt_date.desc(), Payment.id.desc()).all()
    groups = {name: dict(total=0.0, pis=set(), customers=set())
              for name in department_names if admin}
    details = []
    for payment, pi, received_on, seller in rows:
        if isinstance(received_on, str):
            received_on = date.fromisoformat(received_on)
        amount = payment_to_usd(payment, pi)
        name = seller or '(未分配)'
        group = groups.setdefault(name, dict(total=0.0, pis=set(), customers=set()))
        group['total'] += amount
        group['pis'].add(pi.id)
        group['customers'].add(pi.customer_id)
        details.append(SimpleNamespace(pi=pi, payment=payment, received_on=received_on,
                                       salesperson=seller, amount_usd=amount))
    results = sorted((SimpleNamespace(salesperson=name, total_amount=g['total'],
                       pi_count=len(g['pis']), customer_count=len(g['customers']))
                      for name, g in groups.items()), key=lambda r: (-r.total_amount, r.salesperson))
    if exporting:
        from receipt_export import export_receipts
        actual_ids = {r[0] for r in db.session.query(FinanceReview.record_id).filter(
            FinanceReview.kind == 'payment', FinanceReview.occurred_on.isnot(None)).all()}
        output = export_receipts(details, date_from, date_to,
                                 sp_filter if admin else [viewer.salesperson_name], actual_ids,
                                 department=department.name if department is not None else '')
        response = send_file(output, as_attachment=True,
            download_name='实际到账明细_' + date.today().isoformat() + '.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    if team_stats is not None:
        results = team_stats
    response = make_response(render_template('sales_stats.html', stats=results,
                           grand_total=sum(r.total_amount for r in results),
                           grand_pi_count=len({pi.id for _, pi, _, _ in rows}),
                           date_from=date_from, date_to=date_to, preset=preset,
                           sp_filter=sp_filter, receipts=details,
                           has_rmb=any(pi.currency != 'USD' for _, pi, _, _ in rows),
                           departments=departments, department=department, team_view=team_view,
                           viewer_salesperson=viewer.salesperson_name))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _report_filter_values():
    """Return normalized salesperson/date filters shared by admin PI reports."""
    salesperson_filter = request.args.get('salesperson', '').strip()
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    preset = request.args.get('preset', '').strip()

    today = date.today()
    if preset == 'this_month':
        date_from = today.replace(day=1).isoformat()
        date_to = today.isoformat()
    elif preset == 'last_month':
        last_day = today.replace(day=1) - timedelta(days=1)
        date_from = last_day.replace(day=1).isoformat()
        date_to = last_day.isoformat()
    elif preset == 'this_year':
        date_from = today.replace(month=1, day=1).isoformat()
        date_to = today.isoformat()
    else:
        preset = ''

    def normalized_date(value):
        if not value:
            return ''
        try:
            return datetime.strptime(value, '%Y-%m-%d').date().isoformat()
        except ValueError:
            return ''

    date_from = normalized_date(date_from)
    date_to = normalized_date(date_to)
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    return salesperson_filter, date_from, date_to, preset


def _apply_report_filters(query, salesperson_filter, date_from, date_to):
    """Apply the shared report filters to a PI query using PI issue dates."""
    if salesperson_filter:
        query = query.filter(PI.salesperson == salesperson_filter)
    if date_from:
        query = query.filter(PI.issue_date >= date.fromisoformat(date_from))
    if date_to:
        query = query.filter(PI.issue_date <= date.fromisoformat(date_to))
    return query


@app.route('/fees')
@app.route('/profit-report')
@admin_required
def fees_report():
    """Administrator-only per-order profit report, normalized to RMB."""
    default_exchange_rate = _get_exchange_rate()
    salesperson_filter, date_from, date_to, preset = _report_filter_values()

    customer_name_filter = request.args.get('customer_name', '').strip()

    # An order enters this report after any payment. Profit is calculated from
    # the full order revenue, but is only shown once all PI items have purchase
    # quantities so an incomplete purchase order cannot inflate profit.
    pi_query = PI.query.options(
        joinedload(PI.customer),
        selectinload(PI.items),
        selectinload(PI.procurements),
        selectinload(PI.payments),
        selectinload(PI.expenses),
    ).filter(
        PI.received_amount > 0,
        PI.deleted_at.is_(None),
    )
    country_filter, country_options, country_matches = _read_country_filter(
        pi_query.join(PI.customer).with_entities(Customer.country)
    )
    pi_query = _apply_report_filters(
        pi_query, salesperson_filter, date_from, date_to
    )
    if customer_name_filter:
        pi_query = pi_query.filter(_pi_customer_contact_filter(customer_name_filter))
    if country_filter:
        pi_query = pi_query.filter(PI.customer.has(Customer.country.in_(country_matches)))
    pis = pi_query.order_by(PI.created_at.desc(), PI.id.asc()).all()

    def finite_amount(amount):
        try:
            value = float(amount or 0)
        except (TypeError, ValueError):
            return 0.0
        return value if math.isfinite(value) else 0.0

    def to_rmb(amount, currency, exchange_rate):
        value = finite_amount(amount)
        return value if (currency or 'USD').upper() == 'RMB' else value * exchange_rate

    pi_list = []
    for pi in pis:
        exchange_rate = _pi_exchange_rate(pi)
        if pi.currency not in ('USD','RMB'):
            exchange_rate = currency_to_rmb(pi, 1)
        currency = (pi.currency or 'USD').upper()
        sym = currency_symbol(currency)
        product_revenue_rmb = to_rmb(pi.product_subtotal, currency, exchange_rate)
        adjustment_rmb = to_rmb(pi.other_charges, currency, exchange_rate)
        order_revenue_rmb = product_revenue_rmb + adjustment_rmb
        order_revenue = finite_amount(pi.grand_total)

        purchased_by_item = {}
        procurement_cost_rmb = 0.0
        for procurement in pi.procurements:
            purchased_by_item[procurement.pi_item_id] = (
                purchased_by_item.get(procurement.pi_item_id, 0)
                + int(procurement.quantity or 0)
            )
            procurement_cost_rmb += finite_amount(procurement.total)
        procurement_data_complete = bool(pi.items) and all(
            int(item.quantity or 0) > 0
            and purchased_by_item.get(item.id, 0) >= int(item.quantity or 0)
            for item in pi.items
        )

        active_payments = [payment for payment in pi.payments if payment.deleted_at is None]
        received = sum(finite_amount(payment.amount) for payment in active_payments)
        settled = received + sum(finite_amount(payment.fee) for payment in active_payments)
        unpaid = max(0.0, order_revenue - settled)
        receipt_ratio = min(
            1.0,
            settled / order_revenue if order_revenue > 0 else 0.0,
        )
        received_rmb = to_rmb(received, currency, exchange_rate)
        payment_fee_rmb = sum(
            to_rmb(payment.fee, payment.receiving_account_currency or currency, exchange_rate)
            for payment in active_payments
        )
        payment_lines = [{
            'amount': finite_amount(payment.amount),
            'fee': finite_amount(payment.fee),
            'order_no': payment.order_no or '',
            'date': payment.created_at.strftime('%Y-%m-%d') if payment.created_at else '',
        } for payment in active_payments]
        expense_lines = []
        recorded_expense_rmb = 0.0
        for expense in sorted(pi.expenses, key=lambda item: item.created_at or datetime.min, reverse=True):
            expense_currency = (expense.currency or 'RMB').upper()
            amount_rmb = currency_to_rmb(pi, expense.amount, expense_currency)
            recorded_expense_rmb += amount_rmb
            expense_lines.append({
                'id': expense.id,
                'category': expense.category,
                'amount': finite_amount(expense.amount),
                'currency': expense_currency,
                'symbol': currency_symbol(expense_currency),
                'amount_rmb': round(amount_rmb, 2),
                'note': expense.note or '',
                'has_attachment': bool(expense.attachment),
            })
        supplier_freight_rmb = finite_amount(pi.supplier_freight_cost)
        # A receiving fee reduces cash income.  The report shows both the
        # contracted-order view and the cash-received view, so that a partial
        # payment is never presented as the full order revenue.
        net_income_rmb = order_revenue_rmb - payment_fee_rmb
        received_net_income_rmb = received_rmb
        actual_expense_rmb = recorded_expense_rmb + supplier_freight_rmb
        total_actual_cost_rmb = procurement_cost_rmb + actual_expense_rmb
        allocated_cost_rmb = total_actual_cost_rmb
        potential_duplicate_freight = supplier_freight_rmb > 0 and any(
            '运费' in line['category'].strip() for line in expense_lines
        )

        profit_rmb = None
        margin_pct = None
        received_profit_rmb = received_net_income_rmb - total_actual_cost_rmb
        received_margin_pct = (received_profit_rmb / received_net_income_rmb * 100
                               if received_net_income_rmb else None)
        if procurement_data_complete:
            profit_rmb = net_income_rmb - total_actual_cost_rmb
            if net_income_rmb:
                margin_pct = profit_rmb / net_income_rmb * 100

        pi_list.append({
            'id': pi.id,
            'pi_number': pi.pi_number,
            'customer': pi.customer.name if pi.customer else '未知客户',
            'salesperson': pi.salesperson or '',
            'country': pi.customer.country if pi.customer else '',
            'currency': currency,
            'exchange_rate': exchange_rate,
            'sym': sym,
            'product_revenue': pi.product_subtotal,
            'adjustment': pi.other_charges,
            'adjustment_abs': abs(finite_amount(pi.other_charges)),
            'order_revenue': pi.grand_total,
            'received': received,
            'unpaid': round(unpaid, 2),
            'receipt_ratio': round(receipt_ratio * 100, 1),
            'product_revenue_rmb': round(product_revenue_rmb, 2),
            'adjustment_rmb': round(adjustment_rmb, 2),
            'order_revenue_rmb': round(order_revenue_rmb, 2),
            'net_income_rmb': round(net_income_rmb, 2),
            'received_rmb': round(received_rmb, 2),
            'received_net_income_rmb': round(received_net_income_rmb, 2),
            'procurement_cost_rmb': round(procurement_cost_rmb, 2),
            'procurement_data_complete': procurement_data_complete,
            'procurement_confirmed': bool(pi.procurement_confirmed),
            'payment_fee_rmb': round(payment_fee_rmb, 2),
            'actual_freight_rmb': round(supplier_freight_rmb, 2),
            'recorded_expense_rmb': round(recorded_expense_rmb, 2),
            'actual_expense_rmb': round(actual_expense_rmb, 2),
            'total_actual_cost_rmb': round(total_actual_cost_rmb, 2),
            'allocated_cost_rmb': round(allocated_cost_rmb, 2),
            'expense_lines': expense_lines,
            'payment_lines': payment_lines,
            'potential_duplicate_freight': potential_duplicate_freight,
            'profit_rmb': round(profit_rmb, 2) if profit_rmb is not None else None,
            'margin_pct': round(margin_pct, 1) if margin_pct is not None else None,
            'received_profit_rmb': round(received_profit_rmb, 2) if received_profit_rmb is not None else None,
            'received_margin_pct': round(received_margin_pct, 1) if received_margin_pct is not None else None,
            'date': pi.issue_date.strftime('%Y-%m-%d') if pi.issue_date else '',
            'paid': pi.paid,
        })

    profit_status_labels = {
        'shortfall': '回款不足',
        'incomplete_cost': '成本待完善',
        'normal': '正常订单',
    }
    profit_status = request.args.get('profit_status', '')
    if profit_status not in profit_status_labels:
        profit_status = ''
    if profit_status == 'shortfall':
        pi_list = [row for row in pi_list if row['received_profit_rmb'] < 0]
    elif profit_status == 'incomplete_cost':
        pi_list = [row for row in pi_list
                   if not row['procurement_confirmed'] or not row['procurement_data_complete']]
    elif profit_status == 'normal':
        pi_list = [row for row in pi_list
                   if row['received_profit_rmb'] >= 0
                   and row['procurement_confirmed'] and row['procurement_data_complete']]

    calculable = [row for row in pi_list if row['profit_rmb'] is not None]
    summary = {
        'total_count': len(pi_list),
        'calculable_count': len(calculable),
        'pending_count': sum(not row['procurement_data_complete'] or not row['procurement_confirmed'] for row in pi_list),
        'product_revenue_rmb': round(sum(row['product_revenue_rmb'] for row in pi_list), 2),
        'adjustment_rmb': round(sum(row['adjustment_rmb'] for row in pi_list), 2),
        'order_revenue_rmb': round(sum(row['order_revenue_rmb'] for row in pi_list), 2),
        'payment_fee_rmb': round(sum(row['payment_fee_rmb'] for row in pi_list), 2),
        'net_income_rmb': round(sum(row['net_income_rmb'] for row in pi_list), 2),
        'received_rmb': round(sum(row['received_rmb'] for row in pi_list), 2),
        'received_net_income_rmb': round(sum(row['received_net_income_rmb'] for row in pi_list), 2),
        'unpaid_rmb': round(sum(
            max(0.0, row['order_revenue_rmb'] - row['received_rmb'] - row['payment_fee_rmb'])
            for row in pi_list
        ), 2),
        'procurement_cost_rmb': round(sum(row['procurement_cost_rmb'] for row in pi_list), 2),
        'actual_expense_rmb': round(sum(row['actual_expense_rmb'] for row in pi_list), 2),
        'total_actual_cost_rmb': round(sum(row['total_actual_cost_rmb'] for row in pi_list), 2),
        'allocated_cost_rmb': round(sum(row['allocated_cost_rmb'] for row in pi_list), 2),
        'profit_rmb': round(sum(row['profit_rmb'] for row in calculable), 2),
        'received_profit_rmb': round(sum(row['received_profit_rmb'] for row in pi_list), 2),
    }
    summary['margin_pct'] = round(
        summary['profit_rmb'] / summary['net_income_rmb'] * 100, 1
    ) if summary['net_income_rmb'] else None
    summary['received_margin_pct'] = round(
        summary['received_profit_rmb'] / summary['received_net_income_rmb'] * 100, 1
    ) if summary['received_net_income_rmb'] else None

    pi_list, pagination = order_page(pi_list)
    resp = make_response(render_template(
        'fees.html', pagination=pagination,
        profit_status=profit_status, profit_status_labels=profit_status_labels,
        customer_name_filter=customer_name_filter, country_filter=country_filter, country_options=country_options,
        pi_list=pi_list,
        summary=summary,
        default_exchange_rate=default_exchange_rate,
        salesperson_filter=salesperson_filter,
        date_from=date_from,
        date_to=date_to,
        preset=preset,
    ))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


@app.route('/api/expenses', methods=['GET', 'POST'])
@login_required
def api_expenses():
    if request.method == 'POST':
        category_raw = request.form.get('category', '').strip()
        amount_str = request.form.get('amount', '0').strip()
        currency = request.form.get('currency', 'RMB').strip().upper()
        note = request.form.get('note', '').strip()[:1000]
        pi_id_str = request.form.get('pi_id', '').strip()
        try:
            pi_id = int(pi_id_str) if pi_id_str else None
        except ValueError:
            pi_id = None
        if not pi_id:
            return jsonify({'success': False, 'error': '订单真实成本必须关联一份 PI。'}), 400
        pi = PI.query.get_or_404(pi_id)
        require_pi_access(pi)
        if not category_raw:
            return jsonify({'success': False, 'error': '请选择订单真实成本类别。'}), 400
        try:
            category = _managed_field_value('expense_category', category_raw)
        except ValueError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 400
        try:
            amount = _nonnegative_float(amount_str, '真实成本金额')
        except ValueError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 400
        if amount <= 0:
            return jsonify({'success': False, 'error': '金额必须大于 0。'}), 400
        if currency not in {'RMB', 'USD'}:
            return jsonify({'success': False, 'error': '费用币种只能选择人民币或美元。'}), 400
        attachment_file = request.files.get('attachment')
        attachment_name = ''
        if attachment_file and attachment_file.filename:
            try:
                attachment_file.stream.seek(0, os.SEEK_END)
                attachment_size = attachment_file.stream.tell()
                attachment_file.stream.seek(0)
            except (AttributeError, OSError):
                attachment_size = 0
            if attachment_size > 12 * 1024 * 1024:
                return jsonify({'success': False, 'error': '凭证图片不能超过 12 MB。'}), 400
            attachment_name = _save_upload(attachment_file)
            if not attachment_name:
                return jsonify({
                    'success': False,
                    'error': '附件必须是有效的 JPG、PNG、WebP 或 GIF 图片。',
                }), 400
        exp = Expense(
            pi_id=pi_id,
            category=category[:200],
            amount=amount,
            currency=currency,
            note=note,
            attachment=attachment_name,
        )
        try:
            pi.dispatch_no_expenses = False
            db.session.add(exp)
            db.session.flush()
            _audit(
                'create', 'expense', exp.id,
                f'为 PI {pi.pi_number} 新增订单真实成本 {category}',
                after=_snapshot(exp, ['pi_id', 'category', 'amount', 'currency', 'note', 'attachment']),
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
            _remove_upload(attachment_name)
            raise
        return jsonify({'success': True, 'expense': exp.to_dict()})
    # GET
    pi_id = request.args.get('pi_id', type=int)
    q = Expense.query
    if pi_id:
        require_pi_access(PI.query.get_or_404(pi_id))
        q = q.filter_by(pi_id=pi_id)
    elif not is_admin():
        abort(403)
    expenses = q.order_by(Expense.created_at.desc()).all()
    return jsonify([e.to_dict() for e in expenses])


@app.route('/api/expenses/<int:id>', methods=['DELETE'])
@admin_required
def api_expense_delete(id):
    exp = Expense.query.get_or_404(id)
    pi = None
    if exp.pi_id:
        pi = PI.query.get_or_404(exp.pi_id)
        require_pi_access(pi)
    elif not is_admin():
        abort(403)
    attachment_name = exp.attachment or ''
    before = _snapshot(exp, ['pi_id', 'category', 'amount', 'currency', 'note', 'attachment'])
    _audit(
        'delete', 'expense', exp.id,
        f'删除 PI {pi.pi_number if pi else "未关联"} 的订单真实成本 {exp.category}',
        before=before,
    )
    db.session.delete(exp)
    if pi and exp.is_no_expense_confirmation:
        pi.dispatch_no_expenses = False
    db.session.commit()
    _remove_upload(attachment_name)
    return jsonify({'success': True, 'dispatch': _shipping_record_payload(pi) if pi else None})


@app.route('/expenses/<int:id>/attachment')
@login_required
def expense_attachment(id):
    """Serve an expense receipt only to users who may access its PI."""
    exp = Expense.query.get_or_404(id)
    if not exp.pi_id:
        abort(404)
    pi = PI.query.get_or_404(exp.pi_id)
    require_pi_access(pi)
    safe_name = secure_filename(exp.attachment or '')
    if not safe_name or safe_name != exp.attachment:
        abort(404)
    filepath = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if not os.path.isfile(filepath):
        abort(404)
    extension = os.path.splitext(safe_name)[1].lower()
    return send_file(
        filepath,
        conditional=True,
        download_name=f'{secure_filename(pi.pi_number) or "PI"}-真实成本凭证{extension}',
    )


@app.route('/customers/<int:id>/delete', methods=['POST'])
@login_required
def customer_delete(id):
    customer = Customer.query.get_or_404(id)
    require_customer_access(customer)
    if request.form.get('confirm_value', '').strip() != customer.name:
        if request.headers.get('Accept') == 'application/json':
            return jsonify(success=False, error='输入内容与客户名称不一致，未执行删除。'), 400
        flash('输入内容与客户名称不一致，未执行删除。', 'danger')
        return redirect(_customer_list_return_url())
    now = datetime.utcnow()
    before = _snapshot(customer, ['name', 'salesperson', 'deleted_at'])
    customer.deleted_at = now
    customer.version = (customer.version or 1) + 1
    related = PI.query.filter_by(customer_id=customer.id).filter(PI.deleted_at.is_(None)).all()
    for pi in related:
        pi.deleted_at = now
        pi.version = (pi.version or 1) + 1
    _audit('soft_delete', 'customer', customer.id, f'将客户 {customer.name} 及 {len(related)} 份 PI 移入回收站', before=before,
           after=_snapshot(customer, ['name', 'salesperson', 'deleted_at']))
    db.session.commit()
    if request.headers.get('Accept') == 'application/json':
        return jsonify(success=True)
    flash('客户已移入回收站。', 'success')
    return redirect(_customer_list_return_url())


@app.route('/customers/<int:id>/reassign', methods=['POST'])
@login_required
def customer_reassign(id):
    if not is_admin():
        flash('无权执行此操作。', 'danger')
        return redirect(url_for('customer_list'))
    customer = Customer.query.get_or_404(id)
    new_sp = request.form.get('salesperson', '').strip()
    old_sp = customer.salesperson
    before = _snapshot(customer, ['name', 'salesperson', 'version'])
    if not new_sp:
        flash('请选择业务员。', 'danger')
        return redirect(url_for('customer_edit', id=id))
    # Update customer
    customer.salesperson = new_sp
    customer.version = (customer.version or 1) + 1
    # Update all PIs under this customer
    transferred_at = datetime.utcnow()
    orders = PI.query.filter_by(customer_id=id).all()
    for order in orders:
        record_handover(order, new_sp, transferred_at)
        order.salesperson = new_sp
    count = len(orders)
    _audit('reassign', 'customer', customer.id, f'将客户从 {old_sp or "未分配"} 转交给 {new_sp}', before=before,
           after=_snapshot(customer, ['name', 'salesperson', 'version']))
    if old_sp != new_sp:
        _record_customer_activity(customer.id, 'customer_reassigned',
                                  f'{old_sp or "未分配"} → {new_sp} · 同步转交 {count} 份 PI')
    db.session.commit()
    old_label = old_sp or 'unassigned'
    flash(f'客户及其 {count} 份 PI 已从“{old_label}”转交给“{new_sp}”。', 'success')
    if request.form.get('from_detail') == '1':
        return redirect(url_for('customer_detail', id=id, return_to=_customer_list_return_url()))
    return redirect(url_for('customer_list'))


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Products
# ═══════════════════════════════════════════════════════════════════════

def _search_product_keywords(query, search):
    """Use the same literal, case-insensitive keyword matching in both pickers and lists."""
    fields = (Product.name, Product.chinese_name, Product.product_code, Product.specification)

    def matches(value):
        return db.or_(*(func.lower(field).contains(value.lower(), autoescape=True)
                        for field in fields))

    for token in search.split():
        query = query.filter(matches(token))
    exact = db.or_(*(func.lower(field) == search.lower() for field in fields))
    relevance = case((exact, 0), (matches(search), 1), else_=2)
    return query, relevance


@app.route('/products')
@login_required
def product_list():
    search = request.args.get('search', '').strip()
    filter_type = request.args.get('filter', '').strip()
    sort = request.args.get('sort', '').strip()
    page = request.args.get('page', 1, type=int)
    per_page = 50

    query = Product.query
    if filter_type == 'all':
        pass
    elif filter_type == 'inactive':
        query = query.filter(Product.active.is_(False))
    else:
        query = query.filter(Product.active.is_(True))
    relevance = None
    if search:
        query, relevance = _search_product_keywords(query, search)
    if filter_type == 'no_image':
        query = query.filter((Product.image == None) | (Product.image == ''))

    # Sorting
    sort_map = {
        'name_asc': Product.name.asc(),
        'name_desc': Product.name.desc(),
        'code_asc': Product.product_code.asc(),
        'code_desc': Product.product_code.desc(),
        'spec_asc': Product.specification.asc(),
        'spec_desc': Product.specification.desc(),
        'cn_asc': Product.chinese_name.asc(),
        'cn_desc': Product.chinese_name.desc(),
        'price_asc': Product.unit_price.asc(),
        'price_desc': Product.unit_price.desc(),
    }
    order_by = sort_map.get(sort, Product.created_at.desc())

    total = query.count()
    total_pages = max(1, (total + per_page - 1) // per_page)
    if page < 1: page = 1
    if page > total_pages: page = total_pages

    ordering = [order_by, Product.id.asc()]
    if relevance is not None and sort not in sort_map:
        ordering.insert(0, relevance)
    products = query.order_by(*ordering).limit(per_page).offset((page - 1) * per_page).all()
    return render_template('products.html', products=products, search=search, filter=filter_type,
                           sort=sort, page=page, total_pages=total_pages, total=total)


@app.route('/products/import', methods=['GET', 'POST'])
@admin_required
def product_import():
    """Import products from Excel file with floating images."""
    from openpyxl import load_workbook

    if request.method == 'POST':
        use_path = request.form.get('server_path', '').strip()
        own_tmp = False

        if use_path:
            # Import from server-side file path
            tmp_path = use_path
            if not os.path.exists(tmp_path):
                flash(f'找不到文件：{tmp_path}', 'danger')
                return redirect(url_for('product_import'))
            if not tmp_path.lower().endswith(('.xlsx', '.xlsm')):
                flash('文件必须为 .xlsx 或 .xlsm 格式。', 'danger')
                return redirect(url_for('product_import'))
            own_tmp = False
        else:
            # Uploaded file
            file = request.files.get('excel_file')
            if not file or not file.filename:
                flash('请选择 Excel 文件或输入服务器路径。', 'danger')
                return redirect(url_for('product_import'))

            if not file.filename.lower().endswith(('.xlsx', '.xlsm')):
                flash('请上传 .xlsx 或 .xlsm 文件。', 'danger')
                return redirect(url_for('product_import'))

            tmp_path = os.path.join(app.config['UPLOAD_DIR'], f'_import_{uuid.uuid4().hex}.xlsx')
            file.save(tmp_path)
            own_tmp = True

        created_images = []
        replaced_images = []
        try:
            wb = load_workbook(tmp_path)
            ws = wb.active

            header_index = {}
            for index, cell in enumerate(ws[1]):
                label = str(cell.value or '').strip().lower().replace(' ', '')
                if label:
                    header_index[label] = index

            def column_index(aliases, default=None):
                for alias in aliases:
                    if alias.lower().replace(' ', '') in header_index:
                        return header_index[alias.lower().replace(' ', '')]
                return default

            name_index = column_index(('产品英文名称', '英文名称', '产品名称', '名称', 'name'), 1)
            chinese_index = column_index(('产品中文名称', '中文名称', '中文名', 'chinese name'))
            code_index = column_index(('产品编码', '编码', 'sku', 'code'), 2 if chinese_index is None else 3)
            spec_index = column_index(('规格', 'specification', 'spec'), 3 if chinese_index is None else 4)
            price_index = column_index(('美元单价', '单价', '价格', 'unit price', 'price'), 4 if chinese_index is None else 5)

            # ── Extract floating images and map to rows ──
            row_images = {}  # row -> list of image objects
            for img in ws._images:
                try:
                    anchor = img.anchor
                    # TwoCellAnchor or OneCellAnchor
                    if hasattr(anchor, '_from'):
                        row = anchor._from.row  # 0-indexed
                        col = anchor._from.col
                        if row not in row_images:
                            row_images[row] = []
                        row_images[row].append(img)
                except Exception:
                    pass

            # ── Parse data rows (starting from row 2, 0-indexed row 1) ──
            imported = 0
            with_images = 0
            skipped = 0

            for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=False)):
                excel_row = row_idx + 1  # 0-indexed row number

                def cell_text(index):
                    if index is None or index >= len(row) or row[index].value is None:
                        return ''
                    return str(row[index].value).strip()

                name = cell_text(name_index)
                if not name or name == 'None':
                    skipped += 1
                    continue
                if len(name) > 200:
                    name = name[:200]

                chinese_name = cell_text(chinese_index)
                if len(chinese_name) > 200:
                    chinese_name = chinese_name[:200]

                code = cell_text(code_index)
                if len(code) > 100:
                    code = code[:100]

                spec = cell_text(spec_index)
                if len(spec) > 200:
                    spec = spec[:200]

                # Parse price
                price = 0.0
                if price_index is not None and price_index < len(row) and row[price_index].value is not None:
                    try:
                        price = float(str(row[price_index].value).strip().replace(',', ''))
                    except (ValueError, TypeError):
                        price = 0.0

                # ── Extract image for this row ──
                image_filename = ''
                if excel_row in row_images:
                    for img in row_images[excel_row]:
                        try:
                            # Save image data
                            img_data = img._data()
                            ext = img.format.lower() if img.format else 'png'
                            if ext in ('jpeg', 'jpg'):
                                ext = 'jpg'
                            elif ext not in ('png', 'gif', 'webp', 'bmp'):
                                ext = 'png'
                            unique_name = f"{uuid.uuid4().hex}.{ext}"
                            img_path = os.path.join(app.config['UPLOAD_DIR'], unique_name)
                            with open(img_path, 'wb') as f:
                                f.write(img_data)
                            image_filename = unique_name
                            created_images.append(unique_name)
                            with_images += 1
                            break  # take first image per row
                        except Exception:
                            pass

                # Check if product already exists (same name + code)
                existing = Product.query.filter_by(name=name, product_code=code).first()
                if existing:
                    # Update existing product
                    existing.chinese_name = chinese_name or existing.chinese_name
                    existing.specification = spec or existing.specification
                    existing.unit_price = price if price > 0 else existing.unit_price
                    if image_filename:
                        if existing.image:
                            replaced_images.append(existing.image)
                        existing.image = image_filename
                    imported += 1
                else:
                    if not chinese_name:
                        raise ValueError(f'第 {excel_row + 1} 行是新产品，中文名称不能为空。')
                    product = Product(
                        name=name,
                        chinese_name=chinese_name,
                        product_code=code,
                        specification=spec,
                        unit_price=price,
                        image=image_filename,
                    )
                    db.session.add(product)
                    imported += 1

            db.session.commit()
            for old_image in set(replaced_images):
                _remove_product_image_if_unused(old_image)
            flash(f'已导入 {imported} 个产品（其中 {with_images} 个带图片），跳过 {skipped} 个空行。', 'success')

        except Exception as e:
            db.session.rollback()
            for created_image in set(created_images):
                _remove_upload(created_image)
            flash(f'读取 Excel 文件失败：{str(e)}', 'danger')
        finally:
            # Clean up temp file (only if we created it)
            if own_tmp and os.path.exists(tmp_path):
                os.remove(tmp_path)

        return redirect(url_for('product_list'))

    return render_template('product_import.html')


@app.route('/products/add', methods=['GET', 'POST'])
@login_required
def product_add():
    if request.method == 'POST':
        try:
            unit_price = float(request.form.get('unit_price', '0').strip() or '0')
        except ValueError:
            unit_price = 0.0
        try:
            unit_price_rmb = float(request.form.get('unit_price_rmb', '0').strip() or '0')
        except ValueError:
            unit_price_rmb = 0.0
        image_file = request.files.get('image')
        image_filename = _save_upload(image_file) if image_file else ''
        product = Product(
            name=request.form.get('name', '').strip(),
            product_code=request.form.get('product_code', '').strip(),
            specification=request.form.get('specification', '').strip(),
            chinese_name=request.form.get('chinese_name', '').strip(),
            unit_price=unit_price,
            unit_price_rmb=unit_price_rmb,
            notes=request.form.get('notes', '').strip(),
            image=image_filename,
        )
        customs_ok, customs_error = _apply_product_customs_form(product, request.form)
        if not product.name:
            _remove_upload(image_filename)
            flash('产品名称不能为空。', 'danger')
            return render_template('product_form.html', product=product, editing=False)
        if not product.chinese_name:
            _remove_upload(image_filename)
            flash('中文名称不能为空。', 'danger')
            return render_template('product_form.html', product=product, editing=False)
        if not customs_ok:
            _remove_upload(image_filename)
            flash(customs_error, 'danger')
            return render_template('product_form.html', product=product, editing=False)
        try:
            db.session.add(product)
            db.session.flush()
            _audit('create', 'product', product.id, f'新增产品：{product.name}',
                   after=_snapshot(product, PRODUCT_AUDIT_FIELDS))
            db.session.commit()
        except Exception:
            db.session.rollback()
            _remove_upload(image_filename)
            raise
        flash('产品添加成功。', 'success')
        return redirect(url_for('product_list'))
    return render_template('product_form.html', product=None, editing=False)


def _product_list_return_url():
    """Carry list state through editing, allowing only the local product list."""
    fallback = url_for('product_list')
    raw = request.form.get('return_to', request.args.get('return_to', ''))
    try:
        target = urllib.parse.urlsplit(raw)
    except ValueError:
        return fallback
    if target.scheme or target.netloc or target.path != fallback:
        return fallback
    query = urllib.parse.parse_qs(target.query)
    values = {key: query[key][-1] for key in ('search', 'filter', 'sort', 'page') if key in query}
    anchor = target.fragment if re.fullmatch(r'row-[0-9]+', target.fragment) else None
    return url_for('product_list', _anchor=anchor, **values)


@app.route('/products/<int:id>')
@login_required
def product_detail(id):
    return render_template('product_detail.html', product=db.get_or_404(Product, id))


@app.route('/products/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def product_edit(id):
    product = Product.query.get_or_404(id)
    return_to = _product_list_return_url()
    if request.method == 'POST':
        new_name = request.form.get('name', '').strip()
        if not new_name:
            flash('产品名称不能为空。', 'danger')
            return render_template('product_form.html', product=product, editing=True, return_to=return_to)
        before = _snapshot(product, PRODUCT_AUDIT_FIELDS)
        old_image = product.image or ''
        new_image = ''
        image_file = request.files.get('image')
        if image_file and image_file.filename:
            new_image = _save_upload(image_file)

        product.name = new_name
        product.product_code = request.form.get('product_code', '').strip()
        product.specification = request.form.get('specification', '').strip()
        product.chinese_name = request.form.get('chinese_name', '').strip()
        try:
            product.unit_price_rmb = float(request.form.get('unit_price_rmb', '0').strip() or '0')
        except ValueError:
            product.unit_price_rmb = 0.0
        try:
            product.unit_price = float(request.form.get('unit_price', '0').strip() or '0')
        except ValueError:
            product.unit_price = 0.0
        product.notes = request.form.get('notes', '').strip()
        customs_ok, customs_error = _apply_product_customs_form(product, request.form)
        if not customs_ok:
            _remove_upload(new_image)
            flash(customs_error, 'danger')
            return render_template('product_form.html', product=product, editing=True, return_to=return_to)
        if new_image:
            product.image = new_image
        try:
            _audit('update', 'product', product.id, f'更新产品：{product.name}',
                   before=before, after=_snapshot(product, PRODUCT_AUDIT_FIELDS))
            db.session.commit()
        except Exception:
            db.session.rollback()
            _remove_upload(new_image)
            raise
        if new_image and old_image != new_image:
            _remove_product_image_if_unused(old_image)
        flash('产品更新成功。', 'success')
        return redirect(return_to)
    return render_template('product_form.html', product=product, editing=True, return_to=return_to)


@app.route('/products/<int:id>/delete', methods=['POST'])
@login_required
def product_delete(id):
    product = Product.query.get_or_404(id)
    action, reference_count, image_filename = _retire_or_delete_product(product)
    db.session.commit()
    if action == 'disabled':
        flash(f'产品已有 {reference_count} 条 PI 明细引用，已停用并保留历史数据。', 'warning')
    else:
        _remove_product_image_if_unused(image_filename)
        flash('产品未被业务引用，已删除。', 'success')
    return redirect(url_for('product_list'))


@app.route('/products/batch-delete', methods=['POST'])
@admin_required
def product_batch_delete():
    """Batch delete selected products."""
    ids_str = request.form.get('ids', '')
    if not ids_str:
        flash('未选择产品。', 'danger')
        return redirect(url_for('product_list'))
    ids = list(dict.fromkeys(
        int(i) for i in ids_str.split(',') if i.strip().isdigit()
    ))
    if not ids:
        flash('没有有效的产品编号。', 'danger')
        return redirect(url_for('product_list'))
    disabled_count = 0
    deleted_count = 0
    deleted_images = []
    for pid in ids:
        product = Product.query.get(pid)
        if product:
            action, _reference_count, image_filename = _retire_or_delete_product(product)
            if action == 'disabled':
                disabled_count += 1
            else:
                deleted_count += 1
                deleted_images.append(image_filename)
    db.session.commit()
    for image_filename in set(deleted_images):
        _remove_product_image_if_unused(image_filename)
    flash(f'处理完成：停用 {disabled_count} 个有业务引用的产品，删除 {deleted_count} 个未引用产品。', 'success')
    return redirect(url_for('product_list'))


@app.route('/api/products/add', methods=['POST'])
@login_required
def api_product_add():
    """AJAX endpoint — add a product and return JSON."""
    try:
        unit_price = float(request.form.get('unit_price', '0').strip() or '0')
    except ValueError:
        unit_price = 0.0
    try:
        unit_price_rmb = float(request.form.get('unit_price_rmb', '0').strip() or '0')
    except ValueError:
        unit_price_rmb = 0.0

    image_file = request.files.get('image')
    product = Product(
        name=request.form.get('name', '').strip(),
        product_code=request.form.get('product_code', '').strip(),
        specification=request.form.get('specification', '').strip(),
        chinese_name=request.form.get('chinese_name', '').strip(),
        unit_price=unit_price,
        unit_price_rmb=unit_price_rmb,
        notes=request.form.get('notes', '').strip(),
        image=_save_upload(image_file) if image_file else '',
    )
    if not product.name:
        _remove_upload(product.image)
        return jsonify({'success': False, 'error': '产品名称不能为空。'}), 400
    if not product.chinese_name:
        _remove_upload(product.image)
        return jsonify({'success': False, 'error': '中文名称不能为空。'}), 400

    try:
        db.session.add(product)
        db.session.flush()
        _audit('create', 'product', product.id, f'快速新增产品：{product.name}',
               after=_snapshot(product, [
                   'name', 'chinese_name', 'product_code', 'specification',
                   'unit_price', 'unit_price_rmb', 'notes', 'image', 'active',
               ]))
        db.session.commit()
    except Exception:
        db.session.rollback()
        _remove_upload(product.image)
        raise

    return jsonify({
        'success': True,
        'product': product.to_dict(),
    })


@app.route('/api/products/search')
@login_required
def api_product_search():
    q = request.args.get('q', '').strip()
    picker_mode = request.args.get('picker') == '1'

    def serialize(product):
        code = product.product_code or ''
        item = {
            'id': product.id,
            'name': product.name,
            'chinese_name': product.chinese_name or '',
            'code': code,
            'product_code': code,
            'spec': product.specification or '',
            'price': product.unit_price or 0,
            'unit_weight_kg': product.unit_weight_kg,
            'price_usd': product.unit_price or 0,
            'price_rmb': product.unit_price_rmb or 0,
            'img': product.image or '',
        }
        if picker_mode:
            item['detail_url'] = url_for('product_detail', id=product.id)
        return item

    query = Product.query.filter(Product.active.is_(True))
    ordering = ([Product.created_at.desc(), Product.id.desc()] if picker_mode
                else [Product.name.asc(), Product.id.asc()])
    if q:
        query, relevance = _search_product_keywords(query, q)
        ordering.insert(0, relevance)
    elif not picker_mode:
        return jsonify([])

    if picker_mode:
        try:
            page = max(1, int(request.args.get('page', 1)))
        except (TypeError, ValueError):
            page = 1
        try:
            per_page = int(request.args.get('per_page', 40))
        except (TypeError, ValueError):
            per_page = 40
        per_page = min(60, max(12, per_page))
        total = query.count()
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        products = query.order_by(*ordering).offset(
            (page - 1) * per_page
        ).limit(per_page).all()
        return jsonify({
            'items': [serialize(product) for product in products],
            'page': page,
            'pages': pages,
            'per_page': per_page,
            'total': total,
        })

    products = query.order_by(*ordering).limit(50).all()
    return jsonify([serialize(product) for product in products])


@app.route('/api/products/<int:id>/update', methods=['POST'])
@login_required
def api_product_update(id):
    """Inline update product fields. Accepts JSON: {field: value}"""
    product = Product.query.get_or_404(id)
    data = request.get_json(silent=True) or {}
    allowed = {'name', 'product_code', 'specification', 'chinese_name', 'unit_price', 'unit_price_rmb', 'unit_weight_kg'}
    audit_fields = [
        'name', 'chinese_name', 'product_code', 'specification',
        'unit_price', 'unit_price_rmb', 'unit_weight_kg', 'notes', 'image', 'active',
    ]
    before = _snapshot(product, audit_fields)
    for field, value in data.items():
        if field not in allowed:
            continue
        if field == 'unit_weight_kg':
            try:
                raw = str(value).strip() if value is not None else ''
                value = _nonnegative_float(raw, '每件净重（kg）') if raw else None
            except ValueError as exc:
                return jsonify({'success': False, 'error': str(exc)}), 400
        elif field in ('unit_price', 'unit_price_rmb'):
            try:
                value = float(str(value).replace(',', ''))
            except (ValueError, TypeError):
                return jsonify({'success': False, 'error': '价格格式不正确。'}), 400
        else:
            value = str(value).strip()
            if field == 'name' and not value:
                return jsonify({'success': False, 'error': '名称不能为空。'}), 400
        setattr(product, field, value)
    after = _snapshot(product, audit_fields)
    if after != before:
        _audit(
            'update', 'product', product.id, f'快捷编辑产品：{product.name}',
            before=before, after=after,
        )
    db.session.commit()
    return jsonify({
        'success': True,
        'product': product.to_dict(),
    })


@app.route('/api/products/<int:id>/copy', methods=['POST'])
@login_required
def api_product_copy(id):
    """Duplicate a product with same info."""
    original = Product.query.get_or_404(id)
    # Generate unique name and code to avoid conflicts
    new_name = original.name + ' (Copy)'
    new_code = original.product_code + '_copy' if original.product_code else 'copy'
    new_image = _copy_product_image(original.image)
    new_product = Product(
        name=new_name,
        product_code=new_code,
        specification=original.specification,
        chinese_name=original.chinese_name,
        unit_price=original.unit_price,
        unit_price_rmb=original.unit_price_rmb,
        notes=original.notes,
        image=new_image,
        **{field: getattr(original, field) for field in PRODUCT_CUSTOMS_FIELDS},
    )
    try:
        db.session.add(new_product)
        db.session.flush()
        _audit('copy', 'product', new_product.id,
               f'复制产品：{original.name} → {new_product.name}',
               after=_snapshot(new_product, PRODUCT_AUDIT_FIELDS))
        db.session.commit()
    except Exception:
        db.session.rollback()
        _remove_upload(new_image)
        raise
    return jsonify({
        'success': True,
        'product': new_product.to_dict(),
    })


@app.route('/api/products/<int:id>/delete', methods=['POST'])
@login_required
def api_product_delete(id):
    """Disable referenced products; delete only products without PI history."""
    product = Product.query.get_or_404(id)
    action, reference_count, image_filename = _retire_or_delete_product(product)
    db.session.commit()
    if action == 'deleted':
        _remove_product_image_if_unused(image_filename)
        message = '产品未被业务引用，已删除。'
    else:
        message = f'产品已有 {reference_count} 条 PI 明细引用，已停用。'
    return jsonify({
        'success': True,
        'action': action,
        'reference_count': reference_count,
        'message': message,
    })


@app.route('/api/products/<int:id>/enable', methods=['POST'])
@admin_required
def api_product_enable(id):
    product = Product.query.get_or_404(id)
    before = _snapshot(product, ['name', 'product_code', 'active'])
    product.active = True
    _audit('enable', 'product', product.id, f'重新启用产品：{product.name}',
           before=before, after=_snapshot(product, ['name', 'product_code', 'active']))
    db.session.commit()
    return jsonify({'success': True, 'message': '产品已重新启用。'})


@app.route('/api/translate', methods=['POST'])
@login_required
def api_translate():
    """Translate a product name with a persistent cache and safe fallback."""
    text = request.form.get('text', '').strip()
    if not text:
        return jsonify({'success': False, 'error': '未提供文本。'}), 400
    if len(text) > 300:
        return jsonify({'success': False, 'error': '产品名称不能超过 300 个字符。'}), 400

    source_key = _translation_source_key(text)
    cached = TranslationCache.query.filter_by(source_key=source_key).first()
    if cached:
        return jsonify({'success': True, 'translated': cached.translated_text, 'cached': True})

    # Recheck after acquiring the lock so simultaneous identical clicks only
    # consume one upstream request within this application worker.
    with _TRANSLATION_UPSTREAM_LOCK:
        cached = TranslationCache.query.filter_by(source_key=source_key).first()
        if cached:
            return jsonify({'success': True, 'translated': cached.translated_text, 'cached': True})
        try:
            translated, provider = _translate_product_name(text)
        except TranslationUnavailable:
            return jsonify({
                'success': False,
                'error': '翻译服务暂时繁忙，请稍后重试，或手动填写中文名称。',
                'retryable': True,
            }), 503

        entry = TranslationCache(
            source_key=source_key,
            source_text=text,
            translated_text=translated,
            provider=provider,
        )
        db.session.add(entry)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            entry = TranslationCache.query.filter_by(source_key=source_key).first()
            if not entry:
                raise
            translated = entry.translated_text
        return jsonify({'success': True, 'translated': translated, 'cached': False})


@app.route('/uploads/<filename>')
@login_required
def uploaded_file(filename):
    safe_name = secure_filename(filename)
    if not safe_name:
        abort(404)
    product_image = Product.query.filter_by(image=safe_name).first()
    customer_images = Customer.query.filter_by(image=safe_name).all()
    if not product_image and not any(can_access_customer(c) for c in customer_images) and not _can_access_pi_item_image(safe_name):
        abort(404)
    filepath = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if not os.path.isfile(filepath):
        abort(404)
    return send_file(filepath)


@app.route('/uploads/thumb/<filename>')
@login_required
def uploaded_product_thumbnail(filename):
    """Serve a small product-list image while retaining the original for documents."""
    safe_name = secure_filename(filename)
    product_image = Product.query.filter_by(image=safe_name).first() if safe_name else None
    if not safe_name or not (product_image or _can_access_pi_item_image(safe_name)):
        abort(404)
    if not product_image:
        g.private_pi_image = True
    source_path = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if not os.path.isfile(source_path):
        abort(404)
    return send_file(
        _ensure_product_thumbnail(safe_name, source_path),
        conditional=True,
        max_age=604800,
    )


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Salespersons
# ═══════════════════════════════════════════════════════════════════════

@app.route('/salespersons')
@admin_required
def salesperson_list():
    salespersons = Salesperson.query.order_by(Salesperson.name).all()
    # Compute customer counts per salesperson
    sp_stats = {}
    for sp in salespersons:
        total_cust = Customer.query.filter_by(salesperson=sp.name).filter(Customer.deleted_at.is_(None)).count()
        paid_cust = db.session.query(func.count(func.distinct(PI.customer_id))).filter(
            PI.salesperson == sp.name,
            PI.paid == True,
            PI.deleted_at.is_(None)
        ).scalar() or 0
        sp_stats[sp.name] = {'total_customers': total_cust, 'paid_customers': paid_cust}
    return render_template('salesperson_list.html', salespersons=salespersons, sp_stats=sp_stats)


@app.route('/salespersons/add', methods=['GET', 'POST'])
@admin_required
def salesperson_add():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        if not name:
            flash('业务员姓名不能为空。', 'danger')
            return render_template('salesperson_form.html', sp=None, editing=False)
        if Salesperson.query.filter_by(name=name).first():
            flash('业务员姓名已存在。', 'danger')
            return render_template('salesperson_form.html', sp=None, editing=False)
        sp = Salesperson(
            name=name,
            phone=request.form.get('phone', '').strip(),
            email=request.form.get('email', '').strip(),
            dingtalk_user_id=request.form.get('dingtalk_user_id', '').strip(),
            notes=request.form.get('notes', '').strip(),
        )
        db.session.add(sp)
        db.session.commit()
        flash('业务员添加成功。', 'success')
        return redirect(url_for('salesperson_list'))
    return render_template('salesperson_form.html', sp=None, editing=False)


@app.route('/salespersons/<int:id>/edit', methods=['GET', 'POST'])
@admin_required
def salesperson_edit(id):
    sp = Salesperson.query.get_or_404(id)
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        if not name:
            flash('业务员姓名不能为空。', 'danger')
            return render_template('salesperson_form.html', sp=sp, editing=True)
        existing = Salesperson.query.filter_by(name=name).first()
        if existing and existing.id != sp.id:
            flash('业务员姓名已存在。', 'danger')
            return render_template('salesperson_form.html', sp=sp, editing=True)
        sp.name = name
        sp.phone = request.form.get('phone', '').strip()
        sp.email = request.form.get('email', '').strip()
        sp.dingtalk_user_id = request.form.get('dingtalk_user_id', '').strip()
        sp.notes = request.form.get('notes', '').strip()
        db.session.commit()
        flash('业务员更新成功。', 'success')
        return redirect(url_for('salesperson_list'))
    return render_template('salesperson_form.html', sp=sp, editing=True)


@app.route('/salespersons/<int:id>/delete', methods=['POST'])
@admin_required
def salesperson_delete(id):
    sp = Salesperson.query.get_or_404(id)
    db.session.delete(sp)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash('该业务员仍有关联记录，请保留业务员档案。', 'warning')
        return redirect(url_for('salesperson_list'))
    flash('业务员删除成功。', 'success')
    return redirect(url_for('salesperson_list'))


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Users (仅管理员可操作)
# ═══════════════════════════════════════════════════════════════════════

@app.route('/users')
@admin_required
def user_list():
    if not is_admin():
        flash('无权执行此操作。', 'danger')
        return redirect(url_for('index'))
    users = User.query.order_by(User.created_at.desc()).all()
    return render_template('user_list.html', users=users)


@app.route('/users/add', methods=['GET', 'POST'])
@admin_required
def user_add():
    if not is_admin():
        flash('无权执行此操作。', 'danger')
        return redirect(url_for('index'))
    if request.method == 'POST':
        account = request.form.get('account', '').strip()
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        role = request.form.get('role', 'salesperson').strip()
        salesperson_name = request.form.get('salesperson_name', '').strip()
        if not _valid_account(account) or not username or not password:
            flash('账号、用户名和密码不能为空，账号最多 64 个字符。', 'danger')
            return render_template('user_form.html', u=None, editing=False)
        if len(password) < 10:
            flash('临时密码至少需要 10 个字符。', 'danger')
            return render_template('user_form.html', u=None, editing=False)
        if _find_user_by_account(account):
            flash('账号已存在。', 'danger')
            return render_template('user_form.html', u=None, editing=False)
        if User.query.filter_by(username=username).first():
            flash('用户名已存在。', 'danger')
            return render_template('user_form.html', u=None, editing=False)
        db.session.add(User(
            account=account,
            username=username,
            password_hash=generate_password_hash(password),
            role=role,
            salesperson_name=salesperson_name if role == 'salesperson' else '',
            must_change_password=True,
        ))
        db.session.commit()
        flash('用户已创建。', 'success')
        return redirect(url_for('user_list'))
    return render_template('user_form.html', u=None, editing=False)


@app.route('/users/<int:id>/edit', methods=['GET', 'POST'])
@admin_required
def user_edit(id):
    if not is_admin():
        flash('无权执行此操作。', 'danger')
        return redirect(url_for('index'))
    user = User.query.get_or_404(id)
    pw_hint = '留空则保持当前密码'
    if request.method == 'POST':
        account = request.form.get('account', '').strip()
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        role = request.form.get('role', 'salesperson').strip()
        salesperson_name = request.form.get('salesperson_name', '').strip()
        if not _valid_account(account) or not username:
            flash('账号和用户名不能为空，账号最多 64 个字符。', 'danger')
            return render_template('user_form.html', u=user, editing=True, pw_hint=pw_hint)
        existing_account = _find_user_by_account(account)
        if existing_account and existing_account.id != user.id:
            flash('账号已存在。', 'danger')
            return render_template('user_form.html', u=user, editing=True, pw_hint=pw_hint)
        existing = User.query.filter_by(username=username).first()
        if existing and existing.id != user.id:
            flash('用户名已存在。', 'danger')
            return render_template('user_form.html', u=user, editing=True, pw_hint=pw_hint)
        if password and len(password) < 10:
            flash('临时密码至少需要 10 个字符。', 'danger')
            return render_template('user_form.html', u=user, editing=True, pw_hint=pw_hint)
        user.account = account
        user.username = username
        if password:
            user.password_hash = generate_password_hash(password)
            user.must_change_password = True
        user.role = role
        user.salesperson_name = salesperson_name if role == 'salesperson' else ''
        user.auth_version += 1
        db.session.commit()
        flash('用户已更新。', 'success')
        return redirect(url_for('user_list'))
    return render_template('user_form.html', u=user, editing=True, pw_hint=pw_hint)


@app.route('/users/<int:id>/delete', methods=['POST'])
@admin_required
def user_delete(id):
    if not is_admin():
        flash('无权执行此操作。', 'danger')
        return redirect(url_for('index'))
    user = User.query.get_or_404(id)
    if (user.account or '').lower() == 'admin':
        flash('不能删除管理员账号。', 'danger')
        return redirect(url_for('user_list'))
    if db.session.get(PayrollProfile, id) or PayrollSlip.query.filter_by(user_id=id).first():
        flash('该用户有计薪档案或工资单，请使用「停用」保留工资记录。', 'warning')
        return redirect(url_for('user_list'))
    db.session.delete(user)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash('该用户仍有关联记录，请使用「停用」。', 'warning')
        return redirect(url_for('user_list'))
    flash('用户已删除。', 'success')
    return redirect(url_for('user_list'))


@app.route('/users/<int:id>/toggle-active', methods=['POST'])
@admin_required
def user_toggle_active(id):
    if not is_admin():
        flash('无权执行此操作。', 'danger')
        return redirect(url_for('index'))
    user = User.query.get_or_404(id)
    if (user.account or '').lower() == 'admin':
        flash('不能停用管理员账号。', 'danger')
        return redirect(url_for('user_list'))
    user.active = not user.active
    user.auth_version += 1
    db.session.commit()
    status = '启用' if user.active else '停用'
    flash(f'用户“{user.username}”已{status}。', 'success')
    return redirect(url_for('user_list'))


@app.route('/users/<int:id>/reset-password', methods=['POST'])
@admin_required
def user_reset_password(id):
    if not is_admin():
        flash('无权执行此操作。', 'danger')
        return redirect(url_for('index'))
    user = User.query.get_or_404(id)
    new_pw = request.form.get('new_password', '').strip()
    if not new_pw or len(new_pw) < 10:
        flash('密码至少需要 10 个字符。', 'danger')
        return redirect(url_for('user_list'))
    user.password_hash = generate_password_hash(new_pw)
    user.must_change_password = True
    user.auth_version += 1
    db.session.commit()
    flash(f'用户“{user.username}”的密码已重置。', 'success')
    return redirect(url_for('user_list'))


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Field management / Accounts (仅管理员可操作)
# ═══════════════════════════════════════════════════════════════════════


def _field_options(field_key):
    if field_key not in MANAGED_FIELD_LABELS:
        return []
    return FieldOption.query.filter_by(field_key=field_key).order_by(
        FieldOption.sort_order, FieldOption.id
    ).all()


def _managed_field_value(field_key, raw_value, existing_value=''):
    """Accept only a configured choice, while preserving a legacy PI value."""
    value = (raw_value or '').strip()
    existing = (existing_value or '').strip()
    if not value:
        return ''
    if existing and value == existing:
        return value
    if field_key not in MANAGED_FIELD_LABELS:
        raise ValueError('不支持该字段。')
    if not FieldOption.query.filter_by(field_key=field_key, value=value).first():
        raise ValueError(f'请选择字段选项中已有的{MANAGED_FIELD_LABELS[field_key]}。')
    return value


def _selectable_or_manual_field(field_key, raw_value):
    """Store a configured choice or a one-off value entered for this PI."""
    if field_key not in {'price_terms', 'delivery_time'}:
        raise ValueError('不支持该字段。')
    value = (raw_value or '').strip()
    if len(value) > 200:
        raise ValueError(f'{MANAGED_FIELD_LABELS[field_key]}不能超过 200 个字符。')
    return value


def _managed_field_english(field_key, raw_value, existing_value='', existing_english=''):
    """Resolve and snapshot the English label for a managed PI field."""
    value = _managed_field_value(field_key, raw_value, existing_value)
    if not value:
        return ''
    existing = (existing_value or '').strip()
    existing_en = (existing_english or '').strip()
    if existing and value == existing and existing_en:
        return existing_en
    option = FieldOption.query.filter_by(field_key=field_key, value=value).first()
    return ((option.english_value if option else '') or value).strip()


def _require_customer_adjustment_type(amount, value):
    """A non-zero customer charge/discount must have an outward label."""
    if abs(float(amount or 0)) > 0.000001 and not (value or '').strip():
        raise ValueError('填写客户费用/折扣金额后，必须选择对应类型。')


def _customer_adjustment_amount(raw_amount, operation=''):
    """Build a signed adjustment from a positive amount and add/subtract choice."""
    amount = _signed_float(raw_amount, '客户费用/折扣')
    operation = (operation or '').strip().lower()
    if not operation:
        return amount
    if operation not in {'add', 'subtract'}:
        raise ValueError('请选择费用的加减方式。')
    amount = abs(amount)
    return -amount if operation == 'subtract' else amount


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Customer type management (administrator only)
# ═══════════════════════════════════════════════════════════════════════

def _customer_type_name_from_form(customer_type=None):
    name = request.form.get('name', '').strip()
    if not name:
        raise ValueError('客户类型名称不能为空。')
    if len(name) > 100:
        raise ValueError('客户类型名称不能超过 100 个字符。')
    duplicate_query = CustomerType.query.filter(
        func.lower(CustomerType.name) == name.lower()
    )
    if customer_type:
        duplicate_query = duplicate_query.filter(CustomerType.id != customer_type.id)
    if duplicate_query.first():
        raise ValueError('该客户类型已存在。')
    return name


def _customer_type_days_from_form():
    raw_days = request.form.get('default_follow_up_days', '').strip()
    if not raw_days:
        return None
    try:
        days = int(raw_days)
    except ValueError:
        raise ValueError('默认跟进天数必须是整数，或留空不自动建议日期。')
    if days < 1 or days > 365:
        raise ValueError('默认跟进天数必须在 1 到 365 天之间。')
    return days


def _customer_type_sort_order_from_form(fallback):
    raw_order = request.form.get('sort_order', '').strip()
    if not raw_order:
        return fallback
    try:
        sort_order = int(raw_order)
    except ValueError:
        raise ValueError('排序必须是整数。')
    if sort_order < 0 or sort_order > 999999:
        raise ValueError('排序必须在 0 到 999999 之间。')
    return sort_order


@app.route('/customer-types')
@admin_required
def customer_type_list():
    return redirect(url_for('field_management', _anchor='customer-types'))


@app.route('/customer-types/add', methods=['POST'])
@admin_required
def customer_type_add():
    try:
        name = _customer_type_name_from_form()
        default_follow_up_days = _customer_type_days_from_form()
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('field_management', _anchor='customer-types'))
    max_order = db.session.query(func.max(CustomerType.sort_order)).scalar() or 0
    customer_type = CustomerType(
        name=name,
        sort_order=max_order + 10,
        active=True,
        default_follow_up_days=default_follow_up_days,
    )
    db.session.add(customer_type)
    db.session.flush()
    _audit(
        'create', 'customer_type', customer_type.id,
        f'新增客户类型：{customer_type.name}',
        after=_snapshot(customer_type, ['name', 'code', 'sort_order', 'active', 'default_follow_up_days']),
    )
    db.session.commit()
    flash('客户类型已新增。', 'success')
    return redirect(url_for('field_management', _anchor='customer-types'))


@app.route('/customer-types/<int:id>/edit', methods=['POST'])
@admin_required
def customer_type_edit(id):
    customer_type = CustomerType.query.get_or_404(id)
    try:
        name = _customer_type_name_from_form(customer_type)
        default_follow_up_days = _customer_type_days_from_form()
        if customer_type.code == 'invalid':
            default_follow_up_days = None
        sort_order = _customer_type_sort_order_from_form(customer_type.sort_order)
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('field_management', _anchor='customer-types'))
    before = _snapshot(customer_type, ['name', 'code', 'sort_order', 'active', 'default_follow_up_days'])
    customer_type.name = name
    customer_type.default_follow_up_days = default_follow_up_days
    customer_type.sort_order = sort_order
    _audit(
        'update', 'customer_type', customer_type.id,
        f'修改客户类型：{customer_type.name}', before=before,
        after=_snapshot(customer_type, ['name', 'code', 'sort_order', 'active', 'default_follow_up_days']),
    )
    db.session.commit()
    flash('客户类型已更新。', 'success')
    return redirect(url_for('field_management', _anchor='customer-types'))


@app.route('/customer-types/<int:id>/toggle', methods=['POST'])
@admin_required
def customer_type_toggle(id):
    customer_type = CustomerType.query.get_or_404(id)
    if customer_type.active and CustomerType.query.filter_by(active=True).count() <= 1:
        flash('至少需要保留一个启用中的客户类型。', 'danger')
        return redirect(url_for('field_management', _anchor='customer-types'))
    before = _snapshot(customer_type, ['name', 'code', 'sort_order', 'active', 'default_follow_up_days'])
    customer_type.active = not customer_type.active
    action = '启用' if customer_type.active else '停用'
    _audit(
        'update', 'customer_type', customer_type.id,
        f'{action}客户类型：{customer_type.name}', before=before,
        after=_snapshot(customer_type, ['name', 'code', 'sort_order', 'active', 'default_follow_up_days']),
    )
    db.session.commit()
    flash(f'客户类型已{action}。', 'success')
    return redirect(url_for('field_management', _anchor='customer-types'))


@app.route('/accounts')
@login_required
def account_list():
    return render_template(
        'account_list.html',
        accounts=Account.query.order_by(Account.name).all(),
        legacy_field_anchors=['customer-types', *MANAGED_FIELD_LABELS],
    )


@app.route('/field-management')
@admin_required
def field_management():
    return render_template(
        'field_management.html',
        source_options=_field_options('customer_source'),
        customer_types=_customer_types_query().all(),
        customer_counts=dict(
            db.session.query(Customer.customer_type_id, func.count(Customer.id))
            .filter(Customer.deleted_at.is_(None))
            .group_by(Customer.customer_type_id).all()
        ),
        shipping_note_options=_field_options('shipping_note'),
        expense_category_options=_field_options('expense_category'),
        price_terms_options=_field_options('price_terms'),
        delivery_time_options=_field_options('delivery_time'),
    )


@app.route('/field-options/add', methods=['POST'])
@admin_required
def field_option_add():
    field_key = request.form.get('field_key', '').strip()
    value = request.form.get('value', '').strip()
    english_value = request.form.get('english_value', '').strip()
    if field_key not in MANAGED_FIELD_LABELS:
        abort(400)
    if field_key == 'customer_source' and value == '未填写':
        flash('未填写为系统保留名称。', 'warning')
        return redirect(url_for('field_management', _anchor='customer_source'))
    if not value:
        flash('选项内容不能为空。', 'danger')
        return redirect(url_for('field_management', _anchor=field_key))
    if len(value) > 200:
        flash('选项内容不能超过 200 个字符。', 'danger')
        return redirect(url_for('field_management', _anchor=field_key))
    if field_key in MANAGED_FIELDS_WITH_ENGLISH and not english_value:
        flash('对外 PI 使用的英文名称不能为空。', 'danger')
        return redirect(url_for('field_management', _anchor=field_key))
    if len(english_value) > 200:
        flash('英文名称不能超过 200 个字符。', 'danger')
        return redirect(url_for('field_management', _anchor=field_key))
    if FieldOption.query.filter_by(field_key=field_key, value=value).first():
        flash('该选项已经存在。', 'warning')
        return redirect(url_for('field_management', _anchor=field_key))
    max_order = db.session.query(func.max(FieldOption.sort_order)).filter_by(field_key=field_key).scalar() or 0
    option = FieldOption(
        field_key=field_key, value=value, english_value=english_value,
        sort_order=max_order + 10,
    )
    db.session.add(option)
    db.session.flush()
    _audit('create', 'field_option', option.id,
           f'新增{MANAGED_FIELD_LABELS[field_key]}选项：{value}',
           after=_snapshot(option, ['field_key', 'value', 'english_value', 'sort_order']))
    db.session.commit()
    flash('字段选项已添加。', 'success')
    return redirect(url_for('field_management', _anchor=field_key))


@app.route('/field-options/<int:id>/edit', methods=['POST'])
@admin_required
def field_option_edit(id):
    option = FieldOption.query.get_or_404(id)
    if option.field_key not in MANAGED_FIELD_LABELS:
        abort(400)
    value = request.form.get('value', '').strip()
    english_value = request.form.get('english_value', '').strip()
    if option.field_key == 'customer_source' and value == '未填写':
        flash('未填写为系统保留名称。', 'warning')
        return redirect(url_for('field_management', _anchor='customer_source'))
    if not value:
        flash('选项内容不能为空。', 'danger')
        return redirect(url_for('field_management', _anchor=option.field_key))
    if len(value) > 200:
        flash('选项内容不能超过 200 个字符。', 'danger')
        return redirect(url_for('field_management', _anchor=option.field_key))
    if option.field_key in MANAGED_FIELDS_WITH_ENGLISH and not english_value:
        flash('对外 PI 使用的英文名称不能为空。', 'danger')
        return redirect(url_for('field_management', _anchor=option.field_key))
    if len(english_value) > 200:
        flash('英文名称不能超过 200 个字符。', 'danger')
        return redirect(url_for('field_management', _anchor=option.field_key))
    duplicate = FieldOption.query.filter(
        FieldOption.field_key == option.field_key,
        FieldOption.value == value,
        FieldOption.id != option.id,
    ).first()
    if duplicate:
        flash('该选项已经存在。', 'warning')
        return redirect(url_for('field_management', _anchor=option.field_key))
    before = _snapshot(option, ['field_key', 'value', 'english_value', 'sort_order'])
    option.value = value
    option.english_value = english_value
    _audit('update', 'field_option', option.id,
           f'修改{MANAGED_FIELD_LABELS[option.field_key]}选项：{value}',
           before=before, after=_snapshot(option, ['field_key', 'value', 'english_value', 'sort_order']))
    db.session.commit()
    flash('客户来源已更新。' if option.field_key == 'customer_source' else '字段选项已更新；历史 PI 内容不会改变。', 'success')
    return redirect(url_for('field_management', _anchor=option.field_key))


@app.route('/field-options/<int:id>/delete', methods=['POST'])
@admin_required
def field_option_delete(id):
    option = FieldOption.query.get_or_404(id)
    field_key = option.field_key
    if field_key not in MANAGED_FIELD_LABELS:
        abort(400)
    if field_key == 'customer_source' and Customer.query.filter_by(source_id=id).first():
        flash('该来源已有客户使用，请先调整客户来源。', 'warning')
        return redirect(url_for('field_management', _anchor=field_key))
    before = _snapshot(option, ['field_key', 'value', 'english_value', 'sort_order'])
    _audit('delete', 'field_option', option.id,
           f'删除{MANAGED_FIELD_LABELS[field_key]}选项：{option.value}', before=before)
    db.session.delete(option)
    db.session.commit()
    flash('客户来源已删除。' if field_key == 'customer_source' else '字段选项已删除；历史 PI 内容不受影响。', 'success')
    return redirect(url_for('field_management', _anchor=field_key))

@app.route('/accounts/add', methods=['GET', 'POST'])
@login_required
def account_add():
    if request.method == 'POST':
        if not _require_current_password():
            return render_template('account_form.html', a=None, editing=False), 403
        try:
            brands = _account_brands_from_form(request.form)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return render_template('account_form.html', a=None, editing=False), 400
        currency = request.form.get('currency', 'USD').strip().upper()
        if not currency_allowed(currency):
            flash('请选择已启用的币种；可在币种管理中新增。', 'danger')
            return render_template('account_form.html', a=None, editing=False), 400
        account = Account(
            name=request.form.get('name','').strip(),
            company_name=request.form.get('company_name','').strip(),
            country_region=request.form.get('country_region','').strip(),
            beneficiary_address=request.form.get('beneficiary_address','').strip(),
            bank_name=request.form.get('bank_name','').strip(),
            bank_address=request.form.get('bank_address','').strip(),
            account_no=request.form.get('account_no','').strip(),
            swift_code=request.form.get('swift_code','').strip(),
            bank_code=request.form.get('bank_code','').strip(),
            branch_code=request.form.get('branch_code','').strip(),
            brand=brands,
            currency=currency,
            notes=request.form.get('notes','').strip(),
        )
        db.session.add(account)
        db.session.flush()
        _audit('create', 'account', account.id, f'新增收款账户：{account.name}',
               after=_snapshot(account, ['name', 'company_name', 'country_region',
                                           'beneficiary_address', 'bank_name', 'bank_address',
                                           'account_no', 'swift_code', 'bank_code', 'branch_code',
                                           'brand', 'currency']))
        db.session.commit()
        flash('收款账户已添加。', 'success')
        return redirect(url_for('account_list'))
    return render_template('account_form.html', a=None, editing=False)

@app.route('/accounts/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def account_edit(id):
    a = Account.query.get_or_404(id)
    if request.method == 'POST':
        if not _require_current_password():
            return render_template('account_form.html', a=a, editing=True), 403
        try:
            brands = _account_brands_from_form(request.form)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return render_template('account_form.html', a=a, editing=True), 400
        currency = request.form.get('currency', 'USD').strip().upper()
        if not currency_allowed(currency, a.currency):
            flash('请选择已启用的币种；可在币种管理中新增。', 'danger')
            return render_template('account_form.html', a=a, editing=True), 400
        account_fields = ['name', 'company_name', 'country_region', 'beneficiary_address',
                          'bank_name', 'bank_address', 'account_no', 'swift_code',
                          'bank_code', 'branch_code', 'brand', 'currency', 'notes']
        before = _snapshot(a, account_fields)
        a.name = request.form.get('name','').strip()
        a.company_name = request.form.get('company_name','').strip()
        a.country_region = request.form.get('country_region','').strip()
        a.beneficiary_address = request.form.get('beneficiary_address','').strip()
        a.bank_name = request.form.get('bank_name','').strip()
        a.bank_address = request.form.get('bank_address','').strip()
        a.account_no = request.form.get('account_no','').strip()
        a.swift_code = request.form.get('swift_code','').strip()
        a.bank_code = request.form.get('bank_code','').strip()
        a.branch_code = request.form.get('branch_code','').strip()
        a.brand = brands
        a.currency = currency
        a.notes = request.form.get('notes','').strip()
        _audit('update', 'account', a.id, f'修改收款账户：{a.name}', before=before,
               after=_snapshot(a, account_fields))
        db.session.commit()
        flash('收款账户已更新。', 'success')
        return redirect(url_for('account_list'))
    return render_template('account_form.html', a=a, editing=True)

@app.route('/accounts/<int:id>/delete', methods=['POST'])
@admin_required
def account_delete(id):
    if not is_admin(): return redirect(url_for('index'))
    if not _require_current_password():
        return redirect(url_for('account_list'))
    account = Account.query.get_or_404(id)
    if request.form.get('confirm_value', '').strip() != account.name:
        flash('输入内容与账户名称不一致，未执行删除。', 'danger')
        return redirect(url_for('account_list'))
    before = _snapshot(account, ['name', 'company_name', 'country_region',
                                 'beneficiary_address', 'bank_name', 'bank_address',
                                 'account_no', 'swift_code', 'bank_code', 'branch_code',
                                 'brand', 'currency'])
    _audit('delete', 'account', account.id, f'删除收款账户：{account.name}', before=before)
    db.session.delete(account)
    db.session.commit()
    flash('收款账户已删除。', 'success')
    return redirect(url_for('account_list'))


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Audit log and recycle bin (仅管理员可操作)
# ═══════════════════════════════════════════════════════════════════════

@app.route('/audit-logs')
@admin_required
def audit_logs():
    entity_type = request.args.get('entity_type', '').strip()
    action = request.args.get('action', '').strip()
    query = AuditLog.query
    if entity_type:
        query = query.filter(AuditLog.entity_type == entity_type)
    if action:
        query = query.filter(AuditLog.action == action)
    page = max(request.args.get('page', 1, type=int), 1)
    per_page = 100
    total = query.count()
    logs = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).offset((page - 1) * per_page).limit(per_page).all()
    return render_template('audit_logs.html', logs=logs, total=total, page=page,
                           total_pages=max(1, (total + per_page - 1) // per_page),
                           entity_type=entity_type, action=action)


@app.route('/recycle-bin')
@admin_required
def recycle_bin():
    customers = Customer.query.filter(Customer.deleted_at.isnot(None)).order_by(Customer.deleted_at.desc()).all()
    pis = PI.query.options(joinedload(PI.customer)).filter(PI.deleted_at.isnot(None)).order_by(PI.deleted_at.desc()).all()
    payments = Payment.query.options(joinedload(Payment.pi)).filter(Payment.deleted_at.isnot(None)).order_by(Payment.deleted_at.desc()).all()
    return render_template('recycle_bin.html', customers=customers, pis=pis, payments=payments)


@app.route('/recycle-bin/customer/<int:id>/restore', methods=['POST'])
@admin_required
def restore_customer(id):
    customer = Customer.query.get_or_404(id)
    if customer.deleted_at is None:
        flash('该客户已经是正常状态。', 'info')
        return redirect(url_for('recycle_bin'))
    before = _snapshot(customer, ['name', 'salesperson', 'deleted_at'])
    deleted_marker = customer.deleted_at
    customer.deleted_at = None
    customer.version = (customer.version or 1) + 1
    # Only restore PIs deleted by the same customer-delete operation. A PI that
    # had already been deleted independently must remain in the recycle bin.
    restored_pis = PI.query.filter_by(customer_id=customer.id).filter(PI.deleted_at == deleted_marker).all()
    for pi in restored_pis:
        pi.deleted_at = None
        pi.version = (pi.version or 1) + 1
    _recalculate_customer_deal(customer)
    _audit('restore', 'customer', customer.id, f'恢复客户 {customer.name} 及 {len(restored_pis)} 份 PI', before=before,
           after=_snapshot(customer, ['name', 'salesperson', 'deleted_at']))
    db.session.commit()
    flash('客户及关联 PI 已恢复。', 'success')
    return redirect(url_for('recycle_bin'))


@app.route('/recycle-bin/pi/<int:id>/restore', methods=['POST'])
@admin_required
def restore_pi(id):
    pi = PI.query.get_or_404(id)
    if pi.deleted_at is None:
        flash('该 PI 已经是正常状态。', 'info')
        return redirect(url_for('recycle_bin'))
    customer = Customer.query.get(pi.customer_id)
    if not customer or customer.deleted_at is not None:
        flash('请先恢复客户，再恢复该 PI。', 'danger')
        return redirect(url_for('recycle_bin'))
    before = _snapshot(pi, ['pi_number', 'customer_id', 'salesperson', 'deleted_at'])
    pi.deleted_at = None
    pi.version = (pi.version or 1) + 1
    _recalculate_customer_deal(customer)
    _audit('restore', 'pi', pi.id, f'恢复 PI：{pi.pi_number}', before=before,
           after=_snapshot(pi, ['pi_number', 'customer_id', 'salesperson', 'deleted_at']))
    db.session.commit()
    flash('PI 已恢复。', 'success')
    return redirect(url_for('recycle_bin'))


@app.route('/recycle-bin/payment/<int:id>/restore', methods=['POST'])
@admin_required
def restore_payment(id):
    payment = Payment.query.get_or_404(id)
    if payment.deleted_at is None:
        flash('该回款已经是正常状态。', 'info')
        return redirect(url_for('recycle_bin'))
    pi = PI.query.get(payment.pi_id)
    if not pi or pi.deleted_at is not None:
        flash('请先恢复 PI，再恢复该回款。', 'danger')
        return redirect(url_for('recycle_bin'))
    duplicate = Payment.query.filter(Payment.id != payment.id, Payment.deleted_at.is_(None),
                                     Payment.order_no_normalized == payment.order_no_normalized).first()
    if duplicate:
        flash('无法恢复：已有正常回款使用相同流水号。', 'danger')
        return redirect(url_for('recycle_bin'))
    before = _snapshot(payment, ['pi_id', 'amount', 'fee', 'order_no', 'deleted_at'])
    payment.deleted_at = None
    _recalculate_pi_payments(pi)
    customer = Customer.query.get(pi.customer_id)
    if customer:
        _recalculate_customer_deal(customer)
    _audit('restore', 'payment', payment.id, f'恢复回款：{payment.order_no}', before=before,
           after=_snapshot(payment, ['pi_id', 'amount', 'fee', 'order_no', 'deleted_at']))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash('无法恢复：该回款与现有记录冲突。', 'danger')
        return redirect(url_for('recycle_bin'))
    flash('回款已恢复，相关金额已重新计算；采购、装箱、报关和发货记录均未修改。', 'success')
    return redirect(url_for('recycle_bin'))


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Suppliers
# ═══════════════════════════════════════════════════════════════════════

@app.route('/suppliers')
@admin_required
def supplier_list():
    if not is_admin(): return redirect(url_for('index'))
    suppliers = Supplier.query.order_by(Supplier.name).all()
    return render_template('supplier_list.html', suppliers=suppliers)

@app.route('/suppliers/<int:id>')
@admin_required
def supplier_detail(id):
    """Supplier detail page with procurement history and outstanding balance."""
    if not is_admin(): return redirect(url_for('index'))
    s = Supplier.query.get_or_404(id)
    # All procurement items for this supplier, with PI info
    procs = Procurement.query.options(
        db.joinedload(Procurement.pi),
        db.joinedload(Procurement.pi_item).joinedload(PIItem.product)
    ).filter_by(supplier_id=id).order_by(Procurement.created_at.desc()).all()

    # Calculate totals
    total_proc = sum(p.total for p in procs)
    # Group by PI
    pi_groups = {}
    for p in procs:
        pi_id = p.pi_id
        if pi_id not in pi_groups:
            pi_groups[pi_id] = {'pi': p.pi, 'proc_items': [], 'subtotal': 0}
        pi_groups[pi_id]['proc_items'].append(p)
        pi_groups[pi_id]['subtotal'] += p.total

    return render_template('supplier_detail.html', supplier=s, procs=procs,
                           total_proc=total_proc, pi_groups=pi_groups,
                           count=len(procs))


@app.route('/suppliers/<int:id>/statement')
@admin_required
def supplier_statement(id):
    """Generate and download supplier statement PDF."""
    if not is_admin(): return redirect(url_for('index'))
    s = Supplier.query.get_or_404(id)
    procs = Procurement.query.options(
        db.joinedload(Procurement.pi),
        db.joinedload(Procurement.pi_item).joinedload(PIItem.product)
    ).filter_by(supplier_id=id).order_by(Procurement.created_at.asc()).all()
    total_proc = sum(p.total for p in procs)

    pdf_dir = os.path.join(APP_ROOT, 'pdf')
    os.makedirs(pdf_dir, exist_ok=True)
    safe_name = secure_filename(s.name)
    filename = f'statement_{safe_name}_{datetime.utcnow().strftime("%Y%m%d_%H%M%S")}.pdf'
    filepath = os.path.join(pdf_dir, filename)

    generate_supplier_statement(s, procs, total_proc, filepath)

    return send_file(
        filepath, as_attachment=True,
        download_name=f'对账单_{s.name}_{datetime.utcnow().strftime("%Y%m%d")}.pdf',
        mimetype='application/pdf'
    )


def _supplier_name_error(name, exclude_id=None):
    if not name:
        return '供应商名称不能为空。'
    if len(name) > 200:
        return '供应商名称不能超过 200 个字符。'
    query = Supplier.query.filter(func.lower(func.trim(Supplier.name)) == name.lower())
    if exclude_id is not None:
        query = query.filter(Supplier.id != exclude_id)
    if query.first():
        return '该供应商名称已经存在。'
    return None


def _supplier_company_error(values):
    if len(values.get('company_name') or '') > 300:
        return '供应商公司名称不能超过300个字符。'
    if len(values.get('tax_number') or '') > 100:
        return '公司税号不能超过100个字符。'
    return None


@app.route('/suppliers/add', methods=['GET', 'POST'])
@admin_required
def supplier_add():
    if not is_admin(): return redirect(url_for('index'))
    if request.method == 'POST':
        s = Supplier(
            name=request.form.get('name','').strip(),
            company_name=request.form.get('company_name','').strip(),
            tax_number=request.form.get('tax_number','').strip(),
            contact_person=request.form.get('contact_person','').strip(),
            phone=request.form.get('phone','').strip(),
            email=request.form.get('email','').strip(),
            address=request.form.get('address','').strip(),
            notes=request.form.get('notes','').strip(),
        )
        error = _supplier_name_error(s.name) or _supplier_company_error(s.to_dict())
        if error:
            flash(error, 'danger')
            return render_template('supplier_form.html', s=s, editing=False)
        db.session.add(s)
        db.session.commit()
        flash('供应商已添加。', 'success')
        return redirect(url_for('supplier_list'))
    return render_template('supplier_form.html', s=None, editing=False)

@app.route('/suppliers/<int:id>/edit', methods=['GET', 'POST'])
@admin_required
def supplier_edit(id):
    if not is_admin(): return redirect(url_for('index'))
    s = Supplier.query.get_or_404(id)
    if request.method == 'POST':
        values = {field: request.form.get(field, '').strip() for field in
                  ('name', 'company_name', 'tax_number', 'contact_person', 'phone', 'email', 'address', 'notes')}
        error = _supplier_name_error(values['name'], exclude_id=s.id) or _supplier_company_error(values)
        if error:
            flash(error, 'danger')
            return render_template('supplier_form.html', s=SimpleNamespace(id=s.id, **values), editing=True)
        for field, value in values.items():
            setattr(s, field, value)
        db.session.commit()
        flash('供应商已更新。', 'success')
        return redirect(url_for('supplier_list'))
    return render_template('supplier_form.html', s=s, editing=True)

@app.route('/suppliers/<int:id>/delete', methods=['POST'])
@admin_required
def supplier_delete(id):
    if not is_admin(): return redirect(url_for('index'))
    db.session.delete(Supplier.query.get_or_404(id))
    db.session.commit()
    flash('供应商已删除。', 'success')
    return redirect(url_for('supplier_list'))

@app.route('/api/suppliers', methods=['GET', 'POST'])
@admin_required
def api_supplier_list():
    if not is_admin():
        return jsonify({'success': False, 'error': '仅管理员可操作'}), 403
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        name = str(data.get('name', '') or '').strip()
        error = _supplier_name_error(name)
        if error:
            existing = Supplier.query.filter(func.lower(func.trim(Supplier.name)) == name.lower()).first() if name else None
            payload = {'success': False, 'error': error}
            if existing:
                payload['supplier'] = existing.to_dict()
            return jsonify(payload), 409 if existing else 400
        company_values = {key: str(data.get(key, '') or '').strip()
                          for key in ('company_name', 'tax_number')}
        error = _supplier_company_error(company_values)
        if error:
            return jsonify(success=False, error=error), 400
        supplier = Supplier(
            name=name,
            **company_values,
            contact_person=str(data.get('contact_person', '') or '').strip()[:100],
            phone=str(data.get('phone', '') or '').strip()[:50],
            email=str(data.get('email', '') or '').strip()[:200],
            address=str(data.get('address', '') or '').strip(),
            notes=str(data.get('notes', '') or '').strip(),
        )
        db.session.add(supplier)
        db.session.flush()
        _audit(
            'create', 'supplier', supplier.id,
            f'在采购页面新增供应商 {supplier.name}',
            after=_snapshot(supplier, [
                'name', 'company_name', 'tax_number', 'contact_person', 'phone', 'email', 'address', 'notes',
            ]),
        )
        db.session.commit()
        return jsonify({'success': True, 'supplier': supplier.to_dict()}), 201
    suppliers = Supplier.query.order_by(Supplier.name).all()
    return jsonify([s.to_dict() for s in suppliers])


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — PI (Proforma Invoice)
# ═══════════════════════════════════════════════════════════════════════

def _owned_pi_draft(draft_id):
    draft = db.session.get(PIDraft, draft_id)
    if not draft or draft.owner_id != get_current_user().id:
        abort(404)
    return draft


def _draft_images(draft):
    return {row.get('imageSource') for row in json.loads(draft.payload).get('rows', []) if row.get('imageSource')}


def _pi_create_postback_data(form, draft=None):
    """Rebuild the Create PI browser state after a validation error."""
    field_names = {
        'customer_id', 'contact_id', 'salesperson', 'notes', 'account_id', 'currency',
        'company', 'eur_usd_rate', 'eur_rmb_rate', 'currency_usd_rate', 'currency_rmb_rate', 'fx_reference_date', 'fx_source', 'eur_usd_rate', 'eur_rmb_rate', 'currency_usd_rate', 'currency_rmb_rate', 'fx_reference_date', 'fx_source', 'exchange_rate', 'issue_date', 'payment_terms',
        'price_terms', 'delivery_time', 'bank_info', 'shipping_address',
        'shipping_cost', 'shipping_note', 'adjustment_operation', 'customer_adjustments_json',
    }
    fields = {key: value for key, value in form.items() if key in field_names}
    selected_items, _ = _submitted_pi_items(
        form, allowed_image_sources=_draft_images(draft) if draft else None
    )
    rows = []
    for item in selected_items:
        product = item['product']
        image_mode = item['image_mode']
        image_source = item['image_source']
        rows.append({
            'id': item['row_id'],
            'productId': product.id,
            'itemId': item['item_id'],
            'name': item['name_override'] if item['name_override'] is not None else product.name,
            'chinese_name': product.chinese_name or '',
            'code': item['code_override'] if item['code_override'] is not None else (product.product_code or ''),
            'spec': item['spec_override'] if item['spec_override'] is not None else (product.specification or ''),
            'originalName': product.name,
            'originalCode': product.product_code or '',
            'originalSpec': product.specification or '',
            'price': item['unit_price'],
            'priceRaw': form.get(f"unit_price_{item['row_id']}", item['unit_price']),
            'unitWeight': item['unit_weight_kg'],
            'qty': item['quantity'],
            'qtyRaw': form.get(f"qty_{item['row_id']}", item['quantity']),
            'img': image_source or (product.image if image_mode != 'clear' else '') or '',
            'originalImage': product.image or '',
            'imageSource': image_source,
            'imageMode': image_mode,
        })
    return {'fields': fields, 'rows': rows}


@app.route('/pi/drafts')
@login_required
def pi_drafts():
    drafts = PIDraft.query.filter_by(owner_id=get_current_user().id, converted_pi_id=None).order_by(PIDraft.updated_at.desc()).all()
    entries = [(draft, json.loads(draft.payload)) for draft in drafts]
    return render_template('pi_drafts.html', entries=entries, timedelta=timedelta)


@app.route('/pi/drafts/save', methods=['POST'])
@login_required
def pi_draft_save():
    draft_id = request.form.get('draft_id', type=int)
    draft = _owned_pi_draft(draft_id) if draft_id else None
    if draft and (draft.converted_pi_id or draft.version != request.form.get('draft_version', type=int)):
        return jsonify(error='草稿已更新或已生成正式 PI，请重新打开。'), 409
    try:
        rows = json.loads(request.form.get('draft_rows', '[]'))
        if not isinstance(rows, list) or len(rows) > 500:
            raise ValueError()
        allowed = _draft_images(draft) if draft else set()
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError()
            row_id = int(row['id'])
            if row_id in seen:
                raise ValueError()
            seen.add(row_id)
            product = db.session.get(Product, int(row['productId']))
            if not product:
                raise ValueError()
            source = row.get('imageSource', '')
            if source and source not in allowed:
                raise ValueError()
            mode = row.get('imageMode', 'keep')
            if mode not in {'keep', 'clear', 'catalog'}:
                raise ValueError()
            file = request.files.get('item_image_file_' + str(row_id))
            if file and file.filename:
                _validate_pi_item_image(file)
                source = _save_upload(file)
                if not source:
                    raise ValueError()
                mode = 'keep'
            if mode in {'clear', 'catalog'}:
                source = ''
            row['imageSource'] = source
            row['imageMode'] = mode
            row['img'] = source or (product.image if mode != 'clear' else '') or ''
            row['originalImage'] = product.image or ''
            row.pop('imageFile', None)
        fields = {key: value for key, value in request.form.items() if key in {
            'customer_id', 'contact_id', 'salesperson', 'notes', 'account_id', 'currency', 'company',
            'eur_usd_rate', 'eur_rmb_rate', 'currency_usd_rate', 'currency_rmb_rate', 'fx_reference_date', 'fx_source', 'exchange_rate', 'issue_date', 'payment_terms', 'price_terms', 'delivery_time',
            'bank_info', 'shipping_address', 'shipping_cost', 'shipping_note',
            'adjustment_operation', 'customer_adjustments_json'}}
        if fields.get('customer_id'):
            require_customer_access(Customer.query.get_or_404(int(fields['customer_id'])))
        if not is_admin():
            fields['salesperson'] = current_salesperson_name()
        payload = json.dumps({'fields': fields, 'rows': rows}, ensure_ascii=False)
        if len(payload) > 1000000:
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        abort(400, description='草稿内容无效，请检查产品和图片。')
    if draft:
        count = PIDraft.query.filter_by(id=draft.id, version=draft.version, converted_pi_id=None).update(
            {'payload': payload, 'version': draft.version + 1, 'updated_at': datetime.utcnow()}, synchronize_session=False)
        if count != 1:
            db.session.rollback()
            return jsonify(error='草稿已更新，请重新打开。'), 409
        db.session.expire(draft)
    else:
        draft = PIDraft(owner_id=get_current_user().id, payload=payload)
        db.session.add(draft)
    db.session.commit()
    return jsonify(id=draft.id, version=draft.version, message='草稿已保存')


@app.route('/pi/drafts/<int:id>/delete', methods=['POST'])
@login_required
def pi_draft_delete(id):
    draft = _owned_pi_draft(id)
    if draft.converted_pi_id:
        abort(409)
    db.session.delete(draft)
    db.session.commit()
    flash('草稿已删除。', 'success')
    return redirect(url_for('pi_drafts'))


def _pi_customer_choices():
    return filter_by_user(Customer.query, Customer).with_entities(
        Customer.id, Customer.name, Customer.contact_person, Customer.country,
        Customer.salesperson, Customer.address, Customer.notes,
    )


@app.get('/api/pi/customer-search')
@login_required
def pi_customer_search():
    """Page through the same customer labels available on the new PI form."""
    return _customer_search_results(_pi_customer_choices())


@app.get('/api/follow-ups/customers')
@login_required
def follow_up_customers():
    query = filter_by_user(Customer.query, Customer, 'salesperson').with_entities(
        Customer.id, Customer.name, Customer.country, Customer.contact_person)
    return _customer_search_results(query)


def _customer_search_results(query):
    term = request.args.get('q', '').strip()
    if term:
        contact = case((Customer.contact_person != '', ' - ' + Customer.contact_person), else_='')
        country = case((Customer.country != '', ' (' + Customer.country + ')'), else_='')
        label = Customer.name + contact + country
        # SQLite LIKE only folds ASCII. Preserve matching for international names.
        query = query.filter(func.instr(func.pi_casefold(label), term.casefold()) > 0)
    offset = request.args.get('offset', 0, type=int)
    if not 0 <= offset <= 2**31 - 1:
        abort(400)
    size = 30
    rows = query.order_by(Customer.name, Customer.id).offset(offset).limit(size + 1).all()
    return jsonify(items=[row._asdict() for row in rows[:size]], has_more=len(rows) > size)


def _pi_customer_context(customer_id):
    # A draft or a failed submission can reference a customer no longer visible.
    query = _pi_customer_choices()
    selected = query.filter(Customer.id == customer_id).first() if customer_id else None
    return dict(selected_customer=selected, source_options=_field_options('customer_source'),
                has_customers=bool(selected or query.with_entities(Customer.id).first()))


@app.route('/pi/create', methods=['GET', 'POST'])
@login_required
def pi_create():
    return_to = _order_list_return('pi_list')
    admin_flag = is_admin()
    draft_id = request.values.get('draft_id', type=int)
    draft = _owned_pi_draft(draft_id) if draft_id else None
    if draft and draft.converted_pi_id:
        return redirect(url_for('pi_detail', id=draft.converted_pi_id, return_to=return_to))

    def render_postback(message):
        """Show a validation error without discarding the submitted PI form."""
        flash(message, 'danger')
        selected_customer_id = request.form.get('customer_id', type=int)
        issue_date_value = request.form.get('issue_date', '').strip()
        try:
            datetime.strptime(issue_date_value, '%Y-%m-%d')
        except ValueError:
            issue_date_value = date.today().strftime('%Y-%m-%d')
        return render_template(
            'create_pi.html', return_to=return_to, pi=None,
            today=issue_date_value,
            **_pi_customer_context(selected_customer_id),
            draft_data=_pi_create_postback_data(request.form, draft),
            draft_id=draft.id if draft else '',
            draft_version=draft.version if draft else '',
            preselected_salesperson=request.form.get('salesperson', '').strip(),
            is_admin=admin_flag,
        )

    if request.method == 'POST':
        customer_id = request.form.get('customer_id', type=int)
        salesperson = request.form.get('salesperson', '').strip()
        payment_terms = request.form.get('payment_terms', '').strip()
        try:
            price_terms = _selectable_or_manual_field(
                'price_terms', request.form.get('price_terms', '')
            )
            delivery_time = _selectable_or_manual_field(
                'delivery_time', request.form.get('delivery_time', '')
            )
        except ValueError as exc:
            return render_postback(str(exc))
        if not price_terms:
            return render_postback('请填写贸易条款。')
        bank_info = request.form.get('bank_info', '').strip()
        notes = request.form.get('notes', '').strip()
        if not notes:
            return render_postback('请填写 PI 备注。')
        issue_date_str = request.form.get('issue_date', '').strip()
        currency = request.form.get('currency', '').strip().upper()
        if not currency_allowed(currency):
            abort(400, description='请选择币种后生成 PI。')
        try:
            eur_snapshot = _eur_snapshot(request.form, currency, locals().get('pi'))
        except (ValueError, TypeError) as exc:
            return render_postback(str(exc))
        try:
            business_exchange_rate = _nonnegative_float(
                request.form.get('exchange_rate', str(_get_exchange_rate())),
                '本单业务汇率',
            )
        except ValueError as exc:
            return render_postback(str(exc))
        if business_exchange_rate <= 0:
            return render_postback('本单业务汇率必须大于 0。')
        company = request.form.get('company', 'klista').strip()
        account_id = request.form.get('account_id', type=int)
        selected_account = db.session.get(Account, account_id) if account_id else None
        if not selected_account:
            abort(400, description='请选择有效的收款账户后生成 PI。')
        if not is_admin() and selected_account:
            currency = selected_account.currency or 'USD'
            company = company if company in selected_account.brands else selected_account.primary_brand
        try:
            eur_snapshot = _eur_snapshot(request.form, currency)
        except (ValueError, TypeError) as exc:
            return render_postback(str(exc))
        if selected_account.currency != currency:
            return render_postback('收款账户币种必须与 PI 一致。')
        if company not in {'klista', 'qisuo'}:
            abort(400)

        if not customer_id:
            return render_postback('请选择客户。')

        customer = Customer.query.get_or_404(customer_id)
        require_customer_access(customer)
        try:
            contact_snapshot = _pi_contact_selection(customer)
        except ValueError as exc:
            return render_postback(str(exc))
        if not is_admin():
            salesperson = current_salesperson_name()

        if not salesperson:
            return render_postback('请选择业务员。')

        shipping_address = request.form.get('shipping_address', '').strip()
        try:
            shipping_cost = _customer_adjustment_amount(
                request.form.get('shipping_cost', '0'),
                request.form.get('adjustment_operation', ''),
            )
            shipping_note = _managed_field_value('shipping_note', request.form.get('shipping_note', ''))
            shipping_note_en = _managed_field_english(
                'shipping_note', request.form.get('shipping_note', '')
            )
            _require_customer_adjustment_type(shipping_cost, shipping_note)
            customer_adjustments = _parse_customer_adjustments(request.form, pi if 'pi' in locals() else None)
            if customer_adjustments is not None:
                shipping_cost = round(sum(row['amount'] for row in customer_adjustments), 2)
        except ValueError as exc:
            return render_postback(str(exc))

        # Parse issue date
        try:
            issue_date = datetime.strptime(issue_date_str, '%Y-%m-%d').date() if issue_date_str else date.today()
        except ValueError:
            issue_date = date.today()

        # Load only the rows submitted by the browser.  The former full-table
        # product query became expensive once the catalogue grew into the
        # thousands, even though the picker itself is paginated.
        selected_items, total_amount = _submitted_pi_items(request.form, allowed_image_sources=_draft_images(draft) if draft else None)

        if not selected_items:
            return render_postback('请至少选择一个产品。')

        submission = _reserve_pi_submission()
        if submission.pi_id:
            existing_pi = db.session.get(PI, submission.pi_id)
            if not existing_pi or existing_pi.deleted_at:
                db.session.rollback()
                return render_postback('此提交已处理，对应 PI 已删除，请重新打开新建页面。')
            require_pi_access(existing_pi)
            db.session.rollback()
            flash('此 PI 已提交成功，已打开原订单。', 'info')
            return redirect(url_for('pi_detail', id=existing_pi.id, return_to=return_to))

        if draft:
            expected = request.form.get('draft_version', type=int)
            count = PIDraft.query.filter_by(id=draft.id, version=expected, converted_pi_id=None).update(
                {'version': PIDraft.version + 1}, synchronize_session=False)
            if count != 1:
                abort(409, description='草稿已更新，请重新打开后生成。')
        # Create PI record
        pi_number = _generate_pi_number()

        # total_amount = product subtotal only (shipping stored separately)
        total_amount = round(total_amount, 2)

        pi = PI(
            pi_number=pi_number,
            customer_id=customer_id,
            contact_snapshot=contact_snapshot,
            issue_date=issue_date,
            payment_terms=payment_terms or '100% TT before shipment',
            price_terms=price_terms,
            delivery_time=delivery_time,
            salesperson=salesperson,
            currency=currency,
            exchange_rate=business_exchange_rate,
            **eur_snapshot,
            company=company,
            total_amount=total_amount,
            shipping_cost=shipping_cost,
            shipping_note=shipping_note,
            shipping_note_en=shipping_note_en,
            shipping_address=shipping_address,
            notes=notes,
        )
        _apply_bank_snapshot(pi, selected_account, bank_info)
        _apply_customer_adjustment_rows(pi, customer_adjustments)
        db.session.add(pi)
        db.session.flush()  # Get pi.id

        submission.pi_id = pi.id
        if draft:
            draft.converted_pi_id = pi.id

        # Create PI items
        for item in selected_items:
            pi_item = PIItem(
                pi_id=pi.id,
                product_id=item['product'].id,
                name_override=item['name_override'],
                spec_override=item['spec_override'],
                code_override=item['code_override'],
                sort_order=item['sort_order'],
                unit_weight_kg=item['unit_weight_kg'],
                quantity=item['quantity'],
                unit_price=item['unit_price'],
                amount=item['amount'],
            )
            _apply_pi_item_image(pi_item, item)
            db.session.add(pi_item)

        db.session.flush()

        # Generate the saved PDF and Excel with the same default template and
        # rendering path used by the export workbench.
        try:
            pdf_filename, excel_filename = _generate_default_pi_documents(pi)
            pi.pdf_path = pdf_filename
            pi.excel_path = excel_filename
        except Exception as e:
            db.session.rollback()
            return render_postback(f'生成 PDF 失败：{str(e)}；填写内容已保留，可重试。')

        _audit('create', 'pi', pi.id, f'新增 PI：{pi.pi_number}',
               after=_snapshot(pi, ['pi_number', 'customer_id', 'contact_snapshot', 'issue_date', 'salesperson', 'currency', 'exchange_rate', 'eur_usd_rate', 'eur_rmb_rate', 'currency_usd_rate', 'currency_rmb_rate', 'fx_reference_date', 'fx_source', 'company', 'total_amount', 'shipping_cost', 'shipping_note', 'shipping_note_en', 'customer_adjustments', 'payment_terms', 'price_terms', 'delivery_time', 'bank_info', 'bank_receiving_account_id', *BANK_SNAPSHOT_FIELDS, 'notes', 'version']))
        _record_customer_activity(pi.customer_id, 'pi_created',
                                  f'{pi.pi_number} 已创建 · 开单金额 {pi.currency} {pi.grand_total:,.2f}', pi_id=pi.id)
        db.session.commit()
        session['order_changed'] = pi.id
        flash(f'PI {pi_number} 已创建并生成 PDF。', 'success')
        return redirect(url_for('pi_detail', id=pi.id, return_to=return_to))

    # GET request
    selected_customer_id = request.args.get('customer_id', type=int)
    preselected_salesperson = ''
    if selected_customer_id:
        cust = Customer.query.get(selected_customer_id)
        if cust:
            require_customer_access(cust)
            preselected_salesperson = cust.salesperson
    draft_data = json.loads(draft.payload) if draft else None
    if draft_data:
        selected_customer_id = draft_data['fields'].get('customer_id', selected_customer_id)
    return render_template('create_pi.html', return_to=return_to,
                           pi=None,
                           today=date.today().strftime('%Y-%m-%d'),
                           **_pi_customer_context(selected_customer_id),
                           draft_data=draft_data,
                           draft_id=draft.id if draft else '', draft_version=draft.version if draft else '',
                           preselected_salesperson=preselected_salesperson,
                           is_admin=is_admin())


@app.route('/pi/list')
@login_required
def pi_list():
    salesperson_filter = request.args.get('salesperson', '').strip()
    date_from = request.args.get('date_from', '').strip()
    date_to = request.args.get('date_to', '').strip()
    payment_status = request.args.get('payment_status', '').strip()
    order_status = request.args.get('order_status', '').strip()
    customs_status = request.args.get('customs_status', '').strip()
    international_freight = request.args.get('international_freight', '').strip()
    if international_freight not in ('yes', 'no'):
        international_freight = ''
    payment_labels = {
        'unpaid': '未回款',
        'slip_pending': '有水单未到账',
        'received': '有回款（部分回款 + 已付清）',
        'partial': '部分回款',
        'paid': '已付清',
    }
    order_labels = {
        'pending': '待采购',
        'partial': '部分采购',
        'purchased': '采购完成',
        'shipped': '发货完成',
    }
    customs_labels = {
        'unregistered': '未登记',
        'required': '需要报关',
        'not_required': '无需报关',
    }
    if payment_status not in payment_labels:
        payment_status = ''
    if order_status not in order_labels:
        order_status = ''
    if customs_status not in customs_labels:
        customs_status = ''

    forwarder_filter = request.args.get('freight_forwarder', '').strip()
    forwarder_filter_options = sorted({option.value for option in _field_options('freight_forwarder')} | {
        row[0] for row in filter_by_user(PI.query, PI, 'salesperson')
        .with_entities(PI.freight_forwarder).distinct().all() if row[0]
    })
    stage_labels = {
        'payment': ('回款', 'cash-coin'),
        'procurement': ('采购', 'cart-check'),
        'customs': ('报关 / 发货', 'truck'),
        'shipping': ('发货', 'truck'),
    }
    stage = request.args.get('stage', '').strip()
    if stage not in stage_labels:
        stage = ''

    transition_labels = {
        'procurement': ('payment', '待采购', '回款已付清，采购未完成'),
        'customs': ('procurement', '待安排', '采购已完成，报关安排尚未登记'),
        'shipping': ('customs', '待发货', '报关已登记（含无需报关），发货未完成'),
    }
    transition = request.args.get('transition', '').strip()
    # Old packing handoff links now lead to procurement-complete dispatch work.
    if transition == 'packing':
        transition = 'customs'
    if transition not in transition_labels:
        transition = ''
    if transition:
        stage = ''

    query = filter_by_user(
        PI.query.options(
            joinedload(PI.customer),
            selectinload(PI.expenses),
            selectinload(PI.packing_list),
            selectinload(PI.shipping_batches),
            selectinload(PI.items),
            selectinload(PI.procurements),
        ),
        PI,
        'salesperson',
    )

    # All selected record conditions must hold, regardless of the latest stage.
    record_conditions = {
        'payment': PI.payments.any(and_(Payment.deleted_at.is_(None), Payment.amount > 0)),
        'procurement': PI.procurements.any(),
        'packing': PI.packing_list.has(),
        'customs': or_(PI.customs_required.isnot(None), PI.expenses.any(), PI.freight_forwarder != '', PI.shipping_completed.is_(True), PI.shipping_paused.is_(True)),
        'shipping': or_(PI.shipping_completed.is_(True), PI.shipping_paused.is_(True),
                        PI.shipping_recorded_at.isnot(None)),
    }
    if forwarder_filter:
        query = query.filter(PI.freight_forwarder == forwarder_filter)
    if stage:
        query = query.filter(record_conditions[stage])

    query, departments, department = _filter_list_department(query, PI.salesperson)
    if salesperson_filter:
        query = query.filter(PI.salesperson == salesperson_filter)
    if date_from:
        try:
            d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
            query = query.filter(PI.issue_date >= d_from)
        except ValueError:
            pass
    if date_to:
        try:
            d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
            query = query.filter(PI.issue_date <= d_to)
        except ValueError:
            pass

    if payment_status == 'paid':
        query = query.filter(PI.paid.is_(True))
    elif payment_status == 'received':
        query = query.filter(func.coalesce(PI.received_amount, 0) > 0)
    elif payment_status == 'partial':
        query = query.filter(
            PI.paid.is_not(True),
            func.coalesce(PI.received_amount, 0) > 0,
        )
    elif payment_status == 'slip_pending':
        query = query.filter(
            func.json_extract(PI.advance_slip, '$.attachment').isnot(None),
            func.coalesce(PI.received_amount, 0) <= 0,
        )
    elif payment_status == 'unpaid':
        query = query.filter(
            PI.paid.is_not(True),
            func.coalesce(PI.received_amount, 0) <= 0,
        )

    if customs_status:
        query = query.filter(or_(PI.paid.is_(True), func.coalesce(PI.received_amount, 0) > 0))

    if customs_status == 'required':
        query = query.filter(PI.customs_required.is_(True))
    elif customs_status == 'not_required':
        query = query.filter(PI.customs_required.is_(False))
    elif customs_status == 'unregistered':
        query = query.filter(PI.customs_required.is_(None))

    country_filter, country_options, country_matches = _read_country_filter(
        filter_by_user(PI.query, PI, 'salesperson').join(PI.customer).with_entities(Customer.country)
    )
    if country_filter:
        query = query.filter(PI.customer.has(Customer.country.in_(country_matches)))
    customer_name_filter = request.args.get('customer_name', '').strip()
    if customer_name_filter:
        query = query.filter(_pi_customer_contact_filter(customer_name_filter))
    pi_number_filter = request.args.get('pi_number', '').strip()
    if pi_number_filter:
        query = query.filter(PI.pi_number.contains(pi_number_filter, autoescape=True))
    payment_reference_filter = request.args.get('payment_reference', '').strip()
    if payment_reference_filter:
        query = query.filter(PI.payments.any(and_(Payment.deleted_at.is_(None),
            Payment.order_no.contains(payment_reference_filter, autoescape=True))))
    tracking_no_filter = request.args.get('tracking_no', '').strip()
    if tracking_no_filter:
        query = query.filter(or_(PI.shipping_tracking_no.contains(tracking_no_filter, autoescape=True),
            PI.shipping_batches.any(and_(ShippingBatch.status == 'shipped',
                ShippingBatch.tracking_no.contains(tracking_no_filter, autoescape=True)))))
    defer_details = not (order_status or transition)
    pis = query.enable_eagerloads(not defer_details).order_by(PI.created_at.desc()).all()
    if international_freight:
        pis = [pi for pi in pis if has_international_freight(pi) == (international_freight == 'yes')]
    if order_status:
        expected_order_status = order_labels[order_status]
        pis = [
            pi for pi in pis
            if pi.effective_procurement_status == expected_order_status
        ]
    if transition:
        # Match the same completion rules used by the workflow indicators.
        def stage_completed(pi, key):
            if key == 'payment':
                return bool(pi.paid)
            if key == 'procurement':
                return pi.procurement_is_complete
            if key == 'packing':
                return bool(pi.packing_list and pi.packing_list.is_completed)
            if key == 'customs':
                return pi.customs_required is not None
            return bool(pi.shipping_completed)

        previous_stage = transition_labels[transition][0]
        pis = [pi for pi in pis if stage_completed(pi, previous_stage)
               and not stage_completed(pi, transition)]
    pis, sorting = sort_order_list(pis)
    # Total for this filtered set
    filtered_totals = {code: round(sum(pi.grand_total for pi in pis if (pi.currency or 'USD') == code),2)
                       for code in sorted({pi.currency or 'USD' for pi in pis})}

    pis, pagination = order_page(pis)
    if defer_details:
        pis = _load_order_page(query, pis)
    dispatch_summaries = {}
    for pi in pis:
        has_record = bool(pi.freight_forwarder or pi.customs_required is not None or pi.expenses
                          or pi.shipping_completed or pi.shipping_paused or pi.shipping_tracking_no)
        if not has_record:
            dispatch_summaries[pi.id] = ''
            continue
        expense_total = sum(currency_to_rmb(pi, expense.amount, expense.currency)
                            for expense in pi.expenses)
        dispatch_summaries[pi.id] = ' · '.join(part for part in [
            ('已发 %s 批' % pi.shipped_batch_count) if pi.shipped_batch_count > 1 or (pi.shipped_batch_count and not pi.shipping_completed) else '',
            pi.freight_forwarder or '',
            ('正式报关' if pi.customs_required else '无需报关') if pi.customs_required is not None else '',
            ('RMB %.2f' % expense_total) if pi.expenses else ('无费用' if pi.dispatch_no_expenses else ''),
            ('运单 ' + pi.shipping_tracking_no) if pi.shipping_tracking_no else '',
        ] if part)
    payment_account_ids = {}
    accounts = {a.id: a for a in Account.query.all()} if pis else {}
    for pi in pis:
        matching_account = _matching_account_for_pi(pi, accounts)
        payment_account_ids[pi.id] = matching_account.id if matching_account else None

    resp = make_response(render_template('pi_list.html', pagination=pagination, payment_reference_filter=payment_reference_filter, tracking_no_filter=tracking_no_filter, customer_name_filter=customer_name_filter, pi_number_filter=pi_number_filter, country_filter=country_filter, country_options=country_options, pis=pis,
                           salesperson_filter=salesperson_filter, departments=departments, department=department,
                           date_from=date_from, date_to=date_to,
                           dispatch_summaries=dispatch_summaries,
                           forwarder_filter=forwarder_filter, forwarder_filter_options=forwarder_filter_options,
                           transition=transition, transition_labels=transition_labels,
                           stage=stage, stage_labels=stage_labels,
                           payment_status=payment_status,
                           order_status=order_status,
                           customs_status=customs_status,
                           international_freight=international_freight,
                           payment_status_label=payment_labels.get(payment_status, ''),
                           order_status_label=order_labels.get(order_status, ''),
                           customs_status_label=customs_labels.get(customs_status, ''),
                           filtered_totals=filtered_totals,
                           payment_account_ids=payment_account_ids,
                           online_office=online_office_enabled(),
                           payment_token=uuid.uuid4().hex, **sorting))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


def _load_order_page(query, rows):
    """Load display relationships within the original access scope and preserve sort order."""
    if not rows:
        return []
    loaded = {pi.id: pi for pi in query.filter(PI.id.in_([row.id for row in rows])).all()}
    return [loaded[row.id] for row in rows if row.id in loaded]


def _packing_pi_query():
    """Load all PI data needed by the packing-list editor and exports."""
    return PI.query.options(
        joinedload(PI.customer),
        selectinload(PI.items).joinedload(PIItem.product),
        selectinload(PI.packing_list)
        .selectinload(PackingList.boxes)
        .selectinload(PackingBox.items),
        selectinload(PI.packing_list).selectinload(PackingList.batches),
    ).filter(PI.deleted_at.is_(None))


def _packing_company(pi):
    selected = request.args.getlist('company_header')
    if selected and (len(selected) != 1 or selected[0] not in ('klista', 'qisuo')):
        abort(400, description='装箱单公司抬头无效。')
    brand = selected[0] if selected else (pi.company or '').lower()
    if brand == 'qisuo':
        profile = SimpleNamespace(company=brand)
        return _company_name(profile), _company_address(profile)
    return COMPANY_CONFIG['name'], COMPANY_CONFIG.get('address', '')


def _packing_selected_batch(packing_list, batch_id=None):
    if not packing_list or not packing_list.batches:
        return None
    if batch_id:
        try:
            wanted = int(batch_id)
        except (TypeError, ValueError):
            wanted = 0
        for batch in packing_list.batches:
            if batch.id == wanted:
                return batch
    return packing_list.batches[-1]


def _packing_requested_export_batch(packing_list):
    """Resolve an explicitly requested export batch without silent fallback."""
    if not packing_list or not packing_list.batches:
        return None
    raw_batch_id = request.args.get('batch')
    if raw_batch_id in (None, ''):
        return packing_list.batches[-1]
    if not re.fullmatch(r'[1-9]\d*', str(raw_batch_id)):
        abort(400, description='导出的发货批次无效。')
    batch_id = int(raw_batch_id)
    batch = next((row for row in packing_list.batches if row.id == batch_id), None)
    if batch is None:
        abort(400, description='导出的发货批次不属于当前装箱单。')
    return batch


def _packing_requested_export_batches(packing_list):
    """Resolve one or more explicitly selected batches in shipment order."""
    if not packing_list or not packing_list.batches:
        return []
    raw_batch_ids = request.args.getlist('batch')
    if not raw_batch_ids:
        return [packing_list.batches[-1]]
    selected_ids = []
    for raw_batch_id in raw_batch_ids:
        if not re.fullmatch(r'[1-9]\d*', str(raw_batch_id)):
            abort(400, description='导出的发货批次无效。')
        batch_id = int(raw_batch_id)
        if batch_id not in selected_ids:
            selected_ids.append(batch_id)
    known_ids = {row.id for row in packing_list.batches}
    if any(batch_id not in known_ids for batch_id in selected_ids):
        abort(400, description='导出的发货批次不属于当前装箱单。')
    selected_set = set(selected_ids)
    return [row for row in packing_list.batches if row.id in selected_set]


def _packing_list_payload(pi, packing_list=None, batch=None, prefill=False):
    batch = batch or _packing_selected_batch(packing_list)
    other_packed = {}
    if packing_list:
        for box in packing_list.boxes:
            if batch and box.shipment_batch_id == batch.id:
                continue
            for packed_item in box.items:
                other_packed[packed_item.pi_item_id] = (
                    other_packed.get(packed_item.pi_item_id, 0)
                    + int(packed_item.quantity or 0) * max(int(box.carton_count or 1), 1)
                )
    pi_items = []
    for item in pi.items:
        product = item.product
        order_quantity = int(item.quantity or 0)
        already_other = other_packed.get(item.id, 0)
        pi_items.append({
            'id': item.id,
            'name': item.display_name,
            'product_code': product.product_code if product else '',
            'specification': item.display_specification,
            'image': item.display_image,
            'quantity': max(order_quantity - already_other, 0),
            'order_quantity': order_quantity,
            'other_batch_quantity': already_other,
        })

    boxes = []
    if packing_list and batch:
        batch_boxes = [box for box in packing_list.boxes
                       if box.shipment_batch_id == batch.id]
        for box_index, box in enumerate(batch_boxes, 1):
            boxes.append({
                'box_no': str(box.box_no or box_index),
                'carton_count': max(int(box.carton_count or 1), 1),
                'net_weight': box.net_weight or 0,
                'gross_weight': box.gross_weight or 0,
                'length_cm': box.length_cm or 0,
                'width_cm': box.width_cm or 0,
                'height_cm': box.height_cm or 0,
                'volume_cbm': box.volume_cbm or 0,
                'shipping_mark': box.shipping_mark or '',
                'note': box.note or '',
                'items': [{
                    'pi_item_id': packed_item.pi_item_id,
                    'quantity': int(packed_item.quantity or 0),
                    'note': packed_item.note or '',
                } for packed_item in box.items],
            })
    elif prefill and pi_items:
        boxes.append({
            'box_no': '1',
            'carton_count': 1,
            'net_weight': 0,
            'gross_weight': 0,
            'length_cm': 0,
            'width_cm': 0,
            'height_cm': 0,
            'volume_cbm': 0,
            'shipping_mark': '',
            'note': '',
            'items': [],
        })

    return {
        'pi_id': pi.id,
        'pi_number': pi.pi_number,
        'customer': pi.customer.name if pi.customer else '',
        'salesperson': pi.salesperson or '',
        'status': batch.status if batch else 'unsaved',
        'packing_completed': bool(packing_list and packing_list.is_completed),
        'batch_id': batch.id if batch else None,
        'batch_no': batch.batch_no if batch else 1,
        'batches': [{
            'id': row.id, 'batch_no': row.batch_no, 'status': row.status,
            'packing_date': row.packing_date.isoformat() if row.packing_date else '',
            'box_count': sum(
                max(int(box.carton_count or 1), 1)
                for box in packing_list.boxes
                if box.shipment_batch_id == row.id
            ),
        } for row in (packing_list.batches if packing_list else [])],
        'packing_date': (
            batch.packing_date.isoformat()
            if batch and batch.packing_date else date.today().isoformat()
        ),
        'planned_shipping_date': (
            batch.planned_shipping_date.isoformat()
            if batch and batch.planned_shipping_date else ''
        ),
        'shipping_date': (
            batch.shipping_date.isoformat() if batch and batch.shipping_date else ''
        ),
        'shipping_address': (
            batch.shipping_address if batch else
            (pi.shipping_address or (pi.customer.address if pi.customer else ''))
        ),
        'contact_name': batch.contact_name if batch else (
            pi.contact_info.get('name', '')
        ),
        'contact_phone': batch.contact_phone if batch else (
            pi.contact_info.get('phone', '')
        ),
        'shipping_requirements': batch.shipping_requirements if batch else '',
        'tracking_no': batch.tracking_no if batch else '',
        'version': packing_list.version if packing_list else 0,
        'saved': packing_list is not None,
        'pi_items': pi_items,
        'boxes': boxes,
    }


def _packing_text(value, label, limit):
    text_value = str(value or '').strip()
    if len(text_value) > limit:
        raise ValueError(f'{label}不能超过 {limit} 个字符。')
    if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', text_value):
        raise ValueError(f'{label}包含无效字符。')
    return text_value


def _packing_number(value, label):
    try:
        number = float(value or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{label}必须是数字。') from exc
    if not math.isfinite(number) or number < 0 or number > 1000000000:
        raise ValueError(f'{label}必须是有效的非负数字。')
    return round(number, 6)


def _packing_quantity(value):
    if isinstance(value, bool) or not re.fullmatch(r'[1-9]\d*', str(value or '')):
        raise ValueError('装箱数量必须是正整数。')
    quantity = int(value)
    if quantity > 1000000:
        raise ValueError('单行装箱数量过大。')
    return quantity


def _validate_packing_boxes(pi, raw_boxes, completing=False, limits=None,
                            box_number_start=0):
    if not isinstance(raw_boxes, list) or not raw_boxes:
        raise ValueError('请至少保留一个箱子。')
    if len(raw_boxes) > 200:
        raise ValueError('一份装箱单最多包含 200 组箱子。')

    pi_items = {item.id: item for item in pi.items}
    required = limits or {item.id: int(item.quantity or 0) for item in pi.items}
    packed = {item_id: 0 for item_id in required}
    result = []
    row_count = 0

    next_box_number = box_number_start + 1
    physical_box_count = 0
    for box_index, raw_box in enumerate(raw_boxes):
        if not isinstance(raw_box, dict):
            raise ValueError('箱子数据格式不正确。')
        # Carton numbers are derived from the saved display order.  This keeps
        # the editor, stored data and one-page-per-carton exports in sync.
        carton_count = _packing_quantity(raw_box.get('carton_count') or 1)
        physical_box_count += carton_count
        if physical_box_count > 200:
            raise ValueError('一个发货批次最多包含 200 个实际箱子。')
        box_no = str(next_box_number)
        next_box_number += carton_count

        net_weight = _packing_number(raw_box.get('net_weight'), '净重')
        gross_weight = _packing_number(raw_box.get('gross_weight'), '毛重')
        if gross_weight and net_weight and gross_weight < net_weight:
            raise ValueError(f'箱号“{box_no}”的毛重不能小于净重。')
        length_cm = _packing_number(raw_box.get('length_cm'), '长度')
        width_cm = _packing_number(raw_box.get('width_cm'), '宽度')
        height_cm = _packing_number(raw_box.get('height_cm'), '高度')
        if completing and not all((net_weight, gross_weight, length_cm, width_cm, height_cm)):
            raise ValueError(f'请填写箱号“{box_no}”的净重、毛重、长、宽和高，且均须大于 0。')
        raw_items = raw_box.get('items')
        if not isinstance(raw_items, list):
            raise ValueError(f'箱号“{box_no}”的产品数据格式不正确。')
        if completing and not raw_items:
            raise ValueError(f'箱号“{box_no}”至少需要一个产品。')

        box_seen_items = set()
        items = []
        for item_index, raw_item in enumerate(raw_items):
            row_count += 1
            if row_count > 2000:
                raise ValueError('一份装箱单最多包含 2000 行产品。')
            try:
                pi_item_id = int(raw_item.get('pi_item_id'))
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError('装箱产品信息无效。') from exc
            if pi_item_id not in pi_items:
                raise ValueError('装箱产品不属于当前 PI。')
            if pi_item_id in box_seen_items:
                raise ValueError(f'箱号“{box_no}”中同一产品不能重复。')
            box_seen_items.add(pi_item_id)
            quantity = _packing_quantity(raw_item.get('quantity'))
            packed[pi_item_id] += quantity * carton_count
            if packed[pi_item_id] > required[pi_item_id]:
                product = pi_items[pi_item_id].product
                name = product.name if product else f'产品 #{pi_item_id}'
                raise ValueError(f'“{name}”的累计装箱数量超过 PI 数量。')
            product = pi_items[pi_item_id].product
            items.append({
                'pi_item': pi_items[pi_item_id],
                'quantity': quantity,
                'note': _packing_text(raw_item.get('note'), '产品备注', 500),
                'sort_order': item_index,
                'product_name': pi_items[pi_item_id].display_name,
                'product_code': product.product_code if product else '',
                'specification': pi_items[pi_item_id].display_specification,
            })

        result.append({
            'box_no': box_no,
            'carton_count': carton_count,
            'net_weight': net_weight,
            'gross_weight': gross_weight,
            'length_cm': length_cm,
            'width_cm': width_cm,
            'height_cm': height_cm,
            'volume_cbm': round(length_cm * width_cm * height_cm / 1000000, 6),
            'shipping_mark': _packing_text(raw_box.get('shipping_mark'), '唛头', 300),
            'note': _packing_text(raw_box.get('note'), '箱备注', 500),
            'sort_order': box_index,
            'items': items,
        })

    if completing and not any(packed.values()):
        raise ValueError('本批次至少需要装入一项产品。')
    return result


@app.route('/packing-lists')
@login_required
def packing_list_index():
    salesperson_filter, date_from, date_to, preset = _report_filter_values()
    status_filter = request.args.get('status', '').strip()
    if status_filter not in ('', 'unsaved', 'draft', 'completed'):
        status_filter = ''
    query = filter_by_user(
        PI.query.options(
            joinedload(PI.customer),
            selectinload(PI.items),
            selectinload(PI.packing_list)
            .selectinload(PackingList.boxes)
            .selectinload(PackingBox.items),
        ),
        PI,
        'salesperson',
    )
    # A first payment opens packing work. Keep an already-created historical
    # packing list visible so it can still be reviewed/exported after reversal.
    query = query.outerjoin(PackingList).filter(
        (func.coalesce(PI.received_amount, 0) > 0) | (PackingList.id.isnot(None))
    )
    country_filter, country_options, country_matches = _read_country_filter(
        query.join(PI.customer).with_entities(Customer.country)
    )
    query = _apply_report_filters(query, salesperson_filter, date_from, date_to)
    if status_filter == 'unsaved':
        query = query.filter(PackingList.id.is_(None))
    elif status_filter in ('draft', 'completed'):
        query = query.filter(PackingList.status == status_filter)
    if country_filter:
        query = query.filter(PI.customer.has(Customer.country.in_(country_matches)))
    customer_name_filter = request.args.get('customer_name', '').strip()
    if customer_name_filter:
        query = query.filter(_pi_customer_contact_filter(customer_name_filter))
    pi_number_filter = request.args.get('pi_number', '').strip()
    if pi_number_filter:
        query = query.filter(PI.pi_number.contains(pi_number_filter, autoescape=True))
    pis = query.with_entities(PI.id, PI.created_at, PI.updated_at, PI.pi_number).all()
    pis, sorting = sort_order_list(pis, allow_amount=False)
    pis, pagination = order_page(pis)
    pis = _load_order_page(query.options(selectinload(PI.packing_list).selectinload(PackingList.batches)), pis)
    salespeople = []
    if is_admin():
        salespeople = [row[0] for row in db.session.query(PI.salesperson).filter(
            PI.deleted_at.is_(None), PI.salesperson.isnot(None), PI.salesperson != ''
        ).distinct().order_by(PI.salesperson).all()]
    return render_template(
        'packing_list_index.html', pagination=pagination, customer_name_filter=customer_name_filter, pi_number_filter=pi_number_filter, country_filter=country_filter, country_options=country_options, pis=pis, salespeople=salespeople,
        salesperson_filter=salesperson_filter, date_from=date_from,
        date_to=date_to, preset=preset, status_filter=status_filter, **sorting,
    )


def _order_list_return(endpoint):
    try:
        source = urllib.parse.urlsplit(request.args.get('return_to', ''))
    except ValueError:
        return None
    if source.scheme or source.netloc or source.path != url_for(endpoint):
        return None
    params = urllib.parse.parse_qs(source.query, keep_blank_values=True)
    allowed = {k: v for k, v in params.items() if k in LIST_FILTERS[endpoint]}
    return url_for(endpoint, **(allowed or {'page': 1}))


def _packing_return_to_pi_list(pi_id, source_url=None):
    try:
        source = urllib.parse.urlsplit(request.args.get('return_to', '') if source_url is None else source_url)
    except ValueError:
        return None
    if source.scheme or source.netloc or source.path != url_for('pi_list'):
        return None
    query = urllib.parse.parse_qs(source.query, keep_blank_values=True)
    filters = {key: values for key, values in query.items() if key in LIST_FILTERS['pi_list']}
    return url_for('pi_list', _anchor=f'pi-row-{pi_id}', **(filters or {'stage': ''}))


def _payment_page_return_to(pi_id):
    """Honor the full editor's explicit return target without trusting posted URLs."""
    if 'payment_return_to' not in request.form:
        return None
    fallback = url_for('pi_payment_detail', pi_id=pi_id)
    try:
        source = urllib.parse.urlsplit(request.form.get('payment_return_to', ''))
    except ValueError:
        return fallback
    if source.scheme or source.netloc or source.path != fallback:
        return fallback
    nested = urllib.parse.parse_qs(source.query, keep_blank_values=True).get('return_to', [''])[0]
    list_return = _packing_return_to_pi_list(pi_id, nested)
    if not list_return:
        return fallback
    return url_for('pi_payment_detail', pi_id=pi_id, return_to=list_return)


@app.route('/pi/<int:pi_id>/dispatch')
@login_required
def pi_dispatch_detail(pi_id):
    """Open the shared dispatch editor without changing the order's state."""
    pi = PI.query.options(joinedload(PI.customer)).filter_by(id=pi_id).first_or_404()
    require_pi_access(pi)
    return_to = _packing_return_to_pi_list(pi_id) or url_for(
        'pi_list', stage='', _anchor=f'pi-row-{pi_id}',
    )
    response = make_response(render_template(
        'dispatch_detail.html', pi=pi, return_to=return_to, dispatch_page=True,
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/pi/<int:pi_id>/payments')
@login_required
def pi_payment_detail(pi_id):
    """The same payment editor as the list dialog, with room for reconciliation."""
    pi = PI.query.options(joinedload(PI.customer)).filter_by(id=pi_id).first_or_404()
    require_pi_access(pi)
    return_to = _packing_return_to_pi_list(pi_id) or url_for(
        'pi_list', stage='', _anchor=f'pi-row-{pi_id}',
    )
    response = make_response(render_template(
        'payment_detail.html', pi=pi, return_to=return_to, payment_page=True,
        payment_token=uuid.uuid4().hex,
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/packing-list/<int:pi_id>')
@login_required
def packing_list_detail(pi_id):
    pi = _packing_pi_query().filter(PI.id == pi_id).first_or_404()
    require_pi_access(pi)
    packing_list = pi.packing_list
    batch = _packing_selected_batch(packing_list, request.args.get('batch'))
    has_payment = (pi.received_amount or 0) > 0
    return_to = _packing_return_to_pi_list(pi_id)
    packing_return = _order_list_return('packing_list_index')
    if packing_list is None and not has_payment and not return_to:
        flash('PI 尚未回款，不能创建装箱单。', 'warning')
        return redirect(url_for('packing_list_index'))
    data = _packing_list_payload(
        pi, packing_list, batch,
        prefill=has_payment and packing_list is None,
    )
    edit_mode = bool(
        has_payment and (
            packing_list is None
            or batch is None
            or not batch.is_completed
            or request.args.get('edit') == '1'
        )
    )
    boxes = data['boxes']
    preview_totals = {
        'cartons': sum(box['carton_count'] for box in boxes),
        **{
            key: sum(box[key] * box['carton_count'] for box in boxes)
            for key in ('net_weight', 'gross_weight', 'volume_cbm')
        },
    } if not edit_mode else None
    return render_template(
        'packing_list_edit.html', pi=pi, packing_list=packing_list,
        packing_batch=batch, packing_data=data, can_edit=edit_mode, return_to=return_to or packing_return, from_pi=bool(return_to),
        preview_totals=preview_totals,
    )


@app.route('/packing-list/<int:pi_id>/batches', methods=['POST'])
@login_required
def packing_batch_create(pi_id):
    pi = _packing_pi_query().filter(PI.id == pi_id).first_or_404()
    require_pi_access(pi)
    if (pi.received_amount or 0) <= 0:
        abort(409, description='PI 尚未回款，不能新增发货批次。')
    packing_list = pi.packing_list
    user = get_current_user()
    if packing_list is None:
        packing_list = PackingList(
            pi=pi, created_by=user.username, updated_by=user.username,
            status='draft', packing_date=date.today(),
        )
        db.session.add(packing_list)
        db.session.flush()
    next_no = max([row.batch_no for row in packing_list.batches] or [0]) + 1
    customer = pi.customer
    batch = PackingBatch(
        packing_list=packing_list, batch_no=next_no, status='draft',
        packing_date=date.today(), shipping_address=pi.shipping_address or (
            customer.address if customer else ''
        ), contact_name=pi.contact_info.get('name', ''),
        contact_phone=pi.contact_info.get('phone', ''),
    )
    db.session.add(batch)
    packing_list.status = 'draft'
    packing_list.updated_by = user.username
    db.session.commit()
    session['order_changed'] = pi.id
    flash(f'已创建第 {next_no} 批发货，请填写本批信息并装箱。', 'success')
    return redirect(url_for(
        'packing_list_detail', pi_id=pi.id, batch=batch.id, show_batch=1,
        return_to=_packing_return_to_pi_list(pi_id) or _order_list_return('packing_list_index'),
    ))


@app.route('/api/packing-list/<int:pi_id>', methods=['POST'])
@login_required
def packing_list_save(pi_id):
    pi = _packing_pi_query().filter(PI.id == pi_id).first_or_404()
    require_pi_access(pi)
    if (pi.received_amount or 0) <= 0:
        return jsonify({
            'success': False,
            'error': 'PI 尚未回款，不能创建或修改装箱单。',
        }), 409
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'error': '提交数据格式不正确。'}), 400
    action = str(payload.get('action') or 'draft').strip()
    if action not in ('draft', 'complete'):
        return jsonify({'success': False, 'error': '装箱单操作无效。'}), 400
    try:
        submitted_version = int(payload.get('version') or 0)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': '页面版本无效，请刷新后重试。'}), 400
    packing_list = pi.packing_list
    current_version = packing_list.version if packing_list else 0
    if submitted_version != current_version:
        return jsonify({
            'success': False,
            'error': '装箱单已被其他用户更新，请刷新页面后再修改。',
        }), 409
    try:
        packing_date_value = str(payload.get('packing_date') or '').strip()
        packing_date = (
            datetime.strptime(packing_date_value, '%Y-%m-%d').date()
            if packing_date_value else date.today()
        )
        batch = _packing_selected_batch(packing_list, payload.get('batch_id'))
        other_packed = {item.id: 0 for item in pi.items}
        if packing_list:
            for existing_box in packing_list.boxes:
                if batch and existing_box.shipment_batch_id == batch.id:
                    continue
                for packed_item in existing_box.items:
                    other_packed[packed_item.pi_item_id] += (
                        int(packed_item.quantity or 0)
                        * max(int(existing_box.carton_count or 1), 1)
                    )
        limits = {
            item.id: max(int(item.quantity or 0) - other_packed[item.id], 0)
            for item in pi.items
        }
        other_box_count = sum(
            max(int(box.carton_count or 1), 1)
            for box in packing_list.boxes
            if not batch or box.shipment_batch_id != batch.id
        ) if packing_list else 0
        boxes = _validate_packing_boxes(
            pi, payload.get('boxes'), completing=action == 'complete',
            limits=limits, box_number_start=other_box_count,
        )
        def parsed_date(field):
            raw = str(payload.get(field) or '').strip()
            return datetime.strptime(raw, '%Y-%m-%d').date() if raw else None
        planned_shipping_date = parsed_date('planned_shipping_date')
        shipping_date = parsed_date('shipping_date')
        shipping_address = _packing_text(payload.get('shipping_address'), '发货地址', 1000)
        contact_name = _packing_text(payload.get('contact_name'), '联系人', 100)
        contact_phone = _packing_text(payload.get('contact_phone'), '联系电话', 100)
        shipping_requirements = _packing_text(payload.get('shipping_requirements'), '发货要求', 2000)
        tracking_no = _packing_text(payload.get('tracking_no'), '物流单号', 200)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    if pi.shipping_paused:
        return jsonify(success=False, error='发货记录已暂停，装箱资料暂不可修改；请先由管理员恢复原发货记录。'), 409
    if shipping_date and pi.advance_shipping_blocked:
        return jsonify({'success': False, 'error': '必须实际回款付清尾款后才能填写实际发货日期或完成发货批次。'}), 400

    user = get_current_user()
    before = _packing_list_payload(pi, packing_list) if packing_list else {}
    was_shipped = pi.shipping_completed
    try:
        if packing_list is None:
            packing_list = PackingList(
                pi=pi, created_by=user.username, updated_by=user.username,
                status='draft', packing_date=packing_date,
            )
            db.session.add(packing_list)
            db.session.flush()
        if batch is None:
            batch = PackingBatch(
                packing_list=packing_list, batch_no=1, status='draft',
            )
            db.session.add(batch)
            db.session.flush()
        for existing_box in list(packing_list.boxes):
            if existing_box.shipment_batch_id == batch.id:
                db.session.delete(existing_box)
        db.session.flush()
        batch.status = (
            'shipped' if action == 'complete' and shipping_date
            else ('completed' if action == 'complete' else 'draft')
        )
        batch.packing_date = packing_date
        batch.planned_shipping_date = planned_shipping_date
        batch.shipping_date = shipping_date
        batch.shipping_address = shipping_address
        batch.contact_name = contact_name
        batch.contact_phone = contact_phone
        batch.shipping_requirements = shipping_requirements
        batch.tracking_no = tracking_no
        batch.updated_at = datetime.utcnow()
        packing_list.packing_date = packing_date
        packing_list.updated_by = user.username
        packing_list.updated_at = datetime.utcnow()

        for box_data in boxes:
            box = PackingBox(
                shipment_batch_id=batch.id,
                # Use a temporary unique value while replacing an earlier
                # batch. All carton ranges are normalized after insertion.
                box_no=f'tmp-{batch.id}-{box_data["sort_order"]}-{submitted_version + 1}',
                carton_count=box_data['carton_count'],
                net_weight=box_data['net_weight'],
                gross_weight=box_data['gross_weight'], length_cm=box_data['length_cm'],
                width_cm=box_data['width_cm'], height_cm=box_data['height_cm'],
                volume_cbm=box_data['volume_cbm'], shipping_mark=box_data['shipping_mark'],
                note=box_data['note'], sort_order=box_data['sort_order'],
            )
            packing_list.boxes.append(box)
            for item_data in box_data['items']:
                box.items.append(PackingItem(
                    pi_item=item_data['pi_item'], quantity=item_data['quantity'],
                    product_name=item_data['product_name'],
                    product_code=item_data['product_code'],
                    specification=item_data['specification'],
                    note=item_data['note'], sort_order=item_data['sort_order'],
                ))
        db.session.flush()
        ordered_boxes = (
            PackingBox.query.join(PackingBatch).filter(
                PackingBox.packing_list_id == packing_list.id
            ).order_by(PackingBatch.batch_no, PackingBox.sort_order, PackingBox.id).all()
        )
        # Move every record out of the final namespace first so swaps and
        # grouped carton ranges cannot violate the unique constraint.
        for saved_box in ordered_boxes:
            saved_box.box_no = f'tmp-box-{saved_box.id}'
        db.session.flush()
        next_carton_no = 1
        for saved_box in ordered_boxes:
            saved_box.box_no = str(next_carton_no)
            next_carton_no += max(int(saved_box.carton_count or 1), 1)
        db.session.flush()
        totals = {item.id: 0 for item in pi.items}
        for saved_box in ordered_boxes:
            for packed_item in saved_box.items:
                totals[packed_item.pi_item_id] += (
                    int(packed_item.quantity or 0)
                    * max(int(saved_box.carton_count or 1), 1)
                )
        all_allocated = all(
            totals[item.id] == int(item.quantity or 0) for item in pi.items
        )
        all_batches_complete = all(row.is_completed for row in packing_list.batches)
        packing_list.status = (
            'completed' if all_allocated and all_batches_complete else 'draft'
        )
        all_batches_shipped = all(
            row.status == 'shipped' for row in packing_list.batches
        )
        # Once dispatch records exist, optional packing edits cannot change shipment facts.
        if not pi.shipping_batches:
            pi.shipping_completed = bool(all_allocated and all_batches_shipped)
            if pi.shipping_completed:
                shipped_dates = [row.shipping_date for row in packing_list.batches
                                 if row.shipping_date]
                pi.shipping_date = max(shipped_dates) if shipped_dates else None
                pi.shipping_tracking_no = '；'.join(
                    row.tracking_no for row in packing_list.batches if row.tracking_no
                )[:200]
        after = _packing_list_payload(pi, packing_list, batch)
        _audit(
            'complete' if action == 'complete' else 'save', 'packing_list',
            packing_list.id,
            f'{"完成" if action == "complete" else "保存"}装箱单：{pi.pi_number}',
            before=before, after=after,
        )
        if pi.shipping_completed and not was_shipped:
            _record_pi_shipment_activity(pi, pi.shipping_date, pi.shipping_tracking_no)
        db.session.commit()
    except StaleDataError:
        db.session.rollback()
        return jsonify({'success': False, 'error': '装箱单已被其他用户更新，请刷新后重试。'}), 409
    except IntegrityError:
        db.session.rollback()
        return jsonify({'success': False, 'error': '箱号重复或装箱数据冲突，请检查后重试。'}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Saving packing list failed')
        return jsonify({'success': False, 'error': '保存装箱单失败，请稍后重试。'}), 500
    message = f'第 {batch.batch_no} 批草稿已保存。'
    if action == 'complete':
        message = '装箱单已完成。' if packing_list.is_completed else f'第 {batch.batch_no} 批已完成。'
    return jsonify({
        'success': True,
        'message': message,
        'data': _packing_list_payload(pi, packing_list, batch),
    })


def _packing_export(pi_id, output_format):
    pi = _packing_pi_query().filter(PI.id == pi_id).first_or_404()
    require_pi_access(pi)
    packing_list = pi.packing_list
    batches = _packing_requested_export_batches(packing_list)
    if not packing_list or not batches:
        abort(404)
    company_name, company_address = _packing_company(pi)
    workbook = None
    for batch in batches:
        workbook = generate_packing_list_workbook(
            pi, batch, company_name, company_address,
            workbook=workbook,
            sheet_title=(
                '装箱单' if len(batches) == 1 else f'第{batch.batch_no}批'
            ),
            return_workbook=True,
        )
    workbook_output = BytesIO()
    workbook.save(workbook_output)
    workbook.close()
    workbook_bytes = workbook_output.getvalue()
    template = DocumentTemplate.query.filter_by(code='packing-a4', active=True).first()
    if template:
        workbook_bytes = apply_packing_template_style(
            workbook_bytes, _template_file_path(template), compact=False
        )
    suffix = '-DRAFT' if any(not batch.is_completed for batch in batches) else ''
    batch_label = '-'.join(str(batch.batch_no) for batch in batches)
    download_name = order_filename(
        pi, 'packing-a4', output_format, batch=batch_label, suffix=suffix,
        template_name=template.name if template else '',
    )
    if output_format == 'xlsx':
        response = send_file(
            BytesIO(workbook_bytes),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True, download_name=download_name,
        )
    else:
        with tempfile.TemporaryDirectory(prefix='packing-list-') as work_dir:
            excel_path = os.path.join(work_dir, 'packing.xlsx')
            pdf_path = os.path.join(work_dir, 'packing.pdf')
            with open(excel_path, 'wb') as output_file:
                output_file.write(workbook_bytes)
            try:
                convert_excel_to_pdf(excel_path, pdf_path)
            except TemplateError as exc:
                flash(f'生成装箱单 PDF 失败：{exc}', 'danger')
                return redirect(url_for('packing_list_detail', pi_id=pi.id))
            with open(pdf_path, 'rb') as pdf_file:
                pdf_bytes = pdf_file.read()
        response = send_file(
            BytesIO(pdf_bytes), mimetype='application/pdf', as_attachment=True,
            download_name=download_name,
        )
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/packing-list/<int:pi_id>/export.xlsx')
@login_required
def packing_list_export_excel(pi_id):
    return _packing_export(pi_id, 'xlsx')


@app.route('/packing-list/<int:pi_id>/export.pdf')
@login_required
def packing_list_export_pdf(pi_id):
    return _packing_export(pi_id, 'pdf')


def _packing_compact_export(pi_id, output_format):
    pi = _packing_pi_query().filter(PI.id == pi_id).first_or_404()
    require_pi_access(pi)
    packing_list = pi.packing_list
    batch = _packing_requested_export_batch(packing_list)
    if not packing_list or not batch:
        abort(404)
    company_name, _ = _packing_company(pi)
    requested_boxes = request.args.getlist('box')
    box_indexes = None
    if requested_boxes:
        box_count = len(batch.boxes)
        selected_indexes = set()
        for value in requested_boxes:
            if not re.fullmatch(r'[1-9]\d*', value or ''):
                abort(400, description='导出的箱子序号无效。')
            box_position = int(value)
            if box_position > box_count:
                abort(400, description='导出的箱子序号超出范围。')
            selected_indexes.add(box_position - 1)
        box_indexes = sorted(selected_indexes)
    suffix = '-DRAFT' if not batch.is_completed else ''
    selection_suffix = ''
    if box_indexes is not None:
        selection_suffix = '-Cartons-' + '-'.join(
            str(index + 1) for index in box_indexes
        )
    template = DocumentTemplate.query.filter_by(code='packing-compact-100x150', active=True).first()
    download_name = order_filename(
        pi, 'packing-compact-100x150', output_format, batch=batch.batch_no,
        template_name=template.name if template else '', suffix=selection_suffix + suffix,
    )
    if output_format == 'pdf':
        # Keep the label PDF at its exact physical size. Applying an editable
        # Excel template before LibreOffice conversion can replace the custom
        # 100 x 150 mm page with A4 and shrink the label into its centre.
        content = generate_compact_packing_list_pdf(
            pi, batch, box_indexes=box_indexes, company_name=company_name
        )
        mimetype = 'application/pdf'
    else:
        content = generate_compact_packing_list_workbook(
            pi, batch, box_indexes=box_indexes, company_name=company_name
        )
        if template:
            content = apply_packing_template_style(
                content, _template_file_path(template), compact=True
            )
        mimetype = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    response = send_file(
        BytesIO(content), mimetype=mimetype, as_attachment=True,
        download_name=download_name,
    )
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/packing-list/<int:pi_id>/compact-100x150.xlsx')
@login_required
def packing_list_compact_export_excel(pi_id):
    return _packing_compact_export(pi_id, 'xlsx')


@app.route('/packing-list/<int:pi_id>/compact-100x150.pdf')
@login_required
def packing_list_compact_export_pdf(pi_id):
    return _packing_compact_export(pi_id, 'pdf')


@app.route('/pi/<int:id>')
@login_required
def pi_detail(id):
    require_pi_access(PI.query.get_or_404(id))
    return redirect(url_for('pi_edit', id=id, return_to=_order_list_return('pi_list')))


@app.route('/pi/<int:pi_id>/customs-documents', methods=['GET', 'POST'])
@login_required
def customs_document_edit(pi_id):
    """Create, edit and formally confirm the customs package for one PI."""
    pi = _packing_pi_query().filter(PI.id == pi_id).first_or_404()
    require_pi_access(pi)
    document = CustomsDocument.query.filter_by(pi_id=pi.id).first()
    data = _customs_data_from_document(document)
    packing_outdated = _customs_packing_outdated(pi, document, data)
    confirmed = bool(document and document.status == 'confirmed' and not packing_outdated)
    data.pop('_confirmed_snapshot', None)
    country = (pi.customer.country or '').strip()
    defaults = {
        'trade_country': country,
        'destination_country': country,
        'export_date': date.today().isoformat(),
        'declaration_date': date.today().isoformat(),
        'supervision_mode': '一般贸易',
        'packing_type': '纸箱 / CARTON',
        'customs_freight_amount': '',
        'customs_insurance_amount': '',
        'customs_misc_amount': '',
    }
    for field, value in defaults.items():
        if not data.get(field):
            data[field] = value

    if request.method == 'POST':
        action = (request.form.get('action') or 'save').strip()
        if action == 'unlock':
            if not is_admin():
                abort(403)
            reason = (request.form.get('unlock_reason') or '').strip()
            if not confirmed:
                flash('当前报关资料不是已确认状态。', 'warning')
            elif not reason:
                flash('管理员解锁必须填写修改原因。', 'danger')
            elif _submitted_version(document) != document.version:
                flash('报关资料已被其他人更新，请刷新后重试。', 'danger')
            else:
                before = _customs_data_from_document(document)
                revision_no = CustomsRevision.query.filter_by(
                    customs_document_id=document.id
                ).count() + 1
                db.session.add(CustomsRevision(
                    customs_document_id=document.id,
                    version=revision_no,
                    action='unlock',
                    reason=reason,
                    data_json=document.data_json,
                    created_by=get_current_user().username,
                ))
                editable = dict(before)
                editable.pop('_confirmed_snapshot', None)
                document.data_json = json.dumps(
                    editable, ensure_ascii=False, default=str
                )
                document.status = 'draft'
                document.updated_by = get_current_user().username
                document.confirmed_by = ''
                document.confirmed_at = None
                _audit(
                    'unlock', 'customs_document', document.id,
                    f'管理员解锁报关资料：{pi.pi_number}；原因：{reason}',
                    before={'status': 'confirmed'},
                    after={'status': 'draft', 'reason': reason},
                )
                try:
                    db.session.commit()
                    flash('报关资料已解锁，可以重新编辑。', 'success')
                except StaleDataError:
                    db.session.rollback()
                    flash('报关资料已被其他人更新，请刷新后重试。', 'danger')
            return redirect(url_for('customs_document_edit', pi_id=pi.id))

        if confirmed:
            flash('已确认的报关资料已锁定，请由管理员先解锁。', 'danger')
            return redirect(url_for('customs_document_edit', pi_id=pi.id))
        if document and _submitted_version(document) != document.version:
            flash('报关资料已被其他人更新，请刷新后再保存。', 'danger')
            return redirect(url_for('customs_document_edit', pi_id=pi.id))

        data = _customs_document_data(request.form, data)
        errors = _validate_customs_charge_allocation(pi, data)
        if action == 'confirm':
            if pi.customs_required is not True:
                errors.append('请先在 PI 列表中选择“需要报关”。')
            if not pi.items:
                errors.append('PI 没有产品明细。')
            missing_products = _customs_missing_products(pi)
            if missing_products:
                preview = '、'.join(missing_products[:5])
                suffix = '等' if len(missing_products) > 5 else ''
                errors.append(f'以下产品缺少完整报关信息：{preview}{suffix}。')
            if not pi.packing_list or pi.packing_list.status != 'completed':
                errors.append('装箱单尚未完成，只能保存或导出报关草稿。')
            empty_fields = [
                CUSTOMS_DOCUMENT_LABELS[field]
                for field in CUSTOMS_DOCUMENT_REQUIRED_FIELDS
                if not data.get(field)
            ]
            if empty_fields:
                errors.append('请填写：' + '、'.join(empty_fields) + '。')
            if (pi.currency or '').upper() == 'RMB' and request.form.get('rmb_confirm') != '1':
                errors.append('RMB 报关需要再次确认币种。')

        if errors:
            for message in errors:
                flash(message, 'danger')
        else:
            username = get_current_user().username
            if not document:
                document = CustomsDocument(
                    pi_id=pi.id, created_by=username, updated_by=username,
                )
                db.session.add(document)
                db.session.flush()
            before = {
                'status': document.status,
                'data': _customs_data_from_document(document),
            }
            if action == 'confirm':
                data['_confirmed_snapshot'] = build_customs_snapshot(pi, data)
                document.status = 'confirmed'
                document.confirmed_by = username
                document.confirmed_at = datetime.utcnow()
            else:
                document.status = 'draft'
                document.confirmed_by = ''
                document.confirmed_at = None
            document.data_json = json.dumps(
                data, ensure_ascii=False, default=str
            )
            document.updated_by = username
            if action == 'confirm':
                revision_no = CustomsRevision.query.filter_by(
                    customs_document_id=document.id
                ).count() + 1
                db.session.add(CustomsRevision(
                    customs_document_id=document.id,
                    version=revision_no,
                    action='confirm',
                    data_json=document.data_json,
                    created_by=username,
                ))
            _audit(
                'confirm' if action == 'confirm' else 'update',
                'customs_document', document.id,
                ('正式确认' if action == 'confirm' else '保存草稿')
                + f'报关资料：{pi.pi_number}',
                before=before,
                after={'status': document.status, 'data': data},
            )
            try:
                db.session.commit()
                flash(
                    '报关资料已正式确认并锁定。'
                    if action == 'confirm' else '报关资料草稿已保存。',
                    'success',
                )
                return redirect(url_for('customs_document_edit', pi_id=pi.id))
            except StaleDataError:
                db.session.rollback()
                flash('报关资料已被其他人更新，请刷新后重试。', 'danger')

    missing_products = _customs_missing_products(pi)
    packing_ready = bool(
        pi.packing_list and pi.packing_list.status == 'completed'
    )
    response = make_response(render_template(
        'customs_document.html', pi=pi, document=document, data=data,
        confirmed=confirmed, packing_outdated=packing_outdated,
        missing_products=missing_products, packing_ready=packing_ready,
        customs_packing_hint=_customs_packing_hint(pi),
        field_labels=CUSTOMS_DOCUMENT_LABELS,
    ))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@app.route('/pi/<int:pi_id>/customs-documents.xlsx')
@login_required
def customs_document_export(pi_id):
    """Download the saved draft or confirmed five-sheet customs workbook."""
    pi = _packing_pi_query().filter(PI.id == pi_id).first_or_404()
    require_pi_access(pi)
    document = CustomsDocument.query.filter_by(pi_id=pi.id).first()
    if not document:
        flash('请先保存报关资料草稿。', 'warning')
        return redirect(url_for('customs_document_edit', pi_id=pi.id))
    data = _customs_data_from_document(document)
    packing_outdated = _customs_packing_outdated(pi, document, data)
    if packing_outdated:
        data.pop('_confirmed_snapshot', None)
    template = DocumentTemplate.query.filter_by(code=CUSTOMS_TEMPLATE_CODE).first()
    try:
        template_path = _template_file_path(template) if template else CUSTOMS_TEMPLATE_PATH
        content = generate_customs_workbook(pi, document, data, template_path)
    except Exception:
        current_app.logger.exception('Customs workbook export failed')
        flash('生成报关资料失败，请联系管理员查看日志。', 'danger')
        return redirect(url_for('customs_document_edit', pi_id=pi.id))
    suffix = '' if document.status == 'confirmed' and not packing_outdated else '-DRAFT'
    response = send_file(
        BytesIO(content),
        mimetype=(
            'application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.sheet'
        ),
        as_attachment=True,
        download_name=order_filename(pi, 'customs', 'xlsx', suffix=suffix),
    )
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/pi/<int:id>/preview')
@login_required
def pi_preview(id):
    pi = PI.query.options(
        joinedload(PI.customer),
        joinedload(PI.items).joinedload(PIItem.product),
    ).get_or_404(id)
    require_pi_access(pi)
    return render_template('pi_preview.html', pi=pi)


@app.route('/pi/<int:id>/download')
@login_required
def pi_download(id):
    pi = PI.query.options(
        joinedload(PI.customer),
        joinedload(PI.items).joinedload(PIItem.product),
    ).get_or_404(id)
    require_pi_access(pi)
    inline = request.args.get('inline') == '1'
    work_dir = tempfile.mkdtemp(prefix='pi-direct-download-')
    try:
        template = _export_template()
        export_pi = _pi_export_copy(pi)
        _validate_export_account_brand(export_pi, template)
        output_path, mimetype = _render_pi_export(
            export_pi, template, 'pdf', work_dir, preview=False
        )
    except (TemplateError, ValueError) as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        if inline:
            return jsonify(error=f'生成 PDF 失败：{exc}'), 400
        flash(f'生成 PDF 失败：{exc}', 'danger')
        return redirect(url_for('pi_detail', id=id))
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        current_app.logger.exception('Direct PI PDF download failed')
        if inline:
            return jsonify(error='生成 PDF 失败，请联系管理员查看日志。'), 500
        flash('生成 PDF 失败，请联系管理员查看日志。', 'danger')
        return redirect(url_for('pi_detail', id=id))

    download_name = order_filename(pi, template.code, 'pdf', template_name=template.name)
    response = send_file(
        output_path,
        mimetype=mimetype,
        as_attachment=not inline,
        download_name=download_name,
        conditional=False,
        max_age=0,
    )
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    response.call_on_close(lambda: shutil.rmtree(work_dir, ignore_errors=True))
    return response


@app.route('/pi/<int:id>/excel')
@login_required
def pi_excel_download(id):
    pi = PI.query.options(
        joinedload(PI.customer),
        joinedload(PI.items).joinedload(PIItem.product),
    ).get_or_404(id)
    require_pi_access(pi)
    try:
        _validate_export_account_brand(_pi_export_copy(pi))
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('pi_export', id=id))
    # Auto-generate if missing
    if not pi.excel_path or not os.path.exists(os.path.join(app.config['PDF_DIR'], pi.excel_path)):
        try:
            fn = generate_pi_excel(pi, app.config['PDF_DIR'])
            pi.excel_path = fn
            db.session.commit()
        except Exception as e:
            flash(f'生成 Excel 失败：{e}', 'danger')
            return redirect(url_for('pi_detail', id=id))
    filepath = os.path.join(app.config['PDF_DIR'], pi.excel_path)
    return send_file(filepath, as_attachment=True,
                     download_name=export_filenames.stored_pi_filename(pi, 'xlsx'))


@app.route('/pi/<int:pi_id>/advance-slip', methods=['GET', 'POST'])
@login_required
def advance_slip(pi_id):
    pi = PI.query.get_or_404(pi_id)
    require_pi_access(pi)
    slip = pi.advance_slip or {}
    if request.method == 'GET':
        return render_template('_advance_slip.html', pi=pi, slip=slip)
    payment_return_to = _payment_page_return_to(pi_id)

    def reject_submission(status, message):
        if payment_return_to:
            flash(message, 'danger')
            return redirect(payment_return_to)
        abort(status, description=message)

    if request.form.get('version', type=int) != pi.version:
        return reject_submission(409, '订单已更新，请重新打开水单窗口。')
    action = request.form.get('action', '')
    before = dict(slip)
    attachment = ''
    if action in ('approve', 'reject'):
        if not is_admin():
            abort(403)
        if slip.get('status') != 'pending':
            return reject_submission(409, '该申请已处理，请重新打开查看。')
        slip = dict(slip, status='approved' if action == 'approve' else 'rejected',
                    reviewed_by=get_current_user().username,
                    reviewed_at=datetime.utcnow().isoformat(timespec='seconds'))
    elif action == 'upload':
        if pi.shipping_completed or pi.actual_payment_complete or slip.get('status') in ('pending', 'approved'):
            return reject_submission(409, '订单已付清、已发货或已有待审/已批准水单，不能重复提交。')
        note = request.form.get('note', '').strip()
        if len(note) > 1000:
            return reject_submission(400, '备注不能超过1000字。')
        file = request.files.get('attachment')
        if not file or not file.filename:
            return reject_submission(400, '请上传水单图片。')
        file.stream.seek(0, os.SEEK_END)
        size = file.stream.tell()
        file.stream.seek(0)
        if size > 12 * 1024 * 1024:
            return reject_submission(400, '水单图片不能超过12MB。')
        attachment = _save_upload(file)
        if not attachment:
            return reject_submission(400, '请上传有效的 JPG、PNG、WebP 或 GIF 图片。')
        slip = dict(status='pending', attachment=attachment, note=note,
                    uploaded_by=get_current_user().username,
                    uploaded_at=datetime.utcnow().isoformat(timespec='seconds'))
        pi.advance_payment_required = True
    else:
        return reject_submission(400, '水单操作无效，请重新打开水单页面。')
    pi.advance_slip = slip
    _audit('update', 'pi', pi.id, '提前采购水单：' + action, before=before, after=slip)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        if attachment:
            _remove_upload(attachment)
        raise
    flash('水单已提交，等待管理员审批。' if action == 'upload' else
          ('已批准提前采购；实际回款付清后才能发货。' if action == 'approve' else '申请已拒绝，可补充资料后重新提交。'), 'success')
    return redirect(payment_return_to or (url_for('pi_list', payment_status='slip_pending') if action == 'upload' else url_for('pi_list')))


@app.route('/pi/<int:pi_id>/advance-slip/image')
@login_required
def advance_slip_image(pi_id):
    pi = PI.query.get_or_404(pi_id)
    require_pi_access(pi)
    filename = (pi.advance_slip or {}).get('attachment', '')
    if not filename or secure_filename(filename) != filename:
        abort(404)
    path = os.path.join(current_app.config['UPLOAD_DIR'], filename)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, conditional=True)


@app.route('/api/pi/<int:id>/payment-check', methods=['POST'])
@login_required
def payment_precheck(id):
    pi = PI.query.get_or_404(id)
    require_pi_access(pi)
    payload = request.get_json(silent=True) or {}
    reference = _normalize_payment_reference(payload.get('order_no', ''))
    duplicate = bool(reference and Payment.query.filter(
        Payment.deleted_at.is_(None), Payment.order_no_normalized == reference
    ).first())
    remaining = max(0, round(pi.grand_total - sum(p.amount for p in _active_payments(pi.id)), 2))
    response = jsonify(duplicate=duplicate, remaining=remaining)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/pi/<int:id>/toggle-paid', methods=['POST'])
@login_required
def pi_toggle_paid(id):
    pi = PI.query.get_or_404(id)
    require_pi_access(pi)
    payment_return_to = _payment_page_return_to(id)
    received_str = request.form.get('received_amount', '').strip()
    fee_str = request.form.get('fee', '0').strip()
    order_no = request.form.get('order_no', '').strip()
    payment_note = request.form.get('note', '').strip()
    received_on_text = request.form.get('received_on', '').strip()
    if not received_on_text:
        flash('请选择实际到账日期。', 'danger')
        return redirect(payment_return_to or url_for('pi_list'))
    try:
        received_on = date.fromisoformat(received_on_text)
    except ValueError:
        flash('实际到账日期格式不正确。', 'danger')
        return redirect(payment_return_to or url_for('pi_list'))

    if len(payment_note) > 200:
        flash('回款备注不能超过 200 个字符。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))
    order_no_normalized = _normalize_payment_reference(order_no)
    idempotency_key = request.form.get('idempotency_key', '').strip()
    receiving_account_id = request.form.get('receiving_account_id', type=int)
    receiving_account = db.session.get(Account, receiving_account_id) if receiving_account_id else None
    pi_currency = (pi.currency or 'USD').upper()
    try:
        amount = _nonnegative_float(received_str if received_str else pi.grand_total, '回款金额')
        fee = _nonnegative_float(fee_str if fee_str else 0, '手续费')
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))
    if amount <= 0:
        flash('回款金额必须大于 0。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))
    if not order_no:
        flash('请填写回款流水号（阿里巴巴信保、支付宝或微信订单号）。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))
    if not receiving_account:
        flash('请选择并确认实际到账账户。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))
    if (receiving_account.currency or 'USD').upper() != pi_currency:
        flash(f'到账账户币种必须与 PI 币种 {pi_currency} 一致。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))

    if not (16 <= len(idempotency_key) <= 64):
        flash('回款表单已过期，请刷新页面后重试。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))

    # Database-level uniqueness below is the final guard; this early check
    # provides a friendlier message and applies across every PI.
    existing = Payment.query.filter(Payment.deleted_at.is_(None)).filter(
        db.or_(Payment.order_no_normalized == order_no_normalized,
               Payment.idempotency_key == idempotency_key)
    ).first()
    if existing:
        flash(f'该回款流水号已记录在 PI #{existing.pi_id}，系统未重复入账。', 'warning')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))

    # Check total received won't exceed PI grand total (product + shipping)
    pi_grand_total = pi.grand_total
    current_received = sum(p.amount for p in _active_payments(pi.id))
    if current_received + amount > pi_grand_total:
        sym = currency_symbol(pi.currency)
        remaining = pi_grand_total - current_received
        flash(f'回款金额超过 PI 总额。剩余可收：{sym}{remaining:,.2f}（PI 总额：{sym}{pi_grand_total:,.2f}）', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))

    try:
        performance_snapshot = receipt_performance_snapshot(pi_currency, received_on)
    except Exception:
        app.logger.warning('Receipt performance reference retrieval failed', exc_info=True)
        flash('无法获取到账日期的业绩参考汇率，请稍后重试；本次回款尚未登记。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))

    attachment_file = request.files.get('attachment')
    if not attachment_file or not attachment_file.filename:
        flash('请上传回款凭证图片。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))
    try:
        attachment_file.stream.seek(0, os.SEEK_END)
        attachment_size = attachment_file.stream.tell()
        attachment_file.stream.seek(0)
    except (AttributeError, OSError):
        attachment_size = 0
    if attachment_size > 12 * 1024 * 1024:
        flash('回款凭证图片不能超过 12 MB。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))
    attachment_name = _save_upload(attachment_file)
    if not attachment_name:
        flash('回款凭证必须是有效的 JPG、PNG、WebP 或 GIF 图片。', 'danger')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))

    # Add payment record
    payment = Payment(
        pi_id=pi.id,
        amount=amount,
        fee=fee,
        order_no=order_no,
        order_no_normalized=order_no_normalized,
        idempotency_key=idempotency_key,
        receiving_account_id=receiving_account.id,
        receiving_account_name=receiving_account.name,
        receiving_account_currency=pi_currency,
        attachment=attachment_name,
        note=payment_note,
        **performance_snapshot,
    )
    db.session.add(payment)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        _remove_upload(attachment_name)
        flash('该回款流水号或本次提交已处理，系统未重复入账。', 'warning')
        return redirect(payment_return_to or request.referrer or url_for('pi_list'))

    try:
        # Amount + fee counts toward both paid status and the capped customer deal total.
        total_paid = _recalculate_pi_payments(pi)

        # Partial payments use each receipt's frozen performance rate;
        # customer deal credit remains capped at the invoiced total.
        customer = Customer.query.get(pi.customer_id)
        if customer:
            _recalculate_customer_deal(customer)

        db.session.add(FinanceReview(kind='payment', record_id=payment.id, occurred_on=received_on))
        _audit('create', 'finance_payment_date', payment.id, '登记实际到账日期', after={'received_on': received_on.isoformat()})
        _audit('create', 'payment', payment.id, f'在 {pi.pi_number} 登记回款：{order_no}',
               after=_snapshot(payment, ['pi_id', 'amount', 'fee', 'order_no', 'receiving_account_id',
                                         'receiving_account_name', 'receiving_account_currency',
                                         'attachment', 'created_at', 'performance_usd_rate', 'performance_date',
                                         'performance_reference_date', 'performance_source']))
        _record_customer_activity(pi.customer_id, 'payment_recorded',
                                  f'{pi.pi_number} · 实收 {pi_currency} {payment.amount:,.2f} · 到账日期 {received_on:%Y-%m-%d}',
                                  pi_id=pi.id)

        db.session.commit()
    except Exception:
        db.session.rollback()
        _remove_upload(attachment_name)
        raise

    # ── DingTalk 喜报 ──
    sym = currency_symbol(pi.currency)
    cust_name = pi.customer.name if pi.customer else '未知客户'
    sp_name = pi.salesperson or '未分配'
    status = '🎉 全额付清' if pi.paid else ('📥 部分付款' if pi.received_amount > 0 else '📝 首笔付款')
    ding_title = f'💰 回款喜报 — {cust_name}'
    ding_text = (
        f'## 💰 回款喜报\n\n'
        f'**客户：** {cust_name}\n\n'
        f'**PI单号：** {pi.pi_number}\n\n'
        f'**业务员：** {sp_name}\n\n'
        f'**本次收款：** {sym}{amount:,.2f}\n\n'
        f'**手续费：** {sym}{fee:,.2f}\n\n'
        f'**到账账户：** {receiving_account.name}（{pi_currency}）\n\n'
        f'**订单编号：** {order_no}\n\n'
        f'**累计已收：** {sym}{pi.received_amount:,.2f} / {sym}{pi.grand_total:,.2f}\n\n'
        f'**状态：** {status}\n\n'
        f'> {COMPANY_CONFIG["name"]}  \n'
        f'> {datetime.now().strftime("%Y-%m-%d %H:%M")}'
    )
    ding_settings = _load_settings()
    report_webhook = _dingtalk_report_webhook(sp_name, ding_settings)
    if report_webhook:
        _send_dingtalk(ding_title, ding_text, webhook=report_webhook)

    # ── DingTalk 待办 ──
    sp = Salesperson.query.filter_by(name=sp_name).first()
    dt_user_id = sp.dingtalk_user_id if sp else ''
    if dt_user_id and _setting_enabled(ding_settings, 'dingtalk_task_enabled'):
        task_subject = f'{sp_name} - {cust_name} - {sym}{pi.received_amount:,.2f}/{sym}{pi.grand_total:,.2f} {status}'
        task_desc = (
            f'**客户：** {cust_name}\n'
            f'**PI单号：** {pi.pi_number}\n'
            f'**业务员：** {sp_name}\n'
            f'**本次收款：** {sym}{amount:,.2f}（手续费 {sym}{fee:,.2f}）\n'
            f'**到账账户：** {receiving_account.name}（{pi_currency}）\n'
            f'**订单编号：** {order_no}\n'
            f'**累计已收：** {sym}{pi.received_amount:,.2f} / {sym}{pi.grand_total:,.2f}\n'
            f'**状态：** {status}\n'
        )
        if pi.notes:
            task_desc += f'\n**备注：** {pi.notes}\n'

        # Build executor list: salesperson first, then default executors
        import json as _json
        default_execs = _json.loads(ding_settings.get('dingtalk_default_executors', '[]'))
        executor_ids = [dt_user_id]
        for eid in default_execs:
            if eid != dt_user_id:
                executor_ids.append(eid)

        pdf_path = os.path.join(app.config['PDF_DIR'], pi.pdf_path) if pi.pdf_path else ''
        task_id = _dingtalk_create_task(executor_ids, task_subject, task_desc)

    remaining = max(0, pi.grand_total - total_paid)
    session['order_changed'] = pi.id
    flash(f'回款 {sym}{amount:,.2f}（手续费 {sym}{fee:,.2f}）已登记至“{receiving_account.name}”，剩余 {sym}{remaining:,.2f}。', 'success')
    return redirect(payment_return_to or request.referrer or url_for('pi_list'))

@app.route('/pi/<int:id>/payment/<int:pid>/delete', methods=['POST'])
@login_required
def payment_delete(id, pid):
    payment = Payment.query.get_or_404(pid)
    pi = PI.query.get_or_404(id)
    require_pi_access(pi)
    if payment.pi_id != pi.id:
        abort(404)
    if payment.deleted_at is not None:
        abort(404)
    if not is_admin():
        review = FinanceReview.query.filter_by(kind='payment', record_id=pid).first()
        if before_handover(payment, review and review.occurred_on, latest_handover(id)):
            abort(403, '转交前的回款仅管理员可删除。')
    if request.form.get('confirm_value', '').strip() != payment.order_no:
        flash('输入内容与回款流水号不一致，未执行删除。', 'danger')
        return redirect(request.referrer or url_for('pi_list'))
    before = _snapshot(payment, ['pi_id', 'amount', 'fee', 'order_no', 'receiving_account_id',
                                 'receiving_account_name', 'receiving_account_currency', 'attachment',
                                 'deleted_at'])
    payment.deleted_at = datetime.utcnow()
    _recalculate_pi_payments(pi)
    # Update customer
    customer = Customer.query.get(pi.customer_id)
    if customer:
        _recalculate_customer_deal(customer)
    _audit('soft_delete', 'payment', payment.id, f'将回款 {payment.order_no} 移入回收站', before=before,
           after=_snapshot(payment, ['pi_id', 'amount', 'fee', 'order_no', 'receiving_account_id',
                                     'receiving_account_name', 'receiving_account_currency', 'attachment',
                                     'deleted_at']))
    db.session.commit()
    session['order_changed'] = pi.id
    flash('回款已移入回收站；采购、装箱、报关和发货记录均未修改。', 'info')
    return redirect(request.referrer or url_for('pi_list'))


def _payment_edit_revision(payment, pi, review=None):
    if review is None:
        review = FinanceReview.query.filter_by(kind='payment', record_id=payment.id).first()
    state = _snapshot(payment, ['id', 'amount', 'fee', 'order_no', 'attachment', 'deleted_at',
                               'performance_date', 'performance_usd_rate', 'receiving_account_id',
                               'receiving_account_name', 'receiving_account_currency', 'note'])
    state.update(pi_version=pi.version, review_version=review.version if review else 0,
                 received_on=review.occurred_on if review else None)
    return hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()


def _payment_edit_new_archive_names(pi_id, filenames):
    """Remember receipt archive paths that did not exist before this edit."""
    names = set()
    for filename in filenames:
        if not filename or secure_filename(filename) != filename:
            continue
        path = os.path.join(current_app.config['UPLOAD_DIR'], filename)
        if not os.path.isfile(path):
            continue
        digest = hashlib.sha256()
        with open(path, 'rb') as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(chunk)
        name = 'order_{}_{}{}'.format(pi_id, digest.hexdigest(), os.path.splitext(filename)[1].lower())
        if not os.path.exists(os.path.join(current_app.config['UPLOAD_DIR'], name)):
            names.add(name)
    return names


def _cleanup_failed_payment_edit_uploads(attachment, archive_names):
    if attachment:
        _remove_upload(attachment)
    for name in archive_names:
        # Another successful request may have archived identical content meanwhile.
        if not CustomerFile.query.filter_by(stored_name=name).first():
            _remove_upload(name)


@app.route('/api/pi/<int:id>/payments/<int:pid>/edit', methods=['POST'])
@login_required
def payment_edit(id, pid):
    pi = PI.query.get_or_404(id)
    require_pi_access(pi)
    payment = Payment.query.filter_by(id=pid, pi_id=id).filter(Payment.deleted_at.is_(None)).first_or_404()
    data = request.form.to_dict() if request.mimetype == 'multipart/form-data' else request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify(error='修改参数格式无效。'), 400
    review = FinanceReview.query.filter_by(kind='payment', record_id=pid).first()
    cutoff = None if is_admin() else latest_handover(id)
    if before_handover(payment, review and review.occurred_on, cutoff):
        return jsonify(error='转交前的回款仅管理员可修改。'), 403
    if data.get('revision') != _payment_edit_revision(payment, pi, review):
        return jsonify(error='记录或订单已被修改，请刷新回款记录后重试。'), 409
    reason = str(data.get('reason') or '').strip()
    if not reason or len(reason) > 500:
        return jsonify(error='请填写修改原因，最多500字。'), 400
    try:
        amount = _nonnegative_float(data.get('amount', payment.amount), '回款金额')
        if amount <= 0 or abs(amount - round(amount, 2)) > 0.000001:
            raise ValueError('回款金额必须大于0，最多保留两位小数。')
        fee = _nonnegative_float(data.get('fee', payment.fee or 0), '手续费')
        if 'fee' in data and abs(fee - round(fee, 2)) > 0.000001:
            raise ValueError('手续费最多保留两位小数。')
        received_on = review.occurred_on if review else None
        if 'received_on' in data:
            received_on = date.fromisoformat(str(data.get('received_on') or ''))
        if before_handover(payment, received_on, cutoff):
            return jsonify(error='只有管理员可以将到账日期改到转交前。'), 403
        if received_on and received_on > (datetime.utcnow() + timedelta(hours=8)).date():
            raise ValueError('实际到账日期不能晚于今天。')
        order_no = str(data.get('order_no') or '').strip() if 'order_no' in data else (payment.order_no or '')
        if 'order_no' in data and (not order_no or len(order_no) > 200):
            raise ValueError('请填写回款流水号，最多200字。')
        note = str(data.get('note') or '').strip() if 'note' in data else (payment.note or '')
        if len(note) > 200:
            raise ValueError('备注最多200字。')
        account = None
        if 'receiving_account_id' in data:
            try:
                account_id = int(str(data.get('receiving_account_id') or ''))
            except (ValueError, TypeError):
                raise ValueError('请选择与订单币种一致的到账账户。')
            account = db.session.get(Account, account_id)
            if not account or (account.currency or 'USD').upper() != (pi.currency or 'USD').upper():
                raise ValueError('请选择与订单币种一致的到账账户。')
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc) or '请填写有效金额和实际到账日期。'), 400
    normalized_reference = _normalize_payment_reference(order_no)
    if normalized_reference and Payment.query.filter(Payment.deleted_at.is_(None), Payment.id != pid,
            Payment.order_no_normalized == normalized_reference).first():
        return jsonify(error='该回款流水号已登记，请核对后再保存。'), 400
    other_received = sum(p.amount for p in _active_payments(pi.id) if p.id != pid)
    if round(other_received + amount, 2) > round(pi.grand_total, 2):
        return jsonify(error='修改后累计实收不能超过订单总金额。'), 400
    fields = ['amount', 'fee', 'order_no', 'note', 'receiving_account_id', 'receiving_account_name',
              'receiving_account_currency', 'attachment', 'created_at', 'performance_usd_rate',
              'performance_date', 'performance_reference_date', 'performance_source']
    before = _snapshot(payment, fields)
    before.update(received_on=review.occurred_on if review else None,
                  finance_checked=bool(review and review.checked), pi_paid=pi.paid)
    # Notes/receipt-only edits do not fetch or change a frozen performance rate.
    # A legacy receipt without an actual date keeps its registration-date fallback.
    performance_day = received_on or (payment.created_at + timedelta(hours=8)).date()
    financial_changed = (amount != payment.amount or fee != (payment.fee or 0)
                         or ('received_on' in data and received_on != (review.occurred_on if review else None)))
    try:
        snapshot = (receipt_performance_snapshot(pi.currency, performance_day)
                    if financial_changed and (payment.performance_date != performance_day or not payment.performance_usd_rate)
                    else None)
    except Exception:
        return jsonify(error='无法获取到账日期的业绩参考汇率，修改尚未保存，请稍后重试。'), 503
    new_attachment = ''
    new_archive_names = set()
    attachment_file = request.files.get('attachment')
    if attachment_file and attachment_file.filename:
        try:
            attachment_file.stream.seek(0, os.SEEK_END)
            attachment_size = attachment_file.stream.tell()
            attachment_file.stream.seek(0)
        except (AttributeError, OSError):
            return jsonify(error='无法读取回款凭证图片，请重新选择。'), 400
        if attachment_size <= 0 or attachment_size > 12 * 1024 * 1024:
            return jsonify(error='回款凭证图片不能为空，单张最大12 MB。'), 400
    try:
        if attachment_file and attachment_file.filename:
            new_attachment = _save_upload(attachment_file)
            if not new_attachment:
                return jsonify(error='请上传有效的 JPG、PNG、WebP 或 GIF 凭证图片。'), 400
            new_archive_names = _payment_edit_new_archive_names(pi.id, [payment.attachment, new_attachment])
            # Archive the original before replacing the active receipt. Never delete it:
            # historical audit entries must continue to open the original evidence.
            with db.session.no_autoflush:
                order_archive.sync_order_files(db.session, pi)
        payment.amount = round(amount, 2)
        if 'fee' in data:
            payment.fee = round(fee, 2)
        if 'order_no' in data:
            payment.order_no = order_no
            payment.order_no_normalized = normalized_reference or None
        if 'note' in data:
            payment.note = note
        if account:
            payment.receiving_account_id = account.id
            payment.receiving_account_name = account.name
            payment.receiving_account_currency = (account.currency or 'USD').upper()
        if new_attachment:
            payment.attachment = new_attachment
        if snapshot:
            for key, value in snapshot.items():
                setattr(payment, key, value)
        if not review:
            review = FinanceReview(kind='payment', record_id=pid)
            db.session.add(review)
        review.occurred_on = received_on
        review.checked = False
        review.checked_by = ''
        review.checked_at = None
        review.source_signature = ''
        _recalculate_pi_payments(pi)
        if pi.customer:
            _recalculate_customer_deal(pi.customer)
        after = _snapshot(payment, fields)
        after.update(received_on=received_on, finance_checked=False, pi_paid=pi.paid,
                     change_reason=reason, shipping_payment_shortfall=pi.shipping_payment_shortfall)
        _audit('update', 'payment', pid, f'修改 {pi.pi_number} 回款记录', before=before, after=after)
        db.session.commit()
    except (StaleDataError, IntegrityError):
        db.session.rollback()
        _cleanup_failed_payment_edit_uploads(new_attachment, new_archive_names)
        return jsonify(error='记录已被其他人修改，请刷新后重试。'), 409
    except Exception:
        db.session.rollback()
        _cleanup_failed_payment_edit_uploads(new_attachment, new_archive_names)
        current_app.logger.exception('Unable to save payment edit')
        return jsonify(error='回款修改保存失败，原记录未更改，请稍后重试。'), 500
    return jsonify(success=True, shipping_payment_shortfall=pi.shipping_payment_shortfall,
                   message='已保存。已发货但回款未付清，请及时核对；原发货记录已保留。'
                   if pi.shipping_payment_shortfall else '回款修改已生效，相关统计已更新。')


@app.route('/api/pi/<int:id>/payments')
@login_required
def api_pi_payments(id):
    pi = PI.query.get_or_404(id)
    require_pi_access(pi)
    grand_total = pi.grand_total
    payments = _active_payments(pi.id)
    default_account_id = None
    for payment in reversed(payments):
        if not payment.receiving_account_id:
            continue
        account = db.session.get(Account, payment.receiving_account_id)
        if account and (account.currency or 'USD').upper() == (pi.currency or 'USD').upper():
            default_account_id = account.id
            break
    if default_account_id is None:
        matching_account = _matching_account_for_pi(pi)
        default_account_id = matching_account.id if matching_account else None
    edit_events = {}
    payment_ids = [p.id for p in payments]
    if payment_ids:
        logs = AuditLog.query.filter(AuditLog.entity_type == 'payment', AuditLog.action == 'update',
                                     AuditLog.entity_id.in_(payment_ids)).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).all()
        for log in logs:
            try:
                before, after = json.loads(log.before_json or '{}'), json.loads(log.after_json or '{}')
            except ValueError:
                continue
            if not isinstance(before, dict) or not isinstance(after, dict) or not after.get('change_reason'):
                continue
            change_labels = [('amount', '实收金额'), ('received_on', '实际到账日期'),
                ('order_no', '回款流水号'), ('fee', '手续费'),
                ('receiving_account_name', '到账账户'), ('receiving_account_currency', '账户币种'),
                ('note', '备注'), ('performance_usd_rate', '业绩折美元汇率'),
                ('performance_reference_date', '汇率参考日期'), ('performance_source', '汇率来源')]
            changes = [dict(label=label, before=before.get(key), after=after.get(key))
                       for key, label in change_labels if before.get(key) != after.get(key)]
            attachment_changed = before.get('attachment') != after.get('attachment')
            edit_events.setdefault(log.entity_id, []).append(dict(actor=log.username,
                time=(log.created_at + timedelta(hours=8)).strftime('%Y-%m-%d %H:%M'),
                reason=after['change_reason'], before_amount=before.get('amount'), after_amount=after.get('amount'),
                before_date=before.get('received_on'), after_date=after.get('received_on'), changes=changes,
                before_attachment_url=(url_for('payment_attachment', id=log.entity_id, edit_id=log.id, version='before')
                                       if attachment_changed and before.get('attachment') else ''),
                after_attachment_url=(url_for('payment_attachment', id=log.entity_id, edit_id=log.id, version='after')
                                      if attachment_changed and after.get('attachment') else '')))
    receiving_accounts = [dict(id=account.id, name=account.name, currency=(account.currency or 'USD').upper())
                          for account in Account.query.order_by(Account.name, Account.id).all()
                          if (account.currency or 'USD').upper() == (pi.currency or 'USD').upper()]
    cutoff = None if is_admin() else latest_handover(id)
    history = []
    for payment in payments:
        row = payment.to_dict()
        received = date.fromisoformat(row['received_on']) if row['received_on'] else None
        row.update(can_modify=not before_handover(payment, received, cutoff),
                   revision=_payment_edit_revision(payment, pi), edits=edit_events.get(payment.id, []))
        history.append(row)
    response = jsonify({
        'pi_number': pi.pi_number,
        'currency': pi.currency or 'USD',
        'total_amount': pi.total_amount,
        'product_subtotal': pi.product_subtotal,
        'grand_total': grand_total,
        'received': pi.received_amount or 0,
        'paid': pi.paid,
        'default_account_id': default_account_id,
        'receiving_accounts': receiving_accounts,
        'shipping_completed': bool(pi.shipping_completed),
        'shipping_has_records': bool(pi.shipping_completed or pi.shipped_batch_count),
        'shipping_payment_shortfall': pi.shipping_payment_shortfall,
        'payments': history
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/payments/<int:id>/attachment')
@login_required
def payment_attachment(id):
    """Serve a payment receipt only to users who may access its PI."""
    payment = Payment.query.get_or_404(id)
    if payment.deleted_at is not None:
        abort(404)
    pi = PI.query.get_or_404(payment.pi_id)
    require_pi_access(pi)
    attachment = payment.attachment
    if 'edit_id' in request.args:
        log = AuditLog.query.filter_by(id=request.args.get('edit_id', type=int), entity_type='payment',
                                      entity_id=payment.id, action='update').first()
        version = request.args.get('version')
        if not log or version not in ('before', 'after'):
            abort(404)
        try:
            after = json.loads(log.after_json or '{}')
            snapshot = json.loads(log.before_json or '{}') if version == 'before' else after
        except (ValueError, TypeError):
            abort(404)
        if not isinstance(after, dict) or not after.get('change_reason') or not isinstance(snapshot, dict):
            abort(404)
        attachment = snapshot.get('attachment')
    elif 'version' in request.args:
        abort(404)
    safe_name = secure_filename(attachment or '')
    if not safe_name or safe_name != attachment:
        abort(404)
    filepath = os.path.join(current_app.config['UPLOAD_DIR'], safe_name)
    if not os.path.isfile(filepath):
        abort(404)
    if request.args.get('thumbnail') == '1':
        return send_file(_ensure_product_thumbnail(safe_name, filepath), conditional=True)
    extension = os.path.splitext(safe_name)[1].lower()
    return send_file(
        filepath,
        conditional=True,
        download_name=f'{secure_filename(pi.pi_number) or "PI"}-回款凭证{extension}',
    )


@app.route('/api/pi/<int:id>/customs-declaration', methods=['GET', 'POST'])
@login_required
def api_pi_customs_declaration(id):
    """Read or update whether a PI requires a customs declaration."""
    pi = PI.query.get_or_404(id)
    require_pi_access(pi)

    if request.method == 'GET':
        return jsonify({
            'success': True,
            'pi_number': pi.pi_number,
            'customs_required': pi.customs_required,
            'packing_hint': _customs_packing_hint(pi),
            'freight_forwarder': pi.freight_forwarder or '',
            'no_expenses': bool(pi.dispatch_no_expenses),
            'note': pi.customs_note or '',
            'recorded_at': (
                pi.customs_recorded_at.strftime('%Y-%m-%d %H:%M')
                if pi.customs_recorded_at else ''
            ),
            'recorded_by': pi.customs_recorded_by or '',
        })

    payload = request.get_json(silent=True) or request.form
    raw_required = payload.get('customs_required')
    if raw_required is True or str(raw_required).strip().lower() in {'true', '1'}:
        customs_required = True
    elif raw_required is False or str(raw_required).strip().lower() in {'false', '0'}:
        customs_required = False
    else:
        return jsonify({'success': False, 'error': '请选择需要报关或无需报关。'}), 400

    try:
        forwarder = _managed_field_value('freight_forwarder', payload.get('freight_forwarder'), pi.freight_forwarder)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    if not forwarder or len(forwarder) > 200:
        return jsonify({'success': False, 'error': '请选择货代。'}), 400

    note = str(payload.get('note') or '').strip()
    if len(note) > 500:
        return jsonify({'success': False, 'error': '备注不能超过 500 个字符。'}), 400

    fields = [
        'customs_required', 'customs_note', 'freight_forwarder', 'dispatch_no_expenses',
        'customs_recorded_at', 'customs_recorded_by',
    ]
    before = _snapshot(pi, fields)
    if payload.get('no_expenses') is True and pi.expenses:
        return jsonify({'success': False, 'error': '已有费用记录，不能同时标记无费用。'}), 400
    pi.dispatch_no_expenses = payload.get('no_expenses') is True
    pi.freight_forwarder = forwarder
    pi.customs_required = customs_required
    pi.customs_note = note
    pi.customs_recorded_at = datetime.utcnow()
    pi.customs_recorded_by = get_current_user().username
    label = '需要报关' if customs_required else '无需报关'
    _audit(
        'update', 'pi', pi.id,
        f'更新 PI {pi.pi_number} 报关记录：{label}',
        before=before,
        after=_snapshot(pi, fields),
    )
    try:
        db.session.commit()
    except StaleDataError:
        db.session.rollback()
        return jsonify({
            'success': False,
            'error': '这份 PI 刚被其他人更新，请刷新页面后重试。',
        }), 409

    return jsonify({
        'success': True,
        'pi_number': pi.pi_number,
        'customs_required': pi.customs_required,
            'freight_forwarder': pi.freight_forwarder or '',
            'no_expenses': bool(pi.dispatch_no_expenses),
        'note': pi.customs_note or '',
        'recorded_at': pi.customs_recorded_at.strftime('%Y-%m-%d %H:%M'),
        'recorded_by': pi.customs_recorded_by,
        'label': label,
    })


@app.route('/pi/<int:id>/delete', methods=['POST'])
@login_required
def pi_delete(id):
    pi = PI.query.get_or_404(id)
    require_pi_access(pi)
    if request.form.get('confirm_value', '').strip() != pi.pi_number:
        flash('输入内容与 PI 编号不一致，未执行删除。', 'danger')
        return redirect(request.referrer or url_for('pi_list'))
    before = _snapshot(pi, ['pi_number', 'customer_id', 'salesperson', 'total_amount', 'received_amount', 'deleted_at'])
    pi.deleted_at = datetime.utcnow()
    pi.version = (pi.version or 1) + 1
    _audit('soft_delete', 'pi', pi.id, f'将 PI {pi.pi_number} 移入回收站', before=before,
           after=_snapshot(pi, ['pi_number', 'customer_id', 'salesperson', 'total_amount', 'received_amount', 'deleted_at']))
    db.session.commit()
    session['order_changed'] = pi.id
    flash('PI 已移入回收站。', 'success')
    return redirect(_order_list_return('pi_list') or url_for('pi_list'))


@app.route('/pi/<int:id>/copy', methods=['POST'])
@login_required
def pi_copy(id):
    """Copy a PI: same info, new date and PI number."""
    original = PI.query.options(
        joinedload(PI.items).joinedload(PIItem.product)
    ).get_or_404(id)
    require_pi_access(original)
    if not currency_allowed(original.currency):
        flash('原订单币种已停用，请先启用该币种再复制为新 PI。','danger')
        return redirect(url_for('pi_list'))

    # Generate new PI number with today's date
    pi_number = _generate_pi_number()

    # Create new PI with same data
    new_pi = PI(
        pi_number=pi_number,
        customer_id=original.customer_id,
        contact_snapshot=dict(original.contact_info),
        issue_date=date.today(),
        payment_terms=original.payment_terms,
        price_terms=original.price_terms,
        delivery_time=original.delivery_time,
        bank_info=original.bank_info,
        bank_receiving_account_id=original.bank_receiving_account_id,
        salesperson=original.salesperson,
        currency=original.currency or 'USD',
        exchange_rate=_pi_exchange_rate(original),
        eur_usd_rate=original.eur_usd_rate, eur_rmb_rate=original.eur_rmb_rate,
        currency_usd_rate=original.currency_usd_rate, currency_rmb_rate=original.currency_rmb_rate,
        fx_reference_date=original.fx_reference_date, fx_source=original.fx_source,
        company=original.company or 'klista',
        total_amount=original.total_amount,
        customer_adjustments=copy.deepcopy(original.customer_adjustments),
        shipping_cost=original.shipping_cost or 0.0,
        shipping_note=original.shipping_note or '',
        shipping_note_en=original.shipping_note_en or '',
        shipping_address=original.shipping_address or '',
        notes=original.notes,
    )
    for field in BANK_SNAPSHOT_FIELDS:
        setattr(new_pi, field, getattr(original, field, '') or '')
    db.session.add(new_pi)
    db.session.flush()  # Get new_pi.id

    # Copy all PI items
    for item in original.items:
        new_item = PIItem(
            pi_id=new_pi.id,
            product_id=item.product_id,
            name_override=item.name_override,
            spec_override=item.spec_override,
            code_override=item.code_override,
            image_override=item.image_override,
            sort_order=item.sort_order,
            unit_weight_kg=item.unit_weight_kg,
            quantity=item.quantity,
            unit_price=item.unit_price,
            amount=item.amount,
        )
        db.session.add(new_item)

    db.session.flush()

    # Generate the saved files through the export workbench renderer.
    try:
        pdf_filename, excel_filename = _generate_default_pi_documents(new_pi)
        new_pi.pdf_path = pdf_filename
        new_pi.excel_path = excel_filename
    except Exception as e:
        db.session.rollback()
        flash(f'生成 PDF 失败：{str(e)}', 'danger')
        return redirect(url_for('pi_list'))

    _audit('create', 'pi', new_pi.id, f'复制 PI：{original.pi_number} → {new_pi.pi_number}',
           after=_snapshot(new_pi, ['pi_number', 'customer_id', 'salesperson', 'currency', 'total_amount', 'shipping_cost']))
    _record_customer_activity(new_pi.customer_id, 'pi_created',
                              f'{new_pi.pi_number} 由 {original.pi_number} 复制生成', pi_id=new_pi.id)
    db.session.commit()
    session['order_changed'] = new_pi.id
    flash(f'已从 {original.pi_number} 复制生成 {pi_number}，现在可以编辑。', 'success')
    return redirect(url_for('pi_edit', id=new_pi.id, return_to=_order_list_return('pi_list')))


def _preload_products(pi):
    preload = []
    pi_rate = _pi_exchange_rate(pi)
    for item in pi.items:
        prod = item.product
        if prod:
            price_usd = currency_to_usd(pi, item.unit_price)
            preload.append({'id': -item.id, 'productId': prod.id, 'itemId': item.id, 'name': item.display_name, 'code': item.display_code,
                            'originalCode': prod.product_code or '',
                            'originalName': prod.name, 'originalSpec': prod.specification or '',
                            'spec': item.display_specification, 'price': item.unit_price,
                            'price_usd': price_usd, 'unitWeight': item.unit_weight_kg,
                            'img': item.display_image or '', 'originalImage': prod.image or '',
                            'imageSource': item.image_override or '', 'imageMode': 'clear' if item.image_override == '' else 'keep', 'qty': item.quantity})
    return preload


def _pi_downstream_impact(pi):
    """Summarize records that make structural PI edits business-sensitive."""
    payment_count = Payment.query.filter_by(pi_id=pi.id).filter(
        Payment.deleted_at.is_(None)
    ).count()
    procurements = Procurement.query.filter_by(pi_id=pi.id).all()
    supplier_count = len({row.supplier_id for row in procurements if row.supplier_id})
    packing_list = PackingList.query.filter_by(pi_id=pi.id).first()
    box_count = 0
    packing_item_count = 0
    if packing_list:
        box_count = sum(
            max(int(box.carton_count or 1), 1) for box in packing_list.boxes
        )
        packing_item_count = PackingItem.query.join(PackingBox).filter(
            PackingBox.packing_list_id == packing_list.id
        ).count()
    customs_recorded = pi.customs_required is not None
    has_downstream = bool(
        payment_count or procurements or packing_list
        or customs_recorded or pi.shipping_completed
    )
    return {
        'has_downstream': has_downstream,
        'payment_count': payment_count,
        'procurement_count': len(procurements),
        'supplier_count': supplier_count,
        'packing_exists': bool(packing_list),
        'packing_status': packing_list.status if packing_list else '',
        'box_count': box_count,
        'packing_item_count': packing_item_count,
        'customs_recorded': customs_recorded,
        'customs_label': (
            '需要报关' if pi.customs_required is True
            else ('无需报关' if pi.customs_required is False else '')
        ),
        'shipping_completed': bool(pi.shipping_completed),
    }


def _pi_item_usage(pi):
    """Return purchased and packed quantities keyed by the stable PI item id."""
    usage = {
        item.id: {'procured': 0, 'packed': 0}
        for item in pi.items
    }
    procurement_rows = db.session.query(
        Procurement.pi_item_id, func.sum(Procurement.quantity)
    ).filter(Procurement.pi_id == pi.id).group_by(Procurement.pi_item_id).all()
    for item_id, quantity in procurement_rows:
        usage.setdefault(item_id, {'procured': 0, 'packed': 0})['procured'] = int(quantity or 0)

    packing_rows = db.session.query(
        PackingItem.pi_item_id, func.sum(PackingItem.quantity)
    ).join(PackingBox, PackingItem.packing_box_id == PackingBox.id).join(
        PackingList, PackingBox.packing_list_id == PackingList.id
    ).filter(PackingList.pi_id == pi.id).group_by(PackingItem.pi_item_id).all()
    for item_id, quantity in packing_rows:
        usage.setdefault(item_id, {'procured': 0, 'packed': 0})['packed'] = int(quantity or 0)
    return usage


def _match_pi_rows(pi, selected_items):
    existing = {item.id: item for item in pi.items}
    used = set()
    pairs = []
    for row in selected_items:
        item_id = row.get('item_id')
        item = existing.get(item_id) if item_id else None
        if item_id and (item is None or item.product_id != row['product'].id or item_id in used):
            abort(400, description='PI 明细标识无效，请刷新页面。')
        if not item_id and not row.get('explicit_row'):
            item = next((i for i in pi.items if i.product_id == row['product'].id and i.id not in used), None)
        if item is not None:
            used.add(item.id)
        pairs.append((row, item))
    return pairs, [item for item in pi.items if item.id not in used]


def _pi_structural_changes(pi, *, customer_id, salesperson, currency,
                           exchange_rate, company, issue_date, shipping_cost,
                           selected_items):
    """Describe submitted changes that can affect downstream business records."""
    changes = []
    scalar_values = (
        ('客户', pi.customer_id, customer_id),
        ('业务员', pi.salesperson or '', salesperson or ''),
        ('币种', (pi.currency or 'USD').upper(), currency.upper()),
        ('本单业务汇率', float(pi.exchange_rate or 0), float(exchange_rate)),
        ('公司模板', pi.company or 'klista', company or 'klista'),
        ('开单日期', pi.issue_date, issue_date),
        ('客户费用/折扣', float(pi.shipping_cost or 0), float(shipping_cost)),
    )
    for label, old_value, new_value in scalar_values:
        if isinstance(old_value, float) or isinstance(new_value, float):
            different = abs(float(old_value) - float(new_value)) > 0.00005
        else:
            different = old_value != new_value
        if different:
            changes.append(label)

    pairs, removed_items = _match_pi_rows(pi, selected_items)
    added = [row['product'].name for row, item in pairs if item is None]
    removed = [item.display_name for item in removed_items]
    modified = []
    for submitted, item in pairs:
        if item is None:
            continue
        product_id = item.product_id
        if not submitted:
            continue
        details = []
        if int(item.quantity or 0) != int(submitted['quantity']):
            details.append('数量')
        if abs(float(item.unit_price or 0) - float(submitted['unit_price'])) > 0.005:
            details.append('单价')
        if submitted.get('name_override') is not None and submitted['name_override'] != item.display_name:
            details.append('品名')
        if submitted.get('spec_override') is not None and submitted['spec_override'] != item.display_specification:
            details.append('规格')
        if submitted.get('code_override') is not None and submitted['code_override'] != item.display_code:
            details.append('编码')
        image_mode = submitted.get('image_mode', 'keep')
        if submitted.get('image_file') or (image_mode == 'clear' and item.display_image) or (image_mode == 'catalog' and item.image_override is not None) or (submitted.get('image_source') and submitted['image_source'] != item.display_image):
            details.append('图片')
        if details:
            modified.append(
                f"{item.product.name if item.product else product_id}（{'、'.join(details)}）"
            )
    if added:
        changes.append(f"新增产品：{'、'.join(added[:5])}")
    if removed:
        changes.append(f"移除产品：{'、'.join(removed[:5])}")
    if modified:
        changes.append(f"修改产品：{'、'.join(modified[:5])}")

    submitted_total = round(sum(row['amount'] for row in selected_items), 2)
    if abs(float(pi.total_amount or 0) - submitted_total) > 0.005 and not any(
        label.startswith(('新增产品：', '移除产品：', '修改产品：')) for label in changes
    ):
        changes.append('产品小计')
    return changes


def _validate_pi_item_reconciliation(pi, selected_items):
    """Block item changes that would invalidate existing purchase/packing rows."""
    usage = _pi_item_usage(pi)
    pairs, removed = _match_pi_rows(pi, selected_items)
    submitted_by_item = {item.id: row for row, item in pairs if item is not None}
    errors = []
    for item in pi.items:
        submitted = submitted_by_item.get(item.id)
        item_usage = usage.get(item.id, {'procured': 0, 'packed': 0})
        product_name = item.product.name if item.product else str(item.product_id)
        if not submitted:
            references = []
            if item_usage['procured']:
                references.append(f"已采购 {item_usage['procured']}")
            if item_usage['packed']:
                references.append(f"已装箱 {item_usage['packed']}")
            if references:
                errors.append(f"{product_name} 不能移除（{'，'.join(references)}）")
            continue
        submitted_quantity = int(submitted['quantity'])
        if item_usage['procured'] > submitted_quantity:
            errors.append(
                f"{product_name} 的 PI 数量不能低于已采购数量 {item_usage['procured']}"
            )
        if item_usage['packed'] > submitted_quantity:
            errors.append(
                f"{product_name} 的 PI 数量不能低于已装箱数量 {item_usage['packed']}"
            )
    return errors


def _reconcile_pi_items(pi, selected_items):
    """Update PI items in place so downstream foreign keys remain valid."""
    pairs, removed = _match_pi_rows(pi, selected_items)
    for position, (submitted, item) in enumerate(pairs):
        if item is None:
            item = PIItem(product_id=submitted['product'].id, unit_weight_kg=submitted['unit_weight_kg'])
            pi.items.append(item)
        item.sort_order = position
        if submitted.get('name_override') is not None:
            item.name_override = submitted['name_override']
        if submitted.get('spec_override') is not None:
            item.spec_override = submitted['spec_override']
        if submitted.get('code_override') is not None:
            item.code_override = submitted['code_override']
        _apply_pi_item_image(item, submitted)
        if submitted.get('weight_submitted'):
            item.unit_weight_kg = submitted['unit_weight_kg']
        item.quantity = submitted['quantity']
        item.unit_price = submitted['unit_price']
        item.amount = submitted['amount']
    for item in removed:
        pi.items.remove(item)


@app.route('/pi/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def pi_edit(id):
    return_to = _packing_return_to_pi_list(id)
    edit_url = url_for('pi_edit', id=id, return_to=return_to)
    pi = PI.query.options(
        joinedload(PI.customer),
        joinedload(PI.items).joinedload(PIItem.product),
    ).get_or_404(id)
    require_pi_access(pi)
    customers = filter_by_user(Customer.query, Customer, 'salesperson').order_by(Customer.name).all()
    # Map existing items: product_id -> {quantity, selected}
    existing_items = {item.product_id: item.quantity for item in pi.items}
    preload = _preload_products(pi)
    downstream_impact = _pi_downstream_impact(pi)

    def render_edit_page():
        current_version = pi.version or 1
        export_url = (url_for('online_office.index', pi_id=pi.id, source_version=current_version)
                      if online_office_enabled() else url_for('pi_export', id=pi.id))
        show_export_prompt = request.method == 'GET' and request.args.get('saved_version', type=int) == current_version
        response = make_response(render_template(
            'pi_edit.html', pi=pi, customers=customers, return_to=return_to,
            source_options=_field_options('customer_source'),
            existing_items=existing_items, preload_products=preload,
            downstream_impact=downstream_impact,
            export_url=export_url, show_export_prompt=show_export_prompt,
        ))
        response.headers['Cache-Control'] = 'no-store'
        return response

    if request.method == 'POST':
        if _submitted_version(pi) != (pi.version or 1):
            db.session.rollback()
            flash('该 PI 已被其他人修改，已重新加载最新版本，请核对后再次提交。', 'warning')
            return redirect(edit_url)
        before = _snapshot(pi, ['pi_number', 'customer_id', 'contact_snapshot', 'issue_date', 'salesperson', 'currency', 'exchange_rate', 'eur_usd_rate', 'eur_rmb_rate', 'currency_usd_rate', 'currency_rmb_rate', 'fx_reference_date', 'fx_source', 'company', 'total_amount', 'shipping_cost', 'shipping_note', 'shipping_note_en', 'customer_adjustments', 'payment_terms', 'price_terms', 'delivery_time', 'bank_info', 'bank_receiving_account_id', *BANK_SNAPSHOT_FIELDS, 'notes', 'version'])
        before['items'] = [item.to_dict() for item in pi.items]
        old_customer_id = pi.customer_id
        customer_id = request.form.get('customer_id', type=int)
        salesperson = request.form.get('salesperson', '').strip()
        payment_terms = request.form.get('payment_terms', '').strip()
        try:
            price_terms = _selectable_or_manual_field(
                'price_terms', request.form.get('price_terms', '')
            )
            delivery_time = _selectable_or_manual_field(
                'delivery_time', request.form.get('delivery_time', '')
            )
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(edit_url)
        bank_info = request.form.get('bank_info', '').strip()
        notes = request.form.get('notes', '').strip()
        issue_date_str = request.form.get('issue_date', '').strip()
        currency = request.form.get('currency', 'USD').strip()
        try:
            eur_snapshot = _eur_snapshot(request.form, currency, pi)
        except (ValueError, TypeError) as exc:
            flash(str(exc), 'danger')
            return redirect(edit_url)
        try:
            business_exchange_rate = _nonnegative_float(
                request.form.get('exchange_rate', str(_pi_exchange_rate(pi))),
                '本单业务汇率',
            )
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(edit_url)
        if business_exchange_rate <= 0:
            flash('本单业务汇率必须大于 0。', 'danger')
            return redirect(edit_url)
        company = request.form.get('company', 'klista').strip()
        account_id = request.form.get('account_id', type=int)
        selected_account = db.session.get(Account, account_id) if account_id else None
        if not is_admin():
            if selected_account:
                currency = selected_account.currency or pi.currency or 'USD'
                company = pi.company if pi.company in selected_account.brands else selected_account.primary_brand
            else:
                currency = pi.currency or 'USD'
                company = pi.company or 'klista'
        try:
            eur_snapshot = _eur_snapshot(request.form, currency, pi)
        except (ValueError, TypeError) as exc:
            flash(str(exc), 'danger')
            return render_edit_page()
        if selected_account and selected_account.currency != currency:
            flash('收款账户币种必须与 PI 一致。', 'danger')
            return render_edit_page()
        if not currency_allowed(currency, pi.currency) or company not in {'klista', 'qisuo'}:
            abort(400)

        if not customer_id:
            flash('请选择客户。', 'danger')
            return render_edit_page()

        customer = Customer.query.get_or_404(customer_id)
        require_customer_access(customer)
        try:
            contact_snapshot = _pi_contact_selection(customer, pi)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return render_edit_page()
        if not is_admin():
            salesperson = current_salesperson_name()

        if not salesperson:
            flash('请选择业务员。', 'danger')
            return render_edit_page()

        shipping_address = request.form.get('shipping_address', '').strip()
        try:
            shipping_cost = _customer_adjustment_amount(
                request.form.get('shipping_cost', '0'),
                request.form.get('adjustment_operation', ''),
            )
            shipping_note = _managed_field_value(
                'shipping_note', request.form.get('shipping_note', ''), pi.shipping_note
            )
            shipping_note_en = _managed_field_english(
                'shipping_note', request.form.get('shipping_note', ''),
                pi.shipping_note, pi.shipping_note_en,
            )
            _require_customer_adjustment_type(shipping_cost, shipping_note)
            customer_adjustments = _parse_customer_adjustments(request.form, pi if 'pi' in locals() else None)
            if customer_adjustments is not None:
                shipping_cost = round(sum(row['amount'] for row in customer_adjustments), 2)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(edit_url)

        try:
            issue_date = datetime.strptime(issue_date_str, '%Y-%m-%d').date() if issue_date_str else pi.issue_date
        except ValueError:
            issue_date = pi.issue_date

        selected_items, total_amount = _submitted_pi_items(
            request.form,
            allow_inactive_ids=set(existing_items),
            allowed_image_sources={item.image_override for item in pi.items if item.image_override},
        )

        if not selected_items:
            flash('请至少选择一个产品。', 'danger')
            return render_edit_page()

        structural_changes = _pi_structural_changes(
            pi,
            customer_id=customer_id,
            salesperson=salesperson,
            currency=currency,
            exchange_rate=business_exchange_rate,
            company=company,
            issue_date=issue_date,
            shipping_cost=shipping_cost,
            selected_items=selected_items,
        )
        for rate_key in ('eur_usd_rate', 'eur_rmb_rate', 'currency_usd_rate', 'currency_rmb_rate'):
            if getattr(pi, rate_key) != eur_snapshot[rate_key]:
                structural_changes.append('本单兑美元汇率' if rate_key.endswith('usd_rate') else '本单兑人民币汇率')
        if downstream_impact['has_downstream'] and structural_changes:
            if not is_admin():
                flash(
                    '该 PI 已有下游业务记录，业务员只能修改备注、地址、条款等非结构信息。',
                    'danger',
                )
                return redirect(edit_url)
            unlock_confirmed = request.form.get('downstream_unlock') == '1'
            change_reason = request.form.get('downstream_change_reason', '').strip()
            if not unlock_confirmed or len(change_reason) < 5:
                flash('请确认下游影响，并填写至少 5 个字符的修改原因。', 'danger')
                return redirect(edit_url)
        else:
            change_reason = ''

        item_errors = _validate_pi_item_reconciliation(pi, selected_items)
        if item_errors:
            flash('；'.join(item_errors[:5]), 'danger')
            return redirect(edit_url)
        if (
            downstream_impact['payment_count']
            and (pi.currency or 'USD').upper() != currency.upper()
        ):
            flash('该 PI 已有回款记录，不能修改币种；请先按业务流程处理原回款记录。', 'danger')
            return redirect(edit_url)

        # Update PI record
        pi.contact_snapshot = contact_snapshot
        pi.customer_id = customer_id
        record_handover(pi, salesperson)
        pi.salesperson = salesperson
        pi.currency = currency
        pi.exchange_rate = business_exchange_rate
        for key, value in eur_snapshot.items():
            setattr(pi, key, value)
        pi.company = company
        pi.issue_date = issue_date
        pi.payment_terms = payment_terms or '100% TT before shipment'
        pi.price_terms = price_terms
        pi.delivery_time = delivery_time
        _apply_bank_snapshot(
            pi, selected_account, bank_info, preserve_existing=not selected_account
        )
        total_amount = round(total_amount, 2)
        pi.total_amount = total_amount
        pi.shipping_cost = shipping_cost
        pi.shipping_note = shipping_note
        pi.shipping_note_en = shipping_note_en
        _apply_customer_adjustment_rows(pi, customer_adjustments)
        pi.shipping_address = shipping_address
        pi.notes = notes

        # Preserve stable PI item ids so procurement and packing references
        # continue to point at the same business rows.
        _reconcile_pi_items(pi, selected_items)

        db.session.flush()

        # Amount/customer changes must update the stored payment flag and both
        # customers' deal totals in the same transaction as the PI edit.
        active_payments = _active_payments(pi.id)
        paid_with_fee = sum(
            (payment.amount or 0) + (payment.fee or 0)
            for payment in active_payments
        )
        pi.received_amount = round(sum(
            payment.amount or 0 for payment in active_payments
        ), 2)
        pi.paid = round(paid_with_fee, 2) >= round(pi.grand_total, 2)
        customer_ids_to_recalculate = {old_customer_id, customer_id}
        for affected_customer_id in customer_ids_to_recalculate:
            affected_customer = db.session.get(Customer, affected_customer_id)
            if affected_customer:
                _recalculate_customer_deal(affected_customer)

        # Regenerate the saved files through the export workbench renderer.
        try:
            pdf_filename, excel_filename = _generate_default_pi_documents(pi)
            pi.pdf_path = pdf_filename
            pi.excel_path = excel_filename
        except Exception as e:
            db.session.rollback()
            flash(f'生成 PDF 失败：{str(e)}', 'danger')
            return render_edit_page()

        pi.version = (pi.version or 1) + 1
        after = _snapshot(pi, ['pi_number', 'customer_id', 'contact_snapshot', 'issue_date', 'salesperson', 'currency', 'exchange_rate', 'eur_usd_rate', 'eur_rmb_rate', 'currency_usd_rate', 'currency_rmb_rate', 'fx_reference_date', 'fx_source', 'company', 'total_amount', 'shipping_cost', 'shipping_note', 'shipping_note_en', 'customer_adjustments', 'payment_terms', 'price_terms', 'delivery_time', 'bank_info', 'bank_receiving_account_id', *BANK_SNAPSHOT_FIELDS, 'notes', 'version'])
        after['items'] = [item.to_dict() for item in pi.items]
        if structural_changes:
            after['structural_changes'] = structural_changes
        if change_reason:
            after['downstream_change_reason'] = change_reason
        summary = f'修改 PI：{pi.pi_number}'
        if change_reason:
            summary += f'（下游解锁原因：{change_reason[:120]}）'
        _audit('update', 'pi', pi.id, summary, before=before, after=after)
        db.session.commit()
        session['order_changed'] = pi.id
        flash(f'PI {pi.pi_number} 已更新并重新生成 PDF。', 'success')
        if request.form.get('prompt_after_save') == '1':
            return redirect(url_for('pi_edit', id=pi.id, return_to=return_to, saved_version=pi.version))
        return redirect(edit_url)

    # GET request
    return render_edit_page()


def _apply_form_to_pi(form, pi):
    """Apply form data to PI object in memory (no commit)."""
    if is_admin():
        pi.pi_number = form.get('pi_number', pi.pi_number).strip() or pi.pi_number
    pi.issue_date = datetime.strptime(form.get('issue_date', ''), '%Y-%m-%d').date() if form.get('issue_date') else pi.issue_date
    if is_admin():
        pi.salesperson = form.get('salesperson', '').strip() or pi.salesperson
        account_id = form.get('account_id', type=int)
        account = db.session.get(Account, account_id) if account_id else None
        _apply_bank_snapshot(
            pi, account, form.get('bank_info', ''), preserve_existing=not account
        )
    pi.currency = form.get('currency', pi.currency or 'USD').strip()
    if not currency_allowed(pi.currency, pi.currency):
        raise ValueError('不支持该币种。')
    for key, value in _eur_snapshot(form, pi.currency, pi).items():
        setattr(pi, key, value)
    pi.payment_terms = form.get('payment_terms', '').strip()
    pi.price_terms = _selectable_or_manual_field(
        'price_terms', form.get('price_terms', pi.price_terms or '')
    )
    pi.delivery_time = _selectable_or_manual_field(
        'delivery_time', form.get('delivery_time', pi.delivery_time or '')
    )
    pi.shipping_address = form.get('shipping_address', '').strip()
    previous_shipping_note = pi.shipping_note
    previous_shipping_note_en = pi.shipping_note_en
    pi.shipping_note = _managed_field_value(
        'shipping_note', form.get('shipping_note', ''), previous_shipping_note
    )
    pi.shipping_note_en = _managed_field_english(
        'shipping_note', form.get('shipping_note', ''),
        previous_shipping_note, previous_shipping_note_en,
    )
    pi.notes = form.get('notes', '').strip()
    pi.shipping_cost = _customer_adjustment_amount(
        form.get('shipping_cost', '0'), form.get('adjustment_operation', '')
    )
    _require_customer_adjustment_type(pi.shipping_cost, pi.shipping_note)
    _apply_customer_adjustment_rows(pi, _parse_customer_adjustments(form, pi))

    # Customer fields (in memory)
    if pi.customer:
        if is_admin():
            pi.customer.name = form.get('cust_name', '').strip() or pi.customer.name
            pi.customer.country = form.get('cust_country', '').strip()
        pi.contact_snapshot = dict(pi.contact_info, name=form.get('cust_contact', '').strip(),
                                   email=form.get('cust_email', '').strip(), phone=form.get('cust_phone', '').strip())

    # Product items
    total = 0.0
    for item in pi.items:
        qty = _positive_int(form.get(f'qty_{item.id}', str(item.quantity)), 'Quantity')
        price = _nonnegative_float(form.get(f'price_{item.id}', str(item.unit_price)), 'Unit price')
        item.quantity = qty
        item.unit_price = price
        item.amount = round(price * qty, 2)
        total += item.amount
        if item.product and is_admin():
            prod_name = form.get(f'prod_name_{item.id}', '').strip()
            if prod_name:
                item.product.name = prod_name
            item.product.product_code = form.get(f'prod_code_{item.id}', '').strip()
            item.product.specification = form.get(f'prod_spec_{item.id}', '').strip()
    pi.total_amount = round(total, 2)

    # Company override — store on pi object for PDF generator to pick up
    if is_admin():
        company_name = form.get('company_name', '').strip()
        if company_name:
            pi._company_name_override = company_name
        company_addr = form.get('company_addr', '').strip()
        if company_addr:
            pi._company_addr_override = company_addr
        company_short = form.get('company_short', '').strip()
        if company_short:
            pi._company_short_override = company_short


def _template_file_path(template):
    if template.code == CUSTOMS_TEMPLATE_CODE and not template.filename:
        return CUSTOMS_TEMPLATE_PATH
    filename = os.path.basename(template.filename or '')
    if not filename or filename != (template.filename or ''):
        raise TemplateError('模板文件路径无效。')
    path = os.path.join(app.config['DOCUMENT_TEMPLATE_DIR'], filename)
    if not os.path.isfile(path):
        raise TemplateError('模板文件不存在，请联系管理员重新上传。')
    return path


def _active_export_templates():
    return DocumentTemplate.query.filter_by(active=True, template_type='xlsx').order_by(
        DocumentTemplate.is_default.desc(), DocumentTemplate.id.asc()
    ).all()


def _export_template(template_id=None):
    query = DocumentTemplate.query.filter_by(active=True, template_type='xlsx')
    template = query.filter_by(id=template_id).first() if template_id else None
    if not template:
        template = query.filter_by(is_default=True).first()
    if not template:
        template = query.filter_by(code='system-default').first()
    if not template:
        raise TemplateError('当前没有可用的 PI 模板。')
    return template


def _pi_export_copy(pi):
    """Create a plain in-memory copy that SQLAlchemy can never persist."""
    customer = pi.customer
    customer_copy = SimpleNamespace(
        name=customer.name if customer else '',
        contact_person=pi.contact_info.get('name', ''),
        country=english_country(customer.country) if customer else '',
        email=pi.contact_info.get('email', ''),
        phone=pi.contact_info.get('phone', ''),
        address=customer.address if customer else '',
        notes=customer.notes if customer else '',
    )
    item_copies = []
    for item in pi.items:
        product = item.product
        product_copy = SimpleNamespace(
            name=item.display_name,
            product_code=item.display_code,
            specification=item.display_specification,
            image=item.display_image,
        )
        item_copies.append(SimpleNamespace(
            id=item.id,
            quantity=item.quantity,
            unit_price=item.unit_price,
            amount=item.amount,
            product=product_copy,
        ))
    export_copy = SimpleNamespace(
        id=pi.id,
        pi_number=pi.pi_number,
        issue_date=pi.issue_date,
        salesperson=pi.salesperson,
        currency=pi.currency,
        exchange_rate=pi.exchange_rate, eur_usd_rate=pi.eur_usd_rate, eur_rmb_rate=pi.eur_rmb_rate,
        currency_usd_rate=pi.currency_usd_rate, currency_rmb_rate=pi.currency_rmb_rate,
        fx_reference_date=pi.fx_reference_date, fx_source=pi.fx_source,
        company=pi.company,
        payment_terms=pi.payment_terms,
        price_terms=pi.price_terms,
        delivery_time=pi.delivery_time,
        bank_info=pi.bank_info,
        bank_receiving_account_id=pi.bank_receiving_account_id,
        shipping_address=pi.shipping_address,
        shipping_note=pi.shipping_note,
        shipping_note_en=pi.shipping_note_en,
        notes=pi.notes,
        customer_adjustments=copy.deepcopy(pi.customer_adjustments),
        shipping_cost=pi.shipping_cost,
        total_amount=pi.total_amount,
        customer=customer_copy,
        items=item_copies,
        _upload_dir_override=app.config['UPLOAD_DIR'],
    )
    for field in BANK_SNAPSHOT_FIELDS:
        setattr(export_copy, field, getattr(pi, field, '') or '')
    return export_copy


def _apply_export_contract_ports(form, export_pi):
    for field in ('contract_loading_port', 'contract_destination_port'):
        value = form.get(field, '').strip()
        if len(value) > 200:
            raise ValueError('合同口岸信息不能超过 200 字。')
        setattr(export_pi, field, value)


def _apply_export_form(form, export_pi):
    """Apply one-off export edits to a non-ORM copy.

    PI number, owner and currency are intentionally locked for every role.
    Sales users cannot alter customer/product identity, custom company text,
    or bank details. Both roles may select a standard company header.
    """
    company_header = form.get('company_header')
    if company_header is not None:
        if company_header not in {'klista', 'qisuo'}:
            raise ValueError('公司抬头选项无效。')
        export_pi.company = company_header
        profile = SimpleNamespace(company=company_header)
        export_pi._company_name_override = _company_name(profile)
        export_pi._company_addr_override = _company_address(profile)
    if form.get('issue_date'):
        try:
            export_pi.issue_date = datetime.strptime(form.get('issue_date'), '%Y-%m-%d').date()
        except ValueError as exc:
            raise ValueError('日期格式不正确。') from exc
    export_pi.payment_terms = form.get('payment_terms', '').strip()
    _apply_export_contract_ports(form, export_pi)
    export_pi.price_terms = _selectable_or_manual_field(
        'price_terms', form.get('price_terms', export_pi.price_terms or '')
    )
    export_pi.delivery_time = _selectable_or_manual_field(
        'delivery_time', form.get('delivery_time', export_pi.delivery_time or '')
    )
    export_pi.shipping_address = form.get('shipping_address', '').strip()
    export_pi.notes = form.get('notes', '').strip()
    previous_shipping_note = export_pi.shipping_note
    previous_shipping_note_en = export_pi.shipping_note_en
    export_pi.shipping_note = _managed_field_value(
        'shipping_note', form.get('shipping_note', ''), previous_shipping_note
    )
    export_pi.shipping_note_en = _managed_field_english(
        'shipping_note', form.get('shipping_note', ''),
        previous_shipping_note, previous_shipping_note_en,
    )
    export_pi.shipping_cost = _customer_adjustment_amount(
        form.get('shipping_cost', '0'), form.get('adjustment_operation', '')
    )
    _require_customer_adjustment_type(export_pi.shipping_cost, export_pi.shipping_note)
    _apply_customer_adjustment_rows(export_pi, _parse_customer_adjustments(form, export_pi))

    if is_admin():
        account_id = form.get('account_id', type=int)
        account = db.session.get(Account, account_id) if account_id else None
        if form.get('account_id') and not account:
            raise ValueError('所选收款账户不存在，请重新选择。')
        if not account and 'bank_info' in form and _normalized_bank_text(form.get('bank_info', '')) != _normalized_bank_text(export_pi.bank_info):
            raise ValueError('请通过收款账户选择整组切换银行信息，不能手动改写银行信息后导出。')
        _apply_bank_snapshot(
            export_pi, account, export_pi.bank_info if not account else '', preserve_existing=not account
        )
        export_pi.customer.name = form.get('cust_name', '').strip() or export_pi.customer.name
        export_pi.customer.country = english_country(form.get('cust_country', ''))
        company_name = form.get('company_name', '').strip()
        company_address = form.get('company_addr', '').strip()
        if company_name:
            export_pi._company_name_override = company_name
        if company_address:
            export_pi._company_addr_override = company_address

    export_pi.customer.contact_person = form.get('cust_contact', '').strip()
    export_pi.customer.email = form.get('cust_email', '').strip()
    export_pi.customer.phone = form.get('cust_phone', '').strip()
    export_pi.customer.address = form.get('cust_address', '').strip()

    total = 0.0
    for item in export_pi.items:
        item.quantity = _positive_int(
            form.get(f'qty_{item.id}', str(item.quantity)), '数量'
        )
        item.unit_price = _nonnegative_float(
            form.get(f'price_{item.id}', str(item.unit_price)), '单价'
        )
        if is_admin():
            item.product.name = (
                form.get(f'prod_name_{item.id}', '').strip() or item.product.name
            )
            item.product.product_code = form.get(f'prod_code_{item.id}', '').strip()
            item.product.specification = form.get(f'prod_spec_{item.id}', '').strip()
        item.unit_price = _pi_unit_price(item.unit_price)
        item.amount = _pi_line_amount(item.unit_price, item.quantity)
        total += item.amount
    export_pi.total_amount = round(total, 2)


def _export_copy_snapshot(export_pi):
    return {
        'company': export_pi.company,
        'company_name': _company_name(export_pi),
        'company_address': _company_address(export_pi),
        'issue_date': export_pi.issue_date.isoformat() if export_pi.issue_date else '',
        'payment_terms': export_pi.payment_terms,
        'price_terms': export_pi.price_terms,
        'delivery_time': export_pi.delivery_time,
        'contract_loading_port': getattr(export_pi, 'contract_loading_port', ''),
        'contract_destination_port': getattr(export_pi, 'contract_destination_port', ''),
        'bank_info': export_pi.bank_info,
        'bank_receiving_account_id': export_pi.bank_receiving_account_id,
        'bank_snapshot': {
            field: getattr(export_pi, field, '') or ''
            for field in BANK_SNAPSHOT_FIELDS
        },
        'shipping_address': export_pi.shipping_address,
        'shipping_note': export_pi.shipping_note,
        'shipping_note_en': export_pi.shipping_note_en,
        'notes': export_pi.notes,
        'customer_adjustments': getattr(export_pi, 'customer_adjustments', None),
        'shipping_cost': export_pi.shipping_cost,
        'customer': {
            'name': export_pi.customer.name,
            'contact_person': export_pi.customer.contact_person,
            'country': export_pi.customer.country,
            'email': export_pi.customer.email,
            'phone': export_pi.customer.phone,
            'address': export_pi.customer.address,
            'notes': export_pi.customer.notes,
        },
        'items': [
            {
                'id': item.id,
                'name': item.product.name,
                'code': item.product.product_code,
                'specification': item.product.specification,
                'quantity': item.quantity,
                'unit_price': item.unit_price,
                'amount': item.amount,
            }
            for item in export_pi.items
        ],
    }


def _render_pi_export(export_pi, template, output_format, work_dir, preview=False, live_calculations=False):
    sp = Salesperson.query.filter_by(name=export_pi.salesperson).first()
    salesperson_info = {'phone': sp.phone, 'email': sp.email} if sp else {}
    safe_number = secure_filename(export_pi.pi_number) or f'PI-{export_pi.id}'

    if template.template_type == 'system':
        if output_format == 'xlsx' and not preview:
            filename = generate_pi_excel(export_pi, work_dir)
            return os.path.join(work_dir, filename), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        filename = generate_pi_pdf(export_pi, work_dir, salesperson_info)
        return os.path.join(work_dir, filename), 'application/pdf'

    template_path = _template_file_path(template)
    excel_path = os.path.join(work_dir, f'{safe_number}.xlsx')
    pdf_path = os.path.join(work_dir, f'{safe_number}.pdf')
    needs_pdf = preview or output_format == 'pdf'

    def render_key():
        return pdf_render_key(export_pi, template, template_path, salesperson_info, app.config['UPLOAD_DIR'])

    key = render_key() if needs_pdf and not live_calculations else None
    cached = pdf_cache.get(key) if key else None
    if cached is not None:
        with open(pdf_path, 'wb') as output:
            output.write(cached)
        return pdf_path, 'application/pdf'

    render_excel_template(
        template_path, export_pi, excel_path,
        salesperson_info=salesperson_info,
        upload_dir=app.config['UPLOAD_DIR'],
        fit_contract_text=(template.code == 'trade-contract'),
        live_calculations=live_calculations,
        system_layout=template.code == 'system-default',
        pi_layout=template.code in ('system-default', 'qisuo-legacy'),
    )
    if not needs_pdf:
        return excel_path, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    convert_excel_to_pdf(excel_path, pdf_path)
    # Do not associate an in-flight conversion with replaced images or templates.
    if key and os.path.getsize(pdf_path) <= pdf_cache.max_bytes and key == render_key():
        with open(pdf_path, 'rb') as output:
            pdf_cache.put(key, output.read())
    return pdf_path, 'application/pdf'


def _generate_default_pi_documents(pi):
    """Persist the exact files produced by the default export-workbench template."""
    db.session.flush()
    # Editing replaces the relationship in the current session.  Expire it so
    # the export copy sees the new rows, in their database insertion order.
    db.session.expire(pi, ['items'])
    pi_full = PI.query.options(
        joinedload(PI.customer),
        joinedload(PI.items).joinedload(PIItem.product),
    ).filter_by(id=pi.id).populate_existing().one()
    export_pi = _pi_export_copy(pi_full)
    template = _export_template()
    safe_number = secure_filename(pi.pi_number) or f'PI-{pi.id}'
    work_dir = tempfile.mkdtemp(prefix='pi-saved-export-')
    os.makedirs(app.config['PDF_DIR'], exist_ok=True)
    try:
        pdf_source, _ = _render_pi_export(
            export_pi, template, 'pdf', work_dir, preview=False
        )
        # On a cache miss the exact workbook used for conversion is already here.
        excel_source = os.path.join(work_dir, f'{safe_number}.xlsx')
        if not os.path.isfile(excel_source):
            excel_source, _ = _render_pi_export(
                export_pi, template, 'xlsx', work_dir, preview=False
            )
        filenames = (f'{safe_number}.pdf', f'{safe_number}.xlsx')
        for source, filename in zip((pdf_source, excel_source), filenames):
            temporary_target = os.path.join(
                app.config['PDF_DIR'], f'.{uuid.uuid4().hex}-{filename}'
            )
            final_target = os.path.join(app.config['PDF_DIR'], filename)
            try:
                shutil.copy2(source, temporary_target)
                os.replace(temporary_target, final_target)
            finally:
                if os.path.exists(temporary_target):
                    os.remove(temporary_target)
        return filenames
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _build_online_export_workbook(pi, template, work_dir, form):
    export_pi = _pi_export_copy(pi)
    company = form.get('company_header') or ('qisuo' if pi.company == 'qisuo' else 'klista')
    if company not in ('klista', 'qisuo'):
        raise ValueError('公司抬头选项无效。')
    export_pi.company = company
    if form.get('account_id'):
        if not is_admin():
            abort(403)
        account = db.session.get(Account, form.get('account_id', type=int))
        if not account:
            raise ValueError('所选收款账户不存在，请重新选择。')
        _apply_bank_snapshot(export_pi, account, '')
    if 'delivery_time' in form:
        export_pi.delivery_time = _selectable_or_manual_field('delivery_time', form['delivery_time'])
    if 'shipping_address' in form:
        export_pi.shipping_address = form['shipping_address'].strip()
    if template.code == 'trade-contract':
        _apply_export_contract_ports(form, export_pi)
    _apply_customer_adjustment_rows(export_pi, _parse_customer_adjustments(form, export_pi))
    _validate_export_account_brand(export_pi, template)
    path, _ = _render_pi_export(export_pi, template, 'xlsx', work_dir, live_calculations=True)
    with open(path, 'rb') as workbook:
        return workbook.read()


@app.route('/document-templates')
@admin_required
def document_template_list():
    templates = DocumentTemplate.query.filter_by(template_type='xlsx').order_by(
        DocumentTemplate.is_default.desc(), DocumentTemplate.id.asc()
    ).all()
    packing_templates = DocumentTemplate.query.filter(
        DocumentTemplate.template_type.in_(['packing_a4', 'packing_compact'])
    ).order_by(DocumentTemplate.id.asc()).all()
    return render_template(
        'document_templates.html', templates=templates,
        packing_templates=packing_templates,
        customs_template=DocumentTemplate.query.filter_by(code=CUSTOMS_TEMPLATE_CODE).first(),
        placeholder_groups=PLACEHOLDER_GROUPS, online_office=online_office_enabled(),
    )


def _validate_document_template_source(path, template_type):
    if template_type == 'xlsx':
        validate_template(path)
    elif template_type == 'customs':
        validate_customs_template(path)
    else:
        _validate_packing_template(path, template_type == 'packing_compact')


@app.route('/document-templates/filenames', methods=['GET', 'POST'])
@admin_required
def document_filename_rules():
    config = export_filenames.settings()
    catalog = {t.code: t.name for t in DocumentTemplate.query.order_by(DocumentTemplate.id)
               if t.template_type in ('xlsx', 'packing_a4', 'packing_compact')}
    for code, (label, _, _, _) in export_filenames.DOCUMENTS.items():
        catalog.setdefault(code, label)

    posted = request.method == 'POST'
    omit_prefix = request.form.get('omit_prefix') == '1' if posted else config.omit_pi_prefix
    patterns = dict(config.patterns)
    rows, errors = [], {}
    for code, label in catalog.items():
        _, default, extra, ext = export_filenames.definition(code, label)
        pattern = request.form.get('rule_' + code, patterns.get(code, default)).strip()
        sample = {'PI编号': 'PI-20261023-008', '客户名称': '示例客户',
                  '开单日期': '2026-10-23', '模板名称': label, '供应商': '示例供应商', '批次': '1'}
        try:
            export_filenames.validate_pattern(pattern, extra)
            preview = export_filenames.render_name(pattern, omit_prefix, sample, ext)
        except ValueError as exc:
            errors[code] = str(exc)
            preview = ''
        rows.append(dict(code=code, label=label, pattern=pattern, preview=preview,
                         fields=export_filenames.COMMON_FIELDS + extra))
        if pattern == default:
            patterns.pop(code, None)
        else:
            patterns[code] = pattern
    if posted and request.form.get('action') == 'preview':
        return jsonify(previews={row['code']: row['preview'] for row in rows}, errors=errors)
    if posted and not errors:
        if request.form.get('version', type=int) != (config.version or 0):
            flash('命名规则已被其他管理员修改，请刷新后重试。', 'warning')
            return redirect(url_for('document_filename_rules'))
        if _require_current_password():
            before = dict(omit_pi_prefix=config.omit_pi_prefix, patterns=config.patterns)
            config.omit_pi_prefix, config.patterns = omit_prefix, patterns
            db.session.add(config)
            _audit('update', 'export_filename_settings', 1, '更新订单导出文件名',
                   before=before, after=dict(omit_pi_prefix=omit_prefix, patterns=patterns))
            try:
                db.session.commit()
            except (IntegrityError, StaleDataError):
                db.session.rollback()
                flash('命名规则已被其他管理员修改，请刷新后重试。', 'warning')
            else:
                flash('导出文件名已保存，下次下载时生效。', 'success')
            return redirect(url_for('document_filename_rules'))
    return render_template('export_filename_rules.html', rows=rows, errors=errors,
                           omit_prefix=omit_prefix, version=config.version or 0)


@app.route('/document-templates/add', methods=['POST'])
@admin_required
def document_template_add():
    if not _require_current_password():
        return redirect(url_for('document_template_list'))
    name = request.form.get('name', '').strip()
    upload = request.files.get('template_file')
    if not name or len(name) > 200:
        flash('模板名称不能为空且不能超过 200 个字符。', 'danger')
        return redirect(url_for('document_template_list'))
    if not upload or not upload.filename or not upload.filename.lower().endswith('.xlsx'):
        flash('请选择 .xlsx 格式的模板文件。', 'danger')
        return redirect(url_for('document_template_list'))

    filename = f'{uuid.uuid4().hex}.xlsx'
    path = os.path.join(app.config['DOCUMENT_TEMPLATE_DIR'], filename)
    try:
        upload.save(path)
        validate_template(path)
    except (TemplateError, OSError) as exc:
        if os.path.exists(path):
            os.remove(path)
        flash(str(exc), 'danger')
        return redirect(url_for('document_template_list'))

    make_default = request.form.get('is_default') == '1'
    if make_default:
        DocumentTemplate.query.update({'is_default': False})
    template = DocumentTemplate(
        name=name,
        code='custom-' + uuid.uuid4().hex,
        template_type='xlsx',
        filename=filename,
        active=True,
        is_default=make_default,
        notes=request.form.get('notes', '').strip()[:1000],
        created_by=get_current_user().username,
    )
    db.session.add(template)
    db.session.flush()
    _audit('create', 'document_template', template.id, f'新增单据模板：{template.name}',
           after=template.to_dict())
    db.session.commit()
    flash('单据模板已添加，可在导出工作台中选择。', 'success')
    return redirect(url_for('document_template_list'))


@app.route('/document-templates/<int:id>/edit', methods=['POST'])
@admin_required
def document_template_edit(id):
    template = DocumentTemplate.query.get_or_404(id)
    if not _require_current_password():
        return redirect(url_for('document_template_list'))
    if template.template_type not in {'xlsx', 'packing_a4', 'packing_compact', 'customs'}:
        flash('当前模板不是可编辑的 Excel 模板。', 'danger')
        return redirect(url_for('document_template_list'))

    name = request.form.get('name', '').strip()
    notes = request.form.get('notes', '').strip()[:1000]
    upload = request.files.get('template_file')
    if not name or len(name) > 200:
        flash('模板名称不能为空且不能超过 200 个字符。', 'danger')
        return redirect(url_for('document_template_list'))
    if upload and upload.filename and not upload.filename.lower().endswith('.xlsx'):
        flash('替换文件必须是 .xlsx 格式。', 'danger')
        return redirect(url_for('document_template_list'))

    new_filename = ''
    new_path = ''
    if upload and upload.filename:
        new_filename = f'{uuid.uuid4().hex}.xlsx'
        new_path = os.path.join(app.config['DOCUMENT_TEMPLATE_DIR'], new_filename)
        try:
            upload.save(new_path)
            _validate_document_template_source(new_path, template.template_type)
        except (ValueError, OSError) as exc:
            if new_path and os.path.exists(new_path):
                os.remove(new_path)
            flash(str(exc), 'danger')
            return redirect(url_for('document_template_list'))

    before = template.to_dict()
    template.name = name
    template.notes = notes
    if new_filename:
        template.filename = new_filename
    if template.code == 'system-default':
        template.active = True
    _audit(
        'update', 'document_template', template.id,
        f'编辑单据模板：{template.name}', before=before, after=template.to_dict(),
    )
    db.session.commit()
    flash(
        '模板源文件和说明已更新，后续导出立即使用新版本。'
        if new_filename else '模板信息已更新。',
        'success',
    )
    return redirect(url_for('document_template_list'))


@app.route('/document-templates/<int:id>/toggle', methods=['POST'])
@admin_required
def document_template_toggle(id):
    template = DocumentTemplate.query.get_or_404(id)
    if not _require_current_password():
        return redirect(url_for('document_template_list'))
    if template.code == CUSTOMS_TEMPLATE_CODE:
        flash('报关模板始终启用，可在编辑中替换源文件。', 'warning')
        return redirect(url_for('document_template_list'))
    if template.code == 'system-default' and template.active:
        flash('系统默认模板必须保持启用，作为导出备用。', 'warning')
        return redirect(url_for('document_template_list'))
    if template.is_default and template.active:
        flash('默认模板不能直接停用，请先把其他模板设为默认。', 'warning')
        return redirect(url_for('document_template_list'))
    before = template.to_dict()
    template.active = not template.active
    _audit('update', 'document_template', template.id, f'切换模板状态：{template.name}',
           before=before, after=template.to_dict())
    db.session.commit()
    flash('模板状态已更新。', 'success')
    return redirect(url_for('document_template_list'))


@app.route('/document-templates/<int:id>/default', methods=['POST'])
@admin_required
def document_template_default(id):
    template = DocumentTemplate.query.get_or_404(id)
    if not _require_current_password():
        return redirect(url_for('document_template_list'))
    if template.code == CUSTOMS_TEMPLATE_CODE:
        flash('报关模板用于报关资料导出。', 'warning')
        return redirect(url_for('document_template_list'))
    if not template.active:
        flash('请先启用该模板，再设为默认。', 'warning')
        return redirect(url_for('document_template_list'))
    old_default = DocumentTemplate.query.filter_by(is_default=True).first()
    DocumentTemplate.query.update({'is_default': False})
    template.is_default = True
    _audit('update', 'document_template', template.id, f'设置默认模板：{template.name}',
           before={'previous_default': old_default.name if old_default else ''},
           after={'default_template': template.name})
    db.session.commit()
    flash('默认导出模板已更新。', 'success')
    return redirect(url_for('document_template_list'))


@app.route('/document-templates/<int:id>/delete', methods=['POST'])
@admin_required
def document_template_delete(id):
    template = DocumentTemplate.query.get_or_404(id)
    if not _require_current_password():
        return redirect(url_for('document_template_list'))
    if template.code == 'system-default':
        flash('系统默认模板不能删除。', 'warning')
        return redirect(url_for('document_template_list'))
    if template.code == CUSTOMS_TEMPLATE_CODE:
        flash('报关模板可替换，不能删除。', 'warning')
        return redirect(url_for('document_template_list'))
    if request.form.get('confirm_value', '').strip() != template.name:
        flash('输入内容与模板名称不一致，未执行删除。', 'danger')
        return redirect(url_for('document_template_list'))
    before = template.to_dict()
    filename = os.path.basename(template.filename or '')
    path = os.path.join(app.config['DOCUMENT_TEMPLATE_DIR'], filename) if filename else ''
    if template.is_default:
        fallback = DocumentTemplate.query.filter_by(code='system-default').first()
        if fallback:
            fallback.active = True
            fallback.is_default = True
    _audit('delete', 'document_template', template.id, f'删除单据模板：{template.name}', before=before)
    db.session.delete(template)
    db.session.commit()
    if path:
        try:
            os.remove(path)
        except OSError:
            current_app.logger.warning('Could not remove document template file: %s', path)
    flash('模板已删除，历史 PI 和历史导出审计不受影响。', 'success')
    return redirect(url_for('document_template_list'))


@app.route('/document-templates/<int:id>/source')
@admin_required
def document_template_source(id):
    template = DocumentTemplate.query.get_or_404(id)
    if template.template_type not in {'xlsx', 'packing_a4', 'packing_compact', 'customs'}:
        abort(404)
    path = _template_file_path(template)
    fallback = 'customs-template' if template.code == CUSTOMS_TEMPLATE_CODE else 'pi-template'
    if template.code == CUSTOMS_TEMPLATE_CODE:
        return send_file(BytesIO(customs_field_template_bytes(path)), as_attachment=True,
                         download_name=f'{secure_filename(template.name) or fallback}.xlsx',
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    return send_file(path, as_attachment=True, download_name=f'{secure_filename(template.name) or fallback}.xlsx')


@app.route('/document-templates/example')
@admin_required
def document_template_example():
    work_dir = tempfile.mkdtemp(prefix='pi-template-example-')
    path = os.path.join(work_dir, 'PI-template-example.xlsx')
    create_placeholder_template(path)

    response = send_file(path, as_attachment=True, download_name='PI-template-example.xlsx')
    response.call_on_close(lambda: shutil.rmtree(work_dir, ignore_errors=True))
    return response


@app.route('/pi/<int:id>/export', methods=['GET', 'POST'])
@login_required
def pi_export(id):
    """Export workbench. Form edits are applied only to a plain Python copy."""
    pi = PI.query.options(
        joinedload(PI.customer),
        joinedload(PI.items).joinedload(PIItem.product),
    ).get_or_404(id)
    require_pi_access(pi)

    if request.method == 'GET':
        template_id = request.args.get('template_id', type=int)
        if online_office_enabled():
            return redirect(url_for('online_office.index', pi_id=id, template_id=template_id,
                                    source_version=request.args.get('source_version', type=int)))
        return render_template(
            'live_edit_pi.html', pi=pi, templates=_active_export_templates(),
            selected_template=_export_template(template_id),
            export_customer_country=english_country(pi.customer.country) if pi.customer else '',
            current_receiving_account=_matching_account_for_pi(pi),
            company_headers={brand: {
                'name': _company_name(SimpleNamespace(company=brand)),
                'address': _company_address(SimpleNamespace(company=brand)),
            } for brand in ('klista', 'qisuo')},
        )

    output_format = request.form.get('output_format', 'pdf').lower()
    mode = request.form.get('mode', 'download').lower()
    if output_format not in {'pdf', 'xlsx'} or mode not in {'preview', 'download'}:
        return jsonify({'error': '导出参数无效。'}), 400
    work_dir = tempfile.mkdtemp(prefix='pi-export-')
    try:
        template = _export_template(request.form.get('template_id', type=int))
        export_pi = _pi_export_copy(pi)
        original_snapshot = _export_copy_snapshot(export_pi)
        _apply_export_form(request.form, export_pi)
        _validate_export_account_brand(export_pi, template)
        export_snapshot = _export_copy_snapshot(export_pi)
        output_path, mimetype = _render_pi_export(
            export_pi, template, output_format, work_dir, preview=(mode == 'preview')
        )
        preview_pages = None
        if mode == 'preview' and request.form.get('preview_layout') == 'pages':
            renderer = shutil.which('pdftoppm')
            if not renderer:
                raise ValueError('PDF 页面渲染工具尚未安装，请联系管理员。')
            page_prefix = os.path.join(work_dir, 'preview-page')
            subprocess.run([renderer, '-jpeg', '-r', '140', '-scale-to', '2200',
                            output_path, page_prefix], check=True, timeout=90,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            page_files = sorted(
                (name for name in os.listdir(work_dir) if name.startswith('preview-page-') and name.endswith('.jpg')),
                key=lambda name: int(name.rsplit('-', 1)[1].split('.')[0]))
            if not page_files:
                raise ValueError('未能生成预览页面，请重试。')
            preview_pages = []
            for name in page_files:
                with open(os.path.join(work_dir, name), 'rb') as image_file:
                    preview_pages.append('data:image/jpeg;base64,' + base64.b64encode(image_file.read()).decode('ascii'))
        actual_format = 'pdf' if mode == 'preview' else output_format
        changed_fields = [
            key for key in export_snapshot if export_snapshot[key] != original_snapshot.get(key)
        ]
        _audit(
            'export', 'pi', pi.id,
            f'导出 PI：{pi.pi_number}（{template.name} / {actual_format.upper()}）',
            after={
                'template_id': template.id,
                'template_name': template.name,
                'format': actual_format,
                'mode': mode,
                'temporary_changed_fields': changed_fields,
                'original_pi_unchanged': True,
            },
        )
        db.session.commit()
    except (TemplateError, ValueError) as exc:
        db.session.rollback()
        shutil.rmtree(work_dir, ignore_errors=True)
        return jsonify({'error': str(exc)}), 400
    except Exception:
        db.session.rollback()
        shutil.rmtree(work_dir, ignore_errors=True)
        current_app.logger.exception('PI export failed')
        return jsonify({'error': '导出失败，请联系管理员查看日志。'}), 500

    if preview_pages is not None:
        response = jsonify({'pages': preview_pages})
        response.headers['Cache-Control'] = 'no-store'
        shutil.rmtree(work_dir, ignore_errors=True)
        return response

    download_name = order_filename(pi, template.code, actual_format, template_name=template.name)
    response = send_file(
        output_path,
        mimetype=mimetype,
        as_attachment=(mode == 'download'),
        download_name=download_name,
    )
    response.call_on_close(lambda: shutil.rmtree(work_dir, ignore_errors=True))
    return response


@app.route('/pi/<int:id>/live-edit')
@login_required
def pi_live_edit(id):
    """Keep old bookmarks working; saving through this path is no longer allowed."""
    pi = PI.query.get_or_404(id)
    require_pi_access(pi)
    return redirect(url_for('pi_export', id=id, template_id=request.args.get('template_id', type=int)))


# ═══════════════════════════════════════════════════════════════════════
#  ROUTES — Procurement (采购)
# ═══════════════════════════════════════════════════════════════════════

def _procurement_gaps(pi):
    """Return PI items that have not been covered by confirmed purchase data."""
    purchased = dict(
        db.session.query(Procurement.pi_item_id, func.sum(Procurement.quantity))
        .filter(
            Procurement.pi_id == pi.id,
            Procurement.supplier_id.isnot(None),
            Procurement.unit_price >= 0,
        )
        .group_by(Procurement.pi_item_id)
        .all()
    )
    gaps = []
    for item in pi.items:
        required = int(item.quantity or 0)
        actual = int(purchased.get(item.id, 0) or 0)
        if required <= 0 or actual < required:
            product_name = item.product.name if item.product else f'产品项 #{item.id}'
            gaps.append({
                'pi_item_id': item.id,
                'product': product_name,
                'required': required,
                'purchased': actual,
            })
    return gaps

@app.route('/procurement')
@admin_required
def procurement_select():
    """Select a PI to start procurement."""
    if not is_admin(): return redirect(url_for('index'))
    salesperson_filter, date_from, date_to, preset = _report_filter_values()
    pi_query = PI.query.options(
        joinedload(PI.customer),
        selectinload(PI.items).joinedload(PIItem.product),
        selectinload(PI.procurements),
    ).filter(
        or_(PI.received_amount > 0, func.json_extract(PI.advance_slip, '$.status') == 'approved'),
        PI.deleted_at.is_(None),
    )
    country_filter, country_options, country_matches = _read_country_filter(
        pi_query.join(PI.customer).with_entities(Customer.country)
    )
    pi_query = _apply_report_filters(
        pi_query, salesperson_filter, date_from, date_to
    )
    if country_filter:
        pi_query = pi_query.filter(PI.customer.has(Customer.country.in_(country_matches)))
    customer_name_filter = request.args.get('customer_name', '').strip()
    if customer_name_filter:
        pi_query = pi_query.filter(_pi_customer_contact_filter(customer_name_filter))
    pi_number_filter = request.args.get('pi_number', '').strip()
    if pi_number_filter:
        pi_query = pi_query.filter(PI.pi_number.contains(pi_number_filter, autoescape=True))
    order_labels = {'pending': '待采购', 'partial': '部分采购',
                    'purchased': '采购完成', 'shipped': '发货完成'}
    requested_statuses = {value.strip() for raw in request.args.getlist('order_status')
                          for value in raw.split(',')}
    selected_statuses = [key for key in order_labels if key in requested_statuses]
    order_status = ','.join(selected_statuses)
    candidates = pi_query.enable_eagerloads(bool(selected_statuses)).all()
    pis = [pi for pi in candidates if pi.procurement_allowed]
    if selected_statuses:
        selected_labels = {order_labels[key] for key in selected_statuses}
        pis = [pi for pi in pis if pi.effective_procurement_status in selected_labels]
    pis, sorting = sort_order_list(pis)
    pis, pagination = order_page(pis)
    if not selected_statuses:
        pis = _load_order_page(pi_query, pis)
    pi_complete = {pi.id for pi in pis if pi.procurement_is_complete}
    resp = make_response(render_template(
        'procurement_select.html', pagination=pagination, customer_name_filter=customer_name_filter, pi_number_filter=pi_number_filter, country_filter=country_filter, country_options=country_options,
        pis=pis, order_status=order_status, order_labels=order_labels,
        selected_statuses=selected_statuses,
        pi_complete=pi_complete,
        **sorting,
        salesperson_filter=salesperson_filter,
        date_from=date_from,
        date_to=date_to,
        preset=preset,
    ))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


@app.route('/procurement/<int:pi_id>')
@admin_required
def procurement_page(pi_id):
    """Procurement page for a specific PI."""
    if not is_admin(): return redirect(url_for('index'))
    readonly = request.args.get('readonly', '0') == '1'
    pi = PI.query.options(
        db.joinedload(PI.customer),
        db.joinedload(PI.items).joinedload(PIItem.product)
    ).get_or_404(pi_id)
    if pi.deleted_at is not None:
        abort(404)
    if not pi.procurement_allowed:
        abort(403, description='请先登记实际回款或等待管理员批准提前采购。')
    suppliers = [s.to_dict() for s in Supplier.query.order_by(Supplier.name).all()]
    existing = {}
    procurement_records = {}
    for p in Procurement.query.filter_by(pi_id=pi_id).all():
        existing[str(p.pi_item_id)] = p.to_dict()
        procurement_records[p.pi_item_id] = p
    resp = make_response(render_template(
        'procurement.html',
        return_to=_packing_return_to_pi_list(pi_id) or _order_list_return('procurement_select'),
        pi=pi,
        suppliers=suppliers,
        existing=existing,
        procurement_records=procurement_records,
        readonly=readonly,
        pi_exchange_rate=currency_to_rmb(pi,1) if pi.currency not in ('USD','RMB') else _pi_exchange_rate(pi),
    ))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


def _supplier_export_groups(pi, data):
    """Validate browser procurement rows and group them by trusted suppliers."""
    items = data.get('items', [])
    if not isinstance(items, list) or not items:
        raise ValueError('请至少填写一项有效采购明细。')
    purchase_date = str(data.get('procurement_date', '') or date.today().isoformat()).strip()
    try:
        date.fromisoformat(purchase_date)
    except ValueError as exc:
        raise ValueError('采购日期格式不正确。') from exc

    pi_items = {item.id: item for item in pi.items}
    procurement_records = {
        row.pi_item_id: row for row in Procurement.query.filter_by(pi_id=pi.id).all()
    }
    normalized = []
    supplier_ids = set()
    seen_item_ids = set()
    for item in items:
        try:
            item_id = int(item.get('pi_item_id'))
            supplier_id = int(item.get('supplier_id'))
            unit_price = float(item.get('unit_price'))
            quantity = int(item.get('quantity'))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError('采购明细包含无效数值。') from exc
        if item_id not in pi_items or item_id in seen_item_ids:
            raise ValueError('采购明细与当前 PI 不匹配，请刷新后重试。')
        if not math.isfinite(unit_price) or unit_price < 0 or quantity <= 0:
            raise ValueError('采购数量必须大于 0，采购单价不能为负数。')
        seen_item_ids.add(item_id)
        supplier_ids.add(supplier_id)
        pi_item = pi_items[item_id]
        procurement = procurement_records.get(item_id)
        normalized.append({
            'pi_item': pi_item,
            'supplier_id': supplier_id,
            'unit_price': unit_price,
            'quantity': quantity,
            'note': str(item.get('note', '') or '')[:1000],
            'product_name': procurement.purchase_name if procurement else pi_item.display_name,
            'product_code': procurement.purchase_code if procurement else pi_item.display_code,
            'specification': procurement.purchase_specification if procurement else pi_item.display_specification,
            'image': procurement.purchase_image if procurement else pi_item.display_image,
            'chinese_name': procurement.purchase_chinese_name if procurement else (
                pi_item.product.chinese_name if pi_item.product else ''
            ),
        })

    suppliers = {
        supplier.id: supplier
        for supplier in Supplier.query.filter(Supplier.id.in_(supplier_ids)).all()
    }
    if len(suppliers) != len(supplier_ids):
        raise ValueError('所选供应商不存在，请刷新后重试。')
    groups = {}
    for item in normalized:
        supplier_id = item['supplier_id']
        if supplier_id not in groups:
            groups[supplier_id] = {
                'supplier': suppliers[supplier_id],
                'items': [],
            }
        groups[supplier_id]['items'].append(item)
    return purchase_date, groups


@app.route('/procurement/<int:pi_id>/supplier-orders/export', methods=['POST'])
@admin_required
def procurement_supplier_orders_export(pi_id):
    """Export current form rows as one XLSX or a ZIP split by supplier."""
    if not is_admin():
        abort(403)
    pi = PI.query.options(
        db.joinedload(PI.items).joinedload(PIItem.product)
    ).filter_by(id=pi_id).first_or_404()
    if pi.deleted_at is not None:
        abort(404)
    if not pi.procurement_allowed:
        return jsonify({'success': False, 'error': '该 PI 尚未获准采购，请先登记实际回款或由管理员批准水单申请；不能导出采购单。'}), 400
    data = request.get_json(silent=True) or {}
    try:
        purchase_date, groups = _supplier_export_groups(pi, data)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    is_contract = data.get('document_type') == 'contract'
    contract_terms = None
    if is_contract:
        raw_terms = data.get('contract_terms', {})
        if not isinstance(raw_terms, dict):
            return jsonify(error='合同条款格式无效。'), 400
        contract_terms = {}
        for key in ('payment', 'delivery', 'tax', 'acceptance', 'other'):
            value = raw_terms.get(key, '')
            if not isinstance(value, str) or len(value) > 1500:
                return jsonify(error='每项合同条款最多1500字。'), 400
            contract_terms[key] = value.strip()

    requested_supplier_id = data.get('supplier_id')
    if requested_supplier_id not in (None, ''):
        try:
            requested_supplier_id = int(requested_supplier_id)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': '供应商参数无效。'}), 400
        if requested_supplier_id not in groups:
            return jsonify({'success': False, 'error': '当前采购明细中没有该供应商的产品。'}), 400
        selected_groups = {requested_supplier_id: groups[requested_supplier_id]}
    else:
        selected_groups = groups

    buyer_company = (
        'Changzhou QISUO Welding and Cutting Equipment Co., Ltd.'
        if pi.company == 'qisuo' else COMPANY_CONFIG['name']
    )

    def create_workbook(group):
        return generate_supplier_purchase_order(
            pi=pi,
            supplier=group['supplier'],
            entries=group['items'],
            purchase_date=purchase_date,
            buyer_company=buyer_company,
            buyer_address=COMPANY_CONFIG.get('address', ''),
            upload_dir=current_app.config['UPLOAD_DIR'],
            contract_terms=contract_terms,
        )

    code = 'purchase-contract' if is_contract else 'purchase-order'
    config = export_filenames.settings()
    names = {}
    used_names = set()
    for supplier_id in sorted(groups):
        supplier = groups[supplier_id]['supplier']
        base = order_filename(pi, code, 'xlsx', supplier=supplier.name, config=config)
        name = base
        counter = 1
        while name.casefold() in used_names:
            counter += 1
            name = export_filenames.safe_filename(base[:-5], 'xlsx', f' ({counter})')
        used_names.add(name.casefold())
        names[supplier_id] = name

    generated = [(names[sid], group, create_workbook(group))
                 for sid, group in selected_groups.items()]
    if is_contract:
        saved = []
        try:
            for name, group, content in generated:
                stored = f'{uuid.uuid4().hex}.xlsx'
                saved.append(stored)
                with open(os.path.join(current_app.config['UPLOAD_DIR'], stored), 'wb') as target:
                    target.write(content)
                record = CustomerFile(customer_id=pi.customer_id, pi_id=pi.id,
                    stored_name=stored, original_name=name,
                    mime_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    size_bytes=len(content), note='采购合同', created_by=get_current_user().username)
                db.session.add(record)
                db.session.flush()
                _audit('create', 'customer_file', record.id, '生成采购合同并归档',
                       after={'pi_id': pi.id, 'supplier_id': group['supplier'].id})
            db.session.commit()
        except Exception:
            db.session.rollback()
            for stored in saved:
                _remove_upload(stored)
            raise

    if len(selected_groups) == 1 and requested_supplier_id not in (None, ''):
        name, group, content = generated[0]
        response = send_file(
            BytesIO(content),
            as_attachment=True,
            download_name=name,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
    else:
        archive = BytesIO()
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
            for name, group, content in generated:
                bundle.writestr(name, content)
        archive.seek(0)
        response = send_file(
            archive,
            as_attachment=True,
            download_name=order_filename(pi, code, 'zip', supplier='全部供应商', config=config),
            mimetype='application/zip',
        )
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/procurement/save', methods=['POST'])
@admin_required
def api_procurement_save():
    """Save procurement items for a PI."""
    if not is_admin(): return jsonify({'success': False, 'error': '仅管理员可操作'}), 403
    data = request.get_json(silent=True) or {}
    try:
        pi_id = int(data.get('pi_id'))
        supplier_freight_cost = float(
            data.get('supplier_freight_cost', data.get('actual_shipping', 0)) or 0
        )
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': '采购数据格式不正确。'}), 400
    draft = bool(data.get('draft'))
    items = data.get('items', [])
    if not isinstance(items, list):
        return jsonify({'success': False, 'error': '采购明细格式不正确。'}), 400
    if not math.isfinite(supplier_freight_cost) or supplier_freight_cost < 0:
        return jsonify({'success': False, 'error': '供应商采购运费不能为负数。'}), 400
    proc_date = str(data.get('procurement_date', '') or date.today().isoformat()).strip()
    try:
        date.fromisoformat(proc_date)
    except ValueError:
        return jsonify({'success': False, 'error': '采购日期格式不正确。'}), 400

    pi = PI.query.options(db.joinedload(PI.items).joinedload(PIItem.product)).filter_by(id=pi_id).first_or_404()
    if pi.deleted_at is not None:
        abort(404)
    if not pi.procurement_allowed:
        return jsonify({'success': False, 'error': '该 PI 尚未获准采购，请先登记实际回款或由管理员批准水单申请；不能开始采购。'}), 400
    if pi.shipping_completed or (pi.shipped_batch_count and not pi.shipping_paused):
        return jsonify({
            'success': False,
            'error': '该 PI 已登记发货。请先在发货记录中单独撤销发货，再修改采购单。',
        }), 409
    if pi.procurement_confirmed:
        return jsonify({'success': False, 'error': '采购单已确认。如需修改，请先取消“采购完成”。'}), 409
    try:
        business_exchange_rate = float(data.get('exchange_rate', _pi_exchange_rate(pi)))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': '本单业务汇率格式不正确。'}), 400
    if not math.isfinite(business_exchange_rate) or business_exchange_rate <= 0:
        return jsonify({'success': False, 'error': '本单业务汇率必须大于 0。'}), 400

    allowed_item_ids = {item.id for item in pi.items}
    normalized_items = []
    seen_item_ids = set()
    for it in items:
        if not isinstance(it, dict) or 'unit_price' not in it or it.get('unit_price') in (None, ''):
            return jsonify({'success': False, 'error': '采购明细缺少采购单价（允许填 0）。'}), 400
        try:
            item_id = int(it.get('pi_item_id'))
            supplier_id = int(it.get('supplier_id'))
            unit_price = float(it.get('unit_price'))
            quantity = int(it.get('quantity', 0) or 0)
        except (AttributeError, TypeError, ValueError):
            return jsonify({'success': False, 'error': '采购明细包含无效数值。'}), 400
        if item_id not in allowed_item_ids or item_id in seen_item_ids:
            return jsonify({'success': False, 'error': '采购明细与当前 PI 不匹配，请刷新后重试。'}), 400
        if not db.session.get(Supplier, supplier_id):
            return jsonify({'success': False, 'error': '所选供应商不存在，请刷新后重试。'}), 400
        if quantity <= 0 or not math.isfinite(unit_price) or unit_price < 0:
            return jsonify({'success': False, 'error': '采购数量必须大于 0，采购单价不能为负数。'}), 400
        seen_item_ids.add(item_id)
        normalized_items.append((item_id, supplier_id, unit_price, quantity, str(it.get('note', ''))[:1000]))

    if not normalized_items and not draft:
        return jsonify({'success': False, 'error': '请至少填写一项有效采购明细。'}), 400

    Procurement.query.filter_by(pi_id=pi_id).delete(synchronize_session=False)
    for item_id, supplier_id, unit_price, quantity, note in normalized_items:
        proc = Procurement(
            pi_id=pi_id,
            pi_item_id=item_id,
            supplier_id=supplier_id,
            unit_price=unit_price,
            quantity=quantity,
            total=unit_price * quantity,
            procurement_date=proc_date,
            note=note,
        )
        db.session.add(proc)

    if pi.currency in ('USD','RMB'):
        pi.exchange_rate = business_exchange_rate
    pi.supplier_freight_cost = supplier_freight_cost
    pi.procurement_status = '部分采购' if normalized_items else '待采购'
    _audit('update', 'procurement', pi.id, '暂存采购单明细' if draft else '保存采购单明细',
           after={
               'item_count': len(normalized_items),
               'supplier_freight_cost': supplier_freight_cost,
               'exchange_rate': business_exchange_rate,
               'draft': draft,
           })
    db.session.flush()
    gaps = _procurement_gaps(pi)
    db.session.commit()
    return jsonify({
        'success': True,
        'draft': draft,
        'complete': not gaps,
        'missing_items': gaps,
    })


@app.route('/api/procurement/<int:pi_id>/shipping-pause', methods=['POST'])
@admin_required
def api_procurement_shipping_pause(pi_id):
    pi = PI.query.get_or_404(pi_id)
    if pi.deleted_at is not None:
        abort(404)
    payload = request.get_json(silent=True) or {}
    if payload.get('version') != pi.version:
        return jsonify(success=False, error='订单已更新，请刷新页面后重试。'), 409
    fields = ['shipping_paused', 'shipping_completed', 'procurement_confirmed', 'procurement_status']
    before = _snapshot(pi, fields)
    if payload.get('action') == 'pause':
        if pi.shipping_paused or not pi.shipping_completed:
            return jsonify(success=False, error='当前订单不能暂停发货，请刷新页面。'), 409
        pi.shipping_paused = True
        pi.shipping_completed = False
        pi.procurement_confirmed = False
        pi.procurement_status = '部分采购' if pi.procurements else '待采购'
        description = '暂时撤销发货并修改采购；原发货资料保留'
    elif payload.get('action') == 'restore':
        if not pi.shipping_paused or pi.shipping_completed:
            return jsonify(success=False, error='没有可恢复的暂停发货记录。'), 409
        if not pi.procurement_is_complete or _procurement_gaps(pi):
            return jsonify(success=False, error='请先保存并重新确认采购完成。'), 400
        if not pi.actual_payment_complete:
            return jsonify(success=False, error='必须实际回款付清尾款后才能恢复发货。'), 400
        pi.shipping_paused = False
        pi.shipping_completed = True
        pi.procurement_status = '发货完成'
        description = '恢复原发货记录'
    else:
        return jsonify(success=False, error='操作无效。'), 400
    _audit('update', 'pi', pi.id, description, before=before, after=_snapshot(pi, fields))
    try:
        db.session.commit()
    except StaleDataError:
        db.session.rollback()
        return jsonify(success=False, error='订单已被其他用户更新，请刷新后重试。'), 409
    return jsonify(success=True)


@app.route('/api/procurement/<int:pi_id>/confirm', methods=['POST'])
@admin_required
def api_procurement_confirm(pi_id):
    """Confirm a complete purchase order or unlock it for correction."""
    if not is_admin(): return jsonify({'success': False}), 403
    pi = PI.query.options(db.joinedload(PI.items).joinedload(PIItem.product)).filter_by(id=pi_id).first_or_404()
    if pi.deleted_at is not None:
        abort(404)
    if not pi.procurement_allowed:
        return jsonify({'success': False, 'error': '该 PI 尚未获准采购，请先登记实际回款或由管理员批准水单申请；不能确认采购。'}), 400
    action = request.args.get('action', 'confirm')
    if action == 'unconfirm':
        if pi.shipping_completed or (pi.shipped_batch_count and not pi.shipping_paused):
            return jsonify({'success': False, 'error': '请先核对并撤销已有发货批次，再修改采购单。'}), 409
        pi.procurement_confirmed = False
        pi.procurement_status = '部分采购' if pi.procurements else '待采购'
        _audit('update', 'procurement', pi.id, '取消采购完成确认')
    elif action == 'confirm':
        gaps = _procurement_gaps(pi)
        if gaps:
            names = '、'.join(gap['product'] for gap in gaps[:5])
            return jsonify({
                'success': False,
                'error': f'采购单尚未完整，以下产品未采购足量：{names}',
                'missing_items': gaps,
            }), 400
        was_confirmed = pi.procurement_confirmed
        for procurement in pi.procurements:
            item = procurement.pi_item
            procurement.product_name_snapshot = item.display_name if item else ''
            procurement.product_code_snapshot = item.display_code if item else ''
            procurement.specification_snapshot = item.display_specification if item else ''
            procurement.image_snapshot = item.display_image if item else ''
            procurement.chinese_name_snapshot = (
                item.product.chinese_name if item and item.product else ''
            )
        pi.procurement_confirmed = True
        pi.procurement_status = '采购完成'
        _audit('update', 'procurement', pi.id, '确认采购完成')
        if not was_confirmed:
            _record_customer_activity(pi.customer_id, 'procurement_confirmed',
                                      f'{pi.pi_number} 的采购已确认完成', pi_id=pi.id)
    else:
        return jsonify({'success': False, 'error': '采购确认操作无效。'}), 400
    db.session.commit()
    return jsonify({'success': True, 'confirmed': pi.procurement_confirmed,
                    'procurement_status': pi.effective_procurement_status})


def _shipping_record_payload(pi):
    """Return a stable UI payload without exposing unrelated PI data."""
    batches = list(pi.shipping_batches)
    if not batches:
        old = legacy_batch(pi)
        if old:
            batches = [old]
    batch_data = []
    for batch in batches:
        item = batch_snapshot(batch)
        item.pop('attachment')
        item['attachment_url'] = (url_for('shipping_batch_attachment', pi_id=pi.id, batch_id=batch.id)
            if batch.id else url_for('shipping_attachment', pi_id=pi.id)) if batch.attachment else ''
        item['recorded_at'] = (batch.recorded_at + timedelta(hours=8)).strftime('%Y-%m-%d %H:%M') if batch.recorded_at else ''
        batch_data.append(item)
    records = Expense.query.filter_by(pi_id=pi.id).all()
    expense_count = len(records)
    unavailable_reason = ''
    if pi.shipping_paused:
        unavailable_reason = '发货记录已暂停，请由管理员在采购页恢复原发货记录。'
    elif not pi.actual_payment_complete:
        unavailable_reason = '必须实际回款付清尾款后才能发货。'
    elif (pi.received_amount or 0) <= 0:
        unavailable_reason = '该 PI 尚未回款，不能登记发货。'
    elif not pi.freight_forwarder or pi.customs_required is None:
        unavailable_reason = '请先保存货代和报关情况。'
    elif not expense_count:
        unavailable_reason = '请先登记至少一条费用记录，金额可以为 0。'
    return {
        'success': True,
        'pi_number': pi.pi_number,
        'procurement_status': pi.effective_procurement_status,
        'shipping_completed': bool(pi.shipping_completed),
        'shipping_paused': bool(pi.shipping_paused),
        'version': pi.version,
        'expense_count': expense_count,
        'no_expenses_confirmed': bool(records) and all(e.is_no_expense_confirmation for e in records),
        'forwarder_ready': bool(pi.freight_forwarder and pi.customs_required is not None),
        'batches': batch_data,
        'shipped_batch_count': sum(b.status == 'shipped' for b in batches),
        'next_batch_no': max([b.batch_no for b in batches] or [0]) + 1,
        'can_ship': not bool(unavailable_reason),
        'unavailable_reason': unavailable_reason,
        'procurement_incomplete': not pi.procurement_is_complete or bool(_procurement_gaps(pi)),
        'shipping_date': pi.shipping_date.isoformat() if pi.shipping_date else '',
        'tracking_no': pi.shipping_tracking_no or '',
        'note': pi.shipping_record_note or '',
        'attachment_url': url_for('shipping_attachment', pi_id=pi.id) if pi.shipping_attachment else '',
        'recorded_at': (
            pi.shipping_recorded_at.strftime('%Y-%m-%d %H:%M')
            if pi.shipping_recorded_at else ''
        ),
        'recorded_by': pi.shipping_recorded_by or '',
    }


@app.route('/pi/<int:pi_id>/shipping-attachment')
@login_required
def shipping_attachment(pi_id):
    pi = PI.query.get_or_404(pi_id)
    require_pi_access(pi)
    filename = secure_filename(pi.shipping_attachment or '')
    if not filename or filename != pi.shipping_attachment:
        abort(404)
    filepath = os.path.join(current_app.config['UPLOAD_DIR'], filename)
    if not os.path.isfile(filepath):
        abort(404)
    return send_file(filepath, conditional=True)


@app.route('/pi/<int:pi_id>/shipping-batches/<int:batch_id>/attachment')
@login_required
def shipping_batch_attachment(pi_id, batch_id):
    pi = PI.query.get_or_404(pi_id)
    require_pi_access(pi)
    batch = ShippingBatch.query.filter_by(id=batch_id, pi_id=pi.id).first_or_404()
    filename = secure_filename(batch.attachment or '')
    if not filename or filename != batch.attachment:
        abort(404)
    filepath = os.path.join(current_app.config['UPLOAD_DIR'], filename)
    if not os.path.isfile(filepath):
        abort(404)
    return send_file(filepath, conditional=True)


@app.route('/api/pi/<int:pi_id>/shipping-batches/<int:batch_id>/cancel', methods=['POST'])
@admin_required
def cancel_shipping_batch(pi_id, batch_id):
    pi = PI.query.get_or_404(pi_id)
    require_pi_access(pi)
    batch = ShippingBatch.query.filter_by(id=batch_id, pi_id=pi.id).first_or_404()
    data = request.get_json(silent=True) or {}
    if data.get('version') != pi.version:
        return jsonify(success=False, error='订单已更新，请刷新后重试。'), 409
    if pi.shipping_paused:
        return jsonify(success=False, error='发货记录已暂停，请先恢复。'), 409
    before = batch_snapshot(batch)
    batch.status = 'cancelled'
    batch.is_final = False
    batch.updated_by = get_current_user().username
    sync_summary(pi)
    _audit('cancel', 'shipping_batch', batch.id, '撤销 PI %s 第 %s 批发货' % (pi.pi_number, batch.batch_no),
           before=before, after=batch_snapshot(batch))
    try:
        db.session.commit()
    except StaleDataError:
        db.session.rollback()
        return jsonify(success=False, error='订单已更新，请刷新后重试。'), 409
    return jsonify(_shipping_record_payload(pi))


@app.route('/api/pi/<int:pi_id>/dispatch', methods=['POST'])
@login_required
def api_pi_dispatch(pi_id):
    """Save arrangements, costs and shipment in one versioned transaction."""
    pi = PI.query.get_or_404(pi_id)
    require_pi_access(pi)
    uploaded = []
    try:
        data = json.loads(request.form.get('payload', '{}'))
        if not isinstance(data, dict):
            raise ValueError('保存参数无效。')
        token = str(data.get('token') or '')
        if not re.fullmatch(r'[a-zA-Z0-9-]{16,64}', token):
            raise ValueError('请求标识无效，请重新打开窗口。')
        previous = db.session.get(DispatchSubmission, token)
        if previous:
            if previous.pi_id != pi.id:
                raise ValueError('请求标识不匹配。')
            return jsonify(_shipping_record_payload(pi))
        if data.get('version') != pi.version:
            return jsonify(success=False, error='此订单已被更新，请关闭窗口刷新后重试；当前输入尚未保存。'), 409
        complete = data.get('action') == 'complete'
        advancing = data.get('action') == 'next'
        confirming_no_expenses = data.get('action') == 'confirm_no_expenses'
        step = data.get('step', '')
        if step not in ('', 'forwarder', 'expenses', 'shipping'):
            raise ValueError('保存分页无效。')
        if data.get('action') not in ('save', 'next', 'complete', 'confirm_no_expenses') or (advancing and step not in ('forwarder', 'expenses')):
            raise ValueError('保存操作无效。')
        if confirming_no_expenses and step != 'expenses':
            raise ValueError('请在费用情况页确认无费用。')
        existing_expenses = Expense.query.filter_by(pi_id=pi.id).all()
        expense_count = len(existing_expenses)
        if complete:
            if pi.shipping_paused:
                raise ValueError('发货已暂停，请管理员先恢复原记录。')
            if not pi.actual_payment_complete or (pi.received_amount or 0) <= 0:
                raise ValueError('必须实际回款付清尾款后才能发货。')
            if not pi.freight_forwarder or pi.customs_required is None:
                raise ValueError('请先保存货代和报关情况。')
            if not expense_count:
                raise ValueError('请先在费用情况页保存至少一条费用记录，金额可以为 0。')
        forwarder = _managed_field_value('freight_forwarder', data.get('freight_forwarder'), pi.freight_forwarder)
        required = data.get('customs_required')
        if required is not None and not isinstance(required, bool):
            raise ValueError('报关选项无效。')
        if len(forwarder) > 200 or ((complete or advancing) and (not forwarder or required is None)):
            raise ValueError('请先选择货代和是否正式报关，再进行下一步。')
        customs_note = str(data.get('customs_note') or '').strip()
        if len(customs_note) > 500:
            raise ValueError('补充说明不能超过 500 字。')
        rows = data.get('expenses', [])
        if not isinstance(rows, list) or len(rows) > 50:
            raise ValueError('一次最多登记 50 笔费用。')
        if confirming_no_expenses and (rows or any(key.startswith('expense_attachment_') for key in request.files)
                                       or any(not e.is_no_expense_confirmation for e in existing_expenses)):
            raise ValueError('已有或正在新增费用，请核对费用记录，不能同时确认无费用。')
        expenses = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('费用参数无效。')
            category = _managed_field_value('expense_category', row.get('category'))
            if row.get('amount') is None or isinstance(row.get('amount'), bool) or not str(row['amount']).strip():
                raise ValueError('请填写费用金额，无费用时请明确填写 0。')
            amount = round(_nonnegative_float(row.get('amount'), '费用金额'), 2)
            note = str(row.get('note') or '').strip()
            if not category or len(category) > 200 or len(note) > 500:
                raise ValueError('请完整填写费用类别和金额（可以为 0），备注最多 500 字。')
            expenses.append(Expense(pi_id=pi.id, category=category, amount=amount, currency='RMB', note=note))
        if confirming_no_expenses and not existing_expenses:
            expenses.append(Expense(pi_id=pi.id, category='无费用确认', amount=0, currency='RMB', note='已确认无费用产生'))
        if step == 'expenses' and not expense_count and not expenses:
            raise ValueError('费用情况必须登记至少一条记录，金额可以为 0。')
        no_expenses = data.get('no_expenses') is True
        if no_expenses and (pi.expenses or expenses):
            raise ValueError('已有或正在新增费用，不能同时勾选无费用。')
        if existing_expenses or expenses:
            no_expenses = all(e.is_no_expense_confirmation for e in existing_expenses + expenses)
        edit_shipping = complete or data.get('edit_shipping') is True
        if edit_shipping and pi.shipping_paused:
            raise ValueError('发货已暂停，请管理员先恢复原发货记录。')
        batch = None
        batch_before = None
        if edit_shipping:
            batches = ensure_batches(pi)
            if data.get('batch_id') is not None and (type(data['batch_id']) is not int or data['batch_id'] <= 0):
                raise ValueError('发货批次编号无效。')
            if not isinstance(data.get('new_batch', False), bool):
                raise ValueError('新增批次参数无效。')
            if data.get('new_batch') is True:
                if data.get('batch_id') is not None:
                    raise ValueError('新批次不能带有已有批次编号。')
                if any(b.status == 'draft' for b in batches):
                    raise ValueError('请先完成已有草稿批次，再新增发货批次。')
            elif data.get('batch_id') is not None:
                batch = next((b for b in batches if b.id == data['batch_id']), None)
                if not batch:
                    raise ValueError('没有找到本订单的发货批次，请刷新重试。')
            else:
                active = [b for b in batches if b.status != 'cancelled']
                batch = active[-1] if active else None
            if batch and batch.status == 'cancelled':
                raise ValueError('已撤销的发货批次不能修改。')
            if complete and batch and batch.status == 'shipped':
                raise ValueError('本批已登记发货，请点击新增发货批次。')
            if batch:
                batch_before = batch_snapshot(batch)
            if not isinstance(data.get('final_batch', True), bool):
                raise ValueError('请选择是否为最后一批。')
        shipping_date = None
        if edit_shipping:
            raw_date = str(data.get('shipping_date') or '').strip()
            if raw_date:
                shipping_date = date.fromisoformat(raw_date)
            if (complete or (batch and batch.status == 'shipped')) and not shipping_date:
                raise ValueError('请选择发货日期。')
            tracking = str(data.get('tracking_no') or '').strip()
            shipping_note = str(data.get('shipping_note') or '').strip()
            if len(tracking) > 200 or len(shipping_note) > 1000:
                raise ValueError('物流单号最多 200 字，发货备注最多 1000 字。')

        def save_image(key):
            file = request.files.get(key)
            if not file or not file.filename:
                return ''
            file.stream.seek(0, os.SEEK_END)
            size = file.stream.tell()
            file.stream.seek(0)
            if size > 12 * 1024 * 1024:
                raise ValueError('每张图片最大 12 MB。')
            filename = _save_upload(file)
            if not filename:
                raise ValueError('图片必须是有效的 JPG、PNG、WebP 或 GIF。')
            uploaded.append(filename)
            return filename

        fields = ['freight_forwarder', 'customs_required', 'customs_note', 'dispatch_no_expenses',
                  'shipping_completed', 'shipping_date', 'shipping_tracking_no', 'shipping_record_note',
                  'shipping_attachment', 'shipping_recorded_at', 'shipping_recorded_by']
        before = _snapshot(pi, fields)
        pi.freight_forwarder = forwarder
        pi.customs_required = required
        pi.customs_note = customs_note
        pi.dispatch_no_expenses = no_expenses
        # Always update a PI column so expense-only submissions also take the version lock.
        pi.customs_recorded_at = datetime.utcnow()
        pi.customs_recorded_by = get_current_user().username
        if edit_shipping:
            if batch is None:
                batch = ShippingBatch(batch_no=max([b.batch_no for b in pi.shipping_batches] or [0]) + 1,
                                      status='draft', is_final=False)
                pi.shipping_batches.append(batch)
            batch.shipping_date = shipping_date
            batch.tracking_no = tracking
            batch.note = shipping_note
            batch.updated_by = get_current_user().username
            if batch.status == 'draft':
                batch.is_final = data.get('final_batch', True)
            attachment = save_image('shipping_attachment')
            if attachment:
                batch.attachment = attachment
            if complete:
                # Only the newest registered batch can finish the entire order.
                for old in pi.shipping_batches:
                    old.is_final = False
                batch.status = 'shipped'
                batch.is_final = data.get('final_batch', True)
                batch.recorded_at = datetime.utcnow()
                batch.recorded_by = get_current_user().username
            sync_summary(pi)
        for i, expense in enumerate(expenses):
            expense.attachment = save_image('expense_attachment_' + str(i))
            db.session.add(expense)
        db.session.add(DispatchSubmission(token=token, pi_id=pi.id))
        db.session.flush()
        if batch:
            _audit('update' if batch_before else 'create', 'shipping_batch', batch.id,
                   ('登记' if complete else '保存') + ' PI ' + pi.pi_number + ' 第 %s 批发货' % batch.batch_no,
                   before=batch_before, after=batch_snapshot(batch))
        for expense in expenses:
            summary = f'PI {pi.pi_number} 确认无费用产生' if expense.is_no_expense_confirmation else f'登记 PI {pi.pi_number} 真实成本'
            _audit('create', 'expense', expense.id, summary, after=expense.to_dict())
        _audit('update', 'pi', pi.id, ('确认整单发货完成' if pi.shipping_completed else '登记分批发货') if complete else ('确认无费用产生' if confirming_no_expenses else '保存报关/发货信息'),
               before=before, after=_snapshot(pi, fields))
        if complete:
            _record_pi_shipment_activity(pi, batch.shipping_date, batch.tracking_no, batch_number=batch.batch_no)
        db.session.commit()
        return jsonify(_shipping_record_payload(pi))
    except (ValueError, TypeError) as exc:
        db.session.rollback()
        error, status = str(exc), 400
    except (StaleDataError, IntegrityError):
        db.session.rollback()
        previous = db.session.get(DispatchSubmission, token)
        if previous and previous.pi_id == pi_id:
            for filename in uploaded:
                path = os.path.join(current_app.config['UPLOAD_DIR'], filename)
                if os.path.isfile(path):
                    os.remove(path)
            return jsonify(_shipping_record_payload(db.session.get(PI, pi_id)))
        error, status = '订单已被其他操作更新，请刷新后重试。', 409
    except Exception:
        db.session.rollback()
        for filename in uploaded:
            path = os.path.join(current_app.config['UPLOAD_DIR'], filename)
            if os.path.isfile(path):
                os.remove(path)
        raise
    for filename in uploaded:
        path = os.path.join(current_app.config['UPLOAD_DIR'], filename)
        if os.path.isfile(path):
            os.remove(path)
    return jsonify(success=False, error=error), status


@app.route('/api/pi/<int:pi_id>/shipping-record', methods=['GET', 'POST'])
@login_required
def api_pi_shipping_record(pi_id):
    """Read or create the shipment record for an accessible PI."""
    pi = PI.query.options(
        joinedload(PI.items).joinedload(PIItem.product)
    ).filter_by(id=pi_id).first_or_404()
    require_pi_access(pi)

    if request.method == 'GET':
        return jsonify(_shipping_record_payload(pi))

    if pi.shipping_batches:
        return jsonify(success=False, error='请刷新页面，通过发货批次登记、编辑或撤销发货。'), 409
    if pi.shipping_paused:
        return jsonify(success=False, error='发货记录已暂停，请在采购页恢复原记录。'), 409
    if pi.shipping_completed:
        return jsonify({'success': False, 'error': '该 PI 已登记发货，请直接查看发货记录。'}), 409
    if (pi.received_amount or 0) <= 0:
        return jsonify({'success': False, 'error': '该 PI 尚未回款，不能登记发货。'}), 400
    if not pi.actual_payment_complete:
        return jsonify({'success': False, 'error': '必须实际回款付清尾款后才能发货。'}), 400
    if not pi.freight_forwarder or pi.customs_required is None:
        return jsonify(success=False, error='请先保存货代和报关情况。'), 400
    if not Expense.query.filter_by(pi_id=pi.id).first():
        return jsonify(success=False, error='请先登记至少一条费用记录，金额可以为 0。'), 400

    payload = request.get_json(silent=True) or request.form
    shipping_date_value = str(payload.get('shipping_date') or '').strip()
    try:
        parsed_shipping_date = date.fromisoformat(shipping_date_value)
    except ValueError:
        return jsonify({'success': False, 'error': '请选择正确的发货日期。'}), 400

    tracking_no = str(payload.get('tracking_no') or '').strip()
    note = str(payload.get('note') or '').strip()
    if len(tracking_no) > 200:
        return jsonify({'success': False, 'error': '物流单号不能超过 200 个字符。'}), 400
    if len(note) > 1000:
        return jsonify({'success': False, 'error': '备注不能超过 1000 个字符。'}), 400

    attachment_name = ''
    attachment_file = request.files.get('attachment')
    if attachment_file and attachment_file.filename:
        attachment_file.stream.seek(0, os.SEEK_END)
        attachment_size = attachment_file.stream.tell()
        attachment_file.stream.seek(0)
        if attachment_size > 12 * 1024 * 1024:
            return jsonify({'success': False, 'error': '发货图片不能超过 12 MB。'}), 400
        attachment_name = _save_upload(attachment_file)
        if not attachment_name:
            return jsonify({'success': False, 'error': '请选择有效的 JPG、PNG、WebP 或 GIF 图片。'}), 400

    fields = [
        'shipping_completed', 'shipping_date', 'shipping_tracking_no',
        'shipping_record_note', 'shipping_attachment', 'shipping_recorded_at',
        'shipping_recorded_by', 'procurement_status',
    ]
    before = _snapshot(pi, fields)
    pi.shipping_attachment = attachment_name
    pi.shipping_completed = True
    pi.shipping_date = parsed_shipping_date
    pi.shipping_tracking_no = tracking_no
    pi.shipping_record_note = note
    pi.shipping_recorded_at = datetime.utcnow()
    pi.shipping_recorded_by = get_current_user().username
    pi.procurement_status = '发货完成'
    ensure_batches(pi)
    _audit(
        'update', 'pi', pi.id,
        f'登记 PI {pi.pi_number} 发货完成',
        before=before,
        after=_snapshot(pi, fields),
    )
    _record_pi_shipment_activity(pi, parsed_shipping_date, tracking_no)
    try:
        db.session.commit()
    except StaleDataError:
        db.session.rollback()
        if attachment_name:
            os.remove(os.path.join(current_app.config['UPLOAD_DIR'], attachment_name))
        return jsonify({'success': False, 'error': '该 PI 已被其他用户更新，请刷新后重试。'}), 409
    except Exception:
        db.session.rollback()
        if attachment_name:
            os.remove(os.path.join(current_app.config['UPLOAD_DIR'], attachment_name))
        raise
    return jsonify(_shipping_record_payload(pi))


@app.route('/api/pi/<int:pi_id>/shipping-complete', methods=['POST'])
@admin_required
def api_pi_shipping_complete(pi_id):
    """Legacy admin compatibility endpoint; the UI uses shipping records."""
    pi = PI.query.options(db.joinedload(PI.items).joinedload(PIItem.product)).filter_by(id=pi_id).first_or_404()
    if pi.deleted_at is not None:
        abort(404)
    if pi.shipping_batches:
        return jsonify(success=False, error='请刷新页面，通过发货批次登记、编辑或撤销发货。'), 409
    if pi.shipping_paused:
        return jsonify(success=False, error='发货记录已暂停，请在采购页恢复原记录。'), 409
    if (pi.received_amount or 0) <= 0:
        return jsonify({'success': False, 'error': '该 PI 尚未回款，不能确认发货完成。'}), 400
    data = request.get_json(silent=True) or {}
    completed = data.get('completed', True)
    if not isinstance(completed, bool):
        return jsonify({'success': False, 'error': '发货确认参数无效。'}), 400
    if not completed and pi.shipping_completed and data.get('confirm_downstream_reset') is not True:
        return jsonify({
            'success': False,
            'error': '撤销发货需要单独确认。该操作会清空发货日期、物流单号、备注、登记人和登记时间；回款、采购、装箱及报关记录不会改变。',
            'confirmation_required': True,
            'affected_fields': [
                '发货完成状态', '发货日期', '物流单号', '发货备注', '登记人', '登记时间',
            ],
            'preserved_records': ['回款', '采购', '装箱', '报关'],
        }), 409
    if completed:
        if not pi.actual_payment_complete:
            return jsonify({'success': False, 'error': '必须实际回款付清尾款后才能发货。'}), 400
        if not pi.freight_forwarder or pi.customs_required is None:
            return jsonify(success=False, error='请先保存货代和报关情况。'), 400
        if not Expense.query.filter_by(pi_id=pi.id).first():
            return jsonify(success=False, error='请先登记至少一条费用记录，金额可以为 0。'), 400
    fields = [
        'shipping_completed', 'shipping_date', 'shipping_tracking_no',
        'shipping_record_note', 'shipping_recorded_at', 'shipping_recorded_by',
        'procurement_status',
    ]
    before = _snapshot(pi, fields)
    previous = pi.effective_procurement_status
    pi.shipping_completed = completed
    if completed:
        pi.shipping_date = pi.shipping_date or date.today()
        pi.shipping_tracking_no = str(data.get('tracking_no') or pi.shipping_tracking_no or '')[:200]
        pi.shipping_record_note = str(data.get('note') or pi.shipping_record_note or '')[:1000]
        pi.shipping_recorded_at = pi.shipping_recorded_at or datetime.utcnow()
        pi.shipping_recorded_by = pi.shipping_recorded_by or get_current_user().username
    else:
        pi.shipping_date = None
        pi.shipping_tracking_no = ''
        pi.shipping_record_note = ''
        pi.shipping_attachment = ''
        pi.shipping_recorded_at = None
        pi.shipping_recorded_by = ''
    pi.procurement_status = '发货完成' if completed else ('采购完成' if pi.procurement_confirmed else '待采购')
    if completed:
        ensure_batches(pi)
    _audit(
        'update', 'pi', pi.id,
        f'订单进度：{previous} → {pi.procurement_status}',
        before=before, after=_snapshot(pi, fields),
    )
    if completed and not before['shipping_completed']:
        _record_pi_shipment_activity(pi, pi.shipping_date, pi.shipping_tracking_no)
    db.session.commit()
    return jsonify({'success': True, 'procurement_status': pi.effective_procurement_status,
                    'version': pi.version})


@app.route('/api/pi/<int:pi_id>/procurement-progress')
@login_required
def api_pi_procurement_progress(pi_id):
    pi = PI.query.get_or_404(pi_id)
    require_pi_access(pi)
    purchased = dict(db.session.query(
        Procurement.pi_item_id, func.sum(Procurement.quantity)
    ).filter(
        Procurement.pi_id == pi.id,
        Procurement.supplier_id.isnot(None),
        Procurement.unit_price >= 0,
    ).group_by(Procurement.pi_item_id).all())
    items = []
    for item in sorted(pi.items, key=lambda item: (item.sort_order or 0, item.id)):
        quantity = int(item.quantity or 0)
        actual = int(purchased.get(item.id, 0) or 0)
        items.append({
            'name': item.display_name,
            'code': item.display_code,
            'specification': item.display_specification,
            'quantity': quantity,
            'purchased': actual,
            'remaining': max(quantity - actual, 0),
            'status': '已采购' if quantity > 0 and actual >= quantity else ('部分采购' if actual > 0 else '未采购'),
        })
    return jsonify({'pi_number': pi.pi_number, 'items': items})


@app.route('/api/procurement/<int:pi_id>')
@admin_required
def api_procurement_get(pi_id):
    """Get all procurement items for a PI with product names and images."""
    procs = Procurement.query.filter_by(pi_id=pi_id).all()
    result = []
    for p in procs:
        d = p.to_dict()
        if p.pi_item:
            d['pi_item_name'] = p.purchase_name
            d['pi_item_cn'] = p.purchase_chinese_name
            d['pi_item_code'] = p.purchase_code
            d['pi_item_specification'] = p.purchase_specification
            d['pi_item_image'] = p.purchase_image
        if p.pi_item:
            d['pi_unit_price'] = p.pi_item.unit_price
            d['pi_quantity'] = p.pi_item.quantity
        result.append(d)
    return jsonify(result)


@app.route('/backup')
@admin_required
def backup_page():
    """Backup management page."""
    backup_dir = app.config['BACKUP_DIR']
    os.makedirs(backup_dir, exist_ok=True)

    # List existing backups
    backups = []
    if os.path.exists(backup_dir):
        for f in sorted(os.listdir(backup_dir), reverse=True):
            if f.endswith('.zip') and f.startswith('backup_'):
                fp = os.path.join(backup_dir, f)
                size_mb = os.path.getsize(fp) / (1024 * 1024)
                mtime = datetime.fromtimestamp(os.path.getmtime(fp))
                backups.append({
                    'filename': f,
                    'size_mb': f'{size_mb:.1f} MB',
                    'date': mtime.strftime('%Y-%m-%d %H:%M'),
                })

    return render_template('backup.html', backups=backups)


@app.route('/backup/create', methods=['POST'])
@admin_required
def backup_create():
    """Create a full backup zip (database + uploads)."""
    backup_dir = app.config['BACKUP_DIR']
    os.makedirs(backup_dir, exist_ok=True)

    timestamp = date.today().strftime('%Y%m%d')
    backup_name = f'backup_{timestamp}.zip'
    backup_path = os.path.join(backup_dir, backup_name)

    # If backup already exists today, add sequence number
    seq = 1
    while os.path.exists(backup_path):
        backup_name = f'backup_{timestamp}_{seq:02d}.zip'
        backup_path = os.path.join(backup_dir, backup_name)
        seq += 1

    try:
        temp_db_path = ''
        with zipfile.ZipFile(backup_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            # Add database
            db_dir = os.environ.get('DATABASE_DIR', os.path.join(APP_ROOT, 'instance'))
            db_path = os.path.join(db_dir, 'pi_manager.db')
            if os.path.exists(db_path):
                fd, temp_db_path = tempfile.mkstemp(suffix='.db')
                os.close(fd)
                with sqlite3.connect(db_path, timeout=30) as source, sqlite3.connect(temp_db_path) as target:
                    source.backup(target)
                zf.write(temp_db_path, 'instance/pi_manager.db')

            # Add uploads directory
            uploads_dir = app.config['UPLOAD_DIR']
            if os.path.exists(uploads_dir):
                for root, dirs, files in os.walk(uploads_dir):
                    for fn in files:
                        fp = os.path.join(root, fn)
                        arcname = os.path.join('uploads', os.path.relpath(fp, uploads_dir))
                        zf.write(fp, arcname)

            if os.path.exists(SETTINGS_FILE):
                zf.write(SETTINGS_FILE, 'settings.json')

            # Add company config info
            info = (
                f"Backup created: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"Project: PI Management System\n"
                f"Company: {COMPANY_CONFIG['name']}\n"
            )
            zf.writestr('backup_info.txt', info)

        size_mb = os.path.getsize(backup_path) / (1024 * 1024)
        flash(f'备份已创建：{backup_name}（{size_mb:.1f} MB）', 'success')
    except Exception as e:
        flash(f'备份失败：{str(e)}', 'danger')
    finally:
        if temp_db_path and os.path.exists(temp_db_path):
            os.remove(temp_db_path)

    return redirect(url_for('backup_page'))


@app.route('/backup/download/<filename>')
@admin_required
def backup_download(filename):
    """Download a backup zip file."""
    backup_dir = app.config['BACKUP_DIR']
    filepath = os.path.join(backup_dir, secure_filename(filename))
    if not os.path.exists(filepath):
        flash('未找到备份文件。', 'danger')
        return redirect(url_for('backup_page'))
    return send_file(filepath, as_attachment=True, download_name=filename)


@app.route('/backup/delete/<filename>', methods=['POST'])
@admin_required
def backup_delete(filename):
    """Delete a backup zip file."""
    backup_dir = app.config['BACKUP_DIR']
    filepath = os.path.join(backup_dir, secure_filename(filename))
    if os.path.exists(filepath):
        os.remove(filepath)
        flash(f'备份 {filename} 已删除。', 'success')
    return redirect(url_for('backup_page'))


# ═══════════════════════════════════════════════════════════════════════
#  Context processors — inject globals into templates
# ═══════════════════════════════════════════════════════════════════════

@app.context_processor
def inject_globals():
    user = get_current_user()
    settings = _load_settings()
    return {
        'company': COMPANY_CONFIG,
        'app_root': APP_ROOT,
        'all_salespersons': Salesperson.query.order_by(Salesperson.name).all(),
        'all_accounts': Account.query.order_by(Account.name).all(),
        'shipping_note_options': _field_options('shipping_note'),
        'expense_category_options': _field_options('expense_category'),
        'freight_forwarder_options': _field_options('freight_forwarder'),
        'price_terms_options': _field_options('price_terms'),
        'delivery_time_options': _field_options('delivery_time'),
        'current_user': user,
        'is_admin': is_admin(),
        'exchange_rate': _get_exchange_rate(),
        'currency_symbol': currency_symbol,
        'currency_options': currency_options,
        'currency_allowed': currency_allowed,
        'currency_symbols': {c.code:c.symbol for c in Currency.query.all()},
        'currency_to_usd': currency_to_usd,
        'today_str': date.today().strftime('%Y-%m-%d'),
        'maintenance': _maintenance_state(settings),
    }


# ═══════════════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════════════

from finance_web import register_finance_web
from template_office import register_template_office
register_departments(app, admin_required=admin_required, audit=_audit)
register_online_office(app, login_required=login_required, current_user=get_current_user,
                       require_pi_access=require_pi_access, active_templates=_active_export_templates,
                       build_workbook=_build_online_export_workbook, audit=_audit)
register_template_office(app, admin_required=admin_required, current_user=get_current_user,
                         current_password_required=_require_current_password, template_path=_template_file_path,
                         validate_source=_validate_document_template_source, audit=_audit)
register_payroll(app, admin_required=admin_required, current_user=get_current_user,
                 audit=_audit, receipt_query=performance_receipts)
register_finance_web(app, admin_required=admin_required, current_user=get_current_user, audit=_audit,
                     recalculate_customer=_recalculate_customer_deal)

from mobile_web import register_mobile_web
register_mobile_web(app)

from mobile_photos import register_mobile_photos
register_mobile_photos(
    app, current_user=get_current_user, is_admin=is_admin, login=login,
    customer_access=require_customer_access, pi_access=require_pi_access,
    validate_file=_validate_customer_file, save_file=_save_customer_file,
    remove_file=_remove_upload, audit=_audit, thumbnail=_ensure_product_thumbnail,
)

@app.route('/exchange-rates')
@login_required
def exchange_rates_page():
    response = make_response(render_template(
        'exchange_rates.html', business_rate=_get_exchange_rate()))
    response.headers['Cache-Control'] = 'no-store'
    return response


register_currency_management(app, login_required=login_required, admin_required=admin_required,
                             audit=_audit, password=_require_current_password)


@app.get('/api/exchange-rates/currency/<code>')
@login_required
def currency_reference_api(code):
    from models import Currency
    from fx_rates import currency_reference_rates
    if db.session.get(Currency,code) is None:
        abort(404)
    try:
        raw = request.args.get('date','').strip()
        on = date.fromisoformat(raw) if raw else None
        response = jsonify(currency_reference_rates(code,on))
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        return jsonify(error='该日期参考汇率暂时无法获取，请稍后重试。'),503


@app.route('/api/exchange-rates/current')
@login_required
def current_reference_rates():
    from fx_rates import usd_reference_rates
    try:
        raw_date = request.args.get('date', '').strip()
        on = date.fromisoformat(raw_date) if raw_date else None
    except ValueError:
        return jsonify(error='参考日期格式不正确。'), 400
    if on and on > (datetime.utcnow() + timedelta(hours=8)).date():
        return jsonify(error='参考日期不能晚于今天。'), 400
    try:
        response = jsonify(usd_reference_rates(on))
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        app.logger.warning('Current reference retrieval failed', exc_info=True)
        return jsonify(error='参考汇率暂时无法获取，请稍后重试。'), 503


@app.route('/api/exchange-rates/eur')
@login_required
def eur_reference_rates():
    from fx_rates import latest_eur_rates
    try:
        response = jsonify(latest_eur_rates())
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        app.logger.warning('EUR reference rate retrieval failed', exc_info=True)
        return jsonify(error='参考汇率暂时无法获取，请手动填写两项欧元汇率。'), 503


register_filter_reset(app)

if __name__ == '__main__':
    print(f"App root: {APP_ROOT}")
    print(f"Database: {os.path.join(os.environ.get('DATABASE_DIR', os.path.join(APP_ROOT, 'instance')), 'pi_manager.db')}")
    print(f"PDF directory: {app.config['PDF_DIR']}")
    print("Starting development server on http://127.0.0.1:5000 ...")
    app.run(host='127.0.0.1', port=5000, debug=False)
