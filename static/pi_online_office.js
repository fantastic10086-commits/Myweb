(() => {
    const root = document.getElementById('officeWorkbench');
    if (!root) return;

    const element = id => document.getElementById(id);
    const templates = [...root.querySelectorAll('#officeTemplates button')];
    const sourceForm = element('officeSourceForm');
    const editorPanel = element('officeEditorPanel');
    const mount = element('officeEditorMount');
    const pdfPanel = element('officePdfPanel');
    const status = element('officeStatus');
    const excelView = element('officeExcelView');
    const pdfView = element('officePdfView');
    const resetButton = element('officeReset');
    const restoreButton = element('officeRestore');
    const adjustments = element('customer_adjustments_json');
    const defaultButton = element('officeOpenDefault');
    const versionSelect = element('officeVersion');
    const actions = ['officeSave', 'officeDownloadExcel', 'officeDownloadPdf'].map(element);
    const csrf = document.querySelector('meta[name=csrf-token]').content;
    const delay = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
    let editor, session, pdf, changeEvent = 0;
    let busy = false, ready = false, syncing = false, dirty = false;
    let editorInteracted = false;
    let originalAdjustments;

    function setStatus(message, error = false) {
        status.textContent = message;
        status.classList.toggle('text-danger', error);
        status.classList.toggle('text-muted', !error);
        if (defaultButton) defaultButton.hidden = !error || !window.DocsAPI;
    }

    function setControls() {
        for (const action of [excelView, pdfView, ...actions]) action.disabled = busy || !ready;
        for (const input of [...templates, ...sourceForm.elements]) input.disabled = busy;
        resetButton.disabled = restoreButton.disabled = busy || !session;
        if (defaultButton) defaultButton.disabled = busy;
        editorPanel.inert = busy;
    }

    function setView(showPdf) {
        editorPanel.hidden = showPdf;
        pdfPanel.hidden = !showPdf;
        excelView.className = showPdf ? 'btn btn-outline-primary' : 'btn btn-primary';
        pdfView.className = showPdf ? 'btn btn-primary' : 'btn btn-outline-primary';
        excelView.setAttribute('aria-pressed', String(!showPdf));
        pdfView.setAttribute('aria-pressed', String(showPdf));
    }

    function clearPdf() {
        pdfPanel.removeAttribute('src');
        if (pdf) URL.revokeObjectURL(pdf.url);
        pdf = null;
    }

    async function fetchOffice(url, options) {
        const response = await fetch(url, { cache: 'no-store', ...options });
        if (!response.ok || response.redirected) {
            const body = await response.json().catch(() => ({}));
            throw new Error(body.error || '请求未完成，请刷新页面后重试。');
        }
        return response;
    }

    async function post(url, body) {
        const response = await fetchOffice(url, { method: 'POST', headers: { 'X-CSRFToken': csrf }, body });
        return response.json();
    }

    async function statusOfDraft() {
        return (await fetchOffice(session.statusUrl)).json();
    }

    function noteEditorFocus() {
        if (ready && !editorPanel.hidden && document.activeElement?.tagName === 'IFRAME' &&
            mount.contains(document.activeElement)) editorInteracted = true;
    }

    window.addEventListener('blur', () => setTimeout(noteEditorFocus, 0));
    root.addEventListener('pointerdown', noteEditorFocus, true);

    async function saveCopy() {
        setStatus('正在保存编辑副本…');
        if (!editorPanel.hidden) await delay(300);
        const syncDeadline = Date.now() + 10000;
        for (let attempt = 0; attempt < 4; attempt += 1) {
            while (syncing && Date.now() < syncDeadline) await delay(150);
            if (syncing) break;

            const changeAtSave = changeEvent;
            const previousRevision = session.revision;
            let state = await post(session.saveUrl, new URLSearchParams({ key: session.config.document.key }));
            const requestId = state.requestId;
            const deadline = Date.now() + 55000;
            while (state.requestId === requestId && state.state === 'pending' && Date.now() < deadline) {
                await delay(500);
                state = await statusOfDraft();
            }
            if (state.requestId !== requestId || state.state !== 'saved') break;
            session.revision = state.revision;

            if (state.revision === previousRevision && (dirty || attempt === 0 && !editorPanel.hidden)) {
                // Give edits that are still reaching ONLYOFFICE a chance to be saved.
                await delay(600);
                continue;
            }
            if (syncing || changeEvent !== changeAtSave) continue;

            if (state.revision !== previousRevision) editorInteracted = false;
            dirty = false;
            setStatus('副本已保存');
            return state.revision;
        }
        throw new Error('暂未确认最新修改已保存。请按回车完成单元格编辑后重试。');
    }

    async function run(action) {
        if (busy) return;
        noteEditorFocus();
        busy = true;
        setControls();
        try {
            await action();
        } catch (error) {
            setStatus(error.message, true);
        } finally {
            busy = false;
            setControls();
        }
    }

    function openTemplate(button, rebuild = '') {
        return run(async () => {
            if (!window.DocsAPI) throw new Error('在线编辑服务暂不可用，请刷新页面后重试。');
            if (dirty && session && !rebuild) await saveCopy();
            setStatus('正在打开模板…');
            const form = new URLSearchParams({ source_version: root.dataset.sourceVersion });
            if (rebuild !== 'original') {
                for (const name of ['company_header', 'account_id', 'delivery_time', 'shipping_address']) {
                    const field = sourceForm.elements.namedItem(name);
                    if (field) form.set(name, field.value);
                }
                if (button.dataset.templateCode === 'trade-contract') {
                    form.set('contract_loading_port', element('officeLoadingPort').value);
                    form.set('contract_destination_port', element('officeDestinationPort').value);
                }
                if (adjustments.value !== originalAdjustments) form.set(adjustments.name, adjustments.value);
            }
            form.set('template_id', button.dataset.templateId);
            if (rebuild) {
                const current = await statusOfDraft();
                form.set('reset_key', session.config.document.key);
                form.set('reset_revision', current.revision);
            }
            const next = await post(root.dataset.openUrl, form);
            if (rebuild === 'original') sourceForm.reset();
            const versions = next.draftVersions || [];
            versionSelect.replaceChildren(...versions.map(version =>
                new Option(version ? `订单版本 ${version}` : '原导出副本', version)));
            versionSelect.value = root.dataset.sourceVersion;
            element('officeVersions').hidden = versions.length < 2;
            if (editor) editor.destroyEditor();
            clearPdf();
            setView(false);
            session = next;
            ready = syncing = dirty = false;
            editorInteracted = false;
            element('officeContractFields').hidden = button.dataset.templateCode !== 'trade-contract';
            const selected = templates.find(item => item.dataset.templateId === button.dataset.templateId);
            for (const item of templates) {
                item.classList.toggle('active', item === selected);
                item.setAttribute('aria-pressed', String(item === selected));
            }
            element('officePlaceholder').hidden = true;
            mount.hidden = false;
            const target = document.createElement('div');
            target.id = 'officeSheetEditor';
            mount.replaceChildren(target);
            setStatus('正在加载 Excel…');
            const config = {
                ...next.config,
                events: {
                    onDocumentReady: () => {
                        if (session !== next) return;
                        ready = true;
                        setStatus(session.filename);
                        setControls();
                    },
                    onDocumentStateChange: event => {
                        if (session !== next) return;
                        syncing = Boolean(event.data);
                        if (syncing) {
                            dirty = true;
                            changeEvent += 1;
                        }
                    },
                    onRequestRefreshFile: () => {
                        if (session !== next) return;
                        run(async () => {
                            ready = false;
                            setStatus('正在重新打开已保存的版本…');
                            const previousKey = session.config.document.key;
                            const reopen = new URLSearchParams({ template_id: button.dataset.templateId,
                                source_version: root.dataset.sourceVersion });
                            for (let attempt = 0; attempt < 20; attempt += 1) {
                                const latest = await post(root.dataset.openUrl, reopen);
                                if (latest.config.document.key !== previousKey) {
                                    Object.assign(session, latest);
                                    clearPdf();
                                    setView(false);
                                    syncing = dirty = false;
                                    editorInteracted = false;
                                    editor.refreshFile(latest.config);
                                    return;
                                }
                                await new Promise(resolve => setTimeout(resolve, 700));
                            }
                            throw new Error('上一编辑会话还在保存，请重新选择此模板。');
                        });
                    },
                    onError: () => {
                        if (session !== next) return;
                        ready = false;
                        setControls();
                        setStatus('在线编辑器无法打开文件，可重新选择模板或刷新页面后重试。', true);
                    },
                },
            };
            editor = new DocsAPI.DocEditor(target.id, config);
        });
    }

    function findOutput(format, revision) {
        const query = new URLSearchParams({ format, revision });
        return fetchOffice(session.outputUrl + '?' + query);
    }

    function download(url, filename, temporary = false) {
        const link = document.createElement('a');
        link.href = url;
        link.download = filename;
        document.body.append(link);
        link.click();
        link.remove();
        if (temporary) setTimeout(() => URL.revokeObjectURL(url), 15000);
    }

    async function makePdf() {
        const revision = await saveCopy();
        // An unfinished edit inside the iframe is not reported by the editor's save events.
        if (!editorPanel.hidden && editorInteracted) {
            const proceed = window.confirm('暂未检测到新的已保存修改。如果还在输入单元格，请取消并按回车确认。要使用当前已保存的版本生成 PDF 吗？');
            if (!proceed) {
                setStatus('请在 Excel 中按回车确认单元格内容，再生成 PDF。');
                return null;
            }
            editorInteracted = false;
        }
        if (dirty) throw new Error('检测到新的 Excel 修改，请重新生成 PDF。');
        if (!pdf || pdf.revision !== revision) {
            setStatus('正在生成 PDF…');
            const blob = await (await findOutput('pdf', revision)).blob();
            if (dirty) throw new Error('检测到新的 Excel 修改，请重新生成 PDF。');
            clearPdf();
            pdf = { revision, url: URL.createObjectURL(blob) };
            pdfPanel.src = pdf.url;
        }
        setStatus('PDF 已生成');
        return pdf;
    }

    excelView.addEventListener('click', () => setView(false));
    pdfView.addEventListener('click', () => run(async () => {
        if (await makePdf()) setView(true);
    }));
    element('officeSave').addEventListener('click', () => run(saveCopy));
    element('officeDownloadExcel').addEventListener('click', () => run(async () => {
        const revision = await saveCopy();
        const blob = await (await findOutput('xlsx', revision)).blob();
        download(URL.createObjectURL(blob), session.filename, true);
    }));
    element('officeDownloadPdf').addEventListener('click', () => run(async () => {
        const preview = await makePdf();
        if (preview) download(preview.url, session.filename.replace(/\.xlsx$/i, '.pdf'));
    }));

    for (const item of templates) item.addEventListener('click', () => openTemplate(item));
    if (defaultButton) defaultButton.addEventListener('click', () => openTemplate(defaultButton));
    function rebuildTemplate(mode, message) {
        const selected = templates.find(item => item.classList.contains('active'));
        if (selected && window.confirm(message)) openTemplate(selected, mode);
    }
    resetButton.addEventListener('click', () => rebuildTemplate('settings', '将按左侧设置重建副本，当前副本中的编辑内容将被清除。继续重建？'));
    restoreButton.addEventListener('click', () => rebuildTemplate('original', '将从原 PI 恢复数据，当前副本中的编辑内容将被清除。继续恢复？'));
    sourceForm.addEventListener('submit', event => event.preventDefault());
    versionSelect.addEventListener('change', () => {
        const selected = templates.find(item => item.classList.contains('active'));
        const url = new URL(window.location.href);
        url.searchParams.set('template_id', selected.dataset.templateId);
        url.searchParams.set('source_version', versionSelect.value);
        window.location.assign(url);
        versionSelect.value = root.dataset.sourceVersion;
    });
    element('officeTemplateSearch').addEventListener('input', event => {
        const value = event.target.value.trim().toLocaleLowerCase();
        for (const item of templates) item.hidden = !item.textContent.toLocaleLowerCase().includes(value);
        element('officeNoTemplates').hidden = templates.some(item => !item.hidden);
    });

    window.addEventListener('beforeunload', event => {
        if (!dirty) return;
        event.preventDefault();
        event.returnValue = '';
    });

    document.addEventListener('DOMContentLoaded', () => {
        originalAdjustments = adjustments.value;
        if (defaultButton) openTemplate(defaultButton);
    });
})();
