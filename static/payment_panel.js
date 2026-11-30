// One controller for quick dialogs and the full payment page.
var paymentPanel = document.getElementById('paymentModal');
var paymentPage = paymentPanel.dataset.page === 'true';
var paymentRegistrationDirty = false, advanceSlipDirty = false, paymentSubmitting = false, paymentReadRequest = 0;
var advanceSlipLoadedPiId = null;
function preparePaymentEditSave() {
    if (paymentSubmitting) return false;
    if (paymentRegistrationDirty && !confirm('有尚未登记的回款信息，保存历史修改后将刷新页面，确定继续吗？')) return false;
    if (advanceSlipDirty && !confirm('有尚未提交的水单信息，保存历史修改后将刷新页面，确定继续吗？')) return false;
    return true;
}
function finishPaymentEditSave() {
    paymentRegistrationDirty = false;
    advanceSlipDirty = false;
}
function allowPaymentNavigation() {
    if (paymentSubmitting) return false;
    if (paymentRegistrationDirty && !confirm('有尚未登记的回款信息，确定离开吗？')) return false;
    if (advanceSlipDirty && !confirm('有尚未提交的水单信息，确定离开吗？')) return false;
    if (window.confirmDiscardPaymentEdit && !window.confirmDiscardPaymentEdit()) return false;
    paymentRegistrationDirty = false;
    advanceSlipDirty = false;
    return true;
}
function displayPaymentPanel(id) {
    var link = document.getElementById('paymentFullPageLink');
    if (link) link.href = '/pi/' + id + '/payments?return_to=' + encodeURIComponent(location.pathname + location.search);
    if (!paymentPage) bootstrap.Modal.getOrCreateInstance(paymentPanel).show();
}
document.getElementById('paymentForm').addEventListener('input', function() { paymentRegistrationDirty = true; });
document.getElementById('paymentForm').addEventListener('change', function() { paymentRegistrationDirty = true; });
paymentPanel.addEventListener('hide.bs.modal', function(event) {
    if (event.defaultPrevented) return;
    if (paymentSubmitting || (paymentRegistrationDirty && !confirm('有尚未登记的回款信息，确定关闭吗？')) ||
        (advanceSlipDirty && !confirm('有尚未提交的水单信息，确定关闭吗？'))) event.preventDefault();
});
paymentPanel.addEventListener('hidden.bs.modal', function() {
    paymentRegistrationDirty = false; advanceSlipDirty = false; advanceSlipLoadedPiId = null;
    ++paymentReadRequest; ++advanceSlipRequest;
});
window.addEventListener('beforeunload', function(event) {
    if ((paymentRegistrationDirty || advanceSlipDirty) && !paymentSubmitting) { event.preventDefault(); event.returnValue = ''; }
});
var fullPageLink = document.getElementById('paymentFullPageLink');
if (fullPageLink) fullPageLink.addEventListener('click', function(event) {
    if (!allowPaymentNavigation()) { event.preventDefault(); return; }
    try { sessionStorage.setItem('paymentListReturn', JSON.stringify({url:location.pathname + location.search, y:window.scrollY})); } catch (_) {}
});
var returnLink = document.getElementById('paymentReturnLink');
if (returnLink) returnLink.addEventListener('click', function(event) { if (!allowPaymentNavigation()) event.preventDefault(); });
var registrationLink = paymentPanel.querySelector('a[href="#paymentForm"]');
if (registrationLink) registrationLink.addEventListener('click', showPaymentDetails);
document.addEventListener('DOMContentLoaded', function() {
    if (paymentPage) {
        try { sessionStorage.removeItem('reopenPaymentPi'); } catch (_) {}
        viewPayments(Number(paymentPanel.dataset.piId));
    } else {
        try {
            var saved = JSON.parse(sessionStorage.getItem('paymentListReturn') || 'null');
            if (saved && saved.url === location.pathname + location.search) {
                sessionStorage.removeItem('paymentListReturn');
                requestAnimationFrame(function() { window.scrollTo(0, saved.y); });
            }
        } catch (_) {}
    }
});
var currentPITotal = 0;
var paymentAccounts = JSON.parse(document.getElementById('paymentAccountsData').textContent);
var paymentAttachmentPreviewUrl = '';
var advanceSlipRequest = 0;
var currentPaymentPiId = null;
var advanceSlipContent = document.getElementById('advanceSlipContent');
['input', 'change'].forEach(function(type) {
    advanceSlipContent.addEventListener(type, function() { advanceSlipDirty = true; });
});
advanceSlipContent.addEventListener('submit', function(event) {
    if (paymentSubmitting || (paymentRegistrationDirty && !confirm('有尚未登记的回款信息，提交水单后将离开当前页面，确定继续吗？'))) {
        event.preventDefault(); return;
    }
    if (window.confirmDiscardPaymentEdit && !window.confirmDiscardPaymentEdit()) { event.preventDefault(); return; }
    paymentSubmitting = true;
});
function showPaymentDetails() {
    ++advanceSlipRequest;
    document.getElementById('advanceSlipContent').classList.add('d-none');
    document.getElementById('paymentDetails').classList.remove('d-none');
    document.getElementById('backToPayment').classList.add('d-none');
}
async function openAdvanceSlip(id) {
    if (!id || paymentSubmitting) return;
    if (window.confirmDiscardPaymentEdit && !window.confirmDiscardPaymentEdit()) return;
    var revision = ++advanceSlipRequest;
    var content = document.getElementById('advanceSlipContent');
    content.classList.remove('d-none');
    document.getElementById('paymentDetails').classList.add('d-none');
    document.getElementById('backToPayment').classList.remove('d-none');
    if (advanceSlipLoadedPiId === id) return;
    content.innerHTML = '<div class="p-4">正在加载水单……</div>';
    try {
        var response = await fetch('/pi/' + id + '/advance-slip');
        if (!response.ok) throw new Error('无法读取水单，请关闭后重试。');
        var html = await response.text();
        if (revision === advanceSlipRequest) {
            content.innerHTML = html;
            advanceSlipLoadedPiId = id;
            if (paymentPage) content.querySelectorAll('form').forEach(function(form) {
                var field = document.createElement('input');
                field.type = 'hidden'; field.name = 'payment_return_to';
                field.value = location.pathname + location.search;
                form.appendChild(field);
            });
        }
    } catch (error) {
        if (revision === advanceSlipRequest) content.textContent = error.message;
    }
}
document.getElementById('paymentModal').addEventListener('paste', function(event) {
    var input = document.getElementById('advanceSlipFile');
    if (!input || document.getElementById('advanceSlipContent').classList.contains('d-none') || !event.clipboardData) return;
    event.stopPropagation();
    var items = event.clipboardData.items;
    for (var i = 0; i < items.length; i++) {
        if (items[i].type.indexOf('image/') === 0) {
            var file = items[i].getAsFile();
            if (!file) return;
            var transfer = new DataTransfer();
            transfer.items.add(file);
            input.files = transfer.files;
            advanceSlipDirty = true;
            event.preventDefault();
            return;
        }
    }
});
function setPct(pct) {
    document.getElementById('payAmount').value = (currentPITotal * pct / 100).toFixed(2);
    paymentRegistrationDirty = true;
    updateUsdEquiv();
}
function populatePaymentAccounts(currency, preferredAccountId) {
    var select = document.getElementById('payAccount');
    var help = document.getElementById('payAccountHelp');
    select.replaceChildren();
    var placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.textContent = '— 请选择并确认实际到账账户 —';
    select.appendChild(placeholder);
    var eligible = paymentAccounts.filter(function(account) {
        return account.currency === currency;
    });
    eligible.forEach(function(account) {
        var option = document.createElement('option');
        option.value = String(account.id);
        option.textContent = account.name + '（' + account.currency + '）';
        select.appendChild(option);
    });
    var preferred = preferredAccountId === null || preferredAccountId === undefined ? '' : String(preferredAccountId);
    if (preferred && eligible.some(function(account) { return String(account.id) === preferred; })) {
        select.value = preferred;
    } else if (eligible.length === 1) {
        select.value = String(eligible[0].id);
    }
    select.disabled = eligible.length === 0;
    help.textContent = eligible.length
        ? '仅显示 ' + currency + ' 账户；同币种账户可以切换，请确认实际到账账户。'
        : '尚未配置 ' + currency + ' 收款账户，请先在用户菜单“收款账户与币种”中添加。';
    help.className = eligible.length ? 'text-muted' : 'text-danger';
}
function preparePaymentSubmit(form) {
    if (paymentSubmitting) return false;
    if (advanceSlipDirty && !confirm('有尚未提交的水单信息，登记回款后将离开当前页面，确定继续吗？')) return false;
    if (window.confirmDiscardPaymentEdit && !window.confirmDiscardPaymentEdit()) return false;
    if (window.paymentLiveCheck && !window.paymentLiveCheck.valid()) return false;
    var select = document.getElementById('payAccount');
    if (!select.value) {
        alert('请选择并确认实际到账账户。');
        select.focus();
        return false;
    }
    var attachment = document.getElementById('payAttachment');
    if (!attachment.files || !attachment.files[0]) {
        alert('请上传回款凭证图片。');
        attachment.focus();
        return false;
    }
    var file = attachment.files[0];
    if (!['image/jpeg', 'image/png', 'image/webp', 'image/gif'].includes(file.type)) {
        alert('回款凭证必须是 JPG、PNG、WebP 或 GIF 图片。');
        attachment.focus();
        return false;
    }
    if (file.size > 12 * 1024 * 1024) {
        alert('回款凭证图片不能超过 12 MB。');
        attachment.focus();
        return false;
    }
    var button = form.querySelector('button[type=submit]');
    paymentSubmitting = true;
    button.disabled = true;
    button.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>正在登记……';
    return true;
}
function clearPaymentAttachment() {
    var input = document.getElementById('payAttachment');
    if (input) input.value = '';
    if (paymentAttachmentPreviewUrl) URL.revokeObjectURL(paymentAttachmentPreviewUrl);
    paymentAttachmentPreviewUrl = '';
    document.getElementById('payAttachmentPreview').removeAttribute('src');
    document.getElementById('payAttachmentPreviewWrap').classList.add('d-none');
}
function previewPaymentAttachment(input) {
    if (!input.files || !input.files[0]) { clearPaymentAttachment(); return; }
    var file = input.files[0];
    if (!['image/jpeg', 'image/png', 'image/webp', 'image/gif'].includes(file.type)) {
        clearPaymentAttachment();
        alert('回款凭证必须是 JPG、PNG、WebP 或 GIF 图片。');
        return;
    }
    if (file.size > 12 * 1024 * 1024) {
        clearPaymentAttachment();
        alert('回款凭证图片不能超过 12 MB。');
        return;
    }
    if (paymentAttachmentPreviewUrl) URL.revokeObjectURL(paymentAttachmentPreviewUrl);
    paymentAttachmentPreviewUrl = URL.createObjectURL(file);
    document.getElementById('payAttachmentPreview').src = paymentAttachmentPreviewUrl;
    document.getElementById('payAttachmentPreviewWrap').classList.remove('d-none');
}
function pastePaymentAttachment(event) {
    var modal = document.getElementById('paymentModal');
    if (!modal || (!paymentPage && !modal.classList.contains('show')) || document.getElementById('paymentDetails').classList.contains('d-none')) return;
    var items = event.clipboardData && event.clipboardData.items;
    if (!items) return;
    for (var i = 0; i < items.length; i++) {
        if (items[i].type.indexOf('image/') !== 0) continue;
        var blob = items[i].getAsFile();
        if (!blob) continue;
        event.preventDefault();
        var extensions = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif'};
        var extension = extensions[blob.type];
        if (!extension) {
            alert('回款凭证必须是 JPG、PNG、WebP 或 GIF 图片。');
            return;
        }
        if (blob.size > 12 * 1024 * 1024) {
            alert('回款凭证图片不能超过 12 MB。');
            return;
        }
        var transfer = new DataTransfer();
        transfer.items.add(new File([blob], 'payment-receipt-' + Date.now() + '.' + extension, {type: blob.type}));
        var input = document.getElementById('payAttachment');
        input.files = transfer.files;
        previewPaymentAttachment(input);
        paymentRegistrationDirty = true;
        return;
    }
}
document.addEventListener('paste', pastePaymentAttachment);
function confirmPayment(id) { return viewPayments(id); }
var receiptRateRequests = {};
async function updateUsdEquiv() {
    if (window.paymentLiveCheck) window.paymentLiveCheck.amount();
    var currency = document.getElementById('payCurrency').textContent;
    var day = document.getElementById('payReceivedOn').value;
    var output = document.getElementById('usdEquiv');
    if (currency === 'USD') return;
    if (!day) { output.textContent = '请选择实际到账日期'; return; }
    output.textContent = '获取中…';
    try {
        if (!receiptRateRequests[currency + ':' + day]) {
            receiptRateRequests[currency + ':' + day] = fetch('/api/exchange-rates/currency/' + encodeURIComponent(currency) + '?date=' + encodeURIComponent(day))
                .then(function(response) { return response.json().then(function(data) {
                    if (!response.ok) throw Error(data.error || '获取失败');
                    return data;
                }); }).catch(function(error) { delete receiptRateRequests[currency + ':' + day]; throw error; });
        }
        var rates = await receiptRateRequests[currency + ':' + day];
        if (document.getElementById('payReceivedOn').value !== day || document.getElementById('payCurrency').textContent !== currency) return;
        var rate = Number(rates.currency_usd_rate);
        if (!(rate > 0 && Number.isFinite(rate))) throw Error('参考汇率无效');
        var amount = parseFloat(document.getElementById('payAmount').value) || 0;
        output.textContent = '$' + (amount * rate).toFixed(2) + ' · 1 ' + currency + ' = ' + rate.toFixed(6) + ' USD · 参考日期 ' + rates.fx_reference_date;
    } catch (error) {
        if (document.getElementById('payReceivedOn').value === day && document.getElementById('payCurrency').textContent === currency)
            output.textContent = '参考汇率获取失败，请稍后重试';
    }
}

