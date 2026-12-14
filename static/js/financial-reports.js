/* Responsive chart sizing for the Financial Reports charts. Chart.js reads font sizes
   and tick limits once, when the chart is built, so these are checked at build time and
   again when the screen crosses a breakpoint (rotate, resize). */
function finIsPhone() { return window.innerWidth <= 640; }
function finTickFont() { return finIsPhone() ? 10.5 : 12; }
function finYTickLimit() { return finIsPhone() ? 5 : 6; }
function finXTickLimit() { return finIsPhone() ? 6 : undefined; }
function finApplyChartSizing(chart) {
    if (!chart || !chart.options || !chart.options.scales) return;
    const x = chart.options.scales.x, y = chart.options.scales.y;
    if (x && x.ticks) { x.ticks.font.size = finTickFont(); x.ticks.maxTicksLimit = finXTickLimit(); }
    if (y && y.ticks) { y.ticks.font.size = finTickFont(); y.ticks.maxTicksLimit = finYTickLimit(); }
    chart.update('none');
}
(function watchFinChartBreakpoint() {
    let wasPhone = finIsPhone(), timer = null;
    window.addEventListener('resize', function () {
        clearTimeout(timer);
        timer = setTimeout(function () {
            const nowPhone = finIsPhone();
            if (nowPhone === wasPhone) return;
            wasPhone = nowPhone;
            if (typeof incomeChartInstance !== 'undefined') finApplyChartSizing(incomeChartInstance);
            if (typeof bracesIncomeChartInstance !== 'undefined') finApplyChartSizing(bracesIncomeChartInstance);
        }, 150);
    });
})();

let bracesFinancialNav = { period: 'today', week: 0, month: null, year: null, canPrev: false, canNext: false, minYear: null, maxYear: null, maxMonth: 12 };
let bracesFinancialChartRequestId = 0;

function loadBracesFinancialChart(period) {
    if (period !== bracesFinancialNav.period) {
        bracesFinancialNav = { period: period, week: 0, month: null, year: null, canPrev: false, canNext: false,
            minYear: bracesFinancialNav.minYear, maxYear: bracesFinancialNav.maxYear, maxMonth: bracesFinancialNav.maxMonth };
    }

    document.querySelectorAll('.braces-period-btn').forEach(btn => {
        btn.classList.remove('active');
        if (btn.dataset.period === period) btn.classList.add('active');
    });

    const query = new URLSearchParams({ period: period, scope: 'braces' });
    if (period === 'weekly') query.set('week', bracesFinancialNav.week);
    if (period === 'monthly' && bracesFinancialNav.month) query.set('month', bracesFinancialNav.month);
    if (period === 'yearly' && bracesFinancialNav.year) query.set('year', bracesFinancialNav.year);

    const requestId = ++bracesFinancialChartRequestId;

    fetch(`/admin/financial_chart_data?${query.toString()}`)
        .then(response => response.json())
        .then(data => {
            if (requestId !== bracesFinancialChartRequestId) return;
            if (data.success) {
                updateBracesIncomeChart(data.labels, data.data, data.chart_type);
                updateBracesFinancialCards(data.total_income, data.total_outstanding, data.unpaid_procedures);

                bracesFinancialNav.week = data.week || 0;
                bracesFinancialNav.month = data.month || null;
                bracesFinancialNav.year = data.year || null;
                bracesFinancialNav.canPrev = !!data.can_prev;
                bracesFinancialNav.canNext = !!data.can_next;
                bracesFinancialNav.minYear = data.min_year;
                bracesFinancialNav.maxYear = data.max_year;
                bracesFinancialNav.maxMonth = data.max_month;
                renderBracesFinancialNav(period, data.range_label);
            }
        })
        .catch(err => console.error('Failed to load braces financial chart:', err));
}

function renderBracesFinancialNav(period, rangeLabel) {
    const nav = document.getElementById('bracesFinancialNav');
    if (!nav) return;
    const hasPicker = period === 'weekly' || period === 'monthly' || period === 'yearly';
    nav.style.display = hasPicker ? 'flex' : 'none';
    if (!hasPicker) return;
    document.getElementById('bracesFinNavLabel').textContent = rangeLabel || '';
    document.getElementById('bracesFinNavPrev').disabled = !bracesFinancialNav.canPrev;
    document.getElementById('bracesFinNavNext').disabled = !bracesFinancialNav.canNext;

    const label = document.getElementById('bracesFinNavLabel');
    const monthSel = document.getElementById('bracesFinMonthSel');
    const yearSel = document.getElementById('bracesFinYearSel');
    const showYear = period === 'monthly' || period === 'yearly';
    const showMonth = period === 'monthly';
    label.style.display = (showYear || showMonth) ? 'none' : '';
    setFinNavVisible(monthSel, showMonth);
    setFinNavVisible(yearSel, showYear);

    if (showYear && bracesFinancialNav.minYear != null) {
        const selYear = period === 'monthly'
            ? Number((bracesFinancialNav.month || '').split('-')[0])
            : bracesFinancialNav.year;
        yearSel.innerHTML = '';
        for (let y = bracesFinancialNav.maxYear; y >= bracesFinancialNav.minYear; y--) {
            const opt = document.createElement('option');
            opt.value = y;
            opt.textContent = y;
            if (y === selYear) opt.selected = true;
            yearSel.appendChild(opt);
        }
    }
    if (showMonth) {
        const parts = (bracesFinancialNav.month || '').split('-');
        const selYear = Number(parts[0]);
        const selMonth = Number(parts[1]);
        monthSel.innerHTML = '';
        FIN_MONTH_NAMES.forEach(function (name, idx) {
            const opt = document.createElement('option');
            opt.value = idx + 1;
            opt.textContent = name;
            if (selYear === bracesFinancialNav.maxYear && idx + 1 > bracesFinancialNav.maxMonth) opt.disabled = true;
            if (idx + 1 === selMonth) opt.selected = true;
            monthSel.appendChild(opt);
        });
    }
}

function bracesFinancialNavPick() {
    const n = bracesFinancialNav;
    const yearSel = document.getElementById('bracesFinYearSel');
    const monthSel = document.getElementById('bracesFinMonthSel');
    if (n.period === 'yearly') {
        n.year = Number(yearSel.value);
    } else if (n.period === 'monthly') {
        const y = Number(yearSel.value);
        let m = Number(monthSel.value);
        if (y === n.maxYear && m > n.maxMonth) m = n.maxMonth;
        n.month = y + '-' + String(m).padStart(2, '0');
    } else {
        return;
    }
    loadBracesFinancialChart(n.period);
}

function bracesFinancialNavStep(dir) {
    const n = bracesFinancialNav;
    if ((dir < 0 && !n.canPrev) || (dir > 0 && !n.canNext)) return;

    if (n.period === 'weekly') {
        n.week = Math.max(0, n.week - dir);
    } else if (n.period === 'monthly' && n.month) {
        const parts = n.month.split('-');
        const d = new Date(Number(parts[0]), Number(parts[1]) - 1 + dir, 1);
        n.month = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0');
    } else if (n.period === 'yearly' && n.year) {
        n.year = n.year + dir;
    } else {
        return;
    }
    loadBracesFinancialChart(n.period);
}

