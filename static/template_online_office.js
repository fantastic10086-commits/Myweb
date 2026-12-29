(() => {
    const root = document.getElementById('templateOffice');
    if (!root) return;
    const status = document.getElementById('templateStatus');
    const panel = document.getElementById('templateEditorPanel');
    const mount = document.getElementById('templateEditorMount');
    const publishButton = document.getElementById('templatePublish');
    const modal = document.getElementById('templatePublishModal');
    const form = document.getElementById('templatePublishForm');
    const errorMessage = document.getElementById('templatePublishError');
    const confirm = document.getElementById('templatePublishConfirm');
    const password = document.getElementById('templatePublishPassword');
    const csrf = document.querySelector('meta[name=csrf-token]').content;
    const delay = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
    let session, editor;
    let ready = false, dirty = false, syncing = false, changes = 0, publishing = false;

    function showStatus(message, error = false) {
        status.textContent = message;
        status.classList.toggle('text-danger', error);
    }

    async function requestState(url, fields) {
        const options = fields ? {
            method: 'POST', headers: { 'X-CSRFToken': csrf },
            body: new URLSearchParams(fields),
        } : {};
        const response = await fetch(url, { cache: 'no-store', ...options });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || response.redirected) {
            throw new Error(data.error || '请求未完成，请刷新页面后重试。');
        }
        return data;
    }

    async function saveDraft() {
        const key = session.config.document.key;
        const syncDeadline = Date.now() + 10000;
        for (let attempt = 0; attempt < 4; attempt += 1) {
            while (syncing && Date.now() < syncDeadline) await delay(150);
            if (syncing) break;
            const changeAtSave = changes;
            const previousRevision = session.revision;
            let state = await requestState(session.saveUrl, { key });
            const requestId = state.requestId;
            const deadline = Date.now() + 55000;
            while (state.requestId === requestId && state.state === 'pending' && Date.now() < deadline) {
                await delay(500);
                state = await requestState(session.statusUrl);
            }
            if (state.requestId !== requestId || state.state !== 'saved') break;
            session.revision = state.revision;
            if (state.revision === previousRevision && (dirty || attempt === 0)) {
                await delay(600);
                continue;
            }
            if (syncing || changeAtSave !== changes) continue;
            dirty = false;
            return { key, revision: state.revision };
        }
        throw new Error('暂未确认最新修改已保存。请关闭对话框，在表格按回车完成编辑后重试。');
    }

    modal.addEventListener('shown.bs.modal', () => password.focus());
    modal.addEventListener('hide.bs.modal', event => {
        if (publishing) event.preventDefault();
    });
    modal.addEventListener('hidden.bs.modal', () => {
        form.reset();
        errorMessage.textContent = '';
    });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (!ready || publishing) return;
        publishing = true;
        confirm.disabled = true;
        panel.inert = true;
        errorMessage.textContent = '';
        showStatus('正在同步模板并验证…');
        try {
            await delay(300);
            const saved = await saveDraft();
            await requestState(session.publishUrl, { ...saved, current_password: password.value });
            showStatus('模板已发布，后续生成的单据将使用此版本。');
            publishing = false;
            bootstrap.Modal.getInstance(modal).hide();
        } catch (error) {
            errorMessage.textContent = error.message;
            showStatus('模板尚未发布。', true);
        } finally {
            publishing = false;
            confirm.disabled = false;
            panel.inert = false;
        }
    });

    async function openTemplate(refresh = false) {
        if (!window.DocsAPI) throw new Error('在线编辑服务暂不可用，请刷新页面后重试。');
        ready = false;
        publishButton.disabled = true;
        showStatus('正在加载模板…');
        const previousKey = session?.config.document.key;
        for (let attempt = 0; attempt < 20; attempt += 1) {
            const next = await requestState(root.dataset.openUrl, refresh ? {refresh_key: previousKey} : {});
            if (!refresh || previousKey !== next.config.document.key) {
                session = next;
                syncing = dirty = false;
                if (refresh) {
                    editor.refreshFile(next.config);
                    return;
                }
                const target = document.createElement('div');
                target.id = 'templateEditor';
                mount.replaceChildren(target);
                editor = new DocsAPI.DocEditor(target.id, {
                    ...next.config,
                    events: {
                        onDocumentReady: () => {
                            ready = true;
                            publishButton.disabled = false;
                            showStatus('');
                        },
                        onDocumentStateChange: event => {
                            syncing = Boolean(event.data);
                            if (syncing) {
                                dirty = true;
                                changes += 1;
                            }
                        },
                        onRequestRefreshFile: () => openTemplate(true).catch(reportError),
                        onError: () => reportError(new Error('编辑器无法打开模板，请刷新页面后重试。')),
                    },
                });
                return;
            }
            await delay(700);
        }
        throw new Error('上一编辑会话仍在保存，请刷新页面重试。');
    }

    function reportError(error) {
        ready = false;
        publishButton.disabled = true;
        showStatus(error.message, true);
    }

    window.addEventListener('pageshow', event => {
        if (event.persisted) window.location.reload();
    });
    openTemplate().catch(reportError);
})();
