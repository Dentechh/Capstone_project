/* 3 patients per hour. Patients cannot book a full hour; the dentist can.
   Also shows open places on Clinic Overview and bookings per day on the
   Doctors Calendar. The server enforces the patient limit. */
(function () {
    function load(date) {
        return fetch('/slot_availability?date=' + encodeURIComponent(date), { cache: 'no-store' })
            .then(function (r) { return r.json(); })
            .then(function (d) { if (!d.success) throw new Error(d.message); return d; });
    }

    // These sections exist only on the admin dashboard.
    var isAdmin = !!(document.getElementById('section-clinicoverview') ||
        document.getElementById('section-doctorscalendar'));

    function slotText(slot, capacity) {
        if (slot.state === 'passed') return ' (Time passed)';
        if (slot.state === 'closed') return ' (Closed)';
        if (slot.booked >= capacity) {
            return isAdmin ? ' (' + slot.booked + ' booked, you can still add)' : ' (Full)';
        }
        return ' \u2013 ' + slot.left + (slot.left === 1 ? ' slot' : ' slots') + ' available';
    }

    /* ---- Booking forms ---- */
    [['admApptDate', 'admApptTime'], ['scheduleDate', 'scheduleTime']].forEach(function (ids) {
        var date = document.getElementById(ids[0]);
        var time = document.getElementById(ids[1]);
        if (!date || !time) return;
        var last = '';

        var hint = time.querySelector('option[value=""]');

        function refresh() {
            var day = date.value;
            if (day !== last) {      // drop the previous date's counts
                Array.prototype.forEach.call(time.options, function (opt) {
                    if (opt.dataset.label) opt.textContent = opt.dataset.label;
                    if (opt.dataset.full) { opt.disabled = false; opt.dataset.full = ''; }
                });
            }
            last = day;
            if (hint) hint.textContent = day ? 'Select time' : 'Pick a date to see slots';
            if (!day) {          // no date yet: every time starts with 3
                Array.prototype.forEach.call(time.options, function (opt) {
                    if (!opt.value) return;
                    if (!opt.dataset.label) opt.dataset.label = opt.textContent;
                    opt.textContent = opt.dataset.label + ' \u2013 3 slots available';
                });
                return;
            }
            load(day).then(function (data) {
                if (date.value !== day) return;
                data.slots.forEach(function (slot) {
                    var opt = time.querySelector('option[value="' + slot.time + '"]');
                    if (!opt) return;
                    if (!opt.dataset.label) opt.dataset.label = opt.textContent;
                    var full = !isAdmin && slot.booked >= data.capacity;
                    if (full) opt.disabled = true;
                    else if (opt.dataset.full) opt.disabled = false;
                    opt.dataset.full = full ? '1' : '';
                    opt.textContent = opt.dataset.label + slotText(slot, data.capacity);
                    if (full && time.value === slot.time) {
                        time.value = '';
                        time.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                });
            }).catch(function () {       // the server still checks on submit
                if (date.value === day && hint) hint.textContent = 'Could not load slots';
            });
        }

        date.addEventListener('change', refresh);
        time.addEventListener('focus', refresh);
        refresh();
        // Some screens fill the date from code, which fires no event.
        setInterval(function () { if (date.value !== last) refresh(); }, 500);
    });

    /* ---- Doctors Calendar: bookings on each day ---- */
    (function () {
        var target = document.getElementById('doctorCalendarPicker');
        if (!target) return;
        var box = target.closest('.doctor-cal-panel') || target.parentNode;
        var days = {}, range = '', timer = null;

        function iso(d) {
            return d.getFullYear() + '-' + ('0' + (d.getMonth() + 1)).slice(-2) +
                '-' + ('0' + d.getDate()).slice(-2);
        }
        function cells() {       // flatpickr keeps each cell's date on .dateObj
            return Array.prototype.filter.call(box.querySelectorAll('.flatpickr-day'), function (c) {
                return !!c.dateObj;
            });
        }
        function paint() {
            cells().forEach(function (cell) {
                var n = days[iso(cell.dateObj)];
                var total = n ? n.accepted + n.pending : 0;
                var tag = cell.querySelector('.slot-booked');
                if (!total) { if (tag) tag.remove(); return; }
                if (!tag) {
                    tag = document.createElement('small');
                    tag.className = 'slot-booked';
                    tag.style.cssText = 'display:block;margin-top:6px;font-size:12px;font-weight:700;line-height:1.2';
                    cell.appendChild(tag);
                }
                var text = total + (window.innerWidth > 700 ? ' booked' : '');
                var title = n.accepted + ' accepted, ' + n.pending + ' pending';
                if (tag.textContent !== text) tag.textContent = text;
                if (cell.title !== title) cell.title = title;
            });
        }
        function refresh(force) {
            var list = cells();
            if (!list.length) return;
            var from = iso(list[0].dateObj), to = iso(list[list.length - 1].dateObj);
            paint();
            if (!force && range === from + to) return;
            range = from + to;
            fetch('/admin/booked_counts?from=' + from + '&to=' + to,
                { credentials: 'same-origin', cache: 'no-store' })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (!d.success || range !== from + to) return;
                    days = d.days;
                    paint();
                })
                .catch(function () { range = ''; });
        }
        // Let the dentist open past days to see them. Blocking stays off
        // for those: "Mark past days as closed" is the tool for that.
        var unlocked = null;
        function allowPastDays() {
            var fp = target._flatpickr;      // may be created after this script
            if (!fp) return;
            if (fp !== unlocked) {
                unlocked = fp;
                fp.set('minDate', null);
                fp.set('disable', []);
            }
            var panel = document.querySelector('#section-doctorscalendar .dc-block-panel');
            var picked = fp.selectedDates[0];
            if (!panel) return;
            var today = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Manila' });
            var past = !!picked && iso(picked) < today;
            panel.inert = past;
            panel.style.opacity = past ? '0.55' : '';
        }
        allowPastDays();
        setInterval(allowPastDays, 300);

        new MutationObserver(function () {
            clearTimeout(timer);
            timer = setTimeout(function () { refresh(false); }, 100);
        }).observe(box, { childList: true, subtree: true });
        // Reload only when the tab is opened, to keep Firestore reads low.
        var shown = false;
        setInterval(function () {
            var visible = box.offsetParent !== null;
            if (visible && !shown) refresh(true);
            shown = visible;
        }, 1000);
        refresh(false);
    })();

    /* ---- Clinic Overview panel (styles: .co-slots in clinic-overview.css) ---- */
    var section = document.getElementById('section-clinicoverview');
    if (!section) return;

    var panel = document.createElement('div');
    panel.className = 'recent-activity co-slots';
    panel.innerHTML =
        '<div class="co-slots__card">' +
        '<div class="co-slots__head">' +
        '<div><h3>Available slots</h3><p class="co-slots__total" aria-live="polite">Loading...</p></div>' +
        '<div class="co-slots__nav">' +
        '<button type="button" data-step="-1" aria-label="Previous day">&#8249;</button>' +
        '<input type="text" aria-label="Date to check">' +
        '<button type="button" data-step="1" aria-label="Next day">&#8250;</button>' +
        '<button type="button" data-step="0">Today</button>' +
        '</div></div>' +
        '<div class="co-slots__meter" aria-hidden="true"><i></i></div>' +
        '<div class="co-slots__grid"></div></div>';
    section.appendChild(panel);

    var picker = panel.querySelector('input');
    var total = panel.querySelector('.co-slots__total');
    var meter = panel.querySelector('.co-slots__meter i');
    var grid = panel.querySelector('.co-slots__grid');

    function today() {
        return new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Manila' });
    }
    picker.value = today();
    var calendar = null;
    if (typeof window.flatpickr === 'function') {
        calendar = window.flatpickr(picker, {
            dateFormat: 'Y-m-d', altInput: true, altFormat: 'D, M j, Y',
            altInputClass: 'co-slots__date', className: 'adm-datepicker',
            monthSelectorType: 'static', disableMobile: true
        });
    } else {
        picker.type = 'date';
        picker.className = 'co-slots__date';
    }

    function draw() {
        var day = picker.value;
        if (!day) return;
        load(day).then(function (data) {
            if (picker.value !== day) return;
            var left = 0, capacity = data.capacity, all = data.slots.length * data.capacity;
            grid.innerHTML = data.slots.map(function (s) {
                left += s.left;
                var h = parseInt(s.time, 10);
                var state = s.state === 'open' && s.left < capacity ? 'few' : s.state;
                var note = s.state === 'open' ? s.left + (s.left === 1 ? ' slot' : ' slots') + ' left'
                    : s.state === 'full' ? 'Full' : s.state === 'closed' ? 'Closed' : 'Time passed';
                var dots = '';
                for (var i = 0; i < capacity; i++) dots += '<i' + (i < s.booked ? ' class="is-taken"' : '') + '></i>';
                return '<div class="co-slot is-' + state + '">' +
                    '<strong>' + (h % 12 || 12) + ':00 <small>' + (h < 12 ? 'AM' : 'PM') + '</small></strong>' +
                    '<span class="co-slot__dots" title="' + s.booked + ' booked">' + dots + '</span>' +
                    '<span class="co-slot__note">' + note + '</span></div>';
            }).join('');
            total.innerHTML = '<b>' + left + '</b> of ' + all + ' slots available';
            meter.style.width = (all ? Math.round(left / all * 100) : 0) + '%';
        }).catch(function () {
            total.textContent = 'Could not load slots. Please refresh the page.';
            meter.style.width = '0';
            grid.innerHTML = '';
        });
    }

    panel.querySelector('.co-slots__nav').addEventListener('click', function (e) {
        var button = e.target.closest('button[data-step]');
        if (!button) return;
        var step = Number(button.getAttribute('data-step'));
        var next = today();
        if (step) {
            var d = new Date(picker.value + 'T12:00:00Z');
            d.setUTCDate(d.getUTCDate() + step);
            next = d.toISOString().slice(0, 10);
        }
        if (calendar) calendar.setDate(next, false);
        picker.value = next;
        draw();
    });
    picker.addEventListener('change', draw);
    setInterval(function () { if (section.offsetParent) draw(); }, 30000);
    draw();
})();