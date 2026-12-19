from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import validates
from country_names import normalize_country
from datetime import datetime, date, timedelta

db = SQLAlchemy()


class CustomerType(db.Model):
    """Administrator-managed customer category used for filtering and follow-up."""
    __tablename__ = 'customer_types'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    # Built-in codes preserve the meaning of the categories migrated from the
    # former priority_level field even when an administrator renames them.
    code = db.Column(db.String(30), nullable=True, unique=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    active = db.Column(db.Boolean, nullable=False, default=True)
    default_follow_up_days = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )


class Customer(db.Model):
    __tablename__ = 'customers'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    country = db.Column(db.String(100), default='')

    @validates('country')
    def normalize_country_value(self, key, value):
        return normalize_country(value)

    contact_person = db.Column(db.String(100), default='')
    email = db.Column(db.String(200), default='')
    phone = db.Column(db.String(50), default='')
    contacts = db.Column(db.JSON, nullable=True)

    @property
    def contact_entries(self):
        if self.contacts is not None:
            return self.contacts
        if self.contact_person or self.email or self.phone:
            return [{'id': 'legacy', 'name': self.contact_person or '',
                     'email': self.email or '', 'phone': self.phone or '',
                     'position': '', 'whatsapp': '', 'wechat': '', 'note': '', 'is_default': True}]
        return []

    address = db.Column(db.Text, default='')
    salesperson = db.Column(db.String(100), default='')
    total_deal_usd = db.Column(db.Float, default=0.0)
    historical_deal_usd = db.Column(db.Float, nullable=False, default=0.0)
    historical_deal_cutoff = db.Column(db.Date, nullable=True)
    historical_deal_note = db.Column(db.Text, default='')
    image = db.Column(db.String(500), default='')
    notes = db.Column(db.Text, default='')
    source_id = db.Column(db.Integer, db.ForeignKey('field_options.id'), nullable=True, index=True)
    source_option = db.relationship('FieldOption')
    customer_type_id = db.Column(
        db.Integer, db.ForeignKey('customer_types.id'), nullable=True, index=True,
    )
    customer_type_option = db.relationship('CustomerType', lazy='joined')
    # Retained during migration so historical releases and old backups remain
    # readable.  New category selection uses customer_type_id.
    priority_level = db.Column(db.String(20), nullable=False, default='normal')
    follow_up_status = db.Column(db.String(20), nullable=False, default='needs_followup')
    next_follow_up_date = db.Column(db.Date, nullable=True, index=True)
    last_follow_up_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {'version_id_col': version}

    pis = db.relationship('PI', backref='customer', lazy=True, cascade='all, delete-orphan')
    follow_ups = db.relationship('CustomerFollowUp', backref='customer', lazy=True,
                                 cascade='all, delete-orphan', order_by='CustomerFollowUp.contacted_at.desc()')

    @property
    def cumulative_deal_usd(self):
        return round((self.total_deal_usd or 0) + (self.historical_deal_usd or 0), 2)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'country': self.country,
            'contacts': self.contact_entries,
            'contact_person': self.contact_person,
            'email': self.email,
            'phone': self.phone,
            'address': self.address,
            'salesperson': self.salesperson,
            'total_deal_usd': self.total_deal_usd,
            'historical_deal_usd': self.historical_deal_usd,
            'historical_deal_cutoff': self.historical_deal_cutoff.isoformat() if self.historical_deal_cutoff else None,
            'historical_deal_note': self.historical_deal_note,
            'cumulative_deal_usd': self.cumulative_deal_usd,
            'image': self.image,
            'notes': self.notes,
            'customer_type_id': self.customer_type_id,
            'customer_type_name': self.customer_type_option.name if self.customer_type_option else self.customer_type_label,
            'priority_level': self.priority_level,
            'follow_up_status': self.follow_up_status,
            'next_follow_up_date': self.next_follow_up_date.isoformat() if self.next_follow_up_date else None,
            'last_follow_up_at': self.last_follow_up_at.isoformat() if self.last_follow_up_at else None,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else '',
            'version': self.version,
        }

    @property
    def customer_type(self):
        if self.customer_type_option:
            return self.customer_type_option.code or 'custom'
        if self.priority_level == 'invalid':
            return 'invalid'
        if self.priority_level == 'key':
            return 'key'
        return 'converted' if self.cumulative_deal_usd > 0 else 'potential'

    @property
    def customer_type_label(self):
        if self.customer_type_option:
            return self.customer_type_option.name
        return {
            'potential': '潜在客户', 'converted': '成交客户',
            'key': '重点客户', 'invalid': '无效客户',
        }[self.customer_type]


class CustomerFollowUp(db.Model):
    __tablename__ = 'customer_follow_ups'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    event_type = db.Column(db.String(32), nullable=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id', ondelete='SET NULL'), nullable=True)
    content = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='needs_followup')
    contacted_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    next_follow_up_date = db.Column(db.Date, nullable=True)
    created_by = db.Column(db.String(100), nullable=False, default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class CustomerFolder(db.Model):
    """A named subfolder under a customer's general files."""
    __tablename__ = 'customer_folders'
    __table_args__ = (db.UniqueConstraint('customer_id', 'name'),)

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False)
    name = db.Column(db.String(100, collation='NOCASE'), nullable=False)

    customer = db.relationship('Customer', backref=db.backref('folders', cascade='all, delete-orphan'))


class CustomerFile(db.Model):
    """A private file in general customer files, a named subfolder, or a PI folder."""
    __tablename__ = 'customer_files'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=True, index=True)
    folder_id = db.Column(db.Integer, db.ForeignKey('customer_folders.id'), nullable=True)
    stored_name = db.Column(db.String(100), nullable=False, unique=True)
    original_name = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(100), nullable=False, default='application/octet-stream')
    size_bytes = db.Column(db.Integer, nullable=False, default=0)
    note = db.Column(db.String(300), nullable=False, default='')
    created_by = db.Column(db.String(100), nullable=False, default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)

    customer = db.relationship('Customer', backref=db.backref('files', lazy=True, cascade='all, delete-orphan'))
    pi = db.relationship('PI', backref=db.backref('customer_files', lazy=True))
    folder = db.relationship('CustomerFolder')

    @property
    def extension(self):
        return self.original_name.rsplit('.', 1)[-1].lower() if '.' in self.original_name else ''

    @property
    def is_previewable(self):
        return self.mime_type.startswith('image/') or self.mime_type == 'application/pdf'

    @property
    def size_label(self):
        if self.size_bytes < 1024:
            return f'{self.size_bytes} B'
        if self.size_bytes < 1024 * 1024:
            return f'{self.size_bytes / 1024:.1f} KB'
        return f'{self.size_bytes / (1024 * 1024):.1f} MB'


