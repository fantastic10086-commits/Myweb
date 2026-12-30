const fs = require('fs'), vm = require('vm'), assert = require('assert');
class Node {
    constructor(tag) { this.tag = tag; this.children = []; this.value = ''; this.disabled = false; this.textContent = ''; this.style = {}; this.dataset = {}; this.listeners = {}; this.attributes = {}; }
    append(...nodes) { nodes.forEach(node => { node.parentElement = this; this.children.push(node); }); }
    after(node) { this.next = node; node.parentElement = this.parentElement; }
    remove() { this.removed = true; }
    focus() { this.focused = true; }
    setAttribute(name, value) { this.attributes[name] = value; }
    removeAttribute(name) { delete this.attributes[name]; delete this[name]; }
    addEventListener(event, fn) { (this.listeners[event] ||= []).push(fn); }
    removeEventListener(event, fn) { this.listeners[event] = (this.listeners[event] || []).filter(item => item !== fn); }
    emit(event, data) { (this.listeners[event] || []).slice().forEach(fn => fn(data)); }
    closest(selector) { return this.id === selector.slice(1) ? this : this.parentElement ? this.parentElement.closest(selector) : null; }
    querySelectorAll(selector) { const tags = selector.split(',').map(x => x.trim()); return descendants(this).filter(n => tags.includes(n.tag)); }
    reportValidity() { return this.querySelectorAll('input, textarea, select').every(n => !n.required || n.type === 'file' || String(n.value).trim()); }
    set innerHTML(_) { throw Error('Use safe text nodes'); }
}
function descendants(node) { return [node, ...node.children.flatMap(descendants)]; }
class FormData {
    constructor() { this.entries = new Map(); }
    append(key, value, filename) { this.entries.set(key, filename ? {file: value, filename} : String(value)); }
    get(key) { return this.entries.get(key); }
    has(key) { return this.entries.has(key); }
}
const callbacks = {}, stored = {}, calls = [], alerts = [], confirms = [], revoked = [];
let reloads = 0, confirmResult = true, urlId = 0;
const modal = new Node('div'); modal.id = 'paymentModal';
const context = {
    console, FormData,
    URL: {createObjectURL: () => 'blob:receipt-' + ++urlId, revokeObjectURL: url => revoked.push(url)},
    document: {createElement: tag => new Node(tag), querySelector: () => ({content: 'csrf-test'}), getElementById: id => id === 'paymentModal' ? modal : null, addEventListener: (event, fn) => callbacks[event] = fn},
    sessionStorage: {setItem: (key, value) => stored[key] = value, getItem: key => stored[key], removeItem: key => delete stored[key]},
    location: {reload: () => reloads++}, alert: message => alerts.push(message), confirm: message => { confirms.push(message); return confirmResult; },
    addEventListener: (event, fn) => callbacks[event] = fn
};
context.window = context; vm.createContext(context); vm.runInContext(fs.readFileSync('static/payment_edit.js', 'utf8'), context);
const event = () => ({prevented: false, stopped: false, preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; }});
function setup(overrides = {}) {
    const row = new Node('div'); modal.append(row);
    const payment = {id: 5, amount: 100, fee: 2, order_no: 'REF-5', note: '原备注', receiving_account_id: 1, receiving_account_name: '原账户', receiving_account_currency: 'RMB', has_attachment: true, received_on: '2026-11-01', revision: 'original-revision', ...overrides};
    context.openPaymentEdit(row, payment, 9, true, [{id: 1, name: '原账户', currency: 'RMB'}, {id: 2, name: '备用账户', currency: 'RMB'}]);
    const nodes = descendants(row.next), form = nodes.find(n => n.tag === 'form');
    return {row, nodes, form, editor: row.next, field: name => nodes.find(n => n.name === name), button: text => nodes.find(n => n.tag === 'button' && n.textContent === text)};
}
(async () => {
    let ui = setup();
    assert(ui.field('amount').required); assert(ui.field('reason').required); assert(ui.field('received_on').required);
    assert.equal(ui.field('note').value, '原备注'); assert.equal(ui.field('receiving_account_id').children.length, 2);
    assert.equal(new Set(ui.nodes.filter(n => n.id).map(n => n.id)).size, ui.nodes.filter(n => n.id).length, 'field IDs are unique');
    context.fetch = async (url, options) => { calls.push([url, options]); return {ok: false, json: async () => ({error: '记录已变更，请刷新'})}; };
    await ui.form.onsubmit(event()); assert.equal(calls.length, 0); assert(ui.field('reason').focused);
    ui.field('reason').value = '凭证核对后更正'; ui.field('amount').value = '60'; ui.field('fee').value = '1.50';
    ui.field('order_no').value = 'NEW-REF'; ui.field('receiving_account_id').value = '2'; ui.field('note').value = '';
    const pasted = {name: 'clipboard.png', type: 'image/png', size: 1234};
    const paste = event(); paste.clipboardData = {items: [{type: 'image/png', getAsFile: () => pasted}]};
    ui.editor.emit('paste', paste); assert(paste.prevented && paste.stopped, 'clipboard image cannot reach new-payment handler');
    assert(ui.nodes.some(n => n.textContent === '待替换凭证：clipboard.png'));
    const preview = ui.nodes.find(n => n.className === 'payment-receipt'); preview.onclick();
    assert.equal(preview.attributes['aria-expanded'], 'true'); assert.equal(preview.children[0].style.objectFit, 'contain');
    await ui.form.onsubmit(event());
    assert.equal(calls.length, 1); assert.equal(reloads, 0); assert(ui.nodes.some(n => n.textContent === '记录已变更，请刷新'));
    const payload = calls[0][1].body;
    for (const [key, value] of Object.entries({reason: '凭证核对后更正', revision: 'original-revision', amount: '60', fee: '1.50', order_no: 'NEW-REF', receiving_account_id: '2', note: '', received_on: '2026-11-01'})) assert.equal(payload.get(key), value, key);
    assert.equal(payload.get('attachment').file, pasted); assert(!payload.has('created_at'));
    assert.equal(calls[0][1].headers['X-CSRFToken'], 'csrf-test'); assert(!calls[0][1].headers['Content-Type'], 'browser must set multipart boundary');
    assert.equal(ui.field('note').disabled, false); assert(context.hasPendingPaymentEdit());

    confirmResult = false;
    const otherRow = new Node('div'); modal.append(otherRow);
    context.openPaymentEdit(otherRow, {id: 6}, 9, false, []); assert(!otherRow.next, 'switch retains dirty original');
    ui.button('取消').onclick(); assert(!ui.editor.removed);
    const hide = event(); modal.emit('hide.bs.modal', hide); assert(hide.prevented);
    const unload = event(); callbacks.beforeunload(unload); assert(unload.prevented); assert.equal(unload.returnValue, '');
    confirmResult = true;
    assert(context.confirmDiscardPaymentEdit()); assert(ui.editor.removed); assert(revoked.includes('blob:receipt-1'));
    assert(!context.hasPendingPaymentEdit());

    ui = setup({received_on: '', receiving_account_id: null, receiving_account_name: ''});
    assert.equal(ui.field('received_on').value, '', 'do not invent actual date for legacy receipts'); assert(!ui.field('received_on').required);
    ui.field('reason').value = '仅更正备注'; ui.field('note').value = '新备注';
    context.fetch = async (url, options) => { calls.push([url, options]); return {ok: false, status: 413, json: async () => { throw Error('HTML'); }}; };
    await ui.form.onsubmit(event());
    assert(!calls.at(-1)[1].body.has('received_on')); assert(!calls.at(-1)[1].body.has('receiving_account_id')); assert(!calls.at(-1)[1].body.has('attachment'));
    assert(ui.nodes.some(n => n.textContent.includes('凭证图片过大'))); assert.equal(ui.field('note').value, '新备注');
    const badPaste = event(); badPaste.clipboardData = {items: [{type: 'image/png', getAsFile: () => ({name: 'huge.png', type: 'image/png', size: 12 * 1024 * 1024 + 1})}]};
    ui.editor.emit('paste', badPaste); assert(ui.nodes.some(n => n.textContent === '凭证图片不能超过 12 MB。'));
    ui.editor.emit('paste', paste); ui.button('取消替换').onclick();
    assert(ui.nodes.some(n => n.textContent === '当前凭证'));

    let complete;
    context.fetch = async () => new Promise(resolve => complete = resolve);
    const saving = ui.form.onsubmit(event());
    assert(ui.field('note').disabled); assert.equal(context.confirmDiscardPaymentEdit(), false);
    const busyHide = event(); modal.emit('hide.bs.modal', busyHide); assert(busyHide.prevented);
    complete({ok: true, json: async () => ({shipping_payment_shortfall: true, message: '已发货但回款未付清'})});
    await saving; assert.equal(reloads, 1); assert.equal(alerts.length, 1); assert.equal(stored.reopenPaymentPi, '9');
    assert(!context.hasPendingPaymentEdit());

    delete stored.reopenPaymentPi; modal.dataset.page = 'true'; ui = setup();
    ui.field('reason').value = '完整页修改';
    let draftClears = 0, editRequests = 0;
    context.preparePaymentEditSave = () => false;
    context.finishPaymentEditSave = () => draftClears++;
    context.fetch = async () => { editRequests++; return {ok: true, json: async () => ({})}; };
    await ui.form.onsubmit(event());
    assert.equal(editRequests, 0, 'declining loss of another draft must cancel before writing');
    assert.equal(draftClears, 0); assert.equal(ui.field('reason').value, '完整页修改');
    context.preparePaymentEditSave = () => true;
    context.fetch = async () => ({ok: false, json: async () => ({error: '重试'})});
    await ui.form.onsubmit(event()); assert.equal(draftClears, 0, 'failed save keeps other drafts protected');
    context.fetch = async () => ({ok: true, json: async () => ({})});
    await ui.form.onsubmit(event()); assert.equal(reloads, 2); assert(!stored.reopenPaymentPi, 'full page reload should not reopen modal elsewhere');
    assert.equal(draftClears, 1, 'successful save clears confirmed navigation guard');
    const body = new Node('div');
    context.appendPaymentEdits(body, {edits: [{actor: 'Alice', time: '2026-11-16', changes: [{label: '备注', before: '<img src=x>', after: '新的备注'}, {label: '手续费', before: 0, after: 1}], reason: '<img src=x onerror=alert(1)>', before_attachment_url: '/payments/5/edits/2/attachment?version=before', after_attachment_url: '/payments/5/edits/2/attachment?version=after'}]});
    assert(descendants(body).some(n => n.textContent.includes('手续费：0 → 1'))); assert(descendants(body).some(n => n.textContent.includes('<img src=x')));
    assert.equal(descendants(body).filter(n => n.tag === 'a').length, 2);
    const legacyBody = new Node('div'); context.appendPaymentEdits(legacyBody, {edits: [{actor: 'Alice', time: '2026-11-16', before_amount: 100, after_amount: 60, before_date: '', after_date: '2026-11-01', reason: '历史兼容'}]});
    assert(descendants(legacyBody).some(n => n.textContent === '实际到账日期：未填写 → 2026-11-01'));
    console.log('PASS: complete multipart edits, receipt paste/preview/size checks, legacy preservation, stale/upload errors, dirty and saving guards, audit changes, and modal/full-page reload');
})().catch(error => { console.error(error); process.exitCode = 1; });

vm.runInContext(fs.readFileSync('static/payment_history.js', 'utf8'), context);
const historyNode = new Node('div');
historyNode.replaceChildren = () => { historyNode.children = []; };
context.renderPaymentHistory(historyNode, {payments: [
    {id: 1, amount: 100, can_modify: false}, {id: 2, amount: 50, can_modify: true}
]}, 9, '$');
const cards = historyNode.children.filter(n => n.tag === 'article');
assert(descendants(cards[0]).some(n => n.textContent.includes('转交前回款')));
assert.equal(descendants(cards[0]).filter(n => n.tag === 'button').length, 0);
assert.deepEqual(descendants(cards[1]).filter(n => n.tag === 'button').map(n => n.textContent), ['编辑', '移入回收站']);
