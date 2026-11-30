"""Promote customers with deal history without replacing specialist categories."""
import json

from models import AuditLog, Customer, CustomerType, db


def promote_customer_with_deal(customer, audit=None, converted_type=None):
    """Stage a potential -> converted transition in the caller's transaction.

    This is deliberately one-way: a corrected or removed receipt must not erase
    the customer's relationship history. Key, invalid and custom types remain
    administrator-managed. Built-in codes, rather than editable names, identify
    the categories; disabling a type only restricts its manual selection.
    """
    if customer.deleted_at is not None or customer.cumulative_deal_usd <= 0:
        return False
    current_type = customer.customer_type_option
    if current_type is not None:
        if current_type.code != 'potential':
            return False
    elif customer.priority_level in ('key', 'invalid'):
        return False

    # Do not autoflush the caller's partially updated customer before assigning
    # its type: amount, classification and audit must commit or roll back together.
    with db.session.no_autoflush:
        converted_type = converted_type or CustomerType.query.filter_by(code='converted').one()
    before = {
        'customer_type_id': current_type.id if current_type else customer.customer_type_id,
        'customer_type_name': current_type.name if current_type else None,
        'priority_level': customer.priority_level,
        'historical_deal_usd': customer.historical_deal_usd or 0,
        'total_deal_usd': customer.total_deal_usd or 0,
    }
    customer.customer_type_option = converted_type
    customer.customer_type_id = converted_type.id
    customer.priority_level = 'normal'
    after = dict(before, customer_type_id=converted_type.id,
                 customer_type_name=converted_type.name, priority_level='normal')
    summary = '有历史或系统成交，自动归类为成交客户'
    if audit is not None:
        audit('update', 'customer', customer.id, summary, before=before, after=after)
    else:
        db.session.add(AuditLog(
            username='system', action='update', entity_type='customer',
            entity_id=customer.id, summary=summary,
            before_json=json.dumps(before, ensure_ascii=False),
            after_json=json.dumps(after, ensure_ascii=False), ip_address='',
        ))
    return True


def reconcile_customer_types():
    """Reconcile existing active customers idempotently; never commit here."""
    potential = CustomerType.query.filter_by(code='potential').one()
    converted = CustomerType.query.filter_by(code='converted').one()
    customers = Customer.query.filter(
        Customer.deleted_at.is_(None), Customer.customer_type_id == potential.id,
        db.func.coalesce(Customer.historical_deal_usd, 0)
        + db.func.coalesce(Customer.total_deal_usd, 0) > 0,
    ).all()
    return sum(promote_customer_with_deal(customer, converted_type=converted)
               for customer in customers)