class Account(db.Model):
    __tablename__ = 'accounts'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)  # Display name
    company_name = db.Column(db.String(300), default='')
    country_region = db.Column(db.String(100), default='')
    beneficiary_address = db.Column(db.Text, default='')
    bank_name = db.Column(db.String(200), default='')
    bank_address = db.Column(db.Text, default='')
    account_no = db.Column(db.String(100), default='')
    swift_code = db.Column(db.String(50), default='')
    bank_code = db.Column(db.String(50), default='')
    branch_code = db.Column(db.String(50), default='')
    brand = db.Column(db.String(20), default='klista')  # comma-separated klista/qisuo; old single values remain valid
    currency = db.Column(db.String(3), default='USD')
    notes = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def brands(self):
        return [b for b in ('klista', 'qisuo') if b in (self.brand or '').split(',')]

    @property
    def brand_label(self):
        return ' / '.join(b.upper() for b in self.brands) or '未设置'

    @property
    def primary_brand(self):
        return self.brands[0] if self.brands else 'klista'

    def bank_info(self):
        parts = []
        if self.company_name: parts.append(f'Beneficiary: {self.company_name}')
        if self.account_no: parts.append(f'A/C: {self.account_no}')
        if self.country_region: parts.append(f'Country/Region: {self.country_region}')
        if self.beneficiary_address: parts.append(f'Beneficiary Address: {self.beneficiary_address}')
        if self.bank_name: parts.append(f'Bank Name: {self.bank_name}')
        if self.bank_address: parts.append(f'Bank Address: {self.bank_address}')
        if self.swift_code: parts.append(f'SWIFT: {self.swift_code}')
        if self.bank_code: parts.append(f'Bank Code: {self.bank_code}')
        if self.branch_code: parts.append(f'Branch Code: {self.branch_code}')
        if self.currency: parts.append(f'Currency: {self.currency}')
        return '\n'.join(parts)

    def snapshot(self):
        """Return the complete bank group used when a PI is issued."""
        return {
            'bank_beneficiary_name': self.company_name or '',
            'bank_account_no': self.account_no or '',
            'bank_country_region': self.country_region or '',
            'bank_beneficiary_address': self.beneficiary_address or '',
            'bank_name': self.bank_name or '',
            'bank_address': self.bank_address or '',
            'bank_swift_code': self.swift_code or '',
            'bank_code': self.bank_code or '',
            'bank_branch_code': self.branch_code or '',
            'bank_currency': (self.currency or '').upper(),
        }

    def to_dict(self):
        return {
            'id': self.id, 'name': self.name, 'company_name': self.company_name,
            'bank_name': self.bank_name, 'account_no': self.account_no,
            'country_region': self.country_region,
            'beneficiary_address': self.beneficiary_address,
            'bank_address': self.bank_address,
            'swift_code': self.swift_code, 'bank_code': self.bank_code,
            'branch_code': self.branch_code,
            'brand': self.brand, 'brands': self.brands, 'currency': self.currency, 'notes': self.notes,
        }


class FieldOption(db.Model):
    """Administrator-managed choices used by business forms."""
    __tablename__ = 'field_options'
    __table_args__ = (
        db.UniqueConstraint('field_key', 'value', name='uq_field_option_key_value'),
    )

    id = db.Column(db.Integer, primary_key=True)
    field_key = db.Column(db.String(50), nullable=False, index=True)
    value = db.Column(db.String(200), nullable=False)
    english_value = db.Column(db.String(200), nullable=False, default='')
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'field_key': self.field_key,
            'value': self.value,
            'english_value': self.english_value,
            'sort_order': self.sort_order,
        }


class ExportFilenameSettings(db.Model):
    __tablename__ = 'export_filename_settings'

    id = db.Column(db.Integer, primary_key=True)
    omit_pi_prefix = db.Column(db.Boolean, nullable=False, default=True)
    patterns = db.Column(db.JSON, nullable=False, default=dict)
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {'version_id_col': version}


class DocumentTemplate(db.Model):
    """Administrator-managed PI export template.

    Custom files are stored outside the public static directory.  ``filename``
    is deliberately a basename instead of an arbitrary path so a database row
    can never make the application read files outside the template directory.
    """
    __tablename__ = 'document_templates'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    code = db.Column(db.String(100), nullable=False, unique=True)
    template_type = db.Column(db.String(20), nullable=False, default='xlsx')
    filename = db.Column(db.String(255), nullable=False, default='')
    active = db.Column(db.Boolean, nullable=False, default=True)
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    notes = db.Column(db.Text, default='')
    created_by = db.Column(db.String(100), default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'code': self.code,
            'template_type': self.template_type,
            'filename': self.filename,
            'active': self.active,
            'is_default': self.is_default,
            'notes': self.notes,
            'created_by': self.created_by,
            'created_at': self.created_at.isoformat() if self.created_at else '',
        }


class OfficeExportDraft(db.Model):
    """Private workbook copy for a template and optional saved PI version."""

    __tablename__ = 'office_export_drafts'
    __table_args__ = (db.UniqueConstraint('pi_id', 'user_id', 'template_id', 'source_version'),)

    id = db.Column(db.String(32), primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id', ondelete='CASCADE'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    template_id = db.Column(db.Integer, nullable=False)
    source_version = db.Column(db.Integer, nullable=False, server_default='0')
    filename = db.Column(db.String(255), nullable=False)
    workbook = db.deferred(db.Column(db.LargeBinary, nullable=False))
    key = db.Column(db.String(32), nullable=False)
    closed = db.Column(db.Boolean, nullable=False, default=False)
    revision = db.Column(db.Integer, nullable=False, default=1)
    save_request = db.Column(db.String(32), nullable=False, default='')
    save_state = db.Column(db.String(12), nullable=False, default='saved')
    save_started_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, nullable=False, index=True, default=datetime.utcnow)


