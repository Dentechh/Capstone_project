"""Patient data backup / restore for the admin "My Patients" page.

Kept in its own module (like messaging.py) so main.py only needs a few lines:

    from patient_backup import BackupMixin
    class DentalClinicApp(BaseFlaskApp, MessagingMixin, BackupMixin): ...
    self._register_backup_routes()        # at the end of _register_routes()

Routes (all admin-only, all POST so they are CSRF protected):
    /admin/backup/export    download one .json file with everything
    /admin/backup/preview   read an uploaded backup and report what it holds
                            (writes nothing)
    /admin/backup/import    restore it

Restore rules:
  * It NEVER overwrites. A Patients document or an account that already exists
    is skipped, so an import can never replace newer data with older data.
  * An account's treatment records (Approve, Done_procedure, appointments) are
    only restored together with an account that did not exist.
  * Each account's records are written BEFORE the account document itself, so
    if an import is interrupted, running it again finishes the job.
"""

import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import threading
from datetime import UTC, datetime, timedelta, timezone

from flask import Response, jsonify, request, session

try:  # the real Firestore types; only needed to (de)serialise special values
    from google.cloud import firestore as _firestore
    _GeoPoint = _firestore.GeoPoint
    _DocumentReference = _firestore.DocumentReference
except Exception:  # pragma: no cover - lets the helpers be unit tested alone
    _firestore = None

    class _GeoPoint:  # type: ignore
        def __init__(self, latitude, longitude):
            self.latitude, self.longitude = latitude, longitude

    class _DocumentReference:  # type: ignore
        path = ""

_PH_TZ = timezone(timedelta(hours=8))

BACKUP_FORMAT = "capizonda-backup"
BACKUP_VERSION = 1
BACKUP_MAX_BYTES = 200 * 1024 * 1024          # largest backup file we accept
BACKUP_SUBCOLLECTIONS = ("Approve", "Done_procedure", "appointments")
_FS = "__fs__"                                  # marks an encoded special value
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.@+:\-]{1,150}$")
_PATIENT_NUM = re.compile(r"^P-(\d+)$")


