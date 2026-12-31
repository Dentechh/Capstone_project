/* Navy and gold calendar for the appointment form (admin and patient side). */
(function () {
    var c = '.flatpickr-calendar.cz-cal';
    var css = `
    ${c}{border-radius:16px!important;overflow:hidden;border:1px solid #cbd5e1!important;background:#fff!important;box-shadow:0 18px 40px rgba(15,23,42,.22)!important}
    ${c}::before,${c}::after{display:none!important}
    ${c} .flatpickr-months,${c} .flatpickr-month,${c} .flatpickr-weekdays,${c} span.flatpickr-weekday{background:#0b2a5e!important;color:#fff!important;fill:#fff!important}
    ${c} span.flatpickr-weekday{color:#e8c45a!important;font-weight:700}
    ${c} .flatpickr-current-month,${c} .flatpickr-current-month *{color:#fff!important;font-weight:700}
    ${c} .flatpickr-monthDropdown-months,${c} .flatpickr-monthDropdown-month{background:#0b2a5e!important}
    ${c} .flatpickr-prev-month,${c} .flatpickr-next-month{color:#fff!important;fill:#fff!important}
    ${c} .flatpickr-day{border-radius:10px;color:#1f2937!important;font-weight:600}
    ${c} .flatpickr-day:hover{background:#e8f0fe;border-color:#e8f0fe}
    ${c} .flatpickr-day.prevMonthDay,${c} .flatpickr-day.nextMonthDay{color:#64748b!important}
    ${c} .flatpickr-day.flatpickr-disabled{color:#b6c0cf!important;background:none!important;border-color:transparent!important;font-weight:400;cursor:not-allowed}
    ${c} .flatpickr-day.today{border:2px solid #c9a227!important}
    ${c} .flatpickr-day.selected{background:#0d47a1!important;border-color:#0d47a1!important;color:#fff!important}
    body.dark-mode ${c}{background:#1e293b!important;border-color:#334155!important}
    body.dark-mode ${c} .flatpickr-day{color:#e2e8f0!important}
    body.dark-mode ${c} .flatpickr-day.flatpickr-disabled{color:#475569!important}
    body.dark-mode ${c} .flatpickr-day:hover:not(.flatpickr-disabled){background:#334155;border-color:#334155}`;
    var style = document.createElement('style');
    style.textContent = css;
    document.head.appendChild(style);

    // the calendars are created by other scripts, so tag them when the form is used
    function tag() {
        ['admApptDate', 'admBirthday', 'scheduleDate', 'birthday'].forEach(function (id) {
            var input = document.getElementById(id);
            if (input && input._flatpickr) input._flatpickr.calendarContainer.classList.add('cz-cal');
        });
    }
    ['pointerdown', 'focusin', 'click'].forEach(function (type) {
        document.addEventListener(type, tag, true);
    });
    window.addEventListener('load', tag);
})();

/* Dr. Capizonda is filled in by default; the list still allows another dentist. */
(function () {
    var NAME = 'Dr. Julix Dionne Capizonda';
    function fill() {
        var field = document.getElementById('admDentistName');
        if (!field || field.value || field === document.activeElement) return;
        if (field.tagName === 'SELECT') {
            var match = Array.prototype.filter.call(field.options, function (o) {
                return o.text.indexOf('Capizonda') > -1;
            })[0];
            if (!match) return;
            field.value = match.value;
        } else {
            field.value = NAME;
        }
        field.dispatchEvent(new Event('change', { bubbles: true }));
    }
    // the form is reset and its lists load later, so keep checking while it is empty
    setInterval(fill, 700);
})();