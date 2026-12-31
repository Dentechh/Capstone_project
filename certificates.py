"""Dental certificates and prescriptions: saved so they can be reprinted."""
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone

from flask import jsonify, request, session
from google.cloud import firestore

from cache_store import SimpleCache

COLLECTION = "IssuedDocuments"
OWNER_DENTIST = "Dr. Julix Dionne Capizonda"
PH = timezone(timedelta(hours=8))
CACHE_SECONDS = 600
RECENT = 100  # only the newest ones are listed, to save reads
TYPES = {"certificate": "Dental certificate", "prescription": "Prescription"}
# field name: longest allowed text
FIELDS = {"patient": 120, "patient_id": 80, "age": 3, "address": 160, "dentist": 80,
          "license": 30, "ptr": 30, "date": 10, "visit_date": 10, "diagnosis": 600,
          "treatment": 600, "rest_days": 3, "remarks": 600}


def register_certificates(app, db, is_admin, write_log, patient_info):
    cache = SimpleCache()
    lock = threading.Lock()

    def refresh():
        with lock:
            cache.invalidate("docs")

    def log(action, detail):
        now = datetime.now(timezone.utc)
        try:
            write_log({
                "id": uuid.uuid4().hex[:12], "ts": now.isoformat(),
                "day": now.astimezone(PH).strftime("%Y-%m-%d"),
                "category": "documents", "action": action, "detail": detail, "target": "",
                "actor_name": str(session.get("admin_name") or session.get("admin_email") or "Staff")[:80],
                "actor_email": session.get("admin_email", ""),
                "actor_uid": session.get("admin_uid", ""),
                "actor_role": session.get("admin_role") or "admin",
            })
        except Exception as e:
            print("Certificate log skipped:", e)

    def denied():
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    def dentists():
        names = cache.get("dentists")
        if names is None:
            data = db.collection("Settings").document("dentists").get().to_dict() or {}
            raw = data.get("dentists")
            if not isinstance(raw, list):
                raw = next((v for v in data.values() if isinstance(v, list)), [])
            names = [OWNER_DENTIST]
            for item in raw:
                if isinstance(item, dict):
                    item = item.get("name")
                name = " ".join(str(item or "").split())
                if name and name.lower() != OWNER_DENTIST.lower():
                    names.append(name)
            cache.set("dentists", names, ttl_seconds=60)
        return names

    def list_docs():
        if not is_admin():
            return denied()
        with lock:
            docs = cache.get("docs")
            if docs is None:
                query = (db.collection(COLLECTION)
                         .order_by("created_at", direction=firestore.Query.DESCENDING)
                         .limit(RECENT))
                docs = [dict(d.to_dict(), id=d.id) for d in query.stream()]
                cache.set("docs", docs, ttl_seconds=CACHE_SECONDS)
        return jsonify({"success": True, "docs": docs, "dentists": dentists()})

    def save_doc():
        if not is_admin():
            return denied()
        form = request.form
        kind = form.get("type")
        record = {k: form.get(k, "").strip()[:n] for k, n in FIELDS.items()}
        try:
            datetime.strptime(record["date"], "%Y-%m-%d")
            rows = json.loads(form.get("medicines") or "[]")
            medicines = [
                {"name": str(r.get("name", "")).strip()[:100],
                 "quantity": str(r.get("quantity", "")).strip()[:30],
                 "instructions": str(r.get("instructions", "")).strip()[:200]}
                for r in rows[:10]
            ]
        except (ValueError, TypeError, AttributeError):
            return jsonify({"success": False, "message": "Check the date and medicines."}), 400
        if kind == "prescription" and any(
                not m["name"] and (m["quantity"] or m["instructions"]) for m in medicines):
            return jsonify({"success": False, "message": "A medicine is missing its name."}), 400
        medicines = [m for m in medicines if m["name"]]
        if kind not in TYPES or not record["patient"] or not record["dentist"]:
            return jsonify({"success": False, "message": "Patient and dentist are required."}), 400
        if kind == "prescription" and not medicines:
            return jsonify({"success": False, "message": "Add at least one medicine."}), 400
        if kind == "certificate" and not (record["diagnosis"] or record["treatment"]):
            return jsonify({"success": False, "message": "Enter the findings or the treatment done."}), 400
        record.update(type=kind, medicines=medicines if kind == "prescription" else [],
                      created_at=datetime.now(timezone.utc).isoformat())
        ref = db.collection(COLLECTION).document()
        ref.set(record)
        refresh()
        log("Issued " + TYPES[kind].lower(), record["patient"])
        return jsonify({"success": True, "doc": dict(record, id=ref.id)})

    def delete_doc():
        if not is_admin():
            return denied()
        doc_id = request.form.get("id", "")
        if not doc_id:
            return jsonify({"success": False, "message": "Missing record."}), 400
        ref = db.collection(COLLECTION).document(doc_id)
        data = ref.get().to_dict() or {}
        ref.delete()
        refresh()
        log("Deleted " + TYPES.get(data.get("type"), "document").lower(), data.get("patient", ""))
        return jsonify({"success": True})

    def patient():
        if not is_admin():
            return denied()
        patient_id = request.args.get("id", "").strip()
        if not patient_id or "/" in patient_id:
            return jsonify({"success": False, "message": "Missing patient."}), 400
        info = patient_info(patient_id)
        if not info:
            return jsonify({"success": False, "message": "Patient not found."}), 404
        return jsonify({"success": True, "patient": info})

    app.add_url_rule("/admin/certificates/patient", "certificates_patient", patient)
    app.add_url_rule("/admin/certificates", "certificates_list", list_docs)
    app.add_url_rule("/admin/certificates/save", "certificates_save", save_doc, methods=["POST"])
    app.add_url_rule("/admin/certificates/delete", "certificates_delete", delete_doc, methods=["POST"])