# ---------------------------------------------------------------------------
# Firestore value <-> JSON helpers (module level so they can be tested alone)
# ---------------------------------------------------------------------------
def fs_encode(value):
    """Turn a Firestore value into something json.dumps can write."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return {_FS: "datetime", "v": value.isoformat()}
    if isinstance(value, _GeoPoint):
        return {_FS: "geopoint", "lat": value.latitude, "lng": value.longitude}
    if isinstance(value, _DocumentReference):
        return {_FS: "ref", "v": value.path}
    if isinstance(value, (bytes, bytearray)):
        return {_FS: "bytes", "v": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        return {str(k): fs_encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [fs_encode(v) for v in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def fs_decode(value, db=None):
    """Inverse of fs_encode."""
    if isinstance(value, dict):
        kind = value.get(_FS)
        if kind == "datetime":
            return datetime.fromisoformat(value["v"])
        if kind == "geopoint":
            return _GeoPoint(value["lat"], value["lng"])
        if kind == "bytes":
            return base64.b64decode(value["v"])
        if kind == "ref":
            path = str(value.get("v", ""))
            if db is not None and path and len(path.split("/")) % 2 == 0:
                return db.document(path)
            return path
        return {k: fs_decode(v, db) for k, v in value.items()}
    if isinstance(value, list):
        return [fs_decode(v, db) for v in value]
    return value


def backup_checksum(body):
    """SHA-256 over the data part of a backup (detects damaged/edited files)."""
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class _BatchWriter:
    """Firestore batched writes, flushed by operation count and by size."""

    def __init__(self, db, max_ops=300, max_bytes=6 * 1024 * 1024):
        self.db, self.max_ops, self.max_bytes = db, max_ops, max_bytes
        self.batch, self.ops, self.size = db.batch(), 0, 0

    def set(self, ref, data, approx_bytes):
        if self.ops and (self.ops >= self.max_ops or self.size + approx_bytes > self.max_bytes):
            self.flush()
        self.batch.set(ref, data)
        self.ops += 1
        self.size += approx_bytes

    def flush(self):
        if self.ops:
            self.batch.commit()
        self.batch, self.ops, self.size = self.db.batch(), 0, 0


# ---------------------------------------------------------------------------
# The mixin
# ---------------------------------------------------------------------------
class BackupMixin:
    _backup_lock = threading.Lock()

    def _register_backup_routes(self):
        self.app.route("/admin/backup/export", methods=["POST"])(self.admin_backup_export)
        self.app.route("/admin/backup/preview", methods=["POST"])(self.admin_backup_preview)
        self.app.route("/admin/backup/import", methods=["POST"])(self.admin_backup_import)
        self.app.route("/admin/backup/report", methods=["POST"])(self.admin_backup_report)
        self.app.route("/admin/backup/auto/list")(self.admin_backup_auto_list)
        self.app.route("/admin/backup/auto/download", methods=["POST"])(self.admin_backup_auto_download)
        self.app.route("/cron/backup", methods=["GET"])(self.cron_backup)

    # --- export -----------------------------------------------------------
    def _backup_build(self, include_charts):
        patients = []
        for doc in self.db.collection(self.Doc_Patients).stream():
            patients.append({"id": doc.id, "data": fs_encode(doc.to_dict() or {})})

        sub_names = self._backup_sub_names()

        # One query per record type for ALL accounts, instead of one per account.
        subs_by_account = {}
        for name in sub_names:
            for sd in self.db.collection_group(name).stream():
                owner = sd.reference.parent.parent
                if owner is None or owner.parent.id != self.Customer_Account:
                    continue
                d = sd.to_dict() or {}
                if not include_charts and name == "Done_procedure":
                    d.pop("chart_image", None)
                subs_by_account.setdefault(owner.id, {}).setdefault(name, []).append(
                    {"id": sd.id, "data": fs_encode(d)}
                )

        accounts = []
        for doc in self.db.collection(self.Customer_Account).stream():
            accounts.append({
                "id": doc.id,
                "data": fs_encode(doc.to_dict() or {}),
                "subcollections": subs_by_account.get(doc.id, {}),
            })

        counters = {}
        snap = self.db.collection("Counters").document("patients").get()
        if snap.exists:
            counters["patients"] = fs_encode(snap.to_dict() or {})

        body = {"patients": patients, "accounts": accounts, "counters": counters}
        procedures = sum(
            len((item["data"] or {}).get("procedures") or [])
            for a in accounts for item in a["subcollections"].get("Done_procedure", [])
        )
        return {
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "created_at": datetime.now(UTC).isoformat(),
            "created_by": str(session.get("admin_name", "") or "")[:80],
            "include_charts": bool(include_charts),
            "counts": {
                "patients": len(patients),
                "accounts": len(accounts),
                "treatment_records": procedures,
            },
            "note": "Confidential patient records. Keep this file somewhere safe.",
            "sha256": backup_checksum(body),
            **body,
        }

    def _backup_sub_names(self):
        names = list(BACKUP_SUBCOLLECTIONS)
        client_sub = getattr(self, "Appointment_cliets", "appointments")
        return [client_sub if n == "appointments" else n for n in names]

    def admin_backup_export(self):
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        include_charts = request.form.get("include_charts", "1") != "0"
        try:
            payload = self._backup_build(include_charts)
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            self._backup_mark_ok("manual", payload.get("counts"), len(body))
            stamp = datetime.now(_PH_TZ).strftime("%Y-%m-%d_%H%M")
            resp = Response(body, mimetype="application/json")
            resp.headers["Content-Disposition"] = (
                f'attachment; filename="capizonda-backup-{stamp}.json"'
            )
            return resp
        except Exception as e:
            import traceback
            traceback.print_exc()
            print("BACKUP EXPORT ERROR:", e)
            return jsonify({"success": False,
                            "message": "Could not create the backup. Please try again."}), 500

    # --- automatic backups --------------------------------------------------
    # A scheduler (the same one that calls /cron/send-reminders) calls
    # GET /cron/backup with the X-Cron-Token header, e.g. once a day. The copy
    # is the same file the Download button gives (without chart images), gzipped
    # and stored in Firestore under Auto_Backups/<id>/chunks, and the last
    # AUTO_BACKUP_KEEP copies are kept. Settings/backup_status remembers when a
    # backup last worked (manual download or automatic) so the Clinic Overview
    # can warn when it has been too long.
    BACKUP_STATUS_COLLECTION = "Settings"
    BACKUP_STATUS_DOC = "backup_status"
    AUTO_BACKUPS = "Auto_Backups"
    AUTO_BACKUP_KEEP = 7
    AUTO_CHUNK_CHARS = 700_000          # Firestore documents are limited to 1 MiB
    BACKUP_STALE_DAYS = 7
    _AUTO_ID = re.compile(r"^\d{8}-\d{6}$")

    def _backup_status_ref(self):
        return self.db.collection(self.BACKUP_STATUS_COLLECTION).document(self.BACKUP_STATUS_DOC)

    def _backup_mark_ok(self, kind, counts=None, size=0):
        """Remember that a backup just worked. Never raises."""
        try:
            self._backup_status_ref().set({
                "last_ok_at": datetime.now(UTC).isoformat(),
                "last_ok_kind": kind,
                "last_ok_counts": counts or {},
                "last_ok_bytes": int(size or 0),
            }, merge=True)
        except Exception as e:
            print("BACKUP STATUS ERROR:", e)

    def _backup_mark_error(self, message):
        try:
            self._backup_status_ref().set({
                "last_error_at": datetime.now(UTC).isoformat(),
                "last_error": str(message or "")[:200],
            }, merge=True)
        except Exception as e:
            print("BACKUP STATUS ERROR:", e)

    def _backup_overview(self):
        """What the Clinic Overview needs: when did a backup last work."""
        info = {"last_ok_at": "", "days_ago": None, "kind": "", "stale": True,
                "error": "", "error_at": ""}
        try:
            snap = self._backup_status_ref().get()
            d = (snap.to_dict() or {}) if snap.exists else {}
            ok_at = str(d.get("last_ok_at") or "")
            if ok_at:
                days = (datetime.now(UTC) - datetime.fromisoformat(ok_at)).days
                info.update({"last_ok_at": ok_at, "days_ago": max(days, 0),
                             "kind": str(d.get("last_ok_kind") or ""),
                             "stale": days >= self.BACKUP_STALE_DAYS})
            err_at = str(d.get("last_error_at") or "")
            if err_at and err_at > ok_at:
                info.update({"error_at": err_at, "error": str(d.get("last_error") or "")})
        except Exception as e:
            print("BACKUP OVERVIEW ERROR:", e)
        return info

    def cron_backup(self):
        expected = os.getenv("REMINDER_CRON_TOKEN", "")
        supplied = request.headers.get("X-Cron-Token", "")
        if len(expected) < 24 or not hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8")
        ):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        if self._backup_lock.locked():
            return jsonify({"success": True, "message": "A backup or restore is already running."}), 202
        # Runs in the background so the scheduler's request is answered at once.
        threading.Thread(target=self._backup_run_auto, daemon=True).start()
        return jsonify({"success": True, "message": "Backup started."}), 202

    def _backup_run_auto(self):
        if not self._backup_lock.acquire(blocking=False):
            return
        written = None
        try:
            with self.app.test_request_context():
                payload = self._backup_build(False)
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            packed = base64.b64encode(gzip.compress(raw, 6)).decode("ascii")
            size = self.AUTO_CHUNK_CHARS
            chunks = [packed[i:i + size] for i in range(0, len(packed), size)] or [""]
            bid = datetime.now(_PH_TZ).strftime("%Y%m%d-%H%M%S")
            ref = self.db.collection(self.AUTO_BACKUPS).document(bid)
            written = ref
            for n, part in enumerate(chunks):
                ref.collection("chunks").document(f"{n:04d}").set({"n": n, "data": part})
            # The summary document goes in LAST, so a half-written copy never shows up.
            ref.set({
                "created_at": datetime.now(UTC).isoformat(),
                "counts": payload.get("counts", {}),
                "bytes_raw": len(raw),
                "chunks": len(chunks),
                "sha256": payload.get("sha256", ""),
                "include_charts": False,
            })
            written = None
            self._backup_prune_auto()
            self._backup_mark_ok("auto", payload.get("counts"), len(raw))
            print("AUTO BACKUP OK:", bid, payload.get("counts"))
        except Exception as e:
            print("AUTO BACKUP ERROR:", e)
            self._backup_mark_error(e)
            if written is not None:      # remove what a failed run left behind
                try:
                    for c in written.collection("chunks").stream():
                        c.reference.delete()
                except Exception:
                    pass
        finally:
            self._backup_lock.release()

    def _backup_prune_auto(self):
        """Keep only the newest AUTO_BACKUP_KEEP automatic copies."""
        try:
            snaps = sorted(self.db.collection(self.AUTO_BACKUPS).stream(),
                           key=lambda s: s.id, reverse=True)
            for snap in snaps[self.AUTO_BACKUP_KEEP:]:
                for c in snap.reference.collection("chunks").stream():
                    c.reference.delete()
                snap.reference.delete()
        except Exception as e:
            print("AUTO BACKUP PRUNE ERROR:", e)

    def admin_backup_auto_list(self):
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            snaps = sorted(self.db.collection(self.AUTO_BACKUPS).stream(),
                           key=lambda s: s.id, reverse=True)[: self.AUTO_BACKUP_KEEP]
            items = []
            for s in snaps:
                d = s.to_dict() or {}
                items.append({"id": s.id, "created_at": d.get("created_at", ""),
                              "counts": d.get("counts", {}), "bytes": d.get("bytes_raw", 0)})
            return jsonify({"success": True, "backups": items})
        except Exception as e:
            print("AUTO BACKUP LIST ERROR:", e)
            return jsonify({"success": False, "message": "Could not load the automatic backups."}), 500

    def admin_backup_auto_download(self):
        """Download one automatic copy as the same .json file the Download button
        gives, so it can be used with Restore."""
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        bid = str(request.form.get("id", "")).strip()
        if not self._AUTO_ID.match(bid):
            return jsonify({"success": False, "message": "Unknown backup."}), 400
        try:
            ref = self.db.collection(self.AUTO_BACKUPS).document(bid)
            meta = ref.get()
            if not meta.exists:
                return jsonify({"success": False, "message": "That backup no longer exists."}), 404
            count = int((meta.to_dict() or {}).get("chunks", 0))
            parts = []
            for i in range(count):
                snap = ref.collection("chunks").document(f"{i:04d}").get()
                if not snap.exists:
                    return jsonify({"success": False, "message": "That backup is incomplete."}), 500
                parts.append((snap.to_dict() or {}).get("data", ""))
            raw = gzip.decompress(base64.b64decode("".join(parts)))
            resp = Response(raw, mimetype="application/json")
            resp.headers["Content-Disposition"] = f'attachment; filename="capizonda-backup-auto-{bid}.json"'
            return resp
        except Exception as e:
            print("AUTO BACKUP DOWNLOAD ERROR:", e)
            return jsonify({"success": False, "message": "Could not read that backup."}), 500

    # --- readable copy: Excel / Word (for reading and printing only) ------
    def admin_backup_report(self):
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        fmt = request.form.get("format", "").strip().lower()
        if fmt not in ("xlsx", "docx"):
            return jsonify({"success": False, "message": "Choose Excel or Word."}), 400
        try:
            import patient_report
            payload = self._backup_build(include_charts=False)
            if fmt == "xlsx":
                data = patient_report.build_xlsx(payload)
                mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            else:
                data = patient_report.build_docx(payload)
                mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            stamp = datetime.now(_PH_TZ).strftime("%Y-%m-%d_%H%M")
            resp = Response(data, mimetype=mime)
            resp.headers["Content-Disposition"] = (
                f'attachment; filename="capizonda-patient-records-{stamp}.{fmt}"'
            )
            return resp
        except ImportError:
            return jsonify({"success": False,
                            "message": "Excel/Word export needs two packages. On the server run: "
                                       "pip install openpyxl python-docx"}), 501
        except Exception as e:
            print("BACKUP REPORT ERROR:", e)
            return jsonify({"success": False,
                            "message": "Could not create the document. Please try again."}), 500

    # --- reading + checking an uploaded backup ---------------------------
    def _backup_read_upload(self):
        """-> (data, error_message, http_status)"""
        f = request.files.get("backup_file")
        if not f or not f.filename:
            return None, "Choose a backup file first.", 400
        if not f.filename.lower().endswith(".json"):
            return None, "That is not a backup file (it must end in .json).", 400
        raw = f.read(BACKUP_MAX_BYTES + 1)
        if len(raw) > BACKUP_MAX_BYTES:
            return None, "That backup file is too large to import here.", 413
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except Exception:
            return None, "That file could not be read. It may be damaged.", 400
        err = self._backup_validate(data)
        if err:
            return None, err, 400
        return data, None, 200

    def _backup_validate(self, data):
        """Return an error message, or None when the backup is usable."""
        if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT:
            return "That is not a Capizonda backup file."
        version = data.get("version")
        if not isinstance(version, int) or version < 1 or version > BACKUP_VERSION:
            return "This backup was made by a newer version and cannot be imported."
        patients, accounts = data.get("patients"), data.get("accounts")
        counters = data.get("counters", {})
        if not isinstance(patients, list) or not isinstance(accounts, list) \
                or not isinstance(counters, dict):
            return "The backup file is incomplete."
        allowed_subs = set(self._backup_sub_names())
        for p in patients:
            if not isinstance(p, dict) or not isinstance(p.get("data"), dict) \
                    or not _SAFE_ID.match(str(p.get("id", ""))):
                return "The backup file contains an invalid patient entry."
        for a in accounts:
            if not isinstance(a, dict) or not isinstance(a.get("data"), dict) \
                    or not _SAFE_ID.match(str(a.get("id", ""))):
                return "The backup file contains an invalid account entry."
            subs = a.get("subcollections", {})
            if not isinstance(subs, dict) or not set(subs) <= allowed_subs:
                return "The backup file contains unknown record types."
            for items in subs.values():
                if not isinstance(items, list):
                    return "The backup file is incomplete."
                for it in items:
                    if not isinstance(it, dict) or not isinstance(it.get("data"), dict) \
                            or not _SAFE_ID.match(str(it.get("id", ""))):
                        return "The backup file contains an invalid record."
        body = {"patients": patients, "accounts": accounts, "counters": counters}
        if data.get("sha256") != backup_checksum(body):
            return "The backup file was changed or damaged and cannot be trusted."
        return None

    def _backup_existing_ids(self, collection, ids):
        existing = set()
        col = self.db.collection(collection)
        ids = list(ids)
        for i in range(0, len(ids), 300):
            refs = [col.document(x) for x in ids[i:i + 300]]
            for snap in self.db.get_all(refs):
                if snap.exists:
                    existing.add(snap.id)
        return existing

    def _backup_plan(self, data):
        """Work out what an import would add and what it would skip."""
        existing_p = self._backup_existing_ids(
            self.Doc_Patients, [p["id"] for p in data["patients"]])
        existing_a = self._backup_existing_ids(
            self.Customer_Account, [a["id"] for a in data["accounts"]])
        new_patients = [p for p in data["patients"] if p["id"] not in existing_p]
        new_accounts = [a for a in data["accounts"] if a["id"] not in existing_a]
        records = {n: 0 for n in self._backup_sub_names()}
        treatments = 0
        for a in new_accounts:
            for name, items in a.get("subcollections", {}).items():
                records[name] = records.get(name, 0) + len(items)
                if name == "Done_procedure":
                    treatments += sum(len((i["data"].get("procedures") or [])) for i in items)
        summary = {
            "created_at": data.get("created_at", ""),
            "created_by": data.get("created_by", ""),
            "include_charts": bool(data.get("include_charts", True)),
            "patients_in_file": len(data["patients"]),
            "patients_new": len(new_patients),
            "patients_skipped": len(data["patients"]) - len(new_patients),
            "accounts_in_file": len(data["accounts"]),
            "accounts_new": len(new_accounts),
            "accounts_skipped": len(data["accounts"]) - len(new_accounts),
            "treatment_records_new": treatments,
            "appointments_new": records.get(self.Appointment_cliets, 0),
        }
        return summary, new_patients, new_accounts

    def admin_backup_preview(self):
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            data, err, status = self._backup_read_upload()
            if err:
                return jsonify({"success": False, "message": err}), status
            summary, _, _ = self._backup_plan(data)
            return jsonify({"success": True, "summary": summary})
        except Exception as e:
            print("BACKUP PREVIEW ERROR:", e)
            return jsonify({"success": False,
                            "message": "Could not read the backup. Please try again."}), 500

    # --- restore ----------------------------------------------------------
    def admin_backup_import(self):
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        if not self._backup_lock.acquire(blocking=False):
            return jsonify({"success": False,
                            "message": "A restore is already running. Please wait."}), 409
        try:
            data, err, status = self._backup_read_upload()
            if err:
                return jsonify({"success": False, "message": err}), status
            summary, new_patients, new_accounts = self._backup_plan(data)

            writer = _BatchWriter(self.db)
            pat_col = self.db.collection(self.Doc_Patients)
            acc_col = self.db.collection(self.Customer_Account)
            restored_rows = []
            max_number = 0

            def write(ref, enc):
                writer.set(ref, fs_decode(enc, self.db), len(json.dumps(enc)) + 200)

            for p in new_patients:
                write(pat_col.document(p["id"]), p["data"])
                m = _PATIENT_NUM.match(p["id"])
                if m:
                    max_number = max(max_number, int(m.group(1)))

            for a in new_accounts:
                acc_ref = acc_col.document(a["id"])
                # records first, the account document last (see module note)
                for name, items in a.get("subcollections", {}).items():
                    for it in items:
                        write(acc_ref.collection(name).document(it["id"]), it["data"])
                        if name == "Done_procedure":
                            rows = it["data"].get("procedures") or []
                            restored_rows.extend(r for r in rows if isinstance(r, dict))
                write(acc_ref, a["data"])
            writer.flush()

            self._backup_bump_counter(data.get("counters", {}), max_number)
            self._backup_after_restore(restored_rows)

            detail = (f"{summary['patients_new']} patients, "
                      f"{summary['accounts_new']} accounts, "
                      f"{summary['treatment_records_new']} treatment records restored")
            return jsonify({"success": True, "summary": summary, "detail": detail,
                            "message": "Backup restored. " + detail + "."})
        except Exception as e:
            print("BACKUP IMPORT ERROR:", e)
            return jsonify({"success": False,
                            "message": "The restore stopped part-way. Run the same "
                                       "import again to finish it; nothing is overwritten."}), 500
        finally:
            self._backup_lock.release()

    def _backup_bump_counter(self, counters, restored_max):
        """Make sure new Patient IDs never collide with restored ones."""
        try:
            wanted = restored_max
            saved = (counters.get("patients") or {}).get("last_number")
            if isinstance(saved, int):
                wanted = max(wanted, saved)
            if wanted <= 0:
                return
            ref = self.db.collection("Counters").document("patients")
            snap = ref.get()
            current = (snap.to_dict() or {}).get("last_number", 0) if snap.exists else 0
            if not isinstance(current, int) or current < wanted:
                ref.set({"last_number": wanted}, merge=True)
        except Exception as e:
            print("BACKUP counter bump failed:", e)

    def _backup_after_restore(self, restored_rows):
        """Refresh caches and the daily financial aggregates."""
        for fn in ("_invalidate_accounts_cache", "_invalidate_patients_cache",
                   "_invalidate_financial_cache"):
            try:
                getattr(self, fn)()
            except Exception as e:
                print("BACKUP cache refresh failed:", fn, e)
        if restored_rows:
            try:
                self._agg_apply_rows(add=restored_rows)   # never raises
            except Exception as e:
                print("BACKUP aggregate update failed (run /admin/aggregates/repair):", e)