class OfficeTemplateDraft(db.Model):
    """Private administrator workspace for editing a shared template."""

    __tablename__ = 'office_template_drafts'
    __table_args__ = (db.UniqueConstraint('template_id', 'user_id'),)

    id = db.Column(db.String(32), primary_key=True)
    template_id = db.Column(db.Integer, db.ForeignKey('document_templates.id', ondelete='CASCADE'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    auth_version = db.Column(db.Integer, nullable=False)
    base_filename = db.Column(db.String(255), nullable=False)
    workbook = db.deferred(db.Column(db.LargeBinary, nullable=False))
    key = db.Column(db.String(32), nullable=False)
    closed = db.Column(db.Boolean, nullable=False, default=False)
    revision = db.Column(db.Integer, nullable=False, default=1)
    save_request = db.Column(db.String(32), nullable=False, default='')
    save_state = db.Column(db.String(12), nullable=False, default='saved')
    save_started_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, nullable=False, index=True, default=datetime.utcnow)


class Currency(db.Model):
    __tablename__ = 'currencies'
    code = db.Column(db.String(3), primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    symbol = db.Column(db.String(12), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    verified_at = db.Column(db.DateTime, nullable=True)


class Payment(db.Model):
    __tablename__ = 'payments'

    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    performance_usd_rate = db.Column(db.Float, nullable=True)
    performance_date = db.Column(db.Date, nullable=True)
    performance_reference_date = db.Column(db.String(10), default='')
    performance_source = db.Column(db.String(100), default='')
    fee = db.Column(db.Float, default=0.0)
    order_no = db.Column(db.String(200), default='')
    order_no_normalized = db.Column(db.String(200), nullable=True)
    idempotency_key = db.Column(db.String(64), nullable=True)
    # Keep a snapshot instead of a foreign key so historical receipts remain
    # traceable even if an account is later renamed or removed.
    receiving_account_id = db.Column(db.Integer, nullable=True)
    receiving_account_name = db.Column(db.String(200), default='')
    receiving_account_currency = db.Column(db.String(3), default='')
    attachment = db.Column(db.String(500), default='')
    note = db.Column(db.String(200), default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)

    pi = db.relationship('PI', backref=db.backref('payments', lazy=True, cascade='all, delete-orphan'))

    def to_dict(self):
        review = FinanceReview.query.filter_by(kind='payment', record_id=self.id).first()
        return {'id': self.id, 'pi_id': self.pi_id, 'amount': self.amount,
                'fee': self.fee, 'order_no': self.order_no,
                'received_on': review.occurred_on.isoformat() if review and review.occurred_on else '',
                'registered_at': (self.created_at + timedelta(hours=8)).strftime('%Y-%m-%d %H:%M') if self.created_at else '',
                'receiving_account_id': self.receiving_account_id,
                'receiving_account_name': self.receiving_account_name,
                'receiving_account_currency': self.receiving_account_currency,
                'has_attachment': bool(self.attachment),
                'note': self.note, 'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else '',
                'deleted_at': self.deleted_at.isoformat() if self.deleted_at else None}


class Salesperson(db.Model):
    __tablename__ = 'salespersons'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    phone = db.Column(db.String(50), default='')
    email = db.Column(db.String(200), default='')
    dingtalk_user_id = db.Column(db.String(100), default='')
    notes = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'phone': self.phone,
            'email': self.email,
            'notes': self.notes,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else '',
        }


class PayrollProfile(db.Model):
    __tablename__ = 'user_payroll_profiles'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), primary_key=True)
    staff_no = db.Column(db.String(32), nullable=False, default='')
    mode = db.Column(db.String(12), nullable=False)
    base = db.Column(db.Numeric(14, 2), nullable=False)
    social = db.Column(db.Numeric(14, 2))  # NULL inherits the company default.
    fund = db.Column(db.Numeric(14, 2), nullable=False, default=0)


class PayrollDefaults(db.Model):
    __tablename__ = 'payroll_defaults'
    id = db.Column(db.Integer, primary_key=True)
    social = db.Column(db.Numeric(14, 2), nullable=False)


class PayrollHoliday(db.Model):
    """Administrator-added paid days, in addition to the statutory calendar."""
    __tablename__ = 'payroll_holidays'
    day = db.Column(db.Date, primary_key=True)
    name = db.Column(db.String(60), nullable=False)


class PayrollExclusion(db.Model):
    __tablename__ = 'payroll_exclusions'
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id', ondelete='CASCADE'), primary_key=True)
    reason = db.Column(db.String(200), nullable=False)
    operator = db.Column(db.String(100), nullable=False)
    changed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class PayrollSlip(db.Model):
    __tablename__ = 'user_payroll_slips'
    month = db.Column(db.String(7), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), primary_key=True)
    inputs = db.Column(db.JSON, nullable=False)
    confirmed = db.Column(db.JSON(none_as_null=True))
    confirmed_by = db.Column(db.String(100))
    confirmed_at = db.Column(db.DateTime)
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {'version_id_col': version}


class User(db.Model):
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    # ``account`` is the stable login identifier.  ``username`` remains the
    # employee/display name shown throughout the business UI.
    account = db.Column(db.String(100), nullable=False, unique=True, index=True)
    username = db.Column(db.String(100), nullable=False, unique=True)
    password_hash = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='salesperson')  # 'admin' or 'salesperson'
    salesperson_name = db.Column(db.String(100), default='')
    active = db.Column(db.Boolean, nullable=False, default=True)
    must_change_password = db.Column(db.Boolean, nullable=False, default=True)
    # Increment whenever credentials or authorization change.  Existing
    # sessions carry the previous value and are rejected immediately.
    auth_version = db.Column(db.Integer, nullable=False, default=1)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'account': self.account,
            'username': self.username,
            'role': self.role,
            'salesperson_name': self.salesperson_name,
        }


class Department(db.Model):
    __tablename__ = 'departments'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    share_performance = db.Column(db.Boolean, nullable=False, default=False)


