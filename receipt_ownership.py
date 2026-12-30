"""PI handovers in UTC, with performance determined by Beijing arrival day."""
from datetime import datetime, timedelta
from sqlalchemy import event, func, select, or_, and_
from models import db, Payment, PI


class PIHandover(db.Model):
    __tablename__ = 'pi_handovers'
    id = db.Column(db.Integer, primary_key=True)
    pi_id = db.Column(db.Integer, db.ForeignKey('pis.id'), nullable=False, index=True)
    previous = db.Column(db.String(100), nullable=False)
    successor = db.Column(db.String(100), nullable=False)
    transferred_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


@event.listens_for(PIHandover.__table__, 'after_create')
def import_prior_handovers(table, connection, **kwargs):
    # Older customer transfers updated every existing PI in one bulk UPDATE.
    connection.exec_driver_sql("""
        INSERT INTO pi_handovers (pi_id, previous, successor, transferred_at)
        SELECT p.id, coalesce(json_extract(a.before_json,'$.salesperson'),''),
               json_extract(a.after_json,'$.salesperson'), a.created_at
        FROM audit_logs a JOIN pis p ON p.customer_id=a.entity_id AND p.created_at<=a.created_at
        WHERE a.entity_type='customer' AND a.action='reassign'
          AND json_valid(a.before_json) AND json_valid(a.after_json)
          AND json_extract(a.after_json,'$.salesperson') IS NOT NULL
          AND coalesce(json_extract(a.before_json,'$.salesperson'),'')
              <> json_extract(a.after_json,'$.salesperson')
        ORDER BY a.created_at, a.id
    """)


def record_handover(pi, successor, when=None):
    if pi.salesperson != successor:
        db.session.add(PIHandover(pi_id=pi.id, previous=pi.salesperson or '',
                                   successor=successor, transferred_at=when or datetime.utcnow()))


def receipt_owner(received):
    # First handover after arrival identifies the owner at that point in time.
    # Arrival dates have no time component, so registration breaks same-day ties.
    h = PIHandover
    day = func.date(h.transferred_at, '+8 hours')
    previous = (select(h.previous).where(h.pi_id == PI.id, or_(
        day > received, and_(day == received, h.transferred_at > Payment.created_at)))
        .order_by(h.transferred_at, h.id).limit(1).correlate_except(h).scalar_subquery())
    return func.coalesce(previous, PI.salesperson).label('receipt_owner')


def latest_handover(pi_id):
    return db.session.query(func.max(PIHandover.transferred_at)).filter_by(pi_id=pi_id).scalar()


def before_handover(payment, received_on, cutoff):
    """Use the latest transfer even when a PI returns to a former owner."""
    if cutoff is None:
        return False
    if received_on:
        day = (cutoff + timedelta(hours=8)).date()
        if received_on != day:
            return received_on < day
    # Same Beijing day or no arrival date: use UTC registration time.
    return payment.created_at is None or payment.created_at < cutoff
