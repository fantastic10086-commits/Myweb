(function () {
    const editButton = document.getElementById('editCustomerProfile');
    const editor = document.getElementById('customerProfileEditor');
    const summary = document.getElementById('customerProfileSummary');
    const status = document.getElementById('customerProfileStatus');
    const heading = document.getElementById('customerDetailName');
    const piName = document.getElementById('customerPiName');
    const titleSuffix = document.title.slice(heading.textContent.length);

    function setStatus(message, state = 'secondary') {
        status.textContent = message;
        status.className = message ? 'alert alert-' + state + ' py-2 mb-3' : 'd-none';
    }

    function closeEditor() {
        editor.hidden = true;
        editor.replaceChildren();
        summary.hidden = false;
        editButton.hidden = false;
        editButton.setAttribute('aria-expanded', 'false');
        editButton.focus({preventScroll: true});
    }

    function connectForm(form) {
        initCustomerContacts(form);
        const fields = form.querySelector('#customerInlineFields');
        const contacts = form.querySelector('#contactsJson');
        const contactFields = form.querySelector('#customerInlineContacts');
        const contactDetails = form.querySelector('#customerInlineContactDetails');
        const initialContacts = contacts.value;

        form.querySelector('#cancelCustomerProfile').addEventListener('click', () => {
            setStatus('');
            closeEditor();
        });
        form.addEventListener('submit', async event => {
            event.preventDefault();
            if (fields.disabled) return;

            // An unchanged contact list can contain legacy data. Submit only edited contacts.
            const contactsChanged = contacts.value !== initialContacts;
            if (contactsChanged) contactDetails.open = true;
            contactFields.disabled = !contactsChanged;
            const data = form.reportValidity() ? new FormData(form) : null;
            contactFields.disabled = false;
            if (!data) return;

            fields.disabled = true;
            setStatus('正在保存…');
            try {
                const response = await fetch(form.action, {method: 'POST', body: data});
                if (response.redirected) throw new Error('保存前需要重新登录，请刷新页面后重试。');
                const result = await response.json().catch(() => ({}));
                if (!response.ok || typeof result.summary !== 'string') {
                    throw new Error(result.error || '客户信息保存失败，请重试。');
                }
                summary.innerHTML = result.summary;
                heading.textContent = piName.textContent = result.name;
                document.title = result.name + titleSuffix;
                setStatus('客户信息已保存。', 'success');
                closeEditor();
            } catch (error) {
                setStatus(error.message || '客户信息保存失败，请重试。', 'danger');
            } finally {
                fields.disabled = false;
            }
        });
    }

    editButton.addEventListener('click', async () => {
        editButton.disabled = true;
        setStatus('正在加载编辑表单…');
        try {
            const response = await fetch(editButton.dataset.url, {cache: 'no-store'});
            if (!response.ok || response.redirected) throw new Error('无法打开客户编辑，请刷新页面后重试。');
            editor.innerHTML = await response.text();
            const form = editor.querySelector('#customerInlineForm');
            if (!form) throw new Error('无法读取客户编辑表单，请刷新页面后重试。');
            connectForm(form);
            summary.hidden = true;
            editButton.hidden = true;
            editButton.setAttribute('aria-expanded', 'true');
            editor.hidden = false;
            setStatus('');
            form.elements.name.focus();
        } catch (error) {
            setStatus(error.message || '无法打开客户编辑，请重试。', 'danger');
        } finally {
            editButton.disabled = false;
        }
    });
})();
