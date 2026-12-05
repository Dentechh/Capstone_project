"""
Patients Data: download ONE patient's full record as a Word (.docx) file.

Used by the "Patients Data" sidebar page. The document holds, in order:
  1. Patient information  (name, age, birthday, sex, civil status, contact, address ...)
  2. Latest appointment   (service, date, dentist)
  3. Medical history      (the health-questionnaire answers)
  4. Treatment history    (every procedure: date, dentist, status, value, paid, balance)

The .docx is built by hand (zipfile + WordprocessingML), so NO extra Python
package is needed -- nothing to add to requirements.txt.

Hook-up (3 one-line changes in main.py):
  from patient_docx import PatientDocxMixin                      # with the other imports
  class DentalClinicApp(..., PatientDocxMixin):                  # add to the bases
  self._register_patient_docx_routes()                           # with the other _register_* calls
"""
import io
import re
import zipfile
from datetime import datetime
from xml.sax.saxutils import escape

from flask import Response, jsonify, request

# ---------------------------------------------------------------------------
# Medical-history wording.
# The questions are stored under the keys q1..q9. The exact question text lives
# in your check-info-modal.js; paste that wording over the "Question N" labels
# below so the Word file reads exactly like the Check Info window.
# ---------------------------------------------------------------------------
MEDICAL_QUESTIONS = [
    ("q1", None, "Medical history question 1"),
    ("q2", "q2_spec", "Medical history question 2"),
    ("q3", "q3_spec", "Medical history question 3"),
    ("q4", "q4_spec", "Medical history question 4"),
    ("q5", "q5_spec", "Medical history question 5"),
    ("q6", None, "Medical history question 6"),
    ("q7", "q7_spec", "Medical history question 7"),
    ("q9", "q9_spec", "Medical history question 9"),
    ("w_preg", None, "Women only: pregnant"),
    ("w_nurse", None, "Women only: nursing"),
    ("w_pill", None, "Women only: taking birth control pills"),
]

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


# ---------------------------------------------------------------------------
# Tiny WordprocessingML helpers
# ---------------------------------------------------------------------------
def _t(text):
    return escape(_CONTROL_CHARS.sub("", str(text if text is not None else "")))


def _run(text, bold=False, size=None, color=None, italic=False):
    props = ""
    if bold:
        props += "<w:b/>"
    if italic:
        props += "<w:i/>"
    if color:
        props += '<w:color w:val="%s"/>' % color
    if size:
        props += '<w:sz w:val="%d"/><w:szCs w:val="%d"/>' % (size, size)
    return '<w:r><w:rPr>%s</w:rPr><w:t xml:space="preserve">%s</w:t></w:r>' % (props, _t(text))


def _para(runs, after=120, before=0, align=None, keep_next=False):
    props = '<w:spacing w:before="%d" w:after="%d"/>' % (before, after)
    if keep_next:
        props = "<w:keepNext/>" + props
    if align:
        props += '<w:jc w:val="%s"/>' % align
    return "<w:p><w:pPr>%s</w:pPr>%s</w:p>" % (props, runs)


def _heading(text):
    return _para(_run(text, bold=True, size=28, color="1D4ED8"), before=240, after=100, keep_next=True)


def _cell(text, width, bold=False, fill=None, color=None):
    shade = '<w:shd w:val="clear" w:color="auto" w:fill="%s"/>' % fill if fill else ""
    return (
        '<w:tc><w:tcPr><w:tcW w:w="%d" w:type="dxa"/>%s</w:tcPr>%s</w:tc>'
        % (width, shade, _para(_run(text, bold=bold, size=20, color=color), after=40, before=40))
    )


def _table(header, rows, widths, first_col_bold=False):
    border = "".join(
        '<w:%s w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>' % side
        for side in ("top", "left", "bottom", "right", "insideH", "insideV")
    )
    out = [
        '<w:tbl><w:tblPr><w:tblW w:w="%d" w:type="dxa"/><w:tblBorders>%s</w:tblBorders>'
        '<w:tblLayout w:type="fixed"/></w:tblPr>' % (sum(widths), border),
        "<w:tblGrid>%s</w:tblGrid>" % "".join('<w:gridCol w:w="%d"/>' % w for w in widths),
    ]
    if header:
        out.append(
            '<w:tr><w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>%s</w:tr>'
            % "".join(_cell(h, w, bold=True, fill="1D4ED8", color="FFFFFF") for h, w in zip(header, widths))
        )
    for row in rows:
        cells = []
        for i, (val, w) in enumerate(zip(row, widths)):
            if first_col_bold and i == 0:
                cells.append(_cell(val, w, bold=True, fill="EFF6FF"))
            else:
                cells.append(_cell(val, w))
        out.append("<w:tr><w:trPr><w:cantSplit/></w:trPr>%s</w:tr>" % "".join(cells))
    out.append("</w:tbl>")
    return "".join(out)


