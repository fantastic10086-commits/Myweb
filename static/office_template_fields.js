(() => {
    const status = document.getElementById('fieldStatus');
    const search = document.getElementById('fieldSearch');
    const list = document.getElementById('fieldList');
    const groups = [...document.querySelectorAll('details')];
    const buttons = [...document.querySelectorAll('[data-field]')];

    if (!window.Asc?.plugin) {
        status.textContent = '字段面板暂不可用。';
        return;
    }

    let inserting = false;
    Asc.plugin.init = () => {
        for (const button of buttons) button.disabled = false;
    };
    Asc.plugin.button = id => {
        if (id === -1) Asc.plugin.executeCommand('close', '');
    };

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

    for (const button of buttons) {
        button.addEventListener('click', () => {
            if (inserting) return;
            inserting = true;
            Asc.scope.placeholder = button.title;
            status.textContent = '正在插入…';
            Asc.plugin.callCommand(function () {
                var sheet = Api.GetActiveSheet();
                var cell = sheet && sheet.GetActiveCell();
                if (!cell || !cell.SetValue(Asc.scope.placeholder)) return '';
                return cell.GetAddress();
            }, false, true, address => {
                inserting = false;
                status.textContent = address
                    ? `${button.textContent} 已插入 ${address}`
                    : '无法插入，请选中可编辑的单元格并结束当前输入后重试。';
            });
        });
    }
})();
