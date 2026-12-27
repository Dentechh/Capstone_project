"""Admin only: move one patient's records to a different login account."""
from flask import jsonify, request, session
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter


class ChangeLoginMixin:

    def _register_change_login_routes(self):
        path = "/admin/change_login"
        self.ACTIVITY_ROUTES = {**self.ACTIVITY_ROUTES,
                                path: ("patients", "Changed a patient's login account")}
        self.app.route(path, methods=["POST"])(self.admin_change_login)

    def admin_change_login(self):
        def fail(message, code=400):
            return jsonify({"success": False, "message": message}), code

        if not session.get("admin_logged_in"):
            return fail("Unauthorized", 403)

        patient_id = request.form.get("patient_id", "").strip()
        email = request.form.get("email", "").strip()
        confirmed = request.form.get("confirm") == "true"
        if not patient_id or "/" in patient_id or not email:
            return fail("Choose a patient and type the new email.")

        try:
            accounts = self.db.collection(self.Customer_Account)
            patients = self.db.collection(self.Doc_Patients)

            patient_ref = patients.document(patient_id)
            patient_doc = patient_ref.get()
            if not patient_doc.exists:
                return fail("Patient record not found.", 404)
            patient = patient_doc.to_dict() or {}
            old_uid = patient.get("account_uid") or ""

            # The new account: a real login that has signed in at least once
            found = {}
            for value in {email, email.lower()}:
                for doc in accounts.where(filter=FieldFilter("email", "==", value)).stream():
                    data = doc.to_dict() or {}
                    if (data.get("provider") in ("google", "password")
                            and not data.get("login_removed")):
                        found[doc.id] = data
            if not found:
                return fail("No account uses that email. Ask the patient to sign in once first.", 404)
            if len(found) > 1:
                return fail("More than one account uses that email. Delete the unused one in User Management first.", 409)
            new_uid, new_data = next(iter(found.items()))
            if new_data.get("disabled"):
                return fail("That account is blocked.", 409)
            if new_uid == old_uid:
                return fail("This patient already uses that account.", 409)

            new_ref = accounts.document(new_uid)

            # Never mix two people's histories
            others = patients.where(filter=FieldFilter("account_uid", "==", new_uid)).stream()
            if any(p.id != patient_id for p in others):
                return fail("That account already has another patient record. If it is the same person, use Merge.", 409)
            old_ref = accounts.document(old_uid) if old_uid else None
            if old_uid:
                sharing = patients.where(filter=FieldFilter("account_uid", "==", old_uid)).stream()
                if any(p.id != patient_id for p in sharing):
                    return fail("The old account has more than one patient record. Merge or sort those out first.", 409)

            # "login_moving_from" lets an interrupted move be run again
            resuming = bool(old_uid) and new_data.get("login_moving_from") == old_uid
            if not resuming:
                for sub in (self.Appointment_cliets, "Approve", "Done_procedure",
                            self.TREATMENT_PLAN_SUB, "DeletedApprove"):
                    if any(True for _ in new_ref.collection(sub).limit(1).stream()):
                        return fail("That account already has appointments or records, so nothing was moved.", 409)

            first = str(patient.get("first_name") or "").strip()
            middle = str(patient.get("middle_name") or "").strip()
            last = str(patient.get("last_name") or "").strip()

            if not confirmed:
                return jsonify({
                    "success": True,
                    "preview": True,
                    "patient": " ".join(p for p in (first, middle, last) if p),
                    "account": (new_data.get("name")
                                or f"{new_data.get('firstname', '')} {new_data.get('lastname', '')}".strip()
                                or "(no name)"),
                    "email": new_data.get("email", ""),
                })

            update = {}
            if old_uid:
                new_ref.update({"login_moving_from": old_uid})
                self._move_account_records(old_ref, new_ref)
                self._merge_identity_fill(old_ref, new_ref, update)

            approved = [d.to_dict() or {} for d in new_ref.collection("Approve").stream()]
            done = any(True for _ in new_ref.collection("Done_procedure").limit(1).stream())
            old_snap = old_ref.get() if old_uid else None
            old_data = (old_snap.to_dict() or {}) if old_snap and old_snap.exists else {}

            update.update({
                "has_history": bool(approved) or done,
                "last_approved_at": max(
                    [str(a.get("accepted_at") or "") for a in approved]
                    + [str(old_data.get("last_approved_at") or "")]),
            })
            # My Patients shows the account's name, so keep the clinic's spelling
            if first and last:
                update.update({"firstname": first, "middlename": middle,
                               "lastname": last, "name": f"{first} {last}"})
            if patient.get("birthday"):
                update["birthday"] = patient["birthday"]
            new_ref.update(update)
            patient_ref.update({"account_uid": new_uid})

            if old_uid:
                # A braces proposal still waiting for an answer follows the patient
                proposals = self.db.collection(self.BRACES_PROPOSALS)
                proposal = proposals.document(old_uid).get()
                if proposal.exists and (proposal.to_dict() or {}).get("status") == "awaiting":
                    proposals.document(new_uid).set({**proposal.to_dict(), "uid": new_uid})
                    proposals.document(old_uid).delete()

                if old_snap.exists:
                    if old_uid.startswith("walkin_") or old_data.get("login_removed"):
                        old_ref.delete()
                    else:
                        # The old login stays, but holds no patient data
                        old_ref.update({
                            "has_history": False,
                            "last_approved_at": "",
                            "medical_history": firestore.DELETE_FIELD,
                            "profile_extra": firestore.DELETE_FIELD,
                            "profile_override": firestore.DELETE_FIELD,
                        })
            new_ref.update({"login_moving_from": firestore.DELETE_FIELD})

            self._invalidate_financial_cache()
            self._invalidate_accounts_cache()
            self._invalidate_patients_cache()
            return jsonify({"success": True, "message": "Records moved to the new account."})

        except Exception as e:
            print("CHANGE LOGIN ERROR:", e)
            return fail("The change did not finish. Run it again with the same patient and email.", 500)