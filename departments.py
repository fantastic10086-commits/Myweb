"""Dated team membership and access to aggregate department performance."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from flask import Blueprint, flash, redirect, render_template, request, url_for
from sqlalchemy import and_, exists, insert, or_, select
from sqlalchemy.orm import joinedload

from fx_rates import payment_to_usd
from models import Department, DepartmentMember, PI, Payment, User, db


def department_today():
    return (datetime.utcnow() + timedelta(hours=8)).date()


def seed_default_department():
    statement = insert(Department.__table__).prefix_with('OR IGNORE').values(
        name='外贸部', share_performance=True)
    db.session.execute(statement)
    db.session.commit()


def _active_on(day):
    return and_(DepartmentMember.starts_on <= day,
                or_(DepartmentMember.ends_on.is_(None), DepartmentMember.ends_on > day))


def department_choices(admin, user_id, today):
    query = Department.query.order_by(Department.name)
    if not admin:
        query = query.join(DepartmentMember, DepartmentMember.department_id == Department.id)
        query = query.filter(DepartmentMember.user_id == user_id, _active_on(today))
    return query.all()


def _receipt_membership(department_id, receipt_date):
    return and_(DepartmentMember.department_id == department_id,
                DepartmentMember.salesperson_name != '',
                DepartmentMember.salesperson_name == PI.salesperson,
                _active_on(receipt_date))


def department_receipts(query, department_id, receipt_date):
    matches = select(DepartmentMember.id).where(
        _receipt_membership(department_id, receipt_date))
    return query.filter(exists(matches))


def department_totals(query, department_id, receipt_date, viewer_id, today):
    """Return only member display names and USD totals for a current teammate."""
    active_members = (db.session.query(DepartmentMember.user_id, User.username)
                      .join(User, User.id == DepartmentMember.user_id)
                      .filter(DepartmentMember.department_id == department_id,
                              User.active.is_(True), _active_on(today)))
    allowed_user_ids = active_members.with_entities(DepartmentMember.user_id).statement.correlate(None)
    viewer_is_member = exists(active_members.with_entities(DepartmentMember.id)
                              .filter(DepartmentMember.user_id == viewer_id).statement.correlate(None))
    names = dict(active_members.filter(DepartmentMember.salesperson_name != '', viewer_is_member).all())
    rows = (query.enable_eagerloads(False)
            .join(DepartmentMember, _receipt_membership(department_id, receipt_date))
            .join(User, User.id == DepartmentMember.user_id)
            .filter(DepartmentMember.user_id.in_(allowed_user_ids), viewer_is_member)
            .with_entities(DepartmentMember.user_id, User.username,
                           Payment.amount, Payment.performance_usd_rate, PI.currency,
                           PI.eur_usd_rate, PI.currency_usd_rate, PI.exchange_rate)
            .yield_per(200))
    totals = defaultdict(float)
    for row in rows:
        totals[row.user_id] += payment_to_usd(row, row)
        names[row.user_id] = row.username
    return sorted(
        (SimpleNamespace(name=name, amount_usd=totals[user_id])
         for user_id, name in names.items()),
        key=lambda row: (-row.amount_usd, row.name),
    )


def _read_date(field):
    try:
        return date.fromisoformat(request.form.get(field, ''))
    except ValueError:
        raise ValueError('请选择有效日期。')


def register_departments(app, *, admin_required, audit):
    bp = Blueprint('departments', __name__, url_prefix='/admin/departments')

    @bp.before_request
    @admin_required
    def protect():
        if request.method == 'POST':
            # Check overlapping membership periods under the same SQLite write lock.
            db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')

    @bp.route('/', methods=['GET', 'POST'])
    def index():
        if request.method == 'POST':
            name = request.form.get('name', '').strip()
            if not name or len(name) > 80:
                flash('请输入部门名称，最多 80 字。', 'danger')
            elif Department.query.filter_by(name=name).first():
                flash('部门名称已存在。', 'warning')
            else:
                department = Department(name=name, share_performance=request.form.get('share_performance') == '1')
                db.session.add(department)
                db.session.flush()
                audit('create', 'department', department.id, f'新增部门：{name}',
                      after={'name': name, 'share_performance': department.share_performance})
                db.session.commit()
                flash('部门已创建。', 'success')
                return redirect(url_for('departments.detail', department_id=department.id))
            return redirect(url_for('departments.index'))
        today = department_today()
        counts = dict(db.session.query(DepartmentMember.department_id, db.func.count(DepartmentMember.id))
                      .join(User, User.id == DepartmentMember.user_id)
                      .filter(User.active.is_(True), _active_on(today))
                      .group_by(DepartmentMember.department_id).all())
        return render_template('departments.html', departments=department_choices(True, None, today),
                               member_counts=counts)

    @bp.get('/<int:department_id>')
    def detail(department_id):
        department = Department.query.get_or_404(department_id)
        today = department_today()
        members = (DepartmentMember.query.filter_by(department_id=department_id)
                   .options(joinedload(DepartmentMember.user))
                   .order_by(DepartmentMember.starts_on.desc(), DepartmentMember.id.desc()).all())
        users = User.query.filter_by(active=True).order_by(User.username).all()
        return render_template('department_detail.html', department=department,
                               members=members, users=users, today=today)

    @bp.post('/<int:department_id>/members')
    def add_members(department_id):
        department = Department.query.get_or_404(department_id)
        try:
            start = _read_date('starts_on')
            user_ids = {int(value) for value in request.form.getlist('user_id')}
            if not user_ids:
                raise ValueError('请至少选择一位人员。')
            if any(not 0 < user_id < 2**63 for user_id in user_ids):
                raise ValueError('人员编号无效，请刷新后重试。')
            users = User.query.filter(User.id.in_(user_ids), User.active.is_(True)).all()
            if len(users) != len(user_ids):
                raise ValueError('所选人员中有账号已停用或不存在，请刷新后重试。')
            names = [user.salesperson_name for user in users if user.salesperson_name]
            if len(names) != len(set(names)):
                raise ValueError('所选人员绑定了同一个业务员，请只选择一个账号。')
            conflict = (DepartmentMember.query
                        .filter(or_(DepartmentMember.user_id.in_(user_ids),
                                    DepartmentMember.salesperson_name.in_(names)),
                                or_(DepartmentMember.ends_on.is_(None),
                                    and_(DepartmentMember.ends_on > start,
                                         DepartmentMember.ends_on > DepartmentMember.starts_on)))
                        .first())
            if conflict:
                raise ValueError(f'{conflict.user.username} 或其关联业务员已有重叠的部门归属，请先核对原记录。')
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
            return redirect(url_for('departments.detail', department_id=department_id))

        for user in users:
            member = DepartmentMember(department_id=department_id, user_id=user.id,
                                      salesperson_name=user.salesperson_name or '', starts_on=start)
            db.session.add(member)
            db.session.flush()
            audit('create', 'department_member', member.id,
                  f'{user.username} 加入 {department.name}',
                  after={'department_id': department_id, 'user_id': user.id,
                         'starts_on': start.isoformat(), 'salesperson_name': member.salesperson_name})
        db.session.commit()
        flash(f'已登记 {len(users)} 位成员。', 'success')
        return redirect(url_for('departments.detail', department_id=department_id))

    @bp.post('/<int:department_id>/members/<int:member_id>/end')
    def end_member(department_id, member_id):
        member = DepartmentMember.query.filter_by(id=member_id, department_id=department_id).first_or_404()
        try:
            end = _read_date('ends_on')
            if member.ends_on is not None:
                raise ValueError('这条归属已设置结束日期。')
            if end < member.starts_on:
                raise ValueError('结束日期不能早于生效日期。')
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
            return redirect(url_for('departments.detail', department_id=department_id))
        member.ends_on = end
        audit('update', 'department_member', member.id, f'结束 {member.user.username} 的部门归属',
              before={'ends_on': None}, after={'ends_on': end.isoformat()})
        db.session.commit()
        flash('结束日期已保存。', 'success')
        return redirect(url_for('departments.detail', department_id=department_id))

    app.register_blueprint(bp)