class DepartmentMember(db.Model):
    """A user's department and credited salesperson for a half-open date range."""
    __tablename__ = 'department_members'
    __table_args__ = (
        db.CheckConstraint('ends_on IS NULL OR ends_on >= starts_on'),
        db.Index('ix_department_member_receipts', 'department_id', 'salesperson_name', 'starts_on'),
    )

    id = db.Column(db.Integer, primary_key=True)
    department_id = db.Column(db.Integer, db.ForeignKey('departments.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    salesperson_name = db.Column(db.String(100), nullable=False, default='', index=True)
    starts_on = db.Column(db.Date, nullable=False)
    ends_on = db.Column(db.Date, nullable=True)
    user = db.relationship('User')


class Product(db.Model):
    __tablename__ = 'products'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    product_code = db.Column(db.String(100), default='')
    specification = db.Column(db.String(200), default='')
    chinese_name = db.Column(db.String(200), default='')
    unit_weight_kg = db.Column(db.Float, nullable=True)
    unit_price = db.Column(db.Float, nullable=False, default=0.0)
    unit_price_rmb = db.Column(db.Float, nullable=False, default=0.0)
    # Customs master data. Existing products are backfilled with the company's
    # common welding/cutting-parts declaration profile during migration; users
    # can then adjust the smaller number of exceptions product by product.
    customs_hs_code = db.Column(db.String(20), nullable=False, default='8515900090')
    customs_name_cn = db.Column(db.String(200), nullable=False, default='焊割设备配件')
    customs_name_en = db.Column(db.String(200), nullable=False, default='Welding & Cutting Equipment Parts')
    customs_unit = db.Column(db.String(30), nullable=False, default='件')
    customs_brand_type = db.Column(db.String(100), nullable=False, default='无品牌')
    customs_brand = db.Column(db.String(100), nullable=False, default='无品牌')
    customs_preferential = db.Column(db.String(100), nullable=False, default='无')
    customs_purpose = db.Column(
        db.Text, nullable=False,
        default='用于焊接及等离子切割设备的导电、连接、夹持和气流控制等',
    )
    customs_origin_country = db.Column(db.String(100), nullable=False, default='中国')
    customs_domestic_source = db.Column(db.String(100), nullable=False, default='常州其他')
    customs_tax_exemption = db.Column(db.String(100), nullable=False, default='照章征税')
    customs_elements = db.Column(db.Text, nullable=False, default='')
    notes = db.Column(db.Text, default='')
    image = db.Column(db.String(500), default='')
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'product_code': self.product_code,
            'specification': self.specification,
            'chinese_name': self.chinese_name,
            'unit_weight_kg': self.unit_weight_kg,
            'unit_price': self.unit_price,
            'unit_price_rmb': self.unit_price_rmb,
            'customs_hs_code': self.customs_hs_code,
            'customs_name_cn': self.customs_name_cn,
            'customs_name_en': self.customs_name_en,
            'customs_unit': self.customs_unit,
            'customs_brand_type': self.customs_brand_type,
            'customs_brand': self.customs_brand,
            'customs_preferential': self.customs_preferential,
            'customs_purpose': self.customs_purpose,
            'customs_origin_country': self.customs_origin_country,
            'customs_domestic_source': self.customs_domestic_source,
            'customs_tax_exemption': self.customs_tax_exemption,
            'customs_elements': self.customs_elements,
            'notes': self.notes,
            'image': self.image,
            'active': self.active,
        }


class PI(db.Model):
    __tablename__ = 'pis'

    id = db.Column(db.Integer, primary_key=True)
    pi_number = db.Column(db.String(50), nullable=False, unique=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False)
    contact_snapshot = db.Column(db.JSON, nullable=True)

    @property
    def contact_info(self):
        if self.contact_snapshot is not None:
            return self.contact_snapshot
        customer = self.customer
        return {'name': customer.contact_person or '', 'email': customer.email or '',
                'phone': customer.phone or '', 'position': '', 'whatsapp': '', 'wechat': '', 'note': ''} if customer else {}

    issue_date = db.Column(db.Date, default=date.today)
    payment_terms = db.Column(db.Text, default='100% TT before shipment')
    price_terms = db.Column(db.String(200), default='')
    delivery_time = db.Column(db.String(200), default='')
    bank_info = db.Column(db.Text, default='')
    bank_receiving_account_id = db.Column(db.Integer, nullable=True)
    # Complete receiving-account snapshot.  Changing an account later must not
    # silently rewrite historical outward documents.
    bank_beneficiary_name = db.Column(db.String(300), default='')
    bank_account_no = db.Column(db.String(100), default='')
    bank_country_region = db.Column(db.String(100), default='')
    bank_beneficiary_address = db.Column(db.Text, default='')
    bank_name = db.Column(db.String(200), default='')
    bank_address = db.Column(db.Text, default='')
    bank_swift_code = db.Column(db.String(50), default='')
    bank_code = db.Column(db.String(50), default='')
    bank_branch_code = db.Column(db.String(50), default='')
    bank_currency = db.Column(db.String(3), default='')
    salesperson = db.Column(db.String(100), nullable=False, default='')
    currency = db.Column(db.String(3), default='USD')
    # Snapshot of the USD -> RMB business rate used by this PI.  It must not
    # follow later changes to the system default because historical quotation,
    # procurement and profit figures need to remain reproducible.
    exchange_rate = db.Column(db.Float, nullable=False, default=6.5)
    currency_usd_rate = db.Column(db.Float, nullable=True)
    currency_rmb_rate = db.Column(db.Float, nullable=True)
    eur_usd_rate = db.Column(db.Float, nullable=True)
    eur_rmb_rate = db.Column(db.Float, nullable=True)
    fx_reference_date = db.Column(db.String(10), default='')
    fx_source = db.Column(db.String(100), default='')
    company = db.Column(db.String(50), default='klista')
    total_amount = db.Column(db.Float, default=0.0)
    shipping_cost = db.Column(db.Float, default=0.0)
    shipping_note = db.Column(db.Text, default='')
    shipping_note_en = db.Column(db.Text, default='')
    customer_adjustments = db.Column(db.JSON, nullable=True)
    # Legacy database column retained for a no-data-loss migration.  The value
    # now means the RMB freight charged by the supplier for this purchase.
    actual_shipping_cost = db.Column(db.Float, default=0.0)
    procurement_confirmed = db.Column(db.Boolean, default=False)
    advance_slip = db.Column(db.JSON, nullable=True)
    advance_payment_required = db.Column(db.Boolean, default=False, nullable=False)
    shipping_paused = db.Column(db.Boolean, default=False, nullable=False)
    shipping_completed = db.Column(db.Boolean, default=False)
    shipping_date = db.Column(db.Date, nullable=True)
    shipping_tracking_no = db.Column(db.String(200), default='')
    shipping_record_note = db.Column(db.Text, default='')
    shipping_attachment = db.Column(db.String(500), default='')
    shipping_recorded_at = db.Column(db.DateTime, nullable=True)
    shipping_recorded_by = db.Column(db.String(100), default='')
    procurement_status = db.Column(db.String(20), nullable=False, default='未回款')
    # NULL means this business record has not been filled in yet. False is a
    # deliberate "no customs declaration required" decision.
    customs_required = db.Column(db.Boolean, nullable=True, default=None)
    dispatch_no_expenses = db.Column(db.Boolean, default=False)
    freight_forwarder = db.Column(db.String(200), default='')
    customs_note = db.Column(db.Text, default='')
    customs_recorded_at = db.Column(db.DateTime, nullable=True)
    customs_recorded_by = db.Column(db.String(100), default='')
    pdf_path = db.Column(db.String(500), default='')
    excel_path = db.Column(db.String(500), default='')
    paid = db.Column(db.Boolean, default=False)
    received_amount = db.Column(db.Float, default=0.0)
    shipping_address = db.Column(db.Text, default='')
    notes = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=True, default=datetime.utcnow)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {'version_id_col': version}

    # Explicit row order supports copies inserted between existing rows.
    # Legacy rows share position zero and retain their original insertion order.
    items = db.relationship(
        'PIItem', backref='pi', lazy=True, cascade='all, delete-orphan',
        order_by='(PIItem.sort_order, PIItem.id)',
    )

    @property
    def actual_payment_complete(self):
        # Bank fees are part of the settled customer payment, not an unpaid balance.
        settled = sum((payment.amount or 0) + (payment.fee or 0)
                      for payment in self.active_payments)
        return round(settled, 2) >= round(self.grand_total, 2)

    @property
    def shipping_payment_shortfall(self):
        return bool((self.shipping_completed or self.shipped_batch_count) and not self.actual_payment_complete)

    @property
    def shipped_batch_count(self):
        return sum(batch.status == 'shipped' for batch in self.shipping_batches)

    @property
    def procurement_allowed(self):
        if self.advance_payment_required:
            return (self.advance_slip or {}).get('status') == 'approved' or self.actual_payment_complete
        return (self.received_amount or 0) > 0

    @property
    def advance_shipping_blocked(self):
        return self.advance_payment_required and not self.actual_payment_complete

    @property
    def active_payments(self):
        return [payment for payment in self.payments if payment.deleted_at is None]

    @property
    def product_subtotal(self):
        """Sum of PI items, kept in the legacy total_amount column."""
        return round(self.total_amount or 0.0, 2)

    @property
    def other_charges(self):
        """Freight/adjustment amount. A negative value represents a discount."""
        return round(self.shipping_cost or 0.0, 2)

    @property
    def supplier_freight_cost(self):
        """RMB freight cost attached to the supplier procurement order."""
        return round(self.actual_shipping_cost or 0.0, 2)

    @supplier_freight_cost.setter
    def supplier_freight_cost(self, value):
        self.actual_shipping_cost = value

    @property
    def grand_total(self):
        """Customer-facing order total: products plus charges/discounts."""
        return round(self.product_subtotal + self.other_charges, 2)

    @property
    def procurement_is_complete(self):
        """A confirmed purchase must cover the full quantity of every PI item."""
        if not self.procurement_confirmed or not self.items:
            return False
        purchased = {}
        for procurement in self.procurements:
            purchased[procurement.pi_item_id] = (
                purchased.get(procurement.pi_item_id, 0) + int(procurement.quantity or 0)
            )
        return all(
            int(item.quantity or 0) > 0
            and purchased.get(item.id, 0) >= int(item.quantity or 0)
            for item in self.items
        )

    @property
    def zero_purchase_price_count(self):
        return len({p.pi_item_id for p in self.procurements
                    if p.unit_price is not None and p.unit_price == 0 and (p.quantity or 0) > 0})

    @property
    def effective_procurement_status(self):
        """Derive order progress independently from payment records."""
        if self.shipping_completed:
            return '发货完成'
        if self.procurement_is_complete:
            return '采购完成'
        return '部分采购' if self.procurements else '待采购'

    def to_dict(self):
        return {
            'id': self.id,
            'pi_number': self.pi_number,
            'customer_id': self.customer_id,
            'issue_date': self.issue_date.strftime('%Y-%m-%d') if self.issue_date else '',
            'payment_terms': self.payment_terms,
            'price_terms': self.price_terms,
            'delivery_time': self.delivery_time,
            'bank_info': self.bank_info,
            'bank_receiving_account_id': self.bank_receiving_account_id,
            'bank_beneficiary_name': self.bank_beneficiary_name,
            'bank_account_no': self.bank_account_no,
            'bank_country_region': self.bank_country_region,
            'bank_beneficiary_address': self.bank_beneficiary_address,
            'bank_name': self.bank_name,
            'bank_address': self.bank_address,
            'bank_swift_code': self.bank_swift_code,
            'bank_code': self.bank_code,
            'bank_branch_code': self.bank_branch_code,
            'bank_currency': self.bank_currency,
            'salesperson': self.salesperson,
            'currency': self.currency,
            'exchange_rate': self.exchange_rate,
            'currency_usd_rate': self.currency_usd_rate, 'currency_rmb_rate': self.currency_rmb_rate,
            'eur_usd_rate': self.eur_usd_rate, 'eur_rmb_rate': self.eur_rmb_rate,
            'fx_reference_date': self.fx_reference_date, 'fx_source': self.fx_source,
            'total_amount': self.total_amount,
            'product_subtotal': self.product_subtotal,
            'other_charges': self.other_charges,
            'grand_total': self.grand_total,
            'supplier_freight_cost': self.supplier_freight_cost,
            'procurement_status': self.effective_procurement_status,
            'shipping_completed': bool(self.shipping_completed),
            'shipping_date': self.shipping_date.isoformat() if self.shipping_date else '',
            'shipping_tracking_no': self.shipping_tracking_no or '',
            'shipping_record_note': self.shipping_record_note or '',
            'shipping_recorded_at': (
                self.shipping_recorded_at.isoformat()
                if self.shipping_recorded_at else ''
            ),
            'shipping_recorded_by': self.shipping_recorded_by or '',
            'customs_required': self.customs_required,
            'customs_note': self.customs_note or '',
            'customs_recorded_at': (
                self.customs_recorded_at.isoformat()
                if self.customs_recorded_at else ''
            ),
            'customs_recorded_by': self.customs_recorded_by or '',
            'pdf_path': self.pdf_path,
            'paid': self.paid,
            'notes': self.notes,
            'version': self.version,
        }


