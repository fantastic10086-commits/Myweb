"""Publish administrator-edited Excel masters through the existing office service."""
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from flask import Blueprint, abort, current_app, jsonify, render_template, request, url_for
from itsdangerous import BadSignature

from document_export import PLACEHOLDER_GROUPS
from customs_export import CUSTOMS_FIELD_GROUPS, customs_field_template_bytes
from models import DocumentTemplate, OfficeTemplateDraft, User, db
from online_office import (
    DRAFT_AGE, MAX_FILE, XLSX, OfficeError, _callback_payload, _file_response, _permit,
    _revision, _signed, _valid_workbook, online_office_enabled, request_office_save,
    store_office_callback,
)

EDITABLE_TYPES = {'xlsx', 'packing_a4', 'packing_compact', 'customs'}
FIELDS_PLUGIN = 'asc.{863A8C52-4F52-4B83-BA0D-84D45DB275F3}'
CUSTOMS_FIELDS_PLUGIN = 'asc.{C16BD36C-E11F-463A-943E-37F626529B97}'
STALE_TEMPLATE = '母版已更新。请返回单据模板，重新打开最新母版。'


def register_template_office(app, *, admin_required, current_user, current_password_required,
                             template_path, validate_source, audit):
    bp = Blueprint('template_office', __name__)
    csrf = app.extensions['csrf']

    @bp.before_request
    def require_configuration():
        if not online_office_enabled():
            abort(404)

    @bp.errorhandler(OfficeError)
    def office_error(error):
        return jsonify(error=str(error)), 502

    def template_record(template_id):
        template = db.get_or_404(DocumentTemplate, template_id)
        if template.template_type not in EDITABLE_TYPES:
            abort(404)
        return template

    def live_draft(draft_id):
        draft = db.get_or_404(OfficeTemplateDraft, draft_id)
        if draft.updated_at < datetime.utcnow() - DRAFT_AGE:
            abort(404)
        user = db.session.get(User, draft.user_id)
        if (not user or not user.active or user.role != 'admin' or user.must_change_password
                or draft.auth_version != user.auth_version):
            abort(403)
        return draft

    def owned_draft(draft_id):
        draft = live_draft(draft_id)
        if draft.user_id != current_user().id:
            abort(404)
        return draft

    @bp.get('/document-templates/<int:template_id>/office')
    @admin_required
    def index(template_id):
        template = template_record(template_id)
        return render_template('template_online_office.html', template=template,
                               office_url=current_app.config['ONLINE_OFFICE_URL'])

    @bp.post('/document-templates/<int:template_id>/office/open')
    @admin_required
    def open_draft(template_id):
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        template = template_record(template_id)
        user = current_user()
        now = datetime.utcnow()
        OfficeTemplateDraft.query.filter(OfficeTemplateDraft.updated_at < now - DRAFT_AGE).delete()
        draft = OfficeTemplateDraft.query.filter_by(template_id=template_id, user_id=user.id).first()
        if not draft or draft.base_filename != template.filename or draft.auth_version != user.auth_version:
            try:
                with open(template_path(template), 'rb') as stream:
                    workbook = _valid_workbook(stream.read(MAX_FILE + 1))
                if template.template_type == 'customs':
                    workbook = _valid_workbook(customs_field_template_bytes(workbook))
            except (OSError, ValueError, OfficeError) as exc:
                return jsonify(error=str(exc)), 400
            if not draft:
                draft = OfficeTemplateDraft(id=uuid4().hex, template_id=template_id, user_id=user.id)
                db.session.add(draft)
            draft.auth_version = user.auth_version
            draft.base_filename = template.filename
            draft.workbook = workbook
            draft.revision = 1
            draft.closed = True
        elif template.template_type == 'customs':
            try:
                workbook = _valid_workbook(customs_field_template_bytes(draft.workbook))
            except (OSError, ValueError, OfficeError) as exc:
                return jsonify(error=str(exc)), 400
            if workbook != draft.workbook:
                draft.workbook = workbook
                draft.revision += 1
                draft.closed = True
        if draft.closed:
            draft.key, draft.closed = uuid4().hex, False
            draft.save_request, draft.save_state = '', 'saved'
        draft.updated_at = now
        db.session.commit()

        origin = current_app.config['ONLINE_OFFICE_PI_ORIGIN']
        permit = _permit().dumps(['template', draft.id, draft.key])
        config = {
            'documentType': 'cell', 'type': 'desktop', 'width': '100%', 'height': '100%',
            'document': {
                'fileType': 'xlsx', 'key': draft.key, 'title': f'{template.name}.xlsx',
                'url': origin + url_for('.source', draft_id=draft.id, permit=permit),
                'permissions': {'edit': True, 'download': False, 'print': False},
            },
            'editorConfig': {
                'callbackUrl': origin + url_for('.callback', draft_id=draft.id),
                'lang': 'zh-CN', 'mode': 'edit',
                'user': {'id': str(user.id), 'name': user.username},
                'customization': {'forcesave': False},
            },
        }
        if template.template_type in ('xlsx', 'customs'):
            customs = template.template_type == 'customs'
            config['editorConfig']['plugins'] = {
                'autostart': [CUSTOMS_FIELDS_PLUGIN if customs else FIELDS_PLUGIN],
                'pluginsData': [origin + url_for('.plugin_config', kind='customs' if customs else 'pi')],
            }
        config['token'] = _signed(config)
        return jsonify(config=config, **_revision(draft),
                       statusUrl=url_for('.status', draft_id=draft.id),
                       saveUrl=url_for('.save', draft_id=draft.id),
                       publishUrl=url_for('.publish', draft_id=draft.id))

    @bp.get('/office/template/<draft_id>/file')
    def source(draft_id):
        try:
            kind, permitted_id, key = _permit().loads(request.args.get('permit', ''), max_age=43200)
        except (BadSignature, ValueError, TypeError):
            abort(403)
        if kind != 'template' or permitted_id != draft_id:
            abort(403)
        draft = live_draft(draft_id)
        if draft.key != key:
            abort(403)
        return _file_response(draft.workbook, 'template.xlsx', XLSX)

    @bp.post('/office/template/<draft_id>/callback')
    @csrf.exempt
    def callback(draft_id):
        payload = _callback_payload()
        return store_office_callback(live_draft(draft_id), payload)

    @bp.get('/office/template/<draft_id>/status')
    @admin_required
    def status(draft_id):
        return jsonify(**_revision(owned_draft(draft_id)))

    @bp.post('/office/template/<draft_id>/save')
    @admin_required
    def save(draft_id):
        db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        return request_office_save(owned_draft(draft_id), request.form.get('key'))

    @bp.post('/office/template/<draft_id>/publish')
    @admin_required
    def publish(draft_id):
        if not current_password_required(flash_error=False):
            return jsonify(error='当前管理员密码不正确。'), 403
        draft = owned_draft(draft_id)
        template = template_record(draft.template_id)
        key = request.form.get('key')
        revision = request.form.get('revision', type=int)
        if draft.key != key or draft.revision != revision or draft.save_state != 'saved':
            return jsonify(error='编辑内容已变化，请重新保存后发布。'), 409
        if draft.base_filename != template.filename:
            return jsonify(error=STALE_TEMPLATE), 409
        base_filename = draft.base_filename
        filename = f'{uuid4().hex}.xlsx'
        path = Path(current_app.config['DOCUMENT_TEMPLATE_DIR']) / filename
        published = False
        try:
            path.write_bytes(draft.workbook)
            validate_source(path, template.template_type)
            # Recheck the saved revision and template after validating outside the write lock.
            db.session.rollback()
            db.session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            draft = owned_draft(draft_id)
            template = template_record(draft.template_id)
            if draft.key != key or draft.revision != revision or draft.save_state != 'saved':
                return jsonify(error='编辑内容已变化，请重新保存后发布。'), 409
            if draft.base_filename != base_filename or template.filename != base_filename:
                return jsonify(error=STALE_TEMPLATE), 409
            before = template.to_dict()
            template.filename = draft.base_filename = filename
            draft.updated_at = datetime.utcnow()
            audit('update', 'document_template', template.id,
                  f'发布在线编辑的单据模板：{template.name}', before=before, after=template.to_dict())
            db.session.commit()
            published = True
            return jsonify(success=True)
        except (ValueError, OSError) as exc:
            db.session.rollback()
            return jsonify(error=str(exc)), 400
        finally:
            if not published:
                path.unlink(missing_ok=True)

    @bp.get('/office/template-fields/config.json', defaults={'kind': 'pi'})
    @bp.get('/office/customs-template-fields/config.json', defaults={'kind': 'customs'})
    def plugin_config(kind):
        customs = kind == 'customs'
        response = jsonify({
            'name': '可插入字段',
            'guid': CUSTOMS_FIELDS_PLUGIN if customs else FIELDS_PLUGIN,
            'version': '1.0.0',
            'variations': [{
                'description': '插入单据模板字段',
                'url': 'panel',
                'icons': ['../../static/favicon.png'],
                'EditorsSupport': ['cell'],
                'isViewer': False,
                'initDataType': 'none',
                'type': 'panel',
            }],
        })
        response.headers['Access-Control-Allow-Origin'] = current_app.config['ONLINE_OFFICE_URL']
        return response

    @bp.get('/office/template-fields/panel', defaults={'kind': 'pi'})
    @bp.get('/office/customs-template-fields/panel', defaults={'kind': 'customs'})
    def field_panel(kind):
        office_origin = current_app.config['ONLINE_OFFICE_URL']
        pi_origin = current_app.config['ONLINE_OFFICE_PI_ORIGIN']
        response = current_app.make_response(render_template(
            'office_template_fields.html',
            field_groups=CUSTOMS_FIELD_GROUPS if kind == 'customs' else PLACEHOLDER_GROUPS,
            plugin_guid=CUSTOMS_FIELDS_PLUGIN if kind == 'customs' else FIELDS_PLUGIN,
            office_url=office_origin))
        response.headers['Content-Security-Policy'] = (
            f"frame-ancestors {pi_origin} {office_origin}; "
            f"script-src 'self' {office_origin}; object-src 'none'; base-uri 'none'"
        )
        return response

    app.register_blueprint(bp)
