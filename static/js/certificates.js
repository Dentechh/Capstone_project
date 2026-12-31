(function () {
    // Printed at the top of every document. Update here if the clinic's details change.
    var CLINIC = { name: 'Capizonda Dental Clinic', address: '231 Lopez Jaena St, Molo, Iloilo City', contact: '0962 687 6076  |  capizondadental@gmail.com' };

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

    // Same medicine list as the treatment records (managed in Clinic Settings).
    function readMedicines() {
        var seen = {};
        return Array.from(document.querySelectorAll('#section-patientdashboard .medicine-option'))
            .map(function (o) { return o.dataset.medicine; })
            .filter(function (name) {
                if (!name || name === 'None' || seen[name]) return false;
                return (seen[name] = true);
            });
    }
    var firstMedicines = readMedicines();

    // Common tablet and capsule strengths. The dentist can type any other one.
    var STRENGTHS = {
        mefenamicacid: ['250 mg', '500 mg'],
        tranexamicacid: ['500 mg'],
        amoxicillin: ['250 mg', '500 mg'],
        coamoxiclav: ['375 mg', '625 mg', '1 g']
    };
    function strengthsFor(name) { return STRENGTHS[name.toLowerCase().replace(/[^a-z]/g, '')] || []; }

    // A dropdown under a box. Typing filters it, and any other text is still allowed.
    function picker(input, choices, emptyText) {
        var wrap = el('div', '', 'doc-pick'), arrow = el('span', 'arrow_drop_down', 'material-symbols-rounded');
        var menu = el('div', '', 'doc-list'), active = -1;
        arrow.setAttribute('aria-hidden', 'true');
        menu.setAttribute('role', 'listbox');
        menu.hidden = true;
        input.autocomplete = 'off';
        input.setAttribute('role', 'combobox');
        input.setAttribute('aria-expanded', 'false');
        wrap.append(input, arrow, menu);

        function close() {
            menu.hidden = true;
            active = -1;
            input.setAttribute('aria-expanded', 'false');
        }
        function open(filter) {
            var all = choices(), typed = filter ? input.value.trim().toLowerCase() : '';
            var names = all.filter(function (n) { return n.toLowerCase().indexOf(typed) > -1; });
            menu.textContent = '';
            active = -1;
            names.forEach(function (name) {
                var item = el('div', name, 'doc-option');
                item.setAttribute('role', 'option');
                item.onmousedown = function (e) { e.preventDefault(); };
                item.onclick = function () { pick(name); };
                menu.append(item);
            });
            if (!names.length) menu.append(el('div', emptyText, 'doc-note'));
            menu.hidden = false;
            input.setAttribute('aria-expanded', 'true');
        }
        function pick(value) {
            var changed = input.value !== value;
            input.value = value;
            close();
            if (changed) input.dispatchEvent(new Event('change'));
        }
        arrow.onmousedown = function (e) {
            e.preventDefault();
            var wasOpen = !menu.hidden;
            input.focus();
            if (wasOpen) close(); else open(false);
        };
        input.onfocus = input.onclick = function () { if (menu.hidden) open(false); };
        input.oninput = function () { open(true); };
        input.onblur = close;
        input.onkeydown = function (e) {
            var items = menu.querySelectorAll('.doc-option');
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                if (menu.hidden) return open(false);
                if (!items.length) return;
                var step = e.key === 'ArrowDown' ? 1 : -1;
                active = active < 0 && step < 0 ? items.length - 1 : (active + step + items.length) % items.length;
                items.forEach(function (item, i) { item.classList.toggle('active', i === active); });
                items[active].scrollIntoView({ block: 'nearest' });
            } else if (e.key === 'Enter' && !menu.hidden) {
                e.preventDefault();
                if (items[active]) pick(items[active].textContent);
                else close();
            } else if (e.key === 'Escape') {
                close();
            }
        };
        return wrap;
    }

    function addMedicine() {
        var row = el('div', '', 'doc-med');
        [['name', 'Medicine', 80], ['strength', 'Strength', 19], ['quantity', 'Quantity', 30], ['instructions', 'Instructions (how and when to take)', 200]].forEach(function (f) {
            var input = el('input');
            input.dataset.field = f[0];
            input.placeholder = f[1];
            input.setAttribute('aria-label', f[1]);
            input.maxLength = f[2];
            if (f[0] === 'name') {
                row.append(picker(input, function () {
                    var names = readMedicines();
                    return names.length ? names : firstMedicines;
                }, 'Not in the list. It will be saved as typed.'));
            } else if (f[0] === 'strength') {
                row.append(picker(input, function () {
                    return strengthsFor(row.querySelector('[data-field="name"]').value);
                }, 'Type the strength.'));
            } else {
                row.append(input);
            }
        });
        // A different medicine clears the strength, so the old one does not carry over.
        var name = row.querySelector('[data-field="name"]');
        function clearStrength() { row.querySelector('[data-field="strength"]').value = ''; }
        name.addEventListener('input', clearStrength);
        name.addEventListener('change', clearStrength);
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

    // Patient search: pick a saved patient to fill in name, age and address.
    var nameBox = form.elements.patient, active = -1, seq = 0;

    function closeList() {
        clearTimeout(timer);
        seq++;
        options.hidden = true;
        active = -1;
        nameBox.setAttribute('aria-expanded', 'false');
        nameBox.removeAttribute('aria-activedescendant');
    }
    function openList() {
        options.hidden = false;
        nameBox.setAttribute('aria-expanded', 'true');
    }
    function note(text) {
        options.textContent = '';
        options.append(el('div', text, 'doc-note'));
        found = [];
        active = -1;
        openList();
    }
    function highlight(index) {
        var items = options.querySelectorAll('.doc-option');
        if (!items.length) return;
        active = (index + items.length) % items.length;
        items.forEach(function (item, i) {
            item.classList.toggle('active', i === active);
            item.setAttribute('aria-selected', i === active);
        });
        nameBox.setAttribute('aria-activedescendant', items[active].id);
        items[active].scrollIntoView({ block: 'nearest' });
    }
    function choose(p) {
        closeList();
        nameBox.value = p.name;
        form.elements.patient_id.value = p.patient_id;
        form.elements.age.value = ageFrom(p.birthday);
        form.elements.address.value = '';
        form.elements.address.placeholder = 'Loading address...';
        call('/admin/certificates/patient?id=' + encodeURIComponent(p.patient_id)).then(function (d) {
            // Ignore the reply if another patient was chosen or typed meanwhile.
            if (form.elements.patient_id.value !== p.patient_id) return;
            if (!form.elements.address.value) form.elements.address.value = d.patient.address;
            form.elements.address.placeholder = d.patient.address ? '' : 'No address on file';
        }).catch(function (e) {
            form.elements.address.placeholder = '';
            fail(e);
        });
    }
    function show(rows) {
        if (!rows.length) return note('No saved patient found. The name you typed will be used.');
        options.textContent = '';
        found = rows;
        active = -1;
        rows.forEach(function (p, i) {
            var item = el('div', '', 'doc-option'), text = el('span', '', 'doc-option-text');
            item.id = 'docPatient' + i;
            item.setAttribute('role', 'option');
            var initials = p.name.split(' ').filter(Boolean);
            item.append(el('span', (initials[0].charAt(0) + (initials.length > 1 ? initials[initials.length - 1].charAt(0) : '')).toUpperCase(), 'doc-avatar'));
            var age = ageFrom(p.birthday);
            text.append(el('strong', p.name));
            text.append(el('small', p.birthday ? 'Born ' + pretty(p.birthday) + (age === '' ? '' : ' \u00b7 ' + age + ' yrs old') : 'No birthday on file'));
            item.append(text);
            item.onmousedown = function (e) { e.preventDefault(); };
            item.onclick = function () { choose(p); };
            options.append(item);
        });
        openList();
    }
    function lookup() {
        var typed = nameBox.value.trim();
        closeList();
        if (!typed) return;
        var mine = seq;
        timer = setTimeout(function () {
            note('Searching...');
            fetch('/search_patients', {
                method: 'POST', headers: { 'X-CSRFToken': csrf, 'Content-Type': 'application/json' },
                body: JSON.stringify({ q: typed })
            }).then(function (r) {
                if (!r.ok) throw new Error();
                return r.json();
            }).then(function (rows) {
                if (mine === seq) show(rows);
            }).catch(function () {
                if (mine === seq) note('Search failed. Please try again.');
            });
        }, 300);
    }
    nameBox.addEventListener('input', function () {
        // Typing again drops the chosen patient, so their details do not carry over.
        if (form.elements.patient_id.value) {
            form.elements.patient_id.value = '';
            form.elements.age.value = '';
            form.elements.address.value = '';
            form.elements.address.placeholder = '';
        }
        lookup();
    });
    nameBox.addEventListener('keydown', function (e) {
        if (options.hidden) return;
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault();
            highlight(e.key === 'ArrowDown' ? active + 1 : (active < 0 ? -1 : active - 1));
        } else if (e.key === 'Enter' && found.length) {
            e.preventDefault();
            choose(found[active < 0 ? 0 : active]);
        } else if (e.key === 'Escape') {
            e.preventDefault();
            closeList();
        }
    });
    nameBox.addEventListener('blur', closeList);

    // Clinic logo, loaded early so Print and Download can use it right away.
    var logo = new Image();
    logo.src = '/static/img/logo_lightMode.png';

    // A smaller copy of the logo keeps the PDF file light.
    function logoData() {
        var canvas = document.createElement('canvas');
        canvas.width = 300;
        canvas.height = Math.round(300 * logo.naturalHeight / logo.naturalWidth);
        canvas.getContext('2d').drawImage(logo, 0, 0, canvas.width, canvas.height);
        return canvas.toDataURL('image/png');
    }

    // Certificate wording, shared by Print and Download.
    function statements(doc) {
        var lines = ['To whom it may concern:', 'This is to certify that ' + doc.patient + ' was seen and examined at ' + CLINIC.name +
            (doc.visit_date ? ' on ' + pretty(doc.visit_date) : '') + '.'];
        if (doc.diagnosis) lines.push('Findings / diagnosis: ' + doc.diagnosis);
        if (doc.treatment) lines.push('Treatment done: ' + doc.treatment);
        if (Number(doc.rest_days) > 0) lines.push('Recommended rest: ' + doc.rest_days + (Number(doc.rest_days) === 1 ? ' day.' : ' days.'));
        if (doc.remarks) lines.push('Remarks: ' + doc.remarks);
        lines.push('This certificate is issued upon the request of the patient.');
        return lines;
    }

    // Saves the document straight to a PDF file (A5), using jsPDF.
    function download(doc) {
        if (!window.jspdf) return showToast('PDF tool did not load. Refresh the page.', 'error');
        var title = doc.type === 'prescription' ? 'Prescription' : 'Dental Certificate';
        var pdf = new window.jspdf.jsPDF({ unit: 'mm', format: 'a5' });
        var left = 12, right = 136, center = 74, y = 18;
        function room(height) { if (y + height > 198) { pdf.addPage(); y = 18; } }
        function write(text, size, style, x, options) {
            pdf.setFont('times', style || 'normal');
            pdf.setFontSize(size || 11);
            var step = (size || 11) * 0.45;
            pdf.splitTextToSize(String(text), options ? 2 * Math.min(x - left, right - x) : right - (x || left)).forEach(function (line) {
                room(step);
                pdf.text(line, x || left, y, options);
                y += step;
            });
        }
        // Letterhead: logo on the left, clinic details beside it, both centred on the page.
        var details = [CLINIC.address, CLINIC.contact].filter(Boolean);
        pdf.setFont('times', 'bold');
        pdf.setFontSize(17);
        var textWidth = pdf.getTextWidth(CLINIC.name);
        pdf.setFont('times', 'normal');
        pdf.setFontSize(10);
        details.forEach(function (line) { textWidth = Math.max(textWidth, pdf.getTextWidth(line)); });
        var height = 18, width = logo.naturalWidth ? height * logo.naturalWidth / logo.naturalHeight : 0;
        var gap = width ? 5 : 0, start = center - (width + gap + textWidth) / 2;
        var textX = width ? start + width + gap : center, align = width ? 'left' : 'center';
        if (width) pdf.addImage(logoData(), 'PNG', start, 11, width, height);
        pdf.setTextColor(11, 42, 94);
        pdf.setFont('times', 'bold');
        pdf.setFontSize(17);
        pdf.text(CLINIC.name, textX, 18, { align: align });
        pdf.setTextColor(0);
        pdf.setFont('times', 'normal');
        pdf.setFontSize(10);
        details.forEach(function (line, i) { pdf.text(line, textX, 23.5 + i * 4.5, { align: align }); });
        pdf.setDrawColor(11, 42, 94);
        pdf.setLineWidth(0.6);
        pdf.line(left, 33, right, 33);
        y = 42;
        write(title.toUpperCase(), 13, 'bold', center, { align: 'center' });
        y += 4;
        pdf.setFont('times', 'normal');
        pdf.setFontSize(11);
        pdf.text('Date: ' + pretty(doc.date), right, y, { align: 'right' });
        pdf.splitTextToSize('Name: ' + doc.patient, 72).forEach(function (line) { pdf.text(line, left, y); y += 5; });
        if (doc.age) write('Age: ' + doc.age);
        if (doc.address) write('Address: ' + doc.address);
        y += 4;
        if (doc.type === 'prescription') {
            y += 4;
            write('Rx', 24, 'bold');
            doc.medicines.forEach(function (m, i) {
                room(12);
                write((i + 1) + '. ' + m.name + (m.quantity ? '  #' + m.quantity : ''), 11, 'bold');
                if (m.instructions) write('Sig: ' + m.instructions, 11, 'normal', left + 5);
                y += 3;
            });
        } else {
            statements(doc).forEach(function (text) { write(text); y += 2.5; });
        }
        room(32);
        y += 16;
        pdf.setDrawColor(0);
        pdf.setLineWidth(0.3);
        pdf.line(64, y, right, y);
        y += 5;
        write(doc.dentist, 11, 'bold', 100, { align: 'center' });
        write('License No.: ' + (doc.license || '__________'), 10, 'normal', 100, { align: 'center' });
        write('PTR No.: ' + (doc.ptr || '__________'), 10, 'normal', 100, { align: 'center' });
        pdf.save((title + ' - ' + doc.patient + ' - ' + doc.date).replace(/[\\/:*?"<>|]+/g, '') + '.pdf');
    }

    function print(doc) {
        var frame = el('iframe');
        frame.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0';
        document.body.append(frame);
        var page = frame.contentDocument;
        page.title = (doc.type === 'prescription' ? 'Prescription' : 'Dental Certificate') + ' - ' + doc.patient;
        page.head.append(el('style', '@page{size:A5;margin:12mm}body{font:12px/1.5 Georgia,serif;color:#000;margin:0;overflow-wrap:anywhere}' +
            'header{text-align:center;border-bottom:3px double #0b2a5e;padding-bottom:8px}h1{font-size:19px;margin:0;color:#0b2a5e}header p{margin:0}.brand{display:flex;justify-content:center;align-items:center;gap:16px;text-align:left}.brand img{height:68px;width:auto}.brand h1{line-height:1.2;margin-bottom:3px}.brand p{line-height:1.4}' +
            'h2{text-align:center;font-size:15px;letter-spacing:2px;text-transform:uppercase;margin:16px 0}.row{display:flex;justify-content:space-between;gap:12px}' +
            'p{margin:8px 0;white-space:pre-wrap}.rx{font-size:34px;font-weight:700;margin:8px 0 0}li{margin-bottom:10px}' +
            '.sign{margin:48px 0 0 auto;width:58%;text-align:center;break-inside:avoid}.sign b{display:block;border-top:1px solid #000;padding-top:4px}'));
        function add(tag, text, cls, parent) {
            var n = el(tag, text, cls);
            (parent || page.body).append(n);
            return n;
        }
        var head = add('header');
        var brand = add('div', '', 'brand', head);
        var mark = add('img', '', '', brand);
        mark.alt = '';
        mark.src = logo.src;
        var info = add('div', '', '', brand);
        add('h1', CLINIC.name, '', info);
        [CLINIC.address, CLINIC.contact].forEach(function (line) { if (line) add('p', line, '', info); });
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
            statements(doc).forEach(function (text) { add('p', text); });
        }
        var sign = add('div', '', 'sign');
        add('b', doc.dentist, '', sign);
        add('div', 'License No.: ' + (doc.license || '__________'), '', sign);
        add('div', 'PTR No.: ' + (doc.ptr || '__________'), '', sign);
        frame.contentWindow.onafterprint = function () { frame.remove(); };
        function open() { setTimeout(function () { frame.contentWindow.focus(); frame.contentWindow.print(); }, 100); }
        // Wait for the logo, or it can be missing from the printout.
        if (mark.complete) open();
        else {
            mark.onload = open;
            mark.onerror = function () { mark.remove(); open(); };
        }
    }

    function render() {
        var q = search.value.trim().toLowerCase();
        list.textContent = '';
        docs.filter(function (d) { return d.patient.toLowerCase().indexOf(q) > -1; }).forEach(function (d) {
            var tr = el('tr');
            tr.dataset.id = d.id;
            [pretty(d.date), d.type === 'prescription' ? 'Prescription' : 'Dental Certificate', d.patient, d.dentist]
                .forEach(function (text) { tr.append(el('td', text)); });
            var actions = el('td'), group = el('div', '', 'doc-actions');
            var again = el('button', 'Print', 'doc-small'), remove = el('button', 'Delete', 'doc-small doc-danger');
            var file = el('button', 'Download', 'doc-small');
            again.type = remove.type = file.type = 'button';
            file.onclick = function () { download(d); };
            again.onclick = function () { print(d); };
            remove.onclick = function () {
                if (!confirm('Delete this record for ' + d.patient + '?')) return;
                var data = new FormData();
                data.append('id', d.id);
                call('/admin/certificates/delete', data).then(load).catch(fail);
            };
            [[again, 'print', 'doc-print'], [file, 'download', 'doc-download'], [remove, 'delete', '']].forEach(function (b) {
                var icon = el('span', b[1], 'material-symbols-rounded');
                icon.setAttribute('aria-hidden', 'true');
                if (b[2]) b[0].classList.add(b[2]);
                b[0].prepend(icon);
                group.append(b[0]);
            });
            actions.append(group);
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
    // Scroll down to the record that was just saved and highlight it.
    function reveal(doc) {
        search.value = '';
        if (!docs.some(function (d) { return d.id === doc.id; })) docs.unshift(doc);
        render();
        var row = list.querySelector('tr[data-id="' + doc.id + '"]');
        row.classList.add('doc-new');
        row.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
    function reset() {
        var dentist = form.elements.dentist.value;
        closeList();
        form.reset();
        form.elements.address.placeholder = '';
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
        var unnamed = false, weak = '';
        data.append('medicines', JSON.stringify(Array.from(meds.children).map(function (row) {
            var m = {};
            row.querySelectorAll('input').forEach(function (i) { m[i.dataset.field] = i.value.trim(); });
            if (m.strength) {
                if (m.name) m.name += ' ' + m.strength;
                else unnamed = true;
            } else if (m.name && !/\d/.test(m.name)) {
                weak = weak || m.name;
            }
            delete m.strength;
            return m;
        })));
        if (type === 'prescription' && unnamed) return showToast('A medicine is missing its name.', 'error');
        if (type === 'prescription' && weak) return showToast('Add the strength for ' + weak + '.', 'error');
        save.disabled = true;
        call('/admin/certificates/save', data).then(function (d) {
            var all = remembered();
            all[d.doc.dentist] = { license: d.doc.license, ptr: d.doc.ptr };
            try { localStorage.setItem('docDentists', JSON.stringify(all)); } catch (err) {}
            reset();
            showToast('Saved', 'success');
            return load().then(function () { reveal(d.doc); });
        }).catch(fail).then(function () { save.disabled = false; });
    });
    search.oninput = render;
    document.getElementById('nav-certificates').addEventListener('click', load);
    reset();
})();