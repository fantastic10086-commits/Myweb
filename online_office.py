"""PI export copies edited by a dedicated ONLYOFFICE Docs server."""
from datetime import datetime, timedelta
from io import BytesIO
import json
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from flask import Blueprint, abort, current_app, jsonify, render_template, request, send_file, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer
import jwt

from document_export import TemplateError
from export_filenames import order_filename
from models import DocumentTemplate, OfficeExportDraft, PI, PIItem, User, db
from pdf_cache import pdf_cache
from office_pdf_images import prepare_pdf_workbook


XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
MAX_FILE = 32 * 1024 * 1024
DRAFT_AGE = timedelta(days=7)
SAVE_TIMEOUT = timedelta(seconds=55)


def migrate_office_draft_versions(engine):
    """Expand the existing SQLite uniqueness constraint, keeping all private copies."""
    with engine.begin() as connection:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
        columns = [row[1] for row in connection.exec_driver_sql('PRAGMA table_info(office_export_drafts)')]
        if not columns or 'source_version' in columns:
            return
        connection.exec_driver_sql('ALTER TABLE office_export_drafts RENAME TO office_export_drafts_previous')
        connection.exec_driver_sql('DROP INDEX IF EXISTS ix_office_export_drafts_updated_at')
        OfficeExportDraft.__table__.create(connection)
        fields = ', '.join(column.name for column in OfficeExportDraft.__table__.columns
                           if column.name in columns)
        connection.exec_driver_sql(f'INSERT INTO office_export_drafts ({fields}) '
                                   f'SELECT {fields} FROM office_export_drafts_previous')
        connection.exec_driver_sql('DROP TABLE office_export_drafts_previous')


class OfficeError(Exception):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_origin(url):
    try:
        parts = urlsplit(url)
        if parts.scheme == 'https' and parts.hostname and not parts.username and not parts.password:
            return f'https://{parts.netloc}'
    except ValueError:
        pass
    return ''


def online_office_enabled():
    origin = current_app.config['ONLINE_OFFICE_URL']
    host = current_app.config['ONLINE_OFFICE_PI_ORIGIN']
    return bool(origin and host and https_origin(origin) == origin and https_origin(host) == host
                and origin != host and len(current_app.config['ONLINE_OFFICE_SECRET'].encode()) >= 32)


def _signed(payload):
    return jwt.encode(payload, current_app.config['ONLINE_OFFICE_SECRET'], algorithm='HS256')


def _permit():
    return URLSafeTimedSerializer(current_app.secret_key, salt='online-office-export-file')


def _fetch(url, *, data=None, limit=MAX_FILE, timeout=20):
    if https_origin(url) != current_app.config['ONLINE_OFFICE_URL']:
        raise OfficeError('在线编辑服务返回了无法验证的文件地址。')
    headers = {'Accept': 'application/json'} if data is not None else {}
    body = None
    if data is not None:
        headers['Content-Type'] = 'application/json'
        body = json.dumps(data).encode()
    try:
        with build_opener(NoRedirects()).open(Request(url, data=body, headers=headers), timeout=timeout) as response:
            blob = response.read(limit + 1)
    except (URLError, OSError) as exc:
        raise OfficeError('暂时无法连接在线编辑服务，请稍后再试。') from exc
    if len(blob) > limit:
        raise OfficeError('在线编辑文件超过大小限制。')
    return blob


def _api(service, payload):
    token = _signed({**payload, 'operation': service})
    url = current_app.config['ONLINE_OFFICE_URL'] + '/' + service
    url += '?' + urlencode({'shardkey': payload['key']})
    try:
        result = json.loads(_fetch(url, data={**payload, 'token': token},
                                   limit=128 * 1024, timeout=35 if service == 'converter' else 8))
    except (ValueError, UnicodeError) as exc:
        raise OfficeError('在线编辑服务返回的数据格式不正确。') from exc
    if not isinstance(result, dict):
        raise OfficeError('在线编辑服务返回的数据格式不正确。')
    return result


def _valid_workbook(blob):
    if len(blob) > MAX_FILE:
        raise OfficeError('工作簿超过 32 MB，请改用精简模板或缩小图片后重试。')
    try:
        with ZipFile(BytesIO(blob)) as archive:
            names = set(archive.namelist())
            if not {'[Content_Types].xml', 'xl/workbook.xml'} <= names:
                raise OfficeError('编辑副本必须为 Excel 工作簿。')
    except BadZipFile as exc:
        raise OfficeError('编辑副本必须为 Excel 工作簿。') from exc
    return blob


