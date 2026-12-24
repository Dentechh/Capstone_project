/* Red count badges on five sidebar items. Numbers come from
   /admin/clinic_overview, the same data the Clinic Overview page shows. */
(function () {
    'use strict';
    var LABELS = ['Clinic Overview', 'Messages', 'Accepted Patients', 'Reminders', 'Appointments'];
    var counts = {}, loading = false;

    var style = document.createElement('style');
    style.textContent =
        '.side-alert-host{position:relative}' +
        '.side-alert{position:absolute;right:4px;top:2px;box-sizing:border-box;' +
        'min-width:18px;height:18px;padding:0 5px;border-radius:999px;background:#e53935;color:#fff;' +
        'font:700 10px/18px "Kumbh Sans",sans-serif;text-align:center;pointer-events:none;' +
        'box-shadow:0 0 0 2px #fff,0 2px 6px rgba(229,57,53,.45)}' +
        '.side-alert[hidden]{display:none}';
    document.head.appendChild(style);

    // Sidebar entries are found by their label, outside the page content.
    function link(label) {
        return Array.prototype.filter.call(document.querySelectorAll('a, button, [onclick]'), function (n) {
            if (n.closest('.main-content')) return false;
            var copy = n.cloneNode(true);
            Array.prototype.forEach.call(copy.querySelectorAll('[class*="badge"], .side-alert'), function (b) { b.remove(); });
            var text = copy.textContent.replace(/\s+/g, ' ').trim();
            return text.slice(-label.length) === label && text.length < label.length + 30;
        })[0];
    }

    function paint() {
        LABELS.forEach(function (label) {
            var item = link(label);
            if (!item) return;
            var tag = item.querySelector('.side-alert');
            if (!tag) {
                tag = document.createElement('span');
                tag.className = 'side-alert';
                item.classList.add('side-alert-host');
                item.appendChild(tag);
            }
            var n = counts[label] || 0;
            // Don't double up if the page already shows its own badge here.
            var own = Array.prototype.some.call(item.querySelectorAll('[class*="badge"]'), function (b) {
                return b.offsetParent !== null && b.textContent.trim() !== '';
            });
            tag.textContent = n > 99 ? '99+' : String(n);
            tag.title = n + ' to check';
            tag.hidden = !n || own;
        });
    }

    function sum(list, key) {
        return list.reduce(function (total, d) { return total + (Number(d[key]) || 0); }, 0);
    }

    function refresh() {
        if (loading || document.hidden) return;
        loading = true;
        fetch('/admin/clinic_overview', { credentials: 'same-origin', cache: 'no-store' })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) return;
                var dentists = d.dentists || [];
                var n = d.notices || {};
                var backup = n.backup && (n.backup.stale || n.backup.error) ? 1 : 0;
                var changes = document.getElementById('remViewN');   // patient change requests
                counts = {
                    'Clinic Overview': (n.closed_days || []).length + backup,
                    'Messages': Number(n.unread_messages) || 0,
                    'Accepted Patients': sum(dentists, 'accepted_today'),
                    'Reminders': sum(dentists, 'followups_due') +
                        (changes && !changes.hidden ? Number(changes.textContent) || 0 : 0),
                    'Appointments': sum(dentists, 'pending_requests')
                };
                paint();
            })
            .catch(function () { /* keep the last numbers */ })
            .then(function () { loading = false; });
    }

    // Re-check shortly after a sidebar click (e.g. after reading messages).
    document.addEventListener('click', function (e) {
        if (!e.target.closest('.main-content')) setTimeout(refresh, 3000);
    });
    document.addEventListener('visibilitychange', refresh);
    setInterval(refresh, 120000);
    refresh();
})();