def _money(value):
    try:
        return "\u20b1{:,.2f}".format(float(value or 0))
    except (TypeError, ValueError):
        return str(value or "")


def _yes_no(value):
    v = str(value or "").strip()
    if v.upper() in ("Y", "YES"):
        return "Yes"
    if v.upper() in ("N", "NO"):
        return "No"
    return v or "-"


def build_patient_docx(rec):
    """rec -> bytes of a .docx file. `rec` is the dict from _build_patient_record()."""
    W_LABEL, W_VALUE = 4200, 11198          # landscape A4 with 0.5" margins = 15398 usable
    body = []

    body.append(_para(_run("Patient Record", bold=True, size=44, color="0F172A"), after=40))
    body.append(_para(_run(rec["name"] or "Unnamed patient", bold=True, size=32, color="1D4ED8"), after=40))
    body.append(_para(
        _run("Capizonda Dental Clinic  |  Generated %s" % rec["generated"], size=18, color="64748B"),
        after=200,
    ))

    # 1. Patient information
    body.append(_heading("Patient Information"))
    info = [
        ("Full name", rec["name"]),
        ("Patient ID", rec["patient_id"]),
        ("Age", rec["age"]),
        ("Birthday", rec["birthday"]),
        ("Sex", rec["sex"]),
        ("Civil status", rec["civil_status"]),
        ("Mobile number", rec["contact"]),
        ("Email", rec["email"]),
        ("Address", rec["address"]),
        ("Nationality", rec["nationality"]),
        ("Religion", rec["religion"]),
        ("Occupation", rec["occupation"]),
    ]
    body.append(_table(None, [(k, v if str(v or "").strip() else "-") for k, v in info],
                       [W_LABEL, W_VALUE], first_col_bold=True))

    # 2. Latest appointment
    appt = rec["appointment"]
    if any(appt.values()):
        body.append(_heading("Latest Appointment"))
        body.append(_table(None, [
            ("Service", appt["service"] or "-"),
            ("Appointment date", appt["date"] or "-"),
            ("Consulting dentist", appt["dentist"] or "-"),
        ], [W_LABEL, W_VALUE], first_col_bold=True))

    # 3. Medical history
    body.append(_heading("Medical History"))
    med = rec["medical_history"]
    if med:
        rows = []
        for key, spec_key, label in MEDICAL_QUESTIONS:
            if key not in med or not med.get(key):
                continue
            answer = _yes_no(med.get(key))
            spec = str(med.get(spec_key) or "").strip() if spec_key else ""
            rows.append((label, answer + (" - " + spec if spec else "")))
        body.append(_table(["Question", "Answer"], rows or [("No answers recorded", "-")],
                           [W_VALUE, W_LABEL]))
    else:
        body.append(_para(_run("No medical history has been recorded for this patient.", italic=True, color="64748B")))

    # 4. Treatment history
    body.append(_heading("Treatment History"))
    procs = rec["procedures"]
    if procs:
        widths = [1500, 3200, 900, 2000, 1700, 1300, 1300, 1200, 1200, 1098]
        header = ["Date", "Procedure", "Tooth", "Dentist", "Medicine", "Status",
                  "Value", "Paid", "Balance", "Next visit"]
        rows = [(
            p["date"] or "-", p["procedure"] or "-", p["tooth"] or "-", p["dentist"] or "-",
            p["medicine"] or "-", p["status"] or "-", _money(p["value"]), _money(p["paid"]),
            _money(p["balance"]), p["next_appointment"] or "-",
        ) for p in procs]
        body.append(_table(header, rows, widths))
        body.append(_para(_run("Value, Paid and Balance are shown exactly as stored on each treatment row.",
                               size=16, italic=True, color="64748B"), before=80))
    else:
        body.append(_para(_run("No treatment records yet.", italic=True, color="64748B")))

    body.append(_para(_run(
        "CONFIDENTIAL: this document contains private patient information. Store it securely and do not share it.",
        size=16, italic=True, color="B91C1C"), before=360))

    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        + "".join(body)
        + '<w:sectPr><w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>'
          '<w:pgMar w:top="720" w:right="720" w:bottom="720" w:left="720" w:header="360" w:footer="360" w:gutter="0"/>'
          '</w:sectPr></w:body></w:document>'
    )
    styles = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri" w:eastAsia="Calibri"/>'
        '<w:sz w:val="22"/><w:szCs w:val="22"/><w:lang w:val="en-US"/></w:rPr></w:rPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        '</w:styles>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("word/document.xml", document)
        z.writestr("word/styles.xml", styles)
        z.writestr("word/_rels/document.xml.rels", doc_rels)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# The mixin: data gathering + the route