class AuditLog(db.Model):
    """Append-only record of sensitive business changes."""
    __tablename__ = 'audit_logs'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    username = db.Column(db.String(100), nullable=False, default='system')
    action = db.Column(db.String(50), nullable=False)
    entity_type = db.Column(db.String(50), nullable=False)
    entity_id = db.Column(db.Integer, nullable=True)
    summary = db.Column(db.String(300), default='')
    before_json = db.Column(db.Text, default='')
    after_json = db.Column(db.Text, default='')
    ip_address = db.Column(db.String(64), default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class PIItem(db.Model):
    __tablename__ = 'pi_items'

    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    unit_weight_kg = db.Column(db.Float, nullable=True)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    unit_price = db.Column(db.Float, nullable=False, default=0.0)
    amount = db.Column(db.Float, nullable=False, default=0.0)

    name_override = db.Column(db.String(200), nullable=True)
    spec_override = db.Column(db.String(200), nullable=True)
    code_override = db.Column(db.String(200), nullable=True)
    image_override = db.Column(db.String(500), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    @property
    def display_image(self):
        return self.image_override if self.image_override is not None else (self.product.image if self.product else '')

    @property
    def display_name(self):
        return self.name_override if self.name_override is not None else (self.product.name if self.product else '')

    @property
    def display_specification(self):
        return self.spec_override if self.spec_override is not None else (self.product.specification if self.product else '')

    @property
    def display_code(self):
        return self.code_override if self.code_override is not None else (self.product.product_code if self.product else '')

    product = db.relationship('Product', lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'pi_id': self.pi_id,
            'product_id': self.product_id,
            'product_name': self.display_name,
            'product_code': self.display_code,
            'specification': self.display_specification,
            'image': self.display_image,
            'quantity': self.quantity,
            'unit_weight_kg': self.unit_weight_kg,
            'unit_price': self.unit_price,
            'amount': self.amount,
        }


class ShippingBatch(db.Model):
    """Shipment facts independent of optional packing plans."""
    __tablename__ = 'shipping_batches'
    __table_args__ = (db.UniqueConstraint('pi_id', 'batch_no', name='uq_shipping_pi_batch'),)
    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=False, index=True)
    batch_no = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='draft')
    is_final = db.Column(db.Boolean, nullable=False, default=False)
    shipping_date = db.Column(db.Date, nullable=True)
    tracking_no = db.Column(db.String(200), default='')
    note = db.Column(db.Text, default='')
    attachment = db.Column(db.String(500), default='')
    recorded_at = db.Column(db.DateTime, nullable=True)
    recorded_by = db.Column(db.String(100), default='')
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(100), default='')
    pi = db.relationship('PI', backref=db.backref('shipping_batches', lazy=True,
                         cascade='all, delete-orphan', order_by='ShippingBatch.batch_no'))