def _revision(draft):
    return {'revision': draft.revision, 'state': draft.save_state, 'requestId': draft.save_request}


def _file_url(draft, user, *, exact=False):
    permit = _permit().dumps([draft.id, draft.key, user.auth_version,
                             draft.revision if exact else None])
    return current_app.config['ONLINE_OFFICE_PI_ORIGIN'] + url_for(
        'online_office.source', draft_id=draft.id, permit=permit)


def _file_response(blob, filename, mimetype, *, attachment=True):
    response = send_file(BytesIO(blob), mimetype=mimetype, download_name=filename,
                         as_attachment=attachment, conditional=False)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _callback_payload():
    authorization = request.headers.get('Authorization', '')
    body = request.get_json(silent=True)
    token = authorization[7:] if authorization.startswith('Bearer ') else (
        body.get('token', '') if isinstance(body, dict) else '')
    try:
        decoded = jwt.decode(token, current_app.config['ONLINE_OFFICE_SECRET'], algorithms=['HS256'])
    except jwt.InvalidTokenError:
        abort(403)
    # Outbox requests use a nested payload for header tokens. In-body tokens
    # contain the callback fields directly.
    payload = decoded.get('payload', decoded)
    if decoded.get('operation', 'callback') != 'callback' or not isinstance(payload, dict):
        abort(403)
    return payload


def store_office_callback(draft, payload):
    model = type(draft)
    status = payload.get('status')
    key = payload.get('key')
    if key != draft.key or draft.closed:
        return jsonify(error=0)
    matching_save = status in (6, 7) and bool(draft.save_request) and (
        payload.get('userdata') == draft.save_request and draft.save_state == 'pending')
    if status not in (2, 3, 4) and not matching_save:
        return jsonify(error=0)

    update = {'updated_at': datetime.utcnow()}
    if status in (2, 3, 4):
        update['closed'] = True
    if status in (2, 6):
        url = payload.get('url')
        try:
            if not isinstance(url, str):
                raise OfficeError('缺少编辑副本地址。')
            update['workbook'] = _valid_workbook(_fetch(url))
        except OfficeError:
            return jsonify(error=1), 502
        update['revision'] = model.revision + 1
    if status in (2, 3, 6, 7) or (status == 4 and draft.save_state == 'pending'):
        update['save_state'] = 'failed' if status in (3, 4, 7) else 'saved'
    query = model.query.filter_by(id=draft.id, key=key, closed=False)
    if matching_save:
        query = query.filter_by(save_request=draft.save_request, save_state='pending')
    query.update(update, synchronize_session=False)
    db.session.commit()
    return jsonify(error=0)


def request_office_save(draft, key):
    now = datetime.utcnow()
    model = type(draft)
    draft_id = draft.id
    if draft.closed or key != draft.key:
        db.session.rollback()
        return jsonify(error='编辑会话已关闭，请重新打开模板。'), 409
    if draft.save_state == 'pending' and now - draft.save_started_at < SAVE_TIMEOUT:
        state = _revision(draft)
        db.session.rollback()
        return jsonify(**state)
    nonce = uuid4().hex
    draft.save_request, draft.save_state = nonce, 'pending'
    draft.save_started_at = now
    db.session.commit()

    try:
        result = _api('command', {'c': 'forcesave', 'key': key, 'userdata': nonce})
    except OfficeError:
        result = {}
    code = result.get('error')
    if code != 0:
        state = 'saved' if code == 4 else 'failed'
        model.query.filter_by(id=draft_id, key=key, save_request=nonce, save_state='pending').update(
            {'save_state': state}, synchronize_session=False)
        db.session.commit()
    return jsonify(**_revision(db.session.get(model, draft_id)))


