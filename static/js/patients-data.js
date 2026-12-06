/* Patients Data page: same list as My Patients (same endpoint, so the same
   global A-Z sort, search and page numbers), but each row only has a Download
   button that gives that one patient's record as a Word (.docx) file. */
(function () {
    var state = window.patientsDataState = window.patientsDataState ||
        { page: 1, pageSize: 28, total: 0, totalPages: 1, sort: 'name_asc', search: '' };
    var requestId = 0;   // ignore a slow response that arrives after a newer one

    function esc(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function csrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.getAttribute('content') : '';
    }

    /* One card per patient, same markup/classes as the Accepted Patients
       cards: head (name + sub line), icon rows, one action button. */
    function row(icon, label, value) {
        return '<div class="appt-card__row">' +
            '<span class="appt-card__key">' +
            '<span class="material-symbols-rounded" aria-hidden="true">' + icon + '</span>' +
            esc(label) + '</span>' +
            '<span class="appt-card__val">' + esc(value) + '</span>' +
            '</div>';
    }

    function buildRow(p) {
        var card = document.createElement('div');
        var name = p.display_name || p.full_name || '';
        var hasId = !!p.patient_id;
        var hasAge = !(p.age === null || p.age === undefined || p.age === '');
        var sub = [hasAge ? p.age + ' yrs' : '', p.sex || ''].filter(Boolean).join(' \u00b7 ');

        card.className = 'patient-card appt-card';
        card.setAttribute('data-name', name);
        card.innerHTML =
            '<div class="appt-card__head">' +
            '<div class="p-info">' +
            '<strong class="appt-card__name">' + esc(name) + '</strong>' +
            '<span class="appt-card__service">' + esc(sub || 'Patient') + '</span>' +
            '</div></div>' +
            '<div class="appt-card__rows">' +
            row('cake', 'Birthday', p.birthday || '-') +
            row('diversity_1', 'Civil status', p.civil_status || '-') +
            row('call', 'Mobile number', p.contact_number || '-') +
            '</div>' +
            '<div class="appt-card__actions">' +
            '<button type="button" class="btn-action accept pd-download-btn"' +
            ' data-patient-id="' + esc(p.patient_id || '') + '"' +
            ' title="' + (hasId ? 'Download patient data (Word)' : 'No patient record linked yet') + '"' +
            ' aria-label="Download patient data as a Word document"' +
            (hasId ? '' : ' disabled') + '>' +
            '<span class="material-symbols-rounded" aria-hidden="true">download</span>' +
            '<span>Download</span>' +
            '</button></div>';
        return card;
    }

    function renderPagination() {
        var numbers = document.getElementById('patientsDataPageNumbers');
        var info = document.getElementById('patientsDataPageInfo');
        var prevBtn = document.getElementById('patientsDataPrevBtn');
        var nextBtn = document.getElementById('patientsDataNextBtn');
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
        var total = state.totalPages, current = state.page, pages = [], i;
        if (total <= 7) {
            for (i = 1; i <= total; i++) pages.push(i);
        } else {
            pages.push(1);
            if (current > 3) pages.push('...');
            for (i = Math.max(2, current - 1); i <= Math.min(total - 1, current + 1); i++) pages.push(i);
            if (current < total - 2) pages.push('...');
            pages.push(total);
        }
        pages.forEach(function (p) {
            if (p === '...') {
                var span = document.createElement('span');
                span.textContent = '\u2026';
                numbers.appendChild(span);
                return;
            }
            var btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn-action filter-btn';
            btn.textContent = p;
            if (p === current) btn.disabled = true;
            btn.addEventListener('click', function () { loadPatientsDataPage(p); });
            numbers.appendChild(btn);
        });
    }

    /* Same data-sort convention the My Patients buttons use, so the existing
       button CSS (highlight + arrow direction) applies unchanged:
       name button: asc = A-Z, desc = Z-A. date button: asc = Newest, desc = Oldest.
       The inactive button carries no data-sort. */
    function updateSortButtons() {
        var nameBtn = document.getElementById('sortPatientsDataBtn');
        var dateBtn = document.getElementById('sortPatientsDataDateBtn');
        var s = state.sort;
        function label(btn, text) {
            var el = btn.querySelector('.filter-btn__label');
            if (el) el.textContent = text;
        }
        if (nameBtn) {
            if (s.indexOf('name') === 0) {
                nameBtn.setAttribute('data-sort', s === 'name_asc' ? 'asc' : 'desc');
                label(nameBtn, s === 'name_asc' ? 'A-Z' : 'Z-A');
            } else {
                nameBtn.removeAttribute('data-sort');
            }
        }
        if (dateBtn) {
            if (s.indexOf('recent') === 0) {
                dateBtn.setAttribute('data-sort', s === 'recent_desc' ? 'asc' : 'desc');
                label(dateBtn, s === 'recent_desc' ? 'Newest' : 'Oldest');
            } else {
                dateBtn.removeAttribute('data-sort');
            }
        }
    }

    function loadPatientsDataPage(page) {
        var tbody = document.getElementById('patientsDataGrid');
        if (!tbody) return;
        if (page) state.page = parseInt(page, 10) || state.page;
        if (state.page < 1) state.page = 1;
        var myRequest = ++requestId;
        tbody.classList.add('is-switching');

        fetch('/admin/my_patients_page?page=' + encodeURIComponent(state.page) +
            '&page_size=' + encodeURIComponent(state.pageSize) +
            '&sort=' + encodeURIComponent(state.sort) +
            '&q=' + encodeURIComponent(state.search), { credentials: 'same-origin' })
            .then(function (res) { return res.json(); })
            .then(function (result) {
                if (myRequest !== requestId) return;
                if (!result.success) {
                    showToast(result.message || 'Failed to load patients.');
                    tbody.classList.remove('is-switching');
                    return;
                }
                tbody.innerHTML = '';
                (result.rows || []).forEach(function (p) { tbody.appendChild(buildRow(p)); });
                if (!(result.rows || []).length) {
                    tbody.innerHTML = '<div class="pd-empty">No patients found.</div>';
                }
                state.page = result.page || state.page;
                state.pageSize = result.page_size || state.pageSize;
                state.total = (typeof result.total === 'number') ? result.total : state.total;
                state.totalPages = Math.max(1, result.total_pages || state.totalPages);
                renderPagination();
                updateSortButtons();
                requestAnimationFrame(function () { tbody.classList.remove('is-switching'); });
            })
            .catch(function (err) {
                if (myRequest !== requestId) return;
                console.error('Load patients data error:', err);
                tbody.classList.remove('is-switching');
                showToast('Failed to load patients. Please try again.');
            });
    }
    window.loadPatientsDataPage = loadPatientsDataPage;

    window.togglePatientsDataNameSort = function () {
        state.sort = (state.sort === 'name_asc') ? 'name_desc' : 'name_asc';
        loadPatientsDataPage(1);
    };
    window.togglePatientsDataDateSort = function () {
        state.sort = (state.sort === 'recent_desc') ? 'recent_asc' : 'recent_desc';
        loadPatientsDataPage(1);
    };

    var searchTimer = null;
    window.filterPatientsData = function () {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(function () {
            var input = document.getElementById('patientsDataSearch');
            state.search = input ? input.value.trim() : '';
            loadPatientsDataPage(1);
        }, 250);
    };

    /* Download: POST with the CSRF token (so it is also written to the Activity
       Log like the other downloads). Done with fetch so that a problem shows a
       message here instead of replacing the page with an error. */
    function downloadPatientDocx(btn) {
        var patientId = btn.getAttribute('data-patient-id');
        if (!patientId) return;
        btn.disabled = true;
        showToast('Preparing the Word file...');

        fetch('/admin/patient_docx', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Content-Type': 'application/x-www-form-urlencoded',
                'X-CSRFToken': csrfToken()
            },
            body: 'patient_id=' + encodeURIComponent(patientId)
        })
            .then(function (res) {
                if (!res.ok) {
                    return res.json().catch(function () { return {}; }).then(function (data) {
                        throw new Error(data.message || 'Could not download the file.');
                    });
                }
                var disposition = res.headers.get('Content-Disposition') || '';
                var match = /filename="?([^";]+)"?/i.exec(disposition);
                var filename = match ? match[1] : 'PatientData.docx';
                return res.blob().then(function (blob) { return { blob: blob, filename: filename }; });
            })
            .then(function (file) {
                var url = URL.createObjectURL(file.blob);
                var link = document.createElement('a');
                link.href = url;
                link.download = file.filename;
                document.body.appendChild(link);
                link.click();
                document.body.removeChild(link);
                setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
                showToast('Download started.', 'success');
            })
            .catch(function (err) {
                console.error('Patient docx error:', err);
                showToast(err.message || 'Could not download the file.');
            })
            .then(function () { btn.disabled = false; });
    }

    document.addEventListener('click', function (event) {
        var btn = event.target.closest ? event.target.closest('.pd-download-btn') : null;
        if (!btn || btn.disabled) return;
        downloadPatientDocx(btn);
    });

    document.addEventListener('DOMContentLoaded', function () {
        var prevBtn = document.getElementById('patientsDataPrevBtn');
        var nextBtn = document.getElementById('patientsDataNextBtn');
        if (prevBtn) prevBtn.addEventListener('click', function () {
            if (state.page > 1) loadPatientsDataPage(state.page - 1);
        });
        if (nextBtn) nextBtn.addEventListener('click', function () {
            if (state.page < state.totalPages) loadPatientsDataPage(state.page + 1);
        });
    });
})();