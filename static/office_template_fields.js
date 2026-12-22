(() => {
    const status = document.getElementById('fieldStatus');
    const search = document.getElementById('fieldSearch');
    const list = document.getElementById('fieldList');
    const groups = [...document.querySelectorAll('details')];
    const buttons = [...document.querySelectorAll('[data-field]')];

    // Use the panel message protocol directly. The SDK bootstrap evaluates
    // plugin_init.data, which is intentionally blocked by our CSP.
    const {office, guid} = document.currentScript.dataset;
    const origin = new URL(office).origin;
    const send = (type, data = '') => {
        window.parent.postMessage(JSON.stringify({guid, type, data, recalculate: true}), origin);
    };
    let pending = null;
    let timeout;
    function setEnabled(enabled) {
        for (const button of buttons) button.disabled = !enabled;
    }
    function waitForEditor() {
        clearTimeout(timeout);
        timeout = setTimeout(() => {
            status.textContent = '编辑器未响应，请检查单元格后重新打开字段面板。';
        }, 10000);
    }

    window.addEventListener('message', event => {
        if (event.source !== window.parent || event.origin !== origin || typeof event.data !== 'string') return;
        let message;
        try { message = JSON.parse(event.data); } catch { return; }
        if (message?.guid !== guid) return;
        if (message.type === 'plugin_init') {
            send('initialize_internal');
        } else if (message.type === 'init' && !pending) {
            clearTimeout(timeout);
            setEnabled(true);
            status.textContent = '先选中单元格，再点击字段。';
        } else if (message.type === 'button' && Number(message.button) === -1) {
            send('close');
        } else if (message.type === 'onCommandCallback' && pending) {
            clearTimeout(timeout);
            const address = message.commandReturnData;
            status.textContent = address
                ? `${pending} 已插入 ${address}`
                : '无法插入，请选中可编辑的单元格并结束当前输入后重试。';
            pending = null;
            setEnabled(true);
        }
    });
    status.textContent = '正在连接编辑器…';
    waitForEditor();
    send('initialize');

    search.addEventListener('input', () => {
        const query = search.value.trim().toLowerCase();
        for (const group of groups) {
            const fields = [...group.querySelectorAll('[data-field]')];
            for (const button of fields) {
                const alias = button.dataset.field === 'delivery_time' ? '交货时间' : '';
                button.hidden = ![button.textContent, button.dataset.field, alias]
                    .some(value => value.toLowerCase().includes(query));
            }
            group.hidden = fields.every(button => button.hidden);
            if (query && !group.hidden) group.open = true;
        }
        list.scrollTop = 0;
    });

    // Runs in the spreadsheet editor. Confirm the write before reporting success.
    function insertField(value) {
        const cell = Api.GetActiveSheet().GetActiveCell();
        if (!cell) return '';
        cell.SetValue(value);
        return cell.GetValue() === value ? cell.GetAddress() : '';
    }

    for (const button of buttons) {
        button.addEventListener('click', () => {
            if (pending) return;
            const value = `{{${button.dataset.field}}}`;
            pending = button.textContent;
            setEnabled(false);
            status.textContent = '正在插入…';
            waitForEditor();
            send('command', `(${insertField.toString()})(${JSON.stringify(value)});`);
        });
    }
})();