def register_online_office(app, *, login_required, current_user, require_pi_access, active_templates,
                           build_workbook, audit):
    bp = Blueprint('online_office', __name__)
    csrf = app.extensions['csrf']

    @bp.before_request
    def require_configuration():
        if not online_office_enabled():
            abort(404)

    @bp.errorhandler(OfficeError)
    def office_error(error):
        return jsonify(error=str(error)), 502

    def order(pi_id):
        return require_pi_access(db.get_or_404(PI, pi_id))

    def live_draft(draft_id):
        draft = db.get_or_404(OfficeExportDraft, draft_id)
        if draft.updated_at < datetime.utcnow() - DRAFT_AGE:
            abort(404)
        return draft

    def owned_draft(draft_id):
        draft = live_draft(draft_id)
        if draft.user_id != current_user().id:
            abort(404)
        order(draft.pi_id)
        return draft

    def permitted_user(draft):
        user = db.session.get(User, draft.user_id)
        pi = db.session.get(PI, draft.pi_id)
        if not user or not user.active or user.must_change_password or not pi or pi.deleted_at:
            abort(404)
        if user.role != 'admin' and (not user.salesperson_name or user.salesperson_name != pi.salesperson):
            abort(403)
        return user

    @bp.get('/pi/<int:pi_id>/office')
    @login_required
    def index(pi_id):
        pi = order(pi_id)
        templates = active_templates()
        selected = next((item for item in templates if item.id == request.args.get('template_id', type=int)),
                        templates[0] if templates else None)
        source_version = max(0, request.args.get('source_version', 0, type=int))
        return render_template('pi_online_office.html', pi=pi, templates=templates, selected=selected,
                               office_url=current_app.config['ONLINE_OFFICE_URL'], source_version=source_version)

    @bp.post('/pi/<int:pi_id>/office/open')
    @login_required
    def open_draft(pi_id):
        pi = order(pi_id)
        user = current_user()
        template = DocumentTemplate.query.filter_by(id=request.form.get('template_id', type=int),
                                                    active=True, template_type='xlsx').first_or_404()
        source_version = request.form.get('source_version', 0, type=int)
        if not 0 <= source_version <= 2**63 - 1:
            abort(400)
        now = datetime.utcnow()
        matches = OfficeExportDraft.query.filter_by(pi_id=pi.id, user_id=user.id, template_id=template.id,
                                                   source_version=source_version)
        draft = matches.filter(OfficeExportDraft.updated_at >= now - DRAFT_AGE).first()
        reset_key = request.form.get('reset_key')
        reset_revision = request.form.get('reset_revision', type=int)
        workbook = None
        stale_source = '订单版本已更新。请返回 PI 编辑页，从最新订单重新导出。'
        if draft is None or reset_key:
            if source_version and source_version != (pi.version or 1):
                return jsonify(error=stale_source), 409
            # Fetch products in one query only when building a new workbook.
            pi = PI.query.options(db.joinedload(PI.customer),
                                  db.selectinload(PI.items).joinedload(PIItem.product)).filter_by(id=pi_id).one()
            try:
                with TemporaryDirectory(prefix='pi-office-') as work_dir:
                    workbook = _valid_workbook(build_workbook(pi, template, work_dir, request.form))
            except (TemplateError, ValueError, OfficeError) as exc:
                return jsonify(error=str(exc)), 400
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        if source_version and workbook is not None:
            current = db.session.query(PI.version, PI.salesperson, PI.deleted_at).filter_by(id=pi_id).one_or_none()
            if not current or current.deleted_at or (user.role != 'admin' and current.salesperson != user.salesperson_name):
                abort(404)
            if source_version != (current.version or 1):
                return jsonify(error=stale_source), 409
        OfficeExportDraft.query.filter(OfficeExportDraft.updated_at < now - DRAFT_AGE).delete()
        draft = matches.populate_existing().first()
        if reset_key:
            if not draft or draft.key != reset_key or draft.revision != reset_revision:
                db.session.rollback()
                return jsonify(error='副本已更新，请重新打开模板后再重建。'), 409
            draft.workbook = workbook
            draft.revision += 1
            draft.closed = True
            audit('update', 'pi', pi.id, f'从 PI 重建在线导出副本：{template.name}',
                  after={'draft_id': draft.id, 'template_id': template.id})
        elif draft is None:
            if workbook is None:
                db.session.rollback()
                return jsonify(error='副本已过期，请重新打开模板。'), 409
            draft = OfficeExportDraft(id=uuid4().hex, key=uuid4().hex,
                                      pi_id=pi.id, user_id=user.id, template_id=template.id,
                                      source_version=source_version,
                                      filename=order_filename(pi, template.code, 'xlsx', template_name=template.name),
                                      workbook=workbook)
            db.session.add(draft)
            db.session.flush()
            audit('create', 'pi', pi.id, f'创建在线导出副本：{template.name}',
                  after={'draft_id': draft.id, 'template_id': template.id})
        if draft.closed:
            draft.key, draft.closed = uuid4().hex, False
            draft.save_request, draft.save_state = '', 'saved'
        draft.updated_at = now
        draft_versions = [version for version, in db.session.query(OfficeExportDraft.source_version)
                          .filter_by(pi_id=pi.id, user_id=user.id, template_id=template.id)
                          .order_by(OfficeExportDraft.source_version.desc())]
        db.session.commit()
        prefix = current_app.config['ONLINE_OFFICE_PI_ORIGIN']
        config = {
            'documentType': 'cell',
            'type': 'desktop', 'width': '100%', 'height': '100%',
            'document': {'fileType': 'xlsx', 'key': draft.key, 'title': draft.filename,
                         'url': _file_url(draft, user),
                         'permissions': {'edit': True, 'download': False, 'print': False}},
            'editorConfig': {'callbackUrl': prefix + url_for('online_office.callback', draft_id=draft.id),
                             'lang': 'zh-CN', 'mode': 'edit',
                             'user': {'id': str(user.id), 'name': user.username},
                             'customization': {'forcesave': False}},
        }
        config['token'] = _signed(config)
        return jsonify(config=config, filename=draft.filename, draftVersions=draft_versions, **_revision(draft),
                       statusUrl=url_for('online_office.status', draft_id=draft.id),
                       saveUrl=url_for('online_office.save', draft_id=draft.id),
                       outputUrl=url_for('online_office.output', draft_id=draft.id))

    @bp.get('/office/export/<draft_id>/file')
    def source(draft_id):
        try:
            permitted_id, key, version, revision = _permit().loads(request.args.get('permit', ''), max_age=43200)
        except (BadSignature, ValueError, TypeError):
            abort(403)
        if permitted_id != draft_id:
            abort(403)
        draft = live_draft(draft_id)
        user = permitted_user(draft)
        if version != user.auth_version or key != draft.key:
            abort(403)
        if revision is not None and revision != draft.revision:
            abort(409)
        workbook = draft.workbook
        if revision is not None:
            template = db.session.get(DocumentTemplate, draft.template_id)
            workbook = prepare_pdf_workbook(
                workbook, pi_layout=bool(template and template.code in ('system-default', 'qisuo-legacy')),
                center_pi2=bool(template and template.code == 'qisuo-legacy'),
            )
        return _file_response(workbook, draft.filename, XLSX)

    @bp.post('/office/export/<draft_id>/callback')
    @csrf.exempt
    def callback(draft_id):
        payload = _callback_payload()
        draft = live_draft(draft_id)
        permitted_user(draft)
        return store_office_callback(draft, payload)

    @bp.get('/office/export/<draft_id>/status')
    @login_required
    def status(draft_id):
        return jsonify(**_revision(owned_draft(draft_id)))

    @bp.post('/office/export/<draft_id>/save')
    @login_required
    def save(draft_id):
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        draft = owned_draft(draft_id)
        return request_office_save(draft, request.form.get('key'))

    @bp.get('/office/export/<draft_id>/output')
    @login_required
    def output(draft_id):
        draft = owned_draft(draft_id)
        format = request.args.get('format')
        if format not in {'xlsx', 'pdf'}:
            abort(400)
        if draft.save_state == 'pending' or request.args.get('revision', type=int) != draft.revision:
            return jsonify(error='副本正在保存或已更新，请重新生成。'), 409
        if format == 'xlsx':
            return _file_response(draft.workbook, draft.filename, XLSX)
        name = draft.filename.removesuffix('.xlsx') + '.pdf'
        editor_key, revision = draft.key, draft.revision
        key = ('office', draft.user_id, draft.id, editor_key, revision)
        cached = pdf_cache.get(key)
        if cached is not None:
            return _file_response(cached, name, 'application/pdf', attachment=request.args.get('download') == '1')
        conversion = _api('converter', {
            'async': False, 'filetype': 'xlsx', 'outputtype': 'pdf',
            'key': f'{draft.id}-{draft.revision}-print-v3', 'title': draft.filename,
            'url': _file_url(draft, current_user(), exact=True),
        })
        file_url = conversion.get('fileUrl')
        if conversion.get('error') or not isinstance(file_url, str):
            raise OfficeError('PDF 转换失败。已保存的 Excel 副本仍可下载。')
        pdf = _fetch(file_url)
        if not pdf.startswith(b'%PDF-'):
            raise OfficeError('编辑服务未返回有效的 PDF 文件。')
        db.session.refresh(draft)
        if draft.revision != revision or draft.key != editor_key or draft.save_state == 'pending':
            return jsonify(error='副本正在保存或已更新，请重新生成。'), 409
        pdf_cache.put(key, pdf)
        return _file_response(pdf, name, 'application/pdf', attachment=request.args.get('download') == '1')

    app.register_blueprint(bp)
