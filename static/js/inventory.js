(function () {
    var form = document.getElementById('invForm');
    if (!form) return;
    var list = document.getElementById('invList'), search = document.getElementById('invSearch');
    var save = document.getElementById('invSave'), cancel = document.getElementById('invCancel');
    var csrf = document.querySelector('meta[name="csrf-token"]').content;
    var items = [];
    var dialog = document.getElementById('invDialog'), move = document.getElementById('invMove');
    var fields = document.getElementById('invMoveFields'), history = document.getElementById('invHistory');
    var moving = {};
    // flatpickr is already loaded by admin_dashboard.html
    var picker = flatpickr(form.elements.expiry, {
        dateFormat: 'Y-m-d', altInput: true, altFormat: 'M j, Y', disableMobile: true,
        onReady: function (dates, text, fp) {
            fp.calendarContainer.classList.add('inv-cal');
            fp.altInput.placeholder = 'Select date';
            var clear = document.createElement('button');
            clear.type = 'button';
            clear.textContent = 'Clear date';
            clear.className = 'inv-cal-clear';
            clear.onclick = function () { fp.clear(); fp.close(); };
            fp.calendarContainer.appendChild(clear);
        }
    });

    function day(offset) {  // YYYY-MM-DD in Philippine time
        return new Date(Date.now() + offset * 864e5).toLocaleDateString('en-CA', { timeZone: 'Asia/Manila' });
    }
    function expiryState(i) {
        if (!i.expiry) return '';
        return i.expiry < day(0) ? 'Expired' : i.expiry <= day(30) ? 'Expiring soon' : '';
    }
    function badge() {
        var n = items.filter(function (i) { return i.quantity <= i.minimum || expiryState(i); }).length;
        var b = document.getElementById('adminInvBadge');
        if (b) { b.textContent = n; b.hidden = !n; }
    }
    function open(i, direction) {
        moving = { id: i.id, direction: direction };
        move.reset();
        fields.style.display = direction ? 'flex' : 'none';
        move.elements.amount.required = !!direction;
        history.textContent = '';
        document.getElementById('invDialogTitle').textContent =
            (direction === 'in' ? 'Stock in: ' : direction === 'out' ? 'Stock out: ' : 'History: ') + i.name;
        if (!direction) {
            (i.history || []).slice().reverse().forEach(function (h) {
                var li = el('li', '', 'inv-h ' + (h.type === 'in' ? 'in' : 'out'));
                var info = el('div', '', 'inv-h-info');
                var when = new Date(String(h.at).replace(' ', 'T') + '+08:00');
                info.append(el('strong', h.by), el('small', isNaN(when) ? h.at : when.toLocaleString('en-US', {
                    timeZone: 'Asia/Manila', month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit'
                })));
                if (h.note) info.append(el('span', h.note, 'inv-h-note'));
                var left = el('div', '', 'inv-h-left');
                left.append(el('small', 'Balance'), el('strong', h.balance + ' ' + i.unit));
                li.append(el('span', (h.type === 'in' ? '+' : '\u2212') + h.amount, 'inv-h-amount'), info, left);
                history.append(li);
            });
            if (!history.children.length) history.append(el('li', 'No stock changes yet.', 'inv-h-empty'));
        }
        dialog.showModal();
    }
    move.addEventListener('submit', function (e) {
        e.preventDefault();
        var data = new FormData(move), button = move.querySelector('[type=submit]');
        data.append('id', moving.id);
        data.append('direction', moving.direction);
        button.disabled = true;
        call('/admin/inventory/move', data)
            .then(function () { dialog.close(); return load(); })
            .catch(function (error) { dialog.close(); fail(error); })
            .then(function () { button.disabled = false; });
    });
    document.getElementById('invClose').onclick = function () { dialog.close(); };

    function call(url, body) {
        return fetch(url, body ? { method: 'POST', headers: { 'X-CSRFToken': csrf }, body: body } : {})
            .then(function (r) { return r.json(); })
            .then(function (d) { if (!d.success) throw new Error(d.message); return d; });
    }
    function fail(e) { showToast(e.message || 'Something went wrong', 'error'); }
    function el(tag, text, cls) {
        var n = document.createElement(tag);
        n.textContent = text || '';
        if (cls) n.className = cls;
        return n;
    }
    function reset() {
        form.reset();
        picker.clear();
        form.elements.id.value = '';
        form.elements.quantity.readOnly = false;
        save.textContent = 'Add item';
        cancel.hidden = true;
    }
    function render() {
        var q = search.value.trim().toLowerCase();
        list.textContent = '';
        items.filter(function (i) { return (i.name + ' ' + i.category).toLowerCase().indexOf(q) > -1; })
            .forEach(function (i, index) {
                var tr = el('tr'), row = el('div', '', 'inv-row-actions');
                var edit = el('button', 'Edit', 'btn-action filter-btn');
                var del = el('button', 'Delete', 'btn-action filter-btn');
                edit.type = del.type = 'button';
                edit.onclick = function () {
                    var category = form.elements.category;
                    // keep a category saved before the dropdown existed
                    if (i.category && !Array.prototype.some.call(category.options, function (o) { return o.value === i.category; })) {
                        category.add(new Option(i.category));
                    }
                    ['id', 'name', 'category', 'quantity', 'unit', 'minimum', 'expiry'].forEach(function (k) {
                        form.elements[k].value = i[k] == null ? '' : i[k];
                    });
                    picker.setDate(i.expiry || null);
                    form.elements.quantity.readOnly = true;
                    save.textContent = 'Save changes';
                    cancel.hidden = false;
                    form.scrollIntoView({ behavior: 'smooth' });
                };
                del.onclick = function () {
                    if (!confirm('Delete ' + i.name + '?')) return;
                    var data = new FormData();
                    data.append('id', i.id);
                    call('/admin/inventory/delete', data).then(function () { reset(); load(); }).catch(fail);
                };
                [['Stock in', 'in'], ['Stock out', 'out'], ['History', '']].forEach(function (a) {
                    var b = el('button', a[0], 'btn-action filter-btn');
                    b.type = 'button';
                    b.onclick = function () { open(i, a[1]); };
                    row.append(b);
                });
                row.append(edit, del);
                function cell(label, child) {
                    var td = el('td');
                    if (label) td.dataset.label = label;
                    td.append(child);
                    tr.append(td);
                }
                var low = i.quantity <= i.minimum;
                var qty = el('span');
                qty.append(el('span', String(i.quantity), 'inv-num'), ' ' + i.unit);
                cell('', el('span', index + 1 + '.'));
                tr.lastChild.className = 'inv-no';
                cell('', el('strong', i.name));
                cell('Category', i.category || '-');
                cell('Quantity', qty);
                cell('Minimum', String(i.minimum));
                var exp = expiryState(i);
                cell('Expiry', i.expiry || '-');
                if (exp) tr.lastChild.append(' ', el('span', exp, exp === 'Expired' ? 'inv-badge low' : 'inv-badge warn'));
                cell('Status', el('span', i.quantity === 0 ? 'Out of stock' : low ? 'Low stock' : 'In stock', low ? 'inv-badge low' : 'inv-badge'));
                cell('', row);
                list.append(tr);
            });
        if (!list.children.length) {
            var empty = el('tr'), td = el('td', 'No items to show.');
            td.colSpan = 8;
            empty.append(td);
            list.append(empty);
        }
    }
    function load() {
        return call('/admin/inventory').then(function (d) { items = d.items; badge(); render(); }).catch(fail);
    }
    form.addEventListener('submit', function (e) {
        e.preventDefault();
        save.disabled = true;
        call('/admin/inventory/save', new FormData(form))
            .then(function () { reset(); return load(); })
            .catch(fail)
            .then(function () { save.disabled = false; });
    });
    cancel.onclick = reset;
    search.oninput = render;
    document.getElementById('nav-inventory').addEventListener('click', load);
    function background() {  // badge only; must not keep an idle session alive
        if (document.hidden) return;
        fetch('/admin/inventory', { headers: { 'X-Background': '1' } })
            .then(function (r) { return r.json(); })
            .then(function (d) { if (d.success) { items = d.items; badge(); render(); } })
            .catch(function () {});
    }
    background();
    setInterval(background, 120000);
})();