function viewPayments(id) {
    if (window.confirmDiscardPaymentEdit && !window.confirmDiscardPaymentEdit()) return;
    var request = ++paymentReadRequest;
    currentPaymentPiId = null;
    advanceSlipDirty = false;
    advanceSlipLoadedPiId = null;
    showPaymentDetails();
    displayPaymentPanel(id);
    document.getElementById('payHistory').textContent = '正在读取回款记录……';
    document.getElementById('paymentForm').hidden = true;
    document.querySelector('#paymentForm button[type=submit]').textContent = '登记回款';
    return fetch('/api/pi/' + id + '/payments', {cache: 'no-store'}).then(function(r){if (!r.ok) throw new Error('读取回款记录失败，请刷新后重试。'); return r.json();}).then(function(data){
        if (request !== paymentReadRequest) return;
        currentPaymentPiId = id;
        paymentRegistrationDirty = false;
        paymentSubmitting = false;
        document.getElementById('paymentForm').hidden = false;
        showPaymentDetails();
        var sym = window.systemCurrencySymbol(data.currency);
        var grandTotal = data.grand_total == null ? data.total_amount : data.grand_total;
        currentPITotal = grandTotal;
        document.getElementById('payModalTitle').textContent = '回款记录';
        document.getElementById('payPINumber').textContent = data.pi_number || '#' + id;
        document.getElementById('payPITotal').textContent = sym + grandTotal.toFixed(2) + '｜已收：' + sym + data.received.toFixed(2);
        document.getElementById('payCurrency').textContent = data.currency;
        document.getElementById('payOrderNo').value = '';
        document.getElementById('payNote').value = '';
        document.getElementById('payReceivedOn').value = '';
        document.getElementById('payFee').value = '0';
        clearPaymentAttachment();
        populatePaymentAccounts(data.currency, data.default_account_id);
        document.getElementById('payAmount').value = (grandTotal - data.received).toFixed(2);
        if (data.currency !== 'USD') {
            document.getElementById('usdEquivRow').style.display = '';
            updateUsdEquiv();
        } else {
            document.getElementById('usdEquivRow').style.display = 'none';
        }
        document.getElementById('paymentForm').action = '/pi/' + id + '/toggle-paid';
    if (window.paymentLiveCheck) window.paymentLiveCheck.reset(id);
        renderPaymentHistory(document.getElementById('payHistory'), data, id, sym);
        displayPaymentPanel(id);
    }).catch(function(error) {
        if (request !== paymentReadRequest) return;
        var history = document.getElementById('payHistory');
        history.textContent = error.message || '读取回款记录失败，请重试。';
        var retry = document.createElement('button');
        retry.type = 'button'; retry.className = 'btn btn-sm btn-outline-primary ms-2'; retry.textContent = '重试';
        retry.onclick = function() { viewPayments(id); }; history.append(retry);
    });
}

