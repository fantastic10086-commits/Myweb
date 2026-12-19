(() => {
    const modal = document.getElementById('followModal');
    const form = modal.querySelector('form');
    const picker = document.getElementById('followPicker');
    const query = document.getElementById('followQuery');
    const customer = document.getElementById('followCustomer');
    const popup = document.getElementById('followPopup');
    const results = document.getElementById('followResults');
    const status = document.getElementById('followStatus');
    const more = document.getElementById('followMore');
    const content = document.getElementById('followText');
    const save = form.querySelector('[type=submit]');
    let pending, timer, active;

    function highlight(option) {
        active?.classList.remove('active');
        active?.setAttribute('aria-selected', 'false');
        active = option;
        if (!option) {
            query.removeAttribute('aria-activedescendant');
            return;
        }
        option.classList.add('active');
        option.setAttribute('aria-selected', 'true');
        query.setAttribute('aria-activedescendant', option.id);
        option.scrollIntoView({block: 'nearest'});
    }

    function closeResults() {
        clearTimeout(timer);
        pending?.abort();
        highlight(null);
        popup.hidden = true;
        query.setAttribute('aria-expanded', 'false');
    }

    function selectCustomer(option) {
        customer.value = option.dataset.id;
        query.value = option.textContent;
        query.setCustomValidity('');
        closeResults();
        query.focus();
    }

    async function search() {
        const request = pending = new AbortController();
        const offset = results.childElementCount;
        const params = new URLSearchParams({q: query.value, offset});
        more.hidden = true;
        status.textContent = '正在加载…';
        try {
            const response = await fetch(query.dataset.url + '?' + params, {signal: request.signal});
            if (!response.ok) throw new Error();
            const {items, has_more} = await response.json();
            if (request.signal.aborted) return;
            for (const c of items) {
                const option = document.createElement('div');
                option.id = 'followOption-' + c.id;
                option.dataset.id = c.id;
                option.className = 'list-group-item list-group-item-action text-break';
                option.style.cursor = 'pointer';
                option.setAttribute('role', 'option');
                option.textContent = [c.name, c.country, c.contact_person].filter(Boolean).join(' · ');
                option.addEventListener('mousedown', event => event.preventDefault());
                option.addEventListener('click', () => selectCustomer(option));
                results.append(option);
            }
            status.textContent = results.childElementCount ? '' : '没有匹配的客户';
            more.textContent = '加载更多';
            more.hidden = !has_more;
            if (offset && items.length) highlight(results.children[offset]);
        } catch {
            if (request.signal.aborted) return;
            status.textContent = '加载失败';
            more.textContent = '重新加载';
            more.hidden = false;
        }
    }

    function refresh(delay) {
        closeResults();
        results.replaceChildren();
        status.textContent = '正在加载…';
        more.hidden = true;
        popup.hidden = false;
        query.setAttribute('aria-expanded', 'true');
        timer = setTimeout(search, delay);
    }

    modal.addEventListener('show.bs.modal', event => {
        form.reset();
        save.disabled = false;
        content.setCustomValidity('');
        const {id, label} = event.relatedTarget.dataset;
        document.getElementById('followTitle').textContent = id ? '已跟进' : '新增跟进';
        document.getElementById('followLabel').textContent = label || '';
        picker.hidden = query.disabled = Boolean(id);
        customer.value = id || '';
        query.setCustomValidity('');
    });
    modal.addEventListener('shown.bs.modal', () => (picker.hidden ? content : query).focus());
    modal.addEventListener('hide.bs.modal', closeResults);
    modal.addEventListener('pointerdown', event => {
        if (!picker.contains(event.target)) closeResults();
    });
    picker.addEventListener('focusout', event => {
        if (event.relatedTarget && !picker.contains(event.relatedTarget)) closeResults();
    });
    query.addEventListener('click', () => {
        if (customer.value) query.select();
        else if (popup.hidden) refresh(0);
    });
    query.addEventListener('input', () => {
        customer.value = '';
        query.setCustomValidity('请从搜索结果中选择客户');
        refresh(200);
    });
    query.addEventListener('keydown', event => {
        if (event.isComposing) return;
        if (event.key === 'Escape' && !popup.hidden) {
            event.preventDefault();
            event.stopPropagation();
            closeResults();
        } else if (event.key === 'Enter') {
            event.preventDefault();
            if (!popup.hidden && results.firstElementChild) selectCustomer(active || results.firstElementChild);
            else if (!customer.value && popup.hidden) refresh(0);
        } else if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
            event.preventDefault();
            if (popup.hidden) return refresh(0);
            const down = event.key === 'ArrowDown';
            const next = down ? active?.nextElementSibling : active?.previousElementSibling;
            highlight(next || active || (down ? results.firstElementChild : results.lastElementChild));
        }
    });
    more.addEventListener('click', () => {
        query.focus();
        search();
    });
    content.addEventListener('input', () => content.setCustomValidity(content.value.trim() ? '' : '请填写跟进内容'));
    form.addEventListener('submit', () => { save.disabled = true; });
})();
