/* Dental / Treatment Plan notebook (admin side): ONE notebook per patient.
     - Patient Dashboard card: a plain textarea. No buttons of its own; the
       "Submit Information" button saves it (see treatmentPlanFormFields()).
     - My Patients button: the same notebook in a dialog, with its own Save
       button because that screen has no Submit Information.
   Keyed by the patient's account uid (walk-in placeholder accounts included).
   Text is only ever set through .value / textContent. */
(function () {
    'use strict';

    var MAX = 20000;

    function csrf() {
        var m = document.querySelector('meta[name="csrf-token"]');
        return m ? m.getAttribute('content') : '';
    }
    function toast(msg) { if (typeof showToast === 'function') showToast(msg); }
    function el(tag, cls, text) {
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text != null) n.textContent = text;
        return n;
    }
    function icon(name) { var s = el('span', 'material-symbols-rounded', name); s.setAttribute('aria-hidden', 'true'); return s; }
    function dentistName() {
        var s = document.querySelector('#td-treatment-table tbody .td-dentist');
        return s && s.value ? s.value.trim() : '';
    }
    function stamp(iso) {
        if (!iso) return '';
        var d = new Date(iso);
        return isNaN(d) ? '' : 'Last saved ' + d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
    }

    /* A notebook: textarea + "visible to patient" checkbox + small status line. */
    function createPanel(mount, withSave) {
        var st = { uid: null, pid: '', loaded: false, saving: false };

        var box = el('div', 'tp-composer');
        var text = el('textarea', 'tp-text tp-text--tall');
        text.maxLength = MAX; text.setAttribute('aria-label', 'Dental and treatment plan');
        text.placeholder = 'Write the plan here, as many sentences as you need.\n\ne.g. Phase 1: finish the root canal on #36, then place a crown.\nPhase 2: teeth whitening after 3 months.\nRemind the patient to floss daily.';
        text.disabled = true;
        var controls = el('div', 'tp-controls');
        var label = el('label', 'tp-check');
        var visible = el('input'); visible.type = 'checkbox'; visible.disabled = true;
        label.appendChild(visible); label.appendChild(document.createTextNode(' Visible to patient'));
        var status = el('span', 'tp-count', '');
        controls.appendChild(label); controls.appendChild(status); controls.appendChild(el('span', 'tp-spacer'));
        var saveBtn = null;
        if (withSave) {
            saveBtn = el('button', 'tp-btn'); saveBtn.type = 'button'; saveBtn.disabled = true;
            saveBtn.appendChild(icon('save')); saveBtn.appendChild(el('span', null, 'Save plan'));
            controls.appendChild(saveBtn);
        }
        box.appendChild(text); box.appendChild(controls);
        mount.textContent = ''; mount.appendChild(box);

        function setStatus(extra) {
            status.textContent = text.value.length + ' / ' + MAX + (extra ? '  ·  ' + extra : '');
        }
        function setEnabled(on) {
            text.disabled = !on; visible.disabled = !on; if (saveBtn) saveBtn.disabled = !on;
        }
        text.addEventListener('input', function () { setStatus(''); });

        function load(uid, pid) {
            st.uid = uid || null; st.pid = pid || ''; st.loaded = false;
            text.value = ''; visible.checked = false; setEnabled(false);
            setStatus(uid ? 'Loading…' : '');
            if (!uid) return;
            fetch('/admin/treatment_plan/' + encodeURIComponent(uid) + '?patient_id=' + encodeURIComponent(pid || ''), { credentials: 'same-origin' })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (st.uid !== uid) return;
                    if (!withSave && d && (d.no_account || (!d.success && /account/i.test(d.message || '')))) {
                        // Nothing saved yet. Submit Information looks the account up itself, so let the dentist write.
                        st.loaded = true; setEnabled(true); setStatus('');
                        return;
                    }
                    if (!d || !d.success) { setStatus((d && d.message) || 'Could not load the plan.'); return; }
                    text.value = (d.plan && d.plan.text) || '';
                    visible.checked = !!(d.plan && d.plan.visible_to_patient);
                    st.loaded = true; setEnabled(true);
                    setStatus(stamp(d.plan && d.plan.updated_at));
                })
                .catch(function () { setStatus('Could not load the plan.'); });
        }
        function reset() { st.uid = null; st.loaded = false; text.value = ''; visible.checked = false; setEnabled(false); setStatus(''); }

        if (saveBtn) {
            saveBtn.addEventListener('click', function () {
                if (st.saving || !st.loaded) return;
                st.saving = true; saveBtn.disabled = true;
                var fd = new FormData();
                fd.append('uid', st.uid); fd.append('patient_id', st.pid); fd.append('text', text.value);
                fd.append('visible_to_patient', visible.checked ? 'true' : 'false');
                fd.append('dentist', dentistName()); fd.append('csrf_token', csrf());
                fetch('/admin/save_treatment_plan', { method: 'POST', body: fd, headers: { 'X-CSRFToken': csrf() } })
                    .then(function (r) { return r.json(); })
                    .then(function (d) {
                        if (!d || !d.success) { toast((d && d.message) || 'Could not save the plan.'); return; }
                        setStatus(stamp(d.plan && d.plan.updated_at)); toast('Treatment plan saved.');
                    })
                    .catch(function () { toast('Could not save the plan.'); })
                    .then(function () { st.saving = false; saveBtn.disabled = false; });
            });
        }
        return {
            load: load, reset: reset,
            fields: function () {
                if (!st.loaded) return {};          // never send (and so never wipe) a plan that did not load
                return { plan_present: '1', plan_text: text.value, plan_visible: visible.checked ? 'true' : 'false', plan_dentist: dentistName() };
            }
        };
    }

    /* ---------- Patient Dashboard card ---------- */
    var dashPanel = null;
    function dash() {
        if (!dashPanel) { var m = document.getElementById('tp-mount'); if (m) dashPanel = createPanel(m, false); }
        return dashPanel;
    }
    window.loadTreatmentPlan = function (uid, pid) {
        var card = document.getElementById('td-plan-section'); if (card) card.style.display = 'block';
        var p = dash(); if (p) p.load(uid, pid);
    };
    window.resetTreatmentPlan = function () {
        var card = document.getElementById('td-plan-section'); if (card) card.style.display = 'none';
        var p = dash(); if (p) p.reset();
    };
    /* Called by the Submit Information code, which adds these to the form it posts. */
    window.treatmentPlanFormFields = function () {
        var p = dashPanel; return p ? p.fields() : {};
    };

    /* ---------- My Patients: the same notebook in a dialog ---------- */
    var modalPanel = null;
    function closeModal() { var m = document.getElementById('tpModal'); if (m) m.classList.remove('is-open'); }
    function ensureModal() {
        var m = document.getElementById('tpModal'); if (m) return m;
        m = el('div', 'tp-overlay'); m.id = 'tpModal'; m.setAttribute('role', 'dialog'); m.setAttribute('aria-modal', 'true'); m.setAttribute('aria-labelledby', 'tpModalTitle');
        var dlg = el('div', 'tp-dialog');
        var head = el('div', 'tp-dialog__head');
        var ic = icon('edit_note'); ic.classList.add('tp-head__icon'); head.appendChild(ic);
        var ht = el('div'); var h = el('h3', null, 'Dental / Treatment Plan'); h.id = 'tpModalTitle';
        var sub = el('p', null, ''); sub.id = 'tpModalSub'; ht.appendChild(h); ht.appendChild(sub);
        head.appendChild(ht); head.appendChild(el('span', 'tp-spacer'));
        var x = el('button', 'tp-icon'); x.type = 'button'; x.setAttribute('aria-label', 'Close'); x.appendChild(icon('close'));
        x.addEventListener('click', closeModal); head.appendChild(x);
        var body = el('div', 'tp-dialog__body'); var mount = el('div'); body.appendChild(mount);
        dlg.appendChild(head); dlg.appendChild(body); m.appendChild(dlg);
        m.addEventListener('click', function (e) { if (e.target === m) closeModal(); });
        document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeModal(); });
        document.body.appendChild(m);
        modalPanel = createPanel(mount, true);
        return m;
    }
    window.openTreatmentPlanModal = function (uid, name, pid) {
        var m = ensureModal(); m.classList.add('is-open');
        document.getElementById('tpModalSub').textContent = name || '';
        modalPanel.load(uid, pid);
    };
})();