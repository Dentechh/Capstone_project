// The section the page was opened on (captured before any other script runs).
var __adminInitialHash = window.location.hash.substring(1);
var __adminSectionRestored = false;

function showSection(sectionId) {
            // Remember the open section in the address bar, so a reload (or a
            // restored tab) comes back to the same place instead of the Dashboard.
            if (__adminSectionRestored) {
                try {
                    if (window.location.hash.substring(1) !== sectionId) {
                        history.replaceState(null, '', '#' + sectionId);
                    }
                } catch (e) { /* history unavailable: nothing to remember */ }
            }
            document.querySelectorAll('.nav-item').forEach(nav => nav.classList.remove('active'));
            const activeNav = document.getElementById('nav-' + sectionId);
            if (activeNav) activeNav.classList.add('active');

            document.querySelectorAll('.content-section').forEach(section => {
                section.classList.remove('active-section');
            });

            const target = document.getElementById('section-' + sectionId);
            if (target) target.classList.add('active-section');

            const titles = {
                'inventory': 'Inventory',
                'settings': 'Clinic Settings',
                'dashboard': 'Dashboard',
                'clinicoverview': 'Clinic Overview',
                'financialreports': 'Financial Reports',
                'doctorscalendar': 'Doctors Calendar',
                'appointments': 'Appointment Requests',
                'WeeklyClients': 'Accepted Patients',
                'records': 'Patient Database',
                'patientdashboard': 'Patient Dashboard',
                'mypatients': 'My Patients',
                'patientsdata': 'Patients Data',
                'usermanagement': 'User Management',
                'activitylog': 'Activity Log',
                'messages': 'Messages',
            };
            const titleIcons = {
                'inventory': 'inventory_2',
                'settings': 'settings',
                'dashboard': 'dashboard',
                'clinicoverview': 'stethoscope',
                'financialreports': 'payments',
                'doctorscalendar': 'calendar_month',
                'appointments': 'event_available',
                'WeeklyClients': 'groups',
                'records': 'database',
                'patientdashboard': 'person',
                'mypatients': 'people',
                'patientsdata': 'file_save',
                'usermanagement': 'manage_accounts',
                'activitylog': 'history',
                'messages': 'chat',
            };
            document.getElementById('page-title').innerText = titles[sectionId] || 'Admin Panel';
            const titleBadgeIcon = document.querySelector('.page-title-badge .material-symbols-rounded');
            if (titleBadgeIcon) titleBadgeIcon.textContent = titleIcons[sectionId] || 'admin_panel_settings';

            // Lazy-load the four big lists the first time their tab is opened,
            // so opening the dashboard itself doesn't read them from Firestore.
            loadSectionOnce(sectionId);

            // Unpaid Procedures table: refetch each time Financial Reports is
            // opened so it reflects payments taken since. The server answers
            // from its cache, so this is cheap.
            if (sectionId === 'financialreports' && typeof loadUnpaidProcedures === 'function') {
                loadUnpaidProcedures();
            }
            if (sectionId === 'financialreports' && typeof loadBracesUnpaidProcedures === 'function') {
                loadBracesUnpaidProcedures();
            }

            // Messages inbox: poll only while its tab is the one showing.
            if (window.AdminMessages) {
                if (sectionId === 'messages') AdminMessages.start(); else AdminMessages.stop();
            }

            // Activity Log: pick up anything done since it was last opened
            // (only if it has been a minute; the function decides).
            if (sectionId === 'activitylog' && typeof activityLogOpened === 'function') {
                activityLogOpened();
            }

            // Clinic Overview: greeting + today's schedule (refetches at most once a minute).
            if (sectionId === 'clinicoverview' && typeof clinicOverviewOpened === 'function') {
                clinicOverviewOpened();
            }

            // Dashboard: a save elsewhere flagged its numbers as old.
            // Refresh them now that the tab is actually being looked at, instead
            // of fetching in the background while the lists are loading.
            if (sectionId === 'dashboard' && window._overviewStale && typeof adminRefreshOverview === 'function') {
                window._overviewStale = false;
                adminRefreshOverview();
            }

            // Patient Dashboard tab clicked directly: keep showing the last patient
            // that was opened. Only show the empty state if none has been opened.
            // window._patientDashboardOpening is set true only by openPatientDashboard
            // right before this call.
            var fromOpen = window._patientDashboardOpening === true;
            window._patientDashboardOpening = false;
            if (sectionId === 'patientdashboard' && !fromOpen && !window.currentPatientUid) {
                resetPatientDashboardToEmpty();
            }
        }

        // section id -> [load-more button, cursor holder, container to clear]
        const LAZY_SECTIONS = {
            appointments: ['appointmentsLoadMoreBtn', 'appointmentsCursor', '#appointmentsTable tbody'],
            WeeklyClients: ['weeklyClientsLoadMoreBtn', 'weeklyClientsCursor', '#weeklyClientsGrid'],
            usermanagement: ['userMgmtLoadMoreBtn', 'userMgmtCursor', '#userManagementTable tbody']
        };
        window._lazyLoaded = window._lazyLoaded || {};

        function loadSectionOnce(sectionId) {
            if (sectionId === 'mypatients') {
                if (window._lazyLoaded.mypatients) return;
                const container = document.querySelector('#myPatientsTable tbody');
                if (!container) return;
                window._lazyLoaded.mypatients = true;
                container.innerHTML = '';
                if (typeof loadMyPatientsPage === 'function') loadMyPatientsPage(1);
                return;
            }
            if (sectionId === 'patientsdata') {
                if (window._lazyLoaded.patientsdata) return;
                window._lazyLoaded.patientsdata = true;
                if (typeof loadPatientsDataPage === 'function') loadPatientsDataPage(1);
                return;
            }
            const cfg = LAZY_SECTIONS[sectionId];
            if (!cfg || window._lazyLoaded[sectionId]) return;
            const btn = document.getElementById(cfg[0]);
            const cursor = document.getElementById(cfg[1]);
            const container = document.querySelector(cfg[2]);
            if (!btn || !cursor || !container) return;

            window._lazyEverLoaded = window._lazyEverLoaded || {};
            var isReload = !!window._lazyEverLoaded[sectionId];
            window._lazyEverLoaded[sectionId] = true;

            window._lazyLoaded[sectionId] = true;
            container.innerHTML = '';            // drop anything inserted locally before the first load
            cursor.setAttribute('data-cursor', '');   // empty cursor = first page
            btn.style.display = '';

            // After an earlier load the button can be left disabled and still reading
            // "Loading..." (its last page had nothing more to fetch). A disabled
            // button ignores click(), which left the list empty with "Loading..."
            // for good. Put it back to a clickable state first.
            btn.disabled = false;
            btn.removeAttribute('disabled');
            if (/loading/i.test(btn.textContent || '')) btn.textContent = 'Load More';

            btn.click();                         // reuses the existing Load More handler
            if (isReload) lazyReloadWatchdog(sectionId, container, btn);
        }

        // Safety net for a RE-load only: if the list is still empty and the button
        // still says "Loading..." after 15 seconds, fall back to one full page
        // reload (the address bar remembers the section, so you return to the same
        // place). Never repeats within 2 minutes, so it can not loop.
        function lazyReloadWatchdog(sectionId, container, btn) {
            setTimeout(function () {
                var stuck = container.children.length === 0 && /loading/i.test(btn.textContent || '');
                var active = document.querySelector('.content-section.active-section');
                if (!stuck || !active || active.id !== 'section-' + sectionId) return;
                try {
                    var last = Number(sessionStorage.getItem('lazyReloadAt') || 0);
                    if (Date.now() - last < 120000) return;
                    sessionStorage.setItem('lazyReloadAt', String(Date.now()));
                } catch (e) { return; }
                window.location.reload();
            }, 15000);
        }

        function openPatientDashboard(
            name,
            lastname,
            uid,
            birthday,
            sex,
            age,
            middlename,
            nationality,
            religion,
            occupation,
            civilstatus,
            contact,
            service,
            Patient_unq_id,
            q1,
            q2,
            q3,
            q4,
            q5,
            q6,
            q7,
            q9,
            q2_spec,
            q3_spec,
            q4_spec,
            q5_spec,
            q7_spec,
            q9_spec,
            w_preg,
            w_nurse,
            w_pill
        ) {

            var pdFullName = (name || 'Unknown') + " " + (lastname || '');

            document.getElementById('pd-name').innerText = pdFullName;
            // The "Account No" wording now lives in the markup, so #pd-id holds only
            // the uid. Anything that reads it must not expect the old prefixed string.
            document.getElementById('pd-id').innerText = uid || '';

            // Avatar: show initials straight away, then upgrade to the uploaded
            // picture if this account has one. A patient with no account document,
            // or one that never chose a picture, keeps the default avatar.
            renderPatientAvatar(pdFullName, uid);

            // Never default a missing Sex to a real gender value -- showing an
            // unknown patient's sex as "Female" is wrong data, not a placeholder.
            document.getElementById('pd-gender').innerText = sex || 'Not set';
            document.getElementById('pd-age').innerText = age || 'N/A';
            syncWomensHealthVisibility(sex);

            document.getElementById('pd-disp-fullname').innerText =
                (name || 'Unknown') + " " + (lastname || '');
            document.getElementById('pd-disp-middlename').innerText = middlename || 'Unknown';
            document.getElementById('pd-disp-birthday').innerText = birthday || 'Unknown';

            document.getElementById('pd-disp-nationality').innerText = nationality || 'Unknown';
            document.getElementById('pd-disp-religion').innerText = religion || 'Unknown';
            document.getElementById('pd-disp-occupation').innerText = occupation || 'Unknown';
            document.getElementById('pd-disp-civilstatus').innerText = civilstatus || 'Unknown';

            document.getElementById('pd-disp-contact').innerText = contact || 'Unknown';
            document.getElementById('pd-disp-service').innerText = service || 'Unknown';

            document.getElementById('pd-disp-Patient_unq_id').innerText = Patient_unq_id || 'Unknown';
            document.getElementById('td-Patient_unq_id').innerText = Patient_unq_id || 'Unknown';
            document.getElementById('td-history-uid').innerText = uid || 'Unknown';
            // 🧠 IMPORTANT: store correct patient record ID globally
            window.currentPatientId = Patient_unq_id;
            window.currentPatientUid = uid;

            // Blood type - hardcoded
            var pdBloodEl = document.getElementById('pd-blood');
            if (pdBloodEl) pdBloodEl.innerText = 'O+';

            // Medical History
            setCheckbox('q1-check', q1);
            setCheckbox('q2-check', q2);
            setCheckbox('q3-check', q3);
            setCheckbox('q4-check', q4);
            setCheckbox('q5-check', q5);
            setCheckbox('q6-check', q6);
            setCheckbox('q7-check', q7);
            setCheckbox('q9-check', q9);

            setSpec('q2-spec', q2_spec);
            setSpec('q3-spec', q3_spec);
            setSpec('q4-spec', q4_spec);
            setSpec('q5-spec', q5_spec);
            setSpec('q7-spec', q7_spec);
            setSpec('q9-spec', q9_spec);

            // Women's Health
            setCheckbox('w-preg-check', w_preg);
            setCheckbox('w-nurse-check', w_nurse);
            setCheckbox('w-pill-check', w_pill);

            // Flag so showSection() knows this call comes from opening a real
            // patient (which already filled the dashboard) rather than a direct
            // click on the Patient Dashboard tab, which should show an empty state.
            window._patientDashboardOpening = true;
            showSection('patientdashboard');

            // Show treatment section
            var tdSection = document.getElementById('td-treatment-section');
            if (tdSection) tdSection.style.display = 'block';

            if (typeof loadTreatmentPlan === 'function') loadTreatmentPlan(uid, Patient_unq_id);

            // ✅ FIX: always use Patient_unq_id, NOT uid
            loadTreatmentNotes(Patient_unq_id);
            loadOpenPlans(Patient_unq_id, uid);

            // Load Visit History
            fetch(`/get_patient/${uid}`)
                .then(res => res.json())
                .then(data => {

                    // Sex can be missing on the button that opened this dashboard: it comes
                    // from the Approve record, and older records predate that field. The
                    // account keeps the latest accepted value, which get_patient now exposes
                    // as "sex", so use it as the fallback. Women's Health visibility has to
                    // follow the resolved value, not the earlier possibly-empty one.
                    var fetchedSex = (data && data.sex ? String(data.sex) : '').trim();
                    if (fetchedSex && !(sex || '').trim()) {
                        document.getElementById('pd-gender').innerText = fetchedSex;
                        syncWomensHealthVisibility(fetchedSex);
                    }

                    const history = document.getElementById("pd-visit-history");
                    history.innerHTML = "";

                    const procedures = data.Done_procedure || [];
                    setVisitCount(procedures.length);

                    if (procedures.length === 0) {

                        renderVisitHistoryEmpty(history, 'event_busy', 'No visit history found.');
                        return;
                    }

                    // Newest visit first. The chart button looks a visit up by its
                    // position, so the stored list must be in the same order.
                    window.currentProcedures = procedures.slice().sort(function (x, y) {
                        return String(y.date || '').localeCompare(String(x.date || ''));
                    });

                    renderVisitRows(history, window.currentProcedures, 5);
                })
                .catch(function () {
                    renderVisitHistoryEmpty(
                        document.getElementById("pd-visit-history"),
                        'error',
                        'Could not load visit history. Please try again.'
                    );
                    setVisitCount(null);
                });
        }

        /** Visit History rows: the newest `limit` visits, then "Load more". */
        function renderVisitRows(tbody, visits, limit) {
            var rows = visits.slice(0, limit).map(function (p, index) {
                var tooth = String(p.tooth || '-')
                    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                return `
        <tr>
            <td>${formatDentistName(p.dentist)}</td>
            <td class="pd-visits__chart">
                <button type="button" class="pd-icon-btn"
                    onclick="openChartViewModal(${index})"
                    title="View dental chart"
                    aria-label="View dental chart for visit ${index + 1}">
                    <span class="material-symbols-rounded" aria-hidden="true">visibility</span>
                </button>
            </td>
            <td>${p.date || ""}</td>
            <td>${tooth}</td>
            <td>${p.procedure || ""}</td>
            <td class="pd-visits__fee">₱${p.paid || 0}</td>
            <td>${formatApptDateTime(p.next_appointment) || ""}</td>
        </tr>`;
            }).join('');

            var left = visits.length - limit;
            if (left > 0) {
                rows += '<tr><td colspan="7" style="text-align:center">' +
                    '<button type="button" class="pd-load-more" style="padding:10px 22px;' +
                    'border:1px solid #c9d6ea;border-radius:10px;background:#fff;color:#0d47a1;' +
                    'font:600 14px \'Kumbh Sans\',sans-serif;cursor:pointer">' +
                    'Load more (' + left + ' older)</button></td></tr>';
            }
            tbody.innerHTML = rows;

            var more = tbody.querySelector('.pd-load-more');
            if (more) {
                more.onclick = function () {
                    renderVisitRows(tbody, visits, limit + 5);
                };
            }
        }

        /**
         * Reset the Patient Dashboard to its empty state: no patient selected,
         * all identity/medical fields cleared, visit history back to the
         * placeholder, treatment records panel hidden. Used when the Patient
         * Dashboard tab is clicked directly instead of opening a patient first.
         */
        function resetPatientDashboardToEmpty() {
            var nameEl = document.getElementById('pd-name');
            if (nameEl) nameEl.textContent = 'Patient Name';

            var idEl = document.getElementById('pd-id');
            if (idEl) idEl.textContent = '';

            var genderEl = document.getElementById('pd-gender');
            if (genderEl) genderEl.textContent = '-';

            var ageEl = document.getElementById('pd-age');
            if (ageEl) ageEl.textContent = 'N/A';

            ['pd-disp-fullname','pd-disp-middlename','pd-disp-birthday',
             'pd-disp-nationality','pd-disp-religion','pd-disp-occupation',
             'pd-disp-civilstatus','pd-disp-contact','pd-disp-service',
             'pd-disp-Patient_unq_id'].forEach(function (fieldId) {
                var el = document.getElementById(fieldId);
                if (el) el.textContent = fieldId === 'pd-disp-fullname' ? '' : '-';
            });

            var tdId = document.getElementById('td-Patient_unq_id');
            if (tdId) tdId.textContent = '-';
            var tdUid = document.getElementById('td-history-uid');
            if (tdUid) tdUid.textContent = 'Unknown';

            // Medical history + women's health: clear to "-" (not answered)
            ['q1-check','q2-check','q3-check','q4-check','q5-check','q6-check',
             'q7-check','q9-check','w-preg-check','w-nurse-check','w-pill-check'
            ].forEach(function (id) {
                var el = document.getElementById(id);
                if (!el) return;
                var span = el.querySelector('.pd-check__value');
                if (span) {
                    span.textContent = '-';
                    span.classList.remove('is-yes', 'is-no');
                }
            });
            ['q2-spec','q3-spec','q4-spec','q5-spec','q7-spec','q9-spec'].forEach(function (id) {
                setSpec(id, '');
            });

            syncWomensHealthVisibility('');

            // Visit history back to the empty placeholder
            var history = document.getElementById('pd-visit-history');
            if (history) {
                history.innerHTML = '<tr><td colspan="7">' +
                    '<div class="pd-empty">' +
                    '<span class="material-symbols-rounded pd-empty__icon" aria-hidden="true">person_search</span>' +
                    '<span class="pd-empty__text">Select a patient to view visit history.</span>' +
                    '</div>' +
                    '</td></tr>';
            }
            setVisitCount(null);

            // Hide the treatment records panel until a patient is opened
            var tdSection = document.getElementById('td-treatment-section');
            if (tdSection) tdSection.style.display = 'none';
            if (typeof resetTreatmentPlan === 'function') resetTreatmentPlan();

            // No patient is currently selected
            window.currentPatientId = null;
            window.currentPatientUid = null;
        }

        /**
         * Empty/error row for the Visit History table.
         *
         * All three states (nothing selected, no visits, load failed) go through here
         * so they look the same instead of being a bare centred sentence.
         */
        function renderVisitHistoryEmpty(tbody, icon, message) {
            if (!tbody) return;
            // Static strings only -- no patient data is interpolated into markup.
            tbody.innerHTML =
                '<tr><td colspan="7">' +
                '<div class="pd-empty">' +
                '<span class="material-symbols-rounded pd-empty__icon" aria-hidden="true">' + icon + '</span>' +
                '<span class="pd-empty__text">' + message + '</span>' +
                '</div>' +
                '</td></tr>';
        }

        /**
         * Visit count badge in the Visit History panel header.
         *
         * null clears it back to hidden, which is what a failed load should show --
         * "0 visits" would claim the patient has no history, and we do not know that.
         */
        function setVisitCount(count) {
            var badge = document.getElementById('pd-visits-count');
            if (!badge) return;
            if (count === null || count === undefined) {
                badge.hidden = true;
                badge.textContent = '';
                return;
            }
            badge.textContent = count === 1 ? '1 visit' : count + ' visits';
            badge.hidden = count === 0;
        }


        /**
         * Avatar for the Patient Dashboard header.
         *
         * Starts on the initials badge (always available, never waits on the
         * network), then asks the server for the patient's uploaded picture and
         * swaps it in only if one exists. An account with no picture, a missing
         * account document, a failed request, or a broken image URL all keep the
         * initials badge, so the header is never left blank or broken.
         */
        function renderPatientAvatar(fullName, uid) {
            var img = document.getElementById('pd-avatar-img');
            var initialsEl = document.getElementById('pd-avatar-initials');

            var initials = (fullName || '').trim().split(/\s+/)
                .filter(Boolean)
                .slice(0, 2)
                .map(function (part) { return part.charAt(0); })
                .join('')
                .toUpperCase();

            if (initialsEl) initialsEl.textContent = initials || '?';

            if (!img) return;

            img.style.display = 'none';
            img.onerror = function () {
                img.style.display = 'none';
            };

            if (!uid) return;

            fetch('/admin/patient_avatar', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ uid: uid })
            })
                .then(function (res) { return res.json(); })
                .then(function (data) {
                    if (data && data.profile_pic) {
                        img.src = data.profile_pic;
                        img.style.display = 'block';
                    }
                })
                .catch(function () { /* keep the initials badge */ });
        }




        function setCheckbox(id, value) {
            var el = document.getElementById(id);
            if (el) {
                var span = el.querySelector('.pd-check__value') || el.querySelector('span');
                if (span) {
                    var yes = (value === 'Y' || value === 'Yes' || value === 'yes');
                    span.innerText = yes ? 'Yes' : 'No';
                    // State comes from these classes now; the inline colour is
                    // cleared so it can't keep overriding them.
                    span.classList.toggle('is-yes', yes);
                    span.classList.toggle('is-no', !yes);
                    span.style.color = '';
                }
            }
        }

        /**
         * Hide the Women's Health block for a male patient.
         *
         * Those questions (pregnant / nursing / birth control) can't apply to a male
         * patient, so showing them just adds noise. Anything that is not explicitly
         * Male -- Female, blank, or an unexpected value -- keeps the block visible,
         * because a section we can't prove is irrelevant may still hold real answers.
         */
        function syncWomensHealthVisibility(sex) {
            var block = document.getElementById('pd-womens-block');
            if (!block) return;
            var isMale = /^(m|male)$/i.test((sex || '').trim());
            block.hidden = isMale;
            block.style.display = isMale ? 'none' : '';
        }

        function setSpec(id, value) {
            var el = document.getElementById(id);
            if (el) {
                el.innerText = value ? '(' + value + ')' : '';
            }
        }

        function filterPatients() {
            var input = document.getElementById('patientSearch').value.toUpperCase();
            var table = document.getElementById('recordsTable');
            var tr = table.getElementsByTagName('tr');
            for (var i = 1; i < tr.length; i++) {
                var td = tr[i].getElementsByTagName('td')[1];
                if (td) {
                    var textValue = td.textContent || td.innerText;
                    tr[i].style.display = textValue.toUpperCase().indexOf(input) > -1 ? '' : 'none';
                }
            }
        }

        // Sort buttons now contain an icon plus a label, so write the
        // label into its own span. textContent would delete the icon.
        function setFilterSortLabel(btn, label) {
            var el = btn.querySelector('.filter-btn__label');
            if (el) {
                el.textContent = label;
                return;
            }
            btn.textContent = label;
        }

        function sortMyPatients(forceAsc) {
            var table = document.getElementById('myPatientsTable');
            var tbody = table.querySelector('tbody');
            var rows = Array.from(tbody.querySelectorAll('tr'));
            var sortBtn = document.getElementById('sortMyPatientsBtn');
            var isAsc;
            if (forceAsc === true) isAsc = true;
            else if (forceAsc === false) isAsc = false;
            else isAsc = sortBtn.getAttribute('data-sort') !== 'asc';
            sortBtn.setAttribute('data-sort', isAsc ? 'asc' : 'desc');
            setFilterSortLabel(sortBtn, isAsc ? 'A-Z' : 'Z-A');
            rows.sort(function (a, b) {
                var aName = a.querySelector('td[data-cell="name"]') ? a.querySelector('td[data-cell="name"]').textContent.toLowerCase() : '';
                var bName = b.querySelector('td[data-cell="name"]') ? b.querySelector('td[data-cell="name"]').textContent.toLowerCase() : '';
                if (aName < bName) return isAsc ? -1 : 1;
                if (aName > bName) return isAsc ? 1 : -1;
                return 0;
            });
            rows.forEach(function (row) {
                tbody.appendChild(row);
            });
            if (typeof renumberMyPatients === 'function') renumberMyPatients();
        }

        function sortMyPatientsByDate() {
            var table = document.getElementById('myPatientsTable');
            var tbody = table.querySelector('tbody');
            var rows = Array.from(tbody.querySelectorAll('tr'));
            var sortBtn = document.getElementById('sortMyPatientsDateBtn');
            var isNewest = sortBtn.getAttribute('data-sort') !== 'asc';
            sortBtn.setAttribute('data-sort', isNewest ? 'asc' : 'desc');
            setFilterSortLabel(sortBtn, isNewest ? 'Newest' : 'Oldest');
            rows.sort(function (a, b) {
                var aVal = a.getAttribute('data-recent-appointment');
                var bVal = b.getAttribute('data-recent-appointment');
                var aDate = aVal ? new Date(aVal) : new Date(0);
                var bDate = bVal ? new Date(bVal) : new Date(0);
                if (isNewest) {
                    return bDate - aDate;
                } else {
                    return aDate - bDate;
                }
            });
            rows.forEach(function (row) {
                tbody.appendChild(row);
            });
            if (typeof renumberMyPatients === 'function') renumberMyPatients();
        }

        function filterWeeklyClients() {
            var input = document.getElementById('weeklyClientSearch').value.toUpperCase();
            var grid = document.getElementById('weeklyClientsGrid');
            var cards = grid.querySelectorAll('.patient-card');
            cards.forEach(function (card) {
                var name = card.getAttribute('data-name') || '';
                var text = card.textContent || '';
                card.style.display = text.toUpperCase().indexOf(input) > -1 ? '' : 'none';
            });
        }

        function sortWeeklyClients() {
            var grid = document.getElementById('weeklyClientsGrid');
            var cards = Array.from(grid.querySelectorAll('.patient-card'));
            var sortBtn = document.getElementById('sortWeeklyClientsBtn');
            var isAsc = sortBtn.getAttribute('data-sort') !== 'asc';
            sortBtn.setAttribute('data-sort', isAsc ? 'asc' : 'desc');
            setFilterSortLabel(sortBtn, isAsc ? 'A-Z' : 'Z-A');
            cards.sort(function (a, b) {
                var aName = (a.getAttribute('data-name') || '').toLowerCase();
                var bName = (b.getAttribute('data-name') || '').toLowerCase();
                if (aName < bName) return isAsc ? -1 : 1;
                if (aName > bName) return isAsc ? 1 : -1;
                return 0;
            });
            cards.forEach(function (card) {
                grid.appendChild(card);
            });
        }

        function sortWeeklyClientsByDate() {
            var grid = document.getElementById('weeklyClientsGrid');
            var cards = Array.from(grid.querySelectorAll('.patient-card'));
            var sortBtn = document.getElementById('sortWeeklyClientsDateBtn');
            var isNewest = sortBtn.getAttribute('data-sort') !== 'asc';
            sortBtn.setAttribute('data-sort', isNewest ? 'asc' : 'desc');
            setFilterSortLabel(sortBtn, isNewest ? 'Newest' : 'Oldest');
            cards.sort(function (a, b) {
                var aDate = new Date(a.getAttribute('data-accepted-at') || '');
                var bDate = new Date(b.getAttribute('data-accepted-at') || '');
                if (isNewest) {
                    return bDate - aDate;
                } else {
                    return aDate - bDate;
                }
            });
            cards.forEach(function (card) {
                grid.appendChild(card);
            });
        }

        document.addEventListener('click', function (e) {
            var btn = e.target.closest('.check-profile-btn');
            if (!btn) return;

            openPatientDashboard(
                btn.getAttribute('data-name'),
                btn.getAttribute('data-lastname'),
                btn.getAttribute('data-uid'),
                btn.getAttribute('data-birthday'),
                btn.getAttribute('data-sex'),
                btn.getAttribute('data-age'),
                btn.getAttribute('data-middlename'),
                btn.getAttribute('data-nationality'),
                btn.getAttribute('data-religion'),
                btn.getAttribute('data-occupation'),
                btn.getAttribute('data-civilstatus'),
                btn.getAttribute('data-contact'),
                btn.getAttribute('data-service'),
                btn.getAttribute('data-Patient_unq_id'),
                btn.getAttribute('data-q1'),
                btn.getAttribute('data-q2'),
                btn.getAttribute('data-q3'),
                btn.getAttribute('data-q4'),
                btn.getAttribute('data-q5'),
                btn.getAttribute('data-q6'),
                btn.getAttribute('data-q7'),
                btn.getAttribute('data-q9'),
                btn.getAttribute('data-q2_spec'),
                btn.getAttribute('data-q3_spec'),
                btn.getAttribute('data-q4_spec'),
                btn.getAttribute('data-q5_spec'),
                btn.getAttribute('data-q7_spec'),
                btn.getAttribute('data-q9_spec'),
                btn.getAttribute('data-w-preg'),
                btn.getAttribute('data-w-nurse'),
                btn.getAttribute('data-w-pill')
            );
        });

        var saveBtn = document.getElementById('td-save-btn');
        var addBtn = document.getElementById('td-add-row-btn');
        if (addBtn) addBtn.addEventListener('click', addTreatmentRow);

        // Delete a Treatment Records row. Delegated from the tbody so it covers
        // the placeholder row in the markup and every row appendRow() builds,
        // now and in the future, without per-row wiring.
        //
        // Nothing tracks rows by index -- saveTreatmentNotes() and the FormData
        // submit both walk the live <tr> list -- so removing the element is the
        // whole delete. What matters is tearing down what those rows own first:
        // each enhanced <select> can have its option panel portalled to <body>,
        // and each date field owns a flatpickr calendar also appended to <body>.
        // Dropping the <tr> alone would orphan both on the page.
        (function wireTreatmentRowDelete() {
            var tbody = document.querySelector('#td-treatment-table tbody');
            if (!tbody) return;

            tbody.addEventListener('click', function (e) {
                var btn = e.target.closest('[data-td-delete-row]');
                if (!btn) return;
                var row = btn.closest('tr');
                if (!row) return;

                // The panel reads "one row per treatment", so keep at least one:
                // deleting the last row would leave an empty tbody, and both
                // save paths plus the empty-state handling assume rows exist.
                var rows = tbody.querySelectorAll('tr');
                if (rows.length <= 1) {
                    showToast('At least one treatment row is required.');
                    return;
                }

                doDeleteTreatmentRow(row);
            });
        })();

        // Removes one row and releases the body-level nodes it owned. Split out
        // so it can be called from the click handler and, if ever needed, from
        // elsewhere without duplicating the cleanup.
        function doDeleteTreatmentRow(row) {
            // Undo the .adm-select wrappers first: their panels live on <body>
            // while open and would otherwise outlive the row.
            if (typeof window.admDestroySelects === 'function') {
                window.admDestroySelects(row);
            }

            // flatpickr appends its calendar to <body> and only removes it on
            // destroy(), so the instance has to be told.
            row.querySelectorAll('input.adm-date-native').forEach(function (input) {
                if (input._flatpickr && typeof input._flatpickr.destroy === 'function') {
                    input._flatpickr.destroy();
                }
            });

            row.remove();
        }

        // Procedure change -> rebuild that row's Plan choices; Plan change -> lock/unlock Value.
        (function wirePlanCells() {
            var tbody = document.querySelector('#td-treatment-table tbody');
            if (!tbody) return;
            tbody.addEventListener('change', function (e) {
                var tr = e.target.closest('tr');
                if (!tr) return;
                if (e.target.classList.contains('td-procedure')) {
                    delete tr.dataset.wantedPlan;
                    tdApplyToothMode(tr);
                    refreshPlanCell(tr, '');
                    tdApplyNextApptMode(tr, { procedureChanged: true });
                } else if (e.target.classList.contains('td-date')) {
                    // Braces: the next appointment follows the visit date
                    // until the dentist picks a different date by hand.
                    tdApplyNextApptMode(tr, { visitDateChanged: true });
                } else if (e.target.classList.contains('td-area')) {
                    var toothBox = tr.querySelector('.td-tooth');
                    if (toothBox) toothBox.value = e.target.value;
                } else if (e.target.classList.contains('td-plan')) {
                    delete tr.dataset.wantedPlan;
                    e.target.style.outline = e.target.value === '' ? '2px solid #c9a227' : '';
                    applyPlanMode(tr);
                }
            });
        })();

        // Treatments offered in every Procedure dropdown. These are the defaults;
        // Settings -> Treatments replaces them through window.tdSetTreatmentOptions().
        // "Other" is always the last choice.
        var TD_TREATMENT_OPTIONS = [
            'Dental Consultation', 'Oral Prophylaxis (Cleaning)', 'Tooth Restoration (Pasta)',
            'Tooth Extraction (Gabot)', 'Dentures (Pustiso)', 'Crowns and Bridges',
            'Teeth Whitening', 'Fluoride Treatment', 'Pit and Fissure Sealant',
            'Wisdom Teeth Removal', 'Root Canal Treatment', 'Periapical Xray', 'Orthodontic Braces'
        ];

        // <option> list for one Procedure select. A saved procedure that is no longer
        // in the list still shows, so an old record never loses its value.
        function tdProcedureOptionsHtml(selected) {
            var cur = String(selected || '').trim();
            var names = TD_TREATMENT_OPTIONS.slice();
            if (cur && cur !== 'Other' && names.indexOf(cur) === -1) names.push(cur);
            var html = '<option value="" disabled' + (!cur ? ' selected' : '') + '>Select Procedure</option>';
            names.forEach(function (n) {
                html += '<option value="' + escHtml(n) + '"' + (n === cur ? ' selected' : '') + '>' + escHtml(n) + '</option>';
            });
            html += '<option value="Other"' + (cur === 'Other' ? ' selected' : '') + '>Other</option>';
            return html;
        }

        // settings.js calls this when the Settings -> Treatments list loads or changes.
        // Procedure selects already on screen are rebuilt and keep their current choice.
        window.tdSetTreatmentOptions = function (list) {
            if (!list || !list.length) return;       // keep the defaults if the list could not load
            TD_TREATMENT_OPTIONS.length = 0;
            list.forEach(function (n) { if (TD_TREATMENT_OPTIONS.indexOf(n) === -1) TD_TREATMENT_OPTIONS.push(n); });
            document.querySelectorAll('select.td-procedure').forEach(function (sel) {
                sel.innerHTML = tdProcedureOptionsHtml(sel.value);
            });
        };

        var TD_MEDICINE_OPTIONS = ['None', 'Mefenamic Acid', 'Tranexamic Acid', 'Amoxicillin', 'Co- amoxiclav'];

        // The placeholder row that ships in the markup needs the same
        // listboxes and date pickers before any patient is opened.
        refreshTreatmentControls(document.querySelector('#td-treatment-table tbody'));

        // The shared .adm-select component exports itself from a LATER
        // script block, so on this first pass it is still undefined and the
        // dropdowns stay native selects. Retry once the whole document has
        // run. enhanceSelectsIn() is idempotent, so doing it twice is safe.
        window.addEventListener('load', function () {
            refreshTreatmentControls(document.querySelector('#td-treatment-table tbody'));
        });

        initUnifiedGrid('grid-upper', 10, 'checkbox', 'input');
        initUnifiedGrid('grid-perm-upper', 16, 'checkbox', 'input');
        initUnifiedGrid('grid-perm-lower', 16, 'input', 'checkbox');
        initUnifiedGrid('grid-lower', 10, 'input', 'checkbox');

        var render = function (rowId, nums) {
            var row = document.getElementById(rowId);
            if (row) nums.forEach(function (n) { row.innerHTML += createToothSVG(n); });
        };

        render('teeth-temp-top', [55, 54, 53, 52, 51, 61, 62, 63, 64, 65]);
        render('teeth-perm-top', [18, 17, 16, 15, 14, 13, 12, 11, 21, 22, 23, 24, 25, 26, 27, 28]);
        render('teeth-perm-bottom', [48, 47, 46, 45, 44, 43, 42, 41, 31, 32, 33, 34, 35, 36, 37, 38]);
        render('teeth-temp-bottom', [85, 84, 83, 82, 81, 71, 72, 73, 74, 75]);


        var currentTool = 'healthy';
        var lastClickedTooth = null;

        // Mirrored on window because initUnifiedGrid() lives in a different
        // scope and needs to know which tool is armed before it lets a status
        // cell receive a check mark. The body class lets CSS show that the
        // cells are only markable while Check is selected.
        window.currentChartTool = currentTool;
        document.body.classList.remove('tool-check-active');

        function setTool(el) {
            document.querySelectorAll('.tool').forEach(function (t) {
                t.classList.remove('active');
                t.setAttribute('aria-pressed', 'false');
            });
            el.classList.add('active');
            el.setAttribute('aria-pressed', 'true');
            currentTool = el.getAttribute('data-tool');
            window.currentChartTool = currentTool;
            document.body.classList.toggle('tool-check-active', currentTool === 'check');
        }

        function createToothSVG(id) {
            return '<div class="tooth-unit" id="tooth-' + id + '">' +
                '<span class="tooth-label">' + id + '</span>' +
                '<svg class="tooth-svg" viewBox="0 0 100 100" onclick="handleToothAction(\'' + id + '\')">' +
                '<path class="segment" d="M50,50 L12,12 A54,54 0 0,1 88,12 Z" onclick="paintSegment(event)" />' +
                '<path class="segment" d="M50,50 L88,12 A54,54 0 0,1 88,88 Z" onclick="paintSegment(event)" />' +
                '<path class="segment" d="M50,50 L88,88 A54,54 0 0,1 12,88 Z" onclick="paintSegment(event)" />' +
                '<path class="segment" d="M50,50 L12,88 A54,54 0 0,1 12,12 Z" onclick="paintSegment(event)" />' +
                '<circle class="segment" cx="50" cy="50" r="23" onclick="paintSegment(event)" />' +
                '<line class="mark-line" x1="50" y1="5" x2="50" y2="95" stroke-width="8" style="display:none; pointer-events:none;" />' +
                '<g class="mark-x" style="display:none; pointer-events:none; stroke:#ff4d4d; stroke-width:8;">' +
                '<line x1="20" y1="20" x2="80" y2="80" />' +
                '<line x1="80" y1="20" x2="20" y2="80" />' +
                '</g>' +
                '</svg>' +
                '</div>';
        }

        function paintSegment(e) {
            if (currentTool === 'caries' || currentTool === 'filling') {
                e.stopPropagation();
                e.target.style.fill = (currentTool === 'caries') ? '#ff4d4d' : '#156699';
            }
        }

        function handleToothAction(id) {
            var tooth = document.getElementById('tooth-' + id);
            var markX = tooth.querySelector('.mark-x');
            var markLine = tooth.querySelector('.mark-line');

            if (currentTool === 'healthy') {
                tooth.querySelectorAll('.segment').forEach(function (s) { s.style.fill = '#ffffff'; });
                markX.style.display = 'none';
                markLine.style.display = 'none';
            } else if (currentTool === 'extraction') {
                markX.style.display = (markX.style.display === 'block') ? 'none' : 'block';
            } else if (currentTool === 'crown') {
                // Crown: full shade red
                tooth.querySelectorAll('.segment').forEach(function (s) { s.style.fill = '#ff4d4d'; });
                markX.style.display = 'none';
                markLine.style.display = 'none';
            } else if (currentTool === 'rootcanal') {
                // Root Canal: full shade blue
                tooth.querySelectorAll('.segment').forEach(function (s) { s.style.fill = '#156699'; });
                markX.style.display = 'none';
                markLine.style.display = 'none';
            } else if (currentTool === 'missing') {
                // Missing Tooth: full shade black
                tooth.querySelectorAll('.segment').forEach(function (s) { s.style.fill = '#000000'; });
                markX.style.display = 'none';
                markLine.style.display = 'none';
            }
        }

        function applyModalChoice(color) {
            var tooth = document.getElementById('tooth-' + lastClickedTooth);
            if (currentTool === 'crown') {
                tooth.querySelectorAll('.segment').forEach(function (s) { s.style.fill = color; });
            } else if (currentTool === 'rootcanal') {
                var line = tooth.querySelector('.mark-line');
                line.setAttribute('stroke', color);
                line.style.display = 'block';
            }
            closeModal();
        }

        // Wipe every mark this chart can hold: tooth segment fills, the
        // extraction X and root-canal line, the status text inputs, and the
        // Check tick boxes. Confirmed first, since a mis-click would discard
        // a chart the dentist filled in by hand.
        //
        // This is a view-level reset only. The chart is not persisted on its
        // own -- what gets saved is the Treatment Records table below it
        // (saveTreatmentNotes), which this deliberately leaves untouched, so
        // clearing the picture cannot silently wipe the patient's history.
        function clearDentalChart() {
            var chart = document.querySelector('#section-chart .dental-chart')
                || document.querySelector('.dental-chart');
            if (!chart) return;

            // Nothing to do if the chart is already blank. The mark checks compare
            // against the pristine values a fresh tooth is built with, so a chart
            // that has already been cleared is correctly seen as empty.
            var painted = chart.querySelectorAll('.segment[style*="fill"]');
            var xsShown = chart.querySelectorAll('.mark-x[style*="block"]');
            var linesShown = chart.querySelectorAll('.mark-line[style*="block"]');
            var typed = Array.prototype.some.call(chart.querySelectorAll('.grid-input'), function (i) { return i.value !== ''; });
            var ticked = Array.prototype.some.call(chart.querySelectorAll('.grid-checkbox'), function (c) { return c.checked; });
            if (!painted.length && !xsShown.length && !linesShown.length && !typed && !ticked) {
                showToast('The chart is already clear.');
                return;
            }

            var doClear = function () {
                // Tooth markings. Removing the inline fill is what puts each
                // segment back to its stylesheet colour, which is the same
                // blank state the Healthy tool produces.
                chart.querySelectorAll('.tooth-unit .segment').forEach(function (s) { s.style.removeProperty('fill'); });

                // Extraction X and the root-canal line are toggled with an INLINE
                // display, and .mark-x carries an inline stroke. There is no CSS
                // rule for either, so clearing must put the pristine inline
                // values back rather than drop the properties: removing
                // display leaves the SVG default (inline), which shows the X on
                // every tooth and makes the first click look like a no-op, and
                // removing stroke drops it to none so the X paints invisibly.
                // The root-canal colour is a presentation ATTRIBUTE (set in
                // applyModalChoice), so it needs removeAttribute as well.
                chart.querySelectorAll('.mark-x').forEach(function (m) {
                    m.style.display = 'none';
                    m.style.stroke = '#ff4d4d';
                });
                chart.querySelectorAll('.mark-line').forEach(function (m) {
                    m.style.display = 'none';
                    m.removeAttribute('stroke');
                });

                // Status rows: free text and Check tick boxes.
                chart.querySelectorAll('.grid-input').forEach(function (i) { i.value = ''; });
                chart.querySelectorAll('.grid-checkbox').forEach(function (c) { c.checked = false; });

                // Drop the tooth the palette was last armed against so a later
                // palette click cannot repaint a tooth the dentist just cleared.
                lastClickedTooth = null;

                showToast('Chart cleared.', 'success');
            };

            // showConfirm() lives in a later script block, so on first paint it
            // may not be defined yet; fall back to clearing directly rather than
            // doing nothing.
            if (typeof showConfirm === 'function') {
                showConfirm('Clear all tooth markings, status text and checks on this chart?', {
                    title: 'Clear the chart?',
                    note: 'Treatment records are not affected.',
                    confirmLabel: 'Yes, clear it',
                    danger: true
                }).then(function (ok) { if (ok) doClear(); });
            } else {
                doClear();
            }
        }

        function closeModal() { document.getElementById('tool-modal').style.display = 'none'; }

        function saveTreatmentNotes() {
            // Key must match what loadTreatmentNotes() is called with in
            // openPatientDashboard -- that is Patient_unq_id, not the
            // account uid shown in the header, so use the stored value
            // rather than re-parsing the header text.
            var uid = window.currentPatientId
                || (document.getElementById('pd-id')?.textContent || '').trim();
            if (!uid) return;
            var rows = [];
            var rowEls = document.querySelectorAll('#td-treatment-table tbody tr');
            rowEls.forEach(function (tr) {
                rows.push({
                    date: tr.querySelector('.td-date') ? tr.querySelector('.td-date').value.trim() : '',
                    tooth: tr.querySelector('.td-tooth') ? tr.querySelector('.td-tooth').value.trim() : '',
                    procedure: tr.querySelector('.td-procedure') ? tr.querySelector('.td-procedure').value.trim() : '',
                    dentist: tr.querySelector('.td-dentist') ? tr.querySelector('.td-dentist').value.trim() : '',
                    valueOfWork: tr.querySelector('.td-value') ? tr.querySelector('.td-value').value.trim() : '',
                    amountPaid: tr.querySelector('.td-paid') ? tr.querySelector('.td-paid').value.trim() : '',
                    balance: tr.querySelector('.td-balance') ? tr.querySelector('.td-balance').value.trim() : '',
                    nextAppt: tr.querySelector('.td-next-appt') ? tr.querySelector('.td-next-appt').value.trim() : '',
                    planRef: tr.querySelector('.td-plan') ? tr.querySelector('.td-plan').value : '',
                    method: tr.querySelector('.td-method') ? tr.querySelector('.td-method').value : '',
                    medicine: tr.querySelector('.td-medicine') ? tr.querySelector('.td-medicine').value.trim() : '',
                    notes: tr.querySelector('.td-notes') ? tr.querySelector('.td-notes').value.trim() : ''
                });
            });
            var storage = JSON.parse(localStorage.getItem('td_notes') || '{}');
            storage[uid] = rows;
            localStorage.setItem('td_notes', JSON.stringify(storage));
            var msg = document.getElementById('td-save-msg');
            if (msg) { msg.style.display = 'block'; msg.innerText = 'Treatment records saved!'; setTimeout(function () { msg.style.display = 'none'; }, 2000); }
        }

        function loadTreatmentNotes(uid) {
            var storage = JSON.parse(localStorage.getItem('td_notes') || '{}');
            var rows = storage[uid] || [];
            var tableBody = document.querySelector('#td-treatment-table tbody');
            if (!tableBody) return;
            // Drop the enhanced wrappers first: their option panels can be
            // portalled to <body>, and a row wiped with innerHTML would
            // otherwise leave one orphaned on the page.
            if (typeof window.admDestroySelects === 'function') {
                window.admDestroySelects(tableBody);
            }
            tableBody.innerHTML = '';
            if (rows.length === 0) {
                appendRow({ date: '', tooth: '', procedure: '', dentist: '', valueOfWork: '', amountPaid: '', balance: '', nextAppt: '' });
            } else {
                rows.forEach(function (r) { appendRow(r); });
            }
            refreshTreatmentControls(tableBody);

            // Nothing saved for this patient yet: fill the Date and Procedure
            // from their accepted appointment (everything stays editable).
            if (rows.length === 0) tdPrefillFromAccepted(uid);
        }

        // True while a Treatment Records row is still the untouched blank one.
        function tdRowIsUntouched(tr) {
            function v(sel) { var el = tr.querySelector(sel); return el ? String(el.value || '').trim() : ''; }
            return !v('.td-date') && !v('.td-tooth') && !v('.td-procedure') && !v('.td-notes') &&
                !(parseFloat(v('.td-value')) > 0) && !(parseFloat(v('.td-paid')) > 0) && !v('.td-next-appt');
        }

        // Pre-fills the Date (the appointment's day) and the Procedure (the service
        // that was booked) from the patient's accepted appointment(s), one row each,
        // earliest first. The appointment is fetched fresh, so a date the clinic just
        // changed is already correct. If the dentist has started typing, or another
        // patient was opened meanwhile, nothing is touched.
        var tdPrefillSeq = 0;
        function tdPrefillFromAccepted(pid) {
            var accountUid = window.currentPatientUid;
            if (!pid || !accountUid) return;
            var seq = ++tdPrefillSeq;
            fetch('/get_approve/' + encodeURIComponent(accountUid))
                .then(function (res) { return res.json(); })
                .then(function (list) {
                    if (seq !== tdPrefillSeq || window.currentPatientId !== pid) return;
                    if (!Array.isArray(list)) return;
                    var tbody = document.querySelector('#td-treatment-table tbody');
                    if (!tbody) return;
                    var trs = tbody.querySelectorAll('tr');
                    if (trs.length !== 1 || !tdRowIsUntouched(trs[0])) return;

                    var appts = list.filter(function (a) {
                        return a && a.id !== 'next_visit' &&
                            ['accept', 'accepted'].indexOf(String(a.status || '').toLowerCase()) > -1 &&
                            (!a.Patient_unq_id || a.Patient_unq_id === pid) &&
                            a.Service && /^\d{4}-\d{2}-\d{2}/.test(String(a.appointment_date || ''));
                    });
                    if (!appts.length) return;
                    appts.sort(function (a, b) {
                        return String(a.appointment_date) < String(b.appointment_date) ? -1 : 1;
                    });

                    if (typeof window.admDestroySelects === 'function') window.admDestroySelects(tbody);
                    tbody.innerHTML = '';
                    appts.forEach(function (a) {
                        appendRow({
                            date: String(a.appointment_date).slice(0, 10),
                            tooth: '', procedure: a.Service, dentist: '',
                            valueOfWork: '', amountPaid: '', balance: '', nextAppt: ''
                        });
                    });
                    refreshTreatmentControls(tbody);
                    refreshAllPlanCells();
                    // Picking a procedure by hand fires a change event, which is what
                    // proposes the Next Appointment (braces: visit date + 1 month).
                    // Pre-filling sets the value silently, so run the same step here.
                    tbody.querySelectorAll('tr').forEach(function (tr) {
                        tdApplyNextApptMode(tr, { procedureChanged: true });
                    });
                })
                .catch(function () { /* pre-fill is a convenience: the blank row stays */ });
        }

        /**
         * Gives the Treatment Records rows the same controls the My Patients
         * treatment modal uses:
         *   - the shared .adm-select listbox, so the option panel is a real
         *     styled list rather than an OS-drawn popup;
         *   - flatpickr, so both date fields share one themed calendar.
         * Both helpers are idempotent, so this is safe to call after every
         * rebuild of the tbody and after Add Row appends a row.
         */
        var TD_MEDICINE_OPTIONS = ['None', 'Mefenamic Acid', 'Tranexamic Acid', 'Amoxicillin', 'Co- amoxiclav'];

        /**
         * The Medicine dropdown is built from TD_MEDICINE_OPTIONS: "None" plus the
         * list kept in Settings -> Medicines. settings.js calls
         * tdSetMedicineOptions() when that list loads or changes, and every
         * Medicine menu on the page is rebuilt to match.
         */
        function tdMedicineMenuHtml() {
            return TD_MEDICINE_OPTIONS.map(function (m) {
                var v = escHtml(m);
                return '<button type="button" class="dentist-menu__option medicine-option" data-medicine="' + v + '">' +
                    '<span class="dentist-menu__name">' + v + '</span></button>';
            }).join('');
        }
        function tdRebuildMedicineMenus() {
            var html = tdMedicineMenuHtml();
            document.querySelectorAll('.medicine-menu').forEach(function (menu) { menu.innerHTML = html; });
        }
        window.tdSetMedicineOptions = function (list) {
            TD_MEDICINE_OPTIONS.length = 0;
            TD_MEDICINE_OPTIONS.push('None');
            (list || []).forEach(function (m) { TD_MEDICINE_OPTIONS.push(m); });
            tdRebuildMedicineMenus();
        };

        function refreshTreatmentControls(tbody) {
            if (!tbody) return;

            if (typeof window.admEnhanceSelects === 'function') {
                // allowFlip: the table scrolls horizontally, so a panel near
                // the bottom of the viewport should open upwards.
                window.admEnhanceSelects(tbody, '.td-records__scroll', true);
            }

            tbody.querySelectorAll('tr').forEach(tdApplyToothMode);
            initTreatmentDatePickers(tbody);
            tbody.querySelectorAll('tr').forEach(function (tr) { tdApplyNextApptMode(tr); });
            tdInitMedicineCells(tbody);
        }

        /**
         * flatpickr keeps the original input (and its value) in place and
         * inserts a visible alt input in front of it, so saveTreatmentNotes(),
         * the FormData submit and the validation all keep reading the same
         * element they always did. The calendar is appended to <body> because
         * .td-records__scroll clips anything overflowing the table.
         *
         * The Next Appointment column is the one field that carries a time
         * as well as a date: it feeds the patient's "next visit" suggestion,
         * which stores "YYYY-MM-DD HH:MM" -- the same shape appointment_date
         * uses everywhere else. The visit Date column stays date-only.
         */
        function initTreatmentDatePickers(scope) {
            if (typeof flatpickr !== 'function') return;
            var root = scope || document;
            root.querySelectorAll('input.adm-date-native').forEach(function (input) {
                if (input._flatpickr) return;
                // The Next Appointment picker of a table row is built by
                // tdApplyNextApptMode(): date-only for Orthodontic Braces,
                // date and time for everything else.
                if (input.classList.contains('td-next-appt') && input.closest('tr')) return;
                var withTime = input.classList.contains('td-next-appt');
                var opts = {
                    disableMobile: true,
                    enableTime: withTime,
                    dateFormat: withTime ? 'Y-m-d H:i' : 'Y-m-d',
                    altInput: true,
                    altFormat: withTime ? 'M j, Y - h:i K' : 'M j, Y',
                    altInputClass: withTime ? 'adm-date-alt adm-next-appt-alt' : 'adm-date-alt',
                    className: 'adm-datepicker',
                    allowInput: false,
                    monthSelectorType: 'static',
                    minuteIncrement: withTime ? 30 : 1,
                    appendTo: document.body
                };
                // A next appointment cannot be in the past, so every
                // day before today is greyed out in the calendar.
                if (withTime) opts.minDate = 'today';
                flatpickr(input, opts);
                // The visible control is flatpickr's alt input, so the real
                // input must not keep `required` or validation would block on
                // a field the user cannot even see.
                input.style.display = 'none';
                input.removeAttribute('required');
            });
        }

        // =====================================================================
        // Orthodontic Braces: automatic next appointment
        // For braces the Next Appointment is a DATE only (the patient picks the
        // time later, from their profile) and fills itself with one month after
        // the visit date: Oct 30 -> Nov 30. If that day is blocked for the whole
        // day in the Doctors Calendar it moves to the next open day. The dentist
        // can still change it by hand; after that, changing the visit date no
        // longer overwrites it. Every other procedure keeps date and time.
        // =====================================================================
        var TD_BRACES_PROCEDURE = 'Orthodontic Braces';
        // Weekdays the clinic never opens, as JS getDay() numbers (Sunday = 0).
        // Empty because only days blocked in the Doctors Calendar are skipped.
        // Use [0] to skip Sundays as well.
        var TD_BRACES_SKIP_WEEKDAYS = [];

        window.tdBlockedFullDays = null;   // { 'YYYY-MM-DD': true } once loaded
        var tdBlockedLoading = false;

        function tdPad2(n) { return n < 10 ? '0' + n : '' + n; }

        function tdFmtYmd(d) {
            return d.getFullYear() + '-' + tdPad2(d.getMonth() + 1) + '-' + tdPad2(d.getDate());
        }

        function tdParseYmd(str) {
            var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(str || ''));
            return m ? new Date(parseInt(m[1], 10), parseInt(m[2], 10) - 1, parseInt(m[3], 10)) : null;
        }

        // Same day next month; a short month uses its last day (Jan 31 -> Feb 28).
        function tdAddOneMonth(d) {
            var lastDay = new Date(d.getFullYear(), d.getMonth() + 2, 0).getDate();
            return new Date(d.getFullYear(), d.getMonth() + 1, Math.min(d.getDate(), lastDay));
        }

        function tdNextOpenDay(d) {
            for (var i = 0; i < 366; i++) {
                var blocked = window.tdBlockedFullDays && window.tdBlockedFullDays[tdFmtYmd(d)];
                if (!blocked && TD_BRACES_SKIP_WEEKDAYS.indexOf(d.getDay()) === -1) break;
                d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1);
            }
            return d;
        }

        function tdIsBracesRow(tr) {
            var proc = tr && tr.querySelector('.td-procedure');
            return !!proc && proc.value === TD_BRACES_PROCEDURE;
        }

        // Whole days the dentist blocked, so the auto date can skip them.
        function tdEnsureBlockedDays() {
            if (window.tdBlockedFullDays !== null || tdBlockedLoading) return;
            tdBlockedLoading = true;
            fetch('/get_blocked_slots')
                .then(function (r) { return r.json(); })
                .then(function (list) {
                    var days = {};
                    if (Array.isArray(list)) {
                        list.forEach(function (item) {
                            if (item && item.full_day && item.date) days[item.date] = true;
                        });
                    }
                    window.tdBlockedFullDays = days;
                    // Rows filled before the list arrived may need to move.
                    document.querySelectorAll('#td-treatment-table tbody tr').forEach(function (tr) {
                        if (tr.dataset.nextApptAuto === '1' && !tr.dataset.nextApptManual && tdIsBracesRow(tr)) {
                            tdAutoFillNextAppt(tr);
                        }
                    });
                })
                .catch(function () { window.tdBlockedFullDays = {}; })
                .then(function () { tdBlockedLoading = false; });
        }

        function tdBuildNextApptPicker(input, tr, dateOnly) {
            if (input._flatpickr) input._flatpickr.destroy();
            var withTime = !dateOnly;
            flatpickr(input, {
                disableMobile: true,
                enableTime: withTime,
                dateFormat: withTime ? 'Y-m-d H:i' : 'Y-m-d',
                altInput: true,
                altFormat: withTime ? 'M j, Y - h:i K' : 'M j, Y',
                altInputClass: withTime ? 'adm-date-alt adm-next-appt-alt' : 'adm-date-alt',
                className: 'adm-datepicker',
                allowInput: false,
                monthSelectorType: 'static',
                minuteIncrement: withTime ? 30 : 1,
                appendTo: document.body,
                // A next appointment cannot be in the past.
                minDate: 'today',
                // Fires only for the dentist's own picks, not for setDate(..., false).
                onChange: function () {
                    tr.dataset.nextApptManual = '1';
                    delete tr.dataset.nextApptAuto;
                }
            });
            input.style.display = 'none';
            input.removeAttribute('required');
            if (input._flatpickr && input._flatpickr.altInput) {
                input._flatpickr.altInput.placeholder = withTime ? 'Select date & time' : 'Select date';
            }
        }

        function tdAutoFillNextAppt(tr) {
            var input = tr.querySelector('.td-next-appt');
            var fp = input && input._flatpickr;
            if (!fp) return;
            var dateEl = tr.querySelector('.td-date');
            var visit = tdParseYmd(dateEl && dateEl.value);
            var now = new Date();
            var today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
            var target = tdNextOpenDay(tdAddOneMonth(visit || today));
            if (target < today) {
                // An old visit being entered afterwards: nothing to propose.
                fp.clear();
                delete tr.dataset.nextApptAuto;
                return;
            }
            fp.setDate(tdFmtYmd(target), false);
            tr.dataset.nextApptAuto = '1';
        }

        function tdApplyNextApptMode(tr, opts) {
            opts = opts || {};
            var input = tr && tr.querySelector('.td-next-appt');
            if (!input || typeof flatpickr !== 'function') return;

            var mode = tdIsBracesRow(tr) ? 'braces' : 'normal';
            var previous = tr.dataset.nextApptMode;
            var flipped = previous !== mode || !input._flatpickr;

            if (flipped) {
                var carried = input.value || '';
                tdBuildNextApptPicker(input, tr, mode === 'braces');
                tr.dataset.nextApptMode = mode;
                if (mode === 'braces') {
                    // A date already on the row (saved record, or picked
                    // earlier) is kept as a date; the time part is dropped.
                    if (carried) {
                        input._flatpickr.setDate(carried.slice(0, 10), false);
                        tr.dataset.nextApptManual = '1';
                    }
                } else if (previous === 'braces') {
                    // A date-only value is not valid for the date-and-time picker.
                    input._flatpickr.clear();
                    delete tr.dataset.nextApptManual;
                    delete tr.dataset.nextApptAuto;
                }
            }

            if (mode !== 'braces') return;
            tdEnsureBlockedDays();

            if (opts.procedureChanged) {
                // Choosing braces starts fresh: always propose visit date + 1 month.
                delete tr.dataset.nextApptManual;
                tdAutoFillNextAppt(tr);
            } else if (opts.visitDateChanged && !tr.dataset.nextApptManual) {
                tdAutoFillNextAppt(tr);
            }
        }

        // =====================================================================
        // Plans: new charge vs follow-up
        // A patient's unfinished procedures (e.g. braces with a balance) are
        // loaded from /admin/open_plans. When a row's procedure matches one,
        // the dentist must choose "New charge" or "Follow-up" for it. A
        // follow-up has no charge of its own: Value is locked, and only today's
        // payment is entered; the server adds it to the plan.
        // =====================================================================
        window.tdOpenPlans = [];

        function tdMoney(n) {
            return '\u20b1' + Number(n || 0).toLocaleString('en-PH', { minimumFractionDigits: 0, maximumFractionDigits: 2 });
        }

        function loadOpenPlans(patientId, accountUid) {
            window.tdOpenPlans = [];
            refreshAllPlanCells();
            if (!patientId) return;
            fetch('/admin/open_plans/' + encodeURIComponent(patientId) +
                    (accountUid ? '?account_uid=' + encodeURIComponent(accountUid) : ''))
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    // The admin may have opened another patient meanwhile.
                    if (window.currentPatientId !== patientId) return;
                    window.tdOpenPlans = (d && d.success && Array.isArray(d.plans)) ? d.plans : [];
                    refreshAllPlanCells();
                })
                .catch(function () { /* the form still works as new charges */ });
        }

                // Arch-based procedures swap the Tooth# box for an Upper/Lower/Both
        // dropdown. The text input stays (hidden) and keeps the value, so
        // everything that reads .td-tooth works unchanged.
        function tdIsArchProc(p) {
            return ['Orthodontic Braces', 'Dentures (Pustiso)'].indexOf(p) !== -1;
        }

        function tdApplyToothMode(tr) {
            var input = tr.querySelector('.td-tooth');
            var area = tr.querySelector('.td-area');
            if (!input || !area) return;
            var areas = ['Upper', 'Lower', 'Both'];
            var arch = tdIsArchProc((tr.querySelector('.td-procedure') || {}).value || '');
            var cur = input.value.trim();

            if (input.dataset.wasRequired === undefined) {
                input.dataset.wasRequired = input.required ? '1' : '0';
            }
            if (arch) {
                if (areas.indexOf(cur) === -1) { input.value = ''; cur = ''; }
                area.value = cur;
            } else if (areas.indexOf(cur) !== -1) {
                input.value = '';
            }
            input.style.display = arch ? 'none' : '';
            input.required = !arch && input.dataset.wasRequired === '1';
            area.required = arch;
            (area.closest('.adm-select') || area).style.display = arch ? '' : 'none';
        }

        function refreshAllPlanCells() {
            document.querySelectorAll('#td-treatment-table tbody tr').forEach(function (tr) {
                refreshPlanCell(tr);
            });
        }

        // Rebuild one row's Plan dropdown from its current procedure.
        // `wanted` forces a selection (used by the procedure-change handler).
        function refreshPlanCell(tr, wanted) {
            var sel = tr.querySelector('.td-plan');
            if (!sel) return;
            var proc = (tr.querySelector('.td-procedure') || {}).value || '';
            var matches = (window.tdOpenPlans || []).filter(function (p) { return p.procedure === proc; });

            var current = wanted;
            if (current === undefined) {
                current = sel.value;
                if ((current === '__new__' || current === '') && tr.dataset.wantedPlan) {
                    current = tr.dataset.wantedPlan;      // restore a saved draft choice
                }
            }

            var html;
            if (!matches.length) {
                html = '<option value="__new__">New charge</option>';
            } else {
                    html = '<option value="__new__">New charge</option>';
                matches.forEach(function (p) {
                    html += '<option value="' + escHtml(p.plan_ref) + '">Follow-up \u00b7 ' +
                        (p.tooth ? 'tooth ' + escHtml(String(p.tooth)) + ' \u00b7 ' : '') +
                        tdMoney(p.balance) + ' left of ' + tdMoney(p.value) + '</option>';
                });
            }
            sel.innerHTML = html;

            var valid = Array.prototype.some.call(sel.options, function (o) { return o.value === current; });
            // With an unfinished plan for this procedure, start on that follow-up;
            // "New charge" is one click away. There is no blank "choose" entry.
            if (!valid) current = matches.length ? matches[0].plan_ref : '__new__';
            sel.value = current;
            if (valid && current && current !== '__new__') delete tr.dataset.wantedPlan;

            sel.disabled = matches.length === 0;
            sel.style.outline = (matches.length && sel.value === '') ? '2px solid #c9a227' : '';

            // A follow-up continues a plan that is tied to a tooth (or Upper/Lower/Both
            // for braces): fill an empty Tooth# from it. Never overwrite what is typed.
            var chosen = matches.filter(function (p) { return p.plan_ref === sel.value; })[0];
            if (chosen && chosen.tooth) tdAdoptPlanTooth(tr, chosen.tooth);

            applyPlanMode(tr);
        }

        function tdAdoptPlanTooth(tr, tooth) {
            var input = tr.querySelector('.td-tooth');
            var area = tr.querySelector('.td-area');
            if (!input || input.value.trim()) return;
            tooth = String(tooth);
            input.value = tooth;
            if (area && ['Upper', 'Lower', 'Both'].indexOf(tooth) !== -1) {
                area.value = tooth;
                area.dispatchEvent(new Event('change', { bubbles: true }));
            }
        }

        // Lock Value and track the plan's remaining balance for a follow-up.
        function applyPlanMode(tr) {
            var sel = tr.querySelector('.td-plan');
            var valueEl = tr.querySelector('.td-value');
            if (!sel || !valueEl) return;
            var plan = (window.tdOpenPlans || []).filter(function (p) { return p.plan_ref === sel.value; })[0];

            if (plan) {
                valueEl.value = plan.value;
                valueEl.readOnly = true;
                valueEl.style.opacity = '0.65';
                tr.dataset.planBalance = String(plan.balance);
            } else {
                if (valueEl.readOnly) valueEl.value = '';
                valueEl.readOnly = false;
                valueEl.style.opacity = '';
                delete tr.dataset.planBalance;
            }
            if (typeof window.tdRecalcBalance === 'function') window.tdRecalcBalance(tr);
        }

        // Checked before submit. Returns a message, or '' when the rows are fine.
        window.tdCheckPlanRows = function () {
            var rows = document.querySelectorAll('#td-treatment-table tbody tr');
            for (var i = 0; i < rows.length; i++) {
                var tr = rows[i];
                var proc = ((tr.querySelector('.td-procedure') || {}).value || '').trim();
                var tooth = ((tr.querySelector('.td-tooth') || {}).value || '').trim();
                if (!proc && !tooth) continue;                 // empty rows are skipped by the server
                var label = 'row ' + (i + 1) + (proc ? ' (' + proc + ')' : '');
                if (tdIsArchProc(proc) && !tooth) {
                    return 'Choose Upper, Lower or Both for ' + label + '.';
                }
                var sel = tr.querySelector('.td-plan');
                var paid = parseFloat((tr.querySelector('.td-paid') || {}).value) || 0;
                var value = parseFloat((tr.querySelector('.td-value') || {}).value) || 0;

                if (sel && !sel.disabled && sel.value === '') {
                    return 'Choose "New charge" or a follow-up plan for ' + label + '.';
                }
                if (sel && sel.value && sel.value !== '__new__') {
                    var left = parseFloat(tr.dataset.planBalance) || 0;
                    if (paid > left + 0.005) {
                        return 'Payment for ' + label + ' is more than the remaining ' + tdMoney(left) + '.';
                    }
                } else if (paid > value + 0.005) {
                    return 'Amount paid for ' + label + ' is more than its value.';
                }
            }
            return '';
        };

        function appendRow(data) {
            var tableBody = document.querySelector('#td-treatment-table tbody');
            if (!tableBody) return;

            var tr = document.createElement('tr');

            tr.innerHTML =
                '<td><input type="date" class="td-date adm-date-native" value="' + escHtml(data.date || '') + '"></td>' +

                '<td class="td-tooth-cell" style="min-width:110px"><input type="text" class="td-tooth" value="' + escHtml(data.tooth || '') + '" placeholder="e.g. 18">' +
                '<select class="td-area" aria-label="Upper or lower arch">' +
                '<option value="">Select area</option><option value="Upper">Upper</option>' +
                '<option value="Lower">Lower</option><option value="Both">Both</option></select></td>' +

                '<td>' +
                '<select class="td-procedure">' +
                tdProcedureOptionsHtml(data.procedure) +
                '</select>' +
                '</td>' +

                '<td><input type="text" class="td-notes" value="' + escHtml(data.notes || '') + '" placeholder="Notes"></td>' +

                /* New charge, or a follow-up of the patient's open plan for this
                   procedure. Options are filled by refreshPlanCell(). */
                '<td class="td-plan-cell"><select class="td-plan" aria-label="New charge or follow-up of an existing plan">' +
                '<option value="__new__">New charge</option></select></td>' +

                    /* Dentist is a plain dropdown (no typing). The td-dentist class stays
                   on the <select>: saveTreatmentNotes(), the FormData submit and the
                   row validation all read .td-dentist.value. */
                '<td>' + tdDentistSelectHtml(data.dentist) + '</td>' +

                '<td><input type="number" class="td-value" value="' + escHtml(data.valueOfWork || '') + '" placeholder="0.00" step="0.01"></td>' +

                '<td><input type="number" class="td-paid" value="' + escHtml(data.amountPaid || '') + '" placeholder="0.00" step="0.01"></td>' +

                '<td><input type="text" class="td-balance" value="' + escHtml(data.balance || '') + '" placeholder="Balance" readonly></td>' +

                '<td><input type="text" class="td-next-appt adm-date-native" value="' + escHtml(data.nextAppt || '') + '" placeholder="Select date &amp; time" autocomplete="off"></td>' +

                '<td class="td-medicine-cell">' +
                '<div class="medicine-field">' +
                '<input type="text" class="td-medicine" value="' + escHtml(data.medicine || '') + '" placeholder="Medicines">' +
                '<button type="button" class="medicine-field__toggle" tabindex="-1" aria-hidden="true" title="Show medicines">' +
                '<span class="material-symbols-rounded" aria-hidden="true">arrow_drop_down</span></button>' +
                '<div class="dentist-menu medicine-menu" style="display:none;">' +
                tdMedicineMenuHtml() +
                '</div></div></td>' +

                /* Status is now worked out by the server from value and payments,
                   so this column asks how today's payment was made instead. */
                '<td>' +
                '<select class="td-method" aria-label="Paid via">' +
                '<option value="Cash"' + ((data.method || "Cash") === "Cash" ? " selected" : "") + '>Cash</option>' +
                '<option value="GCash"' + (data.method === "GCash" ? " selected" : "") + '>GCash</option>' +
                '<option value="BPI"' + (data.method === "BPI" ? " selected" : "") + '>BPI</option>' +
                '<option value="BDO"' + (data.method === "BDO" ? " selected" : "") + '>BDO</option>' +
                '</select>' +
                '</td>' +

                    /* Row actions. The delete control is handled by ONE delegated
                    listener on the tbody (see below), so a row built here needs
                    no per-row wiring. */
                '<td class="td-row-actions">' +
                '<button type="button" class="td-delete-row" data-td-delete-row title="Delete this treatment row" aria-label="Delete this treatment row">' +
                '<span class="material-symbols-rounded" aria-hidden="true">delete</span>' +
                '</button>' +
                '</td>';

            tableBody.appendChild(tr);
            if (data.planRef) tr.dataset.wantedPlan = data.planRef;
            refreshPlanCell(tr);
        }

        function addTreatmentRow() {
            appendRow({
                date: '',
                tooth: '',
                procedure: '',
                dentist: '',
                valueOfWork: '',
                amountPaid: '',
                balance: '',
                nextAppt: '',
                medicine: '',
                medicineQty: '',
                status: 'Not Paid'
            });
            // Give the new row the same listboxes and date pickers as the
            // rows already on screen.
            refreshTreatmentControls(document.querySelector('#td-treatment-table tbody'));
        }

        // Dentists offered in every dentist dropdown. The first one is the default.
        // Extra dentists come from Settings -> Dentists via window.tdSetDentistOptions().
        var DENTIST_OPTIONS = ['Dr. Julix Dionne Capizonda'];

        // settings.js calls this when the Settings -> Dentists list loads or changes.
        // The default dentist stays first; saved dentists follow. Selects already
        // on screen are rebuilt and keep their current choice.
        window.tdSetDentistOptions = function (list) {
            if (typeof window.clinicDentistsSet === 'function') window.clinicDentistsSet(list);
            var def = 'Dr. Julix Dionne Capizonda';
            DENTIST_OPTIONS.length = 0;
            DENTIST_OPTIONS.push(def);
            (list || []).forEach(function (n) { if (DENTIST_OPTIONS.indexOf(n) === -1) DENTIST_OPTIONS.push(n); });
            document.querySelectorAll('select.td-dentist').forEach(function (sel) {
                var cur = sel.value;
                var names = DENTIST_OPTIONS.slice();
                if (cur && names.indexOf(cur) === -1) names.push(cur);
                sel.innerHTML = names.map(function (n) {
                    return '<option value="' + escHtml(n) + '"' + (n === cur ? ' selected' : '') + '>' + escHtml(n) + '</option>';
                }).join('');
            });
        };

        function tdDentistSelectHtml(saved) {
            var current = '';
            try { current = (typeof formatDentistName === 'function') ? formatDentistName(saved) : (saved || ''); } catch (e) { current = saved || ''; }
            current = String(current || '').trim();
            var opts = DENTIST_OPTIONS.slice();
            // A saved dentist that is not in the list must still show, not vanish.
            if (current && opts.indexOf(current) === -1) opts.push(current);
            var pick = current || opts[0];
            var html = '<select class="td-dentist dentist-select" aria-label="Treating dentist">';
            opts.forEach(function (n) {
                html += '<option value="' + escHtml(n) + '"' + (n === pick ? ' selected' : '') + '>' + escHtml(n) + '</option>';
            });
            return html + '</select>';
        }

        var TD_MEDICINE_OPTIONS = ['None', 'Mefenamic Acid', 'Tranexamic Acid', 'Amoxicillin', 'Co- amoxiclav'];

        function tdMedicineSelectHtml(selected) {
            var html = '<select class="td-medicine-kind" aria-label="Medicine">';
            html += '<option value="">Select medicine</option>';
            TD_MEDICINE_OPTIONS.forEach(function (m) {
                html += '<option value="' + escHtml(m) + '"' + (selected === m ? ' selected' : '') + '>' + escHtml(m) + '</option>';
            });
            html += '<option value="Other">Other (manual)</option>';
            html += '</select>';
            return html;
        }

        function tdUpdateMedicineValue(cell) {
            if (!cell) return;
            if (cell.querySelector('.medicine-field')) return;
            var hidden = cell.querySelector('.td-medicine');
            if (!hidden) return;
            var vals = [];
            cell.querySelectorAll('.td-medicine-kind').forEach(function (sel) {
                var v = (sel.value || '').trim();
                if (v && v !== 'None') vals.push(v === 'Other' ? '' : v);
            });
            var other = (cell.querySelector('.td-medicine-other') || {}).value || '';
            if (other.trim()) vals.push(other.trim());
            hidden.value = vals.filter(Boolean).join(', ');
        }

        function tdRenderMedicineSelects(cell, count, selectedVals) {
            var list = cell.querySelector('.td-medicine-list');
            if (!list) return;
            list.innerHTML = '';
            var n = parseInt(count, 10) || 0;
            for (var i = 0; i < n; i++) {
                var sel = document.createElement('div');
                sel.className = 'td-medicine-kind-wrap';
                sel.innerHTML = tdMedicineSelectHtml(selectedVals && selectedVals[i] ? selectedVals[i] : '');
                list.appendChild(sel);
            }
            tdUpdateMedicineValue(cell);
        }

        function tdInitMedicineCell(cell, initial) {
            if (!cell) return;
            if (cell.querySelector('.medicine-field')) return;
            var countSel = cell.querySelector('.td-medicine-count');
            var otherInput = cell.querySelector('.td-medicine-other');
            var meds = (initial || '').split(',').map(function (s) { return s.trim(); }).filter(Boolean);
            // separate known vs custom
            var known = [];
            var custom = [];
            meds.forEach(function (m) {
                if (TD_MEDICINE_OPTIONS.indexOf(m) !== -1) known.push(m);
                else custom.push(m);
            });
            var count = known.length || (meds.length ? meds.length : 1);
            if (count < 1) count = 0;
            if (count > 4) count = 4;
            if (countSel) countSel.value = String(count);
            tdRenderMedicineSelects(cell, count, known);
            if (otherInput) otherInput.value = custom.join(', ');
            tdUpdateMedicineValue(cell);
        }

        function tdInitMedicineCells(scope) {
            var root = scope || document;
            root.querySelectorAll('.td-medicine-cell').forEach(function (cell) {
                var hidden = cell.querySelector('.td-medicine');
                tdInitMedicineCell(cell, hidden ? hidden.value : '');
            });
        }

        // Delegated handlers for medicine cell interactions.
        document.addEventListener('change', function (e) {
            var cell = e.target && e.target.closest ? e.target.closest('.td-medicine-cell') : null;
            if (!cell) return;
            if (e.target.classList.contains('td-medicine-count')) {
                var n = parseInt(e.target.value, 10) || 0;
                tdRenderMedicineSelects(cell, n, []);
            }
            tdUpdateMedicineValue(cell);
        });
        document.addEventListener('input', function (e) {
            var cell = e.target && e.target.closest ? e.target.closest('.td-medicine-cell') : null;
            if (!cell) return;
            tdUpdateMedicineValue(cell);
        });

        function escHtml(s) {
            var d = document.createElement('div');
            d.appendChild(document.createTextNode(s));
            return d.innerHTML;
        }

        // Ask before declining. Declining deletes the request document on the
        // server and immediately emails the patient, so a mis-click cannot be
        // taken back from this screen. Reuses the shared danger confirm, which
        // already focuses Cancel rather than the destructive button and refuses
        // to close on a stray backdrop click.
        function confirmDeclineAppointment(a) {
            const name = [a.FirstName, a.MiddleName, a.LastName]
                .filter(Boolean).join(' ') || 'this patient';

            const details = [['Patient', name]];
            if (a.Service) details.push(['Service', a.Service]);
            if (a.appointment_date) {
                details.push([
                    'Appointment',
                    typeof formatApptDateTime === 'function'
                        ? formatApptDateTime(a.appointment_date)
                        : a.appointment_date
                ]);
            }

            // If the confirm dialog is unavailable for any reason, still allow
            // the action rather than leaving the admin unable to decline at all.
            if (typeof showConfirm !== 'function') return Promise.resolve(true);

            return showConfirm(
                'Decline the appointment request for ' + name + '?',
                {
                    title: 'Decline appointment request?',
                    details: details,
                    note: 'The request is removed and the patient is emailed ' +
                        'that it was declined. This cannot be undone from here.',
                    confirmLabel: 'Yes, decline it',
                    icon: 'block',
                    danger: true
                }
            );
        }

        // Update status function for accepting/declining appointments
        function updateStatus(rowElement, action) {
            // Get appointment data from the data-appointment attribute
            const appointmentData = JSON.parse(rowElement.getAttribute('data-appointment'));
            if (!appointmentData) {
                console.error('No appointment data found');
                return;
            }

            // Get the dentist name from the input field in the Consulting Dentist column
            const dentistInput = rowElement.querySelector('.dentist-select, .dentist-input');
            const dentist_name = dentistInput ? dentistInput.value.trim() : '';

            // Accepting commits the appointment to a dentist, so the name has to
            // be there first. Declining still works without one - nothing gets
            // assigned, so there is nothing to fill in.
            if (action === 'accept' && !dentist_name) {
                showToast('Please select the consulting dentist before accepting.');
                return;
            }

            if (action === 'decline') {
                confirmDeclineAppointment(appointmentData).then(function (ok) {
                    if (ok) commitStatus(rowElement, action, appointmentData, dentist_name);
                });
                return;
            }

            commitStatus(rowElement, action, appointmentData, dentist_name);
        }

        // The request that actually talks to the server. Kept separate so the
        // decline path can be gated behind the confirmation without duplicating
        // any of the accept logic.
        function commitStatus(rowElement, action, appointmentData, dentist_name) {

            // Prepare data object
            const data = {
                user_id: appointmentData.uid,
                appointment_id: appointmentData.id,
                firstname: appointmentData.FirstName,
                middlename: appointmentData.MiddleName,
                lastname: appointmentData.LastName,
                address: appointmentData.Address || [
                    appointmentData.HouseNo,
                    appointmentData.Street,
                    appointmentData.Brgy,
                    appointmentData.Municipality,
                    appointmentData.Province,
                ].filter(Boolean).join(" "),
                contactnumber: appointmentData.ContactNumber,
                nationality: appointmentData.Nationality,
                religion: appointmentData.Religion,
                age: appointmentData.Age,
                sex: appointmentData.Sex,
                birthday: appointmentData.Birthday,
                occupation: appointmentData.Occupation,
                civilstatus: appointmentData.CivilStatus,
                service: appointmentData.Service,
                dentist_name: dentist_name,
                q1: appointmentData.q1 || '',
                q2: appointmentData.q2 || '',
                q3: appointmentData.q3 || '',
                q4: appointmentData.q4 || '',
                q5: appointmentData.q5 || '',
                q6: appointmentData.q6 || '',
                q7: appointmentData.q7 || '',
                q9: appointmentData.q9 || '',
                q2_spec: appointmentData.q2_spec || '',
                q3_spec: appointmentData.q3_spec || '',
                q4_spec: appointmentData.q4_spec || '',
                q5_spec: appointmentData.q5_spec || '',
                q7_spec: appointmentData.q7_spec || '',
                q9_spec: appointmentData.q9_spec || '',
                w_preg: appointmentData.w_preg || '',
                w_nurse: appointmentData.w_nurse || '',
                w_pill: appointmentData.w_pill || ''
            };

            // Create a FormData object to send all the required data
            const formData = new FormData();
            for (const [key, value] of Object.entries(data)) {
                formData.append(key, value);
            }
            formData.append('action', action);

            // Send the data to the /approve endpoint using fetch
            fetch('/approve', {
                method: 'POST',
                body: formData
            })
                .then(response => {
                    if (response.ok) {
                        return response.json().then(result => ({ ok: true, result: result }));
                    }
                    return response.json()
                        .catch(() => ({}))
                        .then(result => {
                            throw new Error(
                                result.message ||
                                ('Failed to ' + action + ' appointment')
                            );
                        });
                })
                .then(function (payload) {
                    const result = payload.result;

                    if (action === 'accept') {
                        showToast('Appointment accepted successfully!');

                        if (rowElement) {
                            rowElement.remove();
                        }

                        if (result && result.patient) {
                            const grid = document.getElementById('weeklyClientsGrid');
                            if (grid) {
                                // A fresh acceptance means the "no
                                // accepted patients" empty state, if
                                // present, is now wrong.
                                const emptyBlock = grid.querySelector('.weekly-empty');
                                if (emptyBlock) emptyBlock.remove();
                                grid.insertBefore(buildApprovedCard(result.patient), grid.firstChild);
                            }
                            upsertMyPatientRow(result.patient.uid, result.patient);
                        }

                        showSection('mypatients');

                    } else {
                        showToast('Appointment declined successfully!');

                        if (rowElement) {
                            rowElement.remove();
                        }
                    }
                })
                .catch(error => {
                    console.error('Error:', error);

                    showToast(error.message || (
                        'Failed to ' +
                        action +
                        ' appointment. Please try again.'
                    ));
                });
        }

        // Show section based on hash on page load
        window.onload = function () {
            var hash = __adminInitialHash;   // '#appointments' -> 'appointments'
            // The Patient Dashboard needs a patient to be opened first, so it is
            // not a place a reload can return to.
            if (hash && hash !== 'patientdashboard' && document.getElementById('section-' + hash)) {
                showSection(hash);
            } else {
                // Default landing page: Clinic Overview (page title and nav state included).
                showSection('clinicoverview');
            }
            __adminSectionRestored = true;
        };

        function initUnifiedGrid(id, cols, topType, bottomType) {
            var grid = document.getElementById(id);
            if (!grid) return;
            // Defensive default, so a cell is never markable merely because
            // the chart init has not published the current tool yet.
            if (typeof window.currentChartTool !== 'string') {
                window.currentChartTool = 'healthy';
            }
            grid.innerHTML = '';
            for (var i = 0; i < cols; i++) {
                var topBox = document.createElement('div');
                topBox.className = 'grid-box';
                if (topType === 'input') {
                    // No placeholder: an empty cell should read as "not
                    // recorded yet", not as sample data.
                    topBox.innerHTML = '<input type="text" class="grid-input" aria-label="Upper status">';
                } else {
                    // grid-box--mark carries the empty "markable" tint, so the
                    // input itself can be pure tick with no box of its own.
                    topBox.className = 'grid-box grid-box--mark';
                    topBox.innerHTML = '<input type="checkbox" class="grid-checkbox" aria-label="Upper status marked">';
                    guardCheckboxForCheckTool(topBox);
                }

                var bottomBox = document.createElement('div');
                bottomBox.className = 'grid-box';
                if (bottomType === 'input') {
                    bottomBox.innerHTML = '<input type="text" class="grid-input" aria-label="Lower status">';
                } else {
                    bottomBox.className = 'grid-box grid-box--mark';
                    bottomBox.innerHTML = '<input type="checkbox" class="grid-checkbox" aria-label="Lower status marked">';
                    guardCheckboxForCheckTool(bottomBox);
                }

                grid.appendChild(topBox);
                grid.appendChild(bottomBox);
            }
        }

        /**
         * A status cell may only receive its check mark while the Check tool
         * is armed. Under any other tool the click is reverted, so a mark on
         * the chart always came from the Check action and nothing else.
         * The input keeps its own checked state, so anything reading or
         * saving the grid later is unaffected.
         */
        function guardCheckboxForCheckTool(box) {
            var cb = box.querySelector('.grid-checkbox');
            if (!cb) return;
            // Belt and braces: if the chart init that publishes
            // window.currentChartTool has not run for some reason, fall back
            // to reading the active tool straight off the palette, and treat
            // "can't tell" as not-armed rather than silently allowing a mark.
            function armedTool() {
                if (typeof window.currentChartTool === 'string') {
                    return window.currentChartTool;
                }
                var active = document.querySelector('.tool.active');
                return active ? active.getAttribute('data-tool') : null;
            }
            cb.addEventListener('click', function (e) {
                if (armedTool() !== 'check') {
                    e.preventDefault();
                }
            });
        }

        // Theme Toggle
        var themeToggle = document.getElementById('themeToggle');
        var body = document.body;
        var savedTheme = localStorage.getItem('theme');
        if (savedTheme === 'dark') {
            body.classList.add('dark-mode');
        }

            /* Keeps the toggle's accessible name and state honest. Without it the
            button announced nothing at all (no aria-label) and its title stayed
            "Toggle Dark Mode" even in dark mode, so a screen-reader user was
           never told which theme they were in or what the control would do. */
        function syncThemeToggleState() {
            var toggle = document.getElementById('themeToggle');
            if (!toggle) return;
            var isDark = body.classList.contains('dark-mode');
            var label = isDark ? 'Switch to light mode' : 'Switch to dark mode';
            toggle.setAttribute('aria-label', label);
            toggle.setAttribute('title', label);
            toggle.setAttribute('aria-pressed', isDark ? 'true' : 'false');
        }

        syncThemeToggleState();

        if (themeToggle) themeToggle.addEventListener('click', function () {
            body.classList.toggle('dark-mode');
            var isDark = body.classList.contains('dark-mode');
            localStorage.setItem('theme', isDark ? 'dark' : 'light');
            syncThemeToggleState();
            // Rebuild income chart with theme-appropriate colors
            if (typeof incomeChartInstance !== 'undefined' && incomeChartInstance) {
                var activePeriod = 'weekly';
                var activeBtn = document.querySelector('.period-btn.active');
                if (activeBtn && activeBtn.dataset.period) {
                    activePeriod = activeBtn.dataset.period;
                }
                loadFinancialChart(activePeriod);
            }
            // Rebuild procedure charts with theme-appropriate colors
            if (typeof procCountChartInstance !== 'undefined') {
                var procPeriod = 'overall';
                var procBtn = document.querySelector('.proc-period-btn.active');
                if (procBtn && procBtn.dataset.period) {
                    procPeriod = procBtn.dataset.period;
                }
                loadProcedureCharts(procPeriod);
            }
            // Rebuild the Doctors Calendar closure chart with
            // theme-appropriate colors (hook exposed by block-dates.js)
            if (typeof window.admRebuildClosureChart === 'function') {
                window.admRebuildClosureChart();
            }
            // Rebuild dashboard charts with theme-appropriate colors
            if (typeof dashboardDonutInstance !== 'undefined' && dashboardDonutInstance) {
                rebuildDashboardCharts();
            }
        });

