// Clinic Overview: for every dentist listed in Settings: a greeting banner,
// today's schedule and an activity summary (today + next 7 days).
// Dr. Capizonda (owner) comes first; the server sends the list in order.
(function () {
    var lastLoad = 0;
    var loading = false;
    var painted = false;          // something real (cached or fresh) is on screen
    var CACHE_KEY = 'co_overview_v1';
    var SEL_KEY = 'co_dentist_sel_v1';   // which dentist's page was open (also read by the page placeholder)
    var ALL = '__all__';
    function readSel() { try { return sessionStorage.getItem(SEL_KEY) || ''; } catch (e) { return ''; } }
    function writeSel(v) { try { sessionStorage.setItem(SEL_KEY, v); } catch (e) {} }

    // Clinic clock (Philippines), so the greeting is right without waiting for the server.
    function manilaParts() {
        try {
            var o = {};
            new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Manila', hour: 'numeric', hour12: false,
                year: 'numeric', month: '2-digit', day: '2-digit' })
                .formatToParts(new Date()).forEach(function (p) { o[p.type] = p.value; });
            return { hour: parseInt(o.hour, 10) % 24, day: o.year + '-' + o.month + '-' + o.day };
        } catch (e) {
            var d = new Date();
            return { hour: d.getHours(), day: d.toISOString().slice(0, 10) };
        }
    }
    function localGreeting() {
        var h = manilaParts().hour;
        return h < 12 ? 'Good Morning' : h < 18 ? 'Good Afternoon' : 'Good Evening';
    }
    // Last answer from today, kept for the tab session so a refresh repaints at once
    // while the fresh numbers load in the background.
    function readCache() {
        try {
            var c = JSON.parse(sessionStorage.getItem(CACHE_KEY) || 'null');
            if (c && c.day === manilaParts().day && c.data && c.data.dentists) return c.data;
        } catch (e) {}
        return null;
    }
    function writeCache(d) {
        try { sessionStorage.setItem(CACHE_KEY, JSON.stringify({ day: manilaParts().day, data: d })); } catch (e) {}
    }

    function el(tag, cls, text) {
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text !== undefined) n.textContent = text;
        return n;
    }

    function icon(name, cls) {
        var s = el('span', 'material-symbols-rounded' + (cls ? ' ' + cls : ''), name);
        s.setAttribute('aria-hidden', 'true');
        return s;
    }

    function stat(href, section, iconName, value, label) {
        var a = el('a', 'co-stat');
        a.href = href;
        a.addEventListener('click', function (e) { e.preventDefault(); showSection(section); });
        var ic = el('span', 'co-stat__icon');
        ic.setAttribute('aria-hidden', 'true');
        ic.appendChild(icon(iconName));
        var data = el('span', 'co-stat__data');
        data.appendChild(el('strong', '', String(value)));
        data.appendChild(el('span', '', label));
        a.appendChild(ic);
        a.appendChild(data);
        return a;
    }

    function scheduleCard(dentist) {
        var card = el('div', 'recent-activity co-schedule');
        var head = el('div', 'recent-header');
        var text = el('div', 'recent-header__text');
        text.appendChild(el('h3', '', "Today's Schedule"));
        text.appendChild(el('p', '', 'Accepted appointments for ' + dentist.name));
        head.appendChild(text);
        card.appendChild(head);

        var list = el('div', 'recent-list');
        if (!dentist.schedule.length) {
            var empty = el('div', 'recent-empty');
            empty.appendChild(icon('event_busy', 'recent-empty__icon'));
            empty.appendChild(el('p', '', 'No appointments today.'));
            list.appendChild(empty);
        }
        dentist.schedule.forEach(function (row) {
            var a = el('a', 'recent-item');
            a.href = '#section-WeeklyClients';
            a.addEventListener('click', function (e) { e.preventDefault(); showSection('WeeklyClients'); });
            var av = el('span', 'recent-avatar', (row.name || '?').charAt(0).toUpperCase());
            av.setAttribute('aria-hidden', 'true');
            var info = el('span', 'recent-info');
            info.appendChild(el('strong', '', row.name));
            info.appendChild(el('span', 'recent-sub', row.service || 'Service not specified'));
            var meta = el('span', 'recent-meta');
            meta.appendChild(el('span', 'recent-date co-time', row.time || 'No time'));
            a.appendChild(av);
            a.appendChild(info);
            a.appendChild(meta);
            list.appendChild(a);
        });
        card.appendChild(list);
        return card;
    }

    function miniStat(value, label) {
        var s = el('div', 'co-mini');
        s.appendChild(el('strong', '', String(value)));
        s.appendChild(el('span', '', label));
        return s;
    }

    function serviceChips(services) {
        var wrap = el('div', 'co-chips');
        if (!services || !services.length) {
            wrap.appendChild(el('span', 'co-muted', 'No services booked.'));
            return wrap;
        }
        services.forEach(function (s) {
            var chip = el('span', 'co-chip', s.name);
            chip.appendChild(el('b', '', String(s.count)));
            wrap.appendChild(chip);
        });
        return wrap;
    }

    function summaryPanel(title, sub, sum, extra) {
        var p = el('div', 'co-panel');
        var h = el('div', 'co-panel__head');
        h.appendChild(el('h4', '', title));
        h.appendChild(el('span', 'co-muted', sub));
        p.appendChild(h);

        var grid = el('div', 'co-minis');
        grid.appendChild(miniStat(sum.accepted, 'Accepted'));
        grid.appendChild(miniStat(sum.pending, 'Pending'));
        grid.appendChild(miniStat(sum.patients, 'Patients'));
        p.appendChild(grid);

        if (sum.first_time) {
            var span = sum.first_time === sum.last_time ? sum.first_time : sum.first_time + ' - ' + sum.last_time;
            p.appendChild(el('p', 'co-line', 'Appointment times: ' + span));
        }
        p.appendChild(el('p', 'co-label', 'Services'));
        p.appendChild(serviceChips(sum.services));
        if (extra) p.appendChild(extra);
        return p;
    }

    function weekDays(week) {
        var wrap = el('div', 'co-days');
        if (week.busiest_day) {
            wrap.appendChild(el('p', 'co-line', 'Busiest day: ' + week.busiest_day + ' (' + week.busiest_count + ' accepted)'));
        }
        var max = 1;
        (week.days || []).forEach(function (d) { if (d.accepted > max) max = d.accepted; });
        (week.days || []).forEach(function (d) {
            var row = el(d.schedule.length ? 'details' : 'div', 'co-day');
            var head = el(d.schedule.length ? 'summary' : 'div', 'co-day__head');
            head.appendChild(el('span', 'co-day__label', d.label));
            var bar = el('span', 'co-day__bar');
            var fill = el('i');
            fill.style.width = Math.round((d.accepted / max) * 100) + '%';
            bar.appendChild(fill);
            head.appendChild(bar);
            var txt = d.accepted + ' accepted';
            if (d.pending) txt += ', ' + d.pending + ' pending';
            head.appendChild(el('span', 'co-day__count', txt));
            row.appendChild(head);
            if (d.schedule.length) {
                var ul = el('ul', 'co-day__list');
                d.schedule.forEach(function (r) {
                    ul.appendChild(el('li', '', (r.time ? r.time + ' - ' : '') + r.name + (r.service ? ' (' + r.service + ')' : '')));
                });
                row.appendChild(ul);
            }
            wrap.appendChild(row);
        });
        return wrap;
    }

    function openSlotsLine(d) {
        if (d.open_today === null || d.open_today === undefined) return null;
        var n = d.open_today;
        return el('p', 'co-line', n === 0 ? 'No open slots left today.'
            : n + (n === 1 ? ' open slot' : ' open slots') + ' left today.');
    }

    function peso(n) {
        return '\u20B1' + Number(n || 0).toLocaleString('en-PH', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }

    function monthPanel(d, monthLabel) {
        var m = d.month || { treatments: 0, services: [] };
        var p = el('div', 'co-panel co-panel--wide');
        var h = el('div', 'co-panel__head');
        h.appendChild(el('h4', '', 'This Month'));
        h.appendChild(el('span', 'co-muted', monthLabel || ''));
        p.appendChild(h);

        var grid = el('div', 'co-minis co-minis--auto');
        grid.appendChild(miniStat(m.treatments, 'Treatments done'));
        if (d.income) {
            grid.appendChild(miniStat(peso(d.income.today), 'Income today'));
            grid.appendChild(miniStat(peso(d.income.week), 'Income this week'));
        }
        p.appendChild(grid);
        p.appendChild(el('p', 'co-label', 'Top services this month'));
        p.appendChild(serviceChips(m.services));
        return p;
    }

    function summaryCard(d, dateLabel, monthLabel) {
        var card = el('div', 'recent-activity co-summary');
        var head = el('div', 'recent-header');
        var text = el('div', 'recent-header__text');
        text.appendChild(el('h3', '', 'Activity Summary'));
        text.appendChild(el('p', '', 'Today and the next 7 days for ' + d.name));
        head.appendChild(text);
        card.appendChild(head);

        var grid = el('div', 'co-panels');
        var today = d.today || { accepted: 0, pending: 0, patients: 0, services: [] };
        var week = d.week || { accepted: 0, pending: 0, patients: 0, services: [], days: [] };
        grid.appendChild(summaryPanel('Today', dateLabel, today, openSlotsLine(d)));
        grid.appendChild(summaryPanel('Next 7 Days', week.range_label || '', week, weekDays(week)));
        grid.appendChild(monthPanel(d, monthLabel));
        card.appendChild(grid);
        return card;
    }

    function upNext(d) {
        var box = el('div', 'co-next');
        box.appendChild(icon('schedule', 'co-next__icon'));
        var txt = el('div', 'co-next__text');
        txt.appendChild(el('span', 'co-next__label', 'Up next'));
        var n = d.up_next;
        if (n) {
            var line = n.name + (n.service ? ' - ' + n.service : '');
            txt.appendChild(el('strong', '', line));
            var when = (n.is_today ? 'Today' : n.day_label) + (n.time ? ', ' + n.time : '');
            if (n.is_today && d.left_today) when += ' (' + d.left_today + ' left today)';
            txt.appendChild(el('span', 'co-next__when', when));
        } else {
            txt.appendChild(el('strong', '', 'Nothing coming up in the next 7 days'));
        }
        box.appendChild(txt);
        return box;
    }

    // Clinic-wide items that are not per dentist; the bar is left out when empty.
    function notices(n) {
        if (!n) return null;
        var items = [];
        if (n.unread_messages > 0) {
            var a = el('a', 'co-notice');
            a.href = '#section-messages';
            a.addEventListener('click', function (e) { e.preventDefault(); showSection('messages'); });
            a.appendChild(icon('mark_email_unread'));
            a.appendChild(el('span', '', n.unread_messages + (n.unread_messages === 1 ? ' unread message' : ' unread messages')));
            items.push(a);
        }
        if (n.closed_days && n.closed_days.length) {
            var c = el('a', 'co-notice co-notice--warn');
            c.href = '#section-doctorscalendar';
            c.addEventListener('click', function (e) { e.preventDefault(); showSection('doctorscalendar'); });
            c.appendChild(icon('event_busy'));
            var parts = n.closed_days.map(function (x) {
                var what = x.full_day ? 'closed' : x.partial + ' slot' + (x.partial === 1 ? '' : 's') + ' blocked';
                return x.label + ' (' + what + (x.reason ? ': ' + x.reason : '') + ')';
            });
            c.appendChild(el('span', '', 'Coming up: ' + parts.join(', ')));
            items.push(c);
        }
        var b = n.backup;
        if (b && (b.stale || b.error)) {
            var w = el('a', 'co-notice co-notice--warn');
            w.href = '#section-mypatients';
            w.addEventListener('click', function (e) { e.preventDefault(); showSection('mypatients'); });
            w.appendChild(icon('cloud_off'));
            var msg = b.error ? 'The last automatic backup failed. Please check it.'
                : !b.last_ok_at ? 'No backup has been made yet. Open My Patients > Backup.'
                : 'Last backup was ' + b.days_ago + (b.days_ago === 1 ? ' day' : ' days') + ' ago. Open My Patients > Backup.';
            w.appendChild(el('span', '', msg));
            items.push(w);
        }
        if (!items.length) return null;
        var bar = el('div', 'co-notices');
        items.forEach(function (i) { bar.appendChild(i); });
        return bar;
    }

    function dentistBlock(d, greeting, dateLabel, monthLabel, noticeBar) {
        var block = el('section', 'co-dentist');
        block.setAttribute('data-dentist', d.name);

        var banner = el('div', 'co-banner');
        var mark = el('img', 'co-banner__mark');
        mark.src = document.getElementById('coDentists').getAttribute('data-logo') || '';
        mark.alt = '';
        mark.setAttribute('aria-hidden', 'true');
        banner.appendChild(mark);

        var body = el('div', 'co-banner__text');
        body.appendChild(el('p', 'co-greeting', greeting + ','));
        var h = el('h2', 'co-name', d.name);
        if (d.owner) h.appendChild(el('span', 'co-owner', 'Clinic Owner'));
        else h.appendChild(el('span', 'co-owner co-owner--collab', 'Collaborating Dentist'));
        body.appendChild(h);
        body.appendChild(el('p', 'co-sub', 'Schedule today. ' + dateLabel));

        var stats = el('div', 'co-stats');
        stats.appendChild(stat('#section-WeeklyClients', 'WeeklyClients', 'event_available', d.accepted_today, 'Accepted Today'));
        stats.appendChild(stat('#section-appointments', 'appointments', 'hourglass_top', d.pending_requests, 'Pending Requests'));
        stats.appendChild(stat('#section-mypatients', 'mypatients', 'groups', d.total_patients || 0, 'Total Patients'));
        stats.appendChild(stat('#section-reminders', 'reminders', 'notifications_active', d.followups_due || 0, 'Follow-ups This Week'));
        body.appendChild(stats);
        body.appendChild(upNext(d));
        if (noticeBar) body.appendChild(noticeBar);   // clinic notices live inside the banner
        banner.appendChild(body);

        block.appendChild(banner);
        block.appendChild(scheduleCard(d));
        block.appendChild(summaryCard(d, dateLabel, monthLabel));
        return block;
    }

    // One chip per dentist (plus "All dentists") so the page shows one dentist at a time
    // instead of stacking every dentist's banner, schedule and summary.
    function switcher(dentists, onPick) {
        var bar = el('div', 'co-switch');
        bar.setAttribute('role', 'group');
        bar.setAttribute('aria-label', 'Choose a dentist');
        var items = dentists.map(function (d) { return { key: d.name, label: d.name, count: d.accepted_today }; });
        items.push({ key: ALL, label: 'All dentists' });
        items.forEach(function (it) {
            var b = el('button', 'co-pick');
            b.type = 'button';
            b.setAttribute('data-key', it.key);
            b.appendChild(el('span', 'co-pick__name', it.label));
            if (typeof it.count === 'number') {
                var n = el('span', 'co-pick__n', String(it.count));
                n.title = 'Accepted today';
                b.appendChild(n);
            }
            b.addEventListener('click', function () { onPick(it.key); });
            bar.appendChild(b);
        });
        return bar;
    }

    function render(data) {
        var root = document.getElementById('coDentists');
        root.textContent = '';
        var ds = data.dentists || [];
        var blocks = {};
        var bar = null;

        function apply(key) {
            var ok = key === ALL || ds.some(function (d) { return d.name === key; });
            if (!ok) key = ds.length ? ds[0].name : ALL;          // owner is always first
            root.classList.toggle('co-all', key === ALL);
            ds.forEach(function (d) { blocks[d.name].hidden = !(key === ALL || d.name === key); });
            if (bar) {
                Array.prototype.forEach.call(bar.children, function (b) {
                    b.setAttribute('aria-pressed', b.getAttribute('data-key') === key ? 'true' : 'false');
                });
            }
            return key;
        }

        if (ds.length > 1) {
            bar = switcher(ds, function (k) { writeSel(apply(k)); });
            root.appendChild(bar);
        }
        ds.forEach(function (d) {
            // every banner carries the clinic-wide notices, so they show whichever dentist is open
            var blk = dentistBlock(d, localGreeting(), data.date_label, data.month_label, notices(data.notices));
            blocks[d.name] = blk;
            root.appendChild(blk);
        });
        apply(ds.length > 1 ? readSel() : (ds[0] ? ds[0].name : ALL));
    }

    function fail() {
        var root = document.getElementById('coDentists');
        if (root && !lastLoad && !painted) {
            root.textContent = '';
            var box = el('div', 'recent-empty');
            box.appendChild(icon('cloud_off', 'recent-empty__icon'));
            box.appendChild(el('p', '', 'Could not load the clinic overview.'));
            var btn = el('button', '', 'Try again');
            btn.type = 'button';
            btn.addEventListener('click', function () {
                root.textContent = 'Loading dentists...';
                window.loadClinicOverview();
            });
            box.appendChild(btn);
            root.appendChild(box);
        }
    }

    window.loadClinicOverview = function () {
        if (loading) return;
        loading = true;
        // Nothing real on screen yet: repaint from today's last answer right away.
        var holder = document.getElementById('coDentists');
        if (!painted && holder && !holder.querySelector('.co-dentist:not(.co-dentist--skeleton)')) {
            var cached = readCache();
            if (cached) { render(cached); painted = true; }
        }
        var ctrl = window.AbortController ? new AbortController() : null;
        var timer = setTimeout(function () { if (ctrl) ctrl.abort(); }, 30000);
        fetch('/admin/clinic_overview', {
            credentials: 'same-origin',
            signal: ctrl ? ctrl.signal : undefined
        })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (d && d.success) { render(d); painted = true; lastLoad = Date.now(); writeCache(d); } else { fail(); }
            })
            .catch(fail)
            .then(function () { clearTimeout(timer); loading = false; });
    };

    // Called by showSection(): refetch at most once a minute.
    window.clinicOverviewOpened = function () {
        if (Date.now() - lastLoad > 60000) window.loadClinicOverview();
    };

    // Also start on page load when Clinic Overview is the open tab.
    function autoStart() {
        var sec = document.getElementById('section-clinicoverview');
        if (sec && sec.classList.contains('active-section')) window.clinicOverviewOpened();
    }
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', autoStart);
    } else {
        autoStart();
    }
})();