class PackingList(db.Model):
    """A PI packing plan, kept separate from the customer-facing PI rows."""
    __tablename__ = 'packing_lists'

    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=False,
                      unique=True, index=True)
    status = db.Column(db.String(20), nullable=False, default='draft')
    packing_date = db.Column(db.Date, nullable=True)
    created_by = db.Column(db.String(100), nullable=False, default='')
    updated_by = db.Column(db.String(100), nullable=False, default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                           onupdate=datetime.utcnow)
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {'version_id_col': version}

    pi = db.relationship(
        'PI', backref=db.backref('packing_list', uselist=False, lazy=True,
                                cascade='all, delete-orphan')
    )
    boxes = db.relationship(
        'PackingBox', backref='packing_list', lazy=True,
        cascade='all, delete-orphan', order_by='PackingBox.sort_order',
    )
    batches = db.relationship(
        'PackingBatch', backref='packing_list', lazy=True,
        cascade='all, delete-orphan', order_by='PackingBatch.batch_no',
    )

    @property
    def is_completed(self):
        return self.status == 'completed'


class PackingBatch(db.Model):
    """One independent shipment batch within a PI packing plan."""
    __tablename__ = 'packing_batches'
    __table_args__ = (
        db.UniqueConstraint('packing_list_id', 'batch_no',
                            name='uq_packing_list_batch_no'),
    )

    id = db.Column(db.Integer, primary_key=True)
    packing_list_id = db.Column(db.Integer, db.ForeignKey('packing_lists.id'),
                                nullable=False, index=True)
    batch_no = db.Column(db.Integer, nullable=False, default=1)
    status = db.Column(db.String(20), nullable=False, default='draft')
    packing_date = db.Column(db.Date, nullable=True)
    planned_shipping_date = db.Column(db.Date, nullable=True)
    shipping_date = db.Column(db.Date, nullable=True)
    shipping_address = db.Column(db.Text, default='')
    contact_name = db.Column(db.String(100), default='')
    contact_phone = db.Column(db.String(100), default='')
    shipping_requirements = db.Column(db.Text, default='')
    tracking_no = db.Column(db.String(200), default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                           onupdate=datetime.utcnow)

    boxes = db.relationship(
        'PackingBox', backref='shipment_batch', lazy=True,
        order_by='PackingBox.sort_order',
    )

    @property
    def is_completed(self):
        return self.status in ('completed', 'shipped')


class PackingBox(db.Model):
    __tablename__ = 'packing_boxes'
    __table_args__ = (
        db.UniqueConstraint('packing_list_id', 'box_no',
                            name='uq_packing_list_box_no'),
    )

    id = db.Column(db.Integer, primary_key=True)
    packing_list_id = db.Column(db.Integer, db.ForeignKey('packing_lists.id'),
                                nullable=False, index=True)
    shipment_batch_id = db.Column(
        db.Integer, db.ForeignKey('packing_batches.id'), nullable=True, index=True,
    )
    box_no = db.Column(db.String(50), nullable=False)
    # One record may describe several physically identical cartons. Item
    # quantities and measurements on the record are values for one carton.
    carton_count = db.Column(db.Integer, nullable=False, default=1)
    net_weight = db.Column(db.Float, nullable=False, default=0.0)
    gross_weight = db.Column(db.Float, nullable=False, default=0.0)
    length_cm = db.Column(db.Float, nullable=False, default=0.0)
    width_cm = db.Column(db.Float, nullable=False, default=0.0)
    height_cm = db.Column(db.Float, nullable=False, default=0.0)
    volume_cbm = db.Column(db.Float, nullable=False, default=0.0)
    shipping_mark = db.Column(db.String(300), default='')
    note = db.Column(db.String(500), default='')
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    items = db.relationship(
        'PackingItem', backref='box', lazy=True, cascade='all, delete-orphan',
        order_by='PackingItem.sort_order',
    )


class PackingItem(db.Model):
    __tablename__ = 'packing_items'

    id = db.Column(db.Integer, primary_key=True)
    packing_box_id = db.Column(db.Integer, db.ForeignKey('packing_boxes.id'),
                               nullable=False, index=True)
    pi_item_id = db.Column(db.Integer, db.ForeignKey('pi_items.id'),
                           nullable=False, index=True)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    product_name = db.Column(db.String(200), nullable=False, default='')
    product_code = db.Column(db.String(100), default='')
    specification = db.Column(db.String(200), default='')
    note = db.Column(db.String(500), default='')
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    pi_item = db.relationship('PIItem', lazy=True)


class CustomsDocument(db.Model):
    """Editable customs package for one PI, locked after formal confirmation."""
    __tablename__ = 'customs_documents'

    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(
        db.Integer, db.ForeignKey('pis.id'), nullable=False,
        unique=True, index=True,
    )
    status = db.Column(db.String(20), nullable=False, default='draft')
    data_json = db.Column(db.Text, nullable=False, default='{}')
    created_by = db.Column(db.String(100), nullable=False, default='')
    updated_by = db.Column(db.String(100), nullable=False, default='')
    confirmed_by = db.Column(db.String(100), nullable=False, default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )
    confirmed_at = db.Column(db.DateTime, nullable=True)
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {'version_id_col': version}
    pi = db.relationship(
        'PI', backref=db.backref(
            'customs_document', uselist=False, lazy=True,
            cascade='all, delete-orphan',
        ),
    )


class CustomsRevision(db.Model):
    """Immutable snapshots created on confirm and unlock operations."""
    __tablename__ = 'customs_revisions'

    id = db.Column(db.Integer, primary_key=True)
    customs_document_id = db.Column(
        db.Integer, db.ForeignKey('customs_documents.id'),
        nullable=False, index=True,
    )
    version = db.Column(db.Integer, nullable=False)
    action = db.Column(db.String(30), nullable=False, default='confirm')
    reason = db.Column(db.String(500), nullable=False, default='')
    data_json = db.Column(db.Text, nullable=False, default='{}')
    created_by = db.Column(db.String(100), nullable=False, default='')
    created_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow,
    )
    document = db.relationship(
        'CustomsDocument', backref=db.backref(
            'revisions', lazy=True, cascade='all, delete-orphan',
            order_by='CustomsRevision.id.desc()',
        ),
    )


class DispatchSubmission(db.Model):
    """Committed request keys prevent expense duplication after network retries."""
    __tablename__ = 'dispatch_submissions'
    token = db.Column(db.String(64), primary_key=True)
    pi_id = db.Column(db.Integer, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Expense(db.Model):
    __tablename__ = 'expenses'

    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=True)
    category = db.Column(db.String(200), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    currency = db.Column(db.String(3), default='USD')
    note = db.Column(db.Text, default='')
    attachment = db.Column(db.String(500), default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    pi = db.relationship('PI', backref=db.backref('expenses', lazy=True, cascade='all, delete-orphan'))

    @property
    def is_no_expense_confirmation(self):
        return (self.category == '无费用确认' and self.amount == 0
                and self.currency == 'RMB' and self.note == '已确认无费用产生')

    def to_dict(self):
        return {
            'id': self.id,
            'pi_id': self.pi_id,
            'category': self.category,
            'amount': self.amount,
            'currency': self.currency,
            'note': self.note,
            'has_attachment': bool(self.attachment),
            'is_no_expense_confirmation': self.is_no_expense_confirmation,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else '',
        }


class Supplier(db.Model):
    __tablename__ = 'suppliers'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    company_name = db.Column(db.String(300), default='')
    tax_number = db.Column(db.String(100), default='')
    contact_person = db.Column(db.String(100), default='')
    phone = db.Column(db.String(50), default='')
    email = db.Column(db.String(200), default='')
    address = db.Column(db.Text, default='')
    notes = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'company_name': self.company_name or '',
            'tax_number': self.tax_number or '',
            'contact_person': self.contact_person,
            'phone': self.phone,
            'email': self.email,
            'address': self.address,
            'notes': self.notes,
        }


class Procurement(db.Model):
    __tablename__ = 'procurements'

    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=False)
    pi_item_id = db.Column(db.Integer, db.ForeignKey('pi_items.id'), nullable=False)
    supplier_id = db.Column(db.Integer, db.ForeignKey('suppliers.id'), nullable=True)
    unit_price = db.Column(db.Float, nullable=False, default=0.0)
    quantity = db.Column(db.Integer, nullable=False, default=0)
    total = db.Column(db.Float, nullable=False, default=0.0)
    procurement_date = db.Column(db.String(20), default='')
    note = db.Column(db.Text, default='')
    product_name_snapshot = db.Column(db.String(200), nullable=True)
    product_code_snapshot = db.Column(db.String(200), nullable=True)
    specification_snapshot = db.Column(db.String(200), nullable=True)
    image_snapshot = db.Column(db.String(500), nullable=True)
    chinese_name_snapshot = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    pi = db.relationship('PI', backref=db.backref('procurements', lazy=True, cascade='all, delete-orphan'))
    pi_item = db.relationship('PIItem', backref=db.backref('procurements', lazy=True, cascade='all, delete-orphan'))
    supplier = db.relationship('Supplier', backref=db.backref('procurements', lazy=True))

    def _confirmed_snapshot(self, value, fallback):
        if self.pi and self.pi.procurement_confirmed and value is not None:
            return value
        return fallback

    @property
    def purchase_name(self):
        return self._confirmed_snapshot(self.product_name_snapshot, self.pi_item.display_name if self.pi_item else '')

    @property
    def purchase_code(self):
        return self._confirmed_snapshot(self.product_code_snapshot, self.pi_item.display_code if self.pi_item else '')

    @property
    def purchase_specification(self):
        return self._confirmed_snapshot(self.specification_snapshot, self.pi_item.display_specification if self.pi_item else '')

    @property
    def purchase_image(self):
        return self._confirmed_snapshot(self.image_snapshot, self.pi_item.display_image if self.pi_item else '')

    @property
    def purchase_chinese_name(self):
        fallback = self.pi_item.product.chinese_name if self.pi_item and self.pi_item.product else ''
        return self._confirmed_snapshot(self.chinese_name_snapshot, fallback or '')

    def to_dict(self):
        return {
            'id': self.id,
            'pi_id': self.pi_id,
            'pi_item_id': self.pi_item_id,
            'supplier_id': self.supplier_id,
            'supplier_name': self.supplier.name if self.supplier else '',
            'unit_price': self.unit_price,
            'quantity': self.quantity,
            'total': self.total,
            'procurement_date': self.procurement_date,
            'note': self.note,
            'product_name': self.purchase_name,
            'product_code': self.purchase_code,
            'specification': self.purchase_specification,
            'image': self.purchase_image,
            'chinese_name': self.purchase_chinese_name,
        }


class ProcurementAttachment(db.Model):
    """Private procurement documents; separate from the customer file archive."""
    __tablename__ = 'procurement_attachments'

    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=False, index=True)
    stored_name = db.Column(db.String(100), nullable=False, unique=True)
    original_name = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(100), nullable=False, default='application/octet-stream')
    size_bytes = db.Column(db.Integer, nullable=False, default=0)
    created_by = db.Column(db.String(100), nullable=False, default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)

    pi = db.relationship('PI', backref=db.backref('procurement_attachments', lazy=True,
                                                cascade='all, delete-orphan'))

    @property
    def is_image(self):
        return (self.mime_type or '').startswith('image/')

    @property
    def size_label(self):
        if self.size_bytes < 1024:
            return f'{self.size_bytes} B'
        if self.size_bytes < 1024 * 1024:
            return f'{self.size_bytes / 1024:.1f} KB'
        return f'{self.size_bytes / (1024 * 1024):.1f} MB'


class PIDraft(db.Model):
    __tablename__ = 'pi_drafts'
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    payload = db.Column(db.Text, nullable=False, default='{}')
    version = db.Column(db.Integer, nullable=False, default=1)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    converted_pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=True)