function updateBracesFinancialCards(totalIncome, totalOutstanding, unpaidProcedures) {
    const incomeEl = document.getElementById('bracesTotalIncome');
    const outstandingEl = document.getElementById('bracesTotalOutstanding');
    const unpaidEl = document.getElementById('bracesUnpaidProcedures');

    if (incomeEl && typeof totalIncome === 'number') {
        incomeEl.textContent = '₱' + totalIncome.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    if (outstandingEl && typeof totalOutstanding === 'number') {
        outstandingEl.textContent = '₱' + totalOutstanding.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    if (unpaidEl && typeof unpaidProcedures === 'number') {
        unpaidEl.textContent = unpaidProcedures;
    }
}

let bracesIncomeChartInstance = null;
function updateBracesIncomeChart(labels, dataValues, chartType) {
    const canvas = document.getElementById('bracesIncomeChart');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');

    if (bracesIncomeChartInstance) {
        bracesIncomeChartInstance.destroy();
    }

    const isDark = document.body.classList.contains('dark-mode');
    const lineColor = '#42A5F6';
    const axisColor = isDark ? '#cbd5e1' : '#475569';
    const gridColor = isDark ? 'rgba(255,255,255,0.10)' : 'rgba(15,23,42,0.07)';
    const isBar = chartType === 'bar';

    function pesoTick(value) {
        const abs = Math.abs(value);
        if (abs >= 1000000) return '₱' + (value / 1000000).toFixed(abs >= 10000000 ? 0 : 1) + 'M';
        if (abs >= 1000) return '₱' + Math.round(value / 1000) + 'K';
        return '₱' + value.toLocaleString(undefined, { maximumFractionDigits: 0 });
    }
    function pesoFull(value) {
        const n = Number(value) || 0;
        return '₱' + n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }

    const tooltipStyle = {
        backgroundColor: isDark ? '#0b1220' : '#1e293b',
        titleColor: '#ffffff',
        bodyColor: '#e2e8f0',
        borderColor: 'rgba(255,255,255,0.14)',
        borderWidth: 1,
        padding: 12,
        cornerRadius: 10,
        displayColors: true,
        boxPadding: 6,
        titleFont: { family: 'Kumbh Sans', size: 13, weight: '700' },
        bodyFont: { family: 'Kumbh Sans', size: 12 }
    };

    bracesIncomeChartInstance = new Chart(ctx, {
        type: isBar ? 'bar' : 'line',
        data: {
            labels: labels,
            datasets: [{
                label: 'Braces Revenue',
                data: dataValues,
                borderColor: lineColor,
                backgroundColor: function (c) {
                    const chart = c.chart;
                    const area = chart.chartArea;
                    if (!area) return isDark ? 'rgba(66,165,246,0.28)' : 'rgba(66,165,246,0.16)';
                    const g = chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
                    if (isBar) {
                        g.addColorStop(0, 'rgba(66,165,246,0.95)');
                        g.addColorStop(1, 'rgba(66,165,246,0.45)');
                    } else {
                        g.addColorStop(0, 'rgba(66,165,246,0.38)');
                        g.addColorStop(1, 'rgba(66,165,246,0.02)');
                    }
                    return g;
                },
                fill: true,
                tension: 0.4,
                cubicInterpolationMode: 'monotone',
                borderRadius: isBar ? 8 : 0,
                borderSkipped: false,
                borderWidth: isBar ? 0 : 2.5,
                maxBarThickness: 56,
                pointRadius: labels.length > 20 ? 0 : 4,
                pointHoverRadius: 7,
                pointBackgroundColor: isDark ? '#0f172a' : '#ffffff',
                pointBorderColor: lineColor,
                pointBorderWidth: 2,
                pointHoverBorderWidth: 3,
                pointHoverBackgroundColor: '#ffffff'
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            scales: {
                y: {
                    beginAtZero: true,
                    ticks: {
                        color: axisColor,
                        font: { family: 'Kumbh Sans', size: finTickFont() },
                        callback: pesoTick,
                        maxTicksLimit: finYTickLimit()
                    },
                    grid: {
                        color: gridColor,
                        drawTicks: false,
                        borderDash: [4, 4],
                        lineWidth: 0
                    },
                    border: { display: false }
                },
                x: {
                    ticks: {
                        color: axisColor,
                        font: { family: 'Kumbh Sans', size: finTickFont(), weight: '600' },
                        maxRotation: 0,
                        autoSkipPadding: finIsPhone() ? 16 : 12,
                        maxTicksLimit: finXTickLimit()
                    },
                    grid: { display: false },
                    border: { color: isDark ? 'rgba(255,255,255,0.14)' : 'rgba(15,23,42,0.12)' }
                }
            },
            plugins: {
                legend: { display: false },
                tooltip: Object.assign({}, tooltipStyle, {
                    callbacks: {
                        title: function (items) { return items[0].label; },
                        label: function (item) { return pesoFull(item.raw); }
                    }
                })
            },
            animation: { duration: 1200, easing: 'easeOutQuart' }
        }
    });
}
        let incomeChartInstance = null; // Store chart instance to destroy/update it

        // Shared state for whatever period is currently on screen -- read by
        // downloadFinancialReportPDF() so the report always matches the view,
        // without a separate fetch. Seeded from the server-rendered (all-time)
        // values, then kept in sync by loadFinancialChart() on every period switch.
        let financialReportState = { period: 'today', totalIncome: 0, totalOutstanding: 0, unpaidProcedures: 0 };
        (function seedFinancialReportState() {
            try {
                const raw = document.getElementById('financial-report-data');
                if (raw) financialReportState = Object.assign(financialReportState, JSON.parse(raw.textContent || '{}'));
            } catch (e) {
                console.warn('Financial report data seed failed', e);
            }
        })();

        // Which week / month / year is on screen for the Weekly, Monthly and
        // Yearly views. null month / year means "the current one".
let financialNav = { period: 'today', week: 0, month: null, year: null, canPrev: false, canNext: false, minYear: null, maxYear: null, maxMonth: 12 };
let financialChartRequestId = 0; // so a slow, older response can't overwrite a newer one
// Procedure picked in the dropdown above the cards ('' = all procedures; orthodontic braces are
// never part of this report, they have their own section). Lower-cased key + display name.
let financialProcedure = '';
let financialProcedureName = '';

// Same picker state for the dashboard procedure charts (Procedures Performed,
// Revenue by Procedure): week / month / year selection with prev-next stepping.
let procNav = { period: 'overall', week: 0, month: null, year: null, canPrev: false, canNext: false, minYear: null, maxYear: null, maxMonth: 12 };
let procChartRequestId = 0;

        function loadFinancialChart(period) {
            // Switching to a different period button starts at the current
            // week / month / year. Reloading the SAME period (e.g. the
            // light/dark theme toggle) keeps whatever was selected.
            if (period !== financialNav.period) {
                financialNav = { period: period, week: 0, month: null, year: null, canPrev: false, canNext: false,
                    minYear: financialNav.minYear, maxYear: financialNav.maxYear, maxMonth: financialNav.maxMonth };
            }

            // Update active button state
            document.querySelectorAll('.period-btn').forEach(btn => {
                btn.classList.remove('active');
                if (btn.dataset.period === period) btn.classList.add('active');
            });

            const query = new URLSearchParams({ period: period });
            if (period === 'weekly') query.set('week', financialNav.week);
            if (period === 'monthly' && financialNav.month) query.set('month', financialNav.month);
            if (period === 'yearly' && financialNav.year) query.set('year', financialNav.year);
            if (financialProcedure) query.set('procedure', financialProcedure);

            const requestId = ++financialChartRequestId;

            fetch(`/admin/financial_chart_data?${query.toString()}`)
                .then(response => response.json())
                .then(data => {
                    if (requestId !== financialChartRequestId) return; // a newer request is in flight
                    if (data.success) {
                        if (renderFinProcedureOptions(data.procedure_options)) {
                            // The picked procedure has no records any more: show all procedures.
                            loadFinancialChart(period);
                            return;
                        }
                        updateIncomeChart(data.labels, data.data, data.chart_type);
                        updateFinancialCards(data.total_income, data.total_outstanding, data.unpaid_procedures);

                        // Remember what the server actually resolved (it clamps
                        // out-of-range picks), then redraw the picker.
                        financialNav.week = data.week || 0;
                        financialNav.month = data.month || null;
                        financialNav.year = data.year || null;
                        financialNav.canPrev = !!data.can_prev;
                        financialNav.canNext = !!data.can_next;
                        financialNav.minYear = data.min_year;
                        financialNav.maxYear = data.max_year;
                        financialNav.maxMonth = data.max_month;
                        renderFinancialNav(period, data.range_label);

                        financialReportState = {
                            period: period,
                            totalIncome: data.total_income,
                            totalOutstanding: data.total_outstanding,
                            unpaidProcedures: data.unpaid_procedures,
                            rangeLabel: data.range_label || '',
                            asOfLabel: data.as_of_label || '',
                            procedureLabel: financialProcedure ? financialProcedureName : '',
                            selection: period === 'monthly' ? (data.month || '')
                                : period === 'yearly' ? String(data.year || '')
                                : period === 'weekly' ? (data.week ? 'week-' + data.week + '-back' : '')
                                : ''
                        };
                    }
                })
                .catch(err => console.error('Failed to load financial chart:', err));
        }

        // ---- Procedure dropdown (cards + Income Trend, braces excluded) ----
        function setFinProcLabel() {
            const label = document.getElementById('finProcLabel');
            const dd = document.getElementById('finProcDropdown');
            if (label) label.textContent = financialProcedure ? financialProcedureName : 'All procedures';
            if (dd) dd.classList.toggle('is-filtered', !!financialProcedure);
        }

        function markFinProcSelected() {
            const panel = document.getElementById('finProcPanel');
            if (!panel) return;
            panel.querySelectorAll('.fin-proc-option').forEach(function (b) {
                const on = b.getAttribute('data-value') === financialProcedure;
                b.classList.toggle('is-selected', on);
                b.setAttribute('aria-selected', on ? 'true' : 'false');
            });
        }

        // Rebuilds the list from the server's procedure_options, so only procedures that really
        // have records are offered. Returns true when the picked procedure no longer exists and
        // the selection had to be reset.
        function renderFinProcedureOptions(options) {
            const panel = document.getElementById('finProcPanel');
            if (!panel || !Array.isArray(options)) return false;

            let reset = false;
            if (financialProcedure && !options.some(function (o) { return String(o.name).toLowerCase() === financialProcedure; })) {
                financialProcedure = '';
                financialProcedureName = '';
                reset = true;
            }

            panel.textContent = '';
            function addOption(value, text) {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'fin-proc-option';
                btn.setAttribute('role', 'option');
                btn.setAttribute('data-value', value);
                const name = document.createElement('span');
                name.className = 'fin-proc-option-name';
                name.textContent = text;
                const check = document.createElement('span');
                check.className = 'material-symbols-rounded fin-proc-check';
                check.setAttribute('aria-hidden', 'true');
                check.textContent = 'check';
                btn.appendChild(name);
                btn.appendChild(check);
                btn.addEventListener('click', function () { selectFinProcedure(value, text); });
                panel.appendChild(btn);
            }
            addOption('', 'All procedures');
            if (options.length) {
                const divider = document.createElement('div');
                divider.className = 'fin-proc-divider';
                divider.setAttribute('role', 'separator');
                panel.appendChild(divider);
            }
            options.forEach(function (o) { addOption(String(o.name).toLowerCase(), String(o.name)); });

            markFinProcSelected();
            setFinProcLabel();
            return reset;
        }

        function selectFinProcedure(value, name) {
            closeFinProcDropdown();
            if (value === financialProcedure) return;
            financialProcedure = value;
            financialProcedureName = value ? name : '';
            setFinProcLabel();
            markFinProcSelected();
            // Same period, so a week / month / year the admin stepped to stays selected.
            loadFinancialChart(financialNav.period);
        }

        function toggleFinProcDropdown() {
            const dd = document.getElementById('finProcDropdown');
            const trigger = document.getElementById('finProcTrigger');
            if (!dd || !trigger) return;
            const open = dd.classList.toggle('is-open');
            trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
            if (open) {
                const pick = dd.querySelector('.fin-proc-option.is-selected') || dd.querySelector('.fin-proc-option');
                if (pick) { pick.focus({ preventScroll: true }); pick.scrollIntoView({ block: 'nearest' }); }
            }
        }

        function closeFinProcDropdown() {
            const dd = document.getElementById('finProcDropdown');
            const trigger = document.getElementById('finProcTrigger');
            if (dd) dd.classList.remove('is-open');
            if (trigger) trigger.setAttribute('aria-expanded', 'false');
        }

        document.addEventListener('click', function (e) {
            const dd = document.getElementById('finProcDropdown');
            if (dd && !dd.contains(e.target)) closeFinProcDropdown();
        });

        document.addEventListener('keydown', function (e) {
            const dd = document.getElementById('finProcDropdown');
            if (!dd) return;
            const isOpen = dd.classList.contains('is-open');
            if (e.key === 'Escape' && isOpen) {
                closeFinProcDropdown();
                const t = document.getElementById('finProcTrigger');
                if (t) t.focus();
                return;
            }
            if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && dd.contains(document.activeElement)) {
                e.preventDefault();
                if (!isOpen) { toggleFinProcDropdown(); return; }
                const opts = Array.from(dd.querySelectorAll('.fin-proc-option'));
                if (!opts.length) return;
                let i = opts.indexOf(document.activeElement);
                i = e.key === 'ArrowDown' ? Math.min(opts.length - 1, i + 1) : Math.max(0, i - 1);
                opts[i].focus();
            }
        });

        // Shows the  < label >  picker for Weekly / Monthly / Yearly only.
        function renderFinancialNav(period, rangeLabel) {
            const nav = document.getElementById('financialNav');
            if (!nav) return;
            const hasPicker = period === 'weekly' || period === 'monthly' || period === 'yearly';
            nav.style.display = hasPicker ? 'flex' : 'none';
            if (!hasPicker) return;
            document.getElementById('finNavLabel').textContent = rangeLabel || '';
            document.getElementById('finNavPrev').disabled = !financialNav.canPrev;
            document.getElementById('finNavNext').disabled = !financialNav.canNext;

            // Weekly shows the text label; Monthly shows Month + Year
            // dropdowns; Yearly shows a Year dropdown.
            const label = document.getElementById('finNavLabel');
            const monthSel = document.getElementById('finMonthSel');
            const yearSel = document.getElementById('finYearSel');
            const showYear = period === 'monthly' || period === 'yearly';
            const showMonth = period === 'monthly';
            label.style.display = (showYear || showMonth) ? 'none' : '';
            setFinNavVisible(monthSel, showMonth);
            setFinNavVisible(yearSel, showYear);

            if (showYear && financialNav.minYear != null) {
                const selYear = period === 'monthly'
                    ? Number((financialNav.month || '').split('-')[0])
                    : financialNav.year;
                yearSel.innerHTML = '';
                for (let y = financialNav.maxYear; y >= financialNav.minYear; y--) { // newest first
                    const opt = document.createElement('option');
                    opt.value = y;
                    opt.textContent = y;
                    if (y === selYear) opt.selected = true;
                    yearSel.appendChild(opt);
                }
            }
            if (showMonth) {
                const parts = (financialNav.month || '').split('-');
                const selYear = Number(parts[0]);
                const selMonth = Number(parts[1]);
                monthSel.innerHTML = '';
                FIN_MONTH_NAMES.forEach(function (name, idx) {
                    const opt = document.createElement('option');
                    opt.value = idx + 1;
                    opt.textContent = name;
                    // months that haven't happened yet can't be picked
                    if (selYear === financialNav.maxYear && idx + 1 > financialNav.maxMonth) opt.disabled = true;
                    if (idx + 1 === selMonth) opt.selected = true;
                    monthSel.appendChild(opt);
                });
            }
        }

        const FIN_MONTH_NAMES = ['January', 'February', 'March', 'April', 'May', 'June',
            'July', 'August', 'September', 'October', 'November', 'December'];

        // Show/hide a stepper dropdown. The Month/Year <select>s ship with an inline
        // "display:none" AND are wrapped in the shared .adm-select listbox
        // (app-shell-and-modals.js). Hiding needs to clear both: dropping only the
        // inline style leaves the <select> hidden inside a visible wrapper, and
        // dropping only the wrapper leaves an empty div in the row.
        function setFinNavVisible(select, visible) {
            if (!select) return;
            select.style.display = visible ? '' : 'none';
            const wrapper = select.closest('.adm-select');
            if (wrapper) wrapper.style.display = visible ? '' : 'none';
        }

        // Called when the Month or Year dropdown changes.
        function financialNavPick() {
            const n = financialNav;
            const yearSel = document.getElementById('finYearSel');
            const monthSel = document.getElementById('finMonthSel');
            if (n.period === 'yearly') {
                n.year = Number(yearSel.value);
            } else if (n.period === 'monthly') {
                const y = Number(yearSel.value);
                let m = Number(monthSel.value);
                // picking the current year while on a later month snaps to the latest valid month
                if (y === n.maxYear && m > n.maxMonth) m = n.maxMonth;
                n.month = y + '-' + String(m).padStart(2, '0');
            } else {
                return;
            }
            loadFinancialChart(n.period);
        }

        // dir = -1 goes to the previous week / month / year, +1 to the next.
        function financialNavStep(dir) {
            const n = financialNav;
            if ((dir < 0 && !n.canPrev) || (dir > 0 && !n.canNext)) return;

            if (n.period === 'weekly') {
                n.week = Math.max(0, n.week - dir); // "previous" = further back in time
            } else if (n.period === 'monthly' && n.month) {
                const parts = n.month.split('-');
                const d = new Date(Number(parts[0]), Number(parts[1]) - 1 + dir, 1);
                n.month = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0');
            } else if (n.period === 'yearly' && n.year) {
                n.year = n.year + dir;
            } else {
                return;
            }
            loadFinancialChart(n.period);
        }

        // --- Dashboard procedure chart picker (mirrors financialNav) ---

        // Shows the prev/next + month/year picker for Weekly / Monthly / Yearly.
        function renderProcNav(period, rangeLabel) {
            const nav = document.getElementById('procNav');
            if (!nav) return;
            const hasPicker = period === 'weekly' || period === 'monthly' || period === 'yearly';
            nav.style.display = hasPicker ? 'flex' : 'none';
            if (!hasPicker) return;
            document.getElementById('procNavLabel').textContent = rangeLabel || '';
            document.getElementById('procNavPrev').disabled = !procNav.canPrev;
            document.getElementById('procNavNext').disabled = !procNav.canNext;

            const label = document.getElementById('procNavLabel');
            const monthSel = document.getElementById('procMonthSel');
            const yearSel = document.getElementById('procYearSel');
            const showYear = period === 'monthly' || period === 'yearly';
            const showMonth = period === 'monthly';
            label.style.display = (showYear || showMonth) ? 'none' : '';
            setProcNavVisible(monthSel, showMonth);
            setProcNavVisible(yearSel, showYear);

            if (showYear && procNav.minYear != null) {
                const selYear = period === 'monthly'
                    ? Number((procNav.month || '').split('-')[0])
                    : procNav.year;
                yearSel.innerHTML = '';
                for (let y = procNav.maxYear; y >= procNav.minYear; y--) {
                    const opt = document.createElement('option');
                    opt.value = y;
                    opt.textContent = y;
                    if (y === selYear) opt.selected = true;
                    yearSel.appendChild(opt);
                }
            }
            if (showMonth) {
                const parts = (procNav.month || '').split('-');
                const selYear = Number(parts[0]);
                const selMonth = Number(parts[1]);
                monthSel.innerHTML = '';
                FIN_MONTH_NAMES.forEach(function (name, idx) {
                    const opt = document.createElement('option');
                    opt.value = idx + 1;
                    opt.textContent = name;
                    if (selYear === procNav.maxYear && idx + 1 > procNav.maxMonth) opt.disabled = true;
                    if (idx + 1 === selMonth) opt.selected = true;
                    monthSel.appendChild(opt);
                });
            }
        }

        // Show/hide a stepper dropdown. Same pattern as setFinNavVisible.
        function setProcNavVisible(select, visible) {
            if (!select) return;
            select.style.display = visible ? '' : 'none';
            const wrapper = select.closest('.adm-select');
            if (wrapper) wrapper.style.display = visible ? '' : 'none';
        }

        // Called when the Month or Year dropdown changes.
        function procNavPick() {
            const n = procNav;
            const yearSel = document.getElementById('procYearSel');
            const monthSel = document.getElementById('procMonthSel');
            if (n.period === 'yearly') {
                n.year = Number(yearSel.value);
            } else if (n.period === 'monthly') {
                const y = Number(yearSel.value);
                let m = Number(monthSel.value);
                if (y === n.maxYear && m > n.maxMonth) m = n.maxMonth;
                n.month = y + '-' + String(m).padStart(2, '0');
            } else {
                return;
            }
            loadProcedureCharts(n.period);
        }

        // dir = -1 goes to the previous week / month / year, +1 to the next.
        function procNavStep(dir) {
            const n = procNav;
            if ((dir < 0 && !n.canPrev) || (dir > 0 && !n.canNext)) return;

            if (n.period === 'weekly') {
                n.week = Math.max(0, n.week - dir);
            } else if (n.period === 'monthly' && n.month) {
                const parts = n.month.split('-');
                const d = new Date(Number(parts[0]), Number(parts[1]) - 1 + dir, 1);
                n.month = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0');
            } else if (n.period === 'yearly' && n.year) {
                n.year = n.year + dir;
            } else {
                return;
            }
            loadProcedureCharts(n.period);
        }

        function updateFinancialCards(totalIncome, totalOutstanding, unpaidProcedures) {
            const incomeEl = document.getElementById('finTotalIncome');
            const outstandingEl = document.getElementById('finTotalOutstanding');
            const unpaidEl = document.getElementById('finUnpaidProcedures');

            if (incomeEl && typeof totalIncome === 'number') {
                incomeEl.textContent = '₱' + totalIncome.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
            }
            if (outstandingEl && typeof totalOutstanding === 'number') {
                outstandingEl.textContent = '₱' + totalOutstanding.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
            }
            if (unpaidEl && typeof unpaidProcedures === 'number') {
                unpaidEl.textContent = unpaidProcedures;
            }
        }

        function updateIncomeChart(labels, dataValues, chartType) {
            const canvas = document.getElementById('incomeChart');
            if (!canvas) return;
            const ctx = canvas.getContext('2d');

            if (incomeChartInstance) {
                incomeChartInstance.destroy();
            }

            const isDark = document.body.classList.contains('dark-mode');
            const lineColor = '#42A5F6';
            const axisColor = isDark ? '#cbd5e1' : '#475569';
            const gridColor = isDark ? 'rgba(255,255,255,0.10)' : 'rgba(15,23,42,0.07)';

            // Overall (one point per year) reads better as bars; everything
            // else is the same line chart as before.
            const isBar = chartType === 'bar';

            /* Axis ticks used to print the raw number with a peso sign, so a
               ₱1,200,000 total rendered as "₱1200000" and ate the width of the
               axis. Compact form keeps the unit visible and the tick short:
               1.2M / 250K / 900. */
            function pesoTick(value) {
                const abs = Math.abs(value);
                if (abs >= 1000000) return '₱' + (value / 1000000).toFixed(abs >= 10000000 ? 0 : 1) + 'M';
                if (abs >= 1000) return '₱' + Math.round(value / 1000) + 'K';
                return '₱' + value.toLocaleString(undefined, { maximumFractionDigits: 0 });
            }

            function pesoFull(value) {
                const n = Number(value) || 0;
                return '₱' + n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
            }

            const tooltipStyle = {
                backgroundColor: isDark ? '#0b1220' : '#1e293b',
                titleColor: '#ffffff',
                bodyColor: '#e2e8f0',
                borderColor: 'rgba(255,255,255,0.14)',
                borderWidth: 1,
                padding: 12,
                cornerRadius: 10,
                displayColors: true,
                boxPadding: 6,
                titleFont: { family: 'Kumbh Sans', size: 13, weight: '700' },
                bodyFont: { family: 'Kumbh Sans', size: 12 }
            };

            incomeChartInstance = new Chart(ctx, {
                type: isBar ? 'bar' : 'line',
                data: {
                    labels: labels,
                    datasets: [{
                        label: 'Revenue',
                        data: dataValues,
                        borderColor: lineColor,
                        /* Vertical gradient under the line, measured against the
                           real chart area. Flat rgba() looked like a default
                           Chart.js sample. */
                        backgroundColor: function (c) {
                            const chart = c.chart;
                            const area = chart.chartArea;
                            if (!area) return isDark ? 'rgba(66,165,246,0.28)' : 'rgba(66,165,246,0.16)';
                            const g = chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
                            if (isBar) {
                                g.addColorStop(0, 'rgba(66,165,246,0.95)');
                                g.addColorStop(1, 'rgba(66,165,246,0.45)');
                            } else {
                                g.addColorStop(0, 'rgba(66,165,246,0.38)');
                                g.addColorStop(1, 'rgba(66,165,246,0.02)');
                            }
                            return g;
                        },
                        fill: true,
                        tension: 0.4,
                        cubicInterpolationMode: 'monotone',
                        borderRadius: isBar ? 8 : 0,
                        borderSkipped: false,
                        borderWidth: isBar ? 0 : 2.5,
                        maxBarThickness: 56,
                        /* Points were invisible at 3px on a busy week axis. */
                        pointRadius: labels.length > 20 ? 0 : 4,
                        pointHoverRadius: 7,
                        pointBackgroundColor: isDark ? '#0f172a' : '#ffffff',
                        pointBorderColor: lineColor,
                        pointBorderWidth: 2,
                        pointHoverBorderWidth: 3,
                        pointHoverBackgroundColor: '#ffffff'
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    interaction: { mode: 'index', intersect: false },
                    scales: {
                        y: {
                            beginAtZero: true,
                            ticks: {
                                color: axisColor,
                                font: { family: 'Kumbh Sans', size: finTickFont() },
                                callback: pesoTick,
                                maxTicksLimit: finYTickLimit()
                            },
                            grid: {
                                color: gridColor,
                                drawTicks: false,
                                /* Dashed value grid reads lighter than the solid
                                   default and stops competing with the line. */
                                borderDash: [4, 4],
                                lineWidth: 0
                            },
                            border: { display: false }
                        },
                        x: {
                            ticks: {
                                color: axisColor,
                                font: { family: 'Kumbh Sans', size: finTickFont(), weight: '600' },
                                maxRotation: 0,
                                autoSkipPadding: finIsPhone() ? 16 : 12,
                                maxTicksLimit: finXTickLimit()
                            },
                            grid: { display: false },
                            border: { color: isDark ? 'rgba(255,255,255,0.14)' : 'rgba(15,23,42,0.12)' }
                        }
                    },
                    plugins: {
                        /* One dataset: the legend was just a repeated label. */
                        legend: { display: false },
                        tooltip: Object.assign({}, tooltipStyle, {
                            callbacks: {
                                title: function (items) { return items[0].label; },
                                label: function (item) { return pesoFull(item.raw); }
                            }
                        })
                    },
                    animation: { duration: 1200, easing: 'easeOutQuart' }
                }
            });
        }

        // --- Procedure Charts ---
        let procCountChartInstance = null;
        let procRevenueChartInstance = null;

        function loadProcedureCharts(period) {
            // Switching to a different period button starts at the current
            // week / month / year. Reloading the SAME period keeps the pick.
            if (period !== procNav.period) {
                procNav = { period: period, week: 0, month: null, year: null, canPrev: false, canNext: false,
                    minYear: procNav.minYear, maxYear: procNav.maxYear, maxMonth: procNav.maxMonth };
            }

            // Update active button state for procedure buttons
            document.querySelectorAll('.proc-period-btn').forEach(btn => {
                btn.classList.remove('active');
                if (btn.dataset.period === period) btn.classList.add('active');
            });

            const query = new URLSearchParams({ period: period });
            if (period === 'weekly') query.set('week', procNav.week);
            if (period === 'monthly' && procNav.month) query.set('month', procNav.month);
            if (period === 'yearly' && procNav.year) query.set('year', procNav.year);

            const requestId = ++procChartRequestId;

            fetch(`/admin/procedure_chart_data?${query.toString()}`)
                .then(response => response.json())
                .then(data => {
                    if (requestId !== procChartRequestId) return; // a newer request is in flight
                    if (data.success) {
                        updateBarChart('procedureCountChart', data.counts.labels, data.counts.data, 'Count', procCountChartInstance, (instance) => procCountChartInstance = instance, '#64B5F6');
                        updateBarChart('procedureRevenueChart', data.revenue.labels, data.revenue.data, 'Revenue (₱)', procRevenueChartInstance, (instance) => procRevenueChartInstance = instance, '#42A5F6');

                        // Remember what the server resolved, then redraw the picker.
                        procNav.week = data.week || 0;
                        procNav.month = data.month || null;
                        procNav.year = data.year || null;
                        procNav.canPrev = !!data.can_prev;
                        procNav.canNext = !!data.can_next;
                        procNav.minYear = data.min_year;
                        procNav.maxYear = data.max_year;
                        procNav.maxMonth = data.max_month;
                        renderProcNav(period, data.range_label);
                    }
                })
                .catch(err => console.error('Failed to load procedure charts:', err));
        }

        /* Mix a hex colour toward white. Used for the bar gradient's light end. */
        function tintHex(hex, amount) {
            const m = /^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(String(hex || '').trim());
            if (!m) return hex;
            const ch = [1, 2, 3].map((i) => {
                const v = parseInt(m[i], 16);
                return Math.round(v + (255 - v) * amount);
            });
            return 'rgb(' + ch.join(',') + ')';
        }

        /* Horizontal bar chart shared by the two procedure charts on the
           Dashboard (Procedures Performed, Revenue by Procedure).

           This was the only chart on the page still using Chart.js defaults:
           square bars, no font set, no animation, aspect ratio left on, and a
           one-entry legend. It now matches the house style used by the urgency
           bar and the income chart - 8px rounded bars with no skipped edge,
           Kumbh Sans throughout, maintainAspectRatio off so the fixed-height
           .chart-wrapper actually governs the size, a left-to-right gradient
           instead of a flat fill, and matching tooltips. */
        function updateBarChart(canvasId, labels, dataValues, labelName, currentInstance, setInstance, barColor) {
            const canvas = document.getElementById(canvasId);
            if (!canvas) return;
            const ctx = canvas.getContext('2d');

            if (currentInstance) {
                currentInstance.destroy();
            }

            const isDark = document.body.classList.contains('dark-mode');
            const resolvedColor = barColor || '#1e40af';
            const textColor = isDark ? '#ffffff' : '#37474f';
            const axisColor = isDark ? '#cbd5e1' : '#475569';
            const gridColor = isDark ? 'rgba(255,255,255,0.12)' : 'rgba(0,0,0,0.05)';
            const isCurrency = /revenue/i.test(labelName);

            /* Procedure names are long and sit on the category axis, so the
               fixed 260px wrapper squeezes them into each other once there are
               more than a handful. Resize to fit the current row count, capped so
               a long tail cannot push the page into a wall of chart. Always
               assigns when it differs, so switching back to a shorter period
               shrinks the card again instead of leaving it stranded tall. */
            const wrapper = canvas.closest('.chart-wrapper');
            if (wrapper) {
                const rows = Math.max(1, (labels || []).length);
                const needed = Math.min(560, Math.max(260, rows * 34 + 48));
                if (wrapper.clientHeight !== needed) wrapper.style.height = needed + 'px';
            }

            const newChart = new Chart(ctx, {
                type: 'bar',
                data: {
                    labels: labels,
                    datasets: [{
                        label: labelName,
                        data: dataValues,
                        /* Procedure charts. Scriptable so the gradient is built against
                           the real chart area once layout is known; falls back to the
                           flat colour before the first draw. */
                        backgroundColor: function (c) {
                            const chart = c.chart;
                            const area = chart.chartArea;
                            if (!area) return resolvedColor;
                            const g = chart.ctx.createLinearGradient(area.left, 0, area.right, 0);
                            g.addColorStop(0, tintHex(resolvedColor, isDark ? 0.34 : 0.22));
                            g.addColorStop(1, resolvedColor);
                            return g;
                        },
                        hoverBackgroundColor: tintHex(resolvedColor, isDark ? 0.5 : 0.36),
                        borderRadius: 8,
                        borderSkipped: false,
                        maxBarThickness: 28
                    }]
                },
                options: {
                    indexAxis: 'y', // Horizontal bar chart
                    responsive: true,
                    maintainAspectRatio: false,
                    scales: {
                        x: {
                            beginAtZero: true,
                            ticks: {
                                color: textColor,
                                font: { family: 'Kumbh Sans', size: 12 },
                                callback: function (value) {
                                    return isCurrency ? '₱' + value.toLocaleString('en-PH') : value;
                                }
                            },
                            grid: { color: gridColor }
                        },
                        y: {
                            ticks: {
                                color: axisColor,
                                font: { family: 'Kumbh Sans', size: 12, weight: '600' },
                                /* Keep long procedure names on one line instead of
                                   wrapping them into overlapping rows. */
                                crossAlign: 'far',
                                maxRotation: 0,
                                autoSkip: false
                            },
                            grid: { display: false }
                        }
                    },
                    plugins: {
                        /* One dataset, so the legend is just noise. */
                        legend: { display: false },
                        tooltip: {
                            backgroundColor: isDark ? '#0b1220' : '#1e293b',
                            titleColor: '#ffffff',
                            bodyColor: '#e2e8f0',
                            borderColor: 'rgba(255,255,255,0.14)',
                            borderWidth: 1,
                            padding: 12,
                            cornerRadius: 10,
                            displayColors: false,
                            titleFont: { family: 'Kumbh Sans', size: 13, weight: '700' },
                            bodyFont: { family: 'Kumbh Sans', size: 12 },
                            callbacks: {
                                label: function (item) {
                                    return isCurrency
                                        ? '₱' + Number(item.raw || 0).toLocaleString('en-PH')
                                        : item.raw + (item.raw === 1 ? ' procedure' : ' procedures');
                                }
                            }
                        }
                    },
                    animation: { duration: 1200, easing: 'easeOutQuart' }
                }
            });
            setInstance(newChart);
        }

document.addEventListener('DOMContentLoaded', function () {
    const prevBtn = document.getElementById('dashboardPatientsPrevBtn');
    const nextBtn = document.getElementById('dashboardPatientsNextBtn');
    if (prevBtn) prevBtn.addEventListener('click', function () {
        if (dashboardPatientsState.page > 1) loadDashboardStats(dashboardNav.period, dashboardPatientsState.page - 1);
    });
    if (nextBtn) nextBtn.addEventListener('click', function () {
        if (dashboardPatientsState.page < dashboardPatientsState.totalPages) loadDashboardStats(dashboardNav.period, dashboardPatientsState.page + 1);
    });
});

// Initialize charts on load
        document.addEventListener('DOMContentLoaded', () => {
    loadFinancialChart('monthly'); // Default for income: current month
    loadBracesFinancialChart('monthly'); // Default for braces income: current month
            loadDashboardStats('today'); // Default for dashboard stats
            loadProcedureCharts('overall'); // Default for procedures (shows all time)
            initDashboardDatePicker();
        });

        // Dashboard date picker (flatpickr, matches admin design)
        let dashboardDatePicker = null;
        function initDashboardDatePicker() {
            const input = document.getElementById('dashboardDaySel');
            if (!input || typeof flatpickr !== 'function') return;

            // Determine min/max from dashboardNav if available
            const minDate = dashboardNav.minDate || null;
            const maxDate = dashboardNav.maxDate || null;

            dashboardDatePicker = flatpickr('#dashboardDaySel', {
                dateFormat: 'Y-m-d',
                altInput: true,
                altFormat: 'F j, Y',
                altInputClass: 'adm-date-alt',
                className: 'adm-datepicker',
                allowInput: false,
                monthSelectorType: 'static',
                minDate: minDate,
                maxDate: maxDate,
                onReady: function (selectedDates, dateStr, instance) {
                    const alt = instance.altInput;
                    if (!alt) return;
                    alt.setAttribute('placeholder', 'Select date');
                    alt.setAttribute('aria-label', 'Choose day');
                },
                onChange: function (selectedDates, dateStr, instance) {
                    if (dateStr) {
                        dashboardNav.day = dateStr;
                        dashboardPatientsState.page = 1;
                        loadDashboardStats(dashboardNav.period);
                    }
                }
            });

            // Set initial value if dashboardNav.day exists
            if (dashboardNav.day) {
                dashboardDatePicker.setDate(dashboardNav.day, false);
            }
        }

        // --- Downloadable Financial Report (PDF) ---
        const FINANCIAL_PERIOD_LABELS = {
            today: 'Today',
            weekly: 'Weekly',
            monthly: 'Monthly',
            yearly: 'Yearly',
            overall: 'All Time (by year)'
        };

        function formatPesoForPdf(value) {
            // jsPDF's built-in fonts (Helvetica/Times/Courier) only cover the
            // WinAnsi/Latin-1 character set, which does NOT include the ₱ Peso
            // sign (U+20B1) -- that's what was rendering as garbled "±" text.
            // Using "PHP" here (ASCII-only) keeps the summary text readable
            // and consistent. The ₱ symbol on-screen and inside the chart image
            // is unaffected -- those are drawn by the browser's own fonts.
            const num = typeof value === 'number' ? value : parseFloat(String(value).replace(/,/g, '')) || 0;
            return 'PHP ' + num.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        }

        async function downloadFinancialReportPDF() {
            const { jsPDF } = window.jspdf;
            const btn = document.getElementById('download-financial-report-btn');
            const chartCanvas = document.getElementById('incomeChart');

            if (!chartCanvas) {
                showToast('Income chart not found.');
                return;
            }

            if (btn) btn.disabled = true;

            try {
                // Chart.js draws straight onto a <canvas>, so it can be exported
                // directly -- no html2canvas needed here. We flatten it onto a
                // white background first so the transparent areas of the chart
                // don't come out black in the PDF.
                const flat = document.createElement('canvas');
                flat.width = chartCanvas.width;
                flat.height = chartCanvas.height;
                const fctx = flat.getContext('2d');
                fctx.fillStyle = '#ffffff';
                fctx.fillRect(0, 0, flat.width, flat.height);
                fctx.drawImage(chartCanvas, 0, 0);
                const chartImg = flat.toDataURL('image/png', 1.0);

                const pdf = new jsPDF({ orientation: 'portrait', unit: 'mm', format: 'a4' });
                const pageW = pdf.internal.pageSize.getWidth();
                const margin = 15;
                let y = margin;

                const basePeriodLabel = FINANCIAL_PERIOD_LABELS[financialReportState.period] || financialReportState.period;
                // e.g. "Monthly - September 2026", "Yearly - 2025"
                const periodLabel = financialReportState.rangeLabel
                    ? `${basePeriodLabel} - ${financialReportState.rangeLabel}`
                    : basePeriodLabel;

                pdf.setFontSize(18);
                pdf.setTextColor(13, 71, 161);
                pdf.text('Capizonda Dental Clinic', margin, y);
                y += 8;

                pdf.setFontSize(13);
                pdf.setTextColor(40, 40, 40);
                pdf.text('Financial Report', margin, y);
                y += 8;

                pdf.setFontSize(10);
                pdf.setTextColor(90, 90, 90);
                pdf.text(`Period: ${periodLabel}`, margin, y);
                pdf.text(`Generated: ${new Date().toLocaleString()}`, pageW - margin, y, { align: 'right' });
                y += 5;
                pdf.text(financialReportState.procedureLabel
                    ? `Procedure: ${financialReportState.procedureLabel}`
                    : 'Procedure: All procedures (orthodontic braces are reported separately)', margin, y);
                y += 8;

                pdf.setDrawColor(220, 220, 220);
                pdf.line(margin, y, pageW - margin, y);
                y += 12;

                const summaryItems = [
                    ['Total Income Collected', formatPesoForPdf(financialReportState.totalIncome)],
                    ['Outstanding Balance', formatPesoForPdf(financialReportState.totalOutstanding)],
                    ['Unpaid Procedures', String(financialReportState.unpaidProcedures || 0)]
                ];
                const colWidth = (pageW - margin * 2) / summaryItems.length;
                summaryItems.forEach(([label, value], i) => {
                    const x = margin + colWidth * i;
                    pdf.setFontSize(9);
                    pdf.setTextColor(90, 90, 90);
                    pdf.text(label, x, y);
                    pdf.setFontSize(14);
                    pdf.setTextColor(13, 71, 161);
                    pdf.text(value, x, y + 7);
                });
                if (financialReportState.asOfLabel) {
                    pdf.setFontSize(8);
                    pdf.setTextColor(120, 120, 120);
                    const cardsNote = financialReportState.period === 'overall'
                        ? `Outstanding Balance and Unpaid Procedures cover all unpaid items as of ${financialReportState.asOfLabel}.`
                        : 'Outstanding Balance and Unpaid Procedures count balances that started in the selected period.';
                    pdf.text(cardsNote, margin, y + 14);
                }
                y += 22;

                pdf.setDrawColor(220, 220, 220);
                pdf.line(margin, y, pageW - margin, y);
                y += 10;

                pdf.setFontSize(11);
                pdf.setTextColor(40, 40, 40);
                pdf.text('Income Trend', margin, y);
                y += 6;

                const usableW = pageW - margin * 2;
                const imgRatio = chartCanvas.width / chartCanvas.height;
                const imgH = usableW / imgRatio;
                pdf.addImage(chartImg, 'PNG', margin, y, usableW, imgH);
                y += imgH + 14;

                drawUnpaidSectionInPdf(pdf, y, margin);

                const dateStamp = new Date().toISOString().slice(0, 10);
                const selectionPart = financialReportState.selection ? `-${financialReportState.selection}` : '';
                pdf.save(`financial-report-${financialReportState.period}${selectionPart}-${dateStamp}.pdf`);
            } catch (err) {
                console.error('Financial report PDF generation failed:', err);
                showToast('Could not generate the report. Please try again.');
            } finally {
                if (btn) btn.disabled = false;
            }
        }

        // --- Unpaid Procedures table (Financial Reports) ---
        // Own filters (date range, procedure, patient name); deliberately
        // independent of the Today/Weekly/... buttons, which only drive the
        // three cards and the Income Trend chart. The server
        // sends every unpaid procedure once and filtering happens here, so
        // changing a filter costs no request and no Firestore read.
        let unpaidRows = [];
        let unpaidRange = 'all';
        let unpaidProcedureFilter = 'all'; // 'all' or a lower-cased procedure name

        const UNPAID_RANGE_LABELS = {
            all: 'All',
            today: 'Today',
            '7d': 'Last 7 days',
            '30d': 'Last 30 days',
            '12m': 'Last 12 months'
        };

        function unpaidEsc(value) {
            return String(value == null ? '' : value)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        }

        function unpaidPeso(n) {
            return '\u20B1' + (Number(n) || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        }

        function unpaidParseDate(str) {
            // Procedure dates are stored as YYYY-MM-DD. Parsed as a LOCAL date so
            // "today" and the day counts follow the clinic's own clock.
            const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(str || ''));
            if (!m) return null;
            return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
        }

        function unpaidFormatDate(str) {
            const d = unpaidParseDate(str);
            if (!d) return '\u2014';
            return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
        }

        function unpaidInRange(row, range) {
            if (range === 'all') return true;
            const d = unpaidParseDate(row.date);
            if (!d) return false; // no usable date: only shown under "All"
            const now = new Date();
            const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
            let start;
            if (range === 'today') {
                start = today;
            } else if (range === '7d') {
                start = new Date(today); start.setDate(start.getDate() - 6);
            } else if (range === '30d') {
                start = new Date(today); start.setDate(start.getDate() - 29);
            } else if (range === '12m') {
                start = new Date(today.getFullYear(), today.getMonth() - 11, 1);
            } else {
                return true;
            }
            return d >= start && d <= today;
        }

        // Procedure name used for the filter: trimmed and lower-cased, so
        // "Orthodontic Braces" matches whatever the tooth / plan label says.
        function unpaidProcKey(row) {
            return String(row.procedure || '').trim().toLowerCase();
        }

        // Fills the procedure dropdown from the rows actually in the table
        // (with how many rows each has), so there is nothing to maintain by
        // hand. Keeps the current choice if it still exists, else resets.
        function populateUnpaidProcedureOptions() {
            const panel = document.getElementById('unpaidProcedurePanel');
            const label = document.getElementById('unpaidProcedureLabel');
            if (!panel) return;
            const byKey = new Map();
            unpaidRows.forEach(r => {
                const key = unpaidProcKey(r);
                if (!key) return;
                const entry = byKey.get(key);
                if (entry) entry.count += 1;
                else byKey.set(key, { label: String(r.procedure).trim(), count: 1 });
            });
            if (unpaidProcedureFilter !== 'all' && !byKey.has(unpaidProcedureFilter)) {
                unpaidProcedureFilter = 'all';
            }
            // Each option: procedure name + a count pill. data-label keeps the plain
            // "Name (n)" text the trigger button and the PDF header use.
            function optionHtml(value, name, count) {
                const selected = unpaidProcedureFilter === value;
                const full = value === 'all' ? name : name + ' (' + count + ')';
                return '<button type="button" class="unpaid-proc-option' + (selected ? ' is-selected' : '') + '"' +
                    ' data-value="' + unpaidEsc(value) + '" data-label="' + unpaidEsc(full) + '"' +
                    ' role="option" aria-selected="' + selected + '">' +
                    '<span class="unpaid-proc-option-name">' + unpaidEsc(name) + '</span>' +
                    '<span class="unpaid-proc-count">' + count + '</span></button>';
            }
            const items = [optionHtml('all', 'All procedures', unpaidRows.length)];
            Array.from(byKey.entries())
                .sort((a, b) => a[1].label.localeCompare(b[1].label))
                .forEach(([key, entry]) => { items.push(optionHtml(key, entry.label, entry.count)); });
            panel.innerHTML = items.join('');
            panel.querySelectorAll('.unpaid-proc-option').forEach(btn => {
                btn.addEventListener('click', function () {
                    setUnpaidProcedure(btn.getAttribute('data-value'));
                    closeUnpaidProcedureDropdown();
                });
            });
            // update label
            if (label) {
                if (unpaidProcedureFilter === 'all') label.textContent = 'All procedures';
                else {
                    const found = Array.from(byKey.entries()).find(([k]) => k === unpaidProcedureFilter);
                    label.textContent = found ? found[1].label + ' (' + found[1].count + ')' : 'All procedures';
                }
            }
            syncUnpaidProcFilteredClass();
        }

        // Turns the trigger solid blue while a procedure is picked, like the dropdown above the cards.
        function syncUnpaidProcFilteredClass() {
            const dd = document.getElementById('unpaidProcedureDropdown');
            if (dd) dd.classList.toggle('is-filtered', unpaidProcedureFilter !== 'all');
        }

        function setUnpaidProcedure(value) {
            unpaidProcedureFilter = value || 'all';
            // update label
            const label = document.getElementById('unpaidProcedureLabel');
            const panel = document.getElementById('unpaidProcedurePanel');
            if (label && panel) {
                const sel = panel.querySelector('.unpaid-proc-option.is-selected');
                // recompute label
                if (unpaidProcedureFilter === 'all') label.textContent = 'All procedures';
                else {
                    const btn = panel.querySelector('.unpaid-proc-option[data-value="' + unpaidProcedureFilter.replace(/"/g, '\\"') + '"]');
                    if (btn) label.textContent = btn.getAttribute('data-label') || btn.textContent;
                }
            }
            syncUnpaidProcFilteredClass();
            // update selected class
            if (panel) {
                panel.querySelectorAll('.unpaid-proc-option').forEach(b => {
                    const isSel = b.getAttribute('data-value') === unpaidProcedureFilter;
                    b.classList.toggle('is-selected', isSel);
                    b.setAttribute('aria-selected', isSel);
                });
            }
            renderUnpaidTable();
        }

        function toggleUnpaidProcedureDropdown() {
            const dd = document.getElementById('unpaidProcedureDropdown');
            const trigger = document.getElementById('unpaidProcedureTrigger');
            if (!dd || !trigger) return;
            const open = dd.classList.toggle('is-open');
            trigger.setAttribute('aria-expanded', open);
            if (open) {
                const pick = dd.querySelector('.unpaid-proc-option.is-selected') || dd.querySelector('.unpaid-proc-option');
                if (pick) { pick.focus({ preventScroll: true }); pick.scrollIntoView({ block: 'nearest' }); }
            }
        }
        function closeUnpaidProcedureDropdown() {
            const dd = document.getElementById('unpaidProcedureDropdown');
            const trigger = document.getElementById('unpaidProcedureTrigger');
            if (dd) dd.classList.remove('is-open');
            if (trigger) trigger.setAttribute('aria-expanded', 'false');
        }
        document.addEventListener('click', function (e) {
            const dd = document.getElementById('unpaidProcedureDropdown');
            if (dd && !dd.contains(e.target)) closeUnpaidProcedureDropdown();
        });

        document.addEventListener('keydown', function (e) {
            const dd = document.getElementById('unpaidProcedureDropdown');
            if (!dd) return;
            const isOpen = dd.classList.contains('is-open');
            if (e.key === 'Escape' && isOpen) {
                closeUnpaidProcedureDropdown();
                const t = document.getElementById('unpaidProcedureTrigger');
                if (t) t.focus();
                return;
            }
            if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && dd.contains(document.activeElement)) {
                e.preventDefault();
                if (!isOpen) { toggleUnpaidProcedureDropdown(); return; }
                const opts = Array.from(dd.querySelectorAll('.unpaid-proc-option'));
                if (!opts.length) return;
                let i = opts.indexOf(document.activeElement);
                i = e.key === 'ArrowDown' ? Math.min(opts.length - 1, i + 1) : Math.max(0, i - 1);
                opts[i].focus();
            }
        });

        // Newest procedure date first, oldest last; rows with no usable date go to the bottom.
        function unpaidSortNewestFirst(rows) {
            const time = r => { const d = unpaidParseDate(r.date); return d ? d.getTime() : -Infinity; };
            return rows.slice().sort((a, b) => {
                const ta = time(a), tb = time(b);
                if (ta === tb) return 0;
                return tb > ta ? 1 : -1;
            });
        }

        function getUnpaidFiltered() {
            const searchEl = document.getElementById('unpaidSearch');
            const q = searchEl ? searchEl.value.trim().toLowerCase() : '';
            return unpaidSortNewestFirst(unpaidRows.filter(r =>
                unpaidInRange(r, unpaidRange) &&
                (unpaidProcedureFilter === 'all' || unpaidProcKey(r) === unpaidProcedureFilter) &&
                (!q || String(r.patient_name || '').toLowerCase().includes(q))
            ));
        }

        function renderUnpaidTable() {
            const body = document.getElementById('unpaidTableBody');
            const footLabel = document.getElementById('unpaidFootLabel');
            const footTotal = document.getElementById('unpaidFootTotal');
            if (!body) return;

            const rows = getUnpaidFiltered();
            const total = rows.reduce((sum, r) => sum + (Number(r.balance) || 0), 0);

            if (!rows.length) {
                body.innerHTML = '<tr><td colspan="8" class="unpaid-empty">No unpaid procedures found.</td></tr>';
            } else {
                body.innerHTML = rows.map(r => {
                    const proc = unpaidEsc(r.procedure || '\u2014') +
                        (r.tooth ? ' <span style="color:#78909c;">(Tooth ' + unpaidEsc(r.tooth) + ')</span>' : '');
                    return '<tr>' +
                        '<td>' + unpaidEsc(r.patient_name || 'Unknown patient') + '</td>' +
                        '<td>' + proc + '</td>' +
                        '<td>' + unpaidEsc(unpaidFormatDate(r.date)) + '</td>' +
                        '<td>' + unpaidEsc(formatDentistName(r.dentist) || '\u2014') + '</td>' +
                        '<td class="num">' + unpaidPeso(r.value) + '</td>' +
                        '<td class="num">' + unpaidPeso(r.paid) + '</td>' +
                        '<td class="num unpaid-balance-cell">' + unpaidPeso(r.balance) + '</td>' +
                        '<td class="ci-actions"><button type="button" class="btn-action accept mp-info-btn" title="Treatment information" aria-label="Treatment information" onclick=\'openUnpaidPatientInMyPatients(' + JSON.stringify(String(r.patient_id || '')) + ', ' + JSON.stringify(String(r.patient_name || '')) + ')\'><span class="material-symbols-rounded" aria-hidden="true">info</span></button></td>' +
                        '</tr>';
                }).join('');
            }

            if (footLabel) footLabel.textContent = 'Total balance (' + rows.length + ' unpaid procedure' + (rows.length === 1 ? '' : 's') + ')';
            if (footTotal) footTotal.textContent = unpaidPeso(total);
        }

        function setUnpaidRange(range) {
            unpaidRange = range;
            document.querySelectorAll('#unpaidRangeGroup .unpaid-filter-btn').forEach(btn => {
                btn.classList.toggle('active', btn.dataset.range === range);
            });
            renderUnpaidTable();
        }

        function loadUnpaidProcedures() {
            const body = document.getElementById('unpaidTableBody');
            if (!body) return;
            fetch('/admin/unpaid_procedures')
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        unpaidRows = data.rows || [];
                        populateUnpaidProcedureOptions();
                        renderUnpaidTable();
                    } else {
                        body.innerHTML = '<tr><td colspan="8" class="unpaid-empty">Could not load unpaid procedures.</td></tr>';
                    }
                })
                .catch(() => {
                    body.innerHTML = '<tr><td colspan="8" class="unpaid-empty">Could not load unpaid procedures.</td></tr>';
                });
        }
        // --- Unpaid Procedures table (Financial Reports) ---
        // Own filters (date range, procedure, patient name); deliberately
        // independent of the Today/Weekly/... buttons, which only drive the
        // three cards and the Income Trend chart. The server
        // sends every unpaid procedure once and filtering happens here, so
        // changing a filter costs no request and no Firestore read.
        let bracesUnpaidRows = [];
        let bracesUnpaidRange = 'all';
         let bracesUnpaidProcedureFilter = 'all'; // 'all' or a lower-cased procedure name

         function unpaidEsc(value) {
            return String(value == null ? '' : value)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        }

        function unpaidPeso(n) {
            return '\u20B1' + (Number(n) || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        }

        function unpaidParseDate(str) {
            // Procedure dates are stored as YYYY-MM-DD. Parsed as a LOCAL date so
            // "today" and the day counts follow the clinic's own clock.
            const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(str || ''));
            if (!m) return null;
            return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
        }

        function unpaidFormatDate(str) {
            const d = unpaidParseDate(str);
            if (!d) return '\u2014';
            return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
        }

        function unpaidInRange(row, range) {
            if (range === 'all') return true;
            const d = unpaidParseDate(row.date);
            if (!d) return false; // no usable date: only shown under "All"
            const now = new Date();
            const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
            let start;
            if (range === 'today') {
                start = today;
            } else if (range === '7d') {
                start = new Date(today); start.setDate(start.getDate() - 6);
            } else if (range === '30d') {
                start = new Date(today); start.setDate(start.getDate() - 29);
            } else if (range === '12m') {
                start = new Date(today.getFullYear(), today.getMonth() - 11, 1);
            } else {
                return true;
            }
            return d >= start && d <= today;
        }

        // Procedure name used for the filter: trimmed and lower-cased, so
        // "Orthodontic Braces" matches whatever the tooth / plan label says.
        function unpaidProcKey(row) {
            return String(row.procedure || '').trim().toLowerCase();
        }

        // Fills the procedure dropdown from the rows actually in the table
        // (with how many rows each has), so there is nothing to maintain by
        // hand. Keeps the current choice if it still exists, else resets.
        function populateBracesUnpaidProcedureOptions() {
            const panel = document.getElementById('bracesUnpaidProcedurePanel');
            const label = document.getElementById('bracesUnpaidProcedureLabel');
            if (!panel) return;
            const byKey = new Map();
            bracesUnpaidRows.forEach(r => {
                const key = unpaidProcKey(r);
                if (!key) return;
                const entry = byKey.get(key);
                if (entry) entry.count += 1;
                else byKey.set(key, { label: String(r.procedure).trim(), count: 1 });
            });
            if (bracesUnpaidProcedureFilter !== 'all' && !byKey.has(bracesUnpaidProcedureFilter)) {
                bracesUnpaidProcedureFilter = 'all';
            }
            // Each option: procedure name + a count pill. data-label keeps the plain
            // "Name (n)" text the trigger button and the PDF header use.
            function optionHtml(value, name, count) {
                const selected = bracesUnpaidProcedureFilter === value;
                const full = value === 'all' ? name : name + ' (' + count + ')';
                return '<button type="button" class="unpaid-proc-option' + (selected ? ' is-selected' : '') + '"' +
                    ' data-value="' + unpaidEsc(value) + '" data-label="' + unpaidEsc(full) + '"' +
                    ' role="option" aria-selected="' + selected + '">' +
                    '<span class="unpaid-proc-option-name">' + unpaidEsc(name) + '</span>' +
                    '<span class="unpaid-proc-count">' + count + '</span></button>';
            }
            const items = [optionHtml('all', 'All procedures', bracesUnpaidRows.length)];
            Array.from(byKey.entries())
                .sort((a, b) => a[1].label.localeCompare(b[1].label))
                .forEach(([key, entry]) => { items.push(optionHtml(key, entry.label, entry.count)); });
            panel.innerHTML = items.join('');
            panel.querySelectorAll('.unpaid-proc-option').forEach(btn => {
                btn.addEventListener('click', function () {
                    setBracesUnpaidProcedure(btn.getAttribute('data-value'));
                    closeBracesUnpaidProcedureDropdown();
                });
            });
            // update label
            if (label) {
                if (bracesUnpaidProcedureFilter === 'all') label.textContent = 'All procedures';
                else {
                    const found = Array.from(byKey.entries()).find(([k]) => k === bracesUnpaidProcedureFilter);
                    label.textContent = found ? found[1].label + ' (' + found[1].count + ')' : 'All procedures';
                }
            }
            syncBracesUnpaidProcFilteredClass();
        }

        // Turns the trigger solid blue while a procedure is picked, like the dropdown above the cards.
        function syncBracesUnpaidProcFilteredClass() {
            const dd = document.getElementById('bracesUnpaidProcedureDropdown');
            if (dd) dd.classList.toggle('is-filtered', bracesUnpaidProcedureFilter !== 'all');
        }

        function setBracesUnpaidProcedure(value) {
            bracesUnpaidProcedureFilter = value || 'all';
            // update label
            const label = document.getElementById('bracesUnpaidProcedureLabel');
            const panel = document.getElementById('bracesUnpaidProcedurePanel');
            if (label && panel) {
                const sel = panel.querySelector('.unpaid-proc-option.is-selected');
                // recompute label
                if (bracesUnpaidProcedureFilter === 'all') label.textContent = 'All procedures';
                else {
                    const btn = panel.querySelector('.unpaid-proc-option[data-value="' + bracesUnpaidProcedureFilter.replace(/"/g, '\\"') + '"]');
                    if (btn) label.textContent = btn.getAttribute('data-label') || btn.textContent;
                }
            }
            syncBracesUnpaidProcFilteredClass();
            // update selected class
            if (panel) {
                panel.querySelectorAll('.unpaid-proc-option').forEach(b => {
                    const isSel = b.getAttribute('data-value') === bracesUnpaidProcedureFilter;
                    b.classList.toggle('is-selected', isSel);
                    b.setAttribute('aria-selected', isSel);
                });
            }
            renderBracesUnpaidTable();
        }

        function toggleBracesUnpaidProcedureDropdown() {
            const dd = document.getElementById('bracesUnpaidProcedureDropdown');
            const trigger = document.getElementById('bracesUnpaidProcedureTrigger');
            if (!dd || !trigger) return;
            const open = dd.classList.toggle('is-open');
            trigger.setAttribute('aria-expanded', open);
            if (open) {
                const pick = dd.querySelector('.unpaid-proc-option.is-selected') || dd.querySelector('.unpaid-proc-option');
                if (pick) { pick.focus({ preventScroll: true }); pick.scrollIntoView({ block: 'nearest' }); }
            }
        }
        function closeBracesUnpaidProcedureDropdown() {
            const dd = document.getElementById('bracesUnpaidProcedureDropdown');
            const trigger = document.getElementById('bracesUnpaidProcedureTrigger');
            if (dd) dd.classList.remove('is-open');
            if (trigger) trigger.setAttribute('aria-expanded', 'false');
        }
        document.addEventListener('click', function (e) {
            const dd = document.getElementById('bracesUnpaidProcedureDropdown');
            if (dd && !dd.contains(e.target)) closeBracesUnpaidProcedureDropdown();
        });

        document.addEventListener('keydown', function (e) {
            const dd = document.getElementById('bracesUnpaidProcedureDropdown');
            if (!dd) return;
            const isOpen = dd.classList.contains('is-open');
            if (e.key === 'Escape' && isOpen) {
                closeBracesUnpaidProcedureDropdown();
                const t = document.getElementById('bracesUnpaidProcedureTrigger');
                if (t) t.focus();
                return;
            }
            if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && dd.contains(document.activeElement)) {
                e.preventDefault();
                if (!isOpen) { toggleBracesUnpaidProcedureDropdown(); return; }
                const opts = Array.from(dd.querySelectorAll('.unpaid-proc-option'));
                if (!opts.length) return;
                let i = opts.indexOf(document.activeElement);
                i = e.key === 'ArrowDown' ? Math.min(opts.length - 1, i + 1) : Math.max(0, i - 1);
                opts[i].focus();
            }
        });

        function getBracesUnpaidFiltered() {
            const searchEl = document.getElementById('bracesUnpaidSearch');
            const q = searchEl ? searchEl.value.trim().toLowerCase() : '';
            return unpaidSortNewestFirst(bracesUnpaidRows.filter(r =>
                unpaidInRange(r, bracesUnpaidRange) &&
                (bracesUnpaidProcedureFilter === 'all' || unpaidProcKey(r) === bracesUnpaidProcedureFilter) &&
                (!q || String(r.patient_name || '').toLowerCase().includes(q))
            ));
        }

        function renderBracesUnpaidTable() {
            const body = document.getElementById('bracesUnpaidTableBody');
            const footLabel = document.getElementById('bracesUnpaidFootLabel');
            const footTotal = document.getElementById('bracesUnpaidFootTotal');
            if (!body) return;

            const rows = getBracesUnpaidFiltered();
            const total = rows.reduce((sum, r) => sum + (Number(r.balance) || 0), 0);

            if (!rows.length) {
                body.innerHTML = '<tr><td colspan="8" class="unpaid-empty">No braces unpaid procedures found.</td></tr>';
            } else {
                body.innerHTML = rows.map(r => {
                    const proc = unpaidEsc(r.procedure || '\u2014') +
                        (r.tooth ? ' <span style="color:#78909c;">(Tooth ' + unpaidEsc(r.tooth) + ')</span>' : '');
                    return '<tr>' +
                        '<td>' + unpaidEsc(r.patient_name || 'Unknown patient') + '</td>' +
                        '<td>' + proc + '</td>' +
                        '<td>' + unpaidEsc(unpaidFormatDate(r.date)) + '</td>' +
                        '<td>' + unpaidEsc(formatDentistName(r.dentist) || '\u2014') + '</td>' +
                        '<td class="num">' + unpaidPeso(r.value) + '</td>' +
                        '<td class="num">' + unpaidPeso(r.paid) + '</td>' +
                        '<td class="num unpaid-balance-cell">' + unpaidPeso(r.balance) + '</td>' +
                        '<td class="ci-actions"><button type="button" class="btn-action accept mp-info-btn" title="Treatment information" aria-label="Treatment information" onclick=\'openUnpaidPatientInMyPatients(' + JSON.stringify(String(r.patient_id || '')) + ', ' + JSON.stringify(String(r.patient_name || '')) + ')\'><span class="material-symbols-rounded" aria-hidden="true">info</span></button></td>' +
                        '</tr>';
                }).join('');
            }

            if (footLabel) footLabel.textContent = 'Total balance (' + rows.length + ' unpaid procedure' + (rows.length === 1 ? '' : 's') + ')';
            if (footTotal) footTotal.textContent = unpaidPeso(total);
        }

        function setBracesUnpaidRange(range) {
            bracesUnpaidRange = range;
            document.querySelectorAll('#bracesUnpaidRangeGroup .unpaid-filter-btn').forEach(btn => {
                btn.classList.toggle('active', btn.dataset.range === range);
            });
            renderBracesUnpaidTable();
        }

        function loadBracesUnpaidProcedures() {
            const body = document.getElementById('bracesUnpaidTableBody');
            if (!body) return;
            fetch('/admin/unpaid_procedures?scope=braces')
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        bracesUnpaidRows = data.rows || [];
                        populateBracesUnpaidProcedureOptions();
                        renderBracesUnpaidTable();
                    } else {
                        body.innerHTML = '<tr><td colspan="8" class="unpaid-empty">Could not load braces unpaid procedures.</td></tr>';
                    }
                })
                .catch(() => {
                    body.innerHTML = '<tr><td colspan="8" class="unpaid-empty">Could not load braces unpaid procedures.</td></tr>';
                });
        }


        /* Compact date for the PDF table: "6 Oct 2026".
           The screen formatter (unpaidFormatDate) renders "Oct 6, 2026", which
           is about as wide as the Date column allows at the body size. */
        function unpaidFormatDatePdf(str) {
            const d = unpaidParseDate(str);
            if (!d) return '-';
            const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
            return d.getDate() + ' ' + months[d.getMonth()] + ' ' + d.getFullYear();
        }

        /* Money for a table CELL. No "PHP " prefix: the currency is stated once
           in the column header instead. The prefix cost about 10mm per column
           and "PHP 1,260,000.00" is wider than the 21mm column it was being
           drawn into, so the figures were colliding with the next column. */
        function unpaidAmountForPdf(value) {
            const num = typeof value === 'number' ? value : parseFloat(String(value).replace(/,/g, '')) || 0;
            return num.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        }

        function drawUnpaidSectionInPdf(pdf, startY, margin) {
            const pageW = pdf.internal.pageSize.getWidth();
            const pageH = pdf.internal.pageSize.getHeight();
            const rows = getUnpaidFiltered();
            const total = rows.reduce((sum, r) => sum + (Number(r.balance) || 0), 0);

            /* [header, width in mm, right-aligned?]. The widths are a design choice, but
               the LAST one is derived from the page so the row always spans the
               full content width: A4 comes back from jsPDF as 180.0015mm, not
               180, which left a hairline gap at the right edge. Numeric columns
               are sized so the widest plausible figure still fits: "12,500,000.00"
               measures 19.0mm at 8.5pt, and with 1.6mm padding each side a
               column needs >= 22.3mm. */
            const cols = [
                ['Patient', 29, false],
                ['Procedure', 34, false],
                ['Date', 19, false],
                ['Dentist', 22, false],
                ['Total (PHP)', 25, true],
                ['Paid (PHP)', 24, true],
                ['Balance (PHP)', 0, true]
            ];
            const fixedW = cols.reduce((s, c) => s + c[1], 0);
            cols[cols.length - 1][1] = Math.round(((pageW - margin * 2) - fixedW) * 1000) / 1000;

            const lineH = 3.8;
            const headH = 7;
            const padX = 1.6;
            let y = startY;

            const searchEl = document.getElementById('unpaidSearch');
            const q = searchEl ? searchEl.value.trim() : '';
            const procOpt = document.querySelector('#unpaidProcedurePanel .unpaid-proc-option.is-selected');
            const procLabel = (unpaidProcedureFilter !== 'all' && procOpt)
                ? (procOpt.getAttribute('data-label') || '').replace(/\s*\(\d+\)$/, '')
                : '';
            const filterText = 'Filter: ' + (UNPAID_RANGE_LABELS[unpaidRange] || unpaidRange) +
                (procLabel ? '  ·  Procedure: ' + procLabel : '') +
                (q ? '  ·  Search: "' + q + '"' : '');

            /* Repeated at the top of every page the table spills onto, so a
               continued table is still readable without the bands. */
            function drawTableHeader() {
                pdf.setFillColor(13, 71, 161);
                pdf.rect(margin, y, pageW - margin * 2, headH, 'F');

                pdf.setFontSize(7.5);
                pdf.setTextColor(255, 255, 255);
                pdf.setFont(undefined, 'bold');
                let hx = margin;
                cols.forEach(([label, w, right]) => {
                    pdf.text(label.toUpperCase(), right ? hx + w - padX : hx + padX, y + headH - 2.4,
                        right ? { align: 'right' } : undefined);
                    hx += w;
                });
                pdf.setFont(undefined, 'normal');
                y += headH;
            }

            if (y + 40 > pageH - margin) { pdf.addPage(); y = margin; }

            /* Section heading: navy accent bar + title, matching the report's
               own heading rather than plain body text. */
            pdf.setFillColor(13, 71, 161);
            pdf.rect(margin, y - 3.4, 1.6, 5.4, 'F');

            pdf.setFontSize(11.5);
            pdf.setTextColor(13, 71, 161);
            pdf.setFont(undefined, 'bold');
            pdf.text('Unpaid Procedures', margin + 4, y);

            pdf.setFontSize(8);
            pdf.setTextColor(120, 120, 120);
            pdf.setFont(undefined, 'normal');
            pdf.text(filterText, pageW - margin, y, { align: 'right' });
            y += 6;

            if (!rows.length) {
                pdf.setFontSize(9);
                pdf.setTextColor(130, 130, 130);
                pdf.setFont(undefined, 'italic');
                pdf.text('No unpaid procedures found for this filter.', margin, y + 1);
                pdf.setFont(undefined, 'normal');
                return;
            }

            drawTableHeader();

            rows.forEach((r, i) => {
                const procText = (r.procedure || '-') + (r.tooth ? ' (Tooth ' + r.tooth + ')' : '');
                const dentist = formatDentistName(r.dentist) || '-';
                const cellLines = [
                    pdf.splitTextToSize(String(r.patient_name || ''), cols[0][1] - padX * 2),
                    pdf.splitTextToSize(procText, cols[1][1] - padX * 2),
                    [unpaidFormatDatePdf(r.date)],
                    pdf.splitTextToSize(dentist, cols[3][1] - padX * 2)
                ];
                const nLines = Math.max(1, ...cellLines.map((l) => l.length));
                const rowH = nLines * lineH + 3;

                if (y + rowH > pageH - margin - 12) {
                    pdf.addPage();
                    y = margin;
                    drawTableHeader();
                }

                /* Zebra banding. Without it a 40-row billing table is very
                   hard to follow across. */
                if (i % 2 === 1) {
                    pdf.setFillColor(245, 248, 252);
                    pdf.rect(margin, y, pageW - margin * 2, rowH, 'F');
                }

                const firstBaseline = y + lineH + 0.6;
                pdf.setFontSize(8.5);
                pdf.setTextColor(35, 35, 35);

                let x = margin;
                // text columns
                [0, 1, 2, 3].forEach((ci) => {
                    pdf.setFont(undefined, ci === 3 ? 'bold' : 'normal');
                    if (ci === 3) pdf.setTextColor(13, 71, 161);
                    pdf.text(cellLines[ci], x + padX, firstBaseline);
                    if (ci === 3) pdf.setTextColor(35, 35, 35);
                    x += cols[ci][1];
                });
                pdf.setFont(undefined, 'normal');

                // numeric columns, right aligned
                const nums = [
                    unpaidAmountForPdf(r.value),
                    unpaidAmountForPdf(r.paid),
                    unpaidAmountForPdf(r.balance)
                ];
                [3, 4, 5].forEach((ci, k) => {
                    const isBalance = ci === 5;
                    pdf.setFont(undefined, isBalance ? 'bold' : 'normal');
                    if (isBalance) pdf.setTextColor(13, 71, 161);
                    pdf.text(nums[k], x + cols[ci][1] - padX, firstBaseline, { align: 'right' });
                    if (isBalance) pdf.setTextColor(35, 35, 35);
                    x += cols[ci][1];
                });
                pdf.setFont(undefined, 'normal');

                y += rowH;
                pdf.setDrawColor(224, 230, 237);
                pdf.setLineWidth(0.1);
                pdf.line(margin, y, pageW - margin, y);
            });

            // Totals band, shaded so it reads as the end of the table.
            const totalLabel = 'Total balance (' + rows.length + ' procedure' + (rows.length === 1 ? '' : 's') + ')';
            if (y + 12 > pageH - margin) { pdf.addPage(); y = margin; }
            y += 2.5;

            pdf.setFillColor(226, 235, 250);
            pdf.rect(margin, y, pageW - margin * 2, 8, 'F');

            pdf.setFontSize(9.5);
            pdf.setFont(undefined, 'bold');
            pdf.setTextColor(13, 71, 161);
            pdf.text(totalLabel, margin + padX, y + 5.4);
            pdf.setFontSize(10);
            pdf.text(formatPesoForPdf(total), pageW - margin - padX, y + 5.4, { align: 'right' });
            pdf.setFont(undefined, 'normal');
        }

        (function () {
            const _fetch = window.fetch;
            window.fetch = function (input, opts) {
                opts = opts || {};
                const url = typeof input === 'string' ? input : ((input && input.url) || '');
                const sameOrigin = url.startsWith('/') || url.startsWith(location.origin);
                const method = (opts.method || (input && input.method) || 'GET').toUpperCase();
                if (sameOrigin && method !== 'GET' && method !== 'HEAD') {
                    const meta = document.querySelector('meta[name="csrf-token"]');
                    opts.headers = new Headers(opts.headers || {});
                    if (meta) opts.headers.set('X-CSRFToken', meta.content);
                }
                return _fetch.call(this, input, opts);
            };
        })();
// --- Dashboard stats period (Accepted / Pending / Total patients) ---
let dashboardNav = { period: 'overall', week: 0, month: null, year: null, day: null, minDate: null, maxDate: null, canPrev: false, canNext: false, minYear: null, maxYear: null, maxMonth: 12 };
let dashboardPatientsState = { page: 1, pageSize: 10, total: 0, totalPages: 1 };

function renderDashboardPatientsPagination() {
    const state = dashboardPatientsState;
    const numbers = document.getElementById('dashboardPatientsPageNumbers');
    const info = document.getElementById('dashboardPatientsPageInfo');
    const prevBtn = document.getElementById('dashboardPatientsPrevBtn');
    const nextBtn = document.getElementById('dashboardPatientsNextBtn');
    if (prevBtn) {
        prevBtn.disabled = state.page <= 1;
        prevBtn.style.display = state.page <= 1 ? 'none' : '';
    }
    if (nextBtn) {
        nextBtn.disabled = state.page >= state.totalPages;
        nextBtn.style.display = state.page >= state.totalPages ? 'none' : '';
    }
    if (info) info.textContent = 'Page ' + state.page + ' of ' + state.totalPages + ' (' + state.total + ' patients)';
    if (!numbers) return;
    numbers.innerHTML = '';
    const total = state.totalPages;
    const current = state.page;
    const pages = [];
    if (total <= 7) {
        for (let i = 1; i <= total; i++) pages.push(i);
    } else {
        pages.push(1);
        if (current > 3) pages.push('...');
        for (let i = Math.max(2, current - 1); i <= Math.min(total - 1, current + 1); i++) pages.push(i);
        if (current < total - 2) pages.push('...');
        pages.push(total);
    }
    pages.forEach(function (p) {
        if (p === '...') {
            const span = document.createElement('span');
            span.textContent = '\u2026';
            numbers.appendChild(span);
            return;
        }
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn-action filter-btn';
        btn.textContent = p;
        if (p === current) btn.disabled = true;
        btn.addEventListener('click', function () { loadDashboardStats(dashboardNav.period, p); });
        numbers.appendChild(btn);
    });
}
let dashboardStatsRequestId = 0;

function loadDashboardStats(period, page) {
    const patientsBody = document.getElementById('dashboardPatientsBody');
    if (patientsBody) {
        patientsBody.classList.add('is-switching');
        patientsBody.innerHTML =
            '<div class="recent-empty"><span class="material-symbols-rounded recent-empty__icon" aria-hidden="true">group_off</span><p>Loading patients...</p></div>';
    }

    if (!period) period = dashboardNav.period || 'overall';

    if (period !== dashboardNav.period) {
        dashboardNav = { period: period, week: 0, month: null, year: null, day: null,
            minDate: dashboardNav.minDate, maxDate: dashboardNav.maxDate, canPrev: false, canNext: false,
            minYear: dashboardNav.minYear, maxYear: dashboardNav.maxYear, maxMonth: dashboardNav.maxMonth };
        dashboardPatientsState.page = 1;
    }
    if (page) {
        const p = parseInt(page, 10);
        if (!isNaN(p) && p > 0) dashboardPatientsState.page = p;
    }
    if (dashboardPatientsState.page < 1) dashboardPatientsState.page = 1;

    document.querySelectorAll('.dashboard-period-btn').forEach(btn => {
        btn.classList.remove('active');
        if (btn.dataset.period === period) btn.classList.add('active');
    });

    const query = new URLSearchParams({ period: period });
    if (period === 'weekly') query.set('week', dashboardNav.week);
    if (period === 'monthly' && dashboardNav.month) query.set('month', dashboardNav.month);
    if (period === 'yearly' && dashboardNav.year) query.set('year', dashboardNav.year);
    if (period === 'today' && dashboardNav.day) query.set('day', dashboardNav.day);
    query.set('page', dashboardPatientsState.page);
    query.set('page_size', dashboardPatientsState.pageSize || 10);

    const requestId = ++dashboardStatsRequestId;

    fetch(`/admin/dashboard_stats?${query.toString()}`)
        .then(response => response.json())
        .then(data => {
            if (requestId !== dashboardStatsRequestId) return;
            if (data.success) {
                const approvedEl = document.getElementById('dashApprovedCount');
                const pendingEl = document.getElementById('dashPendingCount');
                const totalEl = document.getElementById('dashTotalPatients');
                if (approvedEl) { approvedEl.setAttribute('data-target', data.approved_count); approvedEl.textContent = data.approved_count; }
                if (pendingEl) { pendingEl.setAttribute('data-target', data.pending_count); pendingEl.textContent = data.pending_count; }
                if (totalEl) { totalEl.setAttribute('data-target', data.total_patients); totalEl.textContent = data.total_patients; }

                const patientsBody = document.getElementById('dashboardPatientsBody');
                if (patientsBody) {
                    patientsBody.innerHTML = '';
                    const patients = Array.isArray(data.patients) ? data.patients : [];
                    const hint = document.getElementById('dashboardPatientsHint');
                    const total = (typeof data.patients_total === 'number') ? data.patients_total : patients.length;
                    if (hint) hint.textContent = total
                        ? (total + ' patient' + (total === 1 ? '' : 's') + ' for the selected period')
                        : 'No patients for the selected period';
                    if (patients.length === 0) {
                        patientsBody.innerHTML = '<div class="recent-empty"><span class="material-symbols-rounded recent-empty__icon" aria-hidden="true">group_off</span><p>No patients for this period.</p><span class="recent-empty__hint">Try a different period.</span></div>';
                    } else {
                        const escHtml = function (t) {
                            return String(t == null ? '' : t).replace(/[&<>"']/g, function (c) {
                                return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
                            });
                        };
                        patients.forEach(function (row) {
                            // Rows are {name, procedures[]}; plain strings are still accepted.
                            const name = (row && typeof row === 'object') ? row.name : row;
                            const procs = (row && typeof row === 'object' && Array.isArray(row.procedures)) ? row.procedures : [];
                            const initial = (name || '?').trim().charAt(0).toUpperCase() || '?';
                            // Procedure(s) sit on the same line, right beside the name.
                            const chipStyle = 'display:inline-block; padding:2px 10px; border-radius:999px; ' +
                                'background:rgba(21,87,184,0.10); color:#1557b8; font-size:0.78rem; font-weight:600; white-space:nowrap;';
                            const sub = procs.length
                                ? procs.map(function (pr) {
                                    return '<span class="recent-sub__service" style="' + chipStyle + '">' + escHtml(pr) + '</span>';
                                }).join('')
                                : '<span class="recent-sub" style="font-size:0.78rem; opacity:0.7;">No procedure recorded</span>';
                            const item = document.createElement('div');
                            item.className = 'recent-item';
                            item.innerHTML =
                                '<span class="recent-avatar" aria-hidden="true">' + escHtml(initial) + '</span>' +
                                '<span class="recent-info" style="display:flex; flex-direction:row; align-items:center; flex-wrap:wrap; gap:6px 12px;">' +
                                '<strong>' + escHtml(name || 'Unnamed Patient') + '</strong>' + sub + '</span>';
                            patientsBody.appendChild(item);
                        });
                    }

                    dashboardPatientsState.page = (typeof data.patients_page === 'number') ? data.patients_page : dashboardPatientsState.page;
                    dashboardPatientsState.pageSize = (typeof data.patients_page_size === 'number') ? data.patients_page_size : dashboardPatientsState.pageSize;
                    dashboardPatientsState.total = total;
                    dashboardPatientsState.totalPages = (typeof data.patients_total_pages === 'number') ? data.patients_total_pages : Math.max(1, Math.ceil(total / (dashboardPatientsState.pageSize || 10)));
                    if (dashboardPatientsState.totalPages < 1) dashboardPatientsState.totalPages = 1;
                    if (dashboardPatientsState.page > dashboardPatientsState.totalPages) dashboardPatientsState.page = dashboardPatientsState.totalPages;
                    renderDashboardPatientsPagination();
                    requestAnimationFrame(function () { if (patientsBody) patientsBody.classList.remove('is-switching'); });
                }

                dashboardNav.week = data.week || 0;
                dashboardNav.month = data.month || null;
                dashboardNav.year = data.year || null;
                dashboardNav.day = data.day || null;
                dashboardNav.minDate = data.min_date || null;
                dashboardNav.maxDate = data.max_date || null;
                dashboardNav.canPrev = !!data.can_prev;
                dashboardNav.canNext = !!data.can_next;
                dashboardNav.minYear = data.min_year;
                dashboardNav.maxYear = data.max_year;
                dashboardNav.maxMonth = data.max_month;
                renderDashboardNav(period, data.range_label);
            }
        })
        .catch(err => { console.error('Failed to load dashboard stats:', err); const pb = document.getElementById('dashboardPatientsBody'); if (pb) pb.classList.remove('is-switching'); });
}

function renderDashboardNav(period, rangeLabel) {
    const nav = document.getElementById('dashboardNav');
    if (!nav) return;
    const hasPicker = period === 'today' || period === 'weekly' || period === 'monthly' || period === 'yearly';
    nav.style.display = hasPicker ? 'flex' : 'none';
    if (!hasPicker) return;
    document.getElementById('dashboardNavLabel').textContent = rangeLabel || '';
    document.getElementById('dashboardNavPrev').disabled = !dashboardNav.canPrev;
    document.getElementById('dashboardNavNext').disabled = !dashboardNav.canNext;

    const label = document.getElementById('dashboardNavLabel');
    const monthSel = document.getElementById('dashboardMonthSel');
    const yearSel = document.getElementById('dashboardYearSel');
    const showYear = period === 'monthly' || period === 'yearly';
    const showMonth = period === 'monthly';
    const showDay = period === 'today';
    const daySel = document.getElementById('dashboardDaySel');
    label.style.display = (showYear || showMonth || showDay) ? 'none' : '';
    if (daySel) {
        daySel.style.display = showDay ? '' : 'none';
        // Also hide/show flatpickr's alt input (created separately from the original input)
        if (dashboardDatePicker && dashboardDatePicker.altInput) {
            dashboardDatePicker.altInput.style.display = showDay ? '' : 'none';
        }
        if (showDay) {
            // Update flatpickr instance with new min/max dates
            if (dashboardDatePicker) {
                dashboardDatePicker.set('minDate', dashboardNav.minDate);
                dashboardDatePicker.set('maxDate', dashboardNav.maxDate);
                if (dashboardNav.day) {
                    dashboardDatePicker.setDate(dashboardNav.day, false);
                }
            } else {
                // Initialize if not already done (shouldn't happen normally)
                initDashboardDatePicker();
            }
        }
    }
    setFinNavVisible(monthSel, showMonth);
    setFinNavVisible(yearSel, showYear);

    if (showYear && dashboardNav.minYear != null) {
        const selYear = period === 'monthly'
            ? Number((dashboardNav.month || '').split('-')[0])
            : dashboardNav.year;
        yearSel.innerHTML = '';
        for (let y = dashboardNav.maxYear; y >= dashboardNav.minYear; y--) {
            const opt = document.createElement('option');
            opt.value = y;
            opt.textContent = y;
            if (y === selYear) opt.selected = true;
            yearSel.appendChild(opt);
        }
    }
    if (showMonth) {
        const parts = (dashboardNav.month || '').split('-');
        const selYear = Number(parts[0]);
        const selMonth = Number(parts[1]);
        monthSel.innerHTML = '';
        FIN_MONTH_NAMES.forEach(function (name, idx) {
            const opt = document.createElement('option');
            opt.value = idx + 1;
            opt.textContent = name;
            if (selYear === dashboardNav.maxYear && idx + 1 > dashboardNav.maxMonth) opt.disabled = true;
            if (idx + 1 === selMonth) opt.selected = true;
            monthSel.appendChild(opt);
        });
    }
}

function dashboardNavPick() {
    const n = dashboardNav;
    const yearSel = document.getElementById('dashboardYearSel');
    const monthSel = document.getElementById('dashboardMonthSel');
    if (n.period === 'yearly') {
        n.year = Number(yearSel.value);
    } else if (n.period === 'monthly') {
        const y = Number(yearSel.value);
        let m = Number(monthSel.value);
        if (y === n.maxYear && m > n.maxMonth) m = n.maxMonth;
        n.month = y + '-' + String(m).padStart(2, '0');
    } else if (n.period === 'today') {
        // Get date from flatpickr instance
        if (dashboardDatePicker && dashboardDatePicker.selectedDates.length > 0) {
            const selectedDate = dashboardDatePicker.selectedDates[0];
            const year = selectedDate.getFullYear();
            const month = String(selectedDate.getMonth() + 1).padStart(2, '0');
            const day = String(selectedDate.getDate()).padStart(2, '0');
            n.day = `${year}-${month}-${day}`;
        } else {
            return; // no date selected, keep current
        }
    } else {
        return;
    }
dashboardPatientsState.page = 1;
    loadDashboardStats(n.period);
}

function dashboardNavStep(dir) {
    const n = dashboardNav;
    if ((dir < 0 && !n.canPrev) || (dir > 0 && !n.canNext)) return;

    if (n.period === 'weekly') {
        n.week = Math.max(0, n.week - dir);
    } else if (n.period === 'monthly' && n.month) {
        const parts = n.month.split('-');
        const d = new Date(Number(parts[0]), Number(parts[1]) - 1 + dir, 1);
        n.month = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0');
    } else if (n.period === 'yearly' && n.year) {
        n.year = n.year + dir;
    } else if (n.period === 'today' && n.day) {
        const parts = n.day.split('-');
        const d = new Date(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2]) + dir);
        n.day = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
        // Update flatpickr if it exists
        if (dashboardDatePicker) {
            dashboardDatePicker.setDate(n.day, false);
        }
    } else {
        return;
    }
dashboardPatientsState.page = 1;
    loadDashboardStats(n.period);
}
function openUnpaidPatientInMyPatients(patientId, patientName) {
    if (typeof showSection === 'function') showSection('mypatients');
    setTimeout(function () {
        if (typeof openCheckInfoModal === 'function') openCheckInfoModal(patientId, patientName);
    }, 200);
}