(() => {
    const modal = document.getElementById('followModal');
    const form = modal.querySelector('form');
    const picker = document.getElementById('followPicker');
    const query = document.getElementById('followQuery');
    const customers = document.getElementById('followCustomer');
    const more = document.getElementById('followMore');
    const content = document.getElementById('followText');
    const save = form.querySelector('[type=submit]');
    let pending, timer;

    function cancelSearch() {
        clearTimeout(timer);
        pending?.abort();
        more.hidden = true;
    }

    async function search() {
        const request = pending = new AbortController();
        const offset = customers.options.length - 1;
        const params = new URLSearchParams({q: query.value, offset});
        more.hidden = true;
        try {
            const response = await fetch(customers.dataset.url + '?' + params, {signal: request.signal});
            if (!response.ok) throw new Error();
            const {items, has_more} = await response.json();
            if (request.signal.aborted) return;
            for (const c of items) {
                customers.add(new Option([c.name, c.country, c.contact_person].filter(Boolean).join(' · '), c.id));
            }
            customers.options[0].text = customers.length > 1 ? '请选择客户' : '没有匹配的客户';
            more.textContent = '加载更多';
            more.hidden = !has_more;
        } catch {
            if (request.signal.aborted) return;
            if (!offset) customers.options[0].text = '加载失败';
            more.textContent = '重新加载';
            more.hidden = false;
        }
    }

    function refresh(delay) {
        cancelSearch();
        customers.replaceChildren(new Option('正在加载…', ''));
        timer = setTimeout(search, delay);
    }

    modal.addEventListener('show.bs.modal', event => {
        form.reset();
        save.disabled = false;
        content.setCustomValidity('');
        const {id, label} = event.relatedTarget.dataset;
        document.getElementById('followTitle').textContent = id ? '已跟进' : '新增跟进';
        document.getElementById('followLabel').textContent = label || '';
        picker.hidden = Boolean(id);
        if (id) customers.replaceChildren(new Option(label, id));
        else refresh(0);
    });
    modal.addEventListener('shown.bs.modal', () => (picker.hidden ? content : query).focus());
    modal.addEventListener('hide.bs.modal', cancelSearch);
    query.addEventListener('input', () => refresh(250));
    query.addEventListener('keydown', event => {
        if (event.key === 'Enter') event.preventDefault();
    });
    more.addEventListener('click', search);
    content.addEventListener('input', () => content.setCustomValidity(content.value.trim() ? '' : '请填写跟进内容'));
    form.addEventListener('submit', () => { save.disabled = true; });
})();
