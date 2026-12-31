(function () {
    // Printed at the top of every document. Fill in the address and phone.
    var CLINIC = { name: 'Capizonda Dental Clinic', address: '', contact: '' };

    var form = document.getElementById('docForm');
    if (!form) return;
    var csrf = document.querySelector('meta[name="csrf-token"]').content;
    var list = document.getElementById('docList'), search = document.getElementById('docSearch');
    var meds = document.getElementById('docMeds'), options = document.getElementById('docPatients');
    var save = document.getElementById('docSave');
    var type = 'certificate', docs = [], found = [], timer;

    // Same calendar design as Inventory (the .inv-cal styles in _inventory.html).
    function calendar(input, clearable) {
        return flatpickr(input, {
            dateFormat: 'Y-m-d', altInput: true, altFormat: 'M j, Y', disableMobile: true,
            onReady: function (dates, text, fp) {
                fp.calendarContainer.classList.add('inv-cal');
                fp.altInput.placeholder = 'Select date';
                if (!clearable) return;
                var clear = el('button', 'Clear date', 'inv-cal-clear');
                clear.type = 'button';
                clear.onclick = function () { fp.clear(); fp.close(); };
                fp.calendarContainer.appendChild(clear);
            }
        });
    }
    var issued = calendar(form.elements.date, false), visit = calendar(form.elements.visit_date, true);

    // Dentists from Settings, plus any listed in the Book Appointment form.
    var booking = document.getElementById('admDentistName'), saved = [];
    function fillDentists() {
        var select = form.elements.dentist, current = select.value, names = [], seen = {};
        var others = booking ? Array.from(booking.options).map(function (o) { return o.value; }) : [];
        saved.concat(others).forEach(function (name) {
            var key = name.toLowerCase().replace(/^dr\.?\s*/, '').replace(/\s+/g, ' ').trim();
            if (key && !seen[key]) { seen[key] = true; names.push(name); }
        });
        select.textContent = '';
        names.forEach(function (name) { select.append(el('option', name)); });
        if (names.indexOf(current) > -1) select.value = current;
        else fillNumbers();
    }
    if (booking) new MutationObserver(fillDentists).observe(booking, { childList: true, subtree: true });

    function el(tag, text, cls) {
        var n = document.createElement(tag);
        if (text) n.textContent = text;
        if (cls) n.className = cls;
        return n;
    }
    function fail(e) { showToast(e.message || 'Something went wrong', 'error'); }
    function call(url, body) {
        return fetch(url, body ? { method: 'POST', headers: { 'X-CSRFToken': csrf }, body: body } : {})
            .then(function (r) { return r.json(); })
            .then(function (d) { if (!d.success) throw new Error(d.message); return d; });
    }
    function today() { return new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Manila' }); }
    function pretty(date) {
        var d = new Date(date + 'T00:00:00');
        return isNaN(d) ? date : d.toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric' });
    }
    function ageFrom(birthday) {
        var b = new Date(birthday), now = new Date(today() + 'T00:00:00');
        if (!birthday || isNaN(b)) return '';
        var age = now.getFullYear() - b.getFullYear();
        if (now.getMonth() < b.getMonth() || (now.getMonth() === b.getMonth() && now.getDate() < b.getDate())) age--;
        return age >= 0 && age < 130 ? age : '';
    }

    // License and PTR numbers are remembered per dentist on this computer.
    function remembered() {
        try { return JSON.parse(localStorage.getItem('docDentists')) || {}; } catch (e) { return {}; }
    }
    function fillNumbers() {
        var saved = remembered()[form.elements.dentist.value] || {};
        form.elements.license.value = saved.license || '';
        form.elements.ptr.value = saved.ptr || '';
    }
    form.elements.dentist.onchange = fillNumbers;

    function addMedicine() {
        var row = el('div', '', 'doc-med');
        [['name', 'Medicine and strength', 100], ['quantity', 'Quantity', 30], ['instructions', 'Instructions (how and when to take)', 200]].forEach(function (f) {
            var input = el('input');
            input.dataset.field = f[0];
            input.placeholder = f[1];
            input.setAttribute('aria-label', f[1]);
            input.maxLength = f[2];
            row.append(input);
        });
        var remove = el('button', 'Remove', 'doc-danger');
        remove.type = 'button';
        remove.onclick = function () { row.remove(); if (!meds.children.length) addMedicine(); };
        row.append(remove);
        meds.append(row);
    }
    document.getElementById('docAddMed').onclick = function () { if (meds.children.length < 10) addMedicine(); };

    document.querySelectorAll('#section-certificates .doc-tabs button').forEach(function (tab) {
        tab.onclick = function () {
            type = tab.dataset.type;
            document.querySelectorAll('#section-certificates .doc-tabs button').forEach(function (b) { b.classList.toggle('on', b === tab); });
            form.querySelectorAll('[data-for]').forEach(function (n) { n.hidden = n.dataset.for !== type; });
        };
    });

    form.elements.patient.addEventListener('input', function () {
        var typed = this.value.trim();
        var match = found.find(function (p) { return p.name === typed; });
        form.elements.patient_id.value = match ? match.patient_id : '';
        if (match) { form.elements.age.value = ageFrom(match.birthday); return; }
        clearTimeout(timer);
        if (!typed) return;
        timer = setTimeout(function () {
            fetch('/search_patients', {
                method: 'POST', headers: { 'X-CSRFToken': csrf, 'Content-Type': 'application/json' },
                body: JSON.stringify({ q: typed })
            }).then(function (r) { return r.json(); }).then(function (rows) {
                found = rows;
                options.textContent = '';
                rows.forEach(function (p) {
                    var o = el('option');
                    o.value = p.name;
                    if (p.birthday) o.label = 'Born ' + p.birthday;
                    options.append(o);
                });
            }).catch(function () {});
        }, 300);
    });

    function print(doc) {
        var frame = el('iframe');
        frame.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0';
        document.body.append(frame);
        var page = frame.contentDocument;
        page.title = (doc.type === 'prescription' ? 'Prescription' : 'Dental Certificate') + ' - ' + doc.patient;
        page.head.append(el('style', '@page{size:A5;margin:12mm}body{font:12px/1.5 Georgia,serif;color:#000;margin:0;overflow-wrap:anywhere}' +
            'header{text-align:center;border-bottom:3px double #0b2a5e;padding-bottom:8px}h1{font-size:19px;margin:0;color:#0b2a5e}header p{margin:0}' +
            'h2{text-align:center;font-size:15px;letter-spacing:2px;text-transform:uppercase;margin:16px 0}.row{display:flex;justify-content:space-between;gap:12px}' +
            'p{margin:8px 0;white-space:pre-wrap}.rx{font-size:34px;font-weight:700;margin:8px 0 0}li{margin-bottom:10px}' +
            '.sign{margin:48px 0 0 auto;width:58%;text-align:center;break-inside:avoid}.sign b{display:block;border-top:1px solid #000;padding-top:4px}'));
        function add(tag, text, cls, parent) {
            var n = el(tag, text, cls);
            (parent || page.body).append(n);
            return n;
        }
        var head = add('header');
        add('h1', CLINIC.name, '', head);
        [CLINIC.address, CLINIC.contact].forEach(function (line) { if (line) add('p', line, '', head); });
        add('h2', doc.type === 'prescription' ? 'Prescription' : 'Dental Certificate');
        var top = add('div', '', 'row');
        add('span', 'Name: ' + doc.patient, '', top);
        add('span', 'Date: ' + pretty(doc.date), '', top);
        if (doc.age) add('div', 'Age: ' + doc.age);
        if (doc.address) add('div', 'Address: ' + doc.address);
        if (doc.type === 'prescription') {
            add('div', '\u211E', 'rx');
            var ol = add('ol');
            doc.medicines.forEach(function (m) {
                var li = add('li', '', '', ol);
                add('strong', m.name + (m.quantity ? '  #' + m.quantity : ''), '', li);
                if (m.instructions) add('div', 'Sig: ' + m.instructions, '', li);
            });
        } else {
            add('p', 'To whom it may concern:');
            add('p', 'This is to certify that ' + doc.patient + ' was seen and examined at ' + CLINIC.name +
                (doc.visit_date ? ' on ' + pretty(doc.visit_date) : '') + '.');
            if (doc.diagnosis) add('p', 'Findings / diagnosis: ' + doc.diagnosis);
            if (doc.treatment) add('p', 'Treatment done: ' + doc.treatment);
            if (Number(doc.rest_days) > 0) add('p', 'Recommended rest: ' + doc.rest_days + (Number(doc.rest_days) === 1 ? ' day.' : ' days.'));
            if (doc.remarks) add('p', 'Remarks: ' + doc.remarks);
            add('p', 'This certificate is issued upon the request of the patient.');
        }
        var sign = add('div', '', 'sign');
        add('b', doc.dentist, '', sign);
        add('div', 'License No.: ' + (doc.license || '__________'), '', sign);
        add('div', 'PTR No.: ' + (doc.ptr || '__________'), '', sign);
        frame.contentWindow.onafterprint = function () { frame.remove(); };
        setTimeout(function () { frame.contentWindow.focus(); frame.contentWindow.print(); }, 100);
    }

    function render() {
        var q = search.value.trim().toLowerCase();
        list.textContent = '';
        docs.filter(function (d) { return d.patient.toLowerCase().indexOf(q) > -1; }).forEach(function (d) {
            var tr = el('tr');
            [pretty(d.date), d.type === 'prescription' ? 'Prescription' : 'Dental Certificate', d.patient, d.dentist]
                .forEach(function (text) { tr.append(el('td', text)); });
            var actions = el('td');
            var again = el('button', 'Print', 'doc-small'), remove = el('button', 'Delete', 'doc-small doc-danger');
            again.type = remove.type = 'button';
            again.onclick = function () { print(d); };
            remove.onclick = function () {
                if (!confirm('Delete this record for ' + d.patient + '?')) return;
                var data = new FormData();
                data.append('id', d.id);
                call('/admin/certificates/delete', data).then(load).catch(fail);
            };
            actions.append(again, ' ', remove);
            tr.append(actions);
            list.append(tr);
        });
        if (!list.children.length) {
            var row = el('tr'), td = el('td', 'No documents to show.');
            td.colSpan = 5;
            row.append(td);
            list.append(row);
        }
    }
    function load() {
        return call('/admin/certificates').then(function (d) {
            docs = d.docs;
            saved = d.dentists;
            fillDentists();
            render();
        }).catch(fail);
    }
    function reset() {
        var dentist = form.elements.dentist.value;
        form.reset();
        if (dentist) form.elements.dentist.value = dentist;
        form.elements.patient_id.value = '';
        issued.setDate(today());
        visit.clear();
        fillNumbers();
        meds.textContent = '';
        addMedicine();
    }
    form.addEventListener('submit', function (e) {
        e.preventDefault();
        var data = new FormData(form);
        data.append('type', type);
        data.append('medicines', JSON.stringify(Array.from(meds.children).map(function (row) {
            var m = {};
            row.querySelectorAll('input').forEach(function (i) { m[i.dataset.field] = i.value; });
            return m;
        })));
        save.disabled = true;
        call('/admin/certificates/save', data).then(function (d) {
            var all = remembered();
            all[d.doc.dentist] = { license: d.doc.license, ptr: d.doc.ptr };
            try { localStorage.setItem('docDentists', JSON.stringify(all)); } catch (err) {}
            reset();
            print(d.doc);
            return load();
        }).catch(fail).then(function () { save.disabled = false; });
    });
    search.oninput = render;
    document.getElementById('nav-certificates').addEventListener('click', load);
    reset();
})();