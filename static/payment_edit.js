(function () {
    var activeEditor = null;
    var maxReceiptBytes = 12 * 1024 * 1024;

    function element(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    window.hasPendingPaymentEdit = function () {
        return !!(activeEditor && (activeEditor.busy || activeEditor.isDirty()));
    };
    window.confirmDiscardPaymentEdit = function () {
        if (!activeEditor) return true;
        if (activeEditor.busy) {
            activeEditor.showStatus('正在保存修改，请稍候。', false);
            return false;
        }
        if (activeEditor.isDirty() && !window.confirm('回款修改尚未保存，确定放弃这些修改吗？')) return false;
        activeEditor.close();
        return true;
    };
    window.addEventListener('beforeunload', function (event) {
        if (!window.hasPendingPaymentEdit()) return;
        event.preventDefault();
        event.returnValue = '';
    });

    window.openPaymentEdit = function (row, payment, piId, shipped, receivingAccounts) {
        if (!window.confirmDiscardPaymentEdit()) return;
        var editor = element('div', 'payment-edit-row bg-light rounded p-3 mt-2');
        var form = element('form', 'row g-2');
        var selectedFile = null, previewUrl = '', expanded = false;
        var modal = row.closest('#paymentModal');
        var fields = {};
        function field(name, label, type, value, columns, required) {
            var col = element('div', columns || 'col-md-6');
            var caption = element('label', 'form-label small', label);
            var input = element(type === 'textarea' || type === 'select' ? type : 'input', type === 'select' ? 'form-select form-select-sm' : 'form-control form-control-sm');
            input.id = 'payment-edit-' + payment.id + '-' + name;
            input.name = name; caption.htmlFor = input.id;
            if (type !== 'textarea' && type !== 'select') input.type = type;
            if (type !== 'file') input.value = value == null ? '' : String(value);
            input.required = !!required;
            col.append(caption, input); form.append(col); fields[name] = input;
            return input;
        }
        var currency = payment.receiving_account_currency || ((receivingAccounts || [])[0] || {}).currency || '原币';
        var amount = field('amount', '实收金额（' + currency + '） *', 'number', Number(payment.amount).toFixed(2), 'col-md-4', true);
        amount.min = '0.01'; amount.step = '0.01';
        var day = field('received_on', '实际到账日期' + (payment.received_on ? ' *' : ''), 'date', payment.received_on || '', 'col-md-4', !!payment.received_on);
        if (!payment.received_on) day.parentElement.append(element('div', 'small text-muted mt-1', '历史未填写；留空保留原记录，按登记日期统计。'));
        day.max = new Date(Date.now() + 8 * 60 * 60 * 1000).toISOString().slice(0, 10);
        var fee = field('fee', '手续费（' + currency + '）', 'number', Number(payment.fee || 0).toFixed(2), 'col-md-4', true);
        fee.min = '0'; fee.step = '0.01';
        var reference = field('order_no', '回款流水号 *', 'text', payment.order_no || '', 'col-md-6', true);
        reference.maxLength = 200;
        var account = field('receiving_account_id', '到账账户', 'select', '', 'col-md-6', false);
        var originalAccountId = payment.receiving_account_id == null ? '' : String(payment.receiving_account_id);
        var accounts = receivingAccounts || [];
        if (!accounts.some(function (item) { return String(item.id) === originalAccountId; })) {
            var originalOption = element('option', '', (payment.receiving_account_name || '未指定') + '（保留历史账户）');
            originalOption.value = originalAccountId; account.append(originalOption);
        }
        accounts.forEach(function (item) {
            var option = element('option', '', item.name + '（' + item.currency + '）');
            option.value = String(item.id); account.append(option);
        });
        account.value = originalAccountId;
        var attachment = field('attachment', '回款凭证（可替换）', 'file', '', 'col-12', false);
        attachment.accept = 'image/jpeg,image/png,image/webp,image/gif';
        var previewWrap = element('div', 'col-12');
        var fileHelp = element('div', 'small text-muted mb-2', '未选择新图片时保留原凭证；可在此编辑区按 Ctrl+V / ⌘V 粘贴图片。支持 JPG、PNG、WebP、GIF，最大 12 MB。');
        var fileName = element('div', 'small mb-2'); fileName.style.overflowWrap = 'anywhere';
        var previewButton = element('button', 'payment-receipt'); previewButton.type = 'button';
        previewButton.setAttribute('aria-expanded', 'false');
        var previewImage = element('img'); previewImage.alt = '回款凭证预览';
        previewImage.style.objectFit = 'contain'; previewImage.style.width = '84px'; previewImage.style.height = '84px';
        var previewCaption = element('span', '', '凭证 · 点击放大');
        previewButton.append(previewImage, previewCaption);
        var resetAttachment = element('button', 'btn btn-sm btn-outline-secondary ms-2', '取消替换'); resetAttachment.type = 'button';
        previewWrap.append(fileHelp, fileName, previewButton, resetAttachment); form.append(previewWrap);
        var note = field('note', '备注', 'textarea', payment.note || '', 'col-12', false);
        note.rows = 2; note.maxLength = 200;
        var reason = field('reason', '修改原因 *', 'textarea', '', 'col-12', true);
        reason.maxLength = 500; reason.rows = 2;
        form.append(element('div', 'col-12 small text-muted', '修改直接生效并更新相关统计，修改前后的内容会保留在修改记录中。'));
        if (shipped) form.append(element('div', 'col-12 text-danger small fw-semibold', '该订单已有发货记录。修改后若未付清，将标记异常并保留原发货记录。'));
        var status = element('div', 'col-12 small'); status.setAttribute('role', 'status'); status.setAttribute('aria-live', 'polite'); form.append(status);
        var actions = element('div', 'col-12 d-flex gap-2');
        var save = element('button', 'btn btn-sm btn-primary', '保存修改'); save.type = 'submit';
        var cancel = element('button', 'btn btn-sm btn-outline-secondary', '取消'); cancel.type = 'button';
        actions.append(save, cancel); form.append(actions);

        function values() {
            return JSON.stringify(Object.keys(fields).filter(function (name) { return name !== 'attachment'; }).map(function (name) { return fields[name].value; }));
        }
        var initialValues = values();
        var state = {
            busy: false,
            isDirty: function () { return !!selectedFile || values() !== initialValues; },
            showStatus: function (message, error) {
                status.className = 'col-12 small ' + (error ? 'text-danger' : 'text-muted');
                status.textContent = message;
            },
            close: function () {
                if (previewUrl) URL.revokeObjectURL(previewUrl);
                if (modal) modal.removeEventListener('hide.bs.modal', onModalHide);
                editor.remove();
                if (activeEditor === state) activeEditor = null;
            }
        };
        activeEditor = state;
        function onModalHide(event) {
            if (event.defaultPrevented) return;
            if (!window.confirmDiscardPaymentEdit()) event.preventDefault();
        }
        if (modal) modal.addEventListener('hide.bs.modal', onModalHide);
        cancel.onclick = function () { window.confirmDiscardPaymentEdit(); };

        function refreshPreview() {
            var hasImage = !!selectedFile || !!payment.has_attachment;
            previewButton.hidden = !hasImage; resetAttachment.hidden = !selectedFile;
            previewButton.setAttribute('aria-expanded', String(expanded));
            previewButton.setAttribute('aria-label', expanded ? '收起回款凭证' : '放大回款凭证');
            previewImage.style.width = expanded ? '100%' : '84px';
            previewImage.style.height = expanded ? 'auto' : '84px';
            previewImage.style.maxHeight = expanded ? '65vh' : '84px';
            previewButton.style.width = expanded ? '100%' : '';
            previewImage.hidden = false;
            if (hasImage) previewImage.src = selectedFile ? previewUrl : '/payments/' + payment.id + '/attachment' + (expanded ? '' : '?thumbnail=1');
            else previewImage.removeAttribute('src');
            previewCaption.textContent = expanded ? '点击收起凭证' : '凭证 · 点击放大';
            fileName.textContent = selectedFile ? '待替换凭证：' + selectedFile.name : (payment.has_attachment ? '当前凭证' : '当前未上传凭证');
        }
        previewImage.onerror = function () { previewImage.hidden = true; previewCaption.textContent = '图片加载失败，点击重试'; };
        previewButton.onclick = function () { expanded = !expanded; refreshPreview(); };
        function useFile(file) {
            if (!file) return;
            if (state.busy) return;
            if (['image/jpeg', 'image/png', 'image/webp', 'image/gif'].indexOf(file.type) < 0) {
                attachment.value = ''; state.showStatus('请选择 JPG、PNG、WebP 或 GIF 图片。', true); return;
            }
            if (file.size > maxReceiptBytes || file.size === 0) {
                attachment.value = ''; state.showStatus(file.size === 0 ? '图片为空，请重新选择。' : '凭证图片不能超过 12 MB。', true); return;
            }
            if (previewUrl) URL.revokeObjectURL(previewUrl);
            selectedFile = file; previewUrl = URL.createObjectURL(file); expanded = false;
            state.showStatus('', false); refreshPreview();
        }
        attachment.onchange = function () { if (attachment.files && attachment.files[0]) useFile(attachment.files[0]); };
        resetAttachment.onclick = function () {
            if (state.busy) return;
            if (previewUrl) URL.revokeObjectURL(previewUrl);
            selectedFile = null; previewUrl = ''; attachment.value = ''; expanded = false; refreshPreview();
        };
        editor.addEventListener('paste', function (event) {
            if (!event.clipboardData) return;
            var items = event.clipboardData.items || [];
            for (var i = 0; i < items.length; i++) {
                if (items[i].type.indexOf('image/') !== 0) continue;
                event.preventDefault(); event.stopPropagation();
                useFile(items[i].getAsFile());
                return;
            }
        });
        refreshPreview();

        form.onsubmit = async function (event) {
            event.preventDefault();
            if (state.busy) return;
            if (!reason.value.trim()) { reason.focus(); state.showStatus('请填写修改原因。', true); return; }
            if (!reference.value.trim()) { reference.focus(); state.showStatus('请填写回款流水号。', true); return; }
            if (!form.reportValidity()) return;
            if (window.preparePaymentEditSave && !window.preparePaymentEditSave()) return;
            var payload = new FormData();
            ['amount', 'fee', 'order_no', 'note', 'reason'].forEach(function (name) { payload.append(name, fields[name].value.trim()); });
            if (day.value) payload.append('received_on', day.value);
            if (account.value !== originalAccountId) payload.append('receiving_account_id', account.value);
            payload.append('revision', payment.revision);
            if (selectedFile) payload.append('attachment', selectedFile, selectedFile.name || 'payment-receipt.png');
            state.busy = true;
            form.querySelectorAll('input, textarea, select, button').forEach(function (input) { input.disabled = true; });
            state.showStatus(selectedFile ? '正在上传凭证并保存修改…' : '正在保存修改…', false);
            try {
                var csrf = document.querySelector('meta[name="csrf-token"]');
                var response = await fetch('/api/pi/' + piId + '/payments/' + payment.id + '/edit', {
                    method: 'POST', headers: {'X-CSRFToken': csrf ? csrf.content : ''}, body: payload
                });
                var data;
                try { data = await response.json(); }
                catch (_) { throw Error(response.status === 413 ? '凭证图片过大，请使用 12 MB 以内的图片。' : '服务器返回异常，修改内容已保留。请检查连接后重试。'); }
                if (!response.ok) throw Error(data.error || '保存失败，修改内容已保留，请重试。');
                if (data.shipping_payment_shortfall) alert(data.message);
                var isPage = modal && modal.dataset.page === 'true';
                state.close();
                if (window.finishPaymentEditSave) window.finishPaymentEditSave();
                if (window.orderSync && window.viewPayments) {
                    window.orderSync.changed(piId);
                    window.viewPayments(piId);
                    return;
                }
                if (!isPage) {
                    try { sessionStorage.setItem('reopenPaymentPi', String(piId)); } catch (_) {}
                }
                window.location.reload();
            } catch (error) {
                state.busy = false;
                state.showStatus(error.message || '保存失败，修改内容已保留，请重试。', true);
                form.querySelectorAll('input, textarea, select, button').forEach(function (input) { input.disabled = false; });
            }
        };
        editor.append(form); row.after(editor); amount.focus();
    };

    function shown(value) { return value === undefined || value === null || value === '' ? '—' : String(value); }
    function attachmentLink(url, text) {
        if (!url || !/^\/(?!\/)/.test(url)) return null;
        var link = element('a', 'me-3', text); link.href = url; link.target = '_blank'; link.rel = 'noopener';
        return link;
    }
    window.appendPaymentEdits = function (body, payment) {
        if (!payment.edits || !payment.edits.length) return;
        var details = element('details', 'payment-edit-history small text-muted mt-2');
        details.append(element('summary', '', '修改记录（' + payment.edits.length + '）'));
        payment.edits.forEach(function (edit) {
            var entry = element('div', 'py-2 border-bottom');
            entry.style.overflowWrap = 'anywhere'; entry.style.whiteSpace = 'pre-wrap';
            entry.append(element('div', 'fw-semibold', shown(edit.actor) + ' · ' + shown(edit.time)));
            var changes = edit.changes || [
                {label: '实收金额', before: edit.before_amount, after: edit.after_amount},
                {label: '实际到账日期', before: edit.before_date || '未填写', after: edit.after_date || '未填写'}
            ];
            changes.forEach(function (change) {
                entry.append(element('div', '', change.label + '：' + shown(change.before) + ' → ' + shown(change.after)));
            });
            var beforeLink = attachmentLink(edit.before_attachment_url, '查看修改前凭证');
            var afterLink = attachmentLink(edit.after_attachment_url, '查看修改后凭证');
            if (beforeLink || afterLink) {
                var receipts = element('div', 'mt-1');
                if (beforeLink) receipts.append(beforeLink);
                if (afterLink) receipts.append(afterLink);
                entry.append(receipts);
            }
            entry.append(element('div', 'mt-1', '修改原因：' + shown(edit.reason)));
            details.append(entry);
        });
        body.append(details);
    };
    document.addEventListener('DOMContentLoaded', function () {
        try {
            var piId = sessionStorage.getItem('reopenPaymentPi'); sessionStorage.removeItem('reopenPaymentPi');
            var modal = document.getElementById('paymentModal');
            if (modal && modal.dataset.page === 'true') return;
            if (/^\d+$/.test(piId || '') && window.viewPayments) viewPayments(Number(piId));
        } catch (_) {}
    });
})();