class TranslationCache(db.Model):
    __tablename__ = 'translation_cache'
    id = db.Column(db.Integer, primary_key=True)
    source_key = db.Column(db.String(320), nullable=False, unique=True, index=True)
    source_text = db.Column(db.String(300), nullable=False)
    translated_text = db.Column(db.String(500), nullable=False)
    provider = db.Column(db.String(40), nullable=False, default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class OrderPhotoUpload(db.Model):
    """Durable per-user idempotency keys for mobile photo retries."""
    __tablename__ = 'order_photo_uploads'
    __table_args__ = (db.UniqueConstraint('user_id', 'request_id'),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    request_id = db.Column(db.String(36), nullable=False)
    file_id = db.Column(db.Integer, db.ForeignKey('customer_files.id', ondelete='CASCADE'), nullable=False)
    digest = db.Column(db.String(64), nullable=False)


class OrderMessage(db.Model):
    __tablename__ = 'order_messages'
    __table_args__ = (db.UniqueConstraint('author_id', 'request_id'),)
    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id', ondelete='CASCADE'), nullable=False, index=True)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    author_name = db.Column(db.String(100), nullable=False)
    body = db.Column(db.Text, nullable=False)
    request_id = db.Column(db.String(36), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class OrderMessagePhoto(db.Model):
    """A reference to the existing archive, with a tombstone after file removal."""
    __tablename__ = 'order_message_photos'
    message_id = db.Column(db.Integer, db.ForeignKey('order_messages.id', ondelete='CASCADE'), primary_key=True)
    position = db.Column(db.Integer, primary_key=True)
    file_id = db.Column(db.Integer, db.ForeignKey('customer_files.id', ondelete='SET NULL'), nullable=True)
    original_file_id = db.Column(db.Integer, nullable=False)


class OrderReadState(db.Model):
    __tablename__ = 'order_read_states'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id', ondelete='CASCADE'), primary_key=True)
    last_read_id = db.Column(db.Integer, nullable=False, default=0)


class PushDevice(db.Model):
    __tablename__ = 'push_devices'
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(512), nullable=False)
    environment = db.Column(db.String(20), nullable=False)
    __table_args__ = (db.UniqueConstraint('token', 'environment'),)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    auth_version = db.Column(db.Integer, nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)


class PushDelivery(db.Model):
    __tablename__ = 'push_deliveries'
    __table_args__ = (db.UniqueConstraint('message_id', 'device_id'),)
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey('order_messages.id', ondelete='CASCADE'), nullable=False)
    device_id = db.Column(db.Integer, db.ForeignKey('push_devices.id', ondelete='CASCADE'), nullable=False)
    # Freeze intended recipient so re-binding the same phone cannot leak an old notification.
    user_id = db.Column(db.Integer, nullable=False)
    auth_version = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    last_error = db.Column(db.String(200), nullable=False, default='')


class WebPushSubscription(db.Model):
    __tablename__ = 'web_push_subscriptions'
    id = db.Column(db.Integer, primary_key=True)
    endpoint = db.Column(db.String(2048), nullable=False, unique=True)
    p256dh = db.Column(db.String(128), nullable=False)
    auth = db.Column(db.String(64), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    auth_version = db.Column(db.Integer, nullable=False)
    binding = db.Column(db.String(36), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)


class WebPushDelivery(db.Model):
    __tablename__ = 'web_push_deliveries'
    __table_args__ = (db.UniqueConstraint('message_id', 'subscription_id'),)
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey('order_messages.id', ondelete='CASCADE'), nullable=False)
    subscription_id = db.Column(db.Integer, db.ForeignKey('web_push_subscriptions.id', ondelete='CASCADE'), nullable=False)
    user_id = db.Column(db.Integer, nullable=False)
    auth_version = db.Column(db.Integer, nullable=False)
    binding = db.Column(db.String(36), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    last_error = db.Column(db.String(200), nullable=False, default='')


class WebPushReceipt(db.Model):
    """Diagnostic metadata only; accepted/displayed never means the user saw it."""
    __tablename__ = 'web_push_receipts'
    id = db.Column(db.String(36), primary_key=True)
    delivery_id = db.Column(db.Integer, db.ForeignKey('web_push_deliveries.id', ondelete='CASCADE'), unique=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey('web_push_subscriptions.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, nullable=False)
    binding = db.Column(db.String(36), nullable=False)
    auth_version = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    accepted = db.Column(db.Boolean, nullable=False, default=False)
    received_at = db.Column(db.DateTime)
    displayed_at = db.Column(db.DateTime)
    error = db.Column(db.String(80), nullable=False, default='')


class FinanceAccount(db.Model):
    __tablename__ = 'finance_accounts'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class FinanceReview(db.Model):
    """Accounting metadata; never changes PI receipts or recognized costs."""
    __tablename__ = 'finance_reviews'
    __table_args__ = (db.UniqueConstraint('kind', 'record_id'),)
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False)
    record_id = db.Column(db.Integer, nullable=False)
    occurred_on = db.Column(db.Date, nullable=True)
    payment_status = db.Column(db.String(20), nullable=False, default='unconfirmed')
    paid_on = db.Column(db.Date, nullable=True)
    account_id = db.Column(db.Integer, db.ForeignKey('finance_accounts.id'), nullable=True)
    account_name = db.Column(db.String(200), default='')
    checked = db.Column(db.Boolean, nullable=False, default=False)
    checked_by = db.Column(db.String(100), default='')
    checked_at = db.Column(db.DateTime, nullable=True)
    note = db.Column(db.String(1000), default='')
    source_signature = db.Column(db.String(64), default='')
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {'version_id_col': version}


# Generic finance metadata must not survive deletion and a possible SQLite ID reuse.
# Execute on the same connection/transaction as the original record deletion.
from sqlalchemy import event as _finance_event


@_finance_event.listens_for(Expense, 'after_delete')
def _delete_expense_finance_review(mapper, connection, target):
    connection.execute(FinanceReview.__table__.delete().where(
        FinanceReview.kind == 'expense', FinanceReview.record_id == target.id))


@_finance_event.listens_for(Payment, 'after_delete')
def _delete_payment_finance_review(mapper, connection, target):
    connection.execute(FinanceReview.__table__.delete().where(
        FinanceReview.kind == 'payment', FinanceReview.record_id == target.id))


class PINumberSequence(db.Model):
    __tablename__ = 'pi_number_sequences'
    day = db.Column(db.String(8), primary_key=True)
    last_number = db.Column(db.Integer, nullable=False, default=0)


class PICreateSubmission(db.Model):
    __tablename__ = 'pi_create_submissions'
    token = db.Column(db.String(64), primary_key=True)
    owner_id = db.Column(db.Integer, nullable=False)
    pi_id = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class UserListPreference(db.Model):
    __tablename__ = 'user_list_preferences'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    endpoint = db.Column(db.String(80), primary_key=True)
    parameters = db.Column(db.JSON, nullable=False, default=dict)


@_finance_event.listens_for(User, 'after_delete')
def _delete_user_list_preferences(mapper, connection, target):
    connection.execute(UserListPreference.__table__.delete().where(UserListPreference.user_id == target.id))
