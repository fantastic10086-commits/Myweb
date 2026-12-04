/* Move real rows, keeping their inputs and selected files intact. */
window.PIRowDrag = function (body, changed) {
    var drag = null;

    function finish(commit) {
        if (!drag) return;
        var current = drag;
        drag = null;
        if (!current.placeholder) return;
        if (body.hasPointerCapture(current.pointer)) body.releasePointerCapture(current.pointer);
        cancelAnimationFrame(current.frame);
        if (commit) current.placeholder.before(current.row);
        current.row.style.removeProperty('display');
        current.placeholder.remove();
        if (commit) {
            current.handle.focus({preventScroll: true});
            changed();
        }
    }

    function place() {
        var next = Array.from(body.rows).find(function (candidate) {
            if (candidate === drag.row || candidate === drag.placeholder) return false;
            var bounds = candidate.getBoundingClientRect();
            return drag.y < bounds.top + bounds.height / 2;
        }) || null;
        if (next !== drag.placeholder.nextElementSibling) body.insertBefore(drag.placeholder, next);
    }

    function scroll() {
        var previousY = window.scrollY;
        if (drag.y < 90) window.scrollBy({top: -12, behavior: 'instant'});
        else if (drag.y > window.innerHeight - 90) window.scrollBy({top: 12, behavior: 'instant'});
        if (window.scrollY !== previousY) place();
        drag.frame = requestAnimationFrame(scroll);
    }

    body.addEventListener('pointerdown', function (event) {
        var handle = event.target.closest('.sel-drag');
        if (drag || !handle || handle.disabled || event.button !== 0 || !event.isPrimary) return;
        drag = {row: handle.closest('tr'), handle: handle, pointer: event.pointerId, startY: event.clientY};
    });
    document.addEventListener('pointermove', function (event) {
        if (!drag || event.pointerId !== drag.pointer) return;
        drag.y = event.clientY;
        if (!drag.placeholder) {
            if (Math.abs(drag.y - drag.startY) < 5) return;
            body.setPointerCapture(event.pointerId);
            drag.placeholder = document.createElement('tr');
            drag.placeholder.className = 'pi-reorder-placeholder';
            drag.placeholder.setAttribute('aria-hidden', 'true');
            var placeholderCell = drag.placeholder.insertCell();
            placeholderCell.colSpan = drag.row.cells.length;
            placeholderCell.style.height = drag.row.getBoundingClientRect().height + 'px';
            drag.row.before(drag.placeholder);
            drag.row.style.display = 'none';
            drag.frame = requestAnimationFrame(scroll);
        }
        event.preventDefault();
        place();
    }, {passive: false});
    document.addEventListener('pointerup', function (event) {
        if (drag && event.pointerId === drag.pointer) finish(true);
    });
    document.addEventListener('pointercancel', function (event) {
        if (drag && event.pointerId === drag.pointer) finish(false);
    });
    window.addEventListener('blur', function () { finish(false); });
    document.addEventListener('keydown', function (event) {
        if (!drag || event.key !== 'Escape') return;
        event.preventDefault();
        var handle = drag.handle;
        finish(false);
        handle.focus({preventScroll: true});
    });
    body.addEventListener('keydown', function (event) {
        var handle = event.target.closest('.sel-drag');
        if (drag || !handle || !['ArrowUp', 'ArrowDown'].includes(event.key)) return;
        event.preventDefault();
        var current = handle.closest('tr');
        var movingUp = event.key === 'ArrowUp';
        var neighbor = movingUp ? current.previousElementSibling : current.nextElementSibling;
        if (!neighbor) return;
        if (movingUp) neighbor.before(current); else neighbor.after(current);
        handle.focus();
        changed();
    });
};
