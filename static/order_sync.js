// Only order IDs cross tabs. Each view reads its own authenticated, filtered HTML.
(() => {
    const config = document.currentScript.dataset;
    const results = document.getElementById('orderResults');
    let channel, revision = 0, pending = false;
    try { channel = new BroadcastChannel('orders-' + config.user); } catch (_) {}

    async function read(url) {
        const response = await fetch(url, {cache:'no-store', redirect:'error',
            headers:{'X-Order-Refresh':'1'}});
        if (!response.ok) throw Error('读取失败');
        const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        if (doc.querySelector('script[data-order-sync]')?.dataset.user !== config.user)
            throw Error('登录状态已改变');
        return doc;
    }

    async function refresh() {
        if (!results) return;
        const current = ++revision;
        pending = document.hidden;
        if (pending) return;
        try {
            const doc = await read(location.href);
            if (revision !== current) return;
            const next = doc.getElementById('orderResults');
            if (!next) throw Error('列表不可用');
            const left = results.querySelector('.table-responsive')?.scrollLeft || 0;
            results.replaceChildren(...next.childNodes);
            const table = results.querySelector('.table-responsive');
            if (table) table.scrollLeft = left;
            for (const el of document.querySelectorAll('[data-order-summary]')) {
                const fresh = doc.getElementById(el.id);
                if (fresh) el.replaceChildren(...fresh.childNodes);
            }
            results.dispatchEvent(new Event('ordersupdated'));
            document.getElementById('orderRefreshWarning')?.remove();
        } catch (_) {
            if (current !== revision || document.getElementById('orderRefreshWarning')) return;
            const retry = document.createElement('button');
            retry.id = 'orderRefreshWarning';
            retry.className = 'btn btn-warning mb-2';
            retry.textContent = '列表更新失败，点击重试';
            retry.onclick = refresh;
            results.before(retry);
        }
    }

    function changed(id) {
        channel?.postMessage(Number(id));
        refresh();
    }
    window.orderSync = {read, changed};
    if (config.saved) channel?.postMessage(Number(config.saved));
    if (!results) return;
    if (channel) channel.onmessage = refresh;
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden && (pending || !channel)) refresh();
    });
    window.addEventListener('pageshow', e => { if (e.persisted) refresh(); });

    const params = new URLSearchParams(location.search);
    params.sort();
    if (params.get('page') === '1') params.delete('page');
    if (!params.get('stage')) params.delete('stage');
    const key = 'order-scroll-' + config.user + location.pathname + '?' + params;
    window.addEventListener('pagehide', () => {
        try { sessionStorage.setItem(key, String(scrollY)); } catch (_) {}
    });
    window.addEventListener('load', () => {
        try {
            const y = sessionStorage.getItem(key);
            sessionStorage.removeItem(key);
            if (y && document.referrer && new URL(document.referrer).searchParams.has('return_to')
                    && (location.search || location.hash))
                requestAnimationFrame(() => scrollTo(0, Number(y)));
        } catch (_) {}
    });
})();