# ---------------------------------------------------------------------------
class PatientDocxMixin:

    def _register_patient_docx_routes(self):
        self.app.route("/admin/patient_docx", methods=["POST"])(self.admin_patient_docx)

    def _build_patient_record(self, patient_id):
        """Everything the Word file needs for one patient, or None if not found."""
        patient_doc = self.db.collection(self.Doc_Patients).document(patient_id).get()
        if not patient_doc.exists:
            return None
        pdata = patient_doc.to_dict() or {}
        account_uid = pdata.get("account_uid") or ""

        account_data = {}
        if account_uid:
            snap = self.db.collection(self.Customer_Account).document(account_uid).get()
            if snap.exists:
                account_data = snap.to_dict() or {}

        def pick(*keys):
            for src in (account_data, pdata):
                for k in keys:
                    v = str(src.get(k) or "").strip()
                    if v:
                        return v
            return ""

        first = pick("firstname", "FirstName", "first_name")
        middle = pick("middlename", "MiddleName", "middle_name")
        last = pick("lastname", "LastName", "last_name")
        name = (self.format_patient_display_name(first, middle, last)
                or pick("name") or patient_id)

        birthday = str(pdata.get("birthday") or pdata.get("Birthday") or "").strip()
        age, _birth_year = self.compute_age_and_birth_year(birthday)

        if account_uid:
            contact, sex, civil = self._resolve_account_identity(account_uid, account_data, {})
        else:
            contact = pick("contact_number", "ContactNumber")
            sex = pick("sex", "Sex")
            civil = pick("civil_status", "CivilStatus")

        summary = (self._latest_appointment_summary(account_uid) if account_uid else None) or {}
        details = summary.get("patient_details") or (
            self._patient_details_for(account_uid) if account_uid else {}) or {}

        procedures = []
        if account_uid:
            done_docs = (self.db.collection(self.Customer_Account).document(account_uid)
                         .collection("Done_procedure").order_by("updated_at").stream())
            for doc in done_docs:
                for p in (doc.to_dict() or {}).get("procedures", []) or []:
                    procedures.append({
                        "date": str(p.get("date") or ""),
                        "procedure": str(p.get("procedure") or ""),
                        "tooth": str(p.get("tooth") or ""),
                        "dentist": str(p.get("dentist") or ""),
                        "medicine": str(p.get("medicine") or ""),
                        "status": str(p.get("status") or ""),
                        "value": p.get("value", 0),
                        "paid": p.get("paid", 0),
                        "balance": p.get("balance", 0),
                        "next_appointment": str(p.get("next_appointment") or ""),
                    })

        return {
            "patient_id": patient_id,
            "name": name,
            "age": "-" if age is None else age,
            "birthday": birthday,
            "sex": sex,
            "civil_status": civil,
            "contact": contact,
            "email": str(account_data.get("email") or ""),
            "address": details.get("address", ""),
            "nationality": details.get("nationality", ""),
            "religion": details.get("religion", ""),
            "occupation": details.get("occupation", ""),
            "appointment": {
                "service": summary.get("service", ""),
                "date": summary.get("appointment_date", ""),
                "dentist": summary.get("dentist_name", ""),
            },
            "medical_history": summary.get("medical_history") or {},
            "procedures": procedures,
            "generated": datetime.now().strftime("%B %d, %Y %I:%M %p"),
        }

    def admin_patient_docx(self):
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        patient_id = (request.form.get("patient_id") or "").replace("Patient ID:", "").strip()
        if not patient_id:
            return jsonify({"success": False, "message": "Patient ID is required."}), 400

        try:
            record = self._build_patient_record(patient_id)
        except Exception as e:
            print("PATIENT DOCX ERROR:", e)
            return jsonify({"success": False, "message": "Could not build the Word file."}), 500
        if record is None:
            return jsonify({"success": False, "message": "Patient not found."}), 404

        try:
            data = build_patient_docx(record)
        except Exception as e:
            print("PATIENT DOCX BUILD ERROR:", e)
            return jsonify({"success": False, "message": "Could not build the Word file."}), 500

        slug = re.sub(r"[^A-Za-z0-9]+", "_", record["name"]).strip("_") or "Patient"
        return Response(
            data,
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={
                "Content-Disposition": 'attachment; filename="%s_PatientData.docx"' % slug,
                "Cache-Control": "no-store",
            },
        )