// Medicine dropdown + quantity modal.
        (function wireMedicineField() {
            var pendingMedicine = null;
            var pendingInput = null;
            var activeField = null;
            var activeInput = null;

            document.addEventListener('click', function (e) {
                // toggle menu
                var toggle = e.target && e.target.closest ? e.target.closest('.medicine-field__toggle') : null;
                if (toggle) {
                    var field = toggle.closest('.medicine-field');
                    var menu = field ? field.querySelector('.medicine-menu') : null;
                    if (menu) {
                        var isActive = (activeField === field);
                        // close all menus first
                        document.querySelectorAll('.medicine-menu').forEach(function (m) {
                            m.style.display = 'none';
                            // move back from body if previously portaled by old code
                            if (m.parentNode === document.body && m._originParent) {
                                m._originParent.appendChild(m);
                                m._originParent = null;
                            }
                        });
                        activeField = null;
                        activeInput = null;
                        if (!isActive) {
                            activeField = field;
                            activeInput = field ? field.querySelector('.td-medicine') : null;
                            // portal to body to escape table cell clipping, but use absolute
                            // (not fixed) so the menu scrolls naturally with the page instead of
                            // staying pinned to the viewport
                            if (!menu._originParent) menu._originParent = menu.parentNode;
                            var rect = toggle.getBoundingClientRect();
                            var inputEl = field ? field.querySelector('.td-medicine') : null;
                            var inputRect = inputEl ? inputEl.getBoundingClientRect() : rect;
                            document.body.appendChild(menu);
                            menu.style.position = 'fixed';
                            menu.style.top = (inputRect.bottom + 6) + 'px';
                            menu.style.left = inputRect.left + 'px';
                            menu.style.zIndex = '1000';
                            menu.style.display = 'block';
                        }
                    }
                    return;
                }
                // option selected
                var opt = e.target && e.target.closest ? e.target.closest('.medicine-option') : null;
                if (opt) {
                    var field2 = activeField;
                    var input = activeInput;
                    document.querySelectorAll('.medicine-menu').forEach(function (m) {
                        m.style.display = 'none';
                        if (m.parentNode === document.body && m._originParent) {
                            m._originParent.appendChild(m);
                            m.style.position = '';
                            m.style.top = '';
                            m.style.left = '';
                        }
                    });
                    activeField = null;
                    activeInput = null;
                    pendingMedicine = opt.getAttribute('data-medicine');
                    pendingInput = input;
                    if (pendingMedicine && pendingMedicine !== 'None') {
                        var label = document.getElementById('medicine-qty-label');
                        if (label) label.textContent = pendingMedicine;
                        var modal = document.getElementById('medicine-qty-modal');
                        var qtyInput = document.getElementById('medicine-qty-input');
                        if (qtyInput) qtyInput.value = '1';
                        if (modal) modal.style.display = 'flex';
                        if (qtyInput) qtyInput.focus();
                    } else if (pendingMedicine === 'None') {
                        if (input) input.value = input.value.trim() ? input.value.trim() + ', None' : 'None';
                    }
                    return;
                }
                // close menus on outside click
                if (!e.target.closest('.medicine-field') && !e.target.closest('.medicine-menu')) {
                    document.querySelectorAll('.medicine-menu').forEach(function (m) {
                        m.style.display = 'none';
                        if (m.parentNode === document.body && m._originParent) {
                            m._originParent.appendChild(m);
                            m.style.position = '';
                            m.style.top = '';
                            m.style.left = '';
                        }
                    });
                activeField = null;
                activeInput = null;
            }
            });

            var confirmBtn = document.getElementById('medicine-qty-confirm');
            var cancelBtn = document.getElementById('medicine-qty-cancel');
            if (confirmBtn) {
                confirmBtn.addEventListener('click', function () {
                    var qtyInput = document.getElementById('medicine-qty-input');
                    var qty = qtyInput ? (qtyInput.value || '').trim() : '';
                    if (pendingInput && pendingMedicine) {
                        var entry = pendingMedicine + (qty ? ' (x' + qty + ')' : '');
                        pendingInput.value = pendingInput.value.trim()
                            ? pendingInput.value.trim() + ', ' + entry
                            : entry;
                    }
                    var modal = document.getElementById('medicine-qty-modal');
                    if (modal) modal.style.display = 'none';
                    pendingMedicine = null;
                    pendingInput = null;
                });
            }
            if (cancelBtn) {
                cancelBtn.addEventListener('click', function () {
                    var modal = document.getElementById('medicine-qty-modal');
                    if (modal) modal.style.display = 'none';
                    pendingMedicine = null;
                    pendingInput = null;
                });
            }
            var closeBtn = document.getElementById('medicine-qty-close');
            if (closeBtn) {
                closeBtn.addEventListener('click', function () {
                    var modal = document.getElementById('medicine-qty-modal');
                    if (modal) modal.style.display = 'none';
                    pendingMedicine = null;
                    pendingInput = null;
                });
            }
        })();