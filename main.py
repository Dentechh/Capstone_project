import base64
import hashlib
import hmac
import io
import os
import random
import re
import smtplib
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta, timezone
from email.message import EmailMessage
from dentists import DentistsMixin
from messaging import MessagingMixin
from patient_backup import BackupMixin
from patient_docx import PatientDocxMixin
from reminders import RemindersMixin
from settings import SettingsMixin
from services_list import ServicesMixin
from clinic_info import ClinicInfoMixin
from about_info import AboutInfoMixin
from location_info import LocationInfoMixin
from change_login import ChangeLoginMixin
from inventory import register_inventory
from certificates import register_certificates

import bleach
from functools import wraps
from google.api_core.exceptions import Conflict
import firebase_admin
import requests
from dotenv import load_dotenv
from firebase_admin import auth, credentials
from firebase_admin import firestore as fb_firestore
from flask import (
    Flask,
    abort,
    flash,
    get_flashed_messages,
    jsonify,
    redirect,
    render_template,
    render_template_string,
    request,
    session,
    url_for,
)
from flask_mail import Mail, Message
from flask_wtf.csrf import CSRFError, CSRFProtect
from google.auth.transport import requests as google_requests
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google.oauth2 import id_token
from PIL import Image, ImageOps

import firebase
from cache_store import SimpleCache

# The clinic runs on Philippine time (UTC+8, no daylight saving). Used by the
# Financial Reports chart so "today" / "this month" flip at local midnight
# instead of 8 AM.
PH_TZ = timezone(timedelta(hours=8))

# Doctors Calendar: blocking several days at once.
MAX_BLOCK_RANGE_DAYS = 90
MAX_UNBLOCK_RANGE_DAYS = 366
MAX_PAST_MARK_LOOKBACK_DAYS = 730


def booking_locked(busy):
    """One booking write at a time (across all server workers), so two people
    cannot both take the last place in an hour."""
    def decorate(fn):
        @wraps(fn)
        def wrapper(self, *args, **kwargs):
            ref = self.db.collection("SlotLocks").document("booking")
            for _ in range(40):
                try:
                    ref.create({"at": datetime.now(UTC).timestamp()})
                    break
                except Conflict:
                    held = ref.get().to_dict() or {}
                    if datetime.now(UTC).timestamp() - held.get("at", 0) > 60:
                        ref.delete()       # left behind by a crashed request
                    threading.Event().wait(0.25)
            else:
                return busy(self)
            try:
                return fn(self, *args, **kwargs)
            finally:
                ref.delete()
        return wrapper
    return decorate


def parse_ymd(value):
    """'YYYY-MM-DD' -> date, or None when it is not a real calendar date."""
    try:
        return datetime.strptime(str(value or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def expand_range_days(start, end, skip_weekdays=(), max_days=MAX_BLOCK_RANGE_DAYS):
    """
    Every day from `start` to `end` (both included) as 'YYYY-MM-DD', leaving
    out the weekdays in `skip_weekdays` (Monday=0 ... Sunday=6).
    Raises ValueError for a backwards range or one longer than `max_days`.
    """
    if end < start:
        raise ValueError("The end date is before the start date.")
    span = (end - start).days + 1
    if span > max_days:
        raise ValueError(f"Please choose {max_days} days or fewer at a time.")
    skip = set(skip_weekdays)
    days = []
    for offset in range(span):
        day = start + timedelta(days=offset)
        if day.weekday() in skip:
            continue
        days.append(day.strftime("%Y-%m-%d"))
    return days


def group_blocked_days(entries):
    """
    Collapse per-day BlockedSlots entries into notices a patient can read.

    `entries` are dicts with date, full_day, blocked_times, patient_message
    and (optionally) range_id. Days saved together as one range share a
    range_id and become one notice even when some days were skipped (such as
    Sundays); other days are merged only when they are consecutive and carry
    the same message. Only the patient message is used, never the internal
    reason.
    """
    groups = []
    by_range = {}
    open_groups = {}

    for e in sorted(entries, key=lambda x: x["date"]):
        closed = bool(e.get("full_day"))
        times = [] if closed else sorted(e.get("blocked_times") or [])
        if not closed and not times:
            continue
        kind = "closed" if closed else "partial"
        message = (e.get("patient_message") or "").strip()
        rid = e.get("range_id") or ""
        day = e["date"]

        if rid and closed:
            g = by_range.get(rid)
            if g:
                g["end"] = day
                g["days"] += 1
                continue
            g = {"start": day, "end": day, "type": kind, "message": message,
                 "times": [], "days": 1, "_key": "r:" + rid}
            by_range[rid] = g
            groups.append(g)
            continue

        key = (kind, message, tuple(times))
        g = open_groups.get(key)
        prev_day = (parse_ymd(g["end"]) + timedelta(days=1)).strftime("%Y-%m-%d") if g else None
        if g and prev_day == day:
            g["end"] = day
            g["days"] += 1
            continue
        g = {"start": day, "end": day, "type": kind, "message": message,
             "times": times, "days": 1, "_key": "d:" + day}
        open_groups[key] = g
        groups.append(g)

    for g in groups:
        raw = f"{g.pop('_key')}|{g['start']}|{g['end']}|{g['type']}|{g['message']}|{','.join(g['times'])}"
        g["id"] = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    return sorted(groups, key=lambda x: (x["start"], x["end"]))

sys.stdout.reconfigure(encoding="utf-8")
load_dotenv()

# Admin-scoped flash text must never surface on a patient page. The dashboard
# greeting now travels through admin_welcome_toast instead of the flash queue,
# so anything carrying the "Dr. " honorific is admin-only. This also clears the
# greeting already queued in sessions created before that change.
ADMIN_ONLY_FLASH = re.compile(r"\bDr\.\s")



_HTML_COMMENT = re.compile(r'<!--(?!\[if).*?-->', re.S)
_BLOCK_COMMENT = re.compile(r'/\*.*?\*/', re.S)
_LINE_COMMENT = re.compile(r'^[ \t]*//.*(?:\r?\n|$)', re.M)
_SCRIPT_TAG = re.compile(r'(<script\b[^>]*>)(.*?)(</script>)', re.S | re.I)
_STYLE_TAG = re.compile(r'(<style\b[^>]*>)(.*?)(</style>)', re.S | re.I)

def strip_comments(html):
    html = _HTML_COMMENT.sub('', html)
    html = _SCRIPT_TAG.sub(
        lambda m: m.group(1) + _LINE_COMMENT.sub('', _BLOCK_COMMENT.sub('', m.group(2))) + m.group(3), html)
    html = _STYLE_TAG.sub(
        lambda m: m.group(1) + _BLOCK_COMMENT.sub('', m.group(2)) + m.group(3), html)
    return html

class BaseFlaskApp:
    """Base class demonstrating Inheritance"""
    def __init__(self):
        self._app = None
        self._db = None
        self._mail = None

    @property
    def app(self):
        return self._app

    @property
    def db(self):
        return self._db

    @property
    def mail(self):
        return self._mail

    def render_page(self, template, **kwargs):
        return self._app.render_template(template, **kwargs)


class DentalClinicApp(BaseFlaskApp, MessagingMixin, BackupMixin, PatientDocxMixin, RemindersMixin, SettingsMixin, DentistsMixin, ServicesMixin, ClinicInfoMixin, AboutInfoMixin, LocationInfoMixin, ChangeLoginMixin):
    """
    4 Pillars of OOP:
    1. Encapsulation - State and behavior in one class
    2. Abstraction - Setup hidden in _setup_* methods
    3. Inheritance - Inherits from BaseFlaskApp
    4. Polymorphism - Overridable methods
    """
    
    def __init__(self):
        super().__init__()
        self._setup_app()
        self._setup_config()
        self._setup_mail()
        self._setup_firebase()
        self._setup_constants()
        self._setup_paymongo()
        self._setup_session()
        self._setup_error_handlers()
        self._setup_csrf()
        self._setup_security_headers()
        self._setup_activity_log()
        self._setup_removed_login_guard()
        self._setup_snapshot_invalidation()
        self._register_routes()
        self.csrf.exempt(self.paymongo_webhook)
        self.PATIENTS_PAGE_SIZE = 25
        print("🦷 Capizonda Dental Clinic Initialized")

    def _setup_app(self):
        self._app = Flask(__name__)
        import read_meter; read_meter.install(self._app)

        def patient_flashed_messages():
            messages = get_flashed_messages(with_categories=True)
            return [
                m for m in messages
                if m[0] != "admin" and not ADMIN_ONLY_FLASH.search(m[1])
            ]

        self._app.jinja_env.globals["patient_flashed_messages"] = patient_flashed_messages

        # Server-rendered cards show a stored DentistName. Older rows hold the
        # short "Dr. Capizonda", so they are rendered through the same
        # display helper the API uses, otherwise the same dentist appears under
        # two spellings in one page. Registered as a global (not a filter) to
        # match the existing pattern above.
        self._app.jinja_env.globals["dentist_display"] = self.display_dentist_name

        # Same deal for the appointment date on the Accepted Patients cards.
        self._app.jinja_env.globals["appt_datetime_display"] = self.display_appt_datetime
        self._app.jinja_env.globals["appt_datetime_short"] = self.display_appt_datetime_short

    def _setup_config(self):
        self.app.config["MAIL_SERVER"] = "smtp.gmail.com"
        self.app.config["MAIL_PORT"] = 587
        self.app.config["MAIL_USE_TLS"] = True
        self.app.config["MAIL_USERNAME"] = os.getenv("MAIL_USERNAME")
        self.app.config["MAIL_PASSWORD"] = os.getenv("MAIL_PASSWORD")
        self.app.config["MAIL_DEFAULT_SENDER"] = os.getenv("MAIL_USERNAME")
        self.app.config["MAIL_TIMEOUT"] = 10
        secret = os.environ.get("SECRET_KEY")
        if not secret or secret.startswith("<") or len(secret) < 32:
            raise RuntimeError("SECRET_KEY is missing or is a placeholder")
        self.app.secret_key = secret
        self.app.permanent_session_lifetime = timedelta(hours=1)  # idle timeout: resets on every request
        self.app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024
        self.app.config["SESSION_COOKIE_HTTPONLY"] = True
        self.app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
        self.app.config["SESSION_COOKIE_SECURE"] = os.getenv("FLASK_ENV") == "production"
        

    def _setup_mail(self):
        self._mail = Mail(self.app)
        print("MAIL USER:", self.app.config["MAIL_USERNAME"])
        print("MAIL PASS:", "Loaded" if self.app.config["MAIL_PASSWORD"] else "Missing")

    def _setup_firebase(self):
        basedir = os.path.abspath(os.path.dirname(__file__))
        key_path = os.path.join(basedir, os.getenv("FIREBASE_KEY_PATH", "dentech_key.json"))
        if not firebase_admin._apps:
            try:
                if not os.path.exists(key_path):
                    raise FileNotFoundError(f"Firebase key not found at: {key_path}")
                cred = credentials.Certificate(key_path)
                firebase_admin.initialize_app(cred, {"projectId": os.getenv("FIREBASE_PROJECT_ID")})
                self._db = fb_firestore.client()
                print("✅ Firebase initialized successfully")
            except Exception as e:
                print("❌ Firebase initialization failed:", e)
                self._db = None
        else:
            self._db = fb_firestore.client()
            print("♻️ Firebase already initialized")

        # DEV ONLY: point Firestore at the local emulator (zero billed reads).
        # Start it with:  firebase emulators:start --only firestore
        # then run the app with:  USE_FIRESTORE_EMULATOR=1 python main.py
        # (PowerShell:  $env:USE_FIRESTORE_EMULATOR="1"; python main.py)
        if os.getenv("USE_FIRESTORE_EMULATOR") == "1":
            os.environ.setdefault("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8080")
            from google.auth.credentials import AnonymousCredentials
            from google.cloud import firestore as gc_firestore
            self._db = gc_firestore.Client(
                project=os.getenv("FIREBASE_PROJECT_ID"), credentials=AnonymousCredentials()
            )
            print(f"🧪 Firestore EMULATOR at {os.environ['FIRESTORE_EMULATOR_HOST']} (no real reads)")

    def _setup_constants(self):
        self.Customer_Account = "Customer_Account"
        self.Appointment_cliets = "appointments"
        self.Doc_Patients = "Patients"
        self.Blocked_Slots = "BlockedSlots"
        self.CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
        self.firebase_api_key = os.getenv("FIREBASE_API_KEY", "")
        if not self.firebase_api_key:
            print("⚠️  FIREBASE_API_KEY is missing; set the FIREBASE_* values in .env")
        
        if not self.CLIENT_ID:
            
            print("⚠️  GOOGLE_CLIENT_ID is missing; Google login will be disabled until it's set in .env")
        self.SERVICES_DATA = {
            "cleaning": {"title": "Oral Prophylaxis (Cleaning)", "short_desc": "Keep your gums healthy and your smile bright.", "full_desc": "Oral prophylaxis is a thorough dental cleaning procedure performed by our professionals. It involves the removal of dental plaque and tartar to prevent cavities, gingivitis, and gum disease.", "benefits": ["Prevents tooth decay and gum disease", "Removes stubborn stains for a whiter smile", "Eliminates bad breath", "Early detection of dental issues"], "image": "cleaning.jpg"},
            "root-canal": {"title": "Root Canal Treatment", "short_desc": "Save your natural tooth and relieve severe pain.", "full_desc": "A root canal is a treatment to repair and save a badly damaged or infected tooth instead of removing it. The procedure involves removing the damaged area of the tooth (the pulp) and cleaning and disinfecting it.", "benefits": ["Stops the spread of infection", "Relieves severe toothache", "Preserves your natural tooth structure", "Highly successful and long-lasting"], "image": "root-canal.jpg"},
            "consultation": {"title": "Dental Consultation", "short_desc": "Start your journey to a healthier smile with a professional check-up.", "full_desc": "A comprehensive dental examination where our dentists assess your overall oral health. This includes checking for cavities, gum disease, and oral cancer, followed by a personalized treatment plan.", "benefits": ["Comprehensive oral health assessment", "Personalized treatment planning", "Professional advice on oral hygiene", "Early detection of potential dental problems"], "image": "consultation.jpg"},
            "pasta": {"title": "Tooth Restoration (Pasta)", "short_desc": "Restore the strength and beauty of your teeth.", "full_desc": "Commonly known as 'Pasta,' this procedure uses tooth-colored composite resins to fill cavities or repair chipped teeth, restoring their natural function and appearance.", "benefits": ["Matches your natural tooth color", "Prevents further tooth decay", "Restores tooth strength and function", "Quick and minimally invasive procedure"], "image": "pasta.jpg"},
            "extraction": {"title": "Tooth Extraction", "short_desc": "Safe and gentle removal of problematic teeth.", "full_desc": "When a tooth is too damaged to be saved by a filling or crown, a professional extraction is performed. We ensure the process is as comfortable and pain-free as possible.", "benefits": ["Eliminates severe dental pain", "Prevents the spread of infection to other teeth", "Prepares for orthodontic or denture treatment", "Fast relief from overcrowded teeth"], "image": "extraction.jpg"},
            "dentures": {"title": "Dentures", "short_desc": "Regain your smile and confidence with custom-fit dentures.", "full_desc": "Custom-made removable replacements for missing teeth and surrounding tissues. We offer both full and partial dentures designed to look natural and fit comfortably.", "benefits": ["Restores ability to chew and speak clearly", "Supports facial muscles for a younger look", "Customized for a natural appearance", "Cost-effective solution for missing teeth"], "image": "dentures.jpg"},
            "crowns-bridges": {"title": "Crowns and Bridges", "short_desc": "Permanent solutions for broken or missing teeth.", "full_desc": "Dental crowns cover a damaged tooth to restore its shape, while bridges fill the gap created by one or more missing teeth, anchored by healthy teeth on either side.", "benefits": ["Long-lasting and durable restoration", "Restores the natural shape and size of teeth", "Prevents remaining teeth from shifting", "Enhances overall smile aesthetics"], "image": "crowns-bridges.jpg"},
            "whitening": {"title": "Teeth Whitening", "short_desc": "Brighten your smile by several shades in one visit.", "full_desc": "A professional cosmetic procedure that uses high-quality whitening agents to remove deep-seated stains caused by coffee, tea, or aging, giving you a radiant smile.", "benefits": ["Immediate and noticeable results", "Safe and professionally supervised", "Boosts self-confidence", "Removes tough stains that toothpaste can't"], "image": "whitening.jpg"},
            "fluoride": {"title": "Fluoride Treatment", "short_desc": "Strengthen your tooth enamel against decay.", "full_desc": "A quick preventive treatment where a high concentration of fluoride is applied to the teeth. This mineral helps rebuild weakened tooth enamel and reverses early signs of cavities.", "benefits": ["Significantly reduces risk of cavities", "Strengthens tooth enamel", "Especially effective for children's developing teeth", "Protects teeth from acid and bacteria"], "image": "fluoride.jpg"},
            "sealant": {"title": "Pit and Fissure Sealant", "short_desc": "An invisible shield for your molars.", "full_desc": "A thin, protective coating applied to the chewing surfaces of the back teeth (molars). It seals the deep grooves where food and bacteria often get trapped.", "benefits": ["Highly effective at preventing molar cavities", "Painless and non-invasive application", "Long-lasting protection for many years", "Ideal for children and teenagers"], "image": "sealant.jpg"},
            "wisdom-tooth": {"title": "Wisdom Teeth Removal", "short_desc": "Prevent pain and crowding caused by impacted wisdom teeth.", "full_desc": "A surgical procedure to remove one or more wisdom teeth—the four permanent adult teeth located at the back corners of your mouth—that don't have enough room to grow.", "benefits": ["Prevents overcrowding and shifting of teeth", "Relieves jaw pain and gum swelling", "Reduces risk of infection and cysts", "Protects adjacent healthy molars"], "image": "wisdom-tooth.jpg"},
            "xray": {"title": "Periapical X-ray", "short_desc": "Detailed imaging to see what's happening beneath the surface.", "full_desc": "A focused X-ray that shows the entire tooth, from the crown to the end of the root where it anchors into the jaw. Essential for detecting abscesses and deep-seated issues.", "benefits": ["Accurate diagnosis of root-level problems", "Detects infections and cysts early", "Shows the exact position of impacted teeth", "Critical for successful root canal planning"], "image": "xray.jpg"},
            "orthodontic-braces": {"title": "Orthodontic Braces", "short_desc": "Straighten your teeth and correct your bite.", "full_desc": "Orthodontic braces are fixed devices used to align and straighten teeth and correct bite problems such as overbite, underbite, and crowding. Brackets are bonded to the teeth and connected by a wire that is adjusted over time to gently move teeth into their proper position.", "benefits": ["Corrects crooked and misaligned teeth", "Improves bite and jaw alignment", "Makes teeth easier to clean, lowering cavity risk", "Boosts confidence with a straighter smile"], "image": "orthodontic-braces.jpg"}
        }
        if not self.CLIENT_ID:
            print("⚠️  GOOGLE_CLIENT_ID is missing; Google login will be disabled until it's set in .env")
            
        self.ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}
        # Optional role lists (same format as ADMIN_EMAILS). Anyone listed here can
        # sign in to the admin panel; the role only changes how they are labelled
        # in the Activity Log. If an email is in several lists: developer wins,
        # then dentist, then admin.
        self.DEVELOPER_EMAILS = {e.strip().lower() for e in os.getenv("DEVELOPER_EMAILS", "").split(",") if e.strip()}
        self.DENTIST_EMAILS = {e.strip().lower() for e in os.getenv("DENTIST_EMAILS", "").split(",") if e.strip()}
        print(
            f"Staff sign-in emails loaded: admin={len(self.ADMIN_EMAILS)}, "
            f"developer={len(self.DEVELOPER_EMAILS)}, dentist={len(self.DENTIST_EMAILS)}"
        )

        # In-memory cache to cut Firestore reads on hot admin endpoints.
        # See cache_store.py for how it works and its single-process caveat.
        self.cache = SimpleCache()
        print(
            f"READ SETTINGS: USE_AGGREGATES={os.getenv('USE_AGGREGATES')!r} "
            f"WEB_CONCURRENCY={os.getenv('WEB_CONCURRENCY')!r} READ_METER={os.getenv('READ_METER')!r}"
        )
        self.CACHE_TTL_SECONDS = 1800  # 30 min safety-net expiry

        # One lock per cache so only one request refills it at a time
        self._done_procedures_lock = threading.Lock()
        # account uid -> identity fields already saved back to the account by
        # _heal_account_identity(), so a list render never repeats that write.
        self._identity_healed = {}
        self._accounts_lock = threading.Lock()
        self._patients_lock = threading.Lock()
        # Shared snapshots of the Approve / appointments collection groups
        # (see _get_approve_snapshot_cached). Kept short so a write made by
        # another process can never leave the numbers stale for long.
        self._snapshot_lock = threading.Lock()
        # Writes clear the snapshots, so with ONE worker the expiry is only a
        # safety net. With several workers keep it short (their caches differ).
        one_worker = os.getenv("WEB_CONCURRENCY", "1") == "1"
        self.SNAPSHOT_TTL_SECONDS = int(os.getenv(
            "SNAPSHOT_TTL_SECONDS", "1800" if one_worker else "600"))

    # ============================================================
    # CACHE HELPERS
    # ============================================================
    def _get_done_procedures_cached(self):
        """
        All Done_procedure documents across every account, used by both
        the financial and procedure charts. This used to be a fresh
        collection_group scan on every single chart request (including
        every time the admin switched the period dropdown) -- now it's
        one scan per cache window, invalidated instantly whenever a
        treatment record is created or edited.
        """
        cached = self.cache.get("done_procedures_all")
        if cached is not None:
            return cached
        with self._done_procedures_lock:
            cached = self.cache.get("done_procedures_all")
            if cached is not None:
                return cached
            docs = []
            # Only these fields are ever used from the cached scan (checked
            # against every consumer). Leaving out "chart" and "chart_image"
            # keeps the big dental-chart images out of memory. This does NOT
            # reduce billed reads (Firestore bills per document).
            done_query = self.db.collection_group("Done_procedure").select(
                ["procedures", "uid", "Patient_unq_id"]
            )
            for doc in done_query.stream():
                d = doc.to_dict() or {}
                # Which account this record lives under; used to look up the
                # patient's name when the record itself has no usable uid.
                try:
                    d["_account_uid"] = doc.reference.parent.parent.id
                except Exception:
                    d["_account_uid"] = ""
                docs.append(d)
            self.cache.set("done_procedures_all", docs, ttl_seconds=self.CACHE_TTL_SECONDS)
            return docs

    def _invalidate_financial_cache(self):
        self.cache.invalidate("done_procedures_all")

    def _get_manageable_accounts_cached(self):
        """
        Raw (uid, data) pairs for every real (non-walk-in) Customer_Account.
        Powers the User Management list. This collection was being fully
        re-scanned on every admin dashboard load AND every "load more"
        click, since sorting/pagination happened in Python.
        """
        cached = self.cache.get("manageable_accounts_all")
        if cached is not None:
            return cached
        with self._accounts_lock:
            cached = self.cache.get("manageable_accounts_all")
            if cached is not None:
                return cached
            query = self.db.collection(self.Customer_Account).where(filter=FieldFilter("provider", "in", ["google", "password"]))
            docs = [(doc.id, doc.to_dict()) for doc in query.stream()]
            self.cache.set("manageable_accounts_all", docs, ttl_seconds=self.CACHE_TTL_SECONDS)
            return docs

    def _invalidate_accounts_cache(self):
        self.cache.invalidate("manageable_accounts_all")
        self.cache.invalidate("history_accounts_all")
        self.cache.invalidate("removed_login_uids")
        self.cache.invalidate("unpaid_account_names")
        self._invalidate_appointment_snapshots()

    def _get_history_accounts_cached(self):
        """
        Raw (uid, data) pairs for EVERY account that has patient history,
        walk-in accounts included. This is the same set "My Patients" lists.
        _get_manageable_accounts_cached() only returns google/password logins,
        so using it for patient counts silently dropped every walk-in patient.
        Cached for 10 minutes; it is cleared after every write request (see
        _setup_snapshot_invalidation), so approving a patient refreshes it.
        """
        cached = self.cache.get("history_accounts_all")
        if cached is not None:
            return cached
        query = self.db.collection(self.Customer_Account).where(
            filter=FieldFilter("has_history", "==", True)
        )
        docs = [(doc.id, doc.to_dict() or {}) for doc in query.stream()]
        self.cache.set("history_accounts_all", docs, ttl_seconds=1800)
        return docs

    def _get_patients_cached(self):
        """
        Raw (patient_id, data) pairs for every Patients doc. Powers the
        admin search box, which used to stream the ENTIRE collection on
        every keystroke (2+ chars), and also powers the account_uid ->
        patient_id lookup map below, which replaces a per-row Firestore
        query in the dashboard list pages.
        """
        cached = self.cache.get("patients_all")
        if cached is not None:
            return cached
        with self._patients_lock:
            cached = self.cache.get("patients_all")
            if cached is not None:
                return cached
            docs = [(doc.id, doc.to_dict()) for doc in self.db.collection(self.Doc_Patients).stream()]
            self.cache.set("patients_all", docs, ttl_seconds=self.CACHE_TTL_SECONDS)
            return docs

    def _invalidate_patients_cache(self):
        self.cache.invalidate("patients_all")

    # ---- Approve / appointments snapshots ---------------------------------
    # The dashboard, the dashboard period stats and Clinic Overview each used
    # to stream the WHOLE Approve and appointments collection groups on every
    # call (every period click, every refresh). Firestore bills one read per
    # document, so that cost grows with every appointment ever saved. These
    # two helpers read each group once per cache window and share the result.
    # Rows are (doc_id, owner_account_uid, data); callers must not modify data.
    APPROVE_SNAPSHOT_FIELDS = [
        "appointment_date", "accepted_at", "Service", "DentistName",
        "FirstName", "MiddleName", "LastName",
    ]
    APPOINTMENT_SNAPSHOT_FIELDS = [
        "appointment_date", "created_at", "UrgencyLevel", "DentistName",
    ]

    def _read_group_snapshot(self, group, fields):
        rows = []
        for doc in self.db.collection_group(group).select(fields).stream():
            try:
                owner = doc.reference.parent.parent.id
            except Exception:
                owner = ""
            rows.append((doc.id, owner, doc.to_dict() or {}))
        return rows

    def _get_approve_snapshot_cached(self):
        cached = self.cache.get("approve_snapshot")
        if cached is not None:
            return cached
        with self._snapshot_lock:
            cached = self.cache.get("approve_snapshot")
            if cached is not None:
                return cached
            rows = self._read_group_snapshot("Approve", self.APPROVE_SNAPSHOT_FIELDS)
            self.cache.set("approve_snapshot", rows, ttl_seconds=self.SNAPSHOT_TTL_SECONDS)
            return rows

    def _get_appointments_snapshot_cached(self):
        cached = self.cache.get("appointments_snapshot")
        if cached is not None:
            return cached
        with self._snapshot_lock:
            cached = self.cache.get("appointments_snapshot")
            if cached is not None:
                return cached
            rows = self._read_group_snapshot(self.Appointment_cliets, self.APPOINTMENT_SNAPSHOT_FIELDS)
            self.cache.set("appointments_snapshot", rows, ttl_seconds=self.SNAPSHOT_TTL_SECONDS)
            return rows

    def _invalidate_appointment_snapshots(self):
        self.cache.invalidate_many(
            ["approve_snapshot", "appointments_snapshot", "history_accounts_all",
             "clinic_overview_payload", "reminders_badge", "recent_approve",
             "reminders_list"]
        )

    def _setup_snapshot_invalidation(self):
        """Drop the Approve / appointments / history snapshots after any
        request that may have written data.

        Appointments and accepted bookings are written from dozens of routes,
        so instead of patching each one we clear the snapshots after every
        POST/PUT/PATCH/DELETE (and the /cron jobs, which are GET but write).
        Plain page loads, polling and read-only POSTs (search, duplicate
        check, avatar lookup) never clear them."""
        # Background pings and read-only POSTs that never touch appointments.
        # Counting them would keep the snapshots permanently empty and defeat
        # the cache.
        quiet_paths = {
            "/api/heartbeat", "/api/offline", "/admin/keepalive", "/admin_login",
            "/mark_schedule_notifications_read",
            "/search_patients", "/admin/check_duplicate_patient",
            "/admin/patient_avatar",
            # Writes that never touch Approve / appointments. Clearing the
            # snapshots for these (every patient login!) forced full rescans.
            "/login", "/google-auth", "/sign-up", "/upload_profile_pic", "/remove_profile_pic",
            "/archive_clinic_notice", "/unarchive_clinic_notice",
            "/archive_schedule_notification", "/unarchive_schedule_notification",
            "/delete_schedule_notification", "/admin/payment_settings",
            "/admin/braces_proposals/seen",
            # Only reads data, so the snapshots stay valid.
            "/cron/backup",
        }
        quiet_prefixes = ("/messages/", "/admin/messages/", "/admin/inventory/",
                          "/admin/certificates/")

        @self.app.after_request
        def clear_snapshots_after_writes(response):
            try:
                path = request.path
                if path in quiet_paths or path.startswith(quiet_prefixes):
                    return response
                # A rejected request (bad input, not signed in, rate limited)
                # saved nothing, so there is nothing to refresh.
                if 400 <= response.status_code < 500:
                    return response
                if request.endpoint != "static" and (
                    request.method in ("POST", "PUT", "PATCH", "DELETE")
                    or path.startswith("/cron/")
                ):
                    self._invalidate_appointment_snapshots()
            except Exception as e:
                print("SNAPSHOT INVALIDATION skipped:", e)
            return response

    def _get_account_to_patient_map(self):
        """account_uid -> patient_id, built from the cached patients list
        instead of firing one Firestore query per row in a table."""
        mapping = {}
        for patient_id, data in self._get_patients_cached():
            account_uid = data.get("account_uid") or ""
            if account_uid and account_uid not in mapping:
                mapping[account_uid] = patient_id
        return mapping

    def _get_account_contact_and_sex(self, account_uid, cache=None):
        """
        Fallback lookup for the two identity fields that are NOT guaranteed
        to exist on Customer_Account/{uid}:

        contact_number - only written by password sign-up, the patient
                        profile update, and the admin EDIT save. The
                        Google sign-in path (which never sees a phone
                        number) and the admin walk-in account creator
                        never write it, so those accounts rendered a
                        blank "Mobile Number" forever.
        last_sex       - only written when an appointment actually
                        answered the Sex question, so any booking that
                        left it blank leaves the account with no sex.

        Both values ARE recorded on every appointment/Approve document, so
        fall back to the most recent one instead of rendering an empty cell.
        Stops at the first document that actually carries a value, so this
        costs at most one small query per row that is missing something.

        `cache` is a per-render dict so a row is never read twice.
        Returns (contact_number, sex, civil_status); any may be "".

        CivilStatus is included here because it is only ever written to the
        appointment/Approve documents, never to Customer_Account, so it rides
        along on the same read the other two already needed.
        """
        if not account_uid:
            return ("", "", "")

        if cache is not None and account_uid in cache:
            return cache[account_uid]

        account_ref = self.db.collection(
            self.Customer_Account
        ).document(account_uid)

        # Approved history first, then anything still pending.
        for collection_name, order_field in (
            ("Approve", "accepted_at"),
            (self.Appointment_cliets, "appointment_date"),
        ):
            docs = None

            # Newest first when the sort field is present and indexed...
            try:
                docs = list(
                    account_ref.collection(collection_name)
                    .order_by(order_field, direction="DESCENDING")
                    .limit(5)
                    .stream()
                )
            except Exception:
                docs = None

            # ...and an unordered scan otherwise. Firestore returns an EMPTY
            # result (rather than raising) when no document carries the sort
            # field, so this has to trigger on "no rows" as well, or a
            # legacy collection with no appointment_date would come back
            # blank.
            if not docs:
                try:
                    docs = list(
                        account_ref.collection(collection_name)
                        .limit(5)
                        .stream()
                    )
                except Exception:
                    docs = None

            for doc in (docs or []):
                data = doc.to_dict() or {}
                contact = str(data.get("ContactNumber") or "").strip()
                sex = str(data.get("Sex") or "").strip()
                civil = str(
                    data.get("CivilStatus") or data.get("civil_status") or ""
                ).strip()
                if contact or sex or civil:
                    result = (contact, sex, civil)
                    if cache is not None:
                        cache[account_uid] = result
                    return result

        result = ("", "", "")
        if cache is not None:
            cache[account_uid] = result
        return result

    def _resolve_google_name_fields(self, existing_data, google_name):
        """
        Name fields to write when a Google account signs in.

        The Google profile name must never overwrite a name the admin set in
        "My Patients": the account keeps whatever firstname/lastname it
        already has, and `name` is re-synced from those parts so every
        screen that reads `name` agrees with the editable ones.

        Only an account with no name parts of its own adopts the Google name,
        and then it is split into the parts so the admin edit form is
        pre-filled instead of blank. A single-word Google name leaves
        lastname empty, which the admin can complete.
        """
        data = existing_data or {}
        google_name = str(google_name or "").strip()

        first = str(data.get("firstname") or "").strip()
        middle = str(data.get("middlename") or "").strip()
        last = str(data.get("lastname") or "").strip()

        if first or last:
            return {
                "firstname": first,
                "middlename": middle,
                "lastname": last,
                "name": f"{first} {last}".strip()
            }

        parts = google_name.split(" ", 1)
        return {
            "firstname": parts[0] if parts else "",
            "lastname": parts[1] if len(parts) > 1 else "",
            # No middlename on a fresh adopt: middle is never inferred, and
            # overwriting an existing value with "" would lose data.
            **({} if "middlename" in data else {}),
            "name": google_name
        }

    def _resolve_account_identity(self, account_uid, account_data, cache=None):
        """
        contact_number / sex / civil_status for a Customer_Account doc,
        preferring the denormalised values already on the account and falling
        back to the patient's own appointment history. See
        _get_account_contact_and_sex() for why the fallback is needed.

        The fallback result (even a blank one) is remembered, so a row with a
        permanently blank field does not re-query Firestore on every render.
        """
        data = account_data or {}

        contact = str(
            data.get("contact_number")
            or data.get("ContactNumber")
            or ""
        ).strip()

        sex = str(
            data.get("last_sex")
            or data.get("sex")
            or ""
        ).strip()

        # Accounts written by the walk-in/appointment flows carry it here;
        # password and Google sign-ups do not.
        civil = str(
            data.get("CivilStatus")
            or data.get("civil_status")
            or ""
        ).strip()

        if not contact or not sex or not civil:
            fb_key = f"identity_fb:{account_uid}"
            fb = self.cache.get(fb_key)
            if fb is None:
                fb = self._get_account_contact_and_sex(account_uid, cache)
                self.cache.set(fb_key, fb, ttl_seconds=self.CACHE_TTL_SECONDS)
                # Save what the fallback found onto the account (only the
                # fields the account itself was missing) so the next render
                # reads it straight from the account.
                self._heal_account_identity(
                    account_uid,
                    account_data,
                    contact="" if contact else fb[0],
                    sex="" if sex else fb[1],
                    civil="" if civil else fb[2],
                )
            fb_contact, fb_sex, fb_civil = fb
            contact = contact or fb_contact
            sex = sex or fb_sex
            civil = civil or fb_civil

        return (contact, sex, civil)

    def _fill_account_identity_if_blank(self, account_ref, contact="", sex="", civil=""):
        """
        Write contact number / sex / civil status onto a Customer_Account
        document, but ONLY into fields that are blank there. A value that is
        already on the account (for example one an admin corrected in My
        Patients) is never overwritten.

        The account is read fresh each time, so a stale cached copy can never
        cause an overwrite. Field names match what _resolve_account_identity()
        already reads: contact_number, last_sex, CivilStatus.

        Never raises. Returns the dict of fields written ({} if nothing needed
        writing) or None if something went wrong.
        """
        try:
            contact = str(contact or "").strip()
            sex = str(sex or "").strip()
            civil = str(civil or "").strip()
            if not (contact or sex or civil):
                return {}

            snap = account_ref.get()
            if not snap.exists:
                return {}
            current = snap.to_dict() or {}

            updates = {}
            if contact and not str(
                current.get("contact_number") or current.get("ContactNumber") or ""
            ).strip():
                updates["contact_number"] = contact
            if sex and not str(
                current.get("last_sex") or current.get("sex") or ""
            ).strip():
                updates["last_sex"] = sex
            if civil and not str(
                current.get("CivilStatus") or current.get("civil_status") or ""
            ).strip():
                updates["CivilStatus"] = civil

            if updates:
                account_ref.update(updates)
                print(f"[WRITES] account {getattr(account_ref, 'id', '?')}: filled blank "
                        f"{', '.join(sorted(updates))}")
            return updates
        except Exception as e:
            print("IDENTITY FILL FAILED:", e)
            return None

    def _heal_account_identity(self, account_uid, account_data, contact="", sex="", civil=""):
        """
        Self-healing step for _resolve_account_identity(): the caller passes
        only the values the appointment-history fallback found for fields the
        account was missing. They are saved once, fill-if-blank, and also
        placed into the in-memory account dict so any cached copy stops
        triggering the fallback. Never raises.
        """
        try:
            if not account_uid:
                return
            done = self._identity_healed.setdefault(account_uid, set())
            want = {}
            if contact and "contact_number" not in done:
                want["contact_number"] = str(contact).strip()
            if sex and "last_sex" not in done:
                want["last_sex"] = str(sex).strip()
            if civil and "CivilStatus" not in done:
                want["CivilStatus"] = str(civil).strip()
            want = {k: v for k, v in want.items() if v}
            if not want:
                return

            account_ref = self.db.collection(self.Customer_Account).document(account_uid)
            written = self._fill_account_identity_if_blank(
                account_ref,
                contact=want.get("contact_number", ""),
                sex=want.get("last_sex", ""),
                civil=want.get("CivilStatus", ""),
            )
            if written is None:
                return  # failed; allow a retry on a later render
            done.update(want.keys())
            if written and isinstance(account_data, dict):
                account_data.update(written)
        except Exception as e:
            print("IDENTITY HEAL FAILED:", e)

    def _merge_identity_fill(self, source_ref, target_ref, account_update):
        """
        Used by both merge functions. Adds contact number / sex / civil status
        from the source account to `account_update` for any field the TARGET
        account has blank. Never overwrites a value the target already has,
        and never overrides a last_sex the merge already computed.

        Never raises: if the reads fail, merge simply proceeds without it.
        """
        try:
            source_snap = source_ref.get()
            target_snap = target_ref.get()
            source_data = (source_snap.to_dict() or {}) if source_snap.exists else {}
            target_data = (target_snap.to_dict() or {}) if target_snap.exists else {}

            def first(d, *keys):
                for k in keys:
                    v = str(d.get(k) or "").strip()
                    if v:
                        return v
                return ""

            if not first(target_data, "contact_number", "ContactNumber"):
                v = first(source_data, "contact_number", "ContactNumber")
                if v:
                    account_update["contact_number"] = v

            if (
                not first(target_data, "last_sex", "sex")
                and not account_update.get("last_sex")
            ):
                v = first(source_data, "last_sex", "sex")
                if v:
                    account_update["last_sex"] = v

            if not first(target_data, "CivilStatus", "civil_status"):
                v = first(source_data, "CivilStatus", "civil_status")
                if v:
                    account_update["CivilStatus"] = v
            
            for key in ("medical_history", "profile_extra", "profile_override"):
                merged = {**(source_data.get(key) or {}), **(target_data.get(key) or {})}
                if merged:
                    account_update[key] = merged
        except Exception as e:
            print("MERGE IDENTITY FILL FAILED:", e)
        return account_update

    # ============================================================
    # PATIENT IDENTITY MANAGEMENT
    # ============================================================

    def generate_patient_id(self):
        """
        Generate a permanent Patient ID such as:
        P-000001
        P-000002
        P-000003
        """

        counter_ref = self.db.collection("Counters").document("patients")

        @firestore.transactional
        def update_counter(transaction):
            snapshot = counter_ref.get(transaction=transaction)

            if snapshot.exists:
                last_number = snapshot.to_dict().get("last_number", 0)
            else:
                last_number = 0

            new_number = last_number + 1

            transaction.set(
                counter_ref,
                {
                    "last_number": new_number
                },
                merge=True
            )

            return new_number

        transaction = self.db.transaction()
        new_number = update_counter(transaction)

        return f"P-{new_number:06d}"


    def compute_age_and_birth_year(self, birthday):
        """
        Given a birthday string (YYYY-MM-DD, as produced by an HTML
        <input type="date">), return (age, birth_year) as ints.

        Age is always computed live from the stored Birthday rather
        than saved anywhere, so it can never go stale/drift out of
        sync the way a manually-entered number would.

        Returns (None, None) if there's no usable birthday on file.
        """
        birthday = str(birthday or "").strip()
        if not birthday:
            return None, None

        try:
            bday = datetime.strptime(birthday[:10], "%Y-%m-%d").date()
        except ValueError:
            return None, None

        today = datetime.now(UTC).date()
        had_birthday_this_year = (today.month, today.day) >= (bday.month, bday.day)
        age = today.year - bday.year - (0 if had_birthday_this_year else 1)

        return age, bday.year

    SUFFIXES = {"jr": "Jr.", "sr": "Sr.", "ii": "II", "iii": "III", "iv": "IV", "v": "V"}

    def split_suffix(self, last_name):
        """'Roa Jr.' -> ('Roa', 'jr'). Without a suffix the second value is ''."""
        words = str(last_name or "").replace(",", " ").split()
        if len(words) > 1:
            key = words[-1].lower().rstrip(".")
            if key in self.SUFFIXES:
                return " ".join(words[:-1]), key
        return " ".join(words), ""

    def add_suffix(self, last_name, suffix):
        """Join the form's suffix to the last name, never twice."""
        label = self.SUFFIXES.get(str(suffix or "").strip().lower().rstrip("."))
        if not last_name or not label:
            return last_name
        return f"{self.split_suffix(last_name)[0]} {label}"

    def normalize_last_name(self, value):
        """Last name used for matching: lowercase, without the suffix."""
        return self.normalize_patient_name(self.split_suffix(value)[0])

    def suffixes_conflict(self, last_a, last_b):
        a, b = self.split_suffix(last_a)[1], self.split_suffix(last_b)[1]
        return bool(a and b and a != b)

    def normalize_patient_name(self, value):
        """
        Normalize a name so searching is less affected by:
        - uppercase/lowercase
        - extra spaces
        """

        if not value:
            return ""

        return " ".join(
            str(value).strip().lower().split()
        )

    def format_patient_display_name(self, first, middle, last):
        """
        Display-only name in 'LAST, FIRST MIDDLE' order for admin tables.
        Stored name parts are never changed -- this is only for showing.
        Falls back gracefully when a part is missing.
        """
        first = " ".join(str(first or "").split())
        middle = " ".join(str(middle or "").split())
        last = " ".join(str(last or "").split())
        given = " ".join(p for p in (first, middle) if p)
        if last and given:
            return f"{last}, {given}"
        return last or given


    def display_appt_datetime(self, value):
        """
        Render a stored appointment_date for the admin cards.

        Firestore stores "YYYY-MM-DD HH:MM" because that exact string is what the
        blocked-slot lookups and the order_by cursor compare against, so it must
        never be rewritten - only displayed differently. This mirrors
        formatApptDateTime() in static/js/appointments-helpers.js exactly; the
        admin renders these cards from JS, and the two paths must not disagree.
        """

        raw = str(value or "").strip()
        if not raw:
            return "Not scheduled"

        match = re.match(
            r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ](\d{1,2}):(\d{2}))?", raw
        )
        if not match:
            return raw

        months = ["January", "February", "March", "April", "May", "June",
                    "July", "August", "September", "October", "November", "December"]
        month_index = int(match.group(2)) - 1
        if month_index < 0 or month_index >= len(months):
            return raw

        date_part = f"{months[month_index]} {int(match.group(3))}, {match.group(1)}"
        if match.group(4) is None:
            return date_part

        # Stored hours are 24-hour ("13:00"), so the meridiem has to be derived
        # and the hour converted. The picker offers real PM slots (12:00 PM to
        # 5:00 PM), so appending "AM" unconditionally would print "13:00AM" for a
        # 1:00 PM appointment.
        hour24 = int(match.group(4))
        meridiem = "PM" if hour24 >= 12 else "AM"
        hour12 = hour24 % 12 or 12
        hours = f"{hour12:02d}"

        return f"{date_part} - {hours}:{match.group(5)}{meridiem}"

    def display_appt_datetime_short(self, value):
        """
        Compact appointment date for the dashboard cards: "6 Oct 2026, 9:00 AM".

        display_appt_datetime() is deliberately verbose ("October 6, 2026 -
        09:00AM") because it is read on its own line under a heading. In a card
        row it competes with the name for horizontal space, so this drops to
        abbreviated months and a 12-hour clock. Same 24-hour input, same
        meridiem handling.
        """

        raw = str(value or "").strip()
        if not raw:
            return ""

        match = re.match(
            r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ](\d{1,2}):(\d{2}))?", raw
        )
        if not match:
            return raw

        months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        month_index = int(match.group(2)) - 1
        if month_index < 0 or month_index >= len(months):
            return raw

        out = f"{int(match.group(3))} {months[month_index]} {match.group(1)}"
        if match.group(4) is None:
            return out

        hour24 = int(match.group(4))
        meridiem = "AM" if hour24 < 12 else "PM"
        hour12 = hour24 % 12 or 12

        return f"{out}, {hour12}:{match.group(5)} {meridiem}"

    def display_dentist_name(self, value):
        """
        Human-facing spelling of a stored dentist name.

        Records saved before the rename hold "Dr. Capizonda"; the admin now
        enters "Dr. Julix Dionne Capizonda". Returning the canonical spelling
        keeps one dentist from appearing under two names across the schedule,
        the conflict messages and the admin tables. Anything unrecognised is
        returned trimmed but otherwise untouched, so other/future dentists
        keep working.
        """

        raw = str(value or "").strip()
        if not raw:
            return ""

        normalized = " ".join(raw.lower().split())

        if normalized in ("dr. capizonda", "dr capizonda", "capizonda",
                        "dr. julix dionne capizonda",
                        "dr julix dionne capizonda",
                        "julix dionne capizonda"):
                return "Dr. Julix Dionne Capizonda"

        return raw

    def normalize_dentist_name(self, value):
        """
        Reduce a dentist name to an identity key for double-booking checks.

        dentist_name is a free-text field, so this has to absorb the ways one
        practitioner can be spelled: case, stray whitespace, and the honorific
        being present or absent.

        It also has to absorb the rename. Records saved before the dentist was
        listed by his full name carry "Dr. Capizonda", while anything saved now
        carries "Dr. Julix Dionne Capizonda". A plain case-fold would treat those
        as two different dentists, so the conflict check would stop matching old
        rows and the same slot could be booked twice. Both spellings therefore
        collapse to the same key. Unknown names pass through unchanged, so any
        other or future dentist keeps working without a code change.
        """

        if not value:
            return ""

        normalized = " ".join(str(value).strip().lower().split())

        # Known spellings of the same practitioner -> one key.
        if normalized in ("dr. capizonda", "dr capizonda", "capizonda",
                        "dr. julix dionne capizonda",
                        "dr julix dionne capizonda",
                        "julix dionne capizonda"):
            return "capizonda"

        # Anything else: drop the honorific so "Dr. Smith" and "Smith" agree.
        if normalized.startswith("dr. "):
            normalized = normalized[4:]
        elif normalized.startswith("dr "):
            normalized = normalized[3:]

        return normalized


    SLOT_CAPACITY = 3          # patients per hour, whole clinic
    SLOT_FULL_MESSAGE = "That hour is already full (3 patients). Please choose another time."
    BOOKING_BUSY_MESSAGE = "Another booking is being saved. Please try again in a moment."

    def _slot_counts(self, day, accepted_only=False, exclude_id=None, exclude_uid=None):
        """{"09:00": n} of appointments holding a place on `day`.
        Accepted ones and (unless accepted_only) pending requests count.
        Errors are not caught, so a failed read never lets a booking through."""
        counts = {}
        booked_uids = set()   # patients already booked that day

        def tally(doc):
            data = doc.to_dict() or {}
            when = str(data.get("appointment_date", "")).strip()
            status = str(data.get("status", "")).strip().lower()
            if (doc.id in ("next_visit", exclude_id) or when[:10] != day
                    or status.startswith(("declin", "cancel", "reject"))):
                return
            owner = doc.reference.parent.parent
            if owner is not None:
                booked_uids.add(owner.id)
            counts[when[11:16]] = counts.get(when[11:16], 0) + 1

        accepted = (
            self.db.collection_group("Approve")
            .where(filter=FieldFilter("appointment_date", ">=", day + " 00:00"))
            .where(filter=FieldFilter("appointment_date", "<=", day + " 23:59"))
            .stream()
        )
        for doc in accepted:
            tally(doc)
        if not accepted_only:
            # Only this day's requests (reading all of them cost one read
            # per pending appointment on every slot check).
            pending = (
                self.db.collection_group(self.Appointment_cliets)
                .where(filter=FieldFilter("appointment_date", ">=", day))
                .where(filter=FieldFilter("appointment_date", "<=", day + "\uf8ff"))
                .select(["appointment_date", "status"])
                .stream()
            )
            for doc in pending:
                tally(doc)
        # Unanswered follow-ups hold a place too.
        self._reminder_holds(day, counts, booked_uids, exclude_uid)
        return counts

    def _slot_is_full(self, appointment_date, accepted_only=False, exclude_id=None, exclude_uid=None):
        when = str(appointment_date or "").strip()
        if len(when) < 16:
            return False
        counts = self._slot_counts(when[:10], accepted_only, exclude_id, exclude_uid)
        return counts.get(when[11:16], 0) >= self.SLOT_CAPACITY

    def admin_booked_counts(self):
        """Admin: bookings per day, so the dentist sees busy dates before closing one."""
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        first = request.args.get("from", "").strip()
        last = request.args.get("to", "").strip()
        try:
            span = datetime.strptime(last, "%Y-%m-%d") - datetime.strptime(first, "%Y-%m-%d")
        except ValueError:
            return jsonify({"success": False, "message": "Invalid date"}), 400
        if not 0 <= span.days <= 45:
            return jsonify({"success": False, "message": "Invalid date range"}), 400
        try:
            days = {}
            for group, kind in (("Approve", "accepted"), (self.Appointment_cliets, "pending")):
                query = (
                    self.db.collection_group(group)
                    .where(filter=FieldFilter("appointment_date", ">=", first + " 00:00"))
                    .where(filter=FieldFilter("appointment_date", "<=", last + " 23:59"))
                )
                for doc in query.stream():
                    data = doc.to_dict() or {}
                    status = str(data.get("status", "")).strip().lower()
                    if doc.id == "next_visit" or status.startswith(("declin", "cancel", "reject")):
                        continue
                    day = str(data.get("appointment_date", ""))[:10]
                    days.setdefault(day, {"accepted": 0, "pending": 0})[kind] += 1
            return jsonify({"success": True, "days": days})
        except Exception as e:
            print("BOOKED COUNTS ERROR:", e)
            return jsonify({"success": False, "message": "Could not load bookings."}), 500

    def slot_availability(self):
        """Public: places left per hour on a date. Counts only, no patient data."""
        day = request.args.get("date", "").strip()
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return jsonify({"success": False, "message": "Invalid date"}), 400
        try:
            counts = self._slot_counts(day, exclude_uid=session.get("uid"))
            closed = next((b for b in self._load_blocked_slots() if b.get("date") == day), {})
            now = datetime.now(PH_TZ)
            today, clock = now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
            slots = []
            for t in self.CLINIC_TIME_SLOTS:
                booked = counts.get(t, 0)
                left = max(self.SLOT_CAPACITY - booked, 0)
                if closed.get("full_day") or t in (closed.get("blocked_times") or []):
                    state, left = "closed", 0
                elif day < today or (day == today and t <= clock):
                    state, left = "passed", 0
                else:
                    state = "open" if left else "full"
                slots.append({"time": t, "booked": booked, "left": left, "state": state})
            return jsonify({"success": True, "date": day, "capacity": self.SLOT_CAPACITY,
                            "slots": slots})
        except Exception as e:
            print("SLOT AVAILABILITY ERROR:", e)
            return jsonify({"success": False, "message": "Could not load slots."}), 500

    @staticmethod
    def _middle_names_conflict(query_middle, data):
        """
        True only when both sides have a middle name and they are clearly
        different. An initial ("P.") agrees with a full name ("Prieto"), and a
        middle name stored in another name field also counts as agreeing.
        """
        stored_middle = data.get("middle_name_normalized", "")
        a = query_middle.replace(".", "").replace(" ", "")
        b = stored_middle.replace(".", "").replace(" ", "")
        if not a or not b or a == b:
            return False
        if (len(a) == 1 and b.startswith(a)) or (len(b) == 1 and a.startswith(b)):
            return False
        others = " ".join(
            data.get(k, "") for k in ("first_name_normalized", "last_name_normalized")
        ).split()
        return query_middle not in others

    def find_patient(
        self,
        first_name,
        middle_name,
        last_name,
        birthday=""
    ):
        """
        Search for an existing patient using fuzzy full-name matching.
        Filipino names are split inconsistently between walk-in entry
        and patient self-entry (compound/maternal surnames end up in
        different fields), so we compare token sets across the whole
        name instead of requiring an exact last-name match.
        """
        first_name = self.normalize_patient_name(first_name)
        middle_name = self.normalize_patient_name(middle_name)
        raw_last = last_name
        last_name = self.normalize_last_name(last_name)
        birthday = str(birthday or "").strip()

        query_tokens = set(
            " ".join(p for p in [first_name, middle_name, last_name] if p).split()
        )

        if not query_tokens:
            return None

        patients_ref = self.db.collection(self.Doc_Patients)

        # Narrow candidates via targeted queries instead of scanning the
        # whole collection. A genuine match must share the query's
        # first_name_normalized or last_name_normalized with SOME stored
        # patient (even if Filipino naming means a surname landed in a
        # different field on their record), so querying both and merging
        # covers the same matches the old full scan found, at a fraction
        # of the reads. Each is a single-field equality filter, which
        # Firestore indexes automatically -- no composite index needed.
        candidate_docs = {}

        if last_name:
            # older records may still have the suffix inside this field
            variants = [last_name] + [f"{last_name} {k}{dot}" for k in self.SUFFIXES for dot in ("", ".")]
            for doc in patients_ref.where(filter=FieldFilter("last_name_normalized", "in", variants)).stream():
                candidate_docs[doc.id] = doc

        if first_name:
            for doc in patients_ref.where(filter=FieldFilter("first_name_normalized", "==", first_name)).stream():
                candidate_docs[doc.id] = doc

        best_match = None
        best_score = 0.0

        for doc in candidate_docs.values():
            data = doc.to_dict()

            existing_tokens = set(
                " ".join(p for p in [
                    data.get("first_name_normalized", ""),
                    data.get("middle_name_normalized", ""),
                    self.normalize_last_name(data.get("last_name_normalized", ""))
                ] if p).split()
            )

            if not existing_tokens:
                continue

            existing_birthday = str(data.get("birthday", "") or "").strip()

            # If both records have a birthday, it must match exactly.
            if birthday and existing_birthday and birthday != existing_birthday:
                continue

            # Jr. and III, for example, are different people.
            if self.suffixes_conflict(raw_last, data.get("last_name", "")):
                continue

            # Different middle names mean different people.
            if self._middle_names_conflict(middle_name, data):
                continue

            overlap = query_tokens & existing_tokens
            if not overlap:
                continue

            # No confirmed birthday match (one or both records lack a birthday):
            # names alone must carry the decision, so be stricter. The query's
            # first given name AND its surname must both appear in the stored
            # name. This stops relatives who share a middle name and surname
            # ("Faith Andreya Gulagula" vs "Hope Andreya Gulagula") from
            # matching, while still tolerating compound names split across
            # different fields.
            birthday_confirmed = bool(birthday and existing_birthday and birthday == existing_birthday)
            if not birthday_confirmed:
                first_words = first_name.split()
                last_words = last_name.split()
                if not first_words or not last_words:
                    continue
                if first_words[0] not in existing_tokens or last_words[-1] not in existing_tokens:
                    continue

            # Score = overlap relative to the shorter name, so
            # "Althea Marie Roa" fully matches inside
            # "Althea Marie Prieto Roa".
            smaller_len = min(len(query_tokens), len(existing_tokens))
            score = len(overlap) / smaller_len

            if score >= 0.6 and score > best_score:
                best_score = score
                best_match = data
                best_match["patient_id"] = doc.id

        return best_match
    
    def get_identity_from_appointments(self, uid):
        """
        Look through the user's appointments and Approve records to find
        the most complete name and birthday they've used in their forms.
        """
        account_ref = self.db.collection(self.Customer_Account).document(uid)
        print(f"--- CHECKING APPOINTMENTS FOR UID: {uid} ---")
        
        # Check both pending appointments and approved ones
        for collection_name in ["appointments", "Approve"]:
            try:
                docs = account_ref.collection(collection_name).limit(5).stream()
                for doc in docs:
                    data = doc.to_dict()
                    first = str(data.get("FirstName", "")).strip()
                    middle = str(data.get("MiddleName", "")).strip()
                    last = str(data.get("LastName", "")).strip()
                    birthday = str(data.get("Birthday", "")).strip()
                    
                    print(f"Found appointment in '{collection_name}': {first} {middle} {last} (Bday: {birthday})")
                    
                    if first and last:
                        return {
                            "first_name": first,
                            "middle_name": middle,
                            "last_name": last,
                            "birthday": birthday
                        }
            except Exception as e:
                print(f"Error fetching {collection_name}: {e}")
                
        print("No appointments found for this user.")
        return None

    def get_previous_booking_info(self, uid):
        """
        The details the patient last entered on the booking form,
        for the "fill in my previous info" prompt on the patient
        side's Book Appointment button.

        Identity / contact fields plus the service and urgency level
        of that booking are returned, so "use my previous details"
        can fill the form completely. The medical history answers
        are added by previous_booking_info(). The appointment date
        and time are never carried over: the patient picks those
        for every visit.
        """
        if not uid:
            return None

        account_ref = self.db.collection(self.Customer_Account).document(uid)

        candidates = []

        # Pending requests and accepted appointments both carry the
        # form answers. The newest booking (by its scheduled date)
        # is the one the patient filled in most recently.
        for collection_name in (self.Appointment_cliets, "Approve"):
            try:
                for doc in account_ref.collection(collection_name).limit(10).stream():
                    data = doc.to_dict() or {}
                    # The "next visit" suggestion the treatment
                    # record form writes into Approve also carries
                    # an appointment_date, but it is not a booking
                    # the patient filled in: it has no identity
                    # fields. Skip it (and anything else without a
                    # name) so it cannot shadow the real last
                    # booking this lookup is supposed to return.
                    if not (
                        str(data.get("FirstName") or "").strip()
                        or str(data.get("LastName") or "").strip()
                    ):
                        continue
                    candidates.append(
                        (str(data.get("appointment_date") or ""), data)
                    )
            except Exception as e:
                print("PREVIOUS BOOKING LOOKUP ERROR:", e)

        # Saving a treatment record deletes the accepted booking it came
        # from, so a patient who has been treated may have no booking
        # documents left at all. Their saved account details then stand
        # in for the "last booking" (only for patients with history: a
        # first-time patient still gets no prompt).
        account = {}
        try:
            account_snap = account_ref.get()
            if account_snap.exists:
                account = account_snap.to_dict() or {}
        except Exception as e:
            print("PREVIOUS BOOKING ACCOUNT ERROR:", e)

        if not candidates:
            # Treated patients count as having history even when the
            # has_history flag was never set on the account.
            has_history = bool(account.get("has_history"))
            if not has_history:
                try:
                    has_history = any(
                        True for _ in account_ref.collection("Done_procedure").limit(1).stream()
                    )
                except Exception as e:
                    print("PREVIOUS BOOKING HISTORY CHECK ERROR:", e)
            print("PREVIOUS BOOKING: no booking documents for", uid,
                  "- using the saved account details" if has_history else "- nothing to fill in")
            if not has_history:
                return None

        candidates.sort(key=lambda item: item[0], reverse=True)
        data = candidates[0][1] if candidates else {}

        def clean(key):
            return str(data.get(key) or "").strip()

        info = {
            "FirstName": clean("FirstName"),
            "MiddleName": clean("MiddleName"),
            "LastName": clean("LastName"),
            "Birthday": clean("Birthday"),
            "ContactNumber": clean("ContactNumber"),
            "Age": clean("Age"),
            "Sex": clean("Sex"),
            "HouseNo": clean("HouseNo"),
            "Street": clean("Street"),
            # Older / externally written records may carry the
            # barangay under the full "Barangay" key instead of
            # "Brgy", so fall back to it when the short key is
            # empty -- otherwise the "use previous details" fill
            # leaves the Barangay field blank.
            "Brgy": clean("Brgy") or clean("Barangay"),
            "Municipality": clean("Municipality"),
            "City": clean("City"),
            # Single address line; fall back to joining the legacy
            # components so older records still pre-fill correctly.
            "Address": clean("Address") or " ".join(
                part for part in (
                    clean("HouseNo"),
                    clean("Street"),
                    clean("Brgy") or clean("Barangay"),
                    clean("Municipality"),
                    clean("City"),
                ) if part
            ),
            "Nationality": clean("Nationality"),
            "Religion": clean("Religion"),
            "Occupation": clean("Occupation"),
            "CivilStatus": clean("CivilStatus"),
            "Service": clean("Service"),
            "UrgencyLevel": clean("UrgencyLevel"),
            # Only accepted appointments carry the dentist the admin
            # assigned; pending requests have none yet.
            "DentistName": clean("DentistName"),
        }

        self._fill_booking_info_from_account(uid, account, info)

        base, key = self.split_suffix(info["LastName"])
        if key:
            info["LastName"], info["Suffix"] = base, self.SUFFIXES[key]

        # A record without any name is not usable as "previous info".
        if not (info["FirstName"] or info["LastName"]):
            return None

        return info

    def _fill_booking_info_from_account(self, uid, account, info):
        """
        Complete the "previous booking" details from what is saved about
        the patient: the account, the linked Patients record and the
        profile details (which include anything the patient edited on
        their profile, and win over old bookings).
        """
        details = self._patient_details_for(uid)
        for key, saved in (
            ("Address", details.get("address")),
            ("Nationality", details.get("nationality")),
            ("Religion", details.get("religion")),
            ("Occupation", details.get("occupation")),
        ):
            if saved:
                info[key] = saved

        patient = {}
        if not (info.get("FirstName") and info.get("LastName") and info.get("MiddleName") and info.get("Birthday")):
            try:
                linked = self.db.collection(self.Doc_Patients).where(
                    filter=FieldFilter("account_uid", "==", uid)
                ).limit(1).get()
                if linked:
                    patient = linked[0].to_dict() or {}
            except Exception as e:
                print("PREVIOUS BOOKING PATIENT LOOKUP ERROR:", e)

        def fill(key, *values):
            if info.get(key):
                return
            for value in values:
                value = str(value or "").strip()
                if value:
                    info[key] = value
                    return

        fill("FirstName", account.get("firstname"), patient.get("first_name"))
        fill("MiddleName", patient.get("middle_name"))
        fill("LastName", account.get("lastname"), patient.get("last_name"))
        fill("Birthday", account.get("birthday"), patient.get("birthday"))
        fill("ContactNumber", account.get("contact_number"))
        fill("Sex", account.get("last_sex"))
        fill("CivilStatus", account.get("CivilStatus"))
        if not info.get("Age") and info.get("Birthday"):
            age, _birth_year = self.compute_age_and_birth_year(info["Birthday"])
            if age is not None:
                info["Age"] = str(age)

    def is_slot_blocked(self, appointment_date, for_patient=False):
        """
        appointment_date format: "YYYY-MM-DD HH:MM" (matches how it's stored everywhere else).
        Returns (True, reason) if the dentist has blocked this date/time, else (False, None).
        """
        date_str = str(appointment_date or "").strip()
        if not date_str:
            return False, None

        parts = date_str.split(" ", 1)
        day = parts[0]
        time = parts[1] if len(parts) > 1 else ""

        doc = self.db.collection(self.Blocked_Slots).document(day).get()
        if not doc.exists:
            return False, None

        data = doc.to_dict()

        # Patients only ever see the message written for them, never the
        # internal note (admin callers keep getting the internal reason).
        patient_note = (data.get("patient_message") or "").strip() if for_patient else ""

        if data.get("full_day"):
            if for_patient:
                return True, patient_note or "Dentist unavailable this day"
            return True, data.get("reason", "Dentist unavailable this day")

        if time in data.get("blocked_times", []):
            if for_patient:
                return True, patient_note or "Dentist unavailable at this time"
            return True, data.get("reason", "Dentist unavailable at this time")

        return False, None


    BLOCKED_SLOTS_CACHE_KEY = "blocked_slots_upcoming"
    BLOCKED_SLOTS_TTL_SECONDS = 120

    def _load_blocked_slots(self):
        """Upcoming BlockedSlots (cached). Includes the internal reason."""
        result = self.cache.get(self.BLOCKED_SLOTS_CACHE_KEY)

        if result is None:
            # Only today onward (minus 1 day to be safe across timezones).
            cutoff = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
            query = self.db.collection(self.Blocked_Slots).where(
                filter=FieldFilter("date", ">=", cutoff)
            )

            result = []
            for doc in query.stream():
                data = doc.to_dict()
                result.append({
                    "date": doc.id,
                    "full_day": bool(data.get("full_day", False)),
                    "blocked_times": data.get("blocked_times", []),
                    "reason": data.get("reason", ""),
                    "patient_message": data.get("patient_message", ""),
                    "range_id": data.get("range_id", "")
                })

            self.cache.set(
                self.BLOCKED_SLOTS_CACHE_KEY,
                result,
                # Every block/unblock route clears this cache.
                ttl_seconds=(1800 if os.getenv("WEB_CONCURRENCY", "1") == "1"
                             else self.BLOCKED_SLOTS_TTL_SECONDS)
            )

        return result

    BLOCKED_SLOTS_PAST_CACHE_KEY = "blocked_slots_past"
    BLOCKED_SLOTS_PAST_TTL_SECONDS = 600

    def _load_past_blocked_slots(self):
        """
        Admin calendar only: blocked / closed days BEFORE today, so the red and
        orange markers stay on the calendar after the date has passed. Goes back
        as far as past days can be marked (MAX_PAST_MARK_LOOKBACK_DAYS). Cached;
        the cache is cleared with the upcoming one whenever a block changes.
        Never raises: if this read fails the calendar simply shows no past marks.
        """
        try:
            result = self.cache.get(self.BLOCKED_SLOTS_PAST_CACHE_KEY)
            if result is None:
                now = datetime.now(UTC)
                upper = (now - timedelta(days=1)).strftime("%Y-%m-%d")
                lower = (now - timedelta(days=MAX_PAST_MARK_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
                query = (
                    self.db.collection(self.Blocked_Slots)
                    .where(filter=FieldFilter("date", ">=", lower))
                    .where(filter=FieldFilter("date", "<", upper))
                )
                result = []
                for doc in query.stream():
                    data = doc.to_dict() or {}
                    result.append({
                        "date": doc.id,
                        "full_day": bool(data.get("full_day", False)),
                        "blocked_times": data.get("blocked_times", []),
                        "reason": data.get("reason", ""),
                        "patient_message": data.get("patient_message", ""),
                        "range_id": data.get("range_id", "")
                    })
                self.cache.set(
                    self.BLOCKED_SLOTS_PAST_CACHE_KEY,
                    result,
                    ttl_seconds=self.BLOCKED_SLOTS_PAST_TTL_SECONDS
                )
            return result
        except Exception as e:
            print("PAST BLOCKED SLOTS READ FAILED:", e)
            return []

    def get_blocked_slots(self):
        try:
            result = self._load_blocked_slots()

            # The Doctors Calendar (logged-in admin) sees everything. Anyone
            # else gets only what is safe for patients: the internal note is
            # never sent, and "reason" carries the patient message.
            if session.get('admin_logged_in'):
                # Past closures stay on the calendar too (patients never get them).
                merged = {item["date"]: item for item in self._load_past_blocked_slots()}
                for item in result:
                    merged[item["date"]] = item
                return jsonify(sorted(merged.values(), key=lambda i: i["date"]))

            return jsonify([
                {
                    "date": item["date"],
                    "full_day": item["full_day"],
                    "blocked_times": item["blocked_times"],
                    "reason": item.get("patient_message", ""),
                    "patient_message": item.get("patient_message", "")
                }
                for item in result
            ])
        except Exception as e:
            print("GET BLOCKED SLOTS ERROR:", e)
            return jsonify({"error": "Something went wrong. Please try again."}), 500

    def get_clinic_notices(self):
        """Public: upcoming closures / limited-availability notices for the patient bell."""
        try:
            today = datetime.now(PH_TZ).strftime("%Y-%m-%d")
            upcoming = [e for e in self._load_blocked_slots() if e["date"] >= today]
            notices = group_blocked_days(upcoming)

            uid = session.get('uid')
            archived_filter = request.args.get('archived', '0') == '1'

            if uid:
                archived_ids = set(self._get_archived_clinic_notices(uid))
                if archived_filter:
                    notices = [n for n in notices if n.get("id") in archived_ids]
                else:
                    notices = [n for n in notices if n.get("id") not in archived_ids]
            else:
                if archived_filter:
                    notices = []

            return jsonify(notices)
        except Exception as e:
            print("GET CLINIC NOTICES ERROR:", e)
            return jsonify({"error": "Something went wrong. Please try again."}), 500

    def _account_collection_name(self, uid):
        """Which collection holds this uid's account: google_create_account or
        Customer_Account. Finding out costs 1-2 document reads, and the patient
        bell / notifications asked on every call. An account never moves
        between the two, so a found answer is remembered for an hour (a
        'not found' is never remembered)."""
        key = f"acct_col:{uid}"
        name = self.cache.get(key)
        if name:
            return name
        if self.db.collection("google_create_account").document(uid).get().exists:
            name = "google_create_account"
        elif self.db.collection(self.Customer_Account).document(uid).get().exists:
            name = self.Customer_Account
        else:
            return None
        self.cache.set(key, name, ttl_seconds=3600)
        return name

    def _account_doc_ref(self, uid):
        name = self._account_collection_name(uid)
        return self.db.collection(name).document(uid) if name else None

    def _get_archived_clinic_notices(self, uid, fresh=False):
        """Archived notice ids for the patient bell. Cached 5 minutes per
        patient; archive/unarchive read it fresh and clear the cache."""
        key = f"archived_notices:{uid}"
        if not fresh:
            cached = self.cache.get(key)
            if cached is not None:
                return list(cached)
        ref = self._account_doc_ref(uid)
        if ref is None:
            return []
        try:
            ids = list(ref.get().to_dict().get("archived_clinic_notices", []) or [])
        except Exception:
            return []
        self.cache.set(key, ids, ttl_seconds=300)
        return list(ids)

    def _invalidate_sched_notifs(self, uid):
        self.cache.invalidate_many([f"sched_notifs:{uid}:0", f"sched_notifs:{uid}:1"])

    def archive_clinic_notice(self):
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401
        data = request.get_json(silent=True) or {}
        nid = data.get("id") or request.form.get("id")
        if not nid:
            return jsonify({"error": "Missing id"}), 400
        ref = self._account_doc_ref(uid)
        if ref is None:
            return jsonify({"error": "Not found"}), 404
        try:
            ids = self._get_archived_clinic_notices(uid, fresh=True)
            if nid not in ids:
                ids.append(nid)
            ref.update({"archived_clinic_notices": ids})
            self.cache.invalidate(f"archived_notices:{uid}")
            return jsonify({"success": True})
        except Exception as e:
            print("ARCHIVE CLINIC NOTICE ERROR:", e)
            return jsonify({"error": "Something went wrong."}), 500

    def unarchive_clinic_notice(self):
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401
        data = request.get_json(silent=True) or {}
        nid = data.get("id") or request.form.get("id")
        if not nid:
            return jsonify({"error": "Missing id"}), 400
        ref = self._account_doc_ref(uid)
        if ref is None:
            return jsonify({"error": "Not found"}), 404
        try:
            ids = [x for x in self._get_archived_clinic_notices(uid, fresh=True) if x != nid]
            ref.update({"archived_clinic_notices": ids})
            self.cache.invalidate(f"archived_notices:{uid}")
            return jsonify({"success": True})
        except Exception as e:
            print("UNARCHIVE CLINIC NOTICE ERROR:", e)
            return jsonify({"error": "Something went wrong."}), 500

    def _record_schedule_notification(
        self, uid, notif_type, main_collection=None, service="",
        appointment_date="", previous_appointment_date="", dentist_name=""
    ):
        """
        Append a patient-facing schedule event (accepted / declined /
        rescheduled) to the account's `schedule_notifications`
        subcollection, so the patient's notification bell can show
        what the dentist did to their appointment.
        """
        try:
            if not main_collection:
                main_collection = self._account_collection_name(uid)

            if not main_collection:
                return

            self.db.collection(main_collection).document(uid) \
                .collection("schedule_notifications").document().set({
                    "type": notif_type,
                    "service": service,
                    "appointment_date": appointment_date,
                    "previous_appointment_date": previous_appointment_date,
                    "dentist_name": dentist_name,
                    "created_at": datetime.now(UTC).isoformat(),
                    "read": False,
                    "archived": False,
                })
            self._invalidate_sched_notifs(uid)
        except Exception as e:
            print("SCHEDULE NOTIFICATION WRITE ERROR:", e)

    def get_schedule_notifications(self):
        """Patient-side: accept / decline / reschedule events for the logged-in account."""
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401

        archived_filter = request.args.get('archived', '0') == '1'

        # Up to 22 reads per call; the bell asks on page loads. Cached for a
        # minute per patient and cleared whenever a notification is added,
        # read, archived or deleted.
        cache_key = f"sched_notifs:{uid}:{int(archived_filter)}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return jsonify(cached)

        try:
            main_collection = self._account_collection_name(uid)

            if not main_collection:
                return jsonify([])

            docs = (
                self.db.collection(main_collection).document(uid)
                .collection("schedule_notifications")
                .order_by("created_at", direction="DESCENDING")
                .limit(20)
                .stream()
            )

            out = []
            for d in docs:
                data = d.to_dict() or {}
                is_archived = bool(data.get("archived", False))
                if archived_filter != is_archived:
                    continue
                out.append({
                    "id": d.id,
                    "type": data.get("type", ""),
                    "service": data.get("service", ""),
                    "appointment_date": data.get("appointment_date", ""),
                    "previous_appointment_date": data.get("previous_appointment_date", ""),
                    "dentist_name": data.get("dentist_name", ""),
                    "created_at": data.get("created_at", ""),
                    "read": data.get("read", True),
                    "archived": is_archived,
                })
            self.cache.set(cache_key, out, ttl_seconds=60)
            return jsonify(out)
        except Exception as e:
            print("GET SCHEDULE NOTIFICATIONS ERROR:", e)
            return jsonify({"error": "Something went wrong. Please try again."}), 500

    def _schedule_collection(self, uid):
        name = self._account_collection_name(uid)
        if not name:
            return None
        return self.db.collection(name).document(uid).collection("schedule_notifications")

    def mark_schedule_notifications_read(self):
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401
        col = self._schedule_collection(uid)
        if col is None:
            return jsonify({"success": True})
        ids = (request.get_json(silent=True) or {}).get("ids")
        try:
            if ids:
                for nid in ids:
                    col.document(nid).update({"read": True})
            else:
                # Only the unread ones (was: every notification ever saved).
                for d in col.where(filter=FieldFilter("read", "==", False)).stream():
                    d.reference.update({"read": True})
            self._invalidate_sched_notifs(uid)
            return jsonify({"success": True})
        except Exception as e:
            print("MARK SCHEDULE NOTIFICATIONS READ ERROR:", e)
            return jsonify({"error": "Something went wrong."}), 500

    def archive_schedule_notification(self):
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401
        data = request.get_json(silent=True) or {}
        nid = data.get("id") or request.form.get("id")
        if not nid:
            return jsonify({"error": "Missing id"}), 400
        col = self._schedule_collection(uid)
        if col is None:
            return jsonify({"error": "Not found"}), 404
        try:
            col.document(nid).update({"archived": True, "read": True})
            self._invalidate_sched_notifs(uid)
            return jsonify({"success": True})
        except Exception as e:
            print("ARCHIVE SCHEDULE NOTIFICATION ERROR:", e)
            return jsonify({"error": "Something went wrong."}), 500

    def unarchive_schedule_notification(self):
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401
        data = request.get_json(silent=True) or {}
        nid = data.get("id") or request.form.get("id")
        if not nid:
            return jsonify({"error": "Missing id"}), 400
        col = self._schedule_collection(uid)
        if col is None:
            return jsonify({"error": "Not found"}), 404
        try:
            col.document(nid).update({"archived": False})
            self._invalidate_sched_notifs(uid)
            return jsonify({"success": True})
        except Exception as e:
            print("UNARCHIVE SCHEDULE NOTIFICATION ERROR:", e)
            return jsonify({"error": "Something went wrong."}), 500

    def delete_schedule_notification(self):
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401
        data = request.get_json(silent=True) or {}
        nid = data.get("id") or request.form.get("id")
        if not nid:
            return jsonify({"error": "Missing id"}), 400
        col = self._schedule_collection(uid)
        if col is None:
            return jsonify({"error": "Not found"}), 404
        try:
            col.document(nid).delete()
            self._invalidate_sched_notifs(uid)
            return jsonify({"success": True})
        except Exception as e:
            print("DELETE SCHEDULE NOTIFICATION ERROR:", e)
            return jsonify({"error": "Something went wrong."}), 500

    def admin_block_slot(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        date = bleach.clean(request.form.get("date", "").strip())
        full_day = request.form.get("full_day", "false") == "true"
        blocked_times = request.form.getlist("blocked_times[]")
        reason = bleach.clean(request.form.get("reason", "").strip())
        patient_message = bleach.clean(request.form.get("patient_message", "").strip())[:200]

        if not date:
            return jsonify({"success": False, "message": "Date is required"}), 400

        day_obj = parse_ymd(date)
        if not day_obj:
            return jsonify({"success": False, "message": "Invalid date"}), 400
        if day_obj < datetime.now(PH_TZ).date():
            return jsonify({"success": False, "message": "Past days can't be changed here. Use \"Mark past days as closed\" instead."}), 400

        if not full_day and not blocked_times:
            return jsonify({
                "success": False,
                "message": "Select full day or at least one time slot"
            }), 400

        # Warn before blocking time that already has appointments. The admin
        # can still go ahead (emergencies happen): the page re-sends the same
        # request with force=true after they confirm. Only newly blocked times
        # are checked, so re-saving an existing block does not nag again.
        if request.form.get("force", "false") != "true":
            try:
                existing_doc = self.db.collection(self.Blocked_Slots).document(date).get()
                existing = existing_doc.to_dict() if existing_doc.exists else {}
                existing_full = bool(existing.get("full_day", False))
                existing_times = set(existing.get("blocked_times", []))

                if existing_full:
                    newly_blocked = set()
                elif full_day:
                    newly_blocked = None  # every time on the day, minus nothing
                else:
                    newly_blocked = set(blocked_times) - existing_times

                if newly_blocked is None or newly_blocked:
                    hits = [
                        a for a in self._appointments_on_day(date)
                        if newly_blocked is None or a["time"] in newly_blocked
                    ]
                    if newly_blocked is None and existing_times:
                        hits = [a for a in hits if a["time"] not in existing_times]

                    if hits:
                        slots = {}
                        for a in hits:
                            slot = slots.setdefault(a["time"], {
                                "time": a["time"], "count": 0,
                                "accepted": 0, "pending": 0, "name": ""
                            })
                            slot["count"] += 1
                            if a["status"] == "Accepted":
                                slot["accepted"] += 1
                            else:
                                slot["pending"] += 1
                            slot["name"] = a["patient_name"]

                        slot_list = sorted(slots.values(), key=lambda x: x["time"])
                        for slot in slot_list:
                            if slot["count"] != 1:
                                slot["name"] = ""  # names only for single bookings

                        return jsonify({
                            "success": False,
                            "conflict": True,
                            "message": "Some of these times already have scheduled appointments.",
                            "total": len(hits),
                            "accepted": sum(1 for a in hits if a["status"] == "Accepted"),
                            "pending": sum(1 for a in hits if a["status"] != "Accepted"),
                            "slots": slot_list
                        }), 409
            except Exception as e:
                # Never block saving because the warning check failed.
                print("ADMIN BLOCK SLOT CONFLICT CHECK ERROR:", e)

        try:
            self.db.collection(self.Blocked_Slots).document(date).set({
                "date": date,
                "full_day": full_day,
                "blocked_times": [] if full_day else blocked_times,
                "reason": reason,
                "patient_message": patient_message,
                "created_by": session.get('admin_uid', ''),
                "updated_at": datetime.now(UTC).isoformat()
            })
            self.cache.invalidate(self.BLOCKED_SLOTS_CACHE_KEY)
            self.cache.invalidate(self.BLOCKED_SLOTS_PAST_CACHE_KEY)
            return jsonify({"success": True, "message": "Slot blocked successfully"})
        except Exception as e:
            print("ADMIN BLOCK SLOT ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500


    def admin_unblock_slot(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        date = bleach.clean(request.form.get("date", "").strip())
        if not date:
            return jsonify({"success": False, "message": "Date is required"}), 400

        day_obj = parse_ymd(date)
        if not day_obj:
            return jsonify({"success": False, "message": "Invalid date"}), 400
        if day_obj < datetime.now(PH_TZ).date():
            return jsonify({"success": False, "message": "Past days can't be unblocked, so the closure history stays accurate."}), 400

        try:
            self.db.collection(self.Blocked_Slots).document(date).delete()
            self.cache.invalidate(self.BLOCKED_SLOTS_CACHE_KEY)
            self.cache.invalidate(self.BLOCKED_SLOTS_PAST_CACHE_KEY)
            return jsonify({"success": True, "message": "Slot unblocked successfully"})
        except Exception as e:
            print("ADMIN UNBLOCK SLOT ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def _range_conflicts(self, days):
        """
        Appointments on days that are about to be fully blocked, grouped by
        day. Times that are already blocked do not count again (same rule as
        blocking a single day). Two collection-group queries cover the whole
        range, instead of two per day.
        """
        first, last = days[0], days[-1]
        wanted = set(days)

        existing = {}
        for doc in (
            self.db.collection(self.Blocked_Slots)
            .where(filter=FieldFilter("date", ">=", first))
            .where(filter=FieldFilter("date", "<=", last))
            .stream()
        ):
            existing[doc.id] = doc.to_dict() or {}

        per_day = {}
        for group, status in (("Approve", "Accepted"), ("appointments", "Pending")):
            query = (
                self.db.collection_group(group)
                .where(filter=FieldFilter("appointment_date", ">=", first + " 00:00"))
                .where(filter=FieldFilter("appointment_date", "<=", last + " 23:59"))
            )
            for doc in query.stream():
                data = doc.to_dict()
                day, _, time = str(data.get("appointment_date", "")).strip().partition(" ")
                if day not in wanted:
                    continue
                prior = existing.get(day)
                if prior and (prior.get("full_day") or time in (prior.get("blocked_times") or [])):
                    continue
                name = f"{data.get('FirstName', '')} {data.get('LastName', '')}".strip()
                per_day.setdefault(day, []).append({
                    "time": time,
                    "status": status,
                    "name": name or "Unknown patient"
                })

        return [
            {"date": day, "appointments": sorted(per_day[day], key=lambda x: x["time"])}
            for day in sorted(per_day)
        ]

    def admin_block_range(self):
        """Block several whole days at once (Doctors Calendar)."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        start = parse_ymd(request.form.get("start_date"))
        end = parse_ymd(request.form.get("end_date"))
        if not start or not end:
            return jsonify({"success": False, "message": "Choose a start and end date"}), 400
        if start < datetime.now(PH_TZ).date():
            return jsonify({"success": False, "message": "You can't block dates in the past"}), 400

        skip = [
            int(v) for v in request.form.getlist("skip_weekdays[]")
            if v.isdigit() and 0 <= int(v) <= 6
        ]
        try:
            days = expand_range_days(start, end, skip)
        except ValueError as e:
            return jsonify({"success": False, "message": str(e)}), 400
        if not days:
            return jsonify({"success": False, "message": "Every day in that range is skipped"}), 400

        reason = bleach.clean(request.form.get("reason", "").strip())[:300]
        patient_message = bleach.clean(request.form.get("patient_message", "").strip())[:200]

        if request.form.get("force", "false") != "true":
            try:
                conflicts = self._range_conflicts(days)
                if conflicts:
                    all_appts = [a for d in conflicts for a in d["appointments"]]
                    return jsonify({
                        "success": False,
                        "conflict": True,
                        "message": "Some of these days already have scheduled appointments.",
                        "total": len(all_appts),
                        "accepted": sum(1 for a in all_appts if a["status"] == "Accepted"),
                        "pending": sum(1 for a in all_appts if a["status"] != "Accepted"),
                        "days": conflicts
                    }), 409
            except Exception as e:
                # Never block saving because the warning check failed.
                print("ADMIN BLOCK RANGE CONFLICT CHECK ERROR:", e)

        try:
            range_id = uuid.uuid4().hex
            stamp = datetime.now(UTC).isoformat()
            batch = self.db.batch()
            for day in days:
                batch.set(self.db.collection(self.Blocked_Slots).document(day), {
                    "date": day,
                    "full_day": True,
                    "blocked_times": [],
                    "reason": reason,
                    "patient_message": patient_message,
                    "range_id": range_id,
                    "created_by": session.get('admin_uid', ''),
                    "updated_at": stamp
                })
            batch.commit()
            self.cache.invalidate(self.BLOCKED_SLOTS_CACHE_KEY)
            self.cache.invalidate(self.BLOCKED_SLOTS_PAST_CACHE_KEY)
            return jsonify({
                "success": True,
                "message": f"Blocked {len(days)} day{'s' if len(days) != 1 else ''}",
                "days": len(days),
                "range_id": range_id
            })
        except Exception as e:
            print("ADMIN BLOCK RANGE ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def admin_unblock_range(self):
        """Remove every block between two dates (Doctors Calendar)."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        start = parse_ymd(request.form.get("start_date"))
        end = parse_ymd(request.form.get("end_date"))
        if not start or not end:
            return jsonify({"success": False, "message": "Choose a start and end date"}), 400
        try:
            expand_range_days(start, end, max_days=MAX_UNBLOCK_RANGE_DAYS)
        except ValueError as e:
            return jsonify({"success": False, "message": str(e)}), 400
        if start < datetime.now(PH_TZ).date():
            return jsonify({"success": False, "message": "Past days can't be unblocked, so the closure history stays accurate."}), 400

        # Optional: only remove the days that were saved together as one
        # range (so a separately blocked day inside it is left alone).
        range_id = bleach.clean(request.form.get("range_id", "").strip())

        try:
            refs = [
                doc.reference for doc in (
                    self.db.collection(self.Blocked_Slots)
                    .where(filter=FieldFilter("date", ">=", start.strftime("%Y-%m-%d")))
                    .where(filter=FieldFilter("date", "<=", end.strftime("%Y-%m-%d")))
                    .stream()
                )
                if not range_id or (doc.to_dict() or {}).get("range_id") == range_id
            ]
            if refs:
                batch = self.db.batch()
                for ref in refs:
                    batch.delete(ref)
                batch.commit()
                self.cache.invalidate(self.BLOCKED_SLOTS_CACHE_KEY)
                self.cache.invalidate(self.BLOCKED_SLOTS_PAST_CACHE_KEY)
            return jsonify({
                "success": True,
                "message": f"Unblocked {len(refs)} day{'s' if len(refs) != 1 else ''}" if refs
                           else "There were no blocked days in that range",
                "days": len(refs)
            })
        except Exception as e:
            print("ADMIN UNBLOCK RANGE ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def admin_mark_past_closed(self):
        """Record past days as closed (Doctors Calendar). History/summary only."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        start = parse_ymd(request.form.get("start_date"))
        end = parse_ymd(request.form.get("end_date"))
        if not start or not end:
            return jsonify({"success": False, "message": "Choose a start and end date"}), 400

        today = datetime.now(PH_TZ).date()
        if end >= today:
            return jsonify({"success": False, "message": "Only days before today can be marked this way. Use Block for today and later."}), 400
        if start < today - timedelta(days=MAX_PAST_MARK_LOOKBACK_DAYS):
            return jsonify({"success": False, "message": "That date is too far back."}), 400
        try:
            days = expand_range_days(start, end)
        except ValueError as e:
            return jsonify({"success": False, "message": str(e)}), 400

        reason = bleach.clean(request.form.get("reason", "").strip())[:300]

        try:
            stamp = datetime.now(UTC).isoformat()
            batch = self.db.batch()
            for day in days:
                payload = {
                    "date": day,
                    "full_day": True,
                    "blocked_times": [],
                    "past_marked": True,
                    "created_by": session.get('admin_uid', ''),
                    "updated_at": stamp
                }
                if reason:
                    payload["reason"] = reason
                batch.set(self.db.collection(self.Blocked_Slots).document(day), payload, merge=True)
            batch.commit()
            self.cache.invalidate(self.BLOCKED_SLOTS_CACHE_KEY)
            self.cache.invalidate(self.BLOCKED_SLOTS_PAST_CACHE_KEY)
            return jsonify({
                "success": True,
                "message": f"Marked {len(days)} day{'s' if len(days) != 1 else ''} as closed",
                "days": len(days)
            })
        except Exception as e:
            print("ADMIN MARK PAST CLOSED ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def admin_closure_summary(self):
        """Per-month closure counts for one year + the blocked days themselves."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        today = datetime.now(PH_TZ).date()
        try:
            year = int(request.args.get("year", today.year))
        except ValueError:
            year = today.year
        if not 2000 <= year <= today.year + 2:
            return jsonify({"success": False, "message": "Invalid year"}), 400

        try:
            months = []
            for m in range(1, 13):
                first = datetime(year, m, 1).date()
                nxt = datetime(year + (m == 12), m % 12 + 1, 1).date()
                if first > today:
                    elapsed = 0
                elif nxt <= today:
                    elapsed = (nxt - first).days
                else:
                    elapsed = (today - first).days + 1
                months.append({"month": m, "elapsed": elapsed,
                                "closed": 0, "scheduled": 0, "partial": 0})

            docs = (
                self.db.collection(self.Blocked_Slots)
                .where(filter=FieldFilter("date", ">=", f"{year}-01-01"))
                .where(filter=FieldFilter("date", "<=", f"{year}-12-31"))
                .stream()
            )
            entries = []
            for doc in docs:
                d = doc.to_dict() or {}
                parsed = parse_ymd(doc.id)
                if not parsed:
                    continue
                full = bool(d.get("full_day"))
                times = sorted(d.get("blocked_times") or [])
                if not full and not times:
                    continue
                row = months[parsed.month - 1]
                if full:
                    row["closed" if parsed <= today else "scheduled"] += 1
                else:
                    row["partial"] += 1
                entries.append({
                    "date": doc.id,
                    "full_day": full,
                    "blocked_times": [] if full else times,
                    "reason": d.get("reason", ""),
                    "past_marked": bool(d.get("past_marked", False)),
                    "upcoming": parsed > today
                })
            entries.sort(key=lambda x: x["date"])
            return jsonify({"success": True, "year": year,
                            "today": today.strftime("%Y-%m-%d"),
                            "months": months, "entries": entries})
        except Exception as e:
            print("ADMIN CLOSURE SUMMARY ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500
    
    def _appointments_on_day(self, day):
        """
        Accepted (Approve) and pending (appointments) records whose
        appointment_date -- stored as "YYYY-MM-DD HH:MM" -- falls on `day`
        ("YYYY-MM-DD"). Shared by the Doctors Calendar day schedule and the
        block-slot conflict check so both count exactly the same records.
        """
        start = day + " 00:00"
        end = day + " 23:59"
        items = []

        for group, status in (("Approve", "Accepted"), ("appointments", "Pending")):
            query = (
                self.db.collection_group(group)
                .where(filter=FieldFilter("appointment_date", ">=", start))
                .where(filter=FieldFilter("appointment_date", "<=", end))
            )
            for doc in query.stream():
                data = doc.to_dict()
                appt_date = str(data.get("appointment_date", "")).strip()
                parts = appt_date.split(" ", 1)
                name = f"{data.get('FirstName', '')} {data.get('LastName', '')}".strip()
                items.append({
                    "time": parts[1] if len(parts) > 1 else "",
                    "patient_name": name or "Unknown patient",
                    "service": data.get("Service", ""),
                    "dentist": self.display_dentist_name(data.get("DentistName", "")),
                    "status": status,
                    # Needed to reschedule the record from the Doctors Calendar.
                    "id": doc.id,
                    "uid": doc.reference.parent.parent.id if doc.reference.parent.parent else "",
                    "appointment_date": appt_date,
                    "source": "accepted" if status == "Accepted" else "pending"
                })

        items.sort(key=lambda x: x["time"])
        return items

    def admin_day_schedule(self):
        """Appointments booked on one calendar day (Doctors Calendar side panel)."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        day = bleach.clean(request.args.get("date", "").strip())
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return jsonify({"success": False, "message": "Invalid date"}), 400

        try:
            items = self._appointments_on_day(day)
            return jsonify({"success": True, "date": day, "appointments": items})
        except Exception as e:
            print("ADMIN DAY SCHEDULE ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    RESCHEDULE_TIME_SLOTS = (
        "09:00", "10:00", "11:00", "12:00", "13:00",
        "14:00", "15:00", "16:00", "17:00"
    )

    def admin_reschedule_appointment(self):
        """Admin: move an appointment to a new date/time (see _reschedule_appointment_core)."""
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        res = self._reschedule_appointment_core(
            uid=request.form.get("user_id", "").strip(),
            appointment_id=request.form.get("appointment_id", "").strip(),
            new_date=bleach.clean(request.form.get("new_date", "").strip()),
            new_time=bleach.clean(request.form.get("new_time", "").strip()),
            dentist_name=bleach.clean(request.form.get("dentist_name", "")).strip(),
            source=request.form.get("source", "pending").strip().lower(),
        )
        payload, status = res if isinstance(res, tuple) else (res, 200)
        return jsonify(payload), status

    @booking_locked(lambda self: ({"success": False, "message": self.BOOKING_BUSY_MESSAGE}, 503))
    def _reschedule_appointment_core(self, uid, appointment_id, new_date, new_time, dentist_name, source):
        """
        Move an appointment to a new date/time. `source` says where it lives:
        "pending" (the appointments subcollection, default) or "accepted"
        (the Approve subcollection).

        Pending requests are moved from the Appointments tab; accepted ones
        from the Doctors Calendar day schedule.

        Used when the dentist blocks a day/time that already has requests:
        instead of accepting into a blocked slot (which /approve refuses) or
        declining, the admin picks an open slot. The new slot must be in the
        future, not blocked, and (when a dentist is known) not already taken by
        an accepted appointment for that dentist -- the same rules /approve
        enforces on accept, so the request can be accepted afterwards.

        Returns (payload_dict, http_status). Shared by the admin reschedule route
        and by "Apply change" on a patient change request.
        """
        if source not in ("pending", "accepted"):
            return ({"success": False, "message": "Invalid appointment type."}), 400

        if not uid or not appointment_id:
            return ({"success": False, "message": "Missing appointment details"}), 400

        try:
            datetime.strptime(new_date, "%Y-%m-%d")
        except ValueError:
            return ({"success": False, "message": "Please pick a valid date."}), 400

        if new_time not in self.RESCHEDULE_TIME_SLOTS:
            return ({"success": False, "message": "Please pick a valid time slot."}), 400

        today_ph = datetime.now(PH_TZ).strftime("%Y-%m-%d")
        if new_date < today_ph:
            return ({"success": False, "message": "The new date cannot be in the past."}), 400

        new_dt = f"{new_date} {new_time}"

        if self._slot_is_full(new_dt, exclude_id=appointment_id, exclude_uid=uid):
            return ({"success": False, "message": self.SLOT_FULL_MESSAGE}), 409

        blocked, block_reason = self.is_slot_blocked(new_dt)
        if blocked:
            return ({
                "success": False,
                "message": f"That slot is blocked by the dentist ({block_reason}). Please pick another."
            }), 409

        try:
            main_collection = None
            if self.db.collection("google_create_account").document(uid).get().exists:
                main_collection = "google_create_account"
            elif self.db.collection(self.Customer_Account).document(uid).get().exists:
                main_collection = self.Customer_Account

            if not main_collection:
                return ({"success": False, "message": "Patient account not found."}), 404

            user_ref = self.db.collection(main_collection).document(uid)
            sub_name = "Approve" if source == "accepted" else self.Appointment_cliets
            appt_ref = user_ref.collection(sub_name).document(appointment_id)
            appt_doc = appt_ref.get()

            if not appt_doc.exists:
                return ({
                    "success": False,
                    "message": "This appointment could not be found. It may have been moved, declined or removed. Refresh the page."
                }), 404

            appt_data = appt_doc.to_dict()
            old_dt = str(appt_data.get("appointment_date", "")).strip()

            if old_dt == new_dt:
                return ({"success": False, "message": "That is already the current schedule."}), 400

            check_dentist = dentist_name or appt_data.get("DentistName", "")
            appt_ref.update({
                "appointment_date": new_dt,
                "previous_appointment_date": old_dt,
                "rescheduled_at": datetime.now(UTC).isoformat(),
                "rescheduled_by": session.get("admin_uid", "")
            })

            # Patient bell: log the reschedule as a schedule update.
            self._record_schedule_notification(
                uid, "rescheduled", main_collection=main_collection,
                service=appt_data.get("Service", ""),
                appointment_date=new_dt,
                previous_appointment_date=old_dt,
                dentist_name=check_dentist,
            )

            user_doc = user_ref.get()
            patient_email = user_doc.to_dict().get("email") if user_doc.exists else None
            fullname = f"{appt_data.get('FirstName', '')} {appt_data.get('LastName', '')}".strip()

            threading.Thread(
                target=self.send_appointment_email,
                args=(patient_email, fullname, "reschedule", {
                    "Service": appt_data.get("Service", "your appointment"),
                    "appointment_date": new_dt,
                    "previous_appointment_date": old_dt
                }),
                daemon=True
            ).start()

            return ({
                "success": True,
                "appointment_date": new_dt,
                "email_on_file": bool(patient_email)
            })
        except Exception as e:
            print("ADMIN RESCHEDULE APPOINTMENT ERROR:", e)
            return ({"success": False, "message": "Something went wrong. Please try again."}), 500

    def create_patient(
        self,
        first_name,
        middle_name,
        last_name,
        birthday="",
        account_uid=None,
        created_by="system"
    ):
        """
        Create a new canonical patient record.

        The Patient ID is permanent and is NOT the Firebase Auth UID.
        """

        patient_id = self.generate_patient_id()

        first_name = str(first_name or "").strip()
        middle_name = str(middle_name or "").strip()
        last_name = str(last_name or "").strip()
        birthday = str(birthday or "").strip()

        patient_data = {
            "patient_id": patient_id,

            "first_name": first_name,
            "middle_name": middle_name,
            "last_name": last_name,

            "first_name_normalized":
                self.normalize_patient_name(first_name),

            "middle_name_normalized":
                self.normalize_patient_name(middle_name),

            "last_name_normalized":
                self.normalize_last_name(last_name),

            "birthday": birthday,

            # Optional Firebase account.
            # A patient does NOT need an account.
            "account_uid": account_uid,

            "created_by": created_by,
            "created_at": datetime.now(UTC).isoformat()
        }

        self.db.collection(
            self.Doc_Patients
        ).document(patient_id).set(patient_data)

        # Add the new patient to the cached list instead of throwing the
        # whole cache away (which made the next search / list page re-read
        # every patient). If nothing is cached yet, clear it as before.
        cached_patients = self.cache.get("patients_all")
        if cached_patients is not None:
            self.cache.set(
                "patients_all",
                list(cached_patients) + [(patient_id, patient_data)],
                ttl_seconds=self.CACHE_TTL_SECONDS
            )
        else:
            self._invalidate_patients_cache()

        return patient_id
    def _move_account_records(self, source_ref, target_ref):
        for sub_name in (self.Appointment_cliets, "Approve", "Done_procedure",
                            self.TREATMENT_PLAN_SUB, "DeletedApprove"):
            for doc in list(source_ref.collection(sub_name).stream()):
                data = doc.to_dict() or {}
                if "uid" in data:
                    data["uid"] = target_ref.id
                dest = target_ref.collection(sub_name).document(doc.id)
                existing = dest.get()
                if not existing.exists:
                    dest.set(data)  # keeps the same ID
                elif sub_name == self.TREATMENT_PLAN_SUB:
                    old = existing.to_dict() or {}
                    texts = dict.fromkeys([old.get("text", ""), data.get("text", "")])
                    dest.update({
                        "text": "\n\n".join(t for t in texts if t),
                        "visible_to_patient": bool(old.get("visible_to_patient"))
                                                and bool(data.get("visible_to_patient")),
                    })
                doc.reference.delete()
    def merge_patient_accounts(self, source_uid, target_uid):
        """
        Move a walk-in placeholder account's appointment/treatment data into
        the patient's real (logged-in) account, then delete the placeholder.

        Only ever call this with source_uid being a temporary "walkin_*"
        account — never merge two real login accounts automatically.
        """
        source_ref = self.db.collection(self.Customer_Account).document(source_uid)
        target_ref = self.db.collection(self.Customer_Account).document(target_uid)

        self._move_account_records(source_ref, target_ref)

        # NEW: refresh the cached history flag + latest approved date on the
        # target account, since its subcollections just changed. This runs
        # once per merge (a rare event), so a few extra queries here is fine.
        has_approve = any(True for _ in target_ref.collection("Approve").limit(1).stream())
        has_done = any(True for _ in target_ref.collection("Done_procedure").limit(1).stream())

        latest_accepted = None
        latest_sex = ""
        for a in target_ref.collection("Approve").stream():
            a_data = a.to_dict()
            accepted_at = a_data.get("accepted_at", "")
            if accepted_at and (latest_accepted is None or accepted_at > latest_accepted):
                latest_accepted = accepted_at
                latest_sex = a_data.get("Sex", "")

        account_update = {
            "has_history": has_approve or has_done,
            "last_approved_at": latest_accepted or ""
        }
        if latest_sex:
            account_update["last_sex"] = latest_sex
        # Phase 2: carry contact / sex / civil status over, only into fields
        # the target account has blank.
        self._merge_identity_fill(source_ref, target_ref, account_update)
        target_ref.update(account_update)

        source_ref.delete()
        self._invalidate_financial_cache()
        self._invalidate_accounts_cache()
        self._invalidate_patients_cache()
        print(f"✅ Merged walk-in account {source_uid} into {target_uid} and removed the placeholder.")


    def get_or_create_patient(
        self,
        first_name,
        middle_name,
        last_name,
        birthday="",
        account_uid=None,
        created_by="system"
    ):
        """
        Find an existing patient first.

        If the patient does not exist, create a new Patient ID.
        """

        existing_patient = self.find_patient(
            first_name=first_name,
            middle_name=middle_name,
            last_name=last_name,
            birthday=birthday
        )

        if existing_patient:
            patient_id = existing_patient["patient_id"]

            # Link Firebase account if one is now available
            # and the patient doesn't already have one.
            if account_uid and not existing_patient.get("account_uid"):
                self.db.collection(
                    self.Doc_Patients
                ).document(patient_id).update({
                    "account_uid": account_uid
                })
                self._invalidate_patients_cache()

            return patient_id

        return self.create_patient(
            first_name=first_name,
            middle_name=middle_name,
            last_name=last_name,
            birthday=birthday,
            account_uid=account_uid,
            created_by=created_by
        )

    def _claim_patient_record(self, patient_id, uid, first_name, middle_name,
                              last_name, birthday, created_by):
        """
        Called when a signed-in patient books. Links the patient record to this
        account only if no other real account holds it. Returns the patient ID
        the appointment should use.
        """
        patients = self.db.collection(self.Doc_Patients)
        patient_ref = patients.document(patient_id)
        patient_doc = patient_ref.get()
        if not patient_doc.exists:
            return patient_id

        old_uid = (patient_doc.to_dict() or {}).get("account_uid") or ""
        if old_uid == uid:
            return patient_id

        walk_in = old_uid.startswith("walkin_")
        if old_uid and not walk_in and self.db.collection(
                self.Customer_Account).document(old_uid).get().exists:
            # Another account owns this record: never take it over. Use this
            # account's own record for the name, so the admin can check both
            # and merge them if they really are the same person.
            first = self.normalize_patient_name(first_name)
            last = self.normalize_last_name(last_name)
            born = str(birthday or "").strip()
            for doc in patients.where(filter=FieldFilter("account_uid", "==", uid)).stream():
                data = doc.to_dict() or {}
                stored_born = str(data.get("birthday", "") or "").strip()
                if (data.get("first_name_normalized") == first
                        and self.normalize_last_name(data.get("last_name_normalized")) == last
                        and not self.suffixes_conflict(last_name, data.get("last_name", ""))
                        and not (born and stored_born and born != stored_born)):
                    return doc.id
            return self.create_patient(
                first_name=first_name, middle_name=middle_name,
                last_name=last_name, birthday=birthday,
                account_uid=uid, created_by=created_by)

        if walk_in:
            self.merge_patient_accounts(old_uid, uid)
        patient_ref.update({"account_uid": uid})
        self._invalidate_patients_cache()
        return patient_id

    def _is_admin(self):
        return bool(session.get('admin_logged_in'))

    def _is_owner_or_admin(self, uid):
        return self._is_admin() or (bool(uid) and session.get('uid') == uid)

    def _setup_csrf(self):
        self.app.config["WTF_CSRF_TIME_LIMIT"] = None
        self.csrf = CSRFProtect(self.app)
        @self.app.context_processor
        def inject_google_client_id():
            return {"google_client_id": self.CLIENT_ID}

        @self.app.context_processor
        def inject_is_staff():
            # Only decides whether to SHOW the Admin Dashboard shortcut.
            # The dashboard itself still requires the admin sign-in.
            # Requires a homepage login (uid) with a staff email.
            # An admin session on its own does not count.
            email = str(session.get("email") or "").strip().lower()
            staff = self.ADMIN_EMAILS | self.DEVELOPER_EMAILS | self.DENTIST_EMAILS
            is_staff = bool(session.get("uid")) and email in staff
            return {"is_staff": is_staff,
                    "staff_role": self.role_for_email(email) if is_staff else ""}

        @self.app.context_processor
        def inject_firebase_config():
            return {"firebase_config": {
                "apiKey": os.getenv("FIREBASE_API_KEY"),
                "authDomain": os.getenv("FIREBASE_AUTH_DOMAIN"),
                "projectId": os.getenv("FIREBASE_PROJECT_ID"),
                "storageBucket": os.getenv("FIREBASE_STORAGE_BUCKET"),
                "messagingSenderId": os.getenv("FIREBASE_MESSAGING_SENDER_ID"),
                "appId": os.getenv("FIREBASE_APP_ID"),
            }}

        @self.app.errorhandler(CSRFError)
        def handle_csrf(e):
            if request.headers.get("X-CSRFToken") or request.headers.get("X-Requested-With"):
                return jsonify({"success": False, "message": "Session expired. Please refresh the page."}), 400
            return render_template("error.html", message="Your session expired. Please go back, refresh the page and try again."), 400

    def _verify_paymongo_signature(self):
        if not self.PAYMONGO_WEBHOOK_SECRET:
            return False
        header = request.headers.get("Paymongo-Signature", "")
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        timestamp = parts.get("t", "")
        provided = parts.get("li") or parts.get("te") or ""
        signed = f"{timestamp}.{request.get_data(as_text=True)}".encode()
        expected = hmac.new(self.PAYMONGO_WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest()
        return bool(timestamp and provided) and hmac.compare_digest(expected, provided)
    
    def _setup_paymongo(self):
        self.pay_mongo_secret_key = os.getenv("PAYMONGO_SECRET_KEY", "")
        self.pay_mongo_public_key = os.getenv("PAYMONGO_PUBLIC_KEY", "")
        self.PAYMONGO_WEBHOOK_SECRET = os.getenv("PAYMONGO_WEBHOOK_SECRET", "")

    # Staff (admin / developer / dentist) sessions end after this much real
    # inactivity. Background polling (message badge, counters) does not count.
    ADMIN_IDLE_LIMIT = timedelta(hours=1)

    # A patient counts as "online" if their last heartbeat is this recent.
    ONLINE_THRESHOLD_SECONDS = 90   # heartbeats now arrive about once a minute

    # Small script added to every signed-in admin page. It tells the server when
    # the person is actually using the page (mouse, keyboard, touch, scroll) and
    # signs them out after an hour with none, even if the page is left open.
    ADMIN_IDLE_JS = r"""(function(){
var LIMIT=3600000,PING=60000,KEY='adminLastInput',last=Date.now(),lastPing=0,lastMark=0;
function csrf(){var m=document.querySelector('meta[name="csrf-token"]');return m?m.content:'';}
function shared(){try{return Number(localStorage.getItem(KEY))||0;}catch(e){return 0;}}
function out(){location.replace('/logoutadmin?reason=idle');}
function ping(){
lastPing=Date.now();
fetch('/admin/keepalive',{method:'POST',credentials:'same-origin',headers:{'X-CSRFToken':csrf(),'X-Admin-Activity':'1','X-Requested-With':'fetch'}})
.then(function(r){if(r.status===401)out();}).catch(function(){});
}
function mark(){
var now=Date.now();
if(now-lastMark<1000)return;
lastMark=now;last=now;
try{localStorage.setItem(KEY,String(now));}catch(e){}
if(now-lastPing>PING)ping();
}
function check(){if(Date.now()-Math.max(last,shared())>=LIMIT)out();}
['mousemove','mousedown','keydown','wheel','touchstart','scroll'].forEach(function(t){window.addEventListener(t,mark,{passive:true,capture:true});});
setInterval(check,15000);
document.addEventListener('visibilitychange',function(){if(!document.hidden)check();});
})();"""

    # Shown for a moment on sign-out. It tells Google not to silently sign the
    # same account straight back in, so the next visit needs a real login.
    ADMIN_LOGOUT_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Signing out</title>
<style>html,body{height:100%;margin:0}body{display:grid;place-items:center;font-family:system-ui,Segoe UI,Arial,sans-serif;background:#eef4ff;color:#0d47a1;font-weight:600}</style>
<noscript><meta http-equiv="refresh" content="0;url={{ login_url }}"></noscript>
</head><body><p>Signing you out...</p>
<script src="https://accounts.google.com/gsi/client"></script>
<script>
(function(){var u={{ login_url|tojson }},d=false;
function go(){if(d)return;d=true;location.replace(u);}
window.addEventListener('load',function(){try{google.accounts.id.disableAutoSelect();}catch(e){}setTimeout(go,150);});
setTimeout(go,3000);})();
</script></body></html>"""

    def _revoke_admin_sid(self, sid):
        """Remember a signed-out staff session so its cookie cannot be reused."""
        if not sid:
            return
        now = datetime.now(UTC)
        self._revoked_admin_sids[sid] = now
        cutoff = now - timedelta(hours=3)
        for k in [k for k, t in self._revoked_admin_sids.items() if t < cutoff]:
            self._revoked_admin_sids.pop(k, None)

    def _is_admin_activity(self):
        """True when this request means the person is really using the panel."""
        h = request.headers
        if h.get("X-Background"):
            return False
        if h.get("X-Admin-Activity"):
            return True
        if request.method != "GET":
            return True
        if h.get("X-Requested-With"):
            return False
        return "text/html" in h.get("Accept", "")

    def _setup_session(self):
        self._revoked_admin_sids = {}

        @self.app.before_request
        def refresh_session():
            # Skip static files (css, js, images) - no need to touch session
            if request.endpoint == 'static':
                return

            session.permanent = True

            if not session.get('admin_logged_in') or request.path == "/logoutadmin":
                return

            reason = ""
            sid = session.get('admin_sid')
            if sid and sid in self._revoked_admin_sids:
                reason = "revoked"
            else:
                last_activity = session.get('admin_last_activity')
                if last_activity:
                    try:
                        last_active = datetime.fromisoformat(last_activity)
                        if datetime.now(UTC) - last_active > self.ADMIN_IDLE_LIMIT:
                            reason = "idle"
                    except (ValueError, TypeError):
                        reason = "revoked"

            if reason:
                session.clear()
                if request.path == "/admin_login":
                    return
                if request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
                    return redirect(url_for("logoutadmin", reason=reason))
                return jsonify({
                    "success": False,
                    "expired": True,
                    "message": "Admin session ended. Please log in again."
                }), 401

            # Only real use of the panel pushes the timeout back. Background
            # polling must not, or an idle page would stay signed in forever.
            if self._is_admin_activity():
                session['admin_last_activity'] = datetime.now(UTC).isoformat()

        @self.app.after_request
        def add_admin_idle_script(response):
            try:
                if (
                    request.method == "GET"
                    and response.status_code == 200
                    and response.mimetype == "text/html"
                    and not response.direct_passthrough
                    and session.get('admin_logged_in')
                    and request.path.startswith("/admin")
                    and request.path != "/admin_login"
                ):
                    body = response.get_data(as_text=True)
                    i = body.rfind("</body>")
                    if i != -1 and "data-admin-idle" not in body:
                        tag = "<script data-admin-idle>" + self.ADMIN_IDLE_JS + "</script>"
                        response.set_data(body[:i] + tag + body[i:])
            except Exception as e:
                print("ADMIN IDLE SCRIPT skipped:", e)
            return response

    def _setup_error_handlers(self):
        @self.app.errorhandler(404)
        def handle_404(e):
            if request.path.startswith("/admin"):
                return jsonify({"success": False, "message": "Not found"}), 404
            return render_template("error.html", message="Page not found"), 404

        @self.app.errorhandler(500)
        def handle_500(e):
            if request.path.startswith("/admin"):
                return jsonify({"success": False, "message": "Something went wrong"}), 500
            return render_template("error.html", message="Something went wrong. Please try again."), 500
        
    def _setup_security_headers(self):
        csp = "; ".join([# noqa: FLY002
            "default-src 'self'",
            "script-src 'self' 'unsafe-inline' https://accounts.google.com https://www.gstatic.com",
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://accounts.google.com",
            "font-src 'self' https://fonts.gstatic.com",
            "img-src 'self' data: blob: https:",
            "connect-src 'self' https://accounts.google.com https://identitytoolkit.googleapis.com https://securetoken.googleapis.com",
            "frame-src https://accounts.google.com https://www.google.com",
            "frame-ancestors 'none'",
            "object-src 'none'",
            "base-uri 'self'",
        ])

        @self.app.after_request
        def add_security_headers(response):
            response.headers["Content-Security-Policy"] = csp
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            if request.endpoint != "static":
                response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
                response.headers["Pragma"] = "no-cache"
            if response.mimetype == "text/html" and not response.direct_passthrough:
                response.set_data(strip_comments(response.get_data(as_text=True)))
            return response


    # ------------------------------------------------------------------
    # ACTIVITY LOG
    #
    # A read-only record of what the admin / dentist did. One small entry per
    # successful admin action, written by a hook, so none of the existing
    # endpoints are touched. Entries are grouped one document per day
    # (ActivityLog/<YYYY-MM-DD>, an "entries" array): reading a day is ONE
    # Firestore read however many things happened, and no composite index is
    # needed. Each day document carries an expire_at timestamp so a Firestore
    # TTL policy on that field can delete old days by itself.
    # Nothing here can block or break an action: every step swallows errors.
    # ------------------------------------------------------------------
    ACTIVITY_RETENTION_DAYS = 365

    # path -> (category, default label). Only POST (and the logout link) are logged.
    ACTIVITY_ROUTES = {
        "/admin/update_patient": ("patients", "Updated patient information"),
        "/admin/delete_patient": ("patients", "Deleted a patient"),
        "/admin/delete_account": ("patients", "Deleted a login account"),
        "/admin/toggle_user_block": ("patients", "Changed account access"),
        "/admin/merge_patients": ("patients", "Merged patient records"),
        "/admin/backup/export": ("patients", "Downloaded a patient data backup"),
        "/admin/backup/import": ("patients", "Restored a patient data backup"),
        "/admin/backup/report": ("patients", "Downloaded a patient records document"),
        "/admin/patient_docx": ("patients", "Downloaded a patient's data document"),
        "/save_dental_record": ("patients", "Saved a dental record"),
        "/admin/assign_dentist": ("appointments", "Assigned a dentist"),
        "/admin/delete_accepted": ("appointments", "Deleted an accepted appointment"),
        "/approve": ("appointments", "Responded to an appointment"),
        "/admin/create_appointment": ("appointments", "Created an appointment"),
        "/admin/reschedule_appointment": ("appointments", "Rescheduled an appointment"),
        "/admin/reminders/contacted": ("appointments", "Marked a follow-up reminder as contacted"),
        "/admin/reminders/book": ("appointments", "Booked a follow-up from Reminders"),
        "/admin/reminders/cancel": ("appointments", "Cancelled a follow-up reminder"),
        "/admin/reminders/contact_number": ("patients", "Added a patient contact number"),
        "/admin/update_treatment_record": ("billing", "Edited a treatment record"),
        "/admin/save_treatment_plan": ("patients", "Saved a treatment plan"),
        "/admin/delete_treatment_record": ("billing", "Deleted a treatment record"),
        "/admin/record_payment": ("billing", "Recorded a payment"),
        "/admin/mark_plan_paid": ("billing", "Marked a plan as paid"),
        "/admin/payment_settings": ("billing", "Updated payment settings"),
        "/admin/settings/dentists/add": ("appointments", "Added a dentist"),
        "/admin/settings/dentists/remove": ("appointments", "Removed a dentist"),
        "/admin/billing_cleanup/apply": ("billing", "Applied billing cleanup"),
        "/admin/block_slot": ("calendar", "Blocked time slots"),
        "/admin/unblock_slot": ("calendar", "Unblocked a day"),
        "/admin/block_range": ("calendar", "Blocked multiple days"),
        "/admin/unblock_range": ("calendar", "Unblocked multiple days"),
        "/admin/mark_past_closed": ("calendar", "Marked past days as closed"),
        "/admin_login": ("security", "Signed in"),
        "/logoutadmin": ("security", "Signed out"),
    }
    # Routes where naming the affected patient is worth one extra document read.
    ACTIVITY_NAME_ROUTES = {
        "/admin/update_patient", "/admin/delete_patient", "/admin/delete_account",
        "/admin/toggle_user_block",
        "/admin/merge_patients", "/save_dental_record", "/admin/assign_dentist",
        "/approve", "/admin/create_appointment", "/admin/reschedule_appointment",
        "/admin/update_treatment_record", "/admin/delete_treatment_record",
        "/admin/save_treatment_plan",
        "/admin/record_payment", "/admin/mark_plan_paid",
        "/admin/patient_docx",
    }

    def role_for_email(self, email):
        """'developer', 'dentist' or 'admin' for a signed-in staff email."""
        email = str(email or "").strip().lower()
        if email in self.DEVELOPER_EMAILS:
            return "developer"
        if email in self.DENTIST_EMAILS:
            return "dentist"
        return "admin"

    def _removed_login_map(self):
        """uid -> when its login was deleted in User Management (kept records only).
        A tiny query (just the removed accounts), cached for a few seconds."""
        cached = self.cache.get("removed_login_uids")
        if cached is not None:
            return cached
        mapping = {}
        try:
            query = self.db.collection(self.Customer_Account).where(
                filter=FieldFilter("login_removed", "==", True)
            )
            for doc in query.stream():
                mapping[doc.id] = str((doc.to_dict() or {}).get("login_removed_at") or "9999")
        except Exception as e:
            print("REMOVED LOGIN LIST skipped:", e)
            return {}
        # delete_account and welcome-back clear this, so one worker can keep it longer.
        one_worker = os.getenv("WEB_CONCURRENCY", "1") == "1"
        self.cache.set("removed_login_uids", mapping, ttl_seconds=1800 if one_worker else 60)
        return mapping

    def _setup_removed_login_guard(self):
        """Sign out a patient whose login was deleted while they were still
        signed in. Anyone who signed in AFTER the deletion is left alone."""

        @self.app.before_request
        def removed_login_guard():
            try:
                uid = session.get("uid")
                if not uid or request.path.startswith("/static"):
                    return
                removed_at = self._removed_login_map().get(uid)
                if not removed_at or removed_at <= str(session.get("signed_in_at") or ""):
                    return
                for k in ("uid", "email", "name", "profile_pic", "pending_patient_match", "signed_in_at"):
                    session.pop(k, None)
                message = "You were signed out because your login was removed by the clinic. You can sign in again anytime."
                if request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
                    flash(message, "error")
                    return redirect(url_for("index"))
                return jsonify({"success": False, "signed_out": True, "message": message}), 401
            except Exception as e:
                print("REMOVED LOGIN GUARD skipped:", e)

    def _setup_activity_log(self):
        from flask import g

        self.Activity_Log = "ActivityLog"

        def actor_from_session():
            return {
                "name": str(session.get("admin_name", "") or "")[:80],
                "email": str(session.get("admin_email", "") or "")[:120],
                "uid": str(session.get("admin_uid", "") or "")[:80],
                # sessions that started before this change have no stored role
                "role": session.get("admin_role") or self.role_for_email(session.get("admin_email")),
            }

        @self.app.before_request
        def activity_before():
            try:
                path = request.path
                if path not in self.ACTIVITY_ROUTES or not session.get("admin_logged_in"):
                    return
                if path == "/logoutadmin":
                    # The session is cleared by the route itself, so log it now.
                    self._activity_record(actor_from_session(), path, "", "", "")
                    return
                if request.method != "POST" or path == "/admin_login":
                    return
                g.activity_actor = actor_from_session()
                g.activity_target = (
                    self._activity_target_name(request.form)
                    if path in self.ACTIVITY_NAME_ROUTES else ""
                )
            except Exception as e:
                print("ACTIVITY LOG (before) skipped:", e)

        @self.app.after_request
        def activity_after(response):
            try:
                path = request.path
                if (
                    request.method == "POST"
                    and path in self.ACTIVITY_ROUTES
                    and path != "/logoutadmin"
                    and response.status_code < 400
                ):
                    if path == "/admin_login":
                        actor = actor_from_session() if session.get("admin_logged_in") else None
                    else:
                        actor = getattr(g, "activity_actor", None)
                    if actor and actor.get("uid") is not None:
                        js = response.get_json(silent=True) if response.is_json else None
                        failed = isinstance(js, dict) and js.get("success") is False
                        if not failed:
                            self._activity_record(
                                actor, path, getattr(g, "activity_target", ""), "", "", js
                            )
            except Exception as e:
                print("ACTIVITY LOG (after) skipped:", e)
            return response

    def _activity_target_name(self, form):
        """Name of the patient an action is about (best effort, max one read)."""
        try:
            def pick(*keys):
                for k in keys:
                    v = (form.get(k) or "").strip()
                    if v:
                        return v
                return ""

            first = pick("first_name", "First_Name", "FirstName")
            last = pick("last_name", "Last_Name", "LastName")
            if first or last:
                return f"{first} {last}".strip()

            uid = pick("uid", "user_id")
            if uid:
                doc = self.db.collection(self.Customer_Account).document(uid).get()
                if doc.exists:
                    d = doc.to_dict() or {}
                    name = d.get("name") or f"{d.get('first_name', '')} {d.get('last_name', '')}"
                    return str(name).strip()

            pid = pick("patient_id", "target_patient_id")
            if pid:
                doc = self.db.collection(self.Doc_Patients).document(pid).get()
                if doc.exists:
                    d = doc.to_dict() or {}
                    return f"{d.get('first_name', '')} {d.get('last_name', '')}".strip()
        except Exception as e:
            print("ACTIVITY LOG name lookup skipped:", e)
        return ""

    def _activity_describe(self, path, form, js):
        """(action label, short detail) for one request."""
        category, action = self.ACTIVITY_ROUTES[path]
        detail = ""

        def f(key):
            return (form.get(key) or "").strip()

        def peso(value):
            return "\u20b1{:,.2f}".format(self.safe_float(value))

        reason = f("reason")
        if path == "/admin/record_payment":
            detail = f"{peso(f('amount'))} via {f('method') or 'Cash'}"
        elif path == "/admin/mark_plan_paid":
            detail = f"Paid in full via {f('method') or 'Cash'}"
        elif path == "/admin/toggle_user_block":
            blocked = f("disabled").lower() == "true"
            action = "Blocked a patient account" if blocked else "Unblocked a patient account"
        elif path == "/approve":
            accepted = f("action").lower() == "accept"
            action = "Accepted an appointment" if accepted else "Declined an appointment"
            if accepted and f("dentist_name"):
                detail = f"Dentist: {f('dentist_name')}"
        elif path == "/admin/assign_dentist":
            detail = f"Dentist: {f('dentist_name')}" if f("dentist_name") else ""
        elif path == "/admin/reschedule_appointment":
            detail = f"New schedule: {f('new_date')} {f('new_time')}".strip()
        elif path == "/admin/create_appointment":
            detail = f"Dentist: {f('dentist_name')}" if f("dentist_name") else ""
        elif path == "/admin/update_treatment_record":
            bits = [f("procedure")]
            if f("tooth"):
                bits[0] = f"{bits[0]} (tooth {f('tooth')})".strip()
            bits.append(f"value {peso(f('value'))}, paid {peso(f('paid'))}")
            detail = " \u00b7 ".join(b for b in bits if b)
        elif path == "/admin/block_slot":
            if f("full_day") == "true":
                action = "Blocked a whole day"
                detail = f("date")
            else:
                times = form.getlist("blocked_times[]")
                detail = f"{f('date')}: {', '.join(times)}" if times else f("date")
        elif path == "/admin/unblock_slot":
            detail = f("date")
        elif path in ("/admin/block_range", "/admin/unblock_range", "/admin/mark_past_closed"):
            detail = f"{f('start_date')} to {f('end_date')}"
        elif path == "/admin/backup/report":
            detail = "Excel" if f("format").lower() == "xlsx" else "Word"
        elif path == "/admin/backup/import":
            detail = str((js or {}).get("detail", "")) if isinstance(js, dict) else ""
        if category == "calendar" and reason:
            detail = f"{detail} \u00b7 Reason: {reason}" if detail else f"Reason: {reason}"
        return action, detail[:240]

    def _activity_record(self, actor, path, target, _unused1="", _unused2="", js=None):
        """Build one entry and write it in the background."""
        try:
            category = self.ACTIVITY_ROUTES[path][0]
            if path in ("/admin_login", "/logoutadmin"):
                action, detail = self.ACTIVITY_ROUTES[path][1], ""
            else:
                action, detail = self._activity_describe(path, request.form, js)
            now = datetime.now(UTC)
            entry = {
                "id": uuid.uuid4().hex[:12],
                "ts": now.isoformat(),
                "day": now.astimezone(PH_TZ).strftime("%Y-%m-%d"),
                "category": category,
                "action": action,
                "detail": detail,
                "target": str(target or "")[:120],
                "actor_name": actor.get("name", ""),
                "actor_email": actor.get("email", ""),
                "actor_uid": actor.get("uid", ""),
                "actor_role": actor.get("role", "") or "admin",
            }
            threading.Thread(target=self._activity_write, args=(entry,), daemon=True).start()
        except Exception as e:
            print("ACTIVITY LOG record skipped:", e)

    def _activity_write(self, entry):
        try:
            day = entry["day"]
            expire = datetime.now(UTC) + timedelta(days=self.ACTIVITY_RETENTION_DAYS + 1)
            self.db.collection(self.Activity_Log).document(day).set(
                {"day": day, "expire_at": expire, "entries": firestore.ArrayUnion([entry])},
                merge=True,
            )
        except Exception as e:
            print("ACTIVITY LOG write failed:", e)

    def admin_activity_log(self):
        """
        Admin only. Entries for a window of days ending at ?end= (default today),
        ?days= long (default 14, max 62). Newest first. One Firestore read per
        day in the window (a missing day still costs one), no index needed.
        """
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            today = datetime.now(PH_TZ).date()
            end_raw = request.args.get("end", "").strip()
            try:
                end = datetime.strptime(end_raw, "%Y-%m-%d").date() if end_raw else today
            except ValueError:
                end = today
            end = min(end, today)
            try:
                days = int(request.args.get("days", "14"))
            except ValueError:
                days = 14
            days = max(1, min(days, 62))

            oldest = today - timedelta(days=self.ACTIVITY_RETENTION_DAYS)
            start = max(end - timedelta(days=days - 1), oldest)

            entries = []
            if start <= end:
                col = self.db.collection(self.Activity_Log)
                refs = [
                    col.document((start + timedelta(days=i)).strftime("%Y-%m-%d"))
                    for i in range((end - start).days + 1)
                ]
                keys = ("id", "ts", "category", "action", "detail", "target",
                        "actor_name", "actor_email", "actor_role")
                for snap in self.db.get_all(refs):
                    if not snap.exists:
                        continue
                    for e in (snap.to_dict() or {}).get("entries", []):
                        if isinstance(e, dict):
                            row = {k: e.get(k, "") for k in keys}
                            if not row["actor_role"]:
                                row["actor_role"] = self.role_for_email(row["actor_email"])
                            entries.append(row)
            entries.sort(key=lambda e: e.get("ts", ""), reverse=True)

            next_end = start - timedelta(days=1)
            has_more = next_end >= oldest
            return jsonify({
                "success": True,
                "entries": entries,
                "range_start": start.strftime("%Y-%m-%d"),
                "range_end": end.strftime("%Y-%m-%d"),
                "next_end": next_end.strftime("%Y-%m-%d") if has_more else None,
                "has_more": has_more,
                "retention_days": self.ACTIVITY_RETENTION_DAYS,
            })
        except Exception as e:
            print("ACTIVITY LOG READ ERROR:", e)
            return jsonify({"success": False, "message": "Could not load the activity log."}), 500

    def require_firebase(self):
        """Checks if Firebase is initialized before running a database operation."""
        if self._db is None:
            raise RuntimeError("Firebase is not initialized. Check dentech_key.json")
        
        
    def _get_amount_due(self, patient_uid, procedure):
        """Unpaid amount in pesos for this patient's procedure, or None."""
        target = str(procedure).strip().lower()
        user_ref = self.db.collection(self.Customer_Account).document(str(patient_uid))
        for proc_doc in user_ref.collection("Done_procedure").stream():
            procs = proc_doc.to_dict().get("procedures", [])
            if not isinstance(procs, list):
                continue
            for p in procs:
                if not isinstance(p, dict):
                    continue
                if str(p.get("procedure", "")).strip().lower() != target:
                    continue
                if str(p.get("status", "")).strip().lower() == "paid":
                    return None
                value = self.safe_float(p.get("value", 0))
                paid = self.safe_float(p.get("paid", 0))
                balance = self.safe_float(p.get("balance", 0))
                return balance if balance > 0 else max(value - paid, 0)
        return None
    
    def update_payment_status(self, patient_uid, procedure, paid_centavos=None):

        try:

            print("========================================")
            print("UPDATING PAYMENT STATUS")
            print("PATIENT UID:", patient_uid)
            print("PROCEDURE:", procedure)
            print("========================================")

            # -----------------------------------------------------
            # FIND PATIENT
            # -----------------------------------------------------

            user_ref = (
                self.db
                .collection(self.Customer_Account)
                .document(str(patient_uid))
            )

            user_doc = user_ref.get()

            print("PATIENT DOCUMENT PATH:", user_ref.path)
            print("PATIENT EXISTS:", user_doc.exists)

            if not user_doc.exists:

                print("❌ PATIENT NOT FOUND")
                print("UID:", patient_uid)

                return False

            # -----------------------------------------------------
            # GET DONE PROCEDURES
            # -----------------------------------------------------

            done_ref = user_ref.collection("Done_procedure")

            done_procedures = list(
                done_ref.stream()
            )

            print(
                "DONE PROCEDURE DOCUMENT COUNT:",
                len(done_procedures)
            )

            if not done_procedures:

                print("❌ NO Done_procedure DOCUMENTS FOUND")

                return False

            # -----------------------------------------------------
            # SEARCH PROCEDURES
            # -----------------------------------------------------

            target_procedure = str(
                procedure
            ).strip().lower()

            print(
                "TARGET PROCEDURE:",
                repr(target_procedure)
            )

            for proc_doc in done_procedures:

                proc_data = proc_doc.to_dict()

                print("----------------------------------------")
                print(
                    "DOCUMENT:",
                    proc_doc.id
                )

                print(
                    "DOCUMENT DATA:",
                    proc_data
                )

                procedures = proc_data.get(
                    "procedures",
                    []
                )

                print(
                    "PROCEDURES:",
                    procedures
                )

                # Make sure procedures is a list
                if not isinstance(procedures, list):

                    print(
                        "❌ 'procedures' is not a list"
                    )

                    continue

                for index, p in enumerate(procedures):

                    if not isinstance(p, dict):

                        print(
                            "❌ PROCEDURE ITEM IS NOT A DICT:",
                            p
                        )

                        continue

                    current_procedure = str(
                        p.get(
                            "procedure",
                            ""
                        )
                    ).strip().lower()

                    current_status = str(
                        p.get(
                            "status",
                            ""
                        )
                    ).strip()

                    print("----------------------------------------")
                    print(
                        "INDEX:",
                        index
                    )

                    print(
                        "STORED PROCEDURE:",
                        repr(current_procedure)
                    )

                    print(
                        "PAYMENT PROCEDURE:",
                        repr(target_procedure)
                    )

                    print(
                        "CURRENT STATUS:",
                        repr(current_status)
                    )

                    # -------------------------------------------------
                    # MATCH
                    # -------------------------------------------------

                    if current_procedure == target_procedure:

                        print("✅ PROCEDURE MATCH FOUND")

                        # Already paid
                        if current_status.lower() == "paid":

                            print(
                                "PROCEDURE IS ALREADY PAID"
                            )

                            return True

                        # -------------------------------------------------
                        # GET VALUE
                        # -------------------------------------------------

                        value = self.safe_float(
                            p.get(
                                "value",
                                0
                            )
                        )
                        
                        old_paid = self.safe_float(p.get("paid", 0))
                        old_balance = self.safe_float(p.get("balance", 0))
                        
                        due = old_balance if old_balance > 0 else max(value - old_paid, 0)
                        if paid_centavos is not None and paid_centavos < int(round(due * 100)):
                            self.app.logger.warning("Payment amount too low for procedure; not marking paid")
                            return False
                        
                        print(
                            "PROCEDURE VALUE:",
                            value
                        )

                        # Phase 3: remember the row as it was before it is marked paid.
                        agg_old_row = dict(p)

                        # -------------------------------------------------
                        # UPDATE PROCEDURE
                        # -------------------------------------------------

                        procedures[index]["status"] = "Paid"

                        procedures[index]["paid"] = value

                        procedures[index]["balance"] = 0

                        # -------------------------------------------------
                        # SAVE FIRESTORE
                        # -------------------------------------------------

                        print(
                            "SAVING TO FIRESTORE..."
                        )

                        proc_doc.reference.update({

                            "procedures": procedures,

                            "has_unpaid": self._agg_has_unpaid(procedures),

                            "updated_at":
                                firestore.SERVER_TIMESTAMP

                        })
                        # NEW: incrementally update cached financial stats
                        self.db.collection("Stats").document("financial_summary").set({
                            "total_income": firestore.Increment(value - old_paid),
                            "total_outstanding": firestore.Increment(-old_balance),
                            "unpaid_procedures": firestore.Increment(-1)
                        }, merge=True)
                        # Phase 3: keep the daily aggregates in step (never raises).
                        self._agg_apply_rows(add=[procedures[index]], remove=[agg_old_row])
                        
                        print("========================================")
                        print("✅ PAYMENT UPDATED SUCCESSFULLY")
                        print("DOCUMENT:", proc_doc.id)
                        print("PROCEDURE:", current_procedure)
                        print("STATUS: Paid")
                        print("PAID:", value)
                        print("BALANCE: 0")
                        print("========================================")

                        return True

            # -----------------------------------------------------
            # NO MATCH
            # -----------------------------------------------------

            print("========================================")
            print("❌ NO MATCHING PROCEDURE FOUND")
            print("PATIENT:", patient_uid)
            print("PROCEDURE:", procedure)
            print("========================================")

            return False

        except Exception as e:

            print("========================================")
            print("❌ ERROR UPDATING PAYMENT STATUS")
            print("ERROR:", str(e))
            print("========================================")

            return False

        
    def payment_success(self):

        # =========================================================
        # GET DATA FROM URL
        # =========================================================

        checkout_session_id = session.get(
            "paymongo_checkout_session_id", ""
            )
        
        patient_uid = session.get(
            "paymongo_patient_uid", ""
            )
        
        procedure = session.get(
            "paymongo_procedure", ""
            )

        print("========================================")
        print("PAYMENT SUCCESS")
        print("CHECKOUT SESSION:", checkout_session_id)
        print("PATIENT UID:", patient_uid)
        print("PROCEDURE:", procedure)
        print("========================================")

        # =========================================================
        # CHECK REQUIRED DATA
        # =========================================================

        if not checkout_session_id:

            print(
                "ERROR: CHECKOUT SESSION ID NOT FOUND"
            )

            flash(
                "Payment could not be verified because "
                "the PayMongo checkout session was not found.",
                "error"
            )

            return redirect(
                url_for("index")
            )

        if not patient_uid or not procedure:

            print(
                "ERROR: PATIENT UID OR PROCEDURE MISSING"
            )

            flash(
                "Payment information is incomplete.",
                "error"
            )

            return redirect(
                url_for("index")
            )

        try:

            # =====================================================
            # PAYMONGO AUTHENTICATION
            # =====================================================

            auth = base64.b64encode(
                f"{self.pay_mongo_secret_key}:".encode()
            ).decode()

            headers = {
                "accept": "application/json",
                "authorization": f"Basic {auth}"
            }

            # =====================================================
            # GET CHECKOUT SESSION
            # =====================================================

            url = (
                "https://api.paymongo.com/v1/"
                f"checkout_sessions/"
                f"{checkout_session_id}"
            )

            r = requests.get(
                url,
                headers=headers,
                timeout=30
            )

            print(
                "PAYMONGO HTTP STATUS:",
                r.status_code
            )

            print(
                "PAYMONGO RESPONSE:",
                r.text
            )

            if r.status_code != 200:

                flash(
                    "Unable to verify payment with PayMongo.",
                    "error"
                )

                return redirect(
                    url_for("index")
                )

            result = r.json()

            session_data = (
                result
                .get("data", {})
                .get("attributes", {})
            )

            # =====================================================
            # CHECK PAYMENTS
            # =====================================================

            payments = session_data.get(
                "payments",
                []
            )

            payment_paid = False
            paid_centavos = 0

            for payment in payments:

                payment_attributes = (
                    payment.get(
                        "attributes",
                        {}
                    )
                )

                payment_status = str(
                    payment_attributes.get(
                        "status",
                        ""
                    )
                ).lower().strip()

                print(
                    "PAYMENT ID:",
                    payment.get("id")
                )

                print(
                    "PAYMENT STATUS:",
                    payment_status
                )

                if payment_status == "paid":

                    payment_paid = True
                    paid_centavos = int(payment_attributes.get("amount", 0))

                    break

            # =====================================================
            # PAYMENT SUCCESSFUL
            # =====================================================

            if payment_paid:

                print("========================================")
                print("PAYMENT CONFIRMED AS PAID")
                print("PATIENT UID:", patient_uid)
                print("PROCEDURE:", procedure)
                print("========================================")
                
                
                updated = self.update_payment_status(
                    patient_uid,
                    procedure,
                    paid_centavos)

                if updated:

                    print(
                        "FIRESTORE PAYMENT STATUS UPDATED"
                    )

                    flash(
                        "Payment successful! "
                        "Your payment status is now Paid.",
                        "success"
                    )

                    # Clear temporary payment session data
                    session.pop(
                        "paymongo_checkout_session_id",
                        None
                    )

                    session.pop(
                        "paymongo_patient_uid",
                        None
                    )

                    session.pop(
                        "paymongo_procedure",
                        None
                    )

                else:

                    print(
                        "PAYMENT WAS PAID BUT FIRESTORE "
                        "UPDATE FAILED"
                    )

                    flash(
                        "Payment was successful, but "
                        "the dental record could not be updated.",
                        "warning"
                    )

            else:

                print(
                    "PAYMENT NOT CONFIRMED AS PAID"
                )

                flash(
                    "PayMongo has not confirmed the payment yet.",
                    "info"
                )

        except Exception as e:

            print("========================================")
            print("ERROR VERIFYING PAYMENT:")
            print(str(e))
            print("========================================")

            flash(
                "Could not verify payment status.",
                "error"
            )

        return redirect(
            url_for("index")
        )


    def online_payment_disabled(self):
        """Replaces the PayMongo routes. POST (the old create-payment call)
        gets 410 Gone; the browser redirects PayMongo used to send people back
        to just land on the home page with a short notice."""
        if request.method == "POST":
            return jsonify({
                "success": False,
                "message": "Online payment through the app has been discontinued. Please use the payment details under Payments, or pay at the clinic."
            }), 410
        flash("Online payment through the app is no longer available. Please use the payment details under Payments.", "error")
        return redirect(url_for("index"))

    def paymongo_webhook_disabled(self):
        # Acknowledge (200) so PayMongo stops retrying, but do nothing with it.
        print("PAYMONGO WEBHOOK RECEIVED AFTER DISCONTINUATION (ignored)")
        return "", 200

    def payment_cancel(self):
        flash("Payment was cancelled or expired.", "error")
        return redirect(url_for("index"))
    
    

    def paymongo_webhook(self):
        
        if not self._verify_paymongo_signature():
            return "", 400

        try:

            print("========================================")
            print("PAYMONGO WEBHOOK RECEIVED")
            print("========================================")

            event = request.json

            print("FULL WEBHOOK DATA:")
            print(event)

            # ============================================
            # GET EVENT ATTRIBUTES
            # ============================================

            attributes = (
                event
                .get("data", {})
                .get("attributes", {})
            )

            event_type = attributes.get(
                "type",
                ""
            )

            print("EVENT TYPE:", event_type)

            # ============================================
            # PAYMONGO SUCCESSFUL PAYMENT
            # ============================================

            if event_type == "checkout_session.payment.paid":

                session_data = (
                    attributes
                    .get("data", {})
                )

                session_attrs = (
                    session_data
                    .get("attributes", {})
                )

                # ========================================
                # GET METADATA
                # ========================================

                metadata = (
                    session_attrs
                    .get("metadata", {})
                )

                patient_uid = str(
                    metadata.get(
                        "patient_uid",
                        ""
                    )
                ).strip()

                procedure = str(
                    metadata.get(
                        "procedure",
                        ""
                    )
                ).strip()

                print("========================================")
                print("PAYMENT SUCCESSFUL")
                print("PATIENT UID:", patient_uid)
                print("PROCEDURE:", procedure)
                print("========================================")

                # ========================================
                # VALIDATE DATA
                # ========================================

                if not patient_uid:

                    print(
                        "ERROR: PATIENT UID IS MISSING"
                    )

                    return "", 200

                if not procedure:

                    print(
                        "ERROR: PROCEDURE IS MISSING"
                    )

                    return "", 200

                # ========================================
                # UPDATE FIRESTORE
                # ========================================

                payments = session_attrs.get("payments", [])
                paid_centavos = sum(
                    int(p.get("attributes", {}).get("amount", 0)) for p in payments
                )

                updated = self.update_payment_status(patient_uid, procedure, paid_centavos)

                if updated:

                    print("========================================")
                    print("FIRESTORE PAYMENT UPDATE SUCCESSFUL")
                    print("PATIENT UID:", patient_uid)
                    print("PROCEDURE:", procedure)
                    print("STATUS: Paid")
                    print("BALANCE: 0")
                    print("========================================")

                else:

                    print("========================================")
                    print("FIRESTORE UPDATE FAILED")
                    print("NO MATCHING UNPAID PROCEDURE FOUND")
                    print("PATIENT UID:", patient_uid)
                    print("PROCEDURE:", procedure)
                    print("========================================")

            else:

                print(
                    "IGNORED WEBHOOK EVENT:",
                    event_type
                )

        except Exception as e:

            print("========================================")
            print("PAYMONGO WEBHOOK ERROR")
            print(str(e))
            print("========================================")

        # Always tell PayMongo we received the webhook
        return "", 200




    
    def create_gcash_payment(self):
        try:

            data = request.json


            procedure = str(
                data.get("procedure", "")
            ).strip()

            patient_uid = str(
                data.get("uid", "")
            ).strip()

            print("========================================")
            print("CREATING GCASH PAYMENT")
            print("PATIENT UID:", patient_uid)
            print("PROCEDURE:", procedure)
            print("========================================")

            # =====================================================
            # VALIDATION
            # =====================================================

            if not patient_uid:
                return {"error": "Patient UID is required"}

            if not procedure:
                return {"error": "Procedure is required"}

            
            if not self._is_owner_or_admin(patient_uid):
                return {"error": "Unauthorized"}, 403
            
            due = self._get_amount_due(patient_uid, procedure)
            if not due or due <= 0:
                return {"error": "No unpaid balance found for this procedure"}, 400
            amount = int(round(due * 100))

            # =====================================================
            # PATIENT INFORMATION
            # =====================================================

            patient_email = session.get(
                "email",
                "patient@example.com"
            )

            patient_name = session.get(
                "name",
                "Dental Patient"
            )

            # =====================================================
            # PAYMENT URL
            # =====================================================

            base_url = request.host_url.rstrip("/")

            success_url = f"{base_url}/payment-success"

            cancel_url = (
                f"{base_url}/payment-cancel"
            )

            # =====================================================
            # PAYMONGO AUTHENTICATION
            # =====================================================

            auth = base64.b64encode(
                f"{self.pay_mongo_secret_key}:".encode()
            ).decode()

            headers = {
                "accept": "application/json",
                "content-type": "application/json",
                "authorization": f"Basic {auth}"
            }

            # =====================================================
            # PAYMONGO DATA
            # =====================================================

            payload = {
                "data": {
                    "attributes": {

                        "billing": {
                            "name": patient_name,
                            "email": patient_email
                        },

                        "line_items": [
                            {
                                "currency": "PHP",
                                "amount": amount,
                                "name": procedure,
                                "quantity": 1
                            }
                        ],

                        "payment_method_types": [
                            "qrph"
                        ],

                        "success_url": success_url,

                        "cancel_url": cancel_url,

                        "metadata": {
                            "patient_uid": patient_uid,
                            "procedure": procedure
                        }
                    }
                }
            }

            # =====================================================
            # CREATE PAYMONGO CHECKOUT
            # =====================================================

            r = requests.post(
                "https://api.paymongo.com/v1/checkout_sessions",
                headers=headers,
                json=payload,
                timeout=30
            )

            result = r.json()

            print("PAYMONGO HTTP STATUS:", r.status_code)
            print("PAYMONGO RESPONSE:")
            print(result)

            # =====================================================
            # CHECK RESPONSE
            # =====================================================

            if r.status_code not in (200, 201):

                return {
                    "error": (
                        result
                        .get("errors", [{}])[0]
                        .get(
                            "detail",
                            "Failed to create payment session"
                        )
                    )
                }

            if "data" not in result:

                return {
                    "error": "PayMongo did not return a checkout session"
                }

            # =====================================================
            # GET CHECKOUT SESSION ID
            # =====================================================

            checkout_session_id = result["data"].get("id")

            checkout_url = (
                result["data"]
                .get("attributes", {})
                .get("checkout_url")
            )

            print("========================================")
            print("CHECKOUT SESSION CREATED")
            print("CHECKOUT SESSION ID:", checkout_session_id)
            print("CHECKOUT URL:", checkout_url)
            print("========================================")

            if not checkout_session_id:
                return {
                    "error": "Checkout session ID was not returned"
                }

            if not checkout_url:
                return {
                    "error": "Checkout URL was not returned"
                }

            # =====================================================
            # SAVE CHECKOUT SESSION ID
            # =====================================================

            session["paymongo_checkout_session_id"] = (
                checkout_session_id
            )

            session["paymongo_patient_uid"] = patient_uid

            session["paymongo_procedure"] = procedure

            session.modified = True

            print(
                "PAYMONGO SESSION ID SAVED:",
                checkout_session_id
            )

            # =====================================================
            # RETURN CHECKOUT URL
            # =====================================================

            return {
                "checkout_url": checkout_url,
                "checkout_session_id": checkout_session_id
            }

        except Exception as e:

            print("========================================")
            print("CREATE GCASH PAYMENT ERROR:")
            print(str(e))
            print("========================================")

            return {
                "error": "Something went wrong. Please try again."
            }
    def refresh_session(self):
        session.permanent = True
        session.modified = True
    

    def _get_profile_pic(self, uid, email):
        """
        The logged-in visitor's profile_pic for the public pages.

        Was: a Customer_Account query on EVERY page view (and a second,
        identical query whenever the first came back empty). Now: asked once
        per login session and remembered in the session. The session value is
        dropped on login (so one user's picture is never shown to the next)
        and replaced when a new picture is uploaded; logout clears it.
        """
        if not (uid and email):
            return ''
        if 'profile_pic' in session:
            return session.get('profile_pic') or ''
        user_query = self.db.collection(self.Customer_Account).where(filter=FieldFilter("email", "==", email)).get()
        profile_pic = ''
        if user_query:
            profile_pic = user_query[0].to_dict().get('profile_pic', '') or ''
        session['profile_pic'] = profile_pic
        return profile_pic

    def index(self):
        uid = session.get('uid', '')
        name = session.get('name', 'Guest')
        email = session.get('email', '')
        profile_pic = ''
    
        profile_pic = self._get_profile_pic(uid, email)
    
        # Read, don't pop: link_patient_account() must still find the pending
        # match when the patient presses Yes / No on the card. It removes it.
        pending_match = session.get('pending_patient_match')
        return render_template("index.html", uid=uid, name=name, email=email,
                            profile_pic=profile_pic, pending_match=pending_match)
    
    
    

    def google_index(self):
        uid = session.get ('uid', '')
        name = session.get('name', 'Guest')
        email = session.get('email', '')
        profile_pic = ''
    
        profile_pic = self._get_profile_pic(uid, email)
    
        # Read, don't pop: link_patient_account() must still find the pending
        # match when the patient presses Yes / No on the card. It removes it.
        pending_match = session.get('pending_patient_match')
        return render_template("index.html", uid=uid, name=name, email=email,
                            profile_pic=profile_pic, pending_match=pending_match)
    
    

    def login_manual(self):
        email = bleach.clean(request.form.get("email", "").strip())
        password = request.form.get("Password", "")

        # Verify credentials with Firebase Auth REST API
        resp = requests.post(
            "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=" + self.firebase_api_key,
            json={
                "email": email,
                "password": password,
                "returnSecureToken": True
            }
        )

        if resp.status_code != 200:
            error_msg = "Incorrect email or password."
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({"success": False, "message": error_msg}), 401
            flash(error_msg, "error")
            return redirect(url_for("index"))

        data = resp.json()

        # Get the ID token returned after successful sign-in
        id_token = data["idToken"]

        # Look up the user's account information
        lookup_resp = requests.post(
            f"https://identitytoolkit.googleapis.com/v1/accounts:lookup?key={self.firebase_api_key}",
            json={
                "idToken": id_token
            }
        )

        if lookup_resp.status_code != 200:
            error_msg = "Unable to verify your account."
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({"success": False, "message": error_msg}), 401
            flash(error_msg, "error")
            return redirect(url_for("index"))

        lookup_data = lookup_resp.json()

        verified = lookup_data["users"][0]["emailVerified"]

        if not verified:
            error_msg = "Please verify your email first."
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({"success": False, "message": error_msg}), 401
            flash(error_msg, "error")
            return redirect(url_for("index"))

        uid = lookup_data["users"][0]["localId"]

        # Get user data from Firestore
        user_doc = self.db.collection(self.Customer_Account).document(uid).get()
        user_data = user_doc.to_dict() if user_doc.exists else {}

        if user_data.get("disabled"):
            error_msg = "Your account has been disabled by the administrator. Please contact the clinic for assistance."
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({"success": False, "message": error_msg}), 403
            flash(error_msg, "error")
            return redirect(url_for("index"))

        session["name"] = user_data.get("firstname", "")
        session["email"] = email
        session["uid"] = uid
        session["signed_in_at"] = datetime.now(UTC).isoformat()
        session.pop("profile_pic", None)  # never carry a previous login's picture over

        # Email is verified at this point. If their login was deleted in
        # User Management, reconnect them to the patient records kept.
        self._welcome_back_account(uid, email)
        user_doc = self.db.collection(self.Customer_Account).document(uid).get()
        user_data = user_doc.to_dict() if user_doc.exists else user_data
        
        # Set last_active immediately on login for real-time presence
        try:
            self.db.collection(self.Customer_Account).document(uid).update({
                "last_active": datetime.now(UTC).isoformat()
            })
        except Exception:
            pass
        
        self.maybe_flag_patient_match(
            uid, 
            user_data.get("firstname", ""), 
            user_data.get("lastname", ""),
            user_data.get("middlename", ""),
            user_data.get("birthday", "")
        )

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({
                "success": True,
                "redirect": url_for("index"),
                "name": user_data.get("firstname", "")
            })

        flash(f"Welcome back, {user_data.get('firstname', '')}!", "success")
        return redirect(url_for("index"))


    def login_g_auth(self):
        token = request.form["token"]
        try:
            google_account = id_token.verify_oauth2_token(token, google_requests.Request(), self.CLIENT_ID)
            uid = google_account["sub"]

            account_ref = self.db.collection(self.Customer_Account).document(uid)
            existing_doc = account_ref.get()
            existing_data = existing_doc.to_dict() if existing_doc.exists else {}

            if existing_data.get("disabled"):
                return render_template(
                    "error.html",
                    message="Your account has been disabled by the administrator. Please contact the clinic for assistance."
                )

            session['uid'] = uid
            session['signed_in_at'] = datetime.now(UTC).isoformat()
            session['email'] = google_account["email"]
            session['name'] = google_account.get("name", "User")
            session.pop('profile_pic', None)  # never carry a previous login's picture over

            update_data = {
                "uid": session['uid'],
                "email": session['email'],
                "provider": "google",
                "last_login": datetime.now(UTC).isoformat(),
                "last_active": datetime.now(UTC).isoformat(),
            }
            update_data.update(
                self._resolve_google_name_fields(
                    existing_data, session['name']
                )
            )

            # Default avatar = the picture on their Google account. A picture
            # the patient uploaded themselves (a /static path) is never
            # replaced; a Google one is refreshed on login because Google
            # can change its URL. Patients can still change it any time with
            # UPDATE AVATAR on their profile.
            google_picture = str(google_account.get("picture") or "").strip()
            current_pic = str(existing_data.get("profile_pic") or "").strip()
            if google_picture.startswith("https://") and not existing_data.get("profile_pic_removed") and (
                not current_pic or "googleusercontent.com" in current_pic
            ):
                update_data["profile_pic"] = re.sub(
                    r"=s\d+-c$", "=s256-c", google_picture
                )

            # Only set created_at on the very first login for this account
            if not existing_doc.exists or not existing_data.get("created_at"):
                update_data["created_at"] = datetime.now(UTC).isoformat()

            account_ref.set(update_data, merge=True)

            # If their login was deleted in User Management, reconnect them
            # to the patient records that were kept.
            self._welcome_back_account(
                uid,
                session['email'] if google_account.get("email_verified") else ""
            )
            
            # --- NEW: Try to get identity from appointments first ---
            identity = self.get_identity_from_appointments(session['uid'])
            
            if identity:
                # Use the real name from their appointment form
                self.maybe_flag_patient_match(
                    session['uid'],
                    identity["first_name"],
                    identity["last_name"],
                    identity["middle_name"],
                    identity["birthday"]
                )
            else:
                # Fallback to Google name if they haven't booked yet
                name_parts = session['name'].strip().split(" ", 1)
                guess_first = name_parts[0] if name_parts else ""
                guess_last = name_parts[1] if len(name_parts) > 1 else ""
                self.maybe_flag_patient_match(session['uid'], guess_first, guess_last)
                
            flash(f"Welcome back, {session['name'].split()[0]}!", "success")
            return redirect(url_for("google_index"))
        except ValueError:
            return render_template("error.html", message="Invalid Google token")
        
        
    def sign_up(self):
        try:
            firstname = bleach.clean(request.form["FirstName"].strip())
            lastname = bleach.clean(request.form["LastName"].strip())
            email = bleach.clean(request.form["UserName"].strip())
            contact_number = bleach.clean(request.form["MobileNumber"].strip())
            password = request.form.get("Password", "")

            # Create Firebase Auth user server-side
            try:
                user = auth.create_user(
                    email=email,
                    password=password,
                    display_name=f"{firstname} {lastname}"
                )
                uid = user.uid
            except auth.EmailAlreadyExistsError:
                user = auth.get_user_by_email(email)
                uid = user.uid

            # Sign in to get idToken for sending verification email
            sign_in_resp = requests.post(
                "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=" + self.firebase_api_key,
                json={
                    "email": email,
                    "password": password,
                    "returnSecureToken": True
                }
            )

            id_token = sign_in_resp.json().get("idToken", "")

            # Send verification email via Firebase Auth REST API (requires idToken)
            oob_resp = requests.post(
                "https://identitytoolkit.googleapis.com/v1/accounts:sendOobCode?key=" + self.firebase_api_key,
                json={
                    "requestType": "VERIFY_EMAIL",
                    "idToken": id_token
                }
            )

            if oob_resp.status_code != 200:
                print("Verification email error:", oob_resp.text)

            # Save to Firestore (no password stored - Firebase Auth handles it)
            doc_ref = self.db.collection(self.Customer_Account).document(uid)
            if not doc_ref.get().exists:
                doc_ref.set({
                    "uid": uid,
                    "firstname": firstname,
                    "lastname": lastname,
                    "email": email,
                    "contact_number": contact_number,
                    "provider": "password",
                    "created_at": datetime.now(UTC).isoformat()
                })
                self._invalidate_accounts_cache()

            print("User created:", uid)
            return "OK", 200

        except Exception as e:
            print("Signup error:", e)
            return "Sign-up failed. Please try again.", 500


    def logout(self):
        uid = session.get('uid')
        if uid:
            self._last_heartbeat_write.pop(uid, None)
            try:
                self.db.collection(self.Customer_Account).document(uid).update({
                    "last_logout": datetime.now(UTC).isoformat()
                })
            except Exception:
                pass
        for k in ("uid", "email", "name", "profile_pic", "pending_patient_match"):
            session.pop(k, None)
        flash("You have been logged out.", "success")
        return redirect(url_for("index"))
    
    
    # uid -> when last_active was last written. A heartbeat arriving sooner than
    # HEARTBEAT_MIN_WRITE_SECONDS after the previous write is acknowledged
    # without touching Firestore, so extra tabs and browsers still running the
    # old 10-second script cannot burn the 20,000 writes/day free quota.
    _last_heartbeat_write = {}
    HEARTBEAT_MIN_WRITE_SECONDS = 45

    def heartbeat(self):
        """Update the user's last_active timestamp for presence tracking."""
        if not session.get('uid'):
            return jsonify({"success": False, "message": "Not logged in"}), 401
        
        uid = session['uid']
        beats = self._last_heartbeat_write
        now_ts = datetime.now(UTC).timestamp()
        if now_ts - beats.get(uid, 0) < self.HEARTBEAT_MIN_WRITE_SECONDS:
            return jsonify({"success": True})
        try:
            self.db.collection(self.Customer_Account).document(uid).update({
                "last_active": datetime.now(UTC).isoformat()
            })
            beats[uid] = now_ts
            if len(beats) > 2000:
                for k in [k for k, v in beats.items() if now_ts - v > 300]:
                    beats.pop(k, None)
            return jsonify({"success": True})
        except Exception as e:
            print("HEARTBEAT ERROR:", e)
            return jsonify({"success": False, "message": "Failed to update presence"}), 500

    def go_offline(self):
        """Called by navigator.sendBeacon when a patient closes the tab."""
        uid = session.get('uid')
        if uid:
            # The next heartbeat (the next page) must be allowed to write, or
            # the patient would stay "Offline" until the throttle window ends.
            self._last_heartbeat_write.pop(uid, None)
            try:
                self.db.collection(self.Customer_Account).document(uid).update({
                    "last_logout": datetime.now(UTC).isoformat()
                })
            except Exception as e:
                print("GO OFFLINE ERROR:", e)
        return "", 204

    def admin_presence(self):
        """Live list of online account UIDs. Deliberately NOT cached."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            cutoff = (
                datetime.now(UTC) - timedelta(seconds=self.ONLINE_THRESHOLD_SECONDS)
            ).isoformat()
            query = self.db.collection(self.Customer_Account).where(
                filter=FieldFilter("last_active", ">=", cutoff)
            )
            online = []
            for doc in query.stream():
                d = doc.to_dict() or {}
                last_active = str(d.get("last_active") or "")
                last_logout = str(d.get("last_logout") or "")
                # Logged out after the last ping -> offline
                if last_logout and last_logout >= last_active:
                    continue
                online.append(doc.id)
            return jsonify({"success": True, "online": online})
        except Exception as e:
            print("ADMIN PRESENCE ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong."}), 500
    
    
    def logoutadmin(self):
        self._revoke_admin_sid(session.get("admin_sid"))
        session.clear()
        reason = request.args.get("reason", "")
        if reason == "idle":
            flash("You were signed out after 1 hour of inactivity. Please log in again.", "error")
        elif reason == "revoked":
            flash("Your session ended. Please log in again.", "error")
        else:
            flash("You have been logged out. Please log in again.", "success")
        return render_template_string(
            self.ADMIN_LOGOUT_PAGE, login_url=url_for("adminLogin")
        )

    def admin_keepalive(self):
        """Called by the admin pages while the person is actually using them."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "expired": True}), 401
        return jsonify({"success": True})
    
    def link_patient_account(self):
        if not session.get('uid'):
            return jsonify({"success": False, "message": "Not logged in"}), 401

        confirm = request.form.get("confirm", "false") == "true"
        match = session.pop('pending_patient_match', None)
        if not match:
            return jsonify({"success": False, "message": "No pending match"}), 400

        if not confirm:
            self.db.collection(self.Customer_Account).document(session['uid']).set(
                {"patient_match_declined": firestore.ArrayUnion([match["patient_id"]])},
                merge=True)
            return jsonify({"success": True, "linked": False})

        uid = session['uid']
        patient_id = match["patient_id"]

        try:
            patient_ref = self.db.collection(self.Doc_Patients).document(patient_id)
            patient_doc = patient_ref.get()
            if not patient_doc.exists:
                return jsonify({"success": False, "message": "Patient record no longer exists"}), 404

            old_account_uid = patient_doc.to_dict().get("account_uid") or ""

            # If the patient's canonical record was tied to a temporary
            # walk-in account, fold that account's real history into the
            # account the patient is actually logged in with.
            if old_account_uid and old_account_uid != uid and old_account_uid.startswith("walkin_"):
                self.merge_patient_accounts(old_account_uid, uid)


            patient_ref.update({"account_uid": uid})
            self._invalidate_patients_cache()

            return jsonify({"success": True, "linked": True})
        except Exception as e:
            print("LINK PATIENT ACCOUNT ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def previous_booking_info(self):
        """
        Patient-side: the logged-in account's most recent
        booking details, so the appointment form can offer
        to fill them in automatically.
        """
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401

        try:
            info = self.get_previous_booking_info(uid)
            if info is not None:
                # The latest medical history answers (non-empty ones only),
                # so the form can fill those in too.
                try:
                    summary = self._latest_appointment_summary(uid) or {}
                    history = summary.get("medical_history") or {}
                    info["MedicalHistory"] = {
                        key: str(history.get(key))
                        for key in self.MEDICAL_HISTORY_KEYS
                        if history.get(key)
                    }
                except Exception as e:
                    print("PREVIOUS BOOKING MEDICAL HISTORY ERROR:", e)
                    info["MedicalHistory"] = {}
            return jsonify({
                "success": True,
                "has_previous": info is not None,
                "info": info or {}
            })
        except Exception as e:
            print("PREVIOUS BOOKING INFO ERROR:", e)
            return jsonify({
                "success": False,
                "message": "Something went wrong. Please try again."
            }), 500

    def p_forms(self):
        return render_template("patientForms.html")
    

    def about_customer(self):
        name = session.get('name', 'Guest')
        email = session.get('email', '')
        profile_pic = ''
        uid = session.get('uid', '')
    
        profile_pic = self._get_profile_pic(uid, email)
    
        return render_template("about.html", name=name, email=email, profile_pic=profile_pic)
    
    
    @booking_locked(lambda self: (flash(self.BOOKING_BUSY_MESSAGE, "error"), redirect(url_for("google_index")))[1])
    def google_bookedCustomer(self):
        uid = session.get('uid')
        email = session.get('email')

        # ---------------------------------------------------------
        # PERSONAL INFORMATION
        # ---------------------------------------------------------

        FirstName = bleach.clean(
            request.form.get("First_Name", "").strip()
        )

        MiddleName = bleach.clean(
            request.form.get("Middle_Name", "").strip()
        )

        LastName = bleach.clean(
            request.form.get("Last_Name", "").strip()
        )
        LastName = self.add_suffix(LastName, request.form.get("Suffix", ""))

        Address = bleach.clean(
            request.form.get("Address", "")
        )

        Nationality = bleach.clean(
            request.form.get("Nationality", "")
        )

        Religion = bleach.clean(
            request.form.get("Religion", "")
        )

        Age = bleach.clean(
            request.form.get("Age", "")
        )

        Sex = bleach.clean(
            request.form.get("Sex", "")
        )

        ContactNumber = bleach.clean(
            request.form.get("Contact_number", "")
        )

        Birthday = bleach.clean(
            request.form.get("Birthday", "").strip()
        )

        Occupation = bleach.clean(
            request.form.get("Occupation", "")
        )

        CivilStatus = bleach.clean(
            request.form.get("Civil_Status", "")
        )

        Service = bleach.clean(
            request.form.get("Service", "")
        )

        UrgencyLevel = bleach.clean(
            request.form.get("Urgency_Level", "")
        )

        appointment_date = bleach.clean(
            request.form.get("appointment_date", "")
        )

        # ---------------------------------------------------------
        # MEDICAL QUESTIONS
        # ---------------------------------------------------------

        q1 = bleach.clean(request.form.get("q1", ""))
        q2 = bleach.clean(request.form.get("q2", ""))
        q3 = bleach.clean(request.form.get("q3", ""))
        q4 = bleach.clean(request.form.get("q4", ""))
        q5 = bleach.clean(request.form.get("q5", ""))
        q6 = bleach.clean(request.form.get("q6", ""))
        q7 = bleach.clean(request.form.get("q7", ""))
        q9 = bleach.clean(request.form.get("q9", ""))

        q2_spec = bleach.clean(
            request.form.get("q2_spec", "")
        )

        q3_spec = bleach.clean(
            request.form.get("q3_spec", "")
        )

        q4_spec = bleach.clean(
            request.form.get("q4_spec", "")
        )

        q5_spec = bleach.clean(
            request.form.get("q5_spec", "")
        )

        q7_spec = bleach.clean(
            request.form.get("q7_spec", "")
        )

        q9_spec = bleach.clean(
            request.form.get("q9_spec", "")
        )

        w_preg = request.form.get("w_preg", "")
        w_nurse = request.form.get("w_nurse", "")
        w_pill = request.form.get("w_pill", "")

        # ---------------------------------------------------------
        # VALIDATE PATIENT
        # ---------------------------------------------------------

        if not FirstName or not LastName:
            flash(
                "First name and last name are required.",
                "error"
            )
            return redirect(url_for("index"))
        
        blocked, block_reason = self.is_slot_blocked(appointment_date, for_patient=True)
        if blocked:
            flash(
                f"Sorry, that date/time is unavailable ({block_reason}). Please choose another slot.",
                "error"
            )
            return redirect(url_for("google_index"))

        if self._slot_is_full(appointment_date, exclude_uid=session.get("uid")):
            flash(self.SLOT_FULL_MESSAGE, "error")
            return redirect(url_for("google_index"))
        

        # ---------------------------------------------------------
        # FIND OR CREATE CANONICAL PATIENT
        # ---------------------------------------------------------
        #
        # The Firebase UID belongs to the account.
        #
        # The Patient ID belongs to the actual patient.
        #
        # They are intentionally separate.
        #

        try:

            patient_id = self.get_or_create_patient(
                first_name=FirstName,
                middle_name=MiddleName,
                last_name=LastName,
                birthday=Birthday,
                account_uid=uid,
                created_by="google_booking"
            )

        except Exception as e:

            print(
                "GOOGLE PATIENT IDENTITY ERROR:",
                e
            )

            flash(
                "There was an error creating the patient record.",
                "error"
            )

            return redirect(url_for("index"))
        
        # Link the record to this account without taking over another account's
        patient_id = self._claim_patient_record(
            patient_id, uid, FirstName, MiddleName, LastName, Birthday,
            "google_booking")

        # ---------------------------------------------------------
        # SAVE APPOINTMENT
        # ---------------------------------------------------------
        #
        # We are still using the existing location:
        #
        # Customer_Account/{uid}/appointments
        #
        # because other parts of the current application still
        # depend on this structure.
        #
        # But the appointment now has:
        #
        # patient_id = P-000001
        #

        try:

            self.db.collection(
                self.Customer_Account
            ).document(
                uid
            ).collection(
                self.Appointment_cliets
            ).add({

                # NEW CANONICAL ID
                "patient_id": patient_id,

                # KEEP LEGACY ACCOUNT ID FOR NOW
                "uid": uid,

                "email": email,

                "FirstName": FirstName,
                "MiddleName": MiddleName,
                "LastName": LastName,

                "Address": Address,

                "ContactNumber": ContactNumber,
                "Nationality": Nationality,
                "Religion": Religion,
                "Age": Age,
                "Sex": Sex,
                "Birthday": Birthday,
                "Occupation": Occupation,
                "CivilStatus": CivilStatus,

                "Service": Service,
                "UrgencyLevel": UrgencyLevel,
                "appointment_date": appointment_date,

                "q1": q1,
                "q2": q2,
                "q3": q3,
                "q4": q4,
                "q5": q5,
                "q6": q6,
                "q7": q7,
                "q9": q9,

                "q2_spec": q2_spec,
                "q3_spec": q3_spec,
                "q4_spec": q4_spec,
                "q5_spec": q5_spec,
                "q7_spec": q7_spec,
                "q9_spec": q9_spec,

                "w_preg": w_preg,
                "w_nurse": w_nurse,
                "w_pill": w_pill
            })

            # Phase 2: save contact number / sex / civil status onto the
            # account the first time they are known (fill-if-blank).
            self._fill_account_identity_if_blank(
                self.db.collection(self.Customer_Account).document(uid),
                contact=ContactNumber,
                sex=Sex,
                civil=CivilStatus,
            )

            flash(
                "Appointment successfully booked!",
                "success"
            )

        except Exception as e:

            print(
                f"Error adding Google appointment: {e}"
            )

            flash(
                "There was an error booking your appointment.",
                "error"
            )

        return redirect(url_for("index"))
    
    
    @booking_locked(lambda self: (flash(self.BOOKING_BUSY_MESSAGE, "error"), redirect(url_for("index")))[1])
    def bookedCustomer(self):
        uid = session.get('uid')
        email = session.get('email')

        # ---------------------------------------------------------
        # PERSONAL INFORMATION
        # ---------------------------------------------------------

        FirstName = bleach.clean(
            request.form.get("First_Name", "").strip()
        )

        MiddleName = bleach.clean(
            request.form.get("Middle_Name", "").strip()
        )

        LastName = bleach.clean(
            request.form.get("Last_Name", "").strip()
        )
        LastName = self.add_suffix(LastName, request.form.get("Suffix", ""))

        Address = bleach.clean(
            request.form.get("Address", "")
        )

        Nationality = bleach.clean(
            request.form.get("Nationality", "")
        )

        Religion = bleach.clean(
            request.form.get("Religion", "")
        )

        Age = bleach.clean(
            request.form.get("Age", "")
        )

        Sex = bleach.clean(
            request.form.get("Sex", "")
        )

        ContactNumber = bleach.clean(
            request.form.get("Contact_number", "")
        )

        Birthday = bleach.clean(
            request.form.get("Birthday", "").strip()
        )

        Occupation = bleach.clean(
            request.form.get("Occupation", "")
        )

        CivilStatus = bleach.clean(
            request.form.get("Civil_Status", "")
        )

        Service = bleach.clean(
            request.form.get("Service", "")
        )

        UrgencyLevel = bleach.clean(
            request.form.get("Urgency_Level", "")
        )

        appointment_date = bleach.clean(
            request.form.get("appointment_date", "")
        )

        # ---------------------------------------------------------
        # MEDICAL QUESTIONS
        # ---------------------------------------------------------

        q1 = bleach.clean(request.form.get("q1", ""))
        q2 = bleach.clean(request.form.get("q2", ""))
        q3 = bleach.clean(request.form.get("q3", ""))
        q4 = bleach.clean(request.form.get("q4", ""))
        q5 = bleach.clean(request.form.get("q5", ""))
        q6 = bleach.clean(request.form.get("q6", ""))
        q7 = bleach.clean(request.form.get("q7", ""))
        q9 = bleach.clean(request.form.get("q9", ""))

        q2_spec = bleach.clean(
            request.form.get("q2_spec", "")
        )

        q3_spec = bleach.clean(
            request.form.get("q3_spec", "")
        )

        q4_spec = bleach.clean(
            request.form.get("q4_spec", "")
        )

        q5_spec = bleach.clean(
            request.form.get("q5_spec", "")
        )

        q7_spec = bleach.clean(
            request.form.get("q7_spec", "")
        )

        q9_spec = bleach.clean(
            request.form.get("q9_spec", "")
        )

        w_preg = request.form.get("w_preg", "")
        w_nurse = request.form.get("w_nurse", "")
        w_pill = request.form.get("w_pill", "")

        # ---------------------------------------------------------
        # VALIDATE PATIENT
        # ---------------------------------------------------------

        if not FirstName or not LastName:
            flash(
                "First name and last name are required.",
                "error"
            )
            return redirect(url_for("index"))
        
        
        blocked, block_reason = self.is_slot_blocked(appointment_date, for_patient=True)
        if blocked:
            flash(
                f"Sorry, that date/time is unavailable ({block_reason}). Please choose another slot.",
                "error"
            )
            return redirect(url_for("index"))

        if self._slot_is_full(appointment_date, exclude_uid=session.get("uid")):
            flash(self.SLOT_FULL_MESSAGE, "error")
            return redirect(url_for("index"))

        # ---------------------------------------------------------
        # FIND OR CREATE CANONICAL PATIENT
        # ---------------------------------------------------------

        try:

            patient_id = self.get_or_create_patient(
                first_name=FirstName,
                middle_name=MiddleName,
                last_name=LastName,
                birthday=Birthday,
                account_uid=uid,
                created_by="online_booking"
            )

        except Exception as e:

            print(
                "PATIENT IDENTITY ERROR:",
                e
            )

            flash(
                "There was an error creating the patient record.",
                "error"
            )

            return redirect(url_for("index"))
        
        # Link the record to this account without taking over another account's
        patient_id = self._claim_patient_record(
            patient_id, uid, FirstName, MiddleName, LastName, Birthday,
            "online_booking")

        # ---------------------------------------------------------
        # SAVE APPOINTMENT
        # ---------------------------------------------------------

        try:

            self.db.collection(
                self.Customer_Account
            ).document(
                uid
            ).collection(
                self.Appointment_cliets
            ).add({

                # NEW CANONICAL PATIENT ID
                "patient_id": patient_id,

                # KEEP FIREBASE UID FOR COMPATIBILITY
                "uid": uid,

                "email": email,

                "FirstName": FirstName,
                "MiddleName": MiddleName,
                "LastName": LastName,

                "Address": Address,

                "ContactNumber": ContactNumber,
                "Nationality": Nationality,
                "Religion": Religion,
                "Age": Age,
                "Sex": Sex,
                "Birthday": Birthday,
                "Occupation": Occupation,
                "CivilStatus": CivilStatus,

                "Service": Service,
                "UrgencyLevel": UrgencyLevel,
                "appointment_date": appointment_date,

                "q1": q1,
                "q2": q2,
                "q3": q3,
                "q4": q4,
                "q5": q5,
                "q6": q6,
                "q7": q7,
                "q9": q9,

                "q2_spec": q2_spec,
                "q3_spec": q3_spec,
                "q4_spec": q4_spec,
                "q5_spec": q5_spec,
                "q7_spec": q7_spec,
                "q9_spec": q9_spec,

                "w_preg": w_preg,
                "w_nurse": w_nurse,
                "w_pill": w_pill,

                # Who made this booking. The patient profile uses it to keep
                # the patient's own bookings apart from the dentist's.
                "booked_by": "patient"
            })

            # The patient may be booking straight from the
            # dentist's "next visit" suggestion. A successful
            # booking replaces that suggestion, so consume it --
            # otherwise it would sit in the schedule with
            # Accept/Decline buttons forever. Only the literal
            # document id is honored, so a client can never
            # delete an arbitrary appointment this way.
            consume_suggestion = bleach.clean(
                request.form.get("consume_suggestion", "")
            ).strip()
            if consume_suggestion == "next_visit":
                try:
                    self.db.collection(
                        self.Customer_Account
                    ).document(uid).collection(
                        "Approve"
                    ).document("next_visit").delete()
                except Exception as e:
                    print("CONSUME NEXT VISIT SUGGESTION ERROR:", e)

            # Phase 2: save contact number / sex / civil status onto the
            # account the first time they are known (fill-if-blank).
            self._fill_account_identity_if_blank(
                self.db.collection(self.Customer_Account).document(uid),
                contact=ContactNumber,
                sex=Sex,
                civil=CivilStatus,
            )

            flash(
                "Appointment successfully booked!",
                "success"
            )

        except Exception as e:

            print(
                f"Error adding appointment: {e}"
            )

            flash(
                "There was an error booking your appointment.",
                "error"
            )

        return redirect(url_for("index"))
    
    

    def send_appointment_email(self, patient_email, fullname, action, appointment_data):
        try:
            if not patient_email:
                return None
    
            service = appointment_data.get("Service", "your appointment")
            dentist = appointment_data.get("DentistName", "our dentist")
            appointment_date = appointment_data.get("appointment_date", "")

            # The bodies below address the doctor as "by Dr. <name>", but
            # DentistName already carries the honorific ("Dr. Julix Dionne
            # Capizonda"), which rendered "Dr. Dr. Capizonda" in patient-facing
            # email. Strip a leading honorific so the sentence stays correct for
            # every spelling.
            email_dentist = re.sub(r"^\s*dr\.?\s+", "", str(dentist), flags=re.IGNORECASE) or dentist
    
            if action == "accept":
                subject = "Appointment Accepted - Capizonda Dental Clinic"
                body = f"""
    Hello {fullname},
    
    Good news! Your appointment for {service} has been accepted by Dr. {email_dentist}.
    {f'Appointment Date: {appointment_date}' if appointment_date else ''}
    
    Please arrive 10 minutes before your scheduled time.
    If you have any questions, feel free to contact us.
    
    Best regards,
    Capizonda Dental Clinic Team
    """
            elif action == "reschedule":
                previous_date = appointment_data.get("previous_appointment_date", "")
                subject = "Appointment Rescheduled - Capizonda Dental Clinic"
                body = f"""
    Hello {fullname},
    
    Your appointment for {service} has been moved to a new schedule because the dentist is unavailable at the original time.
    {f'Previous schedule: {previous_date}' if previous_date else ''}
    {f'New schedule: {appointment_date}' if appointment_date else ''}
    
    If the new schedule does not work for you, please contact us so we can find a time that does.
    We apologize for any inconvenience this may have caused.
    
    Best regards,
    Capizonda Dental Clinic Team
    """
            else:
                subject = "Appointment Declined - Capizonda Dental Clinic"
                body = f"""
    Hello {fullname},
    
    We regret to inform you that your appointment request for {service} has been declined by Dr. {email_dentist}.
    {f'Your previously scheduled appointment date was: {appointment_date}' if appointment_date else ''}
    
    Please feel free to book another appointment at your convenience.
    We apologize for any inconvenience this may have caused.
    
    Best regards,
    Capizonda Dental Clinic Team
    """
    
            msg = Message(
                subject=subject,
                sender=self.app.config["MAIL_DEFAULT_SENDER"],
                recipients=[patient_email]
            )
            msg.body = body
            self.mail.send(msg)
            return True
    
        except Exception as e:
            print(f"EMAIL SEND ERROR: {e}")
            return False
    
    
    def send_appointment_reminder_email(self, patient_email, fullname, appointment_data):
        """Day-before reminder. Separate from send_appointment_email on purpose."""
        try:
            if not patient_email:
                return False
            service = appointment_data.get("Service") or "your appointment"
            dentist = self.display_dentist_name(appointment_data.get("DentistName", "")) or "our dentist"
            when = self.display_appt_datetime(appointment_data.get("appointment_date", ""))

            msg = Message(
                subject="Appointment Reminder - Capizonda Dental Clinic",
                sender=self.app.config["MAIL_DEFAULT_SENDER"],
                recipients=[patient_email],
            )
            msg.body = (
                f"Hello {fullname},\n\n"
                f"This is a friendly reminder of your appointment tomorrow.\n\n"
                f"Service: {service}\n"
                f"Dentist: {dentist}\n"
                f"Schedule: {when}\n\n"
                f"Please arrive 10 minutes before your scheduled time.\n"
                f"If you cannot make it, please contact the clinic so we can offer your slot to someone else.\n\n"
                f"Best regards,\n"
                f"Capizonda Dental Clinic Team\n"
            )
            self.mail.send(msg)
            return True
        except Exception as e:
            print(f"REMINDER EMAIL ERROR: {e}")
            return False

    def cron_send_reminders(self):
        """
        Daily job: email tomorrow's accepted patients. Called by an external
        scheduler with the X-Cron-Token header. Safe to call more than once a
        day: reminder_for records which appointment_date was already reminded.
        """
        expected = os.getenv("REMINDER_CRON_TOKEN", "")
        supplied = request.headers.get("X-Cron-Token", "")
        if len(expected) < 24 or not hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8")
        ):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        tomorrow = (datetime.now(PH_TZ) + timedelta(days=1)).strftime("%Y-%m-%d")
        sent = skipped = failed = 0
        email_cache = {}

        query = (
            self.db.collection_group("Approve")
            .where(filter=FieldFilter("appointment_date", ">=", tomorrow + " 00:00"))
            .where(filter=FieldFilter("appointment_date", "<=", tomorrow + " 23:59"))
        )

        for doc in query.stream():
            data = doc.to_dict() or {}
            appt_date = str(data.get("appointment_date", "")).strip()
            fullname = f"{data.get('FirstName', '')} {data.get('LastName', '')}".strip()

            # next_visit is only a suggestion written by the treatment record
            # form; real bookings are accepted and carry a patient name.
            if (
                doc.id == "next_visit"
                or str(data.get("status", "")).strip().lower() not in ("accept", "accepted")
                or not fullname
                or data.get("reminder_for") == appt_date
            ):
                skipped += 1
                continue

            account_ref = doc.reference.parent.parent
            if account_ref is None:
                skipped += 1
                continue
            if account_ref.id not in email_cache:
                acc = account_ref.get()
                email_cache[account_ref.id] = (acc.to_dict() or {}).get("email") if acc.exists else None
            patient_email = email_cache[account_ref.id]
            if not patient_email:
                skipped += 1
                continue

            if self.send_appointment_reminder_email(patient_email, fullname, data):
                try:
                    doc.reference.update({
                        "reminder_for": appt_date,
                        "reminder_sent_at": datetime.now(UTC).isoformat(),
                    })
                except Exception as e:
                    print(f"REMINDER MARK ERROR: {e}")
                sent += 1
            else:
                failed += 1

        print(f"REMINDERS for {tomorrow}: sent={sent} skipped={skipped} failed={failed}")
        return jsonify({"success": True, "date": tomorrow, "sent": sent, "skipped": skipped, "failed": failed})


    @booking_locked(lambda self: (jsonify({"success": False, "message": self.BOOKING_BUSY_MESSAGE}), 503))
    def approve(self):

        uid = request.form.get("user_id", "").strip()
        appointment_id = request.form.get("appointment_id", "").strip()
        action = request.form.get("action", "").strip().lower()
        dentist_name = bleach.clean(
            request.form.get("dentist_name", "")
        ).strip()

        if not uid or not appointment_id:
            return "Missing user_id or appointment_id", 400

        if action not in ("accept", "decline"):
            return "Invalid action", 400
        
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        # ---------------------------------------------------------
        # CONSULTING DENTIST REQUIRED ON ACCEPT
        # ---------------------------------------------------------
        #
        # Accepting is what actually assigns the appointment to a dentist, so
        # a name has to come with it. Declining assigns nobody, so it stays
        # allowed without one.

        if action == "accept" and not dentist_name:

            return jsonify({
                "success": False,
                "message": (
                    "Consulting dentist is required. "
                    "Please select or type a dentist before accepting."
                )
            }), 400


        # FIND USER COLLECTION
        main_collection = None

        if self.db.collection("google_create_account").document(uid).get().exists:
            main_collection = "google_create_account"

        elif self.db.collection(self.Customer_Account).document(uid).get().exists:
            main_collection = self.Customer_Account

        if not main_collection:
            return "User not found", 404


        user_ref = self.db.collection(main_collection).document(uid)


        # GET EXISTING APPOINTMENT DATA BEFORE DELETE
        appt_ref = (
            user_ref
            .collection(self.Appointment_cliets)
            .document(appointment_id)
        )

        appt_doc = appt_ref.get()

        if appt_doc.exists:
            appointment_data = appt_doc.to_dict()
        else:
            appointment_data = {}


        data = {
            "status": action,
            "Patient_unq_id": appointment_id,
            "uid": uid,
            "DentistName": dentist_name,

            # KEEP APPOINTMENT DETAILS
            "appointment_date": appointment_data.get("appointment_date", ""),
            "Service": appointment_data.get("Service", ""),
            "UrgencyLevel": appointment_data.get("UrgencyLevel", ""),

            "FirstName": appointment_data.get("FirstName", ""),
            "MiddleName": appointment_data.get("MiddleName", ""),
            "LastName": appointment_data.get("LastName", ""),

            "Address": appointment_data.get("Address") or " ".join(
                part for part in (
                    appointment_data.get("HouseNo") or "",
                    appointment_data.get("Street") or "",
                    appointment_data.get("Brgy") or appointment_data.get("Barangay") or "",
                    appointment_data.get("Municipality") or "",
                    appointment_data.get("City") or "",
                ) if part
            ),

            "ContactNumber": appointment_data.get("ContactNumber", ""),
            "Nationality": appointment_data.get("Nationality", ""),
            "Religion": appointment_data.get("Religion", ""),

            "Age": appointment_data.get("Age", ""),
            "Sex": appointment_data.get("Sex", ""),
            "Birthday": appointment_data.get("Birthday", ""),

            "Occupation": appointment_data.get("Occupation", ""),
            "CivilStatus": appointment_data.get("CivilStatus", ""),

            # MEDICAL HISTORY
            "q1": appointment_data.get("q1", ""),
            "q2": appointment_data.get("q2", ""),
            "q3": appointment_data.get("q3", ""),
            "q4": appointment_data.get("q4", ""),
            "q5": appointment_data.get("q5", ""),
            "q6": appointment_data.get("q6", ""),
            "q7": appointment_data.get("q7", ""),
            "q9": appointment_data.get("q9", ""),

            "q2_spec": appointment_data.get("q2_spec", ""),
            "q3_spec": appointment_data.get("q3_spec", ""),
            "q4_spec": appointment_data.get("q4_spec", ""),
            "q5_spec": appointment_data.get("q5_spec", ""),
            "q7_spec": appointment_data.get("q7_spec", ""),
            "q9_spec": appointment_data.get("q9_spec", ""),

            "w_preg": appointment_data.get("w_preg", ""),
            "w_nurse": appointment_data.get("w_nurse", ""),
            "w_pill": appointment_data.get("w_pill", ""),

            "accepted_at": datetime.now(UTC).isoformat(),
        }


        user_doc = user_ref.get()

        patient_email = (
            user_doc.to_dict().get("email")
            if user_doc.exists
            else None
        )

        fullname = f"{data['FirstName']} {data['LastName']}"

        # ---------------------------------------------------------
        # DOCTOR AVAILABILITY CHECK
        # ---------------------------------------------------------

        # Only accepting needs the slot to be free. Declining must always work,
        # otherwise a request sitting in a slot the dentist just blocked could
        # not even be declined.
        if action == "accept":
            blocked, block_reason = self.is_slot_blocked(data["appointment_date"])

            if blocked:
                return jsonify({
                    "success": False,
                    "message": (
                        f"This date/time is blocked by the dentist ({block_reason}). "
                        f"Use Reschedule to move it to an open slot."
                    )
                }), 409

        try:

            if action == "accept":

                approve_ref = (
                    user_ref
                    .collection("Approve")
                    .document(appointment_id)
                )

                batch = self.db.batch()

                # COPY APPOINTMENT TO APPROVE
                batch.set(approve_ref, data)

                # REMOVE FROM APPOINTMENTS
                batch.delete(appt_ref)

                batch.commit()

                # NEW: cache history flag + latest date on the account doc.
                # Also refresh last_sex from this appointment's answer, so
                # "My Patients" always reflects the most recent visit --
                # but only if this appointment actually answered it, so we
                # never clobber a known value with a blank one.
                account_update = {
                    "has_history": True,
                    "last_approved_at": data["accepted_at"]
                }
                if data.get("Sex"):
                    account_update["last_sex"] = data["Sex"]
                user_ref.update(account_update)

                # Phase 2: also save contact number / civil status onto the
                # account the first time they are known (fill-if-blank).
                self._fill_account_identity_if_blank(
                    user_ref,
                    contact=data.get("ContactNumber", ""),
                    civil=data.get("CivilStatus", ""),
                )

                # Patient bell: log the acceptance as a schedule update.
                self._record_schedule_notification(
                    uid, "accepted", main_collection=main_collection,
                    service=data.get("Service", ""),
                    appointment_date=data.get("appointment_date", ""),
                    dentist_name=dentist_name,
                )


            elif action == "decline":

                batch = self.db.batch()

                # ONLY DELETE APPOINTMENT
                batch.delete(appt_ref)

                batch.commit()

                # Patient bell: log the decline as a schedule update.
                self._record_schedule_notification(
                    uid, "declined", main_collection=main_collection,
                    service=appointment_data.get("Service", ""),
                    appointment_date=appointment_data.get("appointment_date", ""),
                    dentist_name=appointment_data.get("DentistName", ""),
                )


            threading.Thread(
                target=self.send_appointment_email,
                args=(patient_email, fullname, action, data),
                daemon=True
            ).start()


            return jsonify({
                "success": True,
                "action": action,
                "patient": data if action == "accept" else None
            })


        except Exception as e:

            print(f"{action.capitalize()} error: {e}")

            return f"Failed to {action} appointment. Please try again.", 500
    
    
    @booking_locked(lambda self: (jsonify({"success": False, "message": self.BOOKING_BUSY_MESSAGE}), 503))
    def admin_create_appointment(self):
        if not session.get('admin_logged_in'):
            return jsonify({
                "success": False,
                "message": "Unauthorized"
            }), 403

        patient_mode = request.form.get(
            "patientMode",
            "existing"
        )

        # ---------------------------------------------------------
        # CONSULTING DENTIST REQUIRED
        # ---------------------------------------------------------
        #
        # An appointment is never created without one. Read and checked up
        # front, before any write -- the walk-in branch below creates a
        # customer account partway through this handler, so validating
        # later would leave a half-created record behind.

        dentist_name = bleach.clean(
            request.form.get("dentist_name", "")
        ).strip()

        if not dentist_name:
            return jsonify({
                "success": False,
                "message": (
                    "Consulting dentist is required. "
                    "Please select or type a dentist."
                )
            }), 400

        # ---------------------------------------------------------
        # PATIENT INFORMATION
        # ---------------------------------------------------------

        first_name = bleach.clean(
            request.form.get("First_Name", "").strip()
        )

        middle_name = bleach.clean(
            request.form.get("Middle_Name", "").strip()
        )

        last_name = bleach.clean(
            request.form.get("Last_Name", "").strip()
        )
        last_name = self.add_suffix(last_name, request.form.get("Suffix", ""))

        birthday = bleach.clean(
            request.form.get("Birthday", "").strip()
        )

        email = ""

        uid = request.form.get(
            "uid",
            ""
        ).strip()

        # This will become the permanent patient identity.
        patient_id = None

        # ---------------------------------------------------------
        # EXISTING ACCOUNT PATIENT
        # ---------------------------------------------------------

        if patient_mode == "existing":

            patient_id = request.form.get(
                "patient_id",
                ""
            ).strip()

            if not patient_id:
                return jsonify({
                    "success": False,
                    "message": "Patient is required"
                }), 400

            patient_ref = self.db.collection(
                self.Doc_Patients
            ).document(patient_id)

            patient_doc = patient_ref.get()

            if not patient_doc.exists:
                return jsonify({
                    "success": False,
                    "message": "Patient record not found"
                }), 404

            patient_data = patient_doc.to_dict()

            # Get the linked account UID if this patient has one.
            uid = patient_data.get(
                "account_uid",
                ""
            ) or ""
            
            # --- ADD THIS: handle existing patients with no linked account ---
            if not uid:
                uid = f"walkin_{uuid.uuid4().hex[:12]}"

                self.db.collection(
                    self.Customer_Account
                ).document(uid).set({
                    "uid": uid,
                    "firstname": patient_data.get("first_name", ""),
                    "middlename": patient_data.get("middle_name", ""),
                    "lastname": patient_data.get("last_name", ""),
                    "email": patient_data.get("email", "") or "",
                    "provider": "walk_in",
                    "created_by_admin": True,
                    "created_at": datetime.now(UTC).isoformat()
                })

                # Link this new account back to the patient record
                # so future appointments reuse it instead of creating
                # a new one each time.
                patient_ref.update({
                    "account_uid": uid
                })
            # -------------------------------------------------------------

            first_name = bleach.clean(
                str(
                    patient_data.get(
                        "first_name",
                        ""
                    )
                ).strip()
            )

            middle_name = bleach.clean(
                str(
                    patient_data.get(
                        "middle_name",
                        ""
                    )
                ).strip()
            )

            last_name = bleach.clean(
                str(
                    patient_data.get(
                        "last_name",
                        ""
                    )
                ).strip()
            )

            birthday = bleach.clean(
                str(
                    patient_data.get(
                        "birthday",
                        ""
                    )
                ).strip()
            )

            email = patient_data.get(
                "email",
                ""
            ) or ""

            # If the patient has a linked login account,
            # retrieve additional account information.
            if uid:
                user_ref = self.db.collection(
                    self.Customer_Account
                ).document(uid)

                user_doc = user_ref.get()

                if user_doc.exists:
                    user_data = user_doc.to_dict()

                    if not email:
                        email = user_data.get(
                            "email",
                            ""
                        ) or ""

        # ---------------------------------------------------------
        # WALK-IN PATIENT
        # ---------------------------------------------------------

        else:

            # ---------------------------------------------------------
            # VALIDATE PATIENT NAME FIRST
            # ---------------------------------------------------------
            #
            # Must happen before any account lookup/creation below,
            # since find_patient() needs a usable name to search on.
            #

            if not first_name or not last_name:
                return jsonify({
                    "success": False,
                    "message": "Patient first name and last name are required"
                }), 400

            # A brand-new patient has nothing on file yet, so these five
            # must be filled in. (Existing patients keep them on file and
            # may leave them blank.)
            for _field in ("Birthday", "Address", "Nationality", "Religion", "Occupation"):
                if not bleach.clean(request.form.get(_field, "")).strip():
                    return jsonify({
                        "success": False,
                        "message": f"{_field} is required for a new patient."
                    }), 400

            # ---------------------------------------------------------
            # CHECK IF THIS PERSON ALREADY HAS A CANONICAL PATIENT
            # RECORD (AND A LINKED ACCOUNT) BEFORE CREATING A NEW ONE
            # ---------------------------------------------------------
            #
            # Without this check, choosing "New Patient" for someone
            # who was already added before creates a brand-new,
            # unlinked Customer_Account every time -- which shows up
            # as duplicate rows with the same name in "My Patients".
            #

            existing_patient = self.find_patient(
                first_name=first_name,
                middle_name=middle_name,
                last_name=last_name,
                birthday=birthday
            )

            if existing_patient and existing_patient.get("account_uid"):

                # Reuse the account already linked to this patient.
                uid = existing_patient["account_uid"]

            else:

                # A walk-in still receives a temporary account UID
                # because the existing application currently expects
                # an account UID in several places.
                #
                # IMPORTANT:
                # This UID is NOT the patient's permanent identity.
                #

                uid = f"walkin_{uuid.uuid4().hex[:12]}"

                user_ref = self.db.collection(
                    self.Customer_Account
                ).document(uid)

                user_ref.set({
                    "uid": uid,
                    "firstname": first_name,
                    "middlename": middle_name,
                    "lastname": last_name,
                    "email": "",
                    "provider": "walk_in",
                    "created_by_admin": True,
                    "created_at": datetime.now(UTC).isoformat()
                })

        # ---------------------------------------------------------
        # VALIDATE PATIENT NAME
        # ---------------------------------------------------------
        #
        # Still needed here as a guard for the "existing" branch
        # above, which does not perform this check itself.
        #

        if not first_name or not last_name:
            return jsonify({
                "success": False,
                "message": "Patient first name and last name are required"
            }), 400

        # ---------------------------------------------------------
        # FIND OR CREATE CANONICAL PATIENT
        # ---------------------------------------------------------
        #
        # This is the important part.
        #
        # The appointment creator's UID is no longer considered
        # the permanent patient identity.
        #
        # Instead:
        #
        # Customer_Account UID
        #          |
        #          v
        #     Patient ID
        #
        # Example:
        #
        # firebase UID = abc123
        # Patient ID   = P-000001
        #

        try:

            if patient_mode != "existing":
                patient_id = self.get_or_create_patient(
                    first_name=first_name,
                    middle_name=middle_name,
                    last_name=last_name,
                    birthday=birthday,
                    account_uid=uid,
                    created_by="admin"
                )

        except Exception as e:

            print(
                "PATIENT IDENTITY ERROR:",
                e
            )

            return jsonify({
                "success": False,
                "message": "Unable to create or find patient record"
            }), 500

        # ---------------------------------------------------------
        # CREATE APPOINTMENT ID
        # ---------------------------------------------------------

        appointment_id = str(
            uuid.uuid4()
        )

        # ---------------------------------------------------------
        # APPOINTMENT DATA
        # ---------------------------------------------------------

        data = {

            # -----------------------------------------------------
            # CANONICAL PATIENT ID
            # -----------------------------------------------------

            "patient_id": patient_id,

            # -----------------------------------------------------
            # LEGACY ACCOUNT UID
            # -----------------------------------------------------
            #
            # Keep this for now because other parts of main.py
            # still depend on UID-based storage.
            #
            # We will migrate those later.
            #

            "uid": uid,

            "email": email,

            # -----------------------------------------------------
            # APPOINTMENT IDENTIFIER
            # -----------------------------------------------------

            "Patient_unq_id": appointment_id,

            "status": "accept",

            "booked_by": "clinic",

            # -----------------------------------------------------
            # PATIENT INFORMATION
            # -----------------------------------------------------

            "FirstName": first_name,

            "MiddleName": middle_name,

            "LastName": last_name,

            "Birthday": birthday,

            # -----------------------------------------------------
            # DENTIST
            # -----------------------------------------------------

            "DentistName": dentist_name,

            # -----------------------------------------------------
            # ADDRESS
            # -----------------------------------------------------

            "Address": bleach.clean(
                request.form.get(
                    "Address",
                    ""
                )
            ),

            # -----------------------------------------------------
            # PERSONAL INFORMATION
            # -----------------------------------------------------

            "Nationality": bleach.clean(
                request.form.get(
                    "Nationality",
                    ""
                )
            ),

            "Religion": bleach.clean(
                request.form.get(
                    "Religion",
                    ""
                )
            ),

            "Age": bleach.clean(
                request.form.get(
                    "Age",
                    ""
                )
            ),

            "Sex": bleach.clean(
                request.form.get(
                    "Sex",
                    ""
                )
            ),

            "ContactNumber": bleach.clean(
                request.form.get(
                    "Contact_number",
                    ""
                )
            ),

            "Occupation": bleach.clean(
                request.form.get(
                    "Occupation",
                    ""
                )
            ),

            "CivilStatus": bleach.clean(
                request.form.get(
                    "Civil_Status",
                    ""
                )
            ),

            # -----------------------------------------------------
            # APPOINTMENT INFORMATION
            # -----------------------------------------------------

            "Service": bleach.clean(
                request.form.get(
                    "Service",
                    ""
                )
            ),

            "UrgencyLevel": bleach.clean(
                request.form.get(
                    "UrgencyLevel",
                    "Normal"
                )
            ),

            "appointment_date": bleach.clean(
                request.form.get(
                    "appointment_date",
                    ""
                )
            ),

            # -----------------------------------------------------
            # MEDICAL QUESTIONS
            # -----------------------------------------------------

            "q1": request.form.get("q1", ""),

            "q2": request.form.get("q2", ""),

            "q3": request.form.get("q3", ""),

            "q4": request.form.get("q4", ""),

            "q5": request.form.get("q5", ""),

            "q6": request.form.get("q6", ""),

            "q7": request.form.get("q7", ""),

            "q9": request.form.get("q9", ""),

            "q2_spec": bleach.clean(
                request.form.get(
                    "q2_spec",
                    ""
                )
            ),

            "q3_spec": bleach.clean(
                request.form.get(
                    "q3_spec",
                    ""
                )
            ),

            "q4_spec": bleach.clean(
                request.form.get(
                    "q4_spec",
                    ""
                )
            ),

            "q5_spec": bleach.clean(
                request.form.get(
                    "q5_spec",
                    ""
                )
            ),

            "q7_spec": bleach.clean(
                request.form.get(
                    "q7_spec",
                    ""
                )
            ),

            "q9_spec": bleach.clean(
                request.form.get(
                    "q9_spec",
                    ""
                )
            ),

            "w_preg": request.form.get(
                "w_preg",
                ""
            ),

            "w_nurse": request.form.get(
                "w_nurse",
                ""
            ),

            "w_pill": request.form.get(
                "w_pill",
                ""
            ),

            "signature": request.form.get(
                "signature",
                ""
            ),

            # -----------------------------------------------------
            # CREATION INFORMATION
            # -----------------------------------------------------

            "created_by_admin": True,

            "accepted_at": datetime.now(
                UTC
            ).isoformat()
        }

        # ---------------------------------------------------------
        # EXISTING PATIENT: FILL THE DETAILS FROM THE RECORD ON FILE
        # ---------------------------------------------------------
        #
        # The admin form no longer asks again for address, nationality,
        # religion, occupation or civil status when the patient is already
        # on file. Anything left blank is copied from what the clinic
        # already has, so the appointment still carries the full set.
        # Values the admin did type (Edit on the form) are never replaced.

        if patient_mode == "existing" and uid:
            try:
                on_file = self._patient_details_for(uid)
                acc_doc = self.db.collection(
                    self.Customer_Account
                ).document(uid).get()
                acc_data = (acc_doc.to_dict() or {}) if acc_doc.exists else {}
                contact_on_file, sex_on_file, civil_on_file = (
                    self._resolve_account_identity(uid, acc_data)
                )
                fill = {
                    "Address": on_file.get("address", ""),
                    "Nationality": on_file.get("nationality", ""),
                    "Religion": on_file.get("religion", ""),
                    "Occupation": on_file.get("occupation", ""),
                    "CivilStatus": civil_on_file,
                    "ContactNumber": contact_on_file,
                    "Sex": sex_on_file,
                }
                for key, value in fill.items():
                    if value and not str(data.get(key) or "").strip():
                        data[key] = bleach.clean(str(value))
                if not str(data.get("Age") or "").strip() and birthday:
                    age_on_file, _birth_year = self.compute_age_and_birth_year(
                        birthday
                    )
                    if age_on_file not in (None, ""):
                        data["Age"] = str(age_on_file)
            except Exception as e:
                print("EXISTING PATIENT DETAILS FILL ERROR:", e)

        # ---------------------------------------------------------
        # VALIDATE APPOINTMENT
        # ---------------------------------------------------------

        if not data["Service"]:
            return jsonify({
                "success": False,
                "message": "Service is required"
            }), 400

        if not data["appointment_date"]:
            return jsonify({
                "success": False,
                "message": "Appointment date is required"
            }), 400

        # ---------------------------------------------------------
        # SAVE APPOINTMENT
        # ---------------------------------------------------------
        #
        # For now we KEEP the old storage location:
        #
        # Customer_Account/{uid}/Approve/{appointment_id}
        #
        # This prevents the rest of your existing system from
        # immediately breaking.
        #
        # BUT the appointment now contains:
        #
        # "patient_id": "P-000001"
        #
        # The next migration stage will move the actual appointment
        # storage away from UID-based identity.
        #

        try:

            self.db.collection(
                self.Customer_Account
            ).document(uid).collection(
                "Approve"
            ).document(
                appointment_id
            ).set(data)

            # NEW: cache history flag + latest date on the account doc,
            # same as approve() -- see the comment there for why last_sex
            # is only set when this appointment actually answered it.
            account_update = {
                "has_history": True,
                "last_approved_at": data["accepted_at"]
            }
            if data.get("Sex"):
                account_update["last_sex"] = data["Sex"]

            self.db.collection(
                self.Customer_Account
            ).document(uid).update(account_update)

            # Phase 2: also save contact number / civil status onto the
            # account the first time they are known (fill-if-blank).
            self._fill_account_identity_if_blank(
                self.db.collection(self.Customer_Account).document(uid),
                contact=data.get("ContactNumber", ""),
                civil=data.get("CivilStatus", ""),
            )

            return jsonify({
                "success": True,
                "message": "Appointment created and approved",
                "patient_id": patient_id,
                "appointment_id": appointment_id
            })

        except Exception as e:

            print(
                "ADMIN CREATE APPOINTMENT ERROR:",
                e
            )

            return jsonify({
                "success": False,
                "message": "Something went wrong. Please try again."
            }), 500


    def _profile_middle_name(self, account_uid, account_data):
        """Middle name for the patient profile: the account's own value
        first, then the linked Patients record, then the newest appointment
        that carries one."""
        mid = str((account_data or {}).get("middlename") or "").strip()
        if mid or not account_uid:
            return mid

        try:
            linked = self.db.collection(self.Doc_Patients).where(
                filter=FieldFilter("account_uid", "==", account_uid)
            ).limit(1).get()
            if linked:
                mid = str((linked[0].to_dict() or {}).get("middle_name") or "").strip()
        except Exception as e:
            print("PROFILE MIDDLE NAME PATIENT LOOKUP ERROR:", e)
        if mid:
            return mid

        docs = []
        account_ref = self.db.collection(self.Customer_Account).document(account_uid)
        for sub in (self.Appointment_cliets, "Approve"):
            try:
                for doc in account_ref.collection(sub).limit(10).stream():
                    d = doc.to_dict() or {}
                    docs.append((str(d.get("appointment_date") or ""), d))
            except Exception as e:
                print("PROFILE MIDDLE NAME APPOINTMENT LOOKUP ERROR:", e)
        docs.sort(key=lambda item: item[0], reverse=True)
        for _date, d in docs:
            found = str(d.get("MiddleName") or "").strip()
            if found:
                return found
        return ""

    def p_profile(self):
        if not session.get('uid'):
            return redirect(url_for("index"))
        
        name = session.get('name')
        email = session.get('email')
        user_data = {}
    
        if email:
            user_query = self.db.collection(self.Customer_Account).where(filter=FieldFilter("email", "==", email)).get()
            
            if user_query:
                user_data = user_query[0].to_dict()
                user_data['id'] = user_query[0].id
            else:
                user_query = self.db.collection(self.Customer_Account).where(filter=FieldFilter("email", "==", email)).get()
                if user_query:
                    user_data = user_query[0].to_dict()
                    user_data['id'] = user_query[0].id
    
            if user_data:
                user_data.setdefault('uid', user_data.get('id', ''))

                # Birthday + age for the profile card. Age is always computed
                # from the birthday (never stored). If the account has no
                # birthday yet, borrow it from the linked Patients record with
                # one targeted read (not the full cached scan).
                birthday = str(user_data.get("birthday", "") or "").strip()
                if not birthday:
                    try:
                        linked = self.db.collection(self.Doc_Patients).where(
                            filter=FieldFilter("account_uid", "==", user_data.get("id", ""))
                        ).limit(1).get()
                        if linked:
                            birthday = str((linked[0].to_dict() or {}).get("birthday", "") or "").strip()
                    except Exception as e:
                        print("PROFILE BIRTHDAY LOOKUP ERROR:", e)
                user_data["birthday"] = birthday
                user_data["age"], _by = self.compute_age_and_birth_year(birthday)

                # Middle name / sex / civil status for the profile card. They
                # come from the account when the patient or admin has set
                # them, otherwise from the patient's own appointments.
                try:
                    _contact, _sex, _civil = self._resolve_account_identity(
                        user_data.get("id", ""), user_data
                    )
                except Exception as e:
                    print("PROFILE IDENTITY LOOKUP ERROR:", e)
                    _sex, _civil = "", ""
                user_data["sex"] = _sex
                user_data["civil_status"] = _civil
                user_data["middlename"] = self._profile_middle_name(
                    user_data.get("id", ""), user_data
                )
        
        # Staff get their own page; "?view=patient" opens their patient records.
        staff = self.ADMIN_EMAILS | self.DEVELOPER_EMAILS | self.DENTIST_EMAILS
        page = "patient-profile.html"
        if str(email or "").strip().lower() in staff and request.args.get("view") != "patient":
            page = "staff_profile.html"
        # Clinic numbers only while the ADMIN sign-in is active (idle and revoked
        # sessions are already cleared by refresh_session before we get here).
        today_summary = None
        if page == "staff_profile.html" and self._is_admin():
            try:
                today = datetime.now(PH_TZ).date().isoformat()
                today_summary = {
                    "today": sum(
                        1 for doc_id, _owner, row in self._get_approve_snapshot_cached()
                        if doc_id != "next_visit"
                        and str(row.get("appointment_date") or "").strip()[:10] == today),
                    "pending": len(self._get_appointments_snapshot_cached()),
                }
            except Exception as e:
                print("STAFF PROFILE SUMMARY ERROR:", e)
        return render_template(page, name=name, user=user_data,
                               today_summary=today_summary)
    
    
    
    def _fetch_my_patients_page(self, page=1, page_size=None, sort="name_asc", search=""):
        """
        One page of 'My Patients'. The WHOLE list is filtered and sorted first,
        then sliced, so A-Z really runs across all pages.
        sort: name_asc | name_desc | recent_desc | recent_asc
        """
        try:
            page = int(page)
        except (TypeError, ValueError):
            page = 1
        if page < 1:
            page = 1
        try:
            page_size = int(page_size or 30)
        except (TypeError, ValueError):
            page_size = 30
        if page_size < 1:
            page_size = 30
        if page_size > 100:
            page_size = 100

        def _display(d):
            return (
                self.format_patient_display_name(
                    d.get("firstname"), d.get("middlename"), d.get("lastname")
                ) or d.get("name") or ""
            )

        accounts = list(self._get_history_accounts_cached())

        # --- search across ALL patients, not just the visible page ---
        terms = [t for t in re.split(r"[\s,]+", (search or "").lower()) if t]
        if terms:
            accounts = [
                (uid, d) for uid, d in accounts
                if all(t in _display(d).lower() for t in terms)
            ]

        # --- sort the whole list ---
        if sort in ("recent_desc", "recent_asc"):
            has_val = [(u, d) for u, d in accounts if d.get("last_approved_at")]
            no_val = [(u, d) for u, d in accounts if not d.get("last_approved_at")]
            has_val.sort(
                key=lambda x: (str(x[1].get("last_approved_at")), x[0]),
                reverse=(sort == "recent_desc"),
            )
            accounts = has_val + no_val  # never-approved go last
        else:
            accounts.sort(
                key=lambda x: (_display(x[1]).casefold(), x[0]),
                reverse=(sort == "name_desc"),
            )

        total = len(accounts)
        total_pages = (total + page_size - 1) // page_size if total > 0 else 1
        if page > total_pages:
            page = total_pages
        offset = (page - 1) * page_size
        page_accounts = accounts[offset:offset + page_size]

        account_to_patient = self._get_account_to_patient_map()
        patients_by_id = {pid: data for pid, data in self._get_patients_cached()}

        rows = []
        identity_cache = {}
        for account_uid, account_data in page_accounts:
            patient_id = account_to_patient.get(account_uid, "")

            birthday = ""
            if patient_id:
                birthday = patients_by_id.get(patient_id, {}).get("birthday", "")

            age, birth_year = self.compute_age_and_birth_year(birthday)

            first = account_data.get("firstname") or ""
            last = account_data.get("lastname") or ""

            contact_number, sex, civil_status = self._resolve_account_identity(
                account_uid, account_data, identity_cache
            )

            rows.append({
                "patient_id": patient_id,
                "uid": account_uid,
                "first_name": first,
                "middle_name": account_data.get("middlename", ""),
                "last_name": last,
                "full_name": f"{first} {last}".strip()
                or account_data.get("name") or "",
                "display_name": self.format_patient_display_name(
                    first, account_data.get("middlename", ""), last
                ) or account_data.get("name") or "",
                "contact_number": contact_number,
                "email": account_data.get("email", ""),
                "birthday": birthday,
                "age": age,
                "birth_year": birth_year,
                "sex": sex,
                "civil_status": civil_status,
                "most_recent_appointment": account_data.get("last_approved_at", ""),
            })

        return rows, total, page, page_size, total_pages

    def admin_my_patients_page(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        rows, total, page, page_size, total_pages = self._fetch_my_patients_page(
            page=request.args.get("page", "1"),
            page_size=request.args.get("page_size", "30"),
            sort=request.args.get("sort", "name_asc"),
            search=request.args.get("q", ""),
        )

        return jsonify({
            "success": True,
            "rows": rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages
        })

    def _fetch_manageable_accounts_page(self, cursor=None):
        """
        User Management page: real (non-walk-in) accounts, alphabetical
        (A-Z by name). Queries Customer_Account directly instead of deriving from
        a full Patients scan — this also fixes a pre-existing bug where
        real accounts with no linked Patients doc never appeared here.

        NOTE: We intentionally do NOT use Firestore's .order_by("created_at")
        here, because combining it with the .where("provider", "in", [...])
        filter requires a composite index in Firebase. Instead we fetch all
        matching docs and sort them in Python. This works for reasonable
        user counts and requires no extra Firebase setup.
        """
        # Was: a full Customer_Account scan on every page load AND every
        # "load more" click. Now: one scan per cache window, invalidated
        # the instant an account is created, edited, deleted, or merged.
        all_docs = self._get_manageable_accounts_cached()
        docs = [
            (account_uid, data) for account_uid, data in all_docs
            if data.get("provider") in ("google", "password")
            and not data.get("login_removed")
        ]

        # Sort A-Z by full name (case-insensitive). The account id breaks ties,
        # so two people with the same name always keep a stable order and
        # "Load More" never skips or repeats anyone.
        def _name_sort_key(d):
            data = d[1]
            full = (
                f"{data.get('firstname') or ''} {data.get('lastname') or ''}".strip()
                or data.get("name") or ""
            )
            return (full.lower(), d[0])

        docs.sort(key=_name_sort_key)

        # Manual cursor: "<name>|<uid>" of the last row already sent.
        # Skip everything up to and including it.
        if cursor and "|" in cursor:
            cur_name, cur_uid = cursor.rsplit("|", 1)
            cur_key = (cur_name, cur_uid)
            docs = [d for d in docs if _name_sort_key(d) > cur_key]

        has_more = len(docs) > self.PATIENTS_PAGE_SIZE
        docs = docs[:self.PATIENTS_PAGE_SIZE]

        # Was: one Firestore query per row to find its linked patient_id.
        # Now: one cached lookup map shared across the whole page.
        account_to_patient = self._get_account_to_patient_map()

        rows = []
        identity_cache = {}
        now = datetime.now(UTC)
        ONLINE_THRESHOLD_SECONDS = 90  # 90 seconds (heartbeat is ~1/min)
        for account_uid, account_data in docs:
            patient_id = account_to_patient.get(account_uid, "")

            first = account_data.get("firstname") or ""
            last = account_data.get("lastname") or ""

            # Same fallback as "My Patients": this table shares the EDIT
            # modal, so a blank contact/sex/civil here blanks it there too.
            contact_number, sex, civil_status = self._resolve_account_identity(
                account_uid, account_data, identity_cache
            )

            # Determine online status
            last_active_str = account_data.get("last_active")
            last_logout_str = account_data.get("last_logout")
            is_online = False
            if last_active_str:
                try:
                    last_active = datetime.fromisoformat(last_active_str.replace("Z", "+00:00"))
                    if (now - last_active).total_seconds() <= ONLINE_THRESHOLD_SECONDS:
                        if not last_logout_str:
                            is_online = True
                        else:
                            last_logout = datetime.fromisoformat(last_logout_str.replace("Z", "+00:00"))
                            if last_active > last_logout:
                                is_online = True
                except Exception:
                    pass

            rows.append({
                "patient_id": patient_id,
                "uid": account_uid,
                "first_name": first,
                "middle_name": account_data.get("middlename", ""),
                "last_name": last,
                # Same precedence as "My Patients": the editable parts win
                # over a Google profile "name".
                "full_name": f"{first} {last}".strip()
                or account_data.get("name") or "",
                "display_name": self.format_patient_display_name(
                    first, account_data.get("middlename", ""), last
                ) or account_data.get("name") or "",
                "contact_number": contact_number,
                "email": account_data.get("email", ""),
                "sex": sex,
                # admin_dashboard.html already reads a.CivilStatus on this
                # table, but nothing was ever returning it.
                "CivilStatus": civil_status,
                "disabled": bool(account_data.get("disabled", False)),
                "is_online": is_online,
            })

        next_cursor = None
        if has_more and docs:
            last_name, last_uid = _name_sort_key(docs[-1])
            next_cursor = f"{last_name}|{last_uid}"

        return rows, next_cursor

    def _fetch_user_management_page(self, page=1, page_size=None):
        """Page-based variant of user management: same data/sort as
        _fetch_manageable_accounts_page, but sliced by page number so the
        UI can render numbered pagination like My Patients."""
        try:
            page = int(page)
        except (TypeError, ValueError):
            page = 1
        if page < 1:
            page = 1
        page_size = page_size or self.PATIENTS_PAGE_SIZE
        try:
            page_size = int(page_size)
        except (TypeError, ValueError):
            page_size = self.PATIENTS_PAGE_SIZE
        if page_size < 1:
            page_size = self.PATIENTS_PAGE_SIZE
        if page_size > 100:
            page_size = 100

        all_docs = self._get_manageable_accounts_cached()
        docs = [
            (account_uid, data) for account_uid, data in all_docs
            if data.get("provider") in ("google", "password")
            and not data.get("login_removed")
        ]

        def _name_sort_key(d):
            data = d[1]
            full = (
                f"{data.get('firstname') or ''} {data.get('lastname') or ''}".strip()
                or data.get("name") or ""
            )
            return (full.lower(), d[0])

        docs.sort(key=_name_sort_key)

        total = len(docs)
        total_pages = (total + page_size - 1) // page_size if total > 0 else 1
        if page > total_pages:
            page = total_pages
        offset = (page - 1) * page_size
        page_docs = docs[offset:offset + page_size]

        account_to_patient = self._get_account_to_patient_map()
        identity_cache = {}
        now = datetime.now(UTC)
        ONLINE_THRESHOLD_SECONDS = 90

        rows = []
        for account_uid, account_data in page_docs:
            patient_id = account_to_patient.get(account_uid, "")

            first = account_data.get("firstname") or ""
            last = account_data.get("lastname") or ""

            contact_number, sex, civil_status = self._resolve_account_identity(
                account_uid, account_data, identity_cache
            )

            last_active_str = account_data.get("last_active")
            last_logout_str = account_data.get("last_logout")
            is_online = False
            if last_active_str:
                try:
                    last_active = datetime.fromisoformat(last_active_str.replace("Z", "+00:00"))
                    if (now - last_active).total_seconds() <= ONLINE_THRESHOLD_SECONDS:
                        if not last_logout_str:
                            is_online = True
                        else:
                            last_logout = datetime.fromisoformat(last_logout_str.replace("Z", "+00:00"))
                            if last_active > last_logout:
                                is_online = True
                except Exception:
                    pass

            rows.append({
                "patient_id": patient_id,
                "uid": account_uid,
                "first_name": first,
                "middle_name": account_data.get("middlename", ""),
                "last_name": last,
                "display_name": self.format_patient_display_name(
                    first, account_data.get("middlename", ""), last
                ) or account_data.get("name") or "",
                "contact_number": contact_number,
                "email": account_data.get("email", ""),
                "sex": sex,
                "CivilStatus": civil_status,
                "disabled": bool(account_data.get("disabled", False)),
                "is_online": is_online,
            })

        return {
            "success": True,
            "rows": rows,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def admin_user_management_page(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            page = int(request.args.get("page", 1))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = int(request.args.get("page_size", self.PATIENTS_PAGE_SIZE))
        except (TypeError, ValueError):
            page_size = self.PATIENTS_PAGE_SIZE
        result = self._fetch_user_management_page(page=page, page_size=page_size)
        return jsonify(result)

    def admin_manageable_accounts_page(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        cursor = request.args.get("cursor", "").strip() or None
        rows, next_cursor = self._fetch_manageable_accounts_page(cursor=cursor)

        return jsonify({
            "success": True,
            "rows": rows,
            "next_cursor": next_cursor
        })
        
        
    def _fetch_appointments_page(self, cursor=None):
        """Pending appointments, newest appointment_date first."""
        query = (
            self.db.collection_group("appointments")
            .order_by("appointment_date", direction="DESCENDING")
        )

        if cursor:
            query = query.start_after({"appointment_date": cursor})

        query = query.limit(self.PATIENTS_PAGE_SIZE + 1)
        docs = list(query.stream())

        has_more = len(docs) > self.PATIENTS_PAGE_SIZE
        docs = docs[:self.PATIENTS_PAGE_SIZE]

        rows = []
        for doc in docs:
            data = doc.to_dict()
            account_uid = doc.reference.parent.parent.id
            data["id"] = doc.id
            data["uid"] = account_uid
            rows.append(data)

        next_cursor = None
        if has_more and docs:
            next_cursor = docs[-1].to_dict().get("appointment_date", "")

        return rows, next_cursor

    def admin_appointments_page(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        cursor = request.args.get("cursor", "").strip() or None
        rows, next_cursor = self._fetch_appointments_page(cursor=cursor)

        # Same within-page urgency ordering the dashboard used to apply to page 1.
        urgency_order = {"Emergency": 0, "Urgent": 1, "Normal": 2}
        rows.sort(key=lambda x: urgency_order.get(x.get("UrgencyLevel", ""), 99))

        return jsonify({
            "success": True,
            "rows": rows,
            "next_cursor": next_cursor
        })

    def _fetch_approved_page(self, cursor=None, page_size=None):
        """Approved appointments, newest accepted_at first."""
        page_size = page_size or self.PATIENTS_PAGE_SIZE
        query = (
            self.db.collection_group("Approve")
            .order_by("accepted_at", direction="DESCENDING")
        )

        if cursor:
            query = query.start_after({"accepted_at": cursor})

        query = query.limit(page_size + 1)
        docs = list(query.stream())

        has_more = len(docs) > page_size
        docs = docs[:page_size]

        rows = []
        identity_cache = {}
        account_data_cache = {}  # account_uid -> account data, one read per account per page

        for doc in docs:
            data = doc.to_dict()
            data["id"] = doc.id
            account_uid = doc.reference.parent.parent.id
            data["uid"] = account_uid

            # This list's data-sex is what the Patient Dashboard header
            # displays, so it has to agree with the editable value shown in
            # My Patients / User Management. Serving the Sex snapshotted on
            # this particular appointment instead made an admin's correction
            # look like it never saved: the account got the new value but
            # this list kept returning the old one.
            try:
                if account_uid in account_data_cache:
                    account_data = account_data_cache[account_uid]
                else:
                    account_doc = (
                        self.db.collection(self.Customer_Account)
                        .document(account_uid)
                        .get()
                    )
                    account_data = (
                        account_doc.to_dict() if account_doc.exists else {}
                    )
                    account_data_cache[account_uid] = account_data
                _, resolved_sex, _ = self._resolve_account_identity(
                    account_uid, account_data, identity_cache
                )
                if resolved_sex:
                    data["Sex"] = resolved_sex
            except Exception as e:
                print("APPROVED LIST SEX RESOLVE FAILED:", e)

            rows.append(data)

        next_cursor = None
        if has_more and docs:
            next_cursor = docs[-1].to_dict().get("accepted_at", "")

        return rows, next_cursor

    def admin_approved_page(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        cursor = request.args.get("cursor", "").strip() or None
        rows, next_cursor = self._fetch_approved_page(cursor=cursor)

        return jsonify({
            "success": True,
            "rows": rows,
            "next_cursor": next_cursor
        })


    def admin_delete_accepted(self):
        """Remove one accepted appointment. A copy is kept in "DeletedApprove"."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        uid = request.form.get("uid", "").strip()
        appointment_id = request.form.get("appointment_id", "").strip()
        if (not uid or not appointment_id or "/" in uid or "/" in appointment_id
                or appointment_id == "next_visit"):
            return jsonify({"success": False, "message": "Invalid appointment."}), 400

        try:
            account = self.db.collection(self.Customer_Account).document(uid)
            doc = account.collection("Approve").document(appointment_id).get()
            if not doc.exists:
                found = account.collection("Approve").where(
                    filter=FieldFilter("Patient_unq_id", "==", appointment_id)).limit(1).get()
                doc = found[0] if found else None
            if doc is None or not doc.exists or doc.id == "next_visit":
                return jsonify({"success": False, "message": "Appointment not found."}), 404

            backup = dict(doc.to_dict() or {})
            backup["deleted_at"] = datetime.now(UTC).isoformat()
            backup["deleted_by"] = session.get('admin_uid', '')
            batch = self.db.batch()
            batch.set(account.collection("DeletedApprove").document(doc.id), backup)
            batch.delete(doc.reference)
            batch.commit()
            return jsonify({"success": True, "message": "Accepted appointment deleted."})
        except Exception as e:
            print("DELETE ACCEPTED ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong."}), 500

    def admin_assign_dentist(self):
        """
        Set the consulting dentist on an already-accepted appointment that does
        not have one yet.

        The Accepted Patients list only offers this editor while DentistName is
        blank, so that blank is enforced here too -- otherwise a crafted request
        could silently overwrite an existing assignment, which is a different
        action with different consequences (it would need its own conflict and
        audit story).

        Accepted appointments are exactly the set the double-booking check
        cares about, so this runs the same check instead of writing a name that
        would collide with another patient's confirmed slot.
        """

        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        uid = request.form.get("uid", "").strip()
        appointment_id = request.form.get("appointment_id", "").strip()
        dentist_name = bleach.clean(
            request.form.get("dentist_name", "")
        ).strip()

        if not uid or not appointment_id:
            return jsonify({
                "success": False,
                "message": "Missing uid or appointment_id"
            }), 400

        if not dentist_name:
            return jsonify({
                "success": False,
                "message": (
                    "Consulting dentist is required. "
                    "Please select or type a dentist."
                )
            }), 400

        approve_ref = (
            self.db.collection(self.Customer_Account)
            .document(uid)
            .collection("Approve")
            .document(appointment_id)
        )

        try:

            appt_doc = approve_ref.get()

            if not appt_doc.exists:
                return jsonify({
                    "success": False,
                    "message": "Appointment not found"
                }), 404

            appt_data = appt_doc.to_dict() or {}

            if self.normalize_dentist_name(appt_data.get("DentistName", "")):
                return jsonify({
                    "success": False,
                    "message": (
                        "This appointment already has a dentist assigned."
                    )
                }), 409

            approve_ref.update({
                "DentistName": dentist_name,
                "dentist_assigned_at": datetime.now(UTC).isoformat(),
                "dentist_assigned_by": session.get('admin_uid', '')
            })

            return jsonify({
                "success": True,
                "message": "Dentist assigned successfully",
                "dentist_name": dentist_name
            })

        except Exception as e:

            print("ADMIN ASSIGN DENTIST ERROR:", e)

            return jsonify({
                "success": False,
                "message": "Something went wrong. Please try again."
            }), 500


    def admin_patient_avatar(self):
        """
        Profile picture URL for a single patient, fetched on demand when the
        Patient Dashboard opens.

        Deliberately NOT folded into the list payloads (approved_page,
        my_patients_page): those are paginated, so adding it there would cost
        one extra account read per row on every page of every list. The
        dashboard only ever shows one patient at a time, so a single lookup
        per open is the cheapest correct place for it.

        Returns an empty profile_pic for a missing account or an account that
        never picked a picture, which the dashboard renders as its default
        avatar. Never raises -- a broken avatar must not break the page.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        uid = ((request.get_json(silent=True) or {}).get("uid") or "").strip()
        if not uid:
            return jsonify({"success": True, "profile_pic": ""})

        try:
            account_doc = (
                self.db.collection(self.Customer_Account)
                .document(uid)
                .get()
            )
            account_data = account_doc.to_dict() if account_doc.exists else {}
            return jsonify({
                "success": True,
                "profile_pic": (account_data or {}).get("profile_pic", "") or ""
            })
        except Exception as e:
            print("PATIENT AVATAR READ FAILED:", e)
            return jsonify({"success": True, "profile_pic": ""})



    def adminDashboard(self):
        if not session.get('admin_logged_in'):
            return redirect(url_for("adminLogin"))

        # One-shot: pop it so the greeting is shown on this visit only, and so it
        # can never survive into a patient page render.
        admin_welcome_toast = session.pop('admin_welcome_toast', '')

        # The four big lists (pending appointments, approved patients,
        # My Patients, User Management) are NOT fetched here anymore. The
        # page loads them from their /admin/*_page endpoints the first time
        # their tab is opened (see showSection in admin_dashboard.html).
        # Opening the dashboard now only needs the cheap summary below.

        summary = self._overview_summary()
        pending_count = summary["pending_count"]
        approved_count = summary["approved_count"]
        total_patients = summary["total_patients"]
        urgency_counts = summary["urgency_counts"]
        total_income = summary["total_income"]
        total_outstanding = summary["total_outstanding"]
        unpaid_procedures = summary["unpaid_procedures"]

        # Recent Accepted Patients: one card per patient, not per procedure.
        # _fetch_approved_page returns Approve documents newest-accepted_at
        # first, so the first occurrence of each account is that patient's
        # latest acceptance. Deduplicate by account uid and take the 3 newest
        # distinct patients, so a patient with several re-booked procedures
        # shows once instead of once per procedure.
        recent_approve = self.cache.get("recent_approve")
        if recent_approve is None:
            recent_rows, _ = self._fetch_approved_page(page_size=25)
            seen_uids = set()
            recent_approve = []
            for row in recent_rows:
                uid = row.get("uid") or ""
                if uid and uid in seen_uids:
                    continue
                seen_uids.add(uid)
                recent_approve.append(row)
                if len(recent_approve) >= 3:
                    break
            self.cache.set("recent_approve", recent_approve,
                           ttl_seconds=self.SNAPSHOT_TTL_SECONDS)

        # =========================
        # RENDER TEMPLATE
        # =========================
        return render_template(
            "admin_dashboard.html",
            Appointment_clients=[],
            Approve=[],
            manageable_accounts=[],
            my_patients=[],
            admin_welcome_toast=admin_welcome_toast,
            pending_count=pending_count,
            approved_count=approved_count,
            total_patients=total_patients,
            urgency_counts=urgency_counts,
            recent_approve=recent_approve,
            total_income=total_income,
            total_outstanding=total_outstanding,
            unpaid_procedures=unpaid_procedures,
            my_patients_next_cursor="",
            manageable_accounts_next_cursor="",
            appointment_list_next_cursor="",
            approve_list_next_cursor="",
        )

    def _overview_summary(self):
        """
        The numbers behind the dashboard overview cards and charts.
        Shared by adminDashboard() (first page load) and
        admin_overview_counts() (refresh after a save, no page reload),
        so the two can never disagree.
        """
        # =========================
        # COUNTS (server-side aggregation, ~1 read per 1000 index entries)
        # =========================
        # Total patients must match the My Patients tab: that tab lists
        # accounts with visit history (an accepted appointment or completed
        # treatment), so count those accounts instead of every Patients doc,
        # which also holds records that never became a patient account.
        try:
            total_patients = (
                self.db.collection(self.Customer_Account)
                .where(filter=FieldFilter("has_history", "==", True))
                .count().get()[0][0].value
            )
        except Exception as e:
            print(f"TOTAL PATIENTS COUNT FALLBACK: {e}")
            total_patients = sum(
                1 for _, d in self._get_manageable_accounts_cached()
                if d.get("has_history")
            )

        pending_count = self.db.collection_group("appointments").count().get()[0][0].value

        # Accepted patients: distinct accounts with an approved appointment that
        # do not already have a completed treatment record. A patient who has
        # moved into Done_procedure is past the accepted stage and must not
        # inflate the accepted count.
        try:
            # Shared cached snapshot (was a full Approve scan on every load).
            # Same rule as before: every owning account counts once.
            approved_uids = {
                owner for _doc_id, owner, _data in self._get_approve_snapshot_cached()
                if owner
            }

            approved_count = len(approved_uids)
        except Exception as e:
            print(f"ACCEPTED COUNT FALLBACK: {e}")
            approved_count = self.db.collection_group("Approve").count().get()[0][0].value

        # Urgency cards: one count() per level. Needs a collection-group
        # index on UrgencyLevel; if it is missing, fall back to counting
        # page 1 of pending appointments (the old behaviour) and say so.
        urgency_counts = {"Emergency": 0, "Urgent": 0, "Normal": 0}
        try:
            for level in urgency_counts:
                urgency_counts[level] = (
                    self.db.collection_group("appointments")
                    .where(filter=FieldFilter("UrgencyLevel", "==", level))
                    .count().get()[0][0].value
                )
        except Exception as e:
            print(f"URGENCY COUNT FALLBACK (create a collection-group index on "
                  f"appointments.UrgencyLevel to fix): {e}")
            urgency_counts = {"Emergency": 0, "Urgent": 0, "Normal": 0}
            first_page, _ = self._fetch_appointments_page()
            for appt in first_page:
                level = appt.get("UrgencyLevel", "Normal")
                if level in urgency_counts:
                    urgency_counts[level] += 1

        # =========================
        # FINANCIAL CALCULATIONS (Step 2: cached, no full scan)
        # =========================
        try:
            stats_doc = self.db.collection("Stats").document("financial_summary").get()
            stats_data = stats_doc.to_dict() if stats_doc.exists else {}
            total_income = stats_data.get("total_income", 0.0)
            total_outstanding = stats_data.get("total_outstanding", 0.0)
            unpaid_procedures = stats_data.get("unpaid_procedures", 0)
        except Exception as e:
            print(f"Financial stats read error: {e}")
            total_income = 0.0
            total_outstanding = 0.0
            unpaid_procedures = 0

        return {
            "pending_count": pending_count,
            "approved_count": approved_count,
            "total_patients": total_patients,
            "urgency_counts": urgency_counts,
            "total_income": total_income,
            "total_outstanding": total_outstanding,
            "unpaid_procedures": unpaid_procedures,
        }

    def admin_overview_counts(self):
        """JSON for refreshing the overview cards/charts without a page reload."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        s = self._overview_summary()
        return jsonify({
            "success": True,
            "approvedCount": s["approved_count"],
            "pendingCount": s["pending_count"],
            "totalPatients": s["total_patients"],
            "urgencyCounts": s["urgency_counts"],
            "totalIncome": s["total_income"],
            "totalOutstanding": s["total_outstanding"],
            "unpaidProcedures": s["unpaid_procedures"],
        })

    def admin_dashboard_stats(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        period = request.args.get("period", "overall").strip().lower()
        if period not in ("today", "weekly", "monthly", "yearly", "overall"):
            period = "overall"
        today = datetime.now(PH_TZ).date()

        def int_arg(name, default):
            try:
                return int(request.args.get(name, default))
            except (TypeError, ValueError):
                return default

        first_year = today.year - 4

        if period == "today":
            # Optional &day=YYYY-MM-DD lets the admin look at any single day
            # (clamped to the same 5-year window the other pickers use).
            lowest_day = today.replace(year=first_year, month=1, day=1)
            raw_day = request.args.get("day", "").strip()
            try:
                picked_day = datetime.strptime(raw_day, "%Y-%m-%d").date()
            except (TypeError, ValueError):
                picked_day = today
            picked_day = max(lowest_day, min(picked_day, today))
            start_date = picked_day
            end_date = picked_day
            num_days = 1
            range_label = f"{picked_day:%B} {picked_day.day}, {picked_day.year}"
            extra = {
                "day": picked_day.isoformat(),
                "can_prev": picked_day > lowest_day,
                "can_next": picked_day < today,
            }
        elif period == "monthly":
            raw_month = request.args.get("month", "").strip()
            try:
                y, m = int(raw_month[:4]), int(raw_month[5:7])
                datetime(y, m, 1)
            except (TypeError, ValueError):
                y, m = today.year, today.month
            cur = (today.year, today.month)
            lowest = (first_year, 1)
            y, m = max(lowest, min((y, m), cur))
            start_date = today.replace(year=y, month=m, day=1)
            next_first = (today.replace(year=y + 1, month=1, day=1) if m == 12
                          else today.replace(year=y, month=m + 1, day=1))
            end_date = min(next_first - timedelta(days=1), today)
            num_days = (end_date - start_date).days + 1
            range_label = f"{start_date:%B} {y}"
            extra = {
                "month": f"{y}-{m:02d}",
                "can_prev": (y, m) > lowest,
                "can_next": (y, m) < cur,
            }
        elif period == "yearly":
            min_year = first_year
            year = max(min_year, min(int_arg("year", today.year), today.year))
            start_date = today.replace(year=year, month=1, day=1)
            end_date = today.replace(year=year, month=12, day=31)
            if year == today.year:
                end_date = min(end_date, today)
            range_label = str(year)
            extra = {
                "year": year,
                "can_prev": year > min_year,
                "can_next": year < today.year,
            }
        elif period == "weekly":
            max_week = (today - today.replace(year=first_year, month=1, day=1)).days // 7
            week = min(max(0, int_arg("week", 0)), max_week)
            # Week 0 = most recent completed week (ending yesterday), not current week
            end_date = today - timedelta(days=1 + 7 * week)
            start_date = end_date - timedelta(days=6)
            range_label = (f"{start_date:%b} {start_date.day} to {end_date:%b} {end_date.day}, {end_date.year}"
                           if start_date.year == end_date.year else
                           f"{start_date:%b} {start_date.day}, {start_date.year} to {end_date:%b} {end_date.day}, {end_date.year}")
            extra = {
                "week": week,
                "can_prev": week < max_week,
                "can_next": week > 0,
            }
        else:
            period = "overall"
            start_date = None
            end_date = None
            range_label = "All time"
            extra = {}

        def in_range(dt_str):
            if start_date is None:
                return True
            if not dt_str:
                return False
            s = str(dt_str).strip()
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                d = (dt.astimezone(PH_TZ) if dt.tzinfo else dt).date()
            except Exception:
                # appointment_date stored as "YYYY-MM-DD HH:MM"
                try:
                    d = datetime.fromisoformat(s[:10]).date()
                except Exception:
                    return False
            return start_date <= d <= end_date

        # accepted patients. Scanned BEFORE the patient list is built so the same
        # pass also collects each patient's booked service for that list (no
        # extra Firestore reads).
        approved_uids = set()
        procs_by_uid = {}

        def add_proc(uid, name):
            name = str(name or "").strip()
            if not uid or not name:
                return
            bucket = procs_by_uid.setdefault(str(uid).strip(), [])
            if name.lower() not in (n.lower() for n in bucket):
                bucket.append(name)

        try:
            for doc_id, uid, data in self._get_approve_snapshot_cached():
                if doc_id == "next_visit":
                    continue  # a suggestion, not an accepted appointment
                if period != "overall" and not in_range(data.get("accepted_at") or data.get("appointment_date")):
                    continue
                if uid:
                    approved_uids.add(uid)
                    svc = data.get("Service")
                    if isinstance(svc, (list, tuple)):
                        for one in svc:
                            add_proc(uid, one)
                    else:
                        add_proc(uid, svc)
            approved_count = len(approved_uids)
        except Exception as e:
            print("DASHBOARD STATS ACCEPTED ERROR:", e)
            approved_count = len(approved_uids)

        # Procedures actually recorded as done inside the period. Uses the
        # already-cached Done_procedure scan, so it costs no extra reads.
        try:
            for dp in self._get_done_procedures_cached():
                dp_uid = dp.get("_account_uid") or ""
                for p in dp.get("procedures", []) or []:
                    pdate = str(p.get("date", "")).strip()
                    if period != "overall" and not in_range(pdate):
                        continue
                    add_proc(dp_uid, p.get("procedure"))
        except Exception as e:
            print("DASHBOARD STATS PROCEDURES ERROR:", e)

        # total patients
        total_patients = 0
        patients_list = []
        patient_name_by_uid = {}
        try:
            for patient_id, pdata in self._get_patients_cached():
                account_uid = str(pdata.get("account_uid") or "").strip()
                if account_uid:
                    first = str(pdata.get("first_name", "")).strip()
                    middle = str(pdata.get("middle_name", "")).strip()
                    last = str(pdata.get("last_name", "")).strip()
                    full_name = " ".join(part for part in [first, middle, last] if part) or "Unnamed Patient"
                    patient_name_by_uid[account_uid] = full_name
            for uid, d in self._get_history_accounts_cached():
                if not d.get("has_history"):
                    continue
                account_uid = str(uid).strip()
                if period != "overall" and account_uid not in approved_uids \
                        and account_uid not in procs_by_uid:
                    continue
                total_patients += 1
                fallback = " ".join(
                    str(d.get(k) or "").strip() for k in ("firstname", "middlename", "lastname")
                ).strip() or "Unnamed Patient"
                patients_list.append({
                    "name": patient_name_by_uid.get(account_uid, fallback),
                    "procedures": procs_by_uid.get(account_uid, []),
                })
            patients_list.sort(key=lambda r: r["name"].lower())
        except Exception as e:
            print("DASHBOARD STATS TOTAL PATIENTS ERROR:", e)

        # Paginate the "Patients This Period" list (10 per page by default)
        try:
            _pp = int(request.args.get("page", 1))
        except (TypeError, ValueError):
            _pp = 1
        try:
            _pps = int(request.args.get("page_size", 10))
        except (TypeError, ValueError):
            _pps = 10
        if _pp < 1:
            _pp = 1
        if _pps < 1:
            _pps = 10
        if _pps > 100:
            _pps = 100
        _patients_total = len(patients_list)
        _patients_total_pages = max(1, (_patients_total + _pps - 1) // _pps)
        if _pp > _patients_total_pages:
            _pp = _patients_total_pages
        _patients_page_list = patients_list[(_pp - 1) * _pps:_pp * _pps]

        # pending requests + urgency
        pending_count = 0
        urgency_counts = {"Emergency": 0, "Urgent": 0, "Normal": 0}
        try:
            for _doc_id, _owner, data in self._get_appointments_snapshot_cached():
                if period != "overall" and not in_range(data.get("created_at") or data.get("appointment_date")):
                    continue
                pending_count += 1
                level = data.get("UrgencyLevel", "Normal")
                if level in urgency_counts:
                    urgency_counts[level] += 1
        except Exception as e:
            print("DASHBOARD STATS PENDING ERROR:", e)

        payload = {
            "success": True,
            "period": period,
            "approved_count": approved_count,
            "pending_count": pending_count,
            "total_patients": total_patients,
            "urgency_counts": urgency_counts,
            "patients": _patients_page_list,
            "patients_page": _pp,
            "patients_page_size": _pps,
            "patients_total": _patients_total,
            "patients_total_pages": _patients_total_pages,
            "range_label": range_label,
        }
        payload.update(extra)
        payload.update({
            "can_prev": extra.get("can_prev", False),
            "can_next": extra.get("can_next", False),
            "min_year": first_year,
            "max_year": today.year,
            "max_month": today.month,
            "min_date": f"{first_year}-01-01",
            "max_date": today.isoformat(),
        })
        return jsonify(payload)
    OWNER_DENTIST = "Dr. Julix Dionne Capizonda"

    def _clinic_overview_settings_dentists(self):
        """Names listed in Settings > Dentists (Settings/dentists). Never raises."""
        cached = self.cache.get("overview_settings_dentists")
        if cached is not None:
            return list(cached)
        names = []
        try:
            snap = self.db.collection("Settings").document("dentists").get()
            data = (snap.to_dict() or {}) if snap.exists else {}
            raw = data.get("dentists")
            if not isinstance(raw, list):
                raw = next((v for v in data.values() if isinstance(v, list)), [])
            for item in raw:
                if isinstance(item, dict):
                    item = item.get("name")
                nm = " ".join(str(item or "").split())
                if nm:
                    names.append(nm)
        except Exception as e:
            print("CLINIC OVERVIEW SETTINGS DENTISTS ERROR:", e)
            return names
        self.cache.set("overview_settings_dentists", list(names), ttl_seconds=300)
        return names

    def admin_clinic_overview(self):
        """Clinic Overview: one block per DENTIST listed in Settings, owner first.

        Whoever is signed in, every listed dentist is shown (the viewer's own
        name is never used). Each dentist gets today's schedule plus an activity
        summary for today and for the next 7 days (tomorrow .. today+7).
        Dr. Capizonda (the clinic owner) is always listed and always first.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        # Same answer for every signed-in admin, so one short cache is enough.
        cached_payload = self.cache.get("clinic_overview_payload")
        if cached_payload is not None:
            return jsonify(cached_payload)

        now = datetime.now(PH_TZ)
        today = now.date()
        week_days = [today + timedelta(days=i) for i in range(1, 8)]
        week_end = week_days[-1]
        greeting = ("Good Morning" if now.hour < 12
                    else "Good Afternoon" if now.hour < 18 else "Good Evening")

        def day_label(d):
            return f"{d:%a, %b} {d.day}"

        owner_key = self.normalize_dentist_name(self.OWNER_DENTIST)
        roster = {owner_key: {"name": self.OWNER_DENTIST, "owner": True}}
        for nm in self._clinic_overview_settings_dentists():
            key = self.normalize_dentist_name(nm)
            if not key or key in roster:
                continue
            bare = re.sub(r"^dr\.?\s+", "", nm, flags=re.I)
            roster[key] = {"name": "Dr. " + bare, "owner": False}

        def key_for(dentist_value):
            got = self.normalize_dentist_name(dentist_value)
            if not got:
                return None
            if got in roster:
                return got
            if len(got) >= 5:
                for k in roster:
                    if len(k) >= 5 and (got in k or k in got):
                        return k
            return None

        # per dentist: accepted rows by date, pending requests (all / by date)
        accepted = {k: {} for k in roster}
        pending_total = {k: 0 for k in roster}
        pending_by_day = {k: {} for k in roster}
        # Total patients per dentist = distinct patient accounts (the same set My
        # Patients lists) that have an accepted appointment OR a treatment record
        # under that dentist. Records with no dentist written belong to the owner.
        patient_sets = {k: set() for k in roster}
        clinic_accepted_today = 0   # clinic-wide totals: every doctor, assigned or not
        clinic_pending = 0
        now_mins = now.hour * 60 + now.minute
        try:
            history_uids = {uid for uid, _ in self._get_history_accounts_cached()}
        except Exception as e:
            print("CLINIC OVERVIEW HISTORY ACCOUNTS ERROR:", e)
            history_uids = set()

        def add_patient(k, uid, name=""):
            uid = str(uid or "").strip()
            if uid:
                if history_uids and uid not in history_uids:
                    return
                patient_sets[k].add(uid)
            elif name:
                patient_sets[k].add("name:" + name.lower())

        def appt_day_time(raw):
            txt = str(raw or "").strip()
            try:
                d = datetime.fromisoformat(txt[:10]).date()
            except Exception:
                return None, ""
            m = re.search(r"(\d{1,2}):(\d{2})", txt[10:])
            label = f"{int(m.group(1)) % 12 or 12}:{m.group(2)} {'AM' if int(m.group(1)) < 12 else 'PM'}" if m else ""
            return d, label

        try:
            for doc_id, owner_uid, data in self._get_approve_snapshot_cached():
                if doc_id == "next_visit":
                    continue
                d, label = appt_day_time(data.get("appointment_date"))
                if d == today:
                    clinic_accepted_today += 1
                mm = re.search(r"(\d{1,2}):(\d{2})", str(data.get("appointment_date") or "")[10:])
                mins = int(mm.group(1)) * 60 + int(mm.group(2)) if mm else None
                k = key_for(data.get("DentistName"))
                full = " ".join(str(data.get(f) or "").strip()
                                for f in ("FirstName", "MiddleName", "LastName")).split()
                if str(data.get("DentistName") or "").strip():
                    if k is not None:
                        add_patient(k, owner_uid, " ".join(full))
                else:
                    add_patient(owner_key, owner_uid, " ".join(full))
                if d is None or k is None or d < today or d > week_end:
                    continue
                svc = data.get("Service")
                if isinstance(svc, (list, tuple)):
                    svc_list = [str(x).strip() for x in svc if str(x or "").strip()]
                else:
                    svc_list = [s.strip() for s in str(svc or "").split(",") if s.strip()]
                accepted[k].setdefault(d, []).append({
                    "name": " ".join(full) or "Unnamed patient",
                    "service": ", ".join(svc_list),
                    "services": svc_list,
                    "time": label,
                    "_mins": mins,
                    "_sort": str(data.get("appointment_date") or ""),
                })
        except Exception as e:
            print("CLINIC OVERVIEW ACCEPTED ERROR:", e)

        # Treatment-record stats per dentist: treatments done this month, top
        # services this month, and money collected today / this week.
        today_str = today.isoformat()
        month_prefix = today.strftime("%Y-%m")
        week_start_str = (today - timedelta(days=today.weekday())).isoformat()
        month_stats = {k: {"count": 0, "services": {}} for k in roster}
        income = {k: {"today": 0.0, "week": 0.0} for k in roster}
        # Everyone who signs in to the admin panel may see income (clinic decision).
        show_income = True

        try:
            for data in self._get_done_procedures_cached():
                procs = data.get("procedures", [])
                if not isinstance(procs, list):
                    continue
                uid = str(data.get("_account_uid") or data.get("uid") or "").strip()
                for p in procs:
                    if not isinstance(p, dict):
                        continue
                    dn = str(p.get("dentist") or "").strip()
                    k = key_for(dn) if dn else owner_key
                    if k is not None:
                        add_patient(k, uid)
                        date_str = str(p.get("date") or "").strip()[:10]
                        if date_str.startswith(month_prefix):
                            ms = month_stats[k]
                            ms["count"] += 1
                            pn = str(p.get("procedure") or "").strip() or "Not specified"
                            ms["services"][pn] = ms["services"].get(pn, 0) + 1
                        for paid_on, paid in self._income_entries(p):
                            if week_start_str <= paid_on <= today_str:
                                income[k]["week"] += paid
                                if paid_on == today_str:
                                    income[k]["today"] += paid
        except Exception as e:
            print("CLINIC OVERVIEW TREATMENT RECORDS ERROR:", e)

        try:
            for _doc_id, _owner, data in self._get_appointments_snapshot_cached():
                clinic_pending += 1
                k = key_for(data.get("DentistName"))
                if k is None:
                    continue
                pending_total[k] += 1
                d, _ = appt_day_time(data.get("appointment_date"))
                if d is not None and today <= d <= week_end:
                    pending_by_day[k][d] = pending_by_day[k].get(d, 0) + 1
        except Exception as e:
            print("CLINIC OVERVIEW PENDING ERROR:", e)

        # Follow-ups (Reminders) still waiting that fall within the next 7 days.
        followups = {k: 0 for k in roster}
        try:
            rq = self.db.collection(self.REMINDERS).where(
                filter=FieldFilter("status", "in", list(self.REMINDER_ACTIVE)))
            for snap in rq.limit(500).stream():
                r = snap.to_dict() or {}
                d, _ = appt_day_time(r.get("appointment_date"))
                k = key_for(r.get("DentistName"))
                if d is None or k is None or d < today or d > week_end:
                    continue
                followups[k] += 1
        except Exception as e:
            print("CLINIC OVERVIEW FOLLOW-UPS ERROR:", e)

        # Unread patient messages (one clinic-wide inbox, not per dentist).
        unread_messages = 0
        try:
            unread_messages = int(
                self.db.collection(self.Conversations)
                .where(filter=FieldFilter("unread_admin", ">", 0))
                .count().get()[0][0].value)
        except Exception as e:
            print("CLINIC OVERVIEW UNREAD ERROR:", e)

        # Closed / partly blocked days from today through the coming week.
        closed_days = []
        try:
            blocked = {b["date"]: b for b in self._load_blocked_slots()}
            for d in [today] + week_days:
                b = blocked.get(d.isoformat())
                if b and (b.get("full_day") or b.get("blocked_times")):
                    closed_days.append({
                        "label": "Today" if d == today else day_label(d),
                        "full_day": bool(b.get("full_day")),
                        "partial": len(b.get("blocked_times") or []),
                        "reason": str(b.get("reason") or "").strip()[:80],
                    })
        except Exception as e:
            print("CLINIC OVERVIEW BLOCKED DAYS ERROR:", e)

        def summarize(rows, pending):
            """rows: accepted rows for a period; pending: pending requests dated in it."""
            rows = sorted(rows, key=lambda r: r["_sort"])
            counts = {}
            for r in rows:
                for s in (r["services"] or ["Service not specified"]):
                    counts[s] = counts.get(s, 0) + 1
            services = [{"name": n, "count": c}
                        for n, c in sorted(counts.items(), key=lambda x: (-x[1], x[0].lower()))][:6]
            timed = [r["time"] for r in rows if r["time"]]
            return {
                "accepted": len(rows),
                "pending": pending,
                "patients": len({r["name"].lower() for r in rows}),
                "services": services,
                "first_time": timed[0] if timed else "",
                "last_time": timed[-1] if timed else "",
            }

        def public(rows):
            out = []
            for r in sorted(rows, key=lambda r: r["_sort"]):
                out.append({"name": r["name"], "service": r["service"], "time": r["time"]})
            return out

        order = [owner_key] + sorted((k for k in roster if k != owner_key),
                                     key=lambda k: roster[k]["name"].lower())
        dentists = []
        for k in order:
            today_rows = accepted[k].get(today, [])
            today_sum = summarize(today_rows, pending_by_day[k].get(today, 0))

            days, week_rows, busiest = [], [], None
            for d in week_days:
                rows = accepted[k].get(d, [])
                week_rows.extend(rows)
                entry = {
                    "label": day_label(d),
                    "accepted": len(rows),
                    "pending": pending_by_day[k].get(d, 0),
                    "schedule": public(rows)[:12],
                }
                days.append(entry)
                if rows and (busiest is None or len(rows) > busiest["accepted"]):
                    busiest = entry
            week_sum = summarize(week_rows, sum(pending_by_day[k].get(d, 0) for d in week_days))
            week_sum["range_label"] = f"{day_label(week_days[0])} - {day_label(week_end)}"
            week_sum["busiest_day"] = busiest["label"] if busiest else ""
            week_sum["busiest_count"] = busiest["accepted"] if busiest else 0
            week_sum["days"] = days

            # Up next: the next accepted appointment still ahead today, else the
            # first one in the coming 7 days.
            left_today = [r for r in sorted(today_rows, key=lambda r: r["_sort"])
                          if r["_mins"] is None or r["_mins"] >= now_mins]
            up_next = None
            if left_today:
                r = left_today[0]
                up_next = {"name": r["name"], "service": r["service"], "time": r["time"],
                           "day_label": "Today", "is_today": True}
            else:
                for d in week_days:
                    rows = sorted(accepted[k].get(d, []), key=lambda r: r["_sort"])
                    if rows:
                        r = rows[0]
                        up_next = {"name": r["name"], "service": r["service"], "time": r["time"],
                                   "day_label": day_label(d), "is_today": False}
                        break

            try:
                open_today = len(self._braces_open_times(today_str, roster[k]["name"]))
            except Exception as e:
                print("CLINIC OVERVIEW OPEN SLOTS ERROR:", e)
                open_today = None
            top_services = [
                {"name": n, "count": c}
                for n, c in sorted(month_stats[k]["services"].items(),
                                   key=lambda x: (-x[1], x[0].lower()))][:5]

            dentists.append({
                "name": roster[k]["name"],
                "owner": roster[k]["owner"],
                "accepted_today": today_sum["accepted"],
                "pending_requests": pending_total[k],
                "total_patients": len(patient_sets[k]),
                "up_next": up_next,
                "left_today": len(left_today),
                "followups_due": followups[k],
                "open_today": open_today,
                "month": {"treatments": month_stats[k]["count"], "services": top_services},
                "income": ({"today": round(income[k]["today"], 2), "week": round(income[k]["week"], 2)}
                           if show_income else None),
                "schedule": public(today_rows)[:12],
                "today": today_sum,
                "week": week_sum,
            })

        payload = {
            "success": True,
            "greeting": greeting,
            "date_label": f"{now:%A, %B} {now.day}, {now.year}",
            "month_label": f"{now:%B %Y}",
            "notices": {"unread_messages": unread_messages, "closed_days": closed_days,
                        "backup": self._backup_overview()},
            "clinic": {
                "accepted_today": clinic_accepted_today,
                "pending_requests": clinic_pending,
                "total_patients": len(history_uids) if history_uids
                                  else len(set().union(*patient_sets.values())),
            },
            "dentists": dentists,
        }
        self.cache.set("clinic_overview_payload", payload, ttl_seconds=300)
        return jsonify(payload)

    def search_patients(self):
        if not session.get('admin_logged_in'):
            return jsonify([]), 403

        query = str((request.get_json(silent=True) or {}).get("q", "")).strip().lower()

        # One letter is enough: the admin booking box suggests patients as
        # soon as something is typed. A single letter only matches the START
        # of a name, so it does not return half the clinic.
        if len(query) < 1:
            return jsonify([])

        MAX_RESULTS = 20

        # uid -> account data, from the cache User Management already uses.
        # This replaces one Firestore read per matching patient.
        accounts_by_uid = {
            uid: data for uid, data in self._get_manageable_accounts_cached()
        }

        results = []

        for doc_id, data in self._get_patients_cached():
            first = str(data.get("first_name", "")).strip()
            middle = str(data.get("middle_name", "")).strip()
            last = str(data.get("last_name", "")).strip()

            full_name = " ".join(part for part in [first, middle, last] if part)

            name_parts = [p.lower() for p in (first, middle, last) if p]
            starts = (
                any(p.startswith(query) for p in name_parts)
                or full_name.lower().startswith(query)
            )
            if len(query) == 1:
                matched = starts
            else:
                matched = starts or query in full_name.lower()
            if not matched:
                continue

            account_uid = data.get("account_uid") or ""
            email = data.get("email", "") or accounts_by_uid.get(account_uid, {}).get("email", "")

            results.append({
                "patient_id": doc_id,
                "account_uid": account_uid,
                "firstname": first,
                "middlename": middle,
                "lastname": last,
                "name": full_name,
                "email": email,
                "birthday": data.get("birthday", ""),
                "_rank": 0 if starts else 1,
            })

        # Names that START with what was typed come first.
        results.sort(key=lambda r: (r["_rank"], r["name"].lower()))
        results = results[:MAX_RESULTS]
        for r in results:
            r.pop("_rank", None)

        return jsonify(results)
    
    def check_duplicate_patient(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        data = request.get_json(silent=True) or {}
        first_name = str(data.get("first_name", "")).strip()
        last_name = str(data.get("last_name", "")).strip()
        middle_name = str(data.get("middle_name", "")).strip()
        birthday = str(data.get("birthday", "")).strip()

        if not first_name or not last_name:
            return jsonify({"match": False})

        existing_patient = self.find_patient(
            first_name=first_name,
            middle_name=middle_name,
            last_name=last_name,
            birthday=birthday
        )

        if not existing_patient:
            return jsonify({"match": False})

        return jsonify({
            "match": True,
            "patient_id": existing_patient["patient_id"],
            "first_name": existing_patient.get("first_name", ""),
            "middle_name": existing_patient.get("middle_name", ""),
            "last_name": existing_patient.get("last_name", ""),
            "has_account": bool(existing_patient.get("account_uid"))
        })

    def admin_patient_details(self, patient_id):
        """Address / nationality / religion / occupation for one patient,
        used to prefill the Edit Patient modal (the full get_patient
        payload also carries chart images, far too heavy for that)."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            patient_doc = self.db.collection(
                self.Doc_Patients
            ).document(str(patient_id).strip()).get()
            account_uid = ""
            if patient_doc.exists:
                account_uid = (patient_doc.to_dict() or {}).get("account_uid") or ""
            details = self._patient_details_for(account_uid)
            return jsonify({"success": True, **details})
        except Exception as e:
            print("ADMIN PATIENT DETAILS ERROR:", e)
            return jsonify({"success": False, "message": "Could not load details"}), 500

    def update_patient(self):
        """
        Update a patient's basic info from the admin "My Patients" table.

        Updates the Customer_Account document (the account used for
        login/booking), and keeps the canonical Patients record in
        sync when one is linked.
        """

        if not session.get('admin_logged_in'):
            return jsonify({
                "success": False,
                "message": "Unauthorized"
            }), 403

        uid = request.form.get("uid", "").strip()
        patient_id = request.form.get("patient_id", "").strip()

        first_name = bleach.clean(
            request.form.get("first_name", "").strip()
        )

        middle_name = bleach.clean(
            request.form.get("middle_name", "").strip()
        )

        last_name = bleach.clean(
            request.form.get("last_name", "").strip()
        )
        last_name = self.add_suffix(last_name, request.form.get("Suffix", ""))

        contact_number = bleach.clean(
            request.form.get("contact_number", "").strip()
        )

        email = bleach.clean(
            request.form.get("email", "").strip()
        )

        # NEW: Sex is auto-pulled from the patient's most recent appointment
        # (see approve()/admin_create_appointment()), but admins can still
        # correct it here. Stored on Customer_Account as last_sex.
        sex = bleach.clean(
            request.form.get("sex", "").strip()
        )

        # Civil status is only ever written to the appointment documents, so
        # an admin correcting it here is the way it gets onto the account
        # (and therefore onto the My Patients / User Management tables).
        # Whitelisted so a hand-rolled POST cannot write junk.
        civil_status = bleach.clean(
            request.form.get("civil_status", "").strip()
        )

        CIVIL_STATUS_ALLOWED = (
            "", "Single", "Married", "Widowed", "Separated", "Divorced"
        )

        if civil_status not in CIVIL_STATUS_ALLOWED:
            return jsonify({
                "success": False,
                "message": "Invalid civil status"
            }), 400

        # Optional personal details. Only touched when the form actually
        # sent them, so an older client can never wipe saved values.
        details_sent = any(
            k in request.form for k in self.PROFILE_EXTRA_KEYS
        )
        details_override = {}
        if details_sent:
            for k in self.PROFILE_EXTRA_KEYS:
                v = bleach.clean(request.form.get(k, "").strip())
                details_override[k] = v[:300]

        # Birthday is the editable source of truth; Age is never stored, it is
        # always derived from it by compute_age_and_birth_year(). A blank value
        # means "leave the saved birthday alone" so an edit that only touches
        # the phone number can never wipe it.
        birthday = bleach.clean(
            request.form.get("birthday", "").strip()
        )

        if birthday:
            try:
                parsed_birthday = datetime.strptime(birthday, "%Y-%m-%d").date()
            except ValueError:
                return jsonify({
                    "success": False,
                    "message": "Birthday must be a valid date"
                }), 400

            if (parsed_birthday > datetime.now(UTC).date()
                    or parsed_birthday.year < 1900):
                return jsonify({
                    "success": False,
                    "message": "Birthday is out of range"
                }), 400

        if not uid:
            return jsonify({
                "success": False,
                "message": "Account UID is required"
            }), 400

        if not first_name or not last_name:
            return jsonify({
                "success": False,
                "message": "First name and last name are required"
            }), 400

        try:

            account_ref = self.db.collection(
                self.Customer_Account
            ).document(uid)

            if not account_ref.get().exists:
                return jsonify({
                    "success": False,
                    "message": "Account not found"
                }), 404

            # The birthday lives on the Patients record, not the account.
            # Check that it exists BEFORE writing anything, so a rejected
            # birthday cannot leave the name/contact half-saved.
            if birthday:
                birthday_ref_exists = False
                if patient_id:
                    birthday_ref_exists = self.db.collection(
                        self.Doc_Patients
                    ).document(patient_id).get().exists

                if not birthday_ref_exists:
                    return jsonify({
                        "success": False,
                        "message": "This account has no linked patient record, "
                                   "so a birthday cannot be saved."
                    }), 400

            if details_sent:
                # Admin edits win over what the appointments say; a blank
                # removes the admin value for that field.
                account_ref.update({
                    f"profile_override.{k}": (v if v else firestore.DELETE_FIELD)
                    for k, v in details_override.items()
                })

            account_ref.update({
                "firstname": first_name,
                "middlename": middle_name,
                "lastname": last_name,
                "contact_number": contact_number,
                "email": email,
                "last_sex": sex,
                "CivilStatus": civil_status,
                # Google accounts carry a "name" copied from the Google
                # profile. Keep it in step with the parts the admin just
                # saved, or every screen that prefers "name" would keep
                # showing the stale Google value until the user re-signed in.
                "name": f"{first_name} {last_name}".strip()
            })

            # Keep the canonical Patients record in sync, if linked.
            if patient_id:

                patient_ref = self.db.collection(
                    self.Doc_Patients
                ).document(patient_id)

                if patient_ref.get().exists:

                    patient_ref.update({
                        "first_name": first_name,
                        "middle_name": middle_name,
                        "last_name": last_name,

                        "first_name_normalized":
                            self.normalize_patient_name(first_name),

                        "middle_name_normalized":
                            self.normalize_patient_name(middle_name),

                        "last_name_normalized":
                            self.normalize_last_name(last_name),

                        "email": email,

                        **({"birthday": birthday} if birthday else {})
                    })
                    self._invalidate_patients_cache()

            self._invalidate_accounts_cache()
            self.cache.invalidate(f"identity_fb:{uid}")

            age, _birth_year = self.compute_age_and_birth_year(birthday)

            return jsonify({
                "success": True,
                "message": "Patient updated successfully",
                "birthday": birthday,
                "age": age
            })

        except Exception as e:

            print("UPDATE PATIENT ERROR:", e)

            return jsonify({
                "success": False,
                "message": "Something went wrong. Please try again."
            }), 500

    def toggle_user_block(self):
        """
        Block or unblock a patient's account via a custom Firestore
        flag (Customer_Account.disabled). Checked manually at login
        time for both manual (email/password) and Google sign-in, so
        it works the same way regardless of how the account signs in.
        """

        if not session.get('admin_logged_in'):
            return jsonify({
                "success": False,
                "message": "Unauthorized"
            }), 403

        uid = request.form.get("uid", "").strip()
        disabled = request.form.get("disabled", "").strip().lower() == "true"

        if not uid:
            return jsonify({
                "success": False,
                "message": "Account UID is required"
            }), 400

        try:
            account_ref = self.db.collection(
                self.Customer_Account
            ).document(uid)

            if not account_ref.get().exists:
                return jsonify({
                    "success": False,
                    "message": "Account not found"
                }), 404

            update_data = {"disabled": disabled}
            if disabled:
                update_data["disabled_at"] = datetime.now(UTC).isoformat()
            else:
                update_data["disabled_at"] = firestore.DELETE_FIELD

            account_ref.set(update_data, merge=True)
            self._invalidate_accounts_cache()

            return jsonify({
                "success": True,
                "disabled": disabled,
                "message": "Account blocked" if disabled else "Account unblocked"
            })

        except Exception as e:
            print("TOGGLE USER BLOCK ERROR:", e)
            return jsonify({
                "success": False,
                "message": "Something went wrong. Please try again."
            }), 500

    def delete_patient(self):
        """
        My Patients delete: removes the patient's RECORDS only.

        The patient's appointments, accepted appointments and treatment /
        payment records are deleted, and so is the canonical Patients
        document. The patient's LOGIN account is kept, so they can still
        sign in and book again; it simply stops being listed in My Patients.
        (Deleting the login itself is done from User Management.)

        Exceptions, where there is no login worth keeping, so the whole
        account document goes too:
          - a walk-in placeholder account ("walkin_*"), and
          - an account whose login was already deleted from User Management.

        Firestore does not delete subcollections when a parent document is
        deleted, so they are cleared explicitly.
        """

        if not session.get('admin_logged_in'):
            return jsonify({
                "success": False,
                "message": "Unauthorized"
            }), 403

        uid = request.form.get("uid", "").strip()
        patient_id = request.form.get("patient_id", "").strip()

        if not uid:
            return jsonify({
                "success": False,
                "message": "Account UID is required"
            }), 400

        try:

            account_ref = self.db.collection(
                self.Customer_Account
            ).document(uid)

            account_snap = account_ref.get()

            if account_snap.exists:
                account_data = account_snap.to_dict() or {}

                for sub_name in (
                    self.Appointment_cliets,
                    "Approve",
                    "Done_procedure",
                    self.TREATMENT_PLAN_SUB
                ):
                    for sub_doc in account_ref.collection(sub_name).stream():
                        sub_doc.reference.delete()
                        # Phase 3: take this treatment record out of the daily aggregates.
                        if sub_name == "Done_procedure":
                            self._agg_remove_done_doc(sub_doc)

                if uid.startswith("walkin_") or account_data.get("login_removed"):
                    account_ref.delete()
                else:
                    # Keep the login, but it no longer has any patient history
                    # (this is what puts a person in "My Patients").
                    account_ref.update({
                        "has_history": False,
                        "last_approved_at": ""
                    })

                self._invalidate_accounts_cache()
                self._invalidate_financial_cache()

            if patient_id:

                patient_ref = self.db.collection(
                    self.Doc_Patients
                ).document(patient_id)

                if patient_ref.get().exists:
                    patient_ref.delete()
                    self._invalidate_patients_cache()

            return jsonify({
                "success": True,
                "message": "Patient records deleted. Their login account was kept."
            })

        except Exception as e:

            print("DELETE PATIENT ERROR:", e)

            return jsonify({
                "success": False,
                "message": "Something went wrong. Please try again."
            }), 500

    def delete_account(self):
        """
        User Management delete: removes the LOGIN only, never patient records.

        - The sign-in is removed (Firebase Auth user, for email/password
          accounts) and the account disappears from User Management.
        - If the account has anything to keep (a linked Patients record, or
          appointments / treatment / payment records), the account document
          and its records are KEPT, just flagged login_removed. The patient
          stays in My Patients. Records are deleted there, never here.
        - If there is nothing to keep (a plain visitor), the account is
          deleted completely.
        - When the same person signs in again, _welcome_back_account()
          reconnects them to the kept records automatically.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        uid = request.form.get("uid", "").strip()
        if not uid:
            return jsonify({"success": False, "message": "Account UID is required"}), 400
        if uid.startswith("walkin_"):
            return jsonify({
                "success": False,
                "message": "Walk-in patients are removed from My Patients."
            }), 400

        try:
            account_ref = self.db.collection(self.Customer_Account).document(uid)
            snap = account_ref.get()
            data = (snap.to_dict() or {}) if snap.exists else {}

            keeps_records = False
            if snap.exists:
                linked = (
                    self.db.collection(self.Doc_Patients)
                    .where(filter=FieldFilter("account_uid", "==", uid))
                    .limit(1)
                    .stream()
                )
                keeps_records = any(True for _ in linked)
                if not keeps_records:
                    for sub_name in (self.Appointment_cliets, "Approve", "Done_procedure"):
                        if any(True for _ in account_ref.collection(sub_name).limit(1).stream()):
                            keeps_records = True
                            break

            if snap.exists:
                if keeps_records:
                    now_iso = datetime.now(UTC).isoformat()
                    account_ref.set({
                        "login_removed": True,
                        "login_removed_at": now_iso,
                        "removed_email": str(data.get("email") or "").strip().lower(),
                        "last_logout": now_iso,
                    }, merge=True)
                else:
                    account_ref.delete()

            # Remove the sign-in itself. Google accounts are not stored in
            # Firebase Auth here, so "not found" is expected and fine.
            auth_warning = None
            try:
                auth.delete_user(uid)
            except auth.UserNotFoundError:
                pass
            except Exception as auth_err:
                print("AUTH DELETE ERROR:", auth_err)
                auth_warning = (
                    "Account removed from the list, but the login could "
                    "not be fully removed."
                )

            self._invalidate_accounts_cache()
            self._invalidate_patients_cache()

            if auth_warning:
                message = auth_warning
            elif keeps_records:
                message = "Account deleted. Patient records were kept in My Patients."
            else:
                message = "Account deleted."
            return jsonify({
                "success": True,
                "message": message,
                "records_kept": keeps_records
            })

        except Exception as e:
            print("DELETE ACCOUNT ERROR:", e)
            return jsonify({
                "success": False,
                "message": "Something went wrong. Please try again."
            }), 500

    def _welcome_back_account(self, uid, verified_email=""):
        """
        Called when someone signs in. If their login had been deleted from
        User Management, bring them back to the records that were kept.

        1. Same account id (Google sign-in always has the same id): just
           clear the login_removed flag; every record is still attached.
        2. A different id (an email/password account that was deleted and
           registered again): move the kept records onto the new account
           and repoint the patient record. Only done for a VERIFIED email,
           so nobody can claim someone else's records by typing their address.
        Never raises.
        """
        try:
            ref = self.db.collection(self.Customer_Account).document(uid)
            snap = ref.get()
            if snap.exists and (snap.to_dict() or {}).get("login_removed"):
                ref.update({
                    "login_removed": firestore.DELETE_FIELD,
                    "login_removed_at": firestore.DELETE_FIELD,
                    "removed_email": firestore.DELETE_FIELD,
                })
                self._invalidate_accounts_cache()

            email_l = str(verified_email or "").strip().lower()
            if not email_l or not snap.exists:
                return

            old_docs = (
                self.db.collection(self.Customer_Account)
                .where(filter=FieldFilter("removed_email", "==", email_l))
                .stream()
            )
            for old in old_docs:
                old_uid = old.id
                old_data = old.to_dict() or {}
                if old_uid == uid or not old_data.get("login_removed"):
                    continue

                # Carry identity details over into blank fields of the new account.
                new_data = (ref.get().to_dict() or {})
                fill = {
                    k: old_data[k]
                    for k in ("firstname", "middlename", "lastname", "birthday",
                              "contact_number", "sex", "CivilStatus")
                    if old_data.get(k) and not new_data.get(k)
                }
                if fill:
                    ref.update(fill)

                self.merge_patient_accounts(old_uid, uid)

                for p in (
                    self.db.collection(self.Doc_Patients)
                    .where(filter=FieldFilter("account_uid", "==", old_uid))
                    .stream()
                ):
                    p.reference.update({"account_uid": uid})

                print(f"Reconnected kept records from {old_uid} to {uid}")

            self._invalidate_patients_cache()
            self._invalidate_accounts_cache()
            self._invalidate_financial_cache()
        except Exception as e:
            print("WELCOME BACK ACCOUNT ERROR:", e)

    def update_treatment_record(self):
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        patient_id = request.form.get("patient_id", "").strip()
        done_doc_id = request.form.get("done_doc_id", "").strip()
        proc_index_raw = request.form.get("proc_index", "").strip()

        if not patient_id or not done_doc_id or proc_index_raw == "":
            return jsonify({"success": False, "message": "Missing required fields"}), 400

        try:
            proc_index = int(proc_index_raw)
        except ValueError:
            return jsonify({"success": False, "message": "Invalid procedure index"}), 400

        # Resolve the account behind this patient (server-side, don't trust client for this)
        patient_ref = self.db.collection(self.Doc_Patients).document(patient_id)
        patient_doc = patient_ref.get()

        if not patient_doc.exists:
            return jsonify({"success": False, "message": "Patient not found"}), 404

        account_uid = patient_doc.to_dict().get("account_uid") or ""

        if not account_uid:
            return jsonify({"success": False, "message": "Patient has no linked account"}), 404

        done_ref = (
            self.db.collection(self.Customer_Account)
            .document(account_uid)
            .collection("Done_procedure")
            .document(done_doc_id)
        )

        done_doc = done_ref.get()

        if not done_doc.exists:
            return jsonify({"success": False, "message": "Treatment record not found"}), 404

        procedures = done_doc.to_dict().get("procedures", [])

        if proc_index < 0 or proc_index >= len(procedures):
            return jsonify({"success": False, "message": "Procedure index out of range"}), 400

        existing = procedures[proc_index]

        updated_value = self.safe_float(request.form.get("value", existing.get("value", 0)))
        updated_paid = self.safe_float(request.form.get("paid", existing.get("paid", 0)))
        old_paid = self.safe_float(existing.get("paid", 0))
        old_balance = self.safe_float(existing.get("balance", 0))
        is_follow_up = bool(existing.get("plan_ref"))
        has_payment_log = bool(existing.get("plan_id")) or isinstance(existing.get("payments"), list)
        if is_follow_up:
            # A follow-up visit never carries a charge of its own.
            updated_value = 0.0
            updated_paid = 0.0
        elif has_payment_log:
            # Fee Paid may be corrected directly (e.g. a wrongly entered
            # amount), but it still cannot exceed the procedure's value.
            if updated_value + 0.005 < updated_paid:
                return jsonify({
                    "success": False,
                    "message": "Value cannot be lower than what has already been paid."
                }), 400
        new_balance = round(updated_value - updated_paid, 2)

        edited_fields = {
            "date": bleach.clean(request.form.get("date", existing.get("date", ""))),
            "tooth": bleach.clean(request.form.get("tooth", existing.get("tooth", ""))),
            "procedure": bleach.clean(request.form.get("procedure", existing.get("procedure", ""))),
            "dentist": bleach.clean(request.form.get("dentist", existing.get("dentist", ""))),
            "value": updated_value,
            "paid": updated_paid,
            "balance": round(updated_value - updated_paid, 2),
            "next_appointment": bleach.clean(request.form.get("next_appointment", existing.get("next_appointment", ""))),
            "medicine": bleach.clean(request.form.get("medicine", existing.get("medicine", ""))),
            "medicine_qty": bleach.clean(request.form.get("medicine_qty", existing.get("medicine_qty", ""))),
            "notes": bleach.clean(request.form.get("notes", existing.get("notes", ""))),
            "status": existing.get("status", "") if is_follow_up else ("Paid" if new_balance <= 0 else "Not Paid")
        }
        new_row = dict(existing)      # keeps plan_id / payments / plan_ref
        new_row.update(edited_fields)

        # Keep the payment log in step, so money added by an edit counts today.
        if not is_follow_up:
            log = [dict(x) for x in (existing.get("payments") or []) if isinstance(x, dict)]
            old_date = str(existing.get("date") or "")
            if not log and old_paid > 0:
                log.append({"id": uuid.uuid4().hex[:12], "date": old_date,
                            "amount": old_paid, "method": "Not recorded", "recorded_by": ""})
            for x in log:       # visit date corrected: move its same-day payments too
                if x.get("date") == old_date:
                    x["date"] = new_row["date"]
            added = round(updated_paid - old_paid, 2)
            if added > 0:
                log.append({"id": uuid.uuid4().hex[:12], "date": self._plan_today(),
                            "amount": added, "method": "Not recorded",
                            "recorded_by": session.get("admin_uid", "")})
            excess = round(sum(self.safe_float(x.get("amount", 0)) for x in log) - updated_paid, 2)
            for x in reversed(log):     # Fee Paid lowered: trim the newest entries
                if excess <= 0:
                    break
                cut = min(excess, self.safe_float(x.get("amount", 0)))
                x["amount"] = round(self.safe_float(x.get("amount", 0)) - cut, 2)
                excess = round(excess - cut, 2)
            new_row["payments"] = [x for x in log if self.safe_float(x.get("amount", 0)) > 0]
        procedures[proc_index] = new_row

        try:
            done_ref.update({
                "procedures": procedures,
                "has_unpaid": self._agg_has_unpaid(procedures),
                "updated_at": firestore.SERVER_TIMESTAMP
            })

            # NEW: incrementally update cached financial stats
            delta_income = updated_paid - old_paid
            delta_outstanding = new_balance - old_balance
            delta_unpaid = (1 if new_balance > 0 else 0) - (1 if old_balance > 0 else 0)

            self.db.collection("Stats").document("financial_summary").set({
                "total_income": firestore.Increment(delta_income),
                "total_outstanding": firestore.Increment(delta_outstanding),
                "unpaid_procedures": firestore.Increment(delta_unpaid)
            }, merge=True)

            # Phase 3: keep the daily aggregates in step (never raises).
            self._agg_apply_rows(add=[procedures[proc_index]], remove=[existing])

            # =================================================
            # REFRESH "NEXT VISIT" SUGGESTION FOR THIS RECORD
            # =================================================
            # Same rule as save_dental_record: last row (top to bottom)
            # in THIS treatment record that has a next_appointment date
            # wins. Keeps the patient's "My Schedule" guide in sync if
            # the dentist corrects the date later.
            next_appt_date = ""
            next_appt_service = ""
            next_appt_dentist = ""

            for p in procedures:
                if p.get("next_appointment"):
                    next_appt_date = p["next_appointment"]
                    next_appt_service = p.get("procedure", "")
                    next_appt_dentist = p.get("dentist", "")

            next_visit_ref = (
                self.db.collection(self.Customer_Account)
                .document(account_uid)
                .collection("Approve")
                .document("next_visit")
            )

            # Orthodontic Braces becomes a date-only proposal with a 10 day
            # decision window; every other procedure is unchanged.
            self._write_next_visit(
                next_visit_ref, patient_id, account_uid,
                next_appt_date, next_appt_service, next_appt_dentist
            )
            self._reminders_sync(account_uid, patient_id, done_doc_id, procedures)

            self._invalidate_financial_cache()

            return jsonify({"success": True, "message": "Treatment record updated successfully"})

        except Exception as e:
            print("UPDATE TREATMENT RECORD ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def delete_treatment_record(self):
        """
        Remove a single procedure row from a Done_procedure document.

        Mirrors update_treatment_record() deliberately: the account is
        resolved from the Patient ID server-side (never trusted from the
        client), and the cached financial stats plus the "next visit"
        suggestion are kept in sync by SUBTRACTING the removed row's
        contribution, so deleting a row can never leave the totals
        double-counted or pointing at a row that no longer exists.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        patient_id = request.form.get("patient_id", "").strip()
        done_doc_id = request.form.get("done_doc_id", "").strip()
        proc_index_raw = request.form.get("proc_index", "").strip()

        if not patient_id or not done_doc_id or proc_index_raw == "":
            return jsonify({"success": False, "message": "Missing required fields"}), 400

        try:
            proc_index = int(proc_index_raw)
        except ValueError:
            return jsonify({"success": False, "message": "Invalid procedure index"}), 400

        patient_ref = self.db.collection(self.Doc_Patients).document(patient_id)
        patient_doc = patient_ref.get()

        if not patient_doc.exists:
            return jsonify({"success": False, "message": "Patient not found"}), 404

        account_uid = patient_doc.to_dict().get("account_uid") or ""

        if not account_uid:
            return jsonify({"success": False, "message": "Patient has no linked account"}), 404

        done_ref = (
            self.db.collection(self.Customer_Account)
            .document(account_uid)
            .collection("Done_procedure")
            .document(done_doc_id)
        )

        done_doc = done_ref.get()

        if not done_doc.exists:
            return jsonify({"success": False, "message": "Treatment record not found"}), 404

        procedures = done_doc.to_dict().get("procedures", [])

        if proc_index < 0 or proc_index >= len(procedures):
            return jsonify({"success": False, "message": "Procedure index out of range"}), 400

        target = procedures[proc_index]
        target_plan_id = target.get("plan_id") if isinstance(target, dict) else None
        if target_plan_id and not target.get("plan_ref"):
            for other in self._plan_done_col(account_uid).stream():
                for r in (other.to_dict() or {}).get("procedures", []):
                    if isinstance(r, dict) and r.get("plan_ref") == target_plan_id:
                        return jsonify({
                            "success": False,
                            "message": "This plan still has follow-up visits. Delete those first."
                        }), 409

        removed = procedures.pop(proc_index)
        removed_paid = self.safe_float(removed.get("paid", 0))
        removed_balance = self.safe_float(removed.get("balance", 0))

        try:
            if procedures:
                done_ref.update({
                    "procedures": procedures,
                    "has_unpaid": self._agg_has_unpaid(procedures),
                    "updated_at": firestore.SERVER_TIMESTAMP
                })
            else:
                # That was the last row in this treatment record, so drop
                # the whole document (and its chart image with it) instead
                # of leaving an empty shell that still counts as history.
                done_ref.delete()

            self.db.collection("Stats").document("financial_summary").set({
                "total_income": firestore.Increment(-removed_paid),
                "total_outstanding": firestore.Increment(-removed_balance),
                "unpaid_procedures": firestore.Increment(-(1 if removed_balance > 0 else 0))
            }, merge=True)

            # Phase 3: keep the daily aggregates in step (never raises).
            self._agg_apply_rows(remove=[removed])

            # =================================================
            # REFRESH "NEXT VISIT" SUGGESTION FOR THIS RECORD
            # =================================================
            # Same rule as update_treatment_record(): last row (top to
            # bottom) in THIS treatment record that has a next_appointment
            # date wins, so the suggestion can never point at a row that
            # was just deleted.
            next_appt_date = ""
            next_appt_service = ""
            next_appt_dentist = ""

            for p in procedures:
                if p.get("next_appointment"):
                    next_appt_date = p["next_appointment"]
                    next_appt_service = p.get("procedure", "")
                    next_appt_dentist = p.get("dentist", "")

            next_visit_ref = (
                self.db.collection(self.Customer_Account)
                .document(account_uid)
                .collection("Approve")
                .document("next_visit")
            )

            # Orthodontic Braces becomes a date-only proposal with a 10 day
            # decision window; every other procedure is unchanged.
            self._write_next_visit(
                next_visit_ref, patient_id, account_uid,
                next_appt_date, next_appt_service, next_appt_dentist
            )
            self._reminders_sync(account_uid, patient_id, done_doc_id, procedures)

            self._invalidate_financial_cache()

            return jsonify({
                "success": True,
                "message": "Treatment record deleted successfully",
                "remaining": len(procedures)
            })

        except Exception as e:
            print("DELETE TREATMENT RECORD ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def get_patient(self, uid):
        """
        Get patient information.

        Compatibility behavior:
        - If the supplied value is a Firebase UID, load Customer_Account/{uid}
        - If the supplied value is a Patient ID such as P-000001,
        load Patients/{patient_id} and then use account_uid when available.

        Access: admins (any record) and the account owner themselves.
        The patient profile page calls this for the logged-in patient's
        own records, dental history and payments, so the owner must be
        allowed through, not just staff.
        """
        
        if not self._is_owner_or_admin(uid):
            return jsonify({"error": "Unauthorized"}), 403

        # ============================================================
        # 1. CHECK IF THIS IS A PATIENT ID
        # ============================================================

        patient_ref = self.db.collection(
            self.Doc_Patients
        ).document(uid)

        patient_doc = patient_ref.get()

        if patient_doc.exists:
            patient_data = patient_doc.to_dict()

            patient_id = patient_doc.id
            account_uid = patient_data.get("account_uid")

            data = {
                "patient_id": patient_id,
                "uid": account_uid or "",
                "account_uid": account_uid or "",

                "first_name": (
                    patient_data.get("first_name")
                    or patient_data.get("firstname")
                    or ""
                ),

                "middle_name": (
                    patient_data.get("middle_name")
                    or patient_data.get("middlename")
                    or ""
                ),

                "last_name": (
                    patient_data.get("last_name")
                    or patient_data.get("lastname")
                    or ""
                ),

                "birthday": patient_data.get("birthday", ""),

                "email": patient_data.get("email", ""),

                # Normalised sex key -- see the note in the account-uid
                # branch below. Prefer the account's latest accepted value.
                "sex": str(
                    patient_data.get("sex")
                    or patient_data.get("Sex")
                    or ""
                ).strip(),

                "full_name": (
                    f"{patient_data.get('first_name', '')} "
                    f"{patient_data.get('middle_name', '')} "
                    f"{patient_data.get('last_name', '')}"
                ).strip(),

                "account_type": (
                    "Account"
                    if account_uid
                    else "No Account"
                )
            }

            # ========================================================
            # IF PATIENT HAS AN ACCOUNT, GET ACCOUNT INFORMATION
            # ========================================================

            if account_uid:

                account_ref = (
                    self.db
                    .collection(self.Customer_Account)
                    .document(account_uid)
                )

                account_doc = account_ref.get()

                if account_doc.exists:

                    account_data = account_doc.to_dict()

                    data["email"] = (
                        account_data.get("email")
                        or data["email"]
                    )

                    data["contact_number"] = (
                        account_data.get("contact_number")
                        or account_data.get("ContactNumber")
                        or ""
                    )

                    # The account keeps the most recently accepted
                    # appointment's sex as "last_sex", which is fresher than
                    # whatever the patient document still holds.
                    data["sex"] = str(
                        account_data.get("last_sex")
                        or data.get("sex")
                        or ""
                    ).strip()
            if account_uid:
                for _k, _v in self._patient_details_for(account_uid).items():
                    if _v or _k not in data:
                        data[_k] = _v

            visit_history = []
            if account_uid:
                done_docs = (
                    self.db.collection(self.Customer_Account)
                    .document(account_uid)
                    .collection("Done_procedure")
                    .order_by("updated_at")
                    .stream()
            )
            
                for done in done_docs:
                    done_data = done.to_dict()
                    chart_image = done_data.get("chart_image", "")
                    # Firestore returns SERVER_TIMESTAMP fields as
                    # Timestamp objects. The patient profile's
                    # notification dots compare them as ISO strings.
                    updated_at = done_data.get("updated_at", "")
                    if hasattr(updated_at, "isoformat"):
                        updated_at = updated_at.isoformat()
                    for p_index, p in enumerate(done_data.get("procedures", [])):
                        visit_history.append({
                            "done_doc_id": done.id,
                            "proc_index": p_index,
                            "plan_id": p.get("plan_id", ""),
                            "plan_ref": p.get("plan_ref", ""),
                            "payments": self._public_payments(p.get("payments")),
                            "paid_on_plan": p.get("paid_on_plan", 0),
                            "dentist": p.get("dentist", ""),
                            "date": p.get("date", ""),
                            "procedure": p.get("procedure", ""),
                            "paid": p.get("paid", 0),
                            "balance": p.get("balance", 0),
                            "value": p.get("value", 0),
                            "tooth": p.get("tooth", ""),
                            "status": p.get("status", ""),
                            "next_appointment": p.get("next_appointment", ""),
                            "medicine": p.get("medicine", ""),
                            "chart_image": chart_image,
                            "updated_at": str(updated_at or "")
                        })

            data["Done_procedure"] = visit_history
            return data

        # ============================================================
        # 2. OLD SYSTEM: TREAT SUPPLIED VALUE AS FIREBASE UID
        # ============================================================

        doc_ref = (
            self.db
            .collection(self.Customer_Account)
            .document(uid)
        )

        doc = doc_ref.get()

        if not doc.exists:
            return {
                "error": "Patient not found"
            }

        data = doc.to_dict()

        data["uid"] = doc.id
        data["account_uid"] = doc.id

        # ============================================================
        # 3. FIND LINKED PATIENT RECORD
        # ============================================================

        patient_query = (
            self.db
            .collection(self.Doc_Patients)
            .where(
                filter=FieldFilter("account_uid", "==", uid)
            )
            .limit(1)
            .stream()
        )

        linked_patient = None

        for patient in patient_query:
            linked_patient = patient
            break

        if linked_patient:
            patient_data = linked_patient.to_dict()

            data["patient_id"] = linked_patient.id

            data["middle_name"] = (
                patient_data.get("middle_name")
                or ""
            )

            data["birthday"] = (
                patient_data.get("birthday")
                or data.get("birthday")
                or ""
            )

        else:
            # Old account that has not been linked yet
            data["patient_id"] = ""

        # ============================================================
        # 4. NORMALIZE EXISTING ACCOUNT NAME FIELDS
        # ============================================================

        first = (
            data.get("firstname")
            or data.get("first_name")
            or ""
        )

        middle = (
            data.get("middlename")
            or data.get("middle_name")
            or ""
        )

        last = (
            data.get("lastname")
            or data.get("last_name")
            or ""
        )

        data["first_name"] = first
        data["middle_name"] = middle
        data["last_name"] = last

        data["full_name"] = (
            data.get("name")
            or f"{first} {middle} {last}".strip()
        )

        data["account_type"] = (
            data.get("provider", "password").capitalize()
        )

        # Expose the patient's sex under one stable key. It is stored under
        # three different names depending on where you look: "last_sex" on the
        # account (the latest accepted appointment), "Sex" on individual
        # Approve records, and "sex" on the patient document. Callers had to
        # know which document a value came from, and a patient whose Approve
        # record predates the field simply got nothing back.
        data["sex"] = str(
            data.get("last_sex")
            or data.get("sex")
            or data.get("Sex")
            or ""
        ).strip()
        for _k, _v in self._patient_details_for(uid).items():
            if _v or _k not in data:
                data[_k] = _v

        visit_history = []
        done_docs = (
            self.db.collection(self.Customer_Account)
            .document(uid)
            .collection("Done_procedure")
            .stream()
        )
        for done in done_docs:
            done_data = done.to_dict()
            chart_image = done_data.get("chart_image", "")
            # Firestore returns SERVER_TIMESTAMP fields as
            # Timestamp objects. The patient profile's
            # notification dots compare them as ISO strings.
            updated_at = done_data.get("updated_at", "")
            if hasattr(updated_at, "isoformat"):
                updated_at = updated_at.isoformat()
            for p_index, p in enumerate(done_data.get("procedures", [])):
                visit_history.append({
                    "done_doc_id": done.id,
                    "proc_index": p_index,
                    "plan_id": p.get("plan_id", ""),
                    "plan_ref": p.get("plan_ref", ""),
                    "payments": self._public_payments(p.get("payments")),
                    "paid_on_plan": p.get("paid_on_plan", 0),
                    "dentist": p.get("dentist", ""),
                    "date": p.get("date", ""),
                    "procedure": p.get("procedure", ""),
                    "paid": p.get("paid", 0),
                    "balance": p.get("balance", 0),
                    "value": p.get("value", 0),
                    "tooth": p.get("tooth", ""),
                    "status": p.get("status", ""),
                    "next_appointment": p.get("next_appointment", ""),
                    "medicine": p.get("medicine", ""),
                    "chart_image": chart_image,
                    "updated_at": str(updated_at or "")
                })

        data["Done_procedure"] = visit_history

        return data
    

    def adminLogin(self):
        # Handle Google OAuth POST
        if request.method == "POST":
            token = request.form.get("token", "")
            if not token:
                flash("Invalid authentication token.", "error")
                return redirect(url_for("adminLogin"))
            
            try:
                google_account = id_token.verify_oauth2_token(token, google_requests.Request(), self.CLIENT_ID)
                
                email = google_account.get("email", "")
                name = google_account.get("name", "Admin")
                uid = google_account.get("sub", "")
                
                if not email:
                    flash("Unable to get email from Google account.", "error")
                    return redirect(url_for("adminLogin"))
                
                allowed = self.ADMIN_EMAILS | self.DEVELOPER_EMAILS | self.DENTIST_EMAILS
                if not google_account.get("email_verified") or email.lower() not in allowed:
                    print(
                        f"ADMIN LOGIN DENIED: email={email!r} "
                        f"verified={google_account.get('email_verified')} "
                        f"in_list={email.lower() in allowed} "
                        f"staff_emails_loaded={len(allowed)}"
                    )
                    flash("This account is not authorized.", "error")
                    return redirect(url_for("adminLogin"))
                
                
                role = self.role_for_email(email)
                self.db.collection("Admin").document(uid).set({
                    "uid": uid,
                    "email": email,
                    "name": name,
                    "provider": "google",
                    "role": role,
                    "last_login": datetime.now(UTC).isoformat()
                }, merge=True)
                
                # Set admin session
                session['admin_logged_in'] = True
                session['admin_email'] = email
                session['admin_name'] = name
                session['admin_uid'] = uid
                session['admin_role'] = role
                session['admin_sid'] = uuid.uuid4().hex
                session['admin_last_activity'] = datetime.now(UTC).isoformat()
                
                greeting = {"developer": "Developer", "dentist": "Dr."}.get(role, "Admin")
                session['admin_welcome_toast'] = f"Welcome back, {greeting} {name}!"
                return redirect(url_for("adminDashboard"))
                
            except ValueError as e:
                print(f"Google auth error: {e}")
                flash("Invalid Google token. Please try again.", "error")
                return redirect(url_for("adminLogin"))
            except Exception as e:
                print(f"Admin login error: {e}")
                flash("Login failed. Please try again.", "error")
                return redirect(url_for("adminLogin"))
        
        # GET request - show login page
        if session.get('admin_logged_in'):
            return redirect(url_for("adminDashboard"))
        
        return render_template("admin_login.html", google_client_id=self.CLIENT_ID)

    def update_profile_details(self):
        """Patient edits the address / nationality / religion / occupation
        shown on their profile. Stored as profile_override (the same place
        the admin's Edit Patient writes), which wins over what old
        appointments say. A blank field removes the override, so the value
        from the latest booking shows again."""
        uid = session.get("uid", "")
        if not uid:
            return jsonify({"success": False, "message": "Not logged in"}), 401

        def tidy(value, limit):
            value = re.sub(r"[<>\r\n\t]+", " ", str(value or ""))
            return " ".join(value.split())[:limit]

        values = {
            "address": tidy(request.form.get("address"), 200),
            "nationality": tidy(request.form.get("nationality"), 60),
            "religion": tidy(request.form.get("religion"), 60),
            "occupation": tidy(request.form.get("occupation"), 80),
        }
        try:
            account_ref = self.db.collection(self.Customer_Account).document(str(uid))
            if not account_ref.get().exists:
                return jsonify({"success": False, "message": "Account not found."}), 404
            account_ref.update({
                f"profile_override.{k}": (v if v else firestore.DELETE_FIELD)
                for k, v in values.items()
            })
            return jsonify({
                "success": True,
                "message": "Your details were updated.",
                "details": self._patient_details_for(uid)
            })
        except Exception as e:
            print("UPDATE PROFILE DETAILS ERROR:", e)
            return jsonify({"success": False, "message": "Could not save your details. Please try again."}), 500

    def update_profile(self):
        try:
            uid = session.get("uid", "")
            new_firstname = request.form.get("new_firstname", "").strip()
            new_lastname = request.form.get("new_lastname", "").strip()
            new_phone = request.form.get("new_phone", "").strip()
            new_birthday = request.form.get("new_birthday", "").strip()

            # Optional middle name / sex / civil status. Only touched when the
            # form actually sent them, so an older page can never wipe them.
            middle_sent = "new_middlename" in request.form
            new_middlename = " ".join(bleach.clean(
                request.form.get("new_middlename", "")
            ).split())[:60]
            sex_sent = "new_sex" in request.form
            new_sex = bleach.clean(request.form.get("new_sex", "").strip())
            civil_sent = "new_civil_status" in request.form
            new_civil_status = bleach.clean(
                request.form.get("new_civil_status", "").strip()
            )

            if new_sex not in ("", "Male", "Female") or new_civil_status not in (
                "", "Single", "Married", "Widowed", "Separated", "Divorced"
            ):
                flash("Please choose a valid sex and civil status.", "error")
                return redirect(request.referrer)

            if not uid:
                flash("Unable to identify your account.", "error")
                return redirect(url_for("index"))

            # Optional birthday (YYYY-MM-DD). Left blank = keep what is on file.
            if new_birthday:
                try:
                    bday_date = datetime.strptime(new_birthday[:10], "%Y-%m-%d").date()
                except ValueError:
                    flash("Please enter a valid birthday.", "error")
                    return redirect(request.referrer)
                today_ph = datetime.now(PH_TZ).date()
                if bday_date > today_ph or bday_date.year < today_ph.year - 120:
                    flash("Please enter a valid birthday.", "error")
                    return redirect(request.referrer)
                new_birthday = bday_date.isoformat()

            if not new_firstname:
                flash("First name is required.", "error")
                return redirect(request.referrer)

            # Find account using UID
            accounts = self.db.collection("Customer_Account").where(
                filter=FieldFilter("uid", "==", uid)
            ).limit(1).stream()

            account_doc = None

            for doc in accounts:
                account_doc = doc
                break

            if account_doc is None:
                flash("Account not found.", "error")
                return redirect(request.referrer)

            # Get existing account data
            account_data = account_doc.to_dict()

            # Check account provider
            provider = account_data.get("provider", "")

            if provider == "google":
                # Google accounts: update name and also store first/last name
                full_name = f"{new_firstname} {new_lastname}".strip()
                account_update = {
                    "name": full_name,
                    "firstname": new_firstname,
                    "lastname": new_lastname,
                    "contact_number": new_phone
                }
                if new_birthday:
                    account_update["birthday"] = new_birthday
                account_doc.reference.update(account_update)
                session["name"] = full_name

            else:
                # Password accounts: update firstname + lastname
                account_update = {
                    "firstname": new_firstname,
                    "lastname": new_lastname,
                    "contact_number": new_phone
                }
                if new_birthday:
                    account_update["birthday"] = new_birthday
                account_doc.reference.update(account_update)
                session["name"] = f"{new_firstname} {new_lastname}".strip()

            # Same field names the admin's Edit Patient writes, so My Patients
            # and the appointment forms read the patient's edits.
            identity_update = {}
            if middle_sent:
                identity_update["middlename"] = new_middlename
            if sex_sent:
                identity_update["last_sex"] = new_sex
            if civil_sent:
                identity_update["CivilStatus"] = new_civil_status
            if identity_update:
                account_doc.reference.update(identity_update)
                if middle_sent:
                    try:
                        linked = self.db.collection(self.Doc_Patients).where(
                            filter=FieldFilter("account_uid", "==", account_doc.id)
                        ).limit(1).get()
                        if linked:
                            linked[0].reference.update({
                                "middle_name": new_middlename,
                                "middle_name_normalized":
                                    self.normalize_patient_name(new_middlename),
                            })
                            self._invalidate_patients_cache()
                    except Exception as e:
                        print("UPDATE PROFILE MIDDLE NAME SYNC ERROR:", e)
                self._invalidate_accounts_cache()

            # Keep the clinic's Patients record in step with the new birthday
            # so name + birthday matching never sees two different dates.
            if new_birthday:
                try:
                    linked = self.db.collection(self.Doc_Patients).where(
                        filter=FieldFilter("account_uid", "==", account_doc.id)
                    ).limit(1).get()
                    if linked:
                        linked[0].reference.update({"birthday": new_birthday})
                        self._invalidate_patients_cache()
                    self._invalidate_accounts_cache()
                except Exception as e:
                    print("UPDATE PROFILE BIRTHDAY SYNC ERROR:", e)

            flash("Profile updated successfully!", "success")

            return redirect(url_for("p_profile"))

        except Exception as e:
            print(f"Update profile error: {e}")
            flash("Failed to update profile. Please try again.", "error")
            return redirect(request.referrer)
        

    def upload_profile_pic(self):
        try:
            uid = session.get('uid', '')
            
            if not uid:
                return jsonify({"success": False, "message": "Not authenticated"}), 401
            
            if 'profile_pic' not in request.files:
                return jsonify({"success": False, "message": "No file uploaded"}), 400
            
            file = request.files['profile_pic']
            
            if file.filename == '':
                return jsonify({"success": False, "message": "No file selected"}), 400
            
            # Re-save every upload as a small square JPEG, so a huge, sideways
            # or damaged phone photo can never break the page.
            data = file.read(10 * 1024 * 1024 + 1)
            if len(data) > 10 * 1024 * 1024:
                return jsonify({"success": False, "message": "That photo is too large (10 MB max)."}), 400
            try:
                image = Image.open(io.BytesIO(data))
                image = ImageOps.exif_transpose(image).convert("RGBA")
                flat = Image.new("RGB", image.size, "white")
                flat.paste(image, mask=image.getchannel("A"))
                flat = ImageOps.fit(flat, (512, 512))
            except Exception:
                return jsonify({"success": False, "message": "That file is not a readable picture."}), 400

            save_folder = os.path.join("static", "profile_pics")
            os.makedirs(save_folder, exist_ok=True)
            new_filename = f"{uid}.jpg"
            flat.save(os.path.join(save_folder, new_filename), "JPEG", quality=88)
            for old_file in os.listdir(save_folder):
                if old_file.startswith(uid + ".") and old_file != new_filename:
                    os.remove(os.path.join(save_folder, old_file))

            # ?v= makes phones and other devices load the new picture
            profile_pic_url = f"/static/profile_pics/{new_filename}?v={int(datetime.now(UTC).timestamp())}"
            user_ref = self.db.collection(self.Customer_Account).document(uid)
            
            if user_ref.get().exists:
                user_ref.update({"profile_pic": profile_pic_url, "profile_pic_removed": False})
                session['profile_pic'] = profile_pic_url
            else:
                return jsonify({"success": False, "message": "User not found"}), 404
            
            return jsonify({
                "success": True,
                "message": "Profile picture updated successfully",
                "profile_pic_url": profile_pic_url
            })
            
        except Exception as e:
            print(f"Upload profile pic error: {e}")
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500
        
    

    def remove_profile_pic(self):
        try:
            uid = session.get('uid', '')
            if not uid:
                return jsonify({"success": False, "message": "Not authenticated"}), 401
            user_ref = self.db.collection(self.Customer_Account).document(uid)
            if not user_ref.get().exists:
                return jsonify({"success": False, "message": "User not found"}), 404
            # The flag stops the next Google login from putting the photo back.
            user_ref.update({"profile_pic": "", "profile_pic_removed": True})
            session['profile_pic'] = ''
            save_folder = os.path.join("static", "profile_pics")
            if os.path.isdir(save_folder):
                for old_file in os.listdir(save_folder):
                    if old_file.startswith(uid + "."):
                        os.remove(os.path.join(save_folder, old_file))
            return jsonify({"success": True})
        except Exception as e:
            print(f"Remove profile pic error: {e}")
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def service_detail(self, service_id):
        name = session.get('name', 'Guest')
        email = session.get('email', '')
        uid = session.get('uid', '')
        profile_pic = ''

        service = self.get_service_page(service_id)
        
        if not service:
            abort(404)

        profile_pic = self._get_profile_pic(uid, email)
            
        return render_template('service.html', service=service, name=name, email=email, uid=uid, profile_pic=profile_pic)
    

    def dental_location(self):
        name = session.get('name', 'Guest')
        email = session.get('email', '')
        uid = session.get('uid', '')
        profile_pic = ''

        profile_pic = self._get_profile_pic(uid, email)
            
        return render_template("location.html",name=name, email=email, profile_pic=profile_pic)
    
    def privacy_policy(self):
        name = session.get('name', 'Guest')
        return render_template(
            "privacy_policy.html",
            name=name,
            last_updated=datetime.now(UTC).strftime("%B %d, %Y")
        )

    def terms_of_service(self):
        name = session.get('name', 'Guest')
        return render_template(
            "terms_of_service.html",
            name=name,
            last_updated=datetime.now(UTC).strftime("%B %d, %Y")
        )
    

    def prac(self):
        return render_template("prac.html")
    

    def medical_records(self):
        return render_template("medical_records.html")
    
    
    
    

    def safe_float(self, value):
        try:
            return float(value)
        except:
            return 0
    
    
    

    # =====================================================================
    # BILLING CLEAN-UP (one-time, admin only)
    # Old records saved every visit of a multi-visit treatment as its own
    # charge with the full price repeated. This finds those groups and merges
    # each into one plan (+ follow-up rows, + payment log). Preview writes
    # nothing; Apply only touches the groups the admin ticks, and re-checks
    # them against fresh data first. Running it again is harmless: rows that
    # were already merged carry plan_id / plan_ref and are skipped.
    # =====================================================================
    BC_MULTI_VISIT = ("orthodontic braces", "dentures (pustiso)", "crowns and bridges", "root canal treatment")
    BC_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="csrf-token" content="{{ csrf_token() }}">
<title>Billing clean-up</title>
<style>
 body{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:24px;color:#1b2b44;background:#f4f7fb}
 h1{color:#0d47a1;margin:0 0 6px} .sub{color:#546e7a;margin:0 0 18px;max-width:880px;line-height:1.5}
 button{padding:10px 18px;border-radius:9px;border:1px solid #0d47a1;background:#0d47a1;color:#fff;font-weight:700;cursor:pointer;margin-right:8px}
 button.secondary{background:#fff;color:#0d47a1} button[disabled]{opacity:.5;cursor:default}
 .box{background:#fff;border:1px solid #dde5f0;border-radius:12px;padding:14px 18px;margin:14px 0}
 table{border-collapse:collapse;width:100%;background:#fff} th,td{padding:8px 10px;border-bottom:1px solid #e3eaf3;text-align:left;font-size:13px;vertical-align:top}
 th{background:#e8eef7} .likely{color:#1b7f3b;font-weight:700} .check{color:#b26a00;font-weight:700} .blocked{color:#c62828;font-weight:700}
 .rows div{white-space:nowrap} #msg{margin:10px 0;font-weight:600}
</style></head><body>
<h1>Billing clean-up</h1>
<p class="sub">Finds treatments that were saved once per visit with the full price repeated (like braces), and merges each
group into one plan with its follow-up visits. <strong>Preview changes nothing.</strong> Before you apply, export a Firestore
backup. Groups marked "check" may be separate treatments that just share a price, so they start unticked.</p>
<button id="previewBtn" onclick="preview()">Preview</button>
<button id="applyBtn" class="secondary" onclick="apply()" disabled>Apply selected merges</button>
<div id="msg"></div><div id="summary"></div><div id="groups"></div>
<script>
 var csrf=(document.querySelector('meta[name="csrf-token"]')||{}).content||"";
 function peso(n){return "\u20b1"+Number(n||0).toLocaleString("en-PH",{maximumFractionDigits:2});}
 function el(t,c,txt){var e=document.createElement(t);if(c)e.className=c;if(txt!==undefined)e.textContent=txt;return e;}
 function msg(t){document.getElementById("msg").textContent=t||"";}
 async function preview(){
  msg("Scanning every treatment record...");document.getElementById("applyBtn").disabled=true;
  var r=await fetch("/admin/billing_cleanup/preview",{headers:{"X-CSRFToken":csrf}});var d=await r.json();
  if(!d.success){msg(d.message||"Failed.");return;}
  msg(d.groups.length?"":"Nothing to merge. Your data has no repeated-price groups.");
  var s=document.getElementById("summary");s.textContent="";var b=el("div","box");
  b.appendChild(el("div","","Rows scanned: "+d.rows_scanned+"  |  Groups found: "+d.groups.length+"  |  Applicable now: "+d.groups.filter(function(g){return !g.blocked}).length));
  b.appendChild(el("div","","Outstanding balance now: "+peso(d.totals.outstanding_before)+"  \u2192  after merging every applicable group: "+peso(d.totals.outstanding_after_all)));
  b.appendChild(el("div","","Unpaid procedures now: "+d.totals.unpaid_before+"  \u2192  "+d.totals.unpaid_after_all));
  s.appendChild(b);
  var g=document.getElementById("groups");g.textContent="";
  if(!d.groups.length)return;
  var t=el("table");var h=t.createTHead().insertRow();
  ["Merge","Patient","Procedure","Plan value","Rows (date \u00b7 tooth \u00b7 paid)","Outstanding before \u2192 after","Confidence"].forEach(function(x){h.appendChild(el("th","",x));});
  var tb=t.createTBody();
  d.groups.forEach(function(x){
   var tr=tb.insertRow();var c=tr.insertCell();var cb=document.createElement("input");cb.type="checkbox";cb.value=x.id;cb.disabled=!!x.blocked;cb.checked=!x.blocked&&x.confidence==="likely";cb.className="gsel";c.appendChild(cb);
   tr.insertCell().textContent=x.patient_name+(x.patient_id?" ("+x.patient_id+")":"");
   tr.insertCell().textContent=x.procedure;tr.insertCell().textContent=peso(x.value);
   var rc=tr.insertCell();rc.className="rows";x.rows.forEach(function(r){rc.appendChild(el("div","",(r.date||"-")+" \u00b7 "+(r.tooth||"-")+" \u00b7 "+peso(r.paid)));});
   tr.insertCell().textContent=peso(x.outstanding_before)+" \u2192 "+peso(x.outstanding_after);
   var cf=tr.insertCell();cf.appendChild(el("span",x.blocked?"blocked":x.confidence,x.blocked?x.blocked:(x.confidence==="likely"?"likely":"check")));
  });
  g.appendChild(t);document.getElementById("applyBtn").disabled=false;
 }
 async function apply(){
  var ids=Array.prototype.map.call(document.querySelectorAll(".gsel:checked"),function(c){return c.value;});
  if(!ids.length){msg("Tick at least one group.");return;}
  if(!window.confirm("Merge "+ids.length+" group(s)? Make sure you have a Firestore backup first."))return;
  if(window.prompt('Type MERGE to confirm')!=="MERGE"){msg("Cancelled.");return;}
  msg("Applying...");document.getElementById("applyBtn").disabled=true;
  var fd=new FormData();ids.forEach(function(i){fd.append("group_ids[]",i);});fd.append("confirm","MERGE");
  var r=await fetch("/admin/billing_cleanup/apply",{method:"POST",body:fd,headers:{"X-CSRFToken":csrf}});var d=await r.json();
  msg(d.message||(d.success?"Done.":"Failed."));if(d.success)preview();
 }
</script></body></html>
"""

    def _bc_scan(self):
        """Every Done_procedure doc (rows only, no chart images) plus the
        candidate groups. Returns (docs, groups, totals)."""
        docs = {}
        for snap in self.db.collection_group("Done_procedure").select(["procedures", "updated_at"]).stream():
            acct = snap.reference.parent.parent.id
            d = snap.to_dict() or {}
            updated = d.get("updated_at", "")
            if hasattr(updated, "isoformat"):
                updated = updated.isoformat()
            docs[(acct, snap.id)] = {
                "procedures": [dict(r) if isinstance(r, dict) else r for r in d.get("procedures", [])],
                "updated": str(updated or ""),
            }

        names = {}
        for snap in self.db.collection(self.Doc_Patients).stream():
            pd = snap.to_dict() or {}
            acct = pd.get("account_uid")
            if acct:
                full = " ".join(filter(None, [
                    pd.get("first_name") or pd.get("firstname") or "",
                    pd.get("middle_name") or pd.get("middlename") or "",
                    pd.get("last_name") or pd.get("lastname") or "",
                ])).strip()
                names[acct] = (snap.id, full)

        rows_scanned = 0
        income = outstanding = 0.0
        unpaid = 0
        buckets = {}
        for (acct, doc_id), info in docs.items():
            for idx, r in enumerate(info["procedures"]):
                if not isinstance(r, dict):
                    continue
                rows_scanned += 1
                paid = self.safe_float(r.get("paid", 0))
                bal = self.safe_float(r.get("balance", 0))
                value = self.safe_float(r.get("value", 0))
                income += paid
                outstanding += bal
                if bal > 0:
                    unpaid += 1
                if r.get("plan_id") or r.get("plan_ref"):
                    continue                      # already migrated / new-style
                if value <= 0 or paid >= value - 0.005:
                    continue                      # free or fully paid: its own sale
                key = (acct, str(r.get("procedure", "")).strip().lower(), round(value, 2))
                buckets.setdefault(key, []).append((
                    str(r.get("date", "") or ""), info["updated"], doc_id, idx, r))

        groups = []
        out_after_all = outstanding
        unpaid_after_all = unpaid
        for (acct, proc_key, value), members in buckets.items():
            if len(members) < 2:
                continue
            members.sort(key=lambda m: (m[0], m[1], m[2], m[3]))
            sum_paid = round(sum(self.safe_float(m[4].get("paid", 0)) for m in members), 2)
            before_out = round(sum(self.safe_float(m[4].get("balance", 0)) for m in members), 2)
            before_unpaid = sum(1 for m in members if self.safe_float(m[4].get("balance", 0)) > 0)
            after_out = round(value - sum_paid, 2)
            blocked = ""
            if sum_paid > value + 0.005:
                blocked = "Payments add up to more than the value. Fix by hand."
            paying_rows = sum(1 for m in members if self.safe_float(m[4].get("paid", 0)) > 0)
            likely = proc_key in self.BC_MULTI_VISIT or paying_rows >= 2
            keys = sorted(f"{m[2]}:{m[3]}" for m in members)
            gid = hashlib.sha1((acct + "|" + ",".join(keys)).encode("utf-8")).hexdigest()[:16]
            pid, pname = names.get(acct, ("", acct))
            groups.append({
                "id": gid,
                "account_uid": acct,
                "patient_id": pid,
                "patient_name": pname or "(unknown patient)",
                "procedure": str(members[0][4].get("procedure", "")),
                "value": value,
                "rows": [{
                    "key": f"{m[2]}:{m[3]}",
                    "date": m[0],
                    "tooth": m[4].get("tooth", ""),
                    "paid": self.safe_float(m[4].get("paid", 0)),
                } for m in members],
                "outstanding_before": before_out,
                "outstanding_after": after_out,
                "confidence": "likely" if likely else "check",
                "blocked": blocked,
                "_members": members,
                "_sum_paid": sum_paid,
            })
            if not blocked:
                out_after_all += after_out - before_out
                unpaid_after_all += (1 if after_out > 0 else 0) - before_unpaid

        groups.sort(key=lambda g: (g["patient_name"].lower(), g["procedure"].lower()))
        totals = {
            "income": round(income, 2),
            "outstanding_before": round(outstanding, 2),
            "outstanding_after_all": round(out_after_all, 2),
            "unpaid_before": unpaid,
            "unpaid_after_all": unpaid_after_all,
        }
        return docs, groups, totals, rows_scanned

    def billing_cleanup_page(self):
        if not self._is_admin():
            return "Unauthorized", 403
        return render_template_string(self.BC_PAGE)

    def billing_cleanup_preview(self):
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            _docs, groups, totals, rows_scanned = self._bc_scan()
            public = [{k: v for k, v in g.items() if not k.startswith("_") and k != "account_uid"} for g in groups]
            return jsonify({"success": True, "rows_scanned": rows_scanned, "groups": public, "totals": totals})
        except Exception as e:
            print("BILLING CLEANUP PREVIEW ERROR:", e)
            return jsonify({"success": False, "message": "Could not scan the records."}), 500

    def billing_cleanup_apply(self):
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        if request.form.get("confirm") != "MERGE":
            return jsonify({"success": False, "message": "Confirmation missing."}), 400
        wanted = set(request.form.getlist("group_ids[]"))
        if not wanted:
            return jsonify({"success": False, "message": "No groups selected."}), 400
        try:
            docs, groups, _totals, _n = self._bc_scan()       # fresh data, not the preview's
            touched = set()
            merged = skipped = 0
            for g in groups:
                if g["id"] not in wanted:
                    continue
                if g["blocked"]:
                    skipped += 1
                    continue
                members = g["_members"]          # oldest first
                value = g["value"]
                plan_id = uuid.uuid4().hex
                payments = []
                for m in members:
                    amt = self.safe_float(m[4].get("paid", 0))
                    if amt > 0:
                        payments.append({
                            "id": uuid.uuid4().hex[:12],
                            "date": m[0],
                            "amount": amt,
                            "method": "Not recorded",
                            "recorded_by": "migration",
                        })
                new_paid = g["_sum_paid"]
                new_bal = round(value - new_paid, 2)
                status = "Paid" if new_bal <= 0 else "Not Paid"
                for n, m in enumerate(members):
                    doc_key = (g["account_uid"], m[2])
                    row = docs[doc_key]["procedures"][m[3]]
                    old_paid = self.safe_float(row.get("paid", 0))
                    if n == 0:
                        row.update({
                            "plan_id": plan_id, "payments": payments,
                            "paid": new_paid, "balance": new_bal, "status": status,
                        })
                    else:
                        row.update({
                            "plan_ref": plan_id, "paid_on_plan": old_paid,
                            "value": 0.0, "paid": 0.0, "balance": 0.0, "status": status,
                        })
                    touched.add(doc_key)
                merged += 1

            ops = list(touched)
            for i in range(0, len(ops), 400):
                batch = self.db.batch()
                for acct, doc_id in ops[i:i + 400]:
                    ref = (self.db.collection(self.Customer_Account).document(acct)
                           .collection("Done_procedure").document(doc_id))
                    rows = docs[(acct, doc_id)]["procedures"]
                    batch.update(ref, {"procedures": rows, "has_unpaid": self._agg_has_unpaid(rows)})
                batch.commit()

            # Totals and daily aggregates from the corrected rows.
            income = outstanding = 0.0
            unpaid = 0
            for info in docs.values():
                for r in info["procedures"]:
                    if isinstance(r, dict):
                        income += self.safe_float(r.get("paid", 0))
                        bal = self.safe_float(r.get("balance", 0))
                        outstanding += bal
                        if bal > 0:
                            unpaid += 1
            self.db.collection("Stats").document("financial_summary").set({
                "total_income": round(income, 2),
                "total_outstanding": round(outstanding, 2),
                "unpaid_procedures": unpaid,
            }, merge=True)
            self._agg_rebuild()
            self._invalidate_financial_cache()

            note = f"Merged {merged} group(s)."
            if skipped:
                note += f" Skipped {skipped} that cannot be merged automatically."
            return jsonify({"success": True, "message": note})
        except Exception as e:
            print("BILLING CLEANUP APPLY ERROR:", e)
            return jsonify({"success": False, "message": "The clean-up failed part-way. Run Preview again to see what is left."}), 500

    # =====================================================================
    # PAYMENT CHANNELS (admin-editable)
    # One document per channel in Payment_channels/{gcash|bpi|china_bank}
    # holding the account name, account number and the QR image as a data URL
    # (one doc each keeps every one far below Firestore's 1 MiB limit).
    # Patients only ever read these through /payment-info.
    # =====================================================================
    PAYMENT_CHANNELS = (("gcash", "GCash"), ("bpi", "BPI"), ("bdo", "BDO"))
    PAYMENT_QR_MAX_BYTES = 300 * 1024

    def _public_payments(self, payments):
        """Payment log entries as a patient may see them (no staff ids)."""
        out = []
        for entry in (payments if isinstance(payments, list) else []):
            if isinstance(entry, dict):
                out.append({
                    "date": entry.get("date", ""),
                    "amount": entry.get("amount", 0),
                    "method": entry.get("method", ""),
                })
        return out

    def _payment_channels_read(self):
        channels = []
        for key, label in self.PAYMENT_CHANNELS:
            snap = self.db.collection("Payment_channels").document(key).get()
            d = (snap.to_dict() or {}) if snap.exists else {}
            channels.append({
                "key": key,
                "label": label,
                "account_name": d.get("account_name", ""),
                "account_number": d.get("account_number", ""),
                "qr_image": d.get("qr_image", ""),
            })
        return channels

    def get_payment_settings(self):
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            return jsonify({"success": True, "channels": self._payment_channels_read()})
        except Exception as e:
            print("PAYMENT SETTINGS READ ERROR:", e)
            return jsonify({"success": False, "message": "Could not load payment settings."}), 500

    def get_payment_info(self):
        """What a patient sees after pressing Pay Online: only channels that
        have something to show."""
        if not (self._is_admin() or session.get("uid")):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            channels = [
                c for c in self._payment_channels_read()
                if c["account_number"] or c["qr_image"]
            ]
            return jsonify({"success": True, "channels": channels})
        except Exception as e:
            print("PAYMENT INFO ERROR:", e)
            return jsonify({"success": False, "message": "Could not load payment details."}), 500

    def _sniff_image_mime(self, raw):
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if raw[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return "image/webp"
        return ""

    def save_payment_settings(self):
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            def clean(value, limit):
                text = "".join(ch for ch in str(value or "") if ch.isprintable())
                return text.strip()[:limit]

            updates = {}
            for key, label in self.PAYMENT_CHANNELS:
                update = {
                    "account_name": clean(request.form.get(f"{key}_account_name"), 80),
                    "account_number": clean(request.form.get(f"{key}_account_number"), 60),
                    "updated_at": firestore.SERVER_TIMESTAMP,
                }
                if request.form.get(f"{key}_remove_qr") == "1":
                    update["qr_image"] = ""
                upload = request.files.get(f"{key}_qr")
                if upload and upload.filename:
                    raw = upload.read(self.PAYMENT_QR_MAX_BYTES + 1)
                    if len(raw) > self.PAYMENT_QR_MAX_BYTES:
                        return jsonify({
                            "success": False,
                            "message": f"The {label} QR image is larger than 300 KB. Please use a smaller image."
                        }), 400
                    mime = self._sniff_image_mime(raw)
                    if not mime:
                        return jsonify({
                            "success": False,
                            "message": f"The {label} QR image must be a PNG, JPG or WebP file."
                        }), 400
                    update["qr_image"] = f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
                updates[key] = update

            # Everything validated: write.
            for key, update in updates.items():
                self.db.collection("Payment_channels").document(key).set(update, merge=True)

            return jsonify({
                "success": True,
                "message": "Payment settings saved.",
                "channels": self._payment_channels_read()
            })
        except Exception as e:
            print("PAYMENT SETTINGS SAVE ERROR:", e)
            return jsonify({"success": False, "message": "Could not save payment settings."}), 500

    # =====================================================================
    # BILLING PLANS
    # A "plan" is the one Done_procedure row that carries a procedure's total
    # price (e.g. braces). Later visits for the same treatment are saved as
    # follow-up rows (plan_ref = the plan's plan_id) with no charge of their
    # own, and every payment is added to the plan's `payments` log. `paid`
    # is always the running total of that log and `balance = value - paid`.
    # =====================================================================
    PLAN_METHODS = ("Cash", "GCash", "BPI", "BDO")

    def _plan_account_uid(self, patient_id):
        patient_id = str(patient_id or "").replace("Patient ID:", "").strip()
        if not patient_id:
            return ""
        doc = self.db.collection(self.Doc_Patients).document(patient_id).get()
        if not doc.exists:
            return ""
        return (doc.to_dict() or {}).get("account_uid") or ""

    def _plan_done_col(self, account_uid):
        return (
            self.db.collection(self.Customer_Account)
            .document(account_uid)
            .collection("Done_procedure")
        )

    def _plan_find(self, account_uid, plan_ref):
        """Locate a plan row. plan_ref is a plan_id, or "<done_doc_id>:<index>"
        for older rows that have no plan_id yet. Returns
        (done_doc_id, index, row) or None. Follow-up rows are never a plan."""
        plan_ref = str(plan_ref or "").strip()
        if not plan_ref or not account_uid:
            return None
        col = self._plan_done_col(account_uid)
        if ":" in plan_ref:
            doc_id, _, idx_raw = plan_ref.rpartition(":")
            try:
                idx = int(idx_raw)
            except ValueError:
                return None
            snap = col.document(doc_id).get()
            if not snap.exists:
                return None
            rows = (snap.to_dict() or {}).get("procedures", [])
            if 0 <= idx < len(rows) and isinstance(rows[idx], dict) and not rows[idx].get("plan_ref"):
                return doc_id, idx, rows[idx]
            return None
        for snap in col.stream():
            rows = (snap.to_dict() or {}).get("procedures", [])
            for i, r in enumerate(rows):
                if isinstance(r, dict) and r.get("plan_id") == plan_ref and not r.get("plan_ref"):
                    return snap.id, i, r
        return None

    def _plan_today(self):
        return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")

    def _plan_row_after_payment(self, row, amount, method, staff, when, allow_zero=False):
        """Pure function: the plan row as it should look after `amount` is
        paid. Raises ValueError on an invalid amount."""
        value = self.safe_float(row.get("value", 0))
        paid = self.safe_float(row.get("paid", 0))
        amount = round(self.safe_float(amount), 2)
        balance = round(value - paid, 2)
        if amount < 0 or (amount == 0 and not allow_zero):
            raise ValueError("Payment amount must be greater than zero.")
        if amount > balance + 0.005:
            raise ValueError("Payment is more than the remaining balance.")
        new = dict(row)
        new["plan_id"] = row.get("plan_id") or uuid.uuid4().hex
        payments = list(row.get("payments") or [])
        if not payments and paid > 0:
            # Older row: keep what was already paid as one opening entry.
            payments.append({
                "id": uuid.uuid4().hex[:12],
                "date": row.get("date", "") or when,
                "amount": paid,
                "method": "Not recorded",
                "recorded_by": ""
            })
        if amount > 0:
            payments.append({
                "id": uuid.uuid4().hex[:12],
                "date": when,
                "amount": amount,
                "method": method,
                "recorded_by": staff
            })
        new_paid = round(paid + amount, 2)
        new["payments"] = payments
        new["paid"] = new_paid
        new["balance"] = round(value - new_paid, 2)
        new["status"] = "Paid" if new["balance"] <= 0 else "Not Paid"
        return new

    def _plan_pay(self, account_uid, plan_ref, amount, method, staff, allow_zero=False, when=None):
        """Add a payment to a plan inside a Firestore transaction (two staff
        cannot overwrite each other), then keep the cached stats and the daily
        aggregates in step. Returns (old_row, new_row)."""
        found = self._plan_find(account_uid, plan_ref)
        if not found:
            raise LookupError("Plan not found.")
        doc_id, idx, _ = found
        ref = self._plan_done_col(account_uid).document(doc_id)
        when = when or self._plan_today()

        @firestore.transactional
        def run(tx):
            snap = ref.get(transaction=tx)
            rows = (snap.to_dict() or {}).get("procedures", [])
            if idx >= len(rows) or not isinstance(rows[idx], dict):
                raise LookupError("Plan not found.")
            old = rows[idx]
            new = self._plan_row_after_payment(old, amount, method, staff, when, allow_zero)
            rows[idx] = new
            tx.update(ref, {
                "procedures": rows,
                "has_unpaid": self._agg_has_unpaid(rows),
                "updated_at": firestore.SERVER_TIMESTAMP
            })
            return old, new

        old, new = run(self.db.transaction())

        paid_delta = round(self.safe_float(new.get("paid")) - self.safe_float(old.get("paid")), 2)
        if paid_delta != 0:
            old_bal = self.safe_float(old.get("balance", 0))
            new_bal = self.safe_float(new.get("balance", 0))
            self.db.collection("Stats").document("financial_summary").set({
                "total_income": firestore.Increment(paid_delta),
                "total_outstanding": firestore.Increment(new_bal - old_bal),
                "unpaid_procedures": firestore.Increment(
                    (1 if new_bal > 0 else 0) - (1 if old_bal > 0 else 0))
            }, merge=True)
            self._agg_apply_rows(add=[new], remove=[old])
            self._invalidate_financial_cache()
        return old, new

    def _plan_summary(self, doc_id, idx, row):
        return {
            "plan_ref": row.get("plan_id") or f"{doc_id}:{idx}",
            "done_doc_id": doc_id,
            "proc_index": idx,
            "procedure": row.get("procedure", ""),
            "tooth": row.get("tooth", ""),
            "date": row.get("date", ""),
            "value": self.safe_float(row.get("value", 0)),
            "paid": self.safe_float(row.get("paid", 0)),
            "balance": self.safe_float(row.get("balance", 0)),
        }

    # ------------------------------------------------------------------
    # Dental / Treatment Plan (one notebook per patient)
    # Stored on the patient's ACCOUNT as Customer_Account/<uid>/
    # Treatment_Plan_Notes/plan, next to their appointments and treatment
    # records. Walk-in patients have a placeholder "walkin_*" account, so it
    # saves for them too; when they sign up, merge_patient_accounts() moves it
    # to their real account. It is written by the dashboard's "Submit
    # Information" (inside save_dental_record) and by the My Patients dialog.
    # ------------------------------------------------------------------
    TREATMENT_PLAN_SUB = "Treatment_Plan_Notes"
    TREATMENT_PLAN_DOC = "plan"
    TREATMENT_PLAN_MAX = 20000

    def _tpn_account_ref(self, uid, patient_id=""):
        """Account document ref, or None if there is no such account. Tries the
        uid first; if that is not an account, falls back to the account linked
        to the patient record (the uid some screens pass is not always the
        account id)."""
        uid = str(uid or "").strip().lstrip("#")
        if uid:
            ref = self.db.collection(self.Customer_Account).document(uid)
            if ref.get().exists:
                return ref
        linked = self._plan_account_uid(patient_id) or self._plan_account_uid(uid)
        if linked:
            ref = self.db.collection(self.Customer_Account).document(linked)
            if ref.get().exists:
                return ref
        return None

    def _tpn_plan_ref(self, account_ref):
        return account_ref.collection(self.TREATMENT_PLAN_SUB).document(self.TREATMENT_PLAN_DOC)

    def _tpn_public(self, snap, for_patient=False):
        d = (snap.to_dict() or {}) if snap is not None and snap.exists else {}
        updated = d.get("updated_at")
        out = {
            "text": d.get("text", ""),
            "dentist": d.get("dentist", ""),
            "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else "",
        }
        if not for_patient:
            out["visible_to_patient"] = bool(d.get("visible_to_patient"))
        return out

    def _tpn_write(self, account_ref, text, visible, dentist=""):
        """Create / update / clear the plan. Empty text removes it. Returns
        an error message, or "" on success. Skips the write when nothing changed."""
        text = str(text or "").replace("\r\n", "\n").strip()
        if len(text) > self.TREATMENT_PLAN_MAX:
            return f"Please keep the treatment plan under {self.TREATMENT_PLAN_MAX} characters."
        ref = self._tpn_plan_ref(account_ref)
        snap = ref.get()
        old = (snap.to_dict() or {}) if snap.exists else {}
        if not text:
            if snap.exists:
                ref.delete()
            return ""
        if old.get("text") == text and bool(old.get("visible_to_patient")) == bool(visible):
            return ""
        payload = {
            "text": text,
            "visible_to_patient": bool(visible),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        if dentist:
            payload["dentist"] = str(dentist).strip()[:120]
        ref.set(payload, merge=True)
        return ""

    def get_treatment_plan(self, uid):
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            account_ref = self._tpn_account_ref(uid, request.args.get("patient_id", ""))
            if account_ref is None:
                return jsonify({"success": False, "no_account": True, "message": "This patient has no account record yet."}), 404
            return jsonify({"success": True, "plan": self._tpn_public(self._tpn_plan_ref(account_ref).get())})
        except Exception as e:
            print("GET TREATMENT PLAN ERROR:", e)
            return jsonify({"success": False, "message": "Could not load the treatment plan."}), 500

    def save_treatment_plan(self):
        """Used by the My Patients dialog (the dashboard saves through
        save_dental_record instead)."""
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            account_ref = self._tpn_account_ref(request.form.get("uid", ""), request.form.get("patient_id", ""))
            if account_ref is None:
                return jsonify({"success": False, "message": "This patient has no account record yet, so the plan cannot be saved."}), 404
            err = self._tpn_write(
                account_ref,
                request.form.get("text", ""),
                request.form.get("visible_to_patient", "") in ("true", "1", "on"),
                request.form.get("dentist", ""),
            )
            if err:
                return jsonify({"success": False, "message": err}), 400
            return jsonify({"success": True, "plan": self._tpn_public(self._tpn_plan_ref(account_ref).get())})
        except Exception as e:
            print("SAVE TREATMENT PLAN ERROR:", e)
            return jsonify({"success": False, "message": "Could not save the treatment plan."}), 500

    def get_my_treatment_plan(self):
        """Patient profile page: the plan, only if the dentist ticked 'visible
        to patient'. Always scoped to the session account."""
        uid = session.get("uid")
        if not uid:
            return jsonify({"success": False, "message": "Not logged in"}), 401
        try:
            snap = self.db.collection(self.Customer_Account).document(uid) \
                .collection(self.TREATMENT_PLAN_SUB).document(self.TREATMENT_PLAN_DOC).get()
            if not snap.exists or not (snap.to_dict() or {}).get("visible_to_patient"):
                return jsonify({"success": True, "plan": None})
            return jsonify({"success": True, "plan": self._tpn_public(snap, for_patient=True)})
        except Exception as e:
            print("GET MY TREATMENT PLAN ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def open_plans(self, patient_id):
        """Plans for this patient that still have a balance. Feeds the
        "follow-up of an existing plan" choice in the treatment form."""
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            account_uid = (request.args.get("account_uid") or "").strip() \
                            or self._plan_account_uid(patient_id)
            if not account_uid:
                return jsonify({"success": True, "plans": []})
            plans = []
            for snap in self._plan_done_col(account_uid).order_by("updated_at").stream():
                rows = (snap.to_dict() or {}).get("procedures", [])
                for i, r in enumerate(rows):
                    if not isinstance(r, dict) or r.get("plan_ref"):
                        continue
                    if self.safe_float(r.get("balance", 0)) > 0:
                        plans.append(self._plan_summary(snap.id, i, r))
            return jsonify({"success": True, "plans": plans})
        except Exception as e:
            print("OPEN PLANS ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def _plan_payment_request(self, mark_paid):
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            account_uid = self._plan_account_uid(request.form.get("patient_id", ""))
            plan_ref = request.form.get("plan_ref", "").strip()
            method = request.form.get("method", "Cash").strip()
            if method not in self.PLAN_METHODS:
                return jsonify({"success": False, "message": "Choose a payment method."}), 400
            found = self._plan_find(account_uid, plan_ref)
            if not found:
                return jsonify({"success": False, "message": "Plan not found."}), 404
            row = found[2]
            if mark_paid:
                amount = round(self.safe_float(row.get("value", 0)) - self.safe_float(row.get("paid", 0)), 2)
                if amount <= 0:
                    return jsonify({"success": False, "message": "This plan is already fully paid."}), 400
            else:
                amount = round(self.safe_float(request.form.get("amount", 0)), 2)
            old, new = self._plan_pay(account_uid, plan_ref, amount, method, session.get("admin_uid", ""))
            return jsonify({
                "success": True,
                "message": "Payment recorded.",
                "paid": new["paid"],
                "balance": new["balance"],
                "status": new["status"]
            })
        except ValueError as e:
            return jsonify({"success": False, "message": str(e)}), 400
        except LookupError as e:
            return jsonify({"success": False, "message": str(e)}), 404
        except Exception as e:
            print("PLAN PAYMENT ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def record_plan_payment(self):
        return self._plan_payment_request(mark_paid=False)

    def mark_plan_paid(self):
        return self._plan_payment_request(mark_paid=True)

    def save_dental_record(self):
        
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        try:

            # =====================================================
            # GET UID
            # =====================================================
            uid = request.form.get("uid", "").strip()

            print("====================================")
            print("RECEIVED UID:", repr(uid))
            print("CUSTOMER ACCOUNT:", self.Customer_Account)
            print("====================================")

            if not uid:
                return jsonify({
                    "success": False,
                    "message": "UID is required"
                }), 400

            # =====================================================
            # FIND CUSTOMER ACCOUNT
            # =====================================================
            user_ref = (
                self.db
                .collection(self.Customer_Account)
                .document(uid)
            )

            user_doc = user_ref.get()

            print("LOOKING FOR DOCUMENT:", uid)
            print("DOCUMENT EXISTS:", user_doc.exists)

            if not user_doc.exists:
                return jsonify({
                    "success": False,
                    "message": f"User not found for UID: {uid}"
                }), 404

            # =====================================================
            # DENTAL / TREATMENT PLAN (same Submit button as the record)
            # =====================================================
            # Only when the dashboard card actually loaded (plan_present), so a
            # failed load can never wipe a saved plan.
            if request.form.get("plan_present") == "1":
                try:
                    plan_err = self._tpn_write(
                        user_ref,
                        request.form.get("plan_text", ""),
                        request.form.get("plan_visible") == "true",
                        request.form.get("plan_dentist", ""),
                    )
                    if plan_err:
                        return jsonify({"success": False, "message": plan_err}), 400
                except Exception as plan_exc:
                    print("TREATMENT PLAN SAVE ERROR:", plan_exc)

            # =====================================================
            # GET PATIENT UNIQUE ID 
            # =====================================================
            patient_unq_id = request.form.get(
                "Patient_unq_id",
                ""
            ).strip()

            print("PATIENT UNIQUE ID:", repr(patient_unq_id))

            # =====================================================
            # DENTAL CHART JSON
            # =====================================================
            dental_chart = {
                key: request.form.get(key)
                for key in request.form
                if key.startswith("tooth_")
            }

            # =====================================================
            # IMAGE TO BASE64
            # =====================================================
            # Runs once, outside the tooth loop. It used to sit inside
            # `if key.startswith("tooth_")`, so a form with no tooth_ field
            # left image_base64 undefined and the save failed with a 500.
            image_base64 = ""
            image_file = request.files.get("dental_chart_image")
            if image_file and image_file.filename:
                try:
                    image_bytes = image_file.read()
                    if image_bytes:
                        image_base64 = base64.b64encode(image_bytes).decode("utf-8")
                        print(f"CHART IMAGE SAVED. BASE64 LENGTH: {len(image_base64)}")
                    else:
                        print("WARNING: Image file is empty (0 bytes)")
                except Exception as img_error:
                    print(f"IMAGE ENCODE ERROR: {str(img_error)}")
                    # Continue without image - don't fail the entire save
                    image_base64 = ""
            else:
                print("WARNING: No dental chart image file received")

            # =====================================================
            # TREATMENT TABLE
            # =====================================================
            dates = request.form.getlist("date[]")
            teeth = request.form.getlist("tooth[]")
            procedures = request.form.getlist("procedure[]")
            dentists = request.form.getlist("dentist[]")
            values = request.form.getlist("value[]")
            paids = request.form.getlist("paid[]")
            balances = request.form.getlist("balance[]")
            next_appts = request.form.getlist(
                "next_appointment[]"
            )
            medicines = request.form.getlist(
                "medicine[]"
            )
            statuses = request.form.getlist(
                "status[]"
            )
            notes_list = request.form.getlist("notes[]")

            # =====================================================
            # DETERMINE NUMBER OF ROWS
            # =====================================================
            length = min(
                len(dates),
                len(teeth),
                len(procedures),
                len(dentists),
                len(values),
                len(paids),
                len(balances),
                len(next_appts),
                len(medicines),
                len(statuses)
            )

            print("TREATMENT ROW COUNT:", length)

            # =====================================================
            # BUILD DONE PROCEDURES
            # =====================================================
            done_procedures = []
            follow_ups = []          # (row, plan_ref, amount, method)
            pending_on_plan = {}     # plan_ref -> amount queued in this save

            plan_refs = request.form.getlist("plan_ref[]")
            methods = request.form.getlist("method[]")

            for i in range(length):

                # Skip completely empty rows
                if not procedures[i] and not teeth[i]:
                    continue

                plan_ref = plan_refs[i].strip() if i < len(plan_refs) else ""
                method = methods[i].strip() if i < len(methods) else "Cash"
                if method not in self.PLAN_METHODS:
                    method = "Cash"
                paid_now = round(self.safe_float(paids[i]), 2)
                if paid_now < 0:
                    return jsonify({"success": False, "message": "Amount paid cannot be negative."}), 400

                row = {
                    "date": dates[i],
                    "tooth": teeth[i],
                    "procedure": procedures[i],
                    "dentist": dentists[i],
                    "next_appointment": next_appts[i],
                    "medicine": medicines[i],
                    "notes": notes_list[i] if i < len(notes_list) else "",
                }

                if plan_ref:
                    # Follow-up visit: no charge of its own. Any payment goes
                    # onto the plan it belongs to.
                    found = self._plan_find(uid, plan_ref)
                    if not found:
                        return jsonify({"success": False, "message": "The selected plan was not found."}), 400
                    remaining = round(
                        self.safe_float(found[2].get("value", 0))
                        - self.safe_float(found[2].get("paid", 0))
                        - pending_on_plan.get(plan_ref, 0), 2)
                    if paid_now > remaining + 0.005:
                        return jsonify({
                            "success": False,
                            "message": f"Payment for {procedures[i] or 'a follow-up'} is more than the remaining balance (\u20b1{remaining:,.2f})."
                        }), 400
                    pending_on_plan[plan_ref] = pending_on_plan.get(plan_ref, 0) + paid_now
                    row.update({
                        "value": 0.0,
                        "paid": 0.0,
                        "balance": 0.0,
                        "paid_on_plan": paid_now,
                        "plan_ref": "",
                        "status": "Paid"
                    })
                    follow_ups.append((row, plan_ref, paid_now, method))
                else:
                    value = round(self.safe_float(values[i]), 2)
                    if value < 0:
                        return jsonify({"success": False, "message": "Value cannot be negative."}), 400
                    if paid_now > value + 0.005:
                        return jsonify({
                            "success": False,
                            "message": f"Amount paid for {procedures[i] or 'a row'} is more than its value."
                        }), 400
                    balance = round(value - paid_now, 2)
                    row.update({
                        "value": value,
                        "paid": paid_now,
                        "balance": balance,
                        "status": "Paid" if balance <= 0 else "Not Paid",
                        "plan_id": uuid.uuid4().hex,
                        "payments": ([{
                            "id": uuid.uuid4().hex[:12],
                            "date": dates[i] or self._plan_today(),
                            "amount": paid_now,
                            "method": method,
                            "recorded_by": session.get("admin_uid", "")
                        }] if paid_now > 0 else [])
                    })

                done_procedures.append(row)

            # Apply follow-up payments to their plans (transactional), and
            # point each follow-up row at its plan's id.
            for row, plan_ref, amount, method in follow_ups:
                try:
                    _old, new_plan = self._plan_pay(
                        uid, plan_ref, amount, method,
                        session.get("admin_uid", ""), allow_zero=True,
                        when=row["date"] or None)
                except ValueError as ve:
                    return jsonify({"success": False, "message": str(ve)}), 400
                except LookupError as le:
                    return jsonify({"success": False, "message": str(le)}), 400
                row["plan_ref"] = new_plan["plan_id"]
                row["status"] = new_plan["status"]

            # =====================================================
            # SAVE TO DONE_PROCEDURE
            # =====================================================
            # NEW: incrementally update cached financial stats
            delta_income = sum(p["paid"] for p in done_procedures)
            delta_outstanding = sum(p["balance"] for p in done_procedures)
            delta_unpaid = sum(1 for p in done_procedures if p["balance"] > 0)

            self.db.collection("Stats").document("financial_summary").set({
                "total_income": firestore.Increment(delta_income),
                "total_outstanding": firestore.Increment(delta_outstanding),
                "unpaid_procedures": firestore.Increment(delta_unpaid)
            }, merge=True)
            
            _deleted_approve_ids = []     # appointments consumed by this save

            done_ref = user_ref.collection(
                "Done_procedure"
            )

            _done_added = done_ref.add({

                "uid": uid,

                "Patient_unq_id": patient_unq_id,

                "chart": dental_chart,

                "chart_image": image_base64,

                "procedures": done_procedures,

                "has_unpaid": self._agg_has_unpaid(done_procedures),

                "updated_at":
                    firestore.SERVER_TIMESTAMP
            })

            print("DONE_PROCEDURE SAVED SUCCESSFULLY.")
            # Phase 3: keep the daily aggregates in step (never raises).
            self._agg_apply_rows(add=done_procedures)
            self._invalidate_financial_cache()

            # NEW: cache history flag on the account doc
            user_ref.update({
                "has_history": True,
                "last_approved_at": datetime.now(UTC).isoformat()
            })

            # =====================================================
            # DELETE MATCHING APPROVE RECORD
            # =====================================================
            if patient_unq_id:

                print(
                    "SEARCHING APPROVE RECORD:",
                    patient_unq_id
                )

                approve_docs = (
                    user_ref
                    .collection("Approve")
                    .where(
                        filter=FieldFilter("Patient_unq_id", "==", patient_unq_id)
                    )
                    .stream()
                )

                deleted = False

                for doc in approve_docs:

                    # The medical history answers only live on this
                    # Approve doc. Save them on the account doc first,
                    # otherwise they vanish with the delete below and the
                    # Treatment Information modal has nothing to show.
                    self._persist_medical_history(
                        user_ref, doc.to_dict() or {}
                    )
                    self._persist_profile_extra(
                        user_ref, doc.to_dict() or {}
                    )

                    print(
                        "Deleting Approve document:",
                        doc.id
                    )

                    doc.reference.delete()
                    _deleted_approve_ids.append(doc.id)

                    deleted = True

                if deleted:

                    print(
                        "APPROVE RECORD DELETED."
                    )

                else:

                    print(
                        "No matching Approve document found."
                    )

            # =====================================================
            # SET / CLEAR "NEXT VISIT" SUGGESTION
            # =====================================================
            # Formality guide for the patient's "My Schedule" card, NOT a
            # confirmed/blocked appointment slot. Uses the last row (top to
            # bottom) that has a next_appointment date filled in. If none of
            # the rows have one, any previous suggestion is cleared so the
            # patient doesn't see a stale date.
            next_appt_date = ""
            next_appt_service = ""
            next_appt_dentist = ""

            for p in done_procedures:
                if p.get("next_appointment"):
                    next_appt_date = p["next_appointment"]
                    next_appt_service = p.get("procedure", "")
                    next_appt_dentist = p.get("dentist", "")

            next_visit_ref = user_ref.collection("Approve").document("next_visit")

            self._write_next_visit(
                next_visit_ref, patient_unq_id, uid,
                next_appt_date, next_appt_service, next_appt_dentist
            )
            self._reminders_sync(uid, patient_unq_id, _done_added[1].id, done_procedures)
            # The visit is done: its reminder leaves the Reminders list.
            self._reminders_complete(uid, _done_added[1].id, _deleted_approve_ids, done_procedures)
            print("NEXT VISIT SUGGESTION HANDLED:", next_appt_date or "(cleared)")

            # =====================================================
            # SUCCESS
            # =====================================================
            return jsonify({

                "success": True,

                "message":
                    "Dental record saved successfully",

                "uid": uid,

                "Patient_unq_id":
                    patient_unq_id

            })

        except Exception as e:

            print(
                "SAVE DENTAL RECORD ERROR:",
                str(e)
            )

            return jsonify({

                "success": False,

                "message": "Something went wrong. Please try again."

            }), 500
    
    

    # Medical history field names, as stored on appointment docs.
    MEDICAL_HISTORY_KEYS = (
        "q1", "q2", "q2_spec", "q3", "q3_spec", "q4", "q4_spec",
        "q5", "q5_spec", "q6", "q7", "q7_spec", "q9", "q9_spec",
        "w_preg", "w_nurse", "w_pill",
    )

    def _extract_medical_history(self, data):
        """Medical history answers from one doc, or {} when the form
        was submitted with the medical history switched off."""
        answers = {
            key: str((data or {}).get(key) or "").strip()
            for key in self.MEDICAL_HISTORY_KEYS
        }
        return answers if any(answers.values()) else {}

    def _persist_medical_history(self, account_ref, appointment_data):
        """Keep the newest non-empty medical history on the account doc so
        it outlives the Approve doc (deleted when the treatment record is
        saved). An empty/optional submission never overwrites a real one."""
        answers = self._extract_medical_history(appointment_data)
        if not answers:
            return
        try:
            account_ref.set({
                "medical_history": answers,
                "medical_history_updated_at": datetime.now(UTC).isoformat(),
            }, merge=True)
        except Exception as e:
            print("PERSIST MEDICAL HISTORY ERROR:", e)

    PROFILE_EXTRA_KEYS = ("address", "nationality", "religion", "occupation")

    def _extract_profile_extra(self, data):
        """Address / nationality / religion / occupation from one appointment
        doc (or from the saved copy on the account), keyed in lower case.
        Only non-empty values are returned."""
        data = data or {}

        def val(*keys):
            for k in keys:
                v = str(data.get(k) or "").strip()
                if v:
                    return v
            return ""

        address = val("Address", "address") or " ".join(
            part for part in (
                val("HouseNo"),
                val("Street"),
                val("Brgy", "Barangay"),
                val("Municipality"),
                val("City"),
            ) if part
        )
        out = {
            "address": address,
            "nationality": val("Nationality", "nationality"),
            "religion": val("Religion", "religion"),
            "occupation": val("Occupation", "occupation"),
        }
        return {k: v for k, v in out.items() if v}

    def _persist_profile_extra(self, account_ref, appointment_data):
        """Keep the latest non-empty address / nationality / religion /
        occupation on the account doc so they outlive the Approve doc."""
        extra = self._extract_profile_extra(appointment_data)
        if not extra:
            return
        try:
            account_ref.set({"profile_extra": extra}, merge=True)
        except Exception as e:
            print("PERSIST PROFILE EXTRA ERROR:", e)

    def _certificate_patient_info(self, patient_id):
        """Name, birthday and address of one saved patient, used to fill
        the certificate / prescription form. None when not found."""
        snap = self.db.collection(self.Doc_Patients).document(patient_id).get()
        if not snap.exists:
            return None
        data = snap.to_dict() or {}
        name = " ".join(
            str(data.get(k) or "").strip()
            for k in ("first_name", "middle_name", "last_name")
        )
        address = (
            self._patient_details_for(data.get("account_uid") or "")["address"]
            or self._extract_profile_extra(data).get("address", "")
        )
        return {
            "name": " ".join(name.split()),
            "birthday": str(data.get("birthday") or ""),
            "address": address,
        }

    def _patient_details_for(self, account_uid):
        """Address / nationality / religion / occupation for a patient.
        Per field, the newest appointment that filled it in wins; the copy
        saved on the account doc is the fallback. Always returns all four
        keys (empty string when unknown)."""
        result = {k: "" for k in self.PROFILE_EXTRA_KEYS}
        if not account_uid:
            return result

        docs = []
        saved = {}
        override = {}
        for main_collection in ("google_create_account", self.Customer_Account):
            account_ref = self.db.collection(main_collection).document(account_uid)
            for sub in (self.Appointment_cliets, "Approve"):
                try:
                    for doc in account_ref.collection(sub).limit(10).stream():
                        d = doc.to_dict() or {}
                        docs.append((str(d.get("appointment_date") or ""), d))
                except Exception as e:
                    print("PATIENT DETAILS LOOKUP ERROR:", e)
            if main_collection == self.Customer_Account:
                try:
                    acc = account_ref.get()
                    if acc.exists:
                        acc_data = acc.to_dict() or {}
                        saved = acc_data.get("profile_extra") or {}
                        override = acc_data.get("profile_override") or {}
                except Exception as e:
                    print("PATIENT DETAILS ACCOUNT ERROR:", e)

        # Values the admin typed in Edit Patient win over everything else.
        for k in self.PROFILE_EXTRA_KEYS:
            result[k] = str(override.get(k) or "").strip()

        docs.sort(key=lambda item: item[0], reverse=True)
        for _date, d in docs:
            found = self._extract_profile_extra(d)
            for k in self.PROFILE_EXTRA_KEYS:
                if not result[k] and found.get(k):
                    result[k] = found[k]
        for k in self.PROFILE_EXTRA_KEYS:
            if not result[k]:
                result[k] = str(saved.get(k) or "").strip()
        return result

    def _latest_appointment_summary(self, account_uid):
        """
        Latest appointment entered for this patient through the
        appointment modal, as a header summary for the Treatment
        Information modal.

        Pending requests ("appointments") and accepted bookings
        ("Approve") both carry the form answers, so both are
        scanned and the newest one by scheduled date wins for the
        service / date / dentist -- the same rule
        get_previous_booking_info() uses.

        The medical history is picked separately: the newest doc that
        actually has answers, falling back to the copy kept on the
        account doc. It is optional, so a newer appointment submitted
        without it (or a "next visit" suggestion doc) must not hide
        an earlier one.

        Deliberately excludes name / age / birthday / sex / civil
        status / mobile number: those are identity fields the modal
        heading already covers, and they can change between
        bookings.
        """
        if not account_uid:
            return None

        main_collection = None
        account_data = {}

        try:
            google_doc = self.db.collection("google_create_account").document(account_uid).get()
            if google_doc.exists:
                main_collection = "google_create_account"
                account_data = google_doc.to_dict() or {}
            else:
                customer_doc = self.db.collection(self.Customer_Account).document(account_uid).get()
                if customer_doc.exists:
                    main_collection = self.Customer_Account
                    account_data = customer_doc.to_dict() or {}
        except Exception as e:
            print("LATEST APPOINTMENT ACCOUNT LOOKUP ERROR:", e)

        if not main_collection:
            return None

        candidates = []

        for collection_name in (self.Appointment_cliets, "Approve"):
            try:
                for doc in (
                    self.db.collection(main_collection)
                    .document(account_uid)
                    .collection(collection_name)
                    .limit(10)
                    .stream()
                ):
                    data = doc.to_dict() or {}
                    candidates.append(
                        (str(data.get("appointment_date") or ""), data)
                    )
            except Exception as e:
                print("LATEST APPOINTMENT LOOKUP ERROR:", e)

        # Newest scheduled date first.
        candidates.sort(key=lambda item: item[0], reverse=True)

        print("MEDICAL HISTORY LOOKUP:", account_uid, "docs:", [
            (d, bool(self._extract_medical_history(c))) for d, c in candidates
        ])

        # Newest appointment that actually carries medical history answers.
        medical_history = {}
        for _date, cand in candidates:
            medical_history = self._extract_medical_history(cand)
            if medical_history:
                break

        # Fall back to the copy saved when the treatment record was stored.
        if not medical_history:
            medical_history = self._extract_medical_history(
                account_data.get("medical_history")
            )

        # save_dental_record writes the copy to the Customer_Account doc,
        # which may differ from the collection resolved above.
        if not medical_history:
            try:
                cust = self.db.collection(self.Customer_Account).document(account_uid).get()
                if cust.exists:
                    medical_history = self._extract_medical_history(
                        (cust.to_dict() or {}).get("medical_history")
                    )
            except Exception as e:
                print("MEDICAL HISTORY FALLBACK ERROR:", e)

        if not candidates and not medical_history:
            return None

        data = candidates[0][1] if candidates else {}

        def clean(key):
            return str(data.get(key) or "").strip()

        return {
            "service": clean("Service"),
            "appointment_date": clean("appointment_date"),
            "dentist_name": clean("DentistName"),
            # Keyed by field name; labels live in check-info-modal.js.
            "medical_history": medical_history,
            # Address / nationality / religion / occupation, for the
            # modal's patient details.
            "patient_details": self._patient_details_for(account_uid),
        }

    def get_treatment_info(self, patient_id):
        
        if not self._is_admin():
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        
        try:

            # ==========================================
            # CLEAN PATIENT ID
            # ==========================================

            if not patient_id:
                return jsonify({
                    "success": False,
                    "message": "Patient ID is required"
                }), 400

            patient_id = str(patient_id).strip()

            patient_id = patient_id.replace("Patient ID:", "").strip()

            print("====================================")
            print("GET TREATMENT INFO")
            print("PATIENT ID:", patient_id)
            print("====================================")

            # ==========================================
            # FIND PATIENT
            # ==========================================

            patient_ref = self.db.collection(
                self.Doc_Patients
            ).document(patient_id)

            patient_doc = patient_ref.get()

            if not patient_doc.exists:

                print("PATIENT NOT FOUND:", patient_id)

                return jsonify({
                    "success": False,
                    "message": f"Patient not found for Patient ID: {patient_id}"
                }), 404

            patient_data = patient_doc.to_dict()

            account_uid = patient_data.get("account_uid") or ""

            print("PATIENT ID:", patient_id)
            print("ACCOUNT UID:", account_uid)

            # Patient exists but has no login account.
            # There can be no old Customer_Account treatment history.
            if not account_uid:

                return jsonify({
                    "success": True,
                    "procedures": [],
                    "latest_treatment": None,
                    "latest_appointment": None
                })
            
            user_ref = self.db.collection(
                self.Customer_Account
            ).document(account_uid)

            # ==========================================
            # GET DONE PROCEDURES (ORDERED BY DATE)
            # ==========================================
            procedures = []
            done_docs = list(
                user_ref
                .collection("Done_procedure")
                .order_by("updated_at")
                .stream()
            )

            print(
                "DONE_PROCEDURE DOCUMENTS:",
                len(done_docs)
            )

            # ==========================================
            # LOOP DONE_PROCEDURE
            # ==========================================

            for doc in done_docs:
                data = doc.to_dict()
                chart_image = data.get("chart_image", "")
                procedure_list = data.get("procedures", [])

                for index, p in enumerate(procedure_list):
                    procedures.append({
                        "done_doc_id": doc.id,      # NEW
                        "proc_index": index,        # NEW
                        "dentist": p.get("dentist", ""),
                        "medicine": p.get("medicine", ""),
                        "notes": p.get("notes", ""),
                        "date": p.get("date", ""),
                        "procedure": p.get("procedure", ""),
                        "paid": p.get("paid", 0),
                        "next_appointment": p.get("next_appointment", ""),
                        "status": p.get("status", ""),
                        "balance": p.get("balance", 0),
                        "value": p.get("value", 0),
                        "tooth": p.get("tooth", ""),
                        "plan_id": p.get("plan_id", ""),
                        "plan_ref": p.get("plan_ref", ""),
                        "payments": p.get("payments", []),
                        "paid_on_plan": p.get("paid_on_plan", 0),
                        "chart_image": chart_image
                    })

            print(
                "TOTAL PROCEDURES:",
                len(procedures)
            )

            # ==========================================
            # LATEST TREATMENT RECORD (modal header summary)
            # ==========================================
            # The header summarizes the most recently
            # submitted Done_procedure record: its visit
            # date, dentist, procedure and payment status.
            # Name, age, birthday, sex, civil status and
            # mobile number are deliberately left out.
            latest_treatment = None

            if done_docs:
                # order_by("updated_at") is ascending, so
                # the last document is the latest submitted.
                latest_doc_data = done_docs[-1].to_dict()
                latest_procs = latest_doc_data.get("procedures", [])

                if latest_procs:
                    latest_proc = latest_procs[-1]
                    latest_treatment = {
                        "procedure": latest_proc.get("procedure", ""),
                        "date": latest_proc.get("date", ""),
                        "dentist": latest_proc.get("dentist", ""),
                        "status": latest_proc.get("status", ""),
                    }

            print(
                "LATEST TREATMENT RECORD:",
                latest_treatment
            )

            # ==========================================
            # RESPONSE
            # ==========================================

            return jsonify({

                "success": True,

                "procedures": procedures,

                "latest_treatment": latest_treatment,

                # Header summary of the latest appointment the
                # patient entered in the appointment modal.
                "latest_appointment": self._latest_appointment_summary(
                    account_uid
                )

            })

        except Exception as e:

            print(
                "ERROR in get_treatment_info:",
                e
            )

            return jsonify({

                "success": False,

                "message": "Something went wrong. Please try again."

            }), 500
    
    def get_my_treatment_record(self):
        """Read-only treatment record for the logged-in patient's profile
        page: every visit row plus the saved medical history answers.
        Always scoped to the session account, never to a uid from the
        request, so a patient can only ever read their own record."""
        uid = session.get('uid')
        if not uid:
            return jsonify({"success": False, "message": "Not logged in"}), 401

        try:
            procedures = []
            done_docs = (
                self.db.collection(self.Customer_Account)
                .document(uid)
                .collection("Done_procedure")
                .order_by("updated_at")
                .stream()
            )
            for doc in done_docs:
                data = doc.to_dict() or {}
                chart_image = data.get("chart_image", "")
                for p in data.get("procedures", []):
                    procedures.append({
                        "dentist": p.get("dentist", ""),
                        "medicine": p.get("medicine", ""),
                        "date": p.get("date", ""),
                        "tooth": p.get("tooth", ""),
                        "procedure": p.get("procedure", ""),
                        "notes": p.get("notes", ""),
                        "value": p.get("value", 0),
                        "paid": p.get("paid", 0),
                        "balance": p.get("balance", 0),
                        "status": p.get("status", ""),
                        "next_appointment": p.get("next_appointment", ""),
                        "plan_ref": p.get("plan_ref", ""),
                        "payments": self._public_payments(p.get("payments")),
                        "chart_image": chart_image,
                    })

            summary = self._latest_appointment_summary(uid) or {}

            return jsonify({
                "success": True,
                "procedures": procedures,
                "medical_history": summary.get("medical_history") or {},
                "latest_appointment": {
                    "service": summary.get("service", ""),
                    "appointment_date": summary.get("appointment_date", ""),
                    "dentist_name": summary.get("dentist_name", ""),
                },
                "patient_details": summary.get("patient_details") or {},
            })
        except Exception as e:
            print("ERROR in get_my_treatment_record:", e)
            return jsonify({
                "success": False,
                "message": "Something went wrong. Please try again."
            }), 500

    def get_patient_profile_data(self):
        """Fetches schedule and treatment data for the logged-in patient's profile page."""
        uid = session.get('uid')
        if not uid:
            return jsonify({"error": "Not logged in"}), 401

        account_ref = self.db.collection(self.Customer_Account).document(uid)
        
        # 1. Get Approved Appointments (My Schedule)
        schedule = []
        for doc in account_ref.collection("Approve").stream():
            data = doc.to_dict()
            data['id'] = doc.id
            schedule.append(data)

        # 2. Get Done Procedures (Dental Records & Payments) - ORDERED BY DATE
        procedures = []
        for doc in account_ref.collection("Done_procedure").order_by("updated_at").stream():
            data = doc.to_dict()
            chart_image = data.get("chart_image", "")
            for p in data.get("procedures", []):
                p['chart_image'] = chart_image
                procedures.append(p)

        return jsonify({
            "success": True,
            "schedule": schedule,
            "procedures": procedures
        })
        

    def admin_merge_patients(self):
        """Allows admin to manually merge two duplicate patient records."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        
        source_patient_id = request.form.get("source_patient_id", "").strip()
        target_patient_id = request.form.get("target_patient_id", "").strip()
        
        if not source_patient_id or not target_patient_id:
            return jsonify({"success": False, "message": "Both source and target patient IDs are required"}), 400
            
        if source_patient_id == target_patient_id:
            return jsonify({"success": False, "message": "Source and target cannot be the same"}), 400

        source_ref = self.db.collection(self.Doc_Patients).document(source_patient_id)
        target_ref = self.db.collection(self.Doc_Patients).document(target_patient_id)
        source_doc = source_ref.get()
        target_doc = target_ref.get()
        
        if not source_doc.exists or not target_doc.exists:
            return jsonify({"success": False, "message": "One of the patient records does not exist"}), 404

        source_data = source_doc.to_dict()
        target_data = target_doc.to_dict()

        source_uid = source_data.get("account_uid", "")
        target_uid = target_data.get("account_uid", "")
        
        # NEW: reconcile Birthday BEFORE touching anything else. This
        # mirrors the same rule find_patient() already uses for duplicate
        # detection ("if both records have a birthday, it must match
        # exactly") -- so a genuine mismatch here is a signal these may
        # not actually be the same person, and we block rather than
        # silently discard one of the two birthdays.
        source_birthday = str(source_data.get("birthday", "") or "").strip()
        target_birthday = str(target_data.get("birthday", "") or "").strip()

        if source_birthday and target_birthday and source_birthday != target_birthday:
            return jsonify({
                "success": False,
                "message": (
                    f"These records have different birthdays "
                    f"(target: {target_birthday}, source: {source_birthday}) "
                    f"and may not be the same patient. Merge blocked -- "
                    f"please verify before merging."
                )
            }), 409

        birthday_to_keep = target_birthday or source_birthday

        # Same account, or a record with no account: only remove the extra record
        if not source_uid or not target_uid or source_uid == target_uid:
            changes = {}
            if birthday_to_keep and birthday_to_keep != target_birthday:
                changes["birthday"] = birthday_to_keep
            if source_uid and not target_uid:
                changes["account_uid"] = source_uid   # keep the only account
            if changes:
                target_ref.update(changes)
            source_ref.delete()
            self._invalidate_patients_cache()
            self._invalidate_accounts_cache()
            return jsonify({"success": True, "message": "Duplicate patient record removed."})

        # Merge subcollections from source account to target account
        source_acc_ref = self.db.collection(self.Customer_Account).document(source_uid)
        target_acc_ref = self.db.collection(self.Customer_Account).document(target_uid)
        
        self._move_account_records(source_acc_ref, target_acc_ref)

        # NEW: recompute has_history / last_approved_at / last_sex on the
        # target account now that source's appointments live there too.
        # Mirrors merge_patient_accounts() (the walk-in merge path), which
        # already does this -- without it, target's "most recent
        # appointment" data (including Sex) could go stale after a merge
        # if source actually had the more recent visit.
        has_approve = any(True for _ in target_acc_ref.collection("Approve").limit(1).stream())
        has_done = any(True for _ in target_acc_ref.collection("Done_procedure").limit(1).stream())

        latest_accepted = None
        latest_sex = ""
        for a in target_acc_ref.collection("Approve").stream():
            a_data = a.to_dict()
            accepted_at = a_data.get("accepted_at", "")
            if accepted_at and (latest_accepted is None or accepted_at > latest_accepted):
                latest_accepted = accepted_at
                latest_sex = a_data.get("Sex", "")

        account_update = {
            "has_history": has_approve or has_done,
            "last_approved_at": latest_accepted or ""
        }
        if latest_sex:
            account_update["last_sex"] = latest_sex
        # Phase 2: carry contact / sex / civil status over, only into fields
        # the target account has blank.
        self._merge_identity_fill(source_acc_ref, target_acc_ref, account_update)
        target_acc_ref.update(account_update)

        if birthday_to_keep and birthday_to_keep != target_birthday:
            target_ref.update({"birthday": birthday_to_keep})

        # Clean up source account and patient record
        source_acc_ref.delete()
        source_ref.delete()

        self._invalidate_financial_cache()
        self._invalidate_accounts_cache()
        self._invalidate_patients_cache()

        return jsonify({"success": True, "message": "Patients merged successfully"})

    @staticmethod
    def _fin_row_ok(name, scope, procedure=""):
        """
        Does a treatment row belong in the selected Financial Reports view?
        scope "all"      -> every row (braces included)
        scope "braces"   -> orthodontic braces rows only
        scope "nobraces" -> everything except braces; if `procedure` is given
                            (lower-cased), only rows with exactly that name.
        """
        n = str(name or "").strip().lower()
        is_braces = "braces" in n
        if scope == "braces":
            return is_braces
        if scope == "nobraces":
            if is_braces:
                return False
            return (not procedure) or n == procedure
        return True

    def _income_entries(self, row):
        """
        [(date_str, amount)] for one treatment row: income is counted on the
        day the money was RECEIVED (row["payments"]), not the day the
        procedure or plan started. Amounts with no payment log (older rows)
        stay on the row's date. The total always equals row["paid"].
        """
        row_date = str(row.get("date") or "").strip()[:10]
        left = round(self.safe_float(row.get("paid", 0)), 2)
        out = []
        for pay in (row.get("payments") or []):
            if not isinstance(pay, dict):
                continue
            amount = round(min(self.safe_float(pay.get("amount", 0)), left), 2)
            if amount <= 0:
                continue
            out.append((str(pay.get("date") or row_date).strip()[:10], amount))
            left = round(left - amount, 2)
        if left:
            out.append((row_date, left))
        return out

    def _financial_alltime_stats(self, docs=None, proc_filter=None):
        """
        One pass over the cached Done_procedure scan (no extra Firestore
        reads) for the numbers that do NOT depend on the selected period.

        docs: optional iterable of Done_procedure-style documents; defaults to
        the cached scan. proc_filter: optional substring (lower-cased) that the
        procedure name must contain; None means "all procedures". Used by the
        braces-only view so it can reuse this helper without a separate scan.
        """
        today = datetime.now(PH_TZ).date()
        total_paid = 0.0
        outstanding = 0.0
        unpaid_count = 0
        earliest = None
        paid_by_year = {}

        if docs is None:
            docs = self._get_done_procedures_cached()

        def _proc_ok(name):
            if proc_filter is None:
                return True
            return proc_filter in str(name or "").strip().lower()

        for data in docs:
            procs = data.get("procedures", [])
            if not isinstance(procs, list):
                continue
            for p in procs:
                if not isinstance(p, dict):
                    continue
                if not _proc_ok(p.get("procedure")):
                    continue
                paid = self.safe_float(p.get("paid", 0))
                balance = self.safe_float(p.get("balance", 0))
                total_paid += paid
                if balance > 0:
                    outstanding += balance
                    unpaid_count += 1

                for date_str, amount in self._income_entries(p):
                    try:
                        paid_on = datetime.fromisoformat(date_str).date()
                    except Exception:
                        continue
                    if paid_on.year < 2000 or paid_on > today:
                        continue
                    paid_by_year[paid_on.year] = paid_by_year.get(paid_on.year, 0.0) + amount
                    if earliest is None or paid_on < earliest:
                        earliest = paid_on

        return {
            "total_paid": total_paid,
            "outstanding": outstanding,
            "unpaid_count": unpaid_count,
            "earliest": earliest,
            "paid_by_year": paid_by_year,
        }

    def _financial_period_unpaid(self, done_docs, start_date, end_date, proc_filter=None):
        """
        Outstanding balance and unpaid-procedure count for rows whose date
        (the date the balance started) falls between start_date and end_date,
        both included. Reads the same cached scan the income chart uses, so
        no extra Firestore reads. Undated rows only count in Overall.
        proc_filter: optional lower-cased substring the procedure name must
        contain; None means all procedures.
        """
        outstanding = 0.0
        count = 0
        for data in done_docs:
            procs = data.get("procedures", [])
            if not isinstance(procs, list):
                continue
            for p in procs:
                if not isinstance(p, dict):
                    continue
                if proc_filter is not None and proc_filter not in str(p.get("procedure", "")).strip().lower():
                    continue
                balance = self.safe_float(p.get("balance", 0))
                if not balance > 0:
                    continue
                date_str = str(p.get("date", "")).strip()
                if not date_str:
                    continue
                try:
                    proc_date = datetime.fromisoformat(date_str).date()
                except Exception:
                    continue
                if start_date <= proc_date <= end_date:
                    outstanding += balance
                    count += 1
        return {"period_outstanding": outstanding, "period_unpaid": count}

    def admin_financial_chart_data(self):
        """
        Returns income-over-time data for the Financial Reports trend chart.

        period=today    -> today only
        period=weekly   -> 7-day window ending today; &week=N steps back N weeks
        period=monthly  -> one calendar month, day by day; &month=YYYY-MM
        period=yearly   -> January to December of one year; &year=YYYY
        period=overall  -> one point per year, earliest year to this year

        Total income, Outstanding Balance and Unpaid Procedures all follow the
        selected period (balances are counted on the date they started).
        Overall covers everything. The Unpaid Procedures table below is
        separate and always lists everything unpaid.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        # Phase 3: when the aggregate switch is on (and the aggregates have
        # been built) answer from the daily aggregates instead of the scan.
        # Braces-only views bypass the aggregates (they filter by procedure,
        # which the aggregate income scan does not carry) and use the cached
        # scan instead -- same data, just not the pre-aggregated fast path.
        # The main Financial Reports cards and chart now leave out orthodontic
        # braces (they have their own section), so "nobraces" is the default.
        # scope=braces is the braces section; scope=all still means everything.
        # &procedure=<name> narrows "nobraces" to one procedure.
        scope = request.args.get("scope", "nobraces").strip().lower()
        if scope not in ("all", "braces", "nobraces"):
            scope = "nobraces"
        procedure = request.args.get("procedure", "").strip().lower()
        braces_only = scope == "braces"
        if self._agg_enabled() and self._agg_ready() and scope == "all":
            return self._agg_admin_financial_chart_data()

        period = request.args.get("period", "weekly").strip().lower()
        if period not in ("today", "weekly", "monthly", "yearly", "overall"):
            period = "weekly"
        today = datetime.now(PH_TZ).date()

        def int_arg(name, default):
            try:
                return int(request.args.get(name, default))
            except (TypeError, ValueError):
                return default

        try:
            done_docs = self._get_done_procedures_cached()

            # Procedure buttons: every non-braces procedure that has a record,
            # with the income collected on it (all time), so the buttons only
            # ever list procedures that exist.
            procedure_options = []
            if scope == "nobraces":
                opt = {}
                for data in done_docs:
                    for p in (data.get("procedures") or []):
                        if not isinstance(p, dict):
                            continue
                        nm = str(p.get("procedure", "") or "").strip()
                        if not nm or "braces" in nm.lower():
                            continue
                        e = opt.setdefault(nm.lower(), {"name": nm, "income": 0.0})
                        e["income"] += self.safe_float(p.get("paid", 0))
                procedure_options = sorted(
                    ({"name": e["name"], "income": round(e["income"], 2)} for e in opt.values()),
                    key=lambda e: e["name"].lower(),
                )

            # Drop every row outside the selected view up front so the rest of
            # this function (income totals, period unpaid, pickers) needs no
            # further filtering.
            if scope != "all":
                filtered = []
                for data in done_docs:
                    procs = [p for p in (data.get("procedures") or [])
                                if isinstance(p, dict)
                                and self._fin_row_ok(p.get("procedure"), scope, procedure)]
                    if procs:
                        filtered.append(dict(data, procedures=procs))
                done_docs = filtered

            stats = self._financial_alltime_stats(docs=done_docs)
        except Exception as e:
            print("FINANCIAL CHART DATA ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

        earliest = stats["earliest"]
        # Earliest year the pickers/dropdowns offer: at least the last 5 years
        # (this year + 4 before), or further back if there is older data. This
        # keeps the dropdowns usable even when all data is from this year.
        first_year = min(earliest.year if earliest else today.year, today.year - 4)

        def respond(labels, values, total_income, range_label, **extra):
            # Period outstanding / unpaid count; Overall passes nothing, so it
            # falls back to the all-time figures.
            p_out = extra.pop("period_outstanding", stats["outstanding"])
            p_cnt = extra.pop("period_unpaid", stats["unpaid_count"])
            payload = {
                "success": True,
                "period": period,
                "labels": labels,
                "data": values,
                "total_income": round(total_income, 2),
                # Follow the selected period, counted by the date the balance
                # started (the procedure / plan date). Overall = everything.
                # The all-time figures stay available under the all_* keys.
                "total_outstanding": round(p_out, 2),
                "unpaid_procedures": p_cnt,
                "all_outstanding": round(stats["outstanding"], 2),
                "all_unpaid_procedures": stats["unpaid_count"],
                "range_label": range_label,
                "as_of_label": f"{today:%B} {today.day}, {today.year}",
                "chart_type": "line",
                "scope": scope,
                "procedure": procedure,
                "procedure_options": procedure_options,
                "can_prev": False,
                "can_next": False,
                "min_year": first_year,
                "max_year": today.year,
                "max_month": today.month,  # last selectable month in max_year
            }
            payload.update(extra)
            return jsonify(payload)

        # --- Yearly: January to December of the chosen year ---
        if period == "yearly":
            min_year = first_year
            year = max(min_year, min(int_arg("year", today.year), today.year))

            income_by_month = {m: 0.0 for m in range(1, 13)}
            total_income = 0.0
            try:
                for data in done_docs:
                    for p in data.get("procedures", []):
                        if not isinstance(p, dict):
                            continue
                        for date_str, paid in self._income_entries(p):
                            try:
                                paid_on = datetime.fromisoformat(date_str).date()
                            except Exception:
                                continue
                            if paid_on.year == year:
                                income_by_month[paid_on.month] += paid
                                total_income += paid
            except Exception as e:
                print("FINANCIAL CHART DATA ERROR:", e)
                return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

            labels = [datetime(2000, m, 1).strftime("%b") for m in range(1, 13)]
            # Months that haven't happened yet are left empty (null) so the
            # line stops at the current month instead of dropping to zero.
            values = [
                None if (year == today.year and m > today.month) else round(income_by_month[m], 2)
                for m in range(1, 13)
            ]
            return respond(
                labels, values, total_income, str(year),
                year=year,
                can_prev=year > min_year,
                can_next=year < today.year,
                **self._financial_period_unpaid(
                    done_docs,
                    today.replace(year=year, month=1, day=1),
                    today.replace(year=year, month=12, day=31),
                ),
            )

        # --- Overall: one point per year ---
        if period == "overall":
            overall_first_year = earliest.year if earliest else today.year
            years = list(range(overall_first_year, today.year + 1))
            labels = [str(y) for y in years]
            values = [round(stats["paid_by_year"].get(y, 0.0), 2) for y in years]
            range_label = str(years[0]) if len(years) == 1 else f"{years[0]} to {years[-1]}"
            return respond(
                labels, values, stats["total_paid"], range_label,
                chart_type="bar",
            )

        # --- Today / Weekly / Monthly: day-by-day ---
        extra = {}
        if period == "today":
            start_date = today
            num_days = 1
            range_label = f"{today:%B} {today.day}, {today.year}"
        elif period == "monthly":
            raw_month = request.args.get("month", "").strip()
            try:
                y, m = int(raw_month[:4]), int(raw_month[5:7])
                datetime(y, m, 1)  # rejects month 0 / 13
            except (TypeError, ValueError):
                y, m = today.year, today.month
            cur = (today.year, today.month)
            lowest = (first_year, 1)
            y, m = max(lowest, min((y, m), cur))

            start_date = today.replace(year=y, month=m, day=1)
            next_first = (
                today.replace(year=y + 1, month=1, day=1) if m == 12
                else today.replace(year=y, month=m + 1, day=1)
            )
            # The current month stops at today so the line doesn't fall to
            # zero for days that haven't happened yet.
            last_day = min(next_first - timedelta(days=1), today)
            num_days = (last_day - start_date).days + 1
            range_label = f"{start_date:%B} {y}"
            extra = {
                "month": f"{y}-{m:02d}",
                "can_prev": (y, m) > lowest,
                "can_next": (y, m) < cur,
            }
        else:
            period = "weekly"
            max_week = (today - today.replace(year=first_year, month=1, day=1)).days // 7
            week = min(max(0, int_arg("week", 0)), max_week)
            # Week 0 = most recent completed week (ending yesterday), not current week
            end_date = today - timedelta(days=1 + 7 * week)
            start_date = end_date - timedelta(days=6)
            num_days = 7
            if start_date.year == end_date.year:
                range_label = f"{start_date:%b} {start_date.day} to {end_date:%b} {end_date.day}, {end_date.year}"
            else:
                range_label = (
                    f"{start_date:%b} {start_date.day}, {start_date.year} to "
                    f"{end_date:%b} {end_date.day}, {end_date.year}"
                )
            extra = {
                "week": week,
                "can_prev": week < max_week,
                "can_next": week > 0,
            }

        date_keys = [
            (start_date + timedelta(days=i)).isoformat()
            for i in range(num_days)
        ]
        income_by_date = {d: 0.0 for d in date_keys}
        total_income = 0.0

        try:
            for data in done_docs:
                for p in data.get("procedures", []):
                    if not isinstance(p, dict):
                        continue
                    for date_str, paid in self._income_entries(p):
                        if date_str in income_by_date:
                            income_by_date[date_str] += paid
                            total_income += paid
        except Exception as e:
            print("FINANCIAL CHART DATA ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

        if period == "today":
            labels = ["Today"]
        else:
            labels = [
                datetime.fromisoformat(d).strftime("%b %d")
                for d in date_keys
            ]
        values = [round(income_by_date[d], 2) for d in date_keys]

        window_end = start_date + timedelta(days=num_days - 1)
        extra.update(self._financial_period_unpaid(done_docs, start_date, window_end))
        window_end = start_date + timedelta(days=num_days - 1)
        if scope == "all":
            extra.update(self._agg_period_unpaid(self._agg_load_all(), start_date, window_end))
        return respond(labels, values, total_income, range_label, **extra)

    def admin_unpaid_procedures(self):
        """
        Every procedure that still has an unpaid balance, with the patient's
        name, for the "Unpaid Procedures" table on Financial Reports.

        Costs no extra Firestore reads in the normal case: it reuses the
        cached Done_procedure scan the financial cards already use and the
        cached Patients list for names. The accounts cache is only touched
        when a name can't be found in the Patients list.

        "Unpaid" means balance > 0, the same rule the Unpaid Procedures card
        and the Outstanding Balance card use, so the totals agree.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        # Phase 3: aggregate switch on and built -> read only the has_unpaid documents.
        if self._agg_enabled() and self._agg_ready():
            return self._agg_admin_unpaid_procedures()

        try:
            # --- name sources, best first -------------------------------------
            # 1. Customer_Account firstname/lastname: the same editable name
            #    My Patients and the Treatment Information window show. Walk-in
            #    accounts are NOT in the User Management cache, so accounts
            #    missing from it are read directly (a few reads, remembered).
            # 2. Patients collection (by account link, then by patient id).
            name_by_patient_id = {}
            name_by_account = {}
            for patient_id, pdata in self._get_patients_cached():
                parts = [
                    str(pdata.get("first_name", "")).strip(),
                    str(pdata.get("middle_name", "")).strip(),
                    str(pdata.get("last_name", "")).strip(),
                ]
                full = " ".join(part for part in parts if part)
                if not full:
                    continue
                name_by_patient_id[patient_id] = full
                linked_uid = pdata.get("account_uid") or ""
                if linked_uid and linked_uid not in name_by_account:
                    name_by_account[linked_uid] = full

            managed = None  # uid -> account data, built on first use
            direct_names = self.cache.get("unpaid_account_names")
            if direct_names is None:
                direct_names = {}
            direct_changed = False

            def account_name(account_uid):
                nonlocal managed, direct_changed
                if not account_uid:
                    return ""
                if managed is None:
                    managed = {uid: acc for uid, acc in self._get_manageable_accounts_cached()}
                acc = managed.get(account_uid)
                if acc is None:
                    if account_uid in direct_names:
                        return direct_names[account_uid]
                    try:
                        snap = (
                            self.db.collection(self.Customer_Account)
                            .document(account_uid)
                            .get()
                        )
                        acc = snap.to_dict() if snap.exists else {}
                    except Exception as e:
                        print("UNPAID NAME LOOKUP FAILED:", account_uid, e)
                        return ""
                    nm = (
                        f"{acc.get('firstname') or ''} {acc.get('lastname') or ''}".strip()
                        or str(acc.get("name") or "").strip()
                    )
                    direct_names[account_uid] = nm
                    direct_changed = True
                    return nm
                return (
                    f"{acc.get('firstname') or ''} {acc.get('lastname') or ''}".strip()
                    or str(acc.get("name") or "").strip()
                )

            rows = []
            total_balance = 0.0

            for data in self._get_done_procedures_cached():
                procs = data.get("procedures", [])
                if not isinstance(procs, list):
                    continue

                # Two places can say which account this record belongs to: the
                # uid saved inside the record, and the record's real location
                # in the database. They can disagree (e.g. records copied by a
                # patient merge keep the old uid), so try both.
                field_uid = str(data.get("uid") or "").strip()
                path_uid = str(data.get("_account_uid") or "").strip()
                uid_candidates = []
                for cand in (path_uid, field_uid):
                    if cand and cand not in uid_candidates:
                        uid_candidates.append(cand)
                account_uid = path_uid or field_uid
                patient_unq_id = str(data.get("Patient_unq_id") or "").strip()

                resolved_name = None  # same patient for every row of this record

                for p in procs:
                    if not isinstance(p, dict):
                        continue

                    balance = self.safe_float(p.get("balance", 0))
                    if balance <= 0:
                        continue
                    _is_braces = "braces" in str(p.get("procedure", "")).strip().lower()
                    _scope = (request.args.get("scope") or "").strip().lower()
                    if _scope == "braces":
                        if not _is_braces:
                            continue
                    else:
                        # Orthodontic braces are tracked in their own section.
                        if _is_braces:
                            continue

                    if resolved_name is None:
                        resolved_name = ""
                        for cand in uid_candidates:
                            resolved_name = account_name(cand) or name_by_account.get(cand) or ""
                            if resolved_name:
                                break
                        if not resolved_name:
                            resolved_name = name_by_patient_id.get(patient_unq_id) or ""
                        if not resolved_name:
                            print(
                                "UNPAID LIST: no name found. uid in record:", repr(field_uid),
                                "| record stored under account:", repr(path_uid),
                                "| Patient_unq_id:", repr(patient_unq_id),
                            )

                    rows.append({
                        "patient_name": resolved_name or "Unknown patient",
                        "uid": account_uid,
                        "patient_id": (self._get_account_to_patient_map().get(account_uid) or patient_unq_id),
                        "procedure": str(p.get("procedure", "") or ""),
                        "tooth": str(p.get("tooth", "") or ""),
                        "date": str(p.get("date", "") or "").strip(),
                        "dentist": str(p.get("dentist", "") or ""),
                        "value": round(self.safe_float(p.get("value", 0)), 2),
                        "paid": round(self.safe_float(p.get("paid", 0)), 2),
                        "balance": round(balance, 2),
                    })
                    total_balance += balance

            if direct_changed:
                self.cache.set("unpaid_account_names", direct_names, ttl_seconds=self.CACHE_TTL_SECONDS)

            rows.sort(key=lambda r: r["balance"], reverse=True)

            return jsonify({
                "success": True,
                "rows": rows,
                "total_balance": round(total_balance, 2),
            })

        except Exception as e:
            print("UNPAID PROCEDURES ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def get_approve(self, uid):
        
        if not self._is_owner_or_admin(uid):
            return jsonify({"error": "Unauthorized"}), 403
        
        try:
            print("Searching UID:", uid)

            approve_list = []

            docs = (
                self.db.collection(self.Customer_Account)
                .document(uid)
                .collection("Approve")
                .stream()
            )

            for doc in docs:
                print("Document ID:", doc.id)

                data = doc.to_dict()
                print(data)

                data["id"] = doc.id
                # The patient's own bookings are shown in "Upcoming Schedule".
                data["booked_by_patient"] = (
                    doc.id != "next_visit" and data.get("booked_by") == "patient"
                )
                approve_list.append(data)

            print("Returned:", approve_list)

            return jsonify(approve_list)

        except Exception as e:
            print(e)
            return jsonify({"error": "Something went wrong. Please try again."}), 500

    def get_my_bookings(self, uid):
        """
        Appointments the patient booked THEMSELVES, for the "Upcoming Schedule"
        section of their profile: still waiting for the clinic (appointments)
        and already accepted (Approve, booked_by == "patient"). The dentist's
        own suggestions stay in get_approve ("Next Schedule").
        """
        if not self._is_owner_or_admin(uid):
            return jsonify({"error": "Unauthorized"}), 403
        try:
            account_ref = self.db.collection(self.Customer_Account).document(uid)
            items = []

            def pick(doc, status):
                data = doc.to_dict() or {}
                return {
                    "id": doc.id,
                    "appointment_date": data.get("appointment_date", ""),
                    "DentistName": data.get("DentistName", ""),
                    "Service": data.get("Service", ""),
                    "UrgencyLevel": data.get("UrgencyLevel", ""),
                    "status": status,
                    # "reschedule" / "cancel" while a request is open, else "".
                    "change_request": (
                        (data.get("change_request") or {}).get("kind", "")
                        if (data.get("change_request") or {}).get("status") == "open" else ""
                    ),
                }

            for doc in account_ref.collection(self.Appointment_cliets).stream():
                st = str((doc.to_dict() or {}).get("status", "")).strip().lower()
                if st in ("decline", "declined", "rejected", "cancelled", "canceled"):
                    continue
                items.append(pick(doc, "pending"))

            for doc in account_ref.collection("Approve").stream():
                data = doc.to_dict() or {}
                if doc.id == "next_visit" or data.get("booked_by") != "patient":
                    continue
                if str(data.get("status", "")).strip().lower() not in ("accept", "accepted"):
                    continue
                items.append(pick(doc, "accepted"))

            items.sort(key=lambda i: str(i.get("appointment_date", "")))
            return jsonify(items)
        except Exception as e:
            print("GET MY BOOKINGS ERROR:", e)
            return jsonify({"error": "Something went wrong. Please try again."}), 500

    # =====================================================================
    # ORTHODONTIC BRACES: AUTOMATIC NEXT-APPOINTMENT PROPOSAL
    # =====================================================================
    # When a treatment row for Orthodontic Braces carries a next-appointment
    # DATE (no time), it becomes a proposal the patient answers from their
    # profile within BRACES_DECISION_DAYS days:
    #   accept     -> patient picks a time, a normal PENDING appointment is
    #                 created from their previous details (admin still accepts)
    #   reschedule -> patient picks a new date and time, also a PENDING
    #                 appointment (admin approves it in Appointments)
    #   reject     -> proposal is dropped, admin sees it as rejected
    #   no answer  -> the daily cron confirms it automatically
    #
    # Two documents carry a proposal:
    #   <Customer_Account>/<uid>/Approve/next_visit   what the patient's
    #       My Schedule card reads (type = "braces_followup")
    #   Braces_Proposals/<uid>   one per patient; what the admin Appointments
    #       sidebar and the cron read. auto_confirm_at exists ONLY while the
    #       proposal is awaiting an answer, so the cron's range query never
    #       re-reads answered ones.

    BRACES_PROCEDURE = "Orthodontic Braces"
    BRACES_DECISION_DAYS = 10
    BRACES_PROPOSALS = "Braces_Proposals"
    BRACES_DEFAULT_DENTIST = "Dr. Julix Dionne Capizonda"
    BRACES_MAX_DAYS_AHEAD = 120
    # Hourly clinic slots, same as the booking form's time list.
    CLINIC_TIME_SLOTS = tuple("%02d:00" % h for h in range(9, 18))

    def _is_walkin_uid(self, uid):
        uid = str(uid or "")
        return (not uid) or uid.startswith("walkin_")

    def _braces_proposal_ref(self, uid):
        return self.db.collection(self.BRACES_PROPOSALS).document(str(uid))

    def _braces_next_visit_ref(self, uid):
        return (
            self.db.collection(self.Customer_Account)
            .document(str(uid))
            .collection("Approve")
            .document("next_visit")
        )

    def _braces_today(self):
        return datetime.now(PH_TZ).date()

    @staticmethod
    def _braces_parse_day(value):
        try:
            return datetime.strptime(str(value or "").strip()[:10], "%Y-%m-%d").date()
        except ValueError:
            return None

    def _braces_open_day(self, day):
        """`day`, or the next day that is not blocked for the whole day."""
        full = {b.get("date") for b in self._load_blocked_slots() if b.get("full_day")}
        for _ in range(366):
            if day.strftime("%Y-%m-%d") not in full:
                break
            day += timedelta(days=1)
        return day

    def _braces_open_times(self, day_str, dentist_name="", exclude_uid=None):
        """
        Hourly slots (HH:MM) still open on this day: not blocked by the
        dentist, not already taken by an accepted appointment of the same
        dentist, and not in the past. Empty list if the day is closed.
        """
        day = self._braces_parse_day(day_str)
        if day is None or day < self._braces_today():
            return []

        blocked_times = set()
        for b in self._load_blocked_slots():
            if b.get("date") == day_str:
                if b.get("full_day"):
                    return []
                blocked_times = set(b.get("blocked_times") or [])

        try:
            counts = self._slot_counts(day_str, exclude_uid=exclude_uid)
        except Exception as e:
            print("BRACES OPEN TIMES LOOKUP ERROR:", e)
            return []

        now_ph = datetime.now(PH_TZ)
        slots = []
        for t in self.CLINIC_TIME_SLOTS:
            if t in blocked_times or counts.get(t, 0) >= self.SLOT_CAPACITY:
                continue
            if day == now_ph.date() and t <= now_ph.strftime("%H:%M"):
                continue
            slots.append(t)
        return slots

    def _braces_patient_name(self, patient_id, uid):
        """Display name for the admin panel: the account's own name first
        (firstname / lastname, or the Google "name"), then the Patients
        record, then the last booking."""
        try:
            acc = self.db.collection(self.Customer_Account).document(str(uid)).get()
            if acc.exists:
                a = acc.to_dict() or {}
                name = f"{a.get('firstname', '')} {a.get('lastname', '')}".strip()
                if name:
                    return name
                name = str(a.get("name", "") or "").strip()
                if name:
                    return name
        except Exception as e:
            print("BRACES PATIENT NAME ACCOUNT ERROR:", e)
        try:
            snap = self.db.collection(self.Doc_Patients).document(str(patient_id)).get()
            if snap.exists:
                d = snap.to_dict() or {}
                name = f"{d.get('first_name', '')} {d.get('last_name', '')}".strip()
                if name:
                    return name
        except Exception as e:
            print("BRACES PATIENT NAME ERROR:", e)
        info = self.get_previous_booking_info(uid) or {}
        return f"{info.get('FirstName', '')} {info.get('LastName', '')}".strip() or "Patient"

    def _braces_drop_awaiting(self, uid):
        """Remove a proposal that is still waiting for an answer."""
        if self._is_walkin_uid(uid):
            return
        try:
            ref = self._braces_proposal_ref(uid)
            snap = ref.get()
            if snap.exists and (snap.to_dict() or {}).get("status") == "awaiting":
                ref.delete()
        except Exception as e:
            print("BRACES DROP PROPOSAL ERROR:", e)

    def _write_next_visit(self, next_visit_ref, patient_id, uid, date_value, service, dentist):
        """
        Set or clear the patient's "next visit" suggestion after a treatment
        record is saved. Every procedure except Orthodontic Braces keeps the
        original behaviour (a date + time suggestion). Braces for a patient
        with a login becomes a date-only proposal with a decision deadline.
        """
        date_value = str(date_value or "").strip()
        service = str(service or "").strip()

        if not date_value:
            next_visit_ref.delete()
            self._braces_drop_awaiting(uid)
            return

        proposal = (
            service == self.BRACES_PROCEDURE
            and not self._is_walkin_uid(uid)
            and self._braces_parse_day(date_value) is not None
        )

        if not proposal:
            next_visit_ref.set({
                "Patient_unq_id": patient_id,
                "uid": uid,
                "appointment_date": date_value,
                "Service": service,
                "DentistName": dentist,
                "status": "suggested",
                "source": "treatment_record",
                "created_at": datetime.now(UTC).isoformat()
            })
            self._braces_drop_awaiting(uid)
            return

        today = self._braces_today()
        day = self._braces_open_day(self._braces_parse_day(date_value))
        if day < today:
            # An old visit entered afterwards: nothing left to propose.
            next_visit_ref.delete()
            self._braces_drop_awaiting(uid)
            return
        day_str = day.strftime("%Y-%m-%d")
        dentist = str(dentist or "").strip() or self.BRACES_DEFAULT_DENTIST

        prop_ref = self._braces_proposal_ref(uid)
        prior = prop_ref.get()
        prior_data = (prior.to_dict() or {}) if prior.exists else {}
        if prior_data.get("appointment_date") == day_str and prior_data.get("status"):
            # Same date already proposed (still waiting, or already answered):
            # re-saving the record must not restart the clock or re-notify.
            return

        now_ph = datetime.now(PH_TZ)
        deadline = now_ph + timedelta(days=self.BRACES_DECISION_DAYS)
        last_ok = day - timedelta(days=1)
        cap = datetime(last_ok.year, last_ok.month, last_ok.day, 23, 59, 59, tzinfo=PH_TZ)
        if cap < now_ph:
            cap = datetime(today.year, today.month, today.day, 23, 59, 59, tzinfo=PH_TZ)
        deadline = min(deadline, cap)
        expires_iso = deadline.astimezone(UTC).isoformat()
        created = datetime.now(UTC).isoformat()

        next_visit_ref.set({
            "Patient_unq_id": patient_id,
            "uid": uid,
            "appointment_date": day_str,
            "Service": self.BRACES_PROCEDURE,
            "DentistName": dentist,
            "status": "suggested",
            "source": "treatment_record",
            "type": "braces_followup",
            "date_only": True,
            "decision_days": self.BRACES_DECISION_DAYS,
            "expires_at": expires_iso,
            "created_at": created
        })
        prop_ref.set({
            "uid": uid,
            "account_collection": self.Customer_Account,
            "patient_id": patient_id,
            "patient_name": self._braces_patient_name(patient_id, uid),
            "appointment_date": day_str,
            "Service": self.BRACES_PROCEDURE,
            "DentistName": dentist,
            "status": "awaiting",
            "created_at": created,
            "auto_confirm_at": expires_iso,
            "admin_seen": True
        })
        self._record_schedule_notification(
            uid, "braces_proposal", main_collection=self.Customer_Account,
            service=self.BRACES_PROCEDURE, appointment_date=day_str,
            dentist_name=dentist
        )

    def _braces_build_booking(self, uid, patient_id, appointment_date):
        """
        The booking fields for a braces visit, copied from what the patient
        entered before (identity, address, medical history). Returns None
        when there is not enough on file; the patient then fills the normal
        booking form once.
        """
        account_ref = self.db.collection(self.Customer_Account).document(str(uid))
        acct_snap = account_ref.get()
        if not acct_snap.exists:
            return None
        acct = acct_snap.to_dict() or {}
        info = self.get_previous_booking_info(uid) or {}

        patient = {}
        try:
            ps = self.db.collection(self.Doc_Patients).document(str(patient_id)).get()
            if ps.exists:
                patient = ps.to_dict() or {}
        except Exception as e:
            print("BRACES BOOKING PATIENT LOOKUP ERROR:", e)

        def pick(*values):
            for v in values:
                v = str(v or "").strip()
                if v:
                    return v
            return ""

        first = pick(info.get("FirstName"), patient.get("first_name"))
        middle = pick(info.get("MiddleName"), patient.get("middle_name"))
        last = pick(info.get("LastName"), patient.get("last_name"))
        if not (first and last):
            return None

        extra = self._patient_details_for(uid)
        summary = self._latest_appointment_summary(uid) or {}
        history = summary.get("medical_history") or {}
        birthday = pick(info.get("Birthday"), patient.get("birthday"))

        age = pick(info.get("Age"))
        if not age and birthday:
            born = self._braces_parse_day(birthday)
            if born:
                today = self._braces_today()
                age = str(today.year - born.year - ((today.month, today.day) < (born.month, born.day)))

        booking = {
            "patient_id": patient_id,
            "uid": uid,
            "email": pick(acct.get("email")),
            "FirstName": first,
            "MiddleName": middle,
            "LastName": last,
            "Address": pick(info.get("Address"), extra.get("address")),
            "ContactNumber": pick(info.get("ContactNumber"), acct.get("contact_number"), acct.get("ContactNumber")),
            "Nationality": pick(info.get("Nationality"), extra.get("nationality")),
            "Religion": pick(info.get("Religion"), extra.get("religion")),
            "Age": age,
            "Sex": pick(info.get("Sex"), acct.get("last_sex"), acct.get("sex")),
            "Birthday": birthday,
            "Occupation": pick(info.get("Occupation"), extra.get("occupation")),
            "CivilStatus": pick(info.get("CivilStatus"), acct.get("CivilStatus")),
            "Service": self.BRACES_PROCEDURE,
            "UrgencyLevel": "Normal",
            "appointment_date": appointment_date,
        }
        for key in self.MEDICAL_HISTORY_KEYS:
            booking[key] = str(history.get(key) or "")
        return booking

    def _braces_load_for_patient(self, uid):
        """(next_visit ref, its data) when the patient has a live proposal."""
        ref = self._braces_next_visit_ref(uid)
        snap = ref.get()
        data = (snap.to_dict() or {}) if snap.exists else {}
        if data.get("type") != "braces_followup" or data.get("status") != "suggested":
            return ref, None
        return ref, data

    def braces_open_times(self):
        """Patient side: open time slots for a date, for the time picker."""
        uid = session.get("uid")
        if not uid:
            return jsonify({"success": False, "message": "Not logged in"}), 401
        day_str = bleach.clean(request.args.get("date", "")).strip()
        day = self._braces_parse_day(day_str)
        if day is None or len(day_str) != 10:
            return jsonify({"success": False, "message": "Invalid date"}), 400
        _ref, prop = self._braces_load_for_patient(uid)
        if not prop:
            return jsonify({"success": False, "message": "No proposal is waiting for you."}), 404
        times = self._braces_open_times(day_str, prop.get("DentistName") or self.BRACES_DEFAULT_DENTIST, uid)
        return jsonify({"success": True, "date": day_str, "times": times})

    def _braces_create_pending(self, uid, prop, appointment_date, status, extra_fields=None):
        """
        Create the patient's PENDING appointment (what the admin Appointments
        sidebar lists), remove the proposal card and record the answer.
        Returns (ok, response) -- response is a (json, code) pair on failure.
        """
        booking = self._braces_build_booking(uid, prop.get("Patient_unq_id"), appointment_date)
        if booking is None:
            return False, (jsonify({
                "success": False,
                "needs_form": True,
                "message": (
                    "We could not find your previous details. "
                    "Please use Book Appointment and fill in the form once."
                )
            }), 409)

        booking["braces_followup"] = True
        booking["proposal_date"] = prop.get("appointment_date", "")
        booking.update(extra_fields or {})

        account_ref = self.db.collection(self.Customer_Account).document(str(uid))
        appt_ref = account_ref.collection(self.Appointment_cliets).document()
        batch = self.db.batch()
        batch.set(appt_ref, booking)
        batch.delete(self._braces_next_visit_ref(uid))
        batch.set(self._braces_proposal_ref(uid), {
            "status": status,
            "chosen_appointment_date": appointment_date,
            "responded_at": datetime.now(UTC).isoformat(),
            "pending_appointment_id": appt_ref.id,
            "admin_seen": False,
            "auto_confirm_at": firestore.DELETE_FIELD,
        }, merge=True)
        batch.commit()
        return True, None

    @booking_locked(lambda self: (jsonify({"success": False, "message": self.BOOKING_BUSY_MESSAGE}), 503))
    def braces_proposal_accept(self):
        """Patient accepts the proposed date and picks a time."""
        uid = session.get("uid")
        if not uid:
            return jsonify({"success": False, "message": "Not logged in"}), 401
        time_str = bleach.clean(request.form.get("time", "")).strip()
        try:
            _ref, prop = self._braces_load_for_patient(uid)
            if not prop:
                return jsonify({"success": False, "message": "This proposal is no longer available."}), 404
            day_str = prop.get("appointment_date", "")
            dentist = prop.get("DentistName") or self.BRACES_DEFAULT_DENTIST
            times = self._braces_open_times(day_str, dentist, uid)
            if time_str not in times:
                return jsonify({
                    "success": False,
                    "message": "That time is not available. Please choose another time or reschedule.",
                    "times": times
                }), 409
            ok, err = self._braces_create_pending(uid, prop, f"{day_str} {time_str}", "accepted")
            if not ok:
                return err
            return jsonify({"success": True, "message": "Your appointment request was sent to the clinic for confirmation."})
        except Exception as e:
            print("BRACES ACCEPT ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    @booking_locked(lambda self: (jsonify({"success": False, "message": self.BOOKING_BUSY_MESSAGE}), 503))
    def braces_proposal_reschedule(self):
        """Patient picks a different date and time; the admin still approves it."""
        uid = session.get("uid")
        if not uid:
            return jsonify({"success": False, "message": "Not logged in"}), 401
        day_str = bleach.clean(request.form.get("date", "")).strip()
        time_str = bleach.clean(request.form.get("time", "")).strip()
        try:
            day = self._braces_parse_day(day_str)
            today = self._braces_today()
            if (day is None or len(day_str) != 10 or day < today
                    or day > today + timedelta(days=self.BRACES_MAX_DAYS_AHEAD)):
                return jsonify({"success": False, "message": "Please choose a valid date."}), 400
            _ref, prop = self._braces_load_for_patient(uid)
            if not prop:
                return jsonify({"success": False, "message": "This proposal is no longer available."}), 404
            dentist = prop.get("DentistName") or self.BRACES_DEFAULT_DENTIST
            times = self._braces_open_times(day_str, dentist, uid)
            if time_str not in times:
                return jsonify({
                    "success": False,
                    "message": "That time is not available. Please choose another.",
                    "times": times
                }), 409
            ok, err = self._braces_create_pending(
                uid, prop, f"{day_str} {time_str}", "rescheduled",
                {"rescheduled_from": prop.get("appointment_date", "")}
            )
            if not ok:
                return err
            return jsonify({"success": True, "message": "Your new schedule was sent to the clinic for approval."})
        except Exception as e:
            print("BRACES RESCHEDULE ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def braces_proposal_reject(self):
        """Patient rejects the proposal: it is dropped and the admin is told."""
        uid = session.get("uid")
        if not uid:
            return jsonify({"success": False, "message": "Not logged in"}), 401
        reason = bleach.clean(request.form.get("reason", "")).strip()[:300]
        try:
            ref, prop = self._braces_load_for_patient(uid)
            if not prop:
                return jsonify({"success": False, "message": "This proposal is no longer available."}), 404
            batch = self.db.batch()
            batch.delete(ref)
            batch.set(self._braces_proposal_ref(uid), {
                "status": "rejected",
                "reason": reason,
                "responded_at": datetime.now(UTC).isoformat(),
                "admin_seen": False,
                "auto_confirm_at": firestore.DELETE_FIELD,
            }, merge=True)
            batch.commit()
            return jsonify({"success": True, "message": "The proposed appointment was cancelled."})
        except Exception as e:
            print("BRACES REJECT ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    @booking_locked(lambda self: "no_slot")
    def _braces_auto_confirm(self, uid, prop):
        """
        Confirm one proposal nobody answered in time: the proposed day (or the
        next open one) at its first open hour, straight into Approve, using the
        patient's previous details. Returns a short status string.
        """
        prop_ref = self._braces_proposal_ref(uid)
        nv_ref = self._braces_next_visit_ref(uid)
        nv_snap = nv_ref.get()
        nv = (nv_snap.to_dict() or {}) if nv_snap.exists else {}
        if nv.get("type") != "braces_followup" or nv.get("appointment_date") != prop.get("appointment_date"):
            prop_ref.delete()
            return "stale"

        today = self._braces_today()
        day = self._braces_parse_day(prop.get("appointment_date"))
        if day is None or day < today:
            batch = self.db.batch()
            batch.delete(nv_ref)
            batch.set(prop_ref, {
                "status": "expired", "responded_at": datetime.now(UTC).isoformat(),
                "admin_seen": False, "auto_confirm_at": firestore.DELETE_FIELD,
            }, merge=True)
            batch.commit()
            return "expired"

        dentist = prop.get("DentistName") or self.BRACES_DEFAULT_DENTIST
        day = self._braces_open_day(day)
        chosen = None
        for offset in range(15):
            ds = (day + timedelta(days=offset)).strftime("%Y-%m-%d")
            times = self._braces_open_times(ds, dentist, uid)
            if times:
                chosen = f"{ds} {times[0]}"
                break
        if not chosen:
            return "no_slot"          # retried by the next daily run

        booking = self._braces_build_booking(uid, prop.get("patient_id"), chosen)
        if booking is None:
            prop_ref.set({
                "status": "needs_review", "responded_at": datetime.now(UTC).isoformat(),
                "admin_seen": False, "auto_confirm_at": firestore.DELETE_FIELD,
            }, merge=True)
            return "no_details"

        account_ref = self.db.collection(self.Customer_Account).document(str(uid))
        approve_ref = account_ref.collection("Approve").document()
        now_iso = datetime.now(UTC).isoformat()
        data = dict(booking)
        data.update({
            "status": "accept",
            "Patient_unq_id": approve_ref.id,
            "DentistName": dentist,
            "accepted_at": now_iso,
            "auto_confirmed": True,
            "braces_followup": True,
            "proposal_date": prop.get("appointment_date", ""),
        })
        batch = self.db.batch()
        batch.set(approve_ref, data)
        batch.delete(nv_ref)
        batch.set(prop_ref, {
            "status": "auto_confirmed",
            "chosen_appointment_date": chosen,
            "responded_at": now_iso,
            "admin_seen": False,
            "auto_confirm_at": firestore.DELETE_FIELD,
        }, merge=True)
        batch.commit()

        try:
            account_ref.update({"has_history": True, "last_approved_at": now_iso})
        except Exception as e:
            print("BRACES AUTO CONFIRM ACCOUNT UPDATE ERROR:", e)

        self._record_schedule_notification(
            uid, "braces_auto", main_collection=self.Customer_Account,
            service=self.BRACES_PROCEDURE, appointment_date=chosen,
            dentist_name=dentist
        )
        try:
            email = (account_ref.get().to_dict() or {}).get("email")
            if email:
                fullname = f"{data.get('FirstName', '')} {data.get('LastName', '')}".strip()
                threading.Thread(
                    target=self.send_appointment_email,
                    args=(email, fullname, "accept", data),
                    daemon=True
                ).start()
        except Exception as e:
            print("BRACES AUTO CONFIRM EMAIL ERROR:", e)
        return "confirmed"

    def admin_braces_proposals(self):
        """
        Admin Appointments sidebar: braces proposals still waiting for the
        patient, plus answers the admin has not looked at yet. Two cheap
        equality queries on one small collection, never the whole table.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            found = {}
            for field, value in (("status", "awaiting"), ("admin_seen", False)):
                query = self.db.collection(self.BRACES_PROPOSALS).where(
                    filter=FieldFilter(field, "==", value)
                )
                for snap in query.stream():
                    found[snap.id] = snap.to_dict() or {}

            now = datetime.now(UTC)
            rows = []
            for uid, d in found.items():
                status = d.get("status", "")
                days_left = None
                if status == "awaiting" and d.get("auto_confirm_at"):
                    try:
                        due = datetime.fromisoformat(d["auto_confirm_at"])
                        secs = (due - now).total_seconds()
                        days_left = max(0, int(-(-secs // 86400)))
                    except ValueError:
                        days_left = None
                name = d.get("patient_name") or "Patient"
                if name == "Patient":
                    # Proposals made before the name lookup was fixed.
                    resolved = self._braces_patient_name(d.get("patient_id"), uid)
                    if resolved and resolved != "Patient":
                        name = resolved
                        try:
                            self._braces_proposal_ref(uid).update({"patient_name": resolved})
                        except Exception as e:
                            print("BRACES NAME BACKFILL ERROR:", e)
                rows.append({
                    "uid": uid,
                    "patient_name": name,
                    "service": d.get("Service", self.BRACES_PROCEDURE),
                    "appointment_date": d.get("appointment_date", ""),
                    "chosen_appointment_date": d.get("chosen_appointment_date", ""),
                    "status": status,
                    "reason": d.get("reason", ""),
                    "days_left": days_left,
                    "responded_at": d.get("responded_at", ""),
                    "auto_confirm_at": d.get("auto_confirm_at", ""),
                    "unseen": status != "awaiting" and d.get("admin_seen") is False,
                })
            # Waiting ones first (soonest deadline), then newest answers.
            rows.sort(key=lambda r: (
                0 if r["status"] == "awaiting" else 1,
                r["auto_confirm_at"] if r["status"] == "awaiting" else "",
                "".join(chr(255 - ord(c)) for c in r["responded_at"]),
            ))
            return jsonify({"success": True, "rows": rows})
        except Exception as e:
            print("ADMIN BRACES PROPOSALS ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def admin_braces_proposals_seen(self):
        """Mark one answered proposal (uid) or all of them (uid=all) as read."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        uid = bleach.clean(request.form.get("uid", "")).strip()
        if not uid:
            return jsonify({"success": False, "message": "No patient specified"}), 400
        try:
            if uid == "all":
                query = self.db.collection(self.BRACES_PROPOSALS).where(
                    filter=FieldFilter("admin_seen", "==", False)
                )
                for snap in query.stream():
                    if (snap.to_dict() or {}).get("status") != "awaiting":
                        snap.reference.update({"admin_seen": True})
            else:
                ref = self._braces_proposal_ref(uid)
                snap = ref.get()
                if snap.exists and (snap.to_dict() or {}).get("status") != "awaiting":
                    ref.update({"admin_seen": True})
            return jsonify({"success": True})
        except Exception as e:
            print("ADMIN BRACES SEEN ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def cron_auto_confirm_proposals(self):
        """
        Daily job (same X-Cron-Token as the reminders): confirm every braces
        proposal whose decision window ended without an answer. Safe to run
        more than once a day.
        """
        expected = os.getenv("REMINDER_CRON_TOKEN", "")
        supplied = request.headers.get("X-Cron-Token", "")
        if len(expected) < 24 or not hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8")
        ):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        now_iso = datetime.now(UTC).isoformat()
        counts = {}
        query = self.db.collection(self.BRACES_PROPOSALS).where(
            filter=FieldFilter("auto_confirm_at", "<=", now_iso)
        )
        for snap in query.stream():
            prop = snap.to_dict() or {}
            try:
                if prop.get("status") != "awaiting":
                    snap.reference.update({"auto_confirm_at": firestore.DELETE_FIELD})
                    result = "skipped"
                else:
                    result = self._braces_auto_confirm(snap.id, prop)
            except Exception as e:
                print("BRACES AUTO CONFIRM ERROR:", snap.id, e)
                result = "failed"
            counts[result] = counts.get(result, 0) + 1

        try:
            for _k, _v in self._reminders_auto_book().items():
                counts["reminder_" + _k] = _v
        except Exception as e:
            print("REMINDERS AUTO BOOK ERROR:", e)

        print("BRACES AUTO CONFIRM:", counts)
        return jsonify({"success": True, "results": counts})

    def patient_decline_appointment(self):
        """
        Patient declines / cancels an appointment from
        their own schedule. The uid always comes from the
        session and the document is only ever removed from
        that account's own Approve subcollection, so a
        patient cannot touch another account's appointments.
        """
        uid = session.get('uid')
        if not uid:
            return jsonify({"success": False, "message": "Not logged in"}), 401

        appointment_id = bleach.clean(request.form.get("appointment_id", "").strip())
        if not appointment_id:
            return jsonify({"success": False, "message": "No appointment specified"}), 400

        try:
            doc_ref = (
                self.db.collection(self.Customer_Account)
                .document(uid)
                .collection("Approve")
                .document(appointment_id)
            )

            doc = doc_ref.get()
            if not doc.exists:
                return jsonify({"success": False, "message": "Appointment not found"}), 404

            doc_ref.delete()

            return jsonify({"success": True, "message": "Appointment declined"})

        except Exception as e:
            print("PATIENT DECLINE APPOINTMENT ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def _find_unlinked_patient_by_name_parts(self, first_name, middle_name, last_name, birthday=""):
        """
        Strict, login-card-only lookup. Deliberately NOT used by find_patient()
        or anything that creates, links or merges records.

        A candidate must be an UNLINKED patient (no account, or a walkin_
        placeholder) and one name must be completely contained in the other:
        every word of the shorter name appears in the longer one, with at
        least two shared words. "Felix Adrian Prieto Roa" matches a walk-in
        "Felix Adrian" + "Prieto Roa", but "Adrian Porras Prieto" does not
        (Porras is not in that name). If two different patients tie, nothing
        is suggested rather than guessing. Never raises.
        """
        try:
            def words(*parts):
                return set(" ".join(
                    self.normalize_patient_name(x) for x in parts if x
                ).split())

            query = words(first_name, middle_name, self.split_suffix(last_name)[0])
            birthday = str(birthday or "").strip()
            if len(query) < 2:
                return None

            found = []
            for patient_id, data in self._get_patients_cached():
                data = data or {}
                uid = data.get("account_uid") or ""
                if uid and not uid.startswith("walkin_"):
                    continue
                stored = words(
                    data.get("first_name_normalized", ""),
                    data.get("middle_name_normalized", ""),
                    self.normalize_last_name(data.get("last_name_normalized", "")),
                )
                if self.suffixes_conflict(last_name, data.get("last_name", "")):
                    continue
                shared = query & stored
                if len(shared) < 2 or not (shared == query or shared == stored):
                    continue
                stored_bday = str(data.get("birthday", "") or "").strip()
                if birthday and stored_bday and birthday != stored_bday:
                    continue
                found.append((len(shared), patient_id))

            if not found:
                return None
            found.sort(reverse=True)
            if len(found) > 1 and found[0][0] == found[1][0]:
                return None  # ambiguous: do not guess

            # Re-read the winner so a stale cache can't suggest a patient who
            # has since been linked, renamed or deleted.
            snap = self.db.collection(self.Doc_Patients).document(found[0][1]).get()
            if not snap.exists:
                return None
            fresh = snap.to_dict() or {}
            uid = fresh.get("account_uid") or ""
            if uid and not uid.startswith("walkin_"):
                return None
            fresh["patient_id"] = snap.id
            return fresh
        except Exception as e:
            print("NAME-PART PATIENT MATCH FAILED:", e)
            return None

    def find_unlinked_patient_match(self, first_name, last_name, middle_name="", birthday=""):
        match = self.find_patient(
            first_name=first_name, 
            middle_name=middle_name, 
            last_name=last_name,
            birthday=birthday
        )
        if match:
            # find_patient() returns its single best match even when that
            # patient is already linked to a real account. That is not a
            # candidate for this prompt, and it must not stop the strict
            # name-part search below from finding the unlinked walk-in.
            linked_uid = match.get("account_uid") or ""
            if linked_uid and not linked_uid.startswith("walkin_"):
                match = None
        if not match:
            # find_patient() only sees patients whose whole first or last
            # name equals the query's, so it misses a walk-in saved as
            # "Felix Adrian" / "Prieto Roa" when a Google sign-in splits the
            # same name as "Felix" / "Adrian Prieto Roa". For this prompt only
            # (the patient still has to press "Yes, that's me"), try a strict
            # name-part match against unlinked walk-in records.
            match = self._find_unlinked_patient_by_name_parts(
                first_name, middle_name, last_name, birthday
            )
        if not match:
            return None
        account_uid = match.get("account_uid") or ""
        # Empty, or still just a walk-in placeholder — treat as unlinked
        if not account_uid or account_uid.startswith("walkin_"):
            return match
        return None

    def maybe_flag_patient_match(self, uid, first_name, last_name, middle_name="", birthday=""):
        """Runs once per account. If an unlinked walk-in Patients record
        shares this name, stash it in session so the frontend can prompt."""
        try:
            print(f"--- PATIENT MATCH CHECK STARTING FOR UID: {uid} ---")
            print(f"Searching for: First='{first_name}', Last='{last_name}', Middle='{middle_name}', Bday='{birthday}'")
            
            account_ref = self.db.collection(self.Customer_Account).document(uid)
            # (The account doc used to be read here only to feed the guard
            # below. While that guard is switched off the read was wasted, so
            # it is skipped. If the guard is re-enabled, read the account again.)
            
            # TEMPORARY FIX: Ignore the 'patient_match_checked' flag so it runs again
            # if account_data.get("patient_match_checked"):
            #     print("SKIPPING: Already checked this account.")
            #     return
                
            # Mark as checked so it doesn't run on every single login in the future
            account_ref.set({"patient_match_checked": True}, merge=True)
            
            first_name = (first_name or "").strip()
            last_name = (last_name or "").strip()
            if not first_name or not last_name:
                print("SKIPPING: Missing first or last name.")
                return
                
            candidate = self.find_unlinked_patient_match(first_name, last_name, middle_name, birthday)
            
            declined = (account_ref.get().to_dict() or {}).get("patient_match_declined", [])
            if candidate and candidate["patient_id"] in declined:
                candidate = None
            
            if candidate:
                print(f"MATCH FOUND! Patient ID: {candidate['patient_id']}")
                session['pending_patient_match'] = {
                    "patient_id": candidate["patient_id"],
                    "display_name": f"{candidate.get('first_name','')} {candidate.get('last_name','')}".strip()
                }
            else:
                print("NO MATCH FOUND in Patients collection.")
                
        except Exception as e:
            print("PATIENT MATCH CHECK ERROR:", e)
    
    def has_visit_history(self, uid):
        """A real patient = someone with at least one accepted appointment
        (Approve) or completed treatment (Done_procedure)."""
        account_ref = self.db.collection(self.Customer_Account).document(uid)

        approve_docs = account_ref.collection("Approve").limit(1).stream()
        if any(True for _ in approve_docs):
            return True

        done_docs = account_ref.collection("Done_procedure").limit(1).stream()
        if any(True for _ in done_docs):
            return True

        return False
    
    def admin_procedure_chart_data(self):
        """
        Returns per-procedure breakdown. Now supports period filtering.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
            
        # Phase 3: aggregate switch on and built -> answer from the daily aggregates.
        if self._agg_enabled() and self._agg_ready():
            return self._agg_admin_procedure_chart_data()

        period = request.args.get("period", "overall").strip().lower()
        if period not in ("today", "weekly", "monthly", "yearly", "overall"):
            period = "overall"
        today = datetime.now(UTC).date()

        def int_arg(name, default):
            try:
                return int(request.args.get(name, default))
            except (TypeError, ValueError):
                return default

        week = int_arg("week", 0)
        month = request.args.get("month", "").strip()
        year = int_arg("year", today.year)

        # Determine the date window for the selected period.
        start_date = None
        end_date = None
        month_num = today.month
        if period == "today":
            start_date = today
            end_date = today
        elif period == "weekly":
            # week=0 is the most recent completed week (ending yesterday); week=N steps back.
            end_date = today - timedelta(days=1 + 7 * week)
            start_date = end_date - timedelta(days=6)
        elif period == "monthly":
            if month:
                try:
                    y, m = int(month[:4]), int(month[5:7])
                    year = max(1, min(y, today.year))
                    month_num = max(1, min(m, 12))
                    if year == today.year and month_num > today.month:
                        month_num = today.month
                except (ValueError, IndexError):
                    year = today.year
                    month_num = today.month
            else:
                year = today.year
                month_num = today.month
            start_date = datetime(year, month_num, 1).date()
            if month_num == 12:
                end_date = datetime(year + 1, 1, 1).date() - timedelta(days=1)
            else:
                end_date = datetime(year, month_num + 1, 1).date() - timedelta(days=1)
        elif period == "yearly":
            year = max(1, min(year, today.year))
            start_date = datetime(year, 1, 1).date()
            end_date = datetime(year, 12, 31).date()
        # 'overall' leaves start_date / end_date as None (no filter)

        counts = {}
        revenue = {}
        display_names = {}
        
        try:
            done_docs = self._get_done_procedures_cached()
            for data in done_docs:
                for p in data.get("procedures", []):
                    name = str(p.get("procedure", "")).strip()
                    if not name:
                        continue
                    key = name.lower()

                    def in_period(value):
                        if start_date is None:      # overall
                            return True
                        try:
                            day = datetime.fromisoformat(str(value).strip()).date()
                        except ValueError:
                            return False
                        return start_date <= day <= end_date

                    # Count by procedure date, revenue by the day it was paid.
                    done = in_period(p.get("date", ""))
                    money = sum(amt for d, amt in self._income_entries(p) if in_period(d))
                    if not done and not money:
                        continue
                    display_names.setdefault(key, name)
                    counts[key] = counts.get(key, 0) + (1 if done else 0)
                    revenue[key] = revenue.get(key, 0) + money
        except Exception as e:
            print("PROCEDURE CHART DATA ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

        # Earliest year with data, for the year/month pickers.
        earliest_year = today.year - 4
        try:
            for data in done_docs:
                for p in data.get("procedures", []):
                    date_str = str(p.get("date", "")).strip()
                    if not date_str:
                        continue
                    try:
                        d = datetime.fromisoformat(date_str).date()
                        if d.year < earliest_year:
                            earliest_year = d.year
                    except ValueError:
                        continue
        except Exception:
            pass
        min_year = max(earliest_year, today.year - 4)
        max_year = today.year
        max_month = today.month

        # Range label + stepper flags for the procedure chart picker.
        if period == "today":
            range_label = f"{today:%B} {today.day}, {today.year}"
            can_prev = False
            can_next = False
        elif period == "weekly":
            range_label = (
                f"{start_date:%b} {start_date.day} – {end_date:%b} {end_date.day}, {end_date.year}"
            )
            can_prev = True
            can_next = week > 0
        elif period == "monthly":
            range_label = f"{datetime(year, month_num, 1):%B} {year}"
            can_prev = year > min_year or (year == min_year and month_num > 1)
            can_next = year < today.year or (year == today.year and month_num < today.month)
        elif period == "yearly":
            range_label = str(year)
            can_prev = year > min_year
            can_next = year < today.year
        else:
            range_label = "All time"
            can_prev = False
            can_next = False

        def top_n(metric_dict, limit=10):
            sorted_keys = sorted(metric_dict.keys(), key=lambda k: metric_dict[k], reverse=True)
            top_keys = sorted_keys[:limit]
            other_keys = sorted_keys[limit:]
            labels = [display_names[k] for k in top_keys]
            values = [round(metric_dict[k], 2) for k in top_keys]
            if other_keys:
                other_total = round(sum(metric_dict[k] for k in other_keys), 2)
                if other_total > 0:
                    labels.append("Other")
                    values.append(other_total)
            return labels, values

        count_labels, count_values = top_n(counts)
        revenue_labels, revenue_values = top_n(revenue)
        
        return jsonify({
            "success": True,
            "counts": {"labels": count_labels, "data": count_values},
            "revenue": {"labels": revenue_labels, "data": revenue_values},
            "period": period,
            "week": week,
            "month": f"{year}-{month_num:02d}" if period == "monthly" else "",
            "year": year if period == "yearly" else None,
            "range_label": range_label,
            "can_prev": can_prev,
            "can_next": can_next,
            "min_year": min_year,
            "max_year": max_year,
            "max_month": max_month,
        })


    # ============================================================
    # PHASE 3: DAILY FINANCIAL AGGREGATES  (purely additive)
    # ============================================================
    # Nothing above this block was changed by Phase 3. What it adds:
    #
    #  * Stats_daily/{YYYY-MM-DD | undated}: one small document per day with
    #    that day's income, outstanding balance and per-procedure count and
    #    revenue. No uids are stored in it. Kept in step by tiny hook calls
    #    placed next to the existing Stats/financial_summary writes.
    #  * has_unpaid (bool) on every Done_procedure document.
    #  * _agg_admin_* : copies of the three scan-based endpoints with ONLY the
    #    data source swapped. The originals are untouched and still run
    #    whenever the switch is off, the aggregates were never built, or an
    #    aggregate read fails.
    #  * Admin-only tools: /admin/aggregates/repair, /compare and /switch.
    #
    # Every hook is wrapped so that an aggregate problem can never break the
    # save, edit, delete or payment it sits next to; the worst case is a
    # small drift that /admin/aggregates/repair rebuilds from the real data.
    AGG_COLLECTION = "Stats_daily"
    AGG_UNDATED = "undated"
    AGG_META = "_meta"
    AGG_UNPAID_TTL_SECONDS = 120
    _agg_lock = threading.Lock()
    _agg_repair_lock = threading.Lock()
    _agg_gen = 0
    _AGG_DATE_KEY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

    def _agg_enabled(self):
        """In-memory override (set by /admin/aggregates/switch) wins, then
        the USE_AGGREGATES environment variable. Off by default."""
        override = getattr(self, "_agg_override", None)
        if override is not None:
            return bool(override)
        return os.getenv("USE_AGGREGATES", "").strip().lower() in ("1", "true", "yes", "on")

    def _agg_num(self, value):
        """safe_float, but never NaN/inf, so an aggregate write can't fail."""
        n = self.safe_float(value)
        try:
            if n != n or n in (float("inf"), float("-inf")):
                return 0.0
            return float(n)
        except Exception:
            return 0.0

    def _agg_has_unpaid(self, procedures):
        """True when any row might still be listed as unpaid. Deliberately
        over-inclusive (a false True is harmless because the Unpaid table
        still filters row by row; a false False would hide a debt). Never
        raises."""
        try:
            if not isinstance(procedures, list):
                return False
            for p in procedures:
                if isinstance(p, dict) and not (self.safe_float(p.get("balance", 0)) <= 0):
                    return True
            return False
        except Exception:
            return True

    def _agg_invalidate_caches(self):
        try:
            self._agg_gen += 1
            self.cache.invalidate("agg_daily_all")
            self.cache.invalidate("agg_unpaid_docs")
        except Exception as e:
            print("AGGREGATE CACHE INVALIDATE FAILED:", e)

    # --- turning treatment rows into daily contributions ---------------
    def _agg_row_parts(self, p):
        """The pieces of one treatment row the aggregates care about, using
        exactly the same reading rules as the scan-based code."""
        if not isinstance(p, dict):
            return None
        paid = self._agg_num(p.get("paid", 0))
        balance = self._agg_num(p.get("balance", 0))
        bucket = self.AGG_UNDATED
        canon = False
        date_str = str(p.get("date", "")).strip()
        if date_str:
            try:
                parsed = datetime.fromisoformat(date_str).date()
                bucket = parsed.isoformat()
                # The day-by-day charts only count a row whose date text is
                # exactly YYYY-MM-DD; the monthly/yearly ones accept anything
                # fromisoformat understands. "canon" keeps the two apart.
                canon = (date_str == bucket)
            except Exception:
                bucket = self.AGG_UNDATED
        name = str(p.get("procedure", "")).strip()
        pid = ""
        if name:
            pid = "p" + hashlib.sha1(name.lower().encode("utf-8", "replace")).hexdigest()[:20]
        return {
            "bucket": bucket, "canon": canon, "paid": paid, "balance": balance,
            "name": name, "pid": pid,
        }

    def _agg_new_bucket(self):
        return {"rows": 0, "paid": 0.0, "paid_alt": 0.0, "outstanding": 0.0, "unpaid": 0, "procs": {}}

    def _agg_accumulate(self, net, parts, sign):
        key = parts["bucket"]
        b = net.get(key)
        if b is None:
            b = net[key] = self._agg_new_bucket()
        b["rows"] += sign
        field = "paid" if (parts["canon"] or key == self.AGG_UNDATED) else "paid_alt"
        b[field] += sign * parts["paid"]
        if parts["balance"] > 0:
            b["outstanding"] += sign * parts["balance"]
            b["unpaid"] += sign
        if parts["pid"]:
            pr = b["procs"].get(parts["pid"])
            if pr is None:
                pr = b["procs"][parts["pid"]] = {"n": parts["name"], "c": 0, "r": 0.0}
            pr["c"] += sign
            pr["r"] += sign * parts["paid"]
            if sign > 0 or not pr["n"]:
                pr["n"] = parts["name"]

    def _agg_delta_is_zero(self, b):
        if b["rows"] != 0 or b["unpaid"] != 0:
            return False
        for f in ("paid", "paid_alt", "outstanding"):
            if abs(b[f]) > 1e-9:
                return False
        for pr in b["procs"].values():
            if pr["c"] != 0 or abs(pr["r"]) > 1e-9:
                return False
        return True

    def _agg_increment_payload(self, b):
        data = {
            "rows": firestore.Increment(b["rows"]),
            "paid": firestore.Increment(b["paid"]),
            "paid_alt": firestore.Increment(b["paid_alt"]),
            "outstanding": firestore.Increment(b["outstanding"]),
            "unpaid": firestore.Increment(b["unpaid"]),
        }
        procs = {}
        for pid, pr in b["procs"].items():
            if pr["c"] == 0 and abs(pr["r"]) <= 1e-9:
                continue
            procs[pid] = {
                "n": pr["n"],
                "c": firestore.Increment(pr["c"]),
                "r": firestore.Increment(pr["r"]),
            }
        if procs:
            data["procs"] = procs
        return data

    def _agg_apply_rows(self, add=None, remove=None):
        """Add the daily contribution of the `add` rows and take away that of
        the `remove` rows (an edit passes both). Never raises; returns False
        if the aggregate write failed so the caller can ignore it safely."""
        try:
            net = {}
            for rows, sign in ((remove, -1), (add, 1)):
                for p in (rows or []):
                    parts = self._agg_row_parts(p)
                    if parts is not None:
                        self._agg_accumulate(net, parts, sign)
            writes = [(k, b) for k, b in net.items() if not self._agg_delta_is_zero(b)]
            for i in range(0, len(writes), 400):
                batch = self.db.batch()
                for key, b in writes[i:i + 400]:
                    ref = self.db.collection(self.AGG_COLLECTION).document(key)
                    batch.set(ref, self._agg_increment_payload(b), merge=True)
                batch.commit()
            return True
        except Exception as e:
            print("DAILY AGGREGATE UPDATE FAILED (run /admin/aggregates/repair):", e)
            return False
        finally:
            self._agg_invalidate_caches()

    def _agg_remove_done_doc(self, snap):
        """delete_patient hook: take a just-deleted Done_procedure document's
        rows out of the aggregates. Never raises."""
        try:
            rows = (snap.to_dict() or {}).get("procedures", [])
            if isinstance(rows, list):
                self._agg_apply_rows(remove=rows)
        except Exception as e:
            print("DAILY AGGREGATE REMOVE FAILED (run /admin/aggregates/repair):", e)

    # --- reading the aggregates ------------------------------------------
    def _agg_load_all(self, force=False):
        """Every Stats_daily document (one per active day), cached like the
        other admin caches and cleared by every aggregate write."""
        if not force:
            cached = self.cache.get("agg_daily_all")
            if cached is not None:
                return cached
        with self._agg_lock:
            if not force:
                cached = self.cache.get("agg_daily_all")
                if cached is not None:
                    return cached
            gen = self._agg_gen
            data = {}
            for doc in self.db.collection(self.AGG_COLLECTION).stream():
                data[doc.id] = doc.to_dict() or {}
            if gen == self._agg_gen:
                self.cache.set("agg_daily_all", data, ttl_seconds=self.CACHE_TTL_SECONDS)
            return data

    def _agg_ready(self):
        """True only once /admin/aggregates/repair has built the aggregates
        at least once, so switching on early can never show empty charts.
        Any read problem counts as 'not ready' (the old scan then answers)."""
        try:
            meta = self._agg_load_all().get(self.AGG_META) or {}
            return bool(meta.get("repaired_at"))
        except Exception as e:
            print("AGGREGATES NOT READY:", e)
            return False

    def _agg_live_buckets(self, agg):
        for key, d in agg.items():
            if key == self.AGG_UNDATED or self._AGG_DATE_KEY.match(key):
                if isinstance(d, dict) and self._agg_num(d.get("rows")) > 0:
                    yield key, d

    def _agg_alltime_stats(self, agg):
        """Aggregate twin of _financial_alltime_stats(): same keys, same
        rules (dates before 2000 or after today are ignored for the yearly
        totals and the earliest year; everything else counts)."""
        today = datetime.now(PH_TZ).date()
        total_paid = 0.0
        outstanding = 0.0
        unpaid_count = 0
        earliest = None
        paid_by_year = {}
        for key, d in self._agg_live_buckets(agg):
            paid = self._agg_num(d.get("paid")) + self._agg_num(d.get("paid_alt"))
            total_paid += paid
            outstanding += self._agg_num(d.get("outstanding"))
            unpaid_count += int(round(self._agg_num(d.get("unpaid"))))
            if key == self.AGG_UNDATED:
                continue
            try:
                day = datetime.fromisoformat(key).date()
            except Exception:
                continue
            if day.year < 2000 or day > today:
                continue
            paid_by_year[day.year] = paid_by_year.get(day.year, 0.0) + paid
            if earliest is None or day < earliest:
                earliest = day
        return {
            "total_paid": total_paid,
            "outstanding": outstanding,
            "unpaid_count": unpaid_count,
            "earliest": earliest,
            "paid_by_year": paid_by_year,
        }

    def _agg_income_docs(self, agg):
        """Stand-in for the Done_procedure scan, shaped so the unchanged
        income-chart code reads the same totals from it: per day one row
        with the exact YYYY-MM-DD text (counted by the day-by-day views) and
        one row whose text has a time part (counted only by month/year)."""
        rows = []
        for key, d in self._agg_live_buckets(agg):
            if key == self.AGG_UNDATED:
                continue
            rows.append({"date": key, "paid": self._agg_num(d.get("paid"))})
            rows.append({"date": key + "T00:00:00", "paid": self._agg_num(d.get("paid_alt"))})
        return [{"procedures": rows}]

    def _agg_procedure_docs(self, agg):
        """Stand-in scan for the procedure chart: each procedure per day
        becomes `count` rows carrying the day's revenue, so the unchanged
        counting code reproduces the same counts and revenue."""
        out = []
        for key, d in self._agg_live_buckets(agg):
            date_val = "" if key == self.AGG_UNDATED else key
            procs = d.get("procs") or {}
            if not isinstance(procs, dict):
                continue
            for pr in procs.values():
                if not isinstance(pr, dict):
                    continue
                count = int(round(self._agg_num(pr.get("c"))))
                name = str(pr.get("n") or "").strip()
                if count <= 0 or not name:
                    continue
                rows = [{"date": date_val, "procedure": name, "paid": self._agg_num(pr.get("r"))}]
                for _ in range(count - 1):
                    rows.append({"date": date_val, "procedure": name, "paid": 0.0})
                out.append({"procedures": rows})
        return out

    def _agg_unpaid_docs(self):
        """Stand-in for the scan used by the Unpaid table: only documents
        flagged has_unpaid, in the same shape as the cached scan."""
        cached = self.cache.get("agg_unpaid_docs")
        if cached is not None:
            return cached
        with self._agg_lock:
            cached = self.cache.get("agg_unpaid_docs")
            if cached is not None:
                return cached
            gen = self._agg_gen
            docs = []
            try:
                query = (
                    self.db.collection_group("Done_procedure")
                    .where(filter=FieldFilter("has_unpaid", "==", True))
                    .select(["procedures", "uid", "Patient_unq_id"])
                )
                for doc in query.stream():
                    d = doc.to_dict() or {}
                    try:
                        d["_account_uid"] = doc.reference.parent.parent.id
                    except Exception:
                        d["_account_uid"] = ""
                    docs.append(d)
            except Exception as e:
                # Usually the has_unpaid collection-group index has not been
                # created yet. Fall back to the existing cached scan, which
                # gives the same rows (the table still filters row by row).
                print("UNPAID QUERY FAILED, using the full scan instead "
                      "(create the has_unpaid collection-group index):", e)
                docs = [
                    d for d in self._get_done_procedures_cached()
                    if self._agg_has_unpaid(d.get("procedures"))
                ]
            if gen == self._agg_gen:
                self.cache.set("agg_unpaid_docs", docs, ttl_seconds=self.AGG_UNPAID_TTL_SECONDS)
            return docs

    # --- repair / compare -------------------------------------------------
    def _agg_scan_truth(self, fix_flags=False):
        """Fresh scan of every Done_procedure document (bypasses the cache).
        Returns the daily buckets the real data adds up to, plus how the
        has_unpaid flags look. With fix_flags=True it also writes the flag
        on documents where it is missing or wrong."""
        buckets = {}
        docs = 0
        rows = 0
        flags_missing = 0
        flags_wrong = 0
        unpaid_not_flagged = 0
        to_fix = []
        query = self.db.collection_group("Done_procedure").select(["procedures", "has_unpaid"])
        for doc in query.stream():
            d = doc.to_dict() or {}
            procs = d.get("procedures", [])
            if not isinstance(procs, list):
                procs = []
            docs += 1
            for p in procs:
                parts = self._agg_row_parts(p)
                if parts is not None:
                    self._agg_accumulate(buckets, parts, 1)
                    rows += 1
            want = self._agg_has_unpaid(procs)
            have = d.get("has_unpaid")
            if "has_unpaid" not in d:
                flags_missing += 1
            elif have is not want:
                flags_wrong += 1
            if want and have is not True:
                unpaid_not_flagged += 1
            if have is not want:
                to_fix.append((doc.reference, want))
        flags_fixed = 0
        if fix_flags:
            for i in range(0, len(to_fix), 400):
                batch = self.db.batch()
                for ref, want in to_fix[i:i + 400]:
                    batch.update(ref, {"has_unpaid": want})
                batch.commit()
            flags_fixed = len(to_fix)
        return {
            "buckets": buckets, "docs": docs, "rows": rows,
            "flags_missing": flags_missing, "flags_wrong": flags_wrong,
            "unpaid_not_flagged": unpaid_not_flagged, "flags_fixed": flags_fixed,
        }

    def _agg_rebuild(self):
        """Rebuild every daily aggregate from the real Done_procedure
        documents and backfill has_unpaid. Safe to run any time (best when
        nobody is saving); running it again gives the same result."""
        with self._agg_repair_lock:
            truth = self._agg_scan_truth(fix_flags=True)
            coll = self.db.collection(self.AGG_COLLECTION)
            existing = [doc.id for doc in coll.stream()]
            new_docs = {}
            for key, b in truth["buckets"].items():
                if b["rows"] <= 0:
                    continue
                doc = {
                    "rows": int(b["rows"]),
                    "paid": round(b["paid"], 6),
                    "paid_alt": round(b["paid_alt"], 6),
                    "outstanding": round(b["outstanding"], 6),
                    "unpaid": int(b["unpaid"]),
                }
                procs = {
                    pid: {"n": pr["n"], "c": int(pr["c"]), "r": round(pr["r"], 6)}
                    for pid, pr in b["procs"].items() if pr["c"] > 0
                }
                if procs:
                    doc["procs"] = procs
                new_docs[key] = doc
            items = list(new_docs.items())
            for i in range(0, len(items), 400):
                batch = self.db.batch()
                for key, doc in items[i:i + 400]:
                    batch.set(coll.document(key), doc)
                batch.commit()
            stale = [k for k in existing if k not in new_docs and k != self.AGG_META]
            for i in range(0, len(stale), 400):
                batch = self.db.batch()
                for key in stale[i:i + 400]:
                    batch.delete(coll.document(key))
                batch.commit()
            summary = {
                "documents_scanned": truth["docs"],
                "rows_scanned": truth["rows"],
                "days_written": len(new_docs),
                "stale_days_removed": len(stale),
                "flags_fixed": truth["flags_fixed"],
            }
            meta = dict(summary)
            meta["repaired_at"] = datetime.now(UTC).isoformat()
            meta["version"] = 1
            coll.document(self.AGG_META).set(meta)
            self._agg_invalidate_caches()
            return summary

    def admin_aggregates_repair(self):
        """Admin-only: rebuild the daily aggregates + has_unpaid flags from
        the real treatment records. Idempotent."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            summary = self._agg_rebuild()
            summary["success"] = True
            return jsonify(summary)
        except Exception as e:
            print("AGGREGATE REPAIR ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def admin_aggregates_compare(self):
        """Admin-only: read-only check of the stored aggregates against a
        fresh scan of the real records (costs one full scan)."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        try:
            truth = self._agg_scan_truth(fix_flags=False)
            stored = self._agg_load_all(force=True)
            live = {k: d for k, d in self._agg_live_buckets(stored)}
            tb_all = {k: b for k, b in truth["buckets"].items() if b["rows"] > 0}
            mismatches = []

            def num(d, field):
                return self._agg_num((d or {}).get(field))

            for key in sorted(set(tb_all) | set(live)):
                tb = tb_all.get(key)
                sb = live.get(key)
                problems = []
                if int(round(num(sb, "rows"))) != (tb["rows"] if tb else 0):
                    problems.append("rows")
                if int(round(num(sb, "unpaid"))) != (tb["unpaid"] if tb else 0):
                    problems.append("unpaid")
                for field in ("paid", "paid_alt", "outstanding"):
                    if abs(num(sb, field) - (tb[field] if tb else 0.0)) > 0.01:
                        problems.append(field)
                t_procs = (tb or {}).get("procs", {})
                s_procs = (sb or {}).get("procs", {}) if isinstance((sb or {}).get("procs", {}), dict) else {}
                for pid in set(t_procs) | set(s_procs):
                    tp = t_procs.get(pid) or {"c": 0, "r": 0.0}
                    sp = s_procs.get(pid) or {}
                    s_count = int(round(num(sp, "c")))
                    t_count = tp["c"]
                    if s_count <= 0 and t_count <= 0:
                        continue
                    if s_count != t_count or abs(num(sp, "r") - tp["r"]) > 0.01:
                        problems.append("procedure:" + str(tp.get("n") or sp.get("n") or pid))
                if problems:
                    mismatches.append({"day": key, "differs": problems})

            meta = stored.get(self.AGG_META) or {}
            flags = {
                "missing": truth["flags_missing"],
                "wrong": truth["flags_wrong"],
                "unpaid_not_flagged": truth["unpaid_not_flagged"],
            }
            return jsonify({
                "success": True,
                "ready": bool(meta.get("repaired_at")),
                "last_repair": meta.get("repaired_at", ""),
                "in_sync": (not mismatches and flags["missing"] == 0 and flags["wrong"] == 0),
                "documents_scanned": truth["docs"],
                "rows_scanned": truth["rows"],
                "days_compared": len(set(tb_all) | set(live)),
                "mismatch_count": len(mismatches),
                "mismatches": mismatches[:50],
                "flags": flags,
            })
        except Exception as e:
            print("AGGREGATE COMPARE ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def admin_aggregates_switch(self):
        """Admin-only: turn the aggregate-based charts on/off instantly
        without a restart. ?on=1 / ?on=0 / ?on=env (back to the
        USE_AGGREGATES setting). No parameter just reports the state."""
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        arg = request.args.get("on", "").strip().lower()
        if arg in ("1", "true", "on", "yes"):
            self._agg_override = True
        elif arg in ("0", "false", "off", "no"):
            self._agg_override = False
        elif arg in ("env", "reset"):
            self._agg_override = None
        enabled = self._agg_enabled()
        return jsonify({
            "success": True,
            "enabled": enabled,
            "ready": self._agg_ready() if enabled else None,
            "using_aggregates": bool(enabled and self._agg_ready()),
        })

    # ------------------------------------------------------------
    # Aggregate-backed copies of the three scan-based endpoints. Each is
    # the original function text with only the data source swapped (see
    # the marked lines); they run only when the aggregate switch is on.
    # ------------------------------------------------------------
    def _agg_period_unpaid(self, agg, start_date, end_date):
        """Aggregate twin of _financial_period_unpaid(): sums the per-day
        outstanding / unpaid fields of Stats_daily between the two dates."""
        outstanding = 0.0
        count = 0
        for key, d in self._agg_live_buckets(agg):
            if key == self.AGG_UNDATED:
                continue
            try:
                day = datetime.fromisoformat(key).date()
            except Exception:
                continue
            if start_date <= day <= end_date:
                outstanding += self._agg_num(d.get("outstanding"))
                count += int(round(self._agg_num(d.get("unpaid"))))
        return {"period_outstanding": outstanding, "period_unpaid": count}

    def _agg_admin_financial_chart_data(self):
        """
        Returns income-over-time data for the Financial Reports trend chart.

        period=today    -> today only
        period=weekly   -> 7-day window ending today; &week=N steps back N weeks
        period=monthly  -> one calendar month, day by day; &month=YYYY-MM
        period=yearly   -> January to December of one year; &year=YYYY
        period=overall  -> one point per year, earliest year to this year

        Total income, Outstanding Balance and Unpaid Procedures all follow the
        selected period (balances are counted on the date they started).
        Overall covers everything. The Unpaid Procedures table below is
        separate and always lists everything unpaid.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        period = request.args.get("period", "weekly").strip().lower()
        if period not in ("today", "weekly", "monthly", "yearly", "overall"):
            period = "weekly"
        today = datetime.now(PH_TZ).date()

        def int_arg(name, default):
            try:
                return int(request.args.get(name, default))
            except (TypeError, ValueError):
                return default

        try:
            stats = self._agg_alltime_stats(self._agg_load_all())
            done_docs = self._agg_income_docs(self._agg_load_all())
        except Exception as e:
            print("FINANCIAL CHART DATA ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

        earliest = stats["earliest"]
        # Earliest year the pickers/dropdowns offer: at least the last 5 years
        # (this year + 4 before), or further back if there is older data. This
        # keeps the dropdowns usable even when all data is from this year.
        first_year = min(earliest.year if earliest else today.year, today.year - 4)

        def respond(labels, values, total_income, range_label, **extra):
            # Period outstanding / unpaid count; Overall passes nothing, so it
            # falls back to the all-time figures.
            p_out = extra.pop("period_outstanding", stats["outstanding"])
            p_cnt = extra.pop("period_unpaid", stats["unpaid_count"])
            payload = {
                "success": True,
                "period": period,
                "labels": labels,
                "data": values,
                "total_income": round(total_income, 2),
                # Follow the selected period, counted by the date the balance
                # started (the procedure / plan date). Overall = everything.
                # The all-time figures stay available under the all_* keys.
                "total_outstanding": round(p_out, 2),
                "unpaid_procedures": p_cnt,
                "all_outstanding": round(stats["outstanding"], 2),
                "all_unpaid_procedures": stats["unpaid_count"],
                "range_label": range_label,
                "as_of_label": f"{today:%B} {today.day}, {today.year}",
                "chart_type": "line",
                "can_prev": False,
                "can_next": False,
                "min_year": first_year,
                "max_year": today.year,
                "max_month": today.month,  # last selectable month in max_year
            }
            payload.update(extra)
            return jsonify(payload)

        # --- Yearly: January to December of the chosen year ---
        if period == "yearly":
            min_year = first_year
            year = max(min_year, min(int_arg("year", today.year), today.year))

            income_by_month = {m: 0.0 for m in range(1, 13)}
            total_income = 0.0
            try:
                for data in done_docs:
                    for p in data.get("procedures", []):
                        if not isinstance(p, dict):
                            continue
                        date_str = str(p.get("date", "")).strip()
                        if not date_str:
                            continue
                        try:
                            proc_date = datetime.fromisoformat(date_str).date()
                        except Exception:
                            continue
                        if proc_date.year == year:
                            paid = self.safe_float(p.get("paid", 0))
                            income_by_month[proc_date.month] += paid
                            total_income += paid
            except Exception as e:
                print("FINANCIAL CHART DATA ERROR:", e)
                return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

            labels = [datetime(2000, m, 1).strftime("%b") for m in range(1, 13)]
            # Months that haven't happened yet are left empty (null) so the
            # line stops at the current month instead of dropping to zero.
            values = [
                None if (year == today.year and m > today.month) else round(income_by_month[m], 2)
                for m in range(1, 13)
            ]
            return respond(
                labels, values, total_income, str(year),
                year=year,
                can_prev=year > min_year,
                can_next=year < today.year,
                **self._agg_period_unpaid(
                    self._agg_load_all(),
                    today.replace(year=year, month=1, day=1),
                    today.replace(year=year, month=12, day=31),
                ),
            )

        # --- Overall: one point per year ---
        if period == "overall":
            overall_first_year = earliest.year if earliest else today.year
            years = list(range(overall_first_year, today.year + 1))
            labels = [str(y) for y in years]
            values = [round(stats["paid_by_year"].get(y, 0.0), 2) for y in years]
            range_label = str(years[0]) if len(years) == 1 else f"{years[0]} to {years[-1]}"
            return respond(
                labels, values, stats["total_paid"], range_label,
                chart_type="bar",
            )

        # --- Today / Weekly / Monthly: day-by-day ---
        extra = {}
        if period == "today":
            start_date = today
            num_days = 1
            range_label = f"{today:%B} {today.day}, {today.year}"
        elif period == "monthly":
            raw_month = request.args.get("month", "").strip()
            try:
                y, m = int(raw_month[:4]), int(raw_month[5:7])
                datetime(y, m, 1)  # rejects month 0 / 13
            except (TypeError, ValueError):
                y, m = today.year, today.month
            cur = (today.year, today.month)
            lowest = (first_year, 1)
            y, m = max(lowest, min((y, m), cur))

            start_date = today.replace(year=y, month=m, day=1)
            next_first = (
                today.replace(year=y + 1, month=1, day=1) if m == 12
                else today.replace(year=y, month=m + 1, day=1)
            )
            # The current month stops at today so the line doesn't fall to
            # zero for days that haven't happened yet.
            last_day = min(next_first - timedelta(days=1), today)
            num_days = (last_day - start_date).days + 1
            range_label = f"{start_date:%B} {y}"
            extra = {
                "month": f"{y}-{m:02d}",
                "can_prev": (y, m) > lowest,
                "can_next": (y, m) < cur,
            }
        else:
            period = "weekly"
            max_week = (today - today.replace(year=first_year, month=1, day=1)).days // 7
            week = min(max(0, int_arg("week", 0)), max_week)
            # Week 0 = most recent completed week (ending yesterday), not current week
            end_date = today - timedelta(days=1 + 7 * week)
            start_date = end_date - timedelta(days=6)
            num_days = 7
            if start_date.year == end_date.year:
                range_label = f"{start_date:%b} {start_date.day} to {end_date:%b} {end_date.day}, {end_date.year}"
            else:
                range_label = (
                    f"{start_date:%b} {start_date.day}, {start_date.year} to "
                    f"{end_date:%b} {end_date.day}, {end_date.year}"
                )
            extra = {
                "week": week,
                "can_prev": week < max_week,
                "can_next": week > 0,
            }

        date_keys = [
            (start_date + timedelta(days=i)).isoformat()
            for i in range(num_days)
        ]
        income_by_date = {d: 0.0 for d in date_keys}
        total_income = 0.0

        try:
            for data in done_docs:
                for p in data.get("procedures", []):
                    if not isinstance(p, dict):
                        continue
                    date_str = str(p.get("date", "")).strip()
                    if date_str in income_by_date:
                        paid = self.safe_float(p.get("paid", 0))
                        income_by_date[date_str] += paid
                        total_income += paid
        except Exception as e:
            print("FINANCIAL CHART DATA ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

        if period == "today":
            labels = ["Today"]
        else:
            labels = [
                datetime.fromisoformat(d).strftime("%b %d")
                for d in date_keys
            ]
        values = [round(income_by_date[d], 2) for d in date_keys]

        return respond(labels, values, total_income, range_label, **extra)

    def _agg_admin_unpaid_procedures(self):
        """
        Every procedure that still has an unpaid balance, with the patient's
        name, for the "Unpaid Procedures" table on Financial Reports.

        Costs no extra Firestore reads in the normal case: it reuses the
        cached Done_procedure scan the financial cards already use and the
        cached Patients list for names. The accounts cache is only touched
        when a name can't be found in the Patients list.

        "Unpaid" means balance > 0, the same rule the Unpaid Procedures card
        and the Outstanding Balance card use, so the totals agree.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        try:
            # --- name sources, best first -------------------------------------
            # 1. Customer_Account firstname/lastname: the same editable name
            #    My Patients and the Treatment Information window show. Walk-in
            #    accounts are NOT in the User Management cache, so accounts
            #    missing from it are read directly (a few reads, remembered).
            # 2. Patients collection (by account link, then by patient id).
            name_by_patient_id = {}
            name_by_account = {}
            for patient_id, pdata in self._get_patients_cached():
                parts = [
                    str(pdata.get("first_name", "")).strip(),
                    str(pdata.get("middle_name", "")).strip(),
                    str(pdata.get("last_name", "")).strip(),
                ]
                full = " ".join(part for part in parts if part)
                if not full:
                    continue
                name_by_patient_id[patient_id] = full
                linked_uid = pdata.get("account_uid") or ""
                if linked_uid and linked_uid not in name_by_account:
                    name_by_account[linked_uid] = full

            managed = None  # uid -> account data, built on first use
            direct_names = self.cache.get("unpaid_account_names")
            if direct_names is None:
                direct_names = {}
            direct_changed = False

            def account_name(account_uid):
                nonlocal managed, direct_changed
                if not account_uid:
                    return ""
                if managed is None:
                    managed = {uid: acc for uid, acc in self._get_manageable_accounts_cached()}
                acc = managed.get(account_uid)
                if acc is None:
                    if account_uid in direct_names:
                        return direct_names[account_uid]
                    try:
                        snap = (
                            self.db.collection(self.Customer_Account)
                            .document(account_uid)
                            .get()
                        )
                        acc = snap.to_dict() if snap.exists else {}
                    except Exception as e:
                        print("UNPAID NAME LOOKUP FAILED:", account_uid, e)
                        return ""
                    nm = (
                        f"{acc.get('firstname') or ''} {acc.get('lastname') or ''}".strip()
                        or str(acc.get("name") or "").strip()
                    )
                    direct_names[account_uid] = nm
                    direct_changed = True
                    return nm
                return (
                    f"{acc.get('firstname') or ''} {acc.get('lastname') or ''}".strip()
                    or str(acc.get("name") or "").strip()
                )

            rows = []
            total_balance = 0.0

            for data in self._agg_unpaid_docs():
                procs = data.get("procedures", [])
                if not isinstance(procs, list):
                    continue

                # Two places can say which account this record belongs to: the
                # uid saved inside the record, and the record's real location
                # in the database. They can disagree (e.g. records copied by a
                # patient merge keep the old uid), so try both.
                field_uid = str(data.get("uid") or "").strip()
                path_uid = str(data.get("_account_uid") or "").strip()
                uid_candidates = []
                for cand in (path_uid, field_uid):
                    if cand and cand not in uid_candidates:
                        uid_candidates.append(cand)
                account_uid = path_uid or field_uid
                patient_unq_id = str(data.get("Patient_unq_id") or "").strip()

                resolved_name = None  # same patient for every row of this record

                for p in procs:
                    if not isinstance(p, dict):
                        continue

                    balance = self.safe_float(p.get("balance", 0))
                    if balance <= 0:
                        continue
                    _is_braces = "braces" in str(p.get("procedure", "")).strip().lower()
                    _scope = (request.args.get("scope") or "").strip().lower()
                    if _scope == "braces":
                        if not _is_braces:
                            continue
                    else:
                        # Orthodontic braces are tracked in their own section.
                        if _is_braces:
                            continue

                    if resolved_name is None:
                        resolved_name = ""
                        for cand in uid_candidates:
                            resolved_name = account_name(cand) or name_by_account.get(cand) or ""
                            if resolved_name:
                                break
                        if not resolved_name:
                            resolved_name = name_by_patient_id.get(patient_unq_id) or ""
                        if not resolved_name:
                            print(
                                "UNPAID LIST: no name found. uid in record:", repr(field_uid),
                                "| record stored under account:", repr(path_uid),
                                "| Patient_unq_id:", repr(patient_unq_id),
                            )

                    rows.append({
                        "patient_name": resolved_name or "Unknown patient",
                        "uid": account_uid,
                        "patient_id": (self._get_account_to_patient_map().get(account_uid) or patient_unq_id),
                        "procedure": str(p.get("procedure", "") or ""),
                        "tooth": str(p.get("tooth", "") or ""),
                        "date": str(p.get("date", "") or "").strip(),
                        "dentist": str(p.get("dentist", "") or ""),
                        "value": round(self.safe_float(p.get("value", 0)), 2),
                        "paid": round(self.safe_float(p.get("paid", 0)), 2),
                        "balance": round(balance, 2),
                    })
                    total_balance += balance

            if direct_changed:
                self.cache.set("unpaid_account_names", direct_names, ttl_seconds=self.CACHE_TTL_SECONDS)

            rows.sort(key=lambda r: r["balance"], reverse=True)

            return jsonify({
                "success": True,
                "rows": rows,
                "total_balance": round(total_balance, 2),
            })

        except Exception as e:
            print("UNPAID PROCEDURES ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

    def _agg_admin_procedure_chart_data(self):
        """
        Returns per-procedure breakdown. Now supports period filtering.
        """
        if not session.get('admin_logged_in'):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
            
        period = request.args.get("period", "overall").strip().lower()
        if period not in ("today", "weekly", "monthly", "yearly", "overall"):
            period = "overall"
        today = datetime.now(UTC).date()

        def int_arg(name, default):
            try:
                return int(request.args.get(name, default))
            except (TypeError, ValueError):
                return default

        week = int_arg("week", 0)
        month = request.args.get("month", "").strip()
        year = int_arg("year", today.year)

        # Determine the date window for the selected period.
        start_date = None
        end_date = None
        month_num = today.month
        if period == "today":
            start_date = today
            end_date = today
        elif period == "weekly":
            # week=0 is the most recent completed week (ending yesterday); week=N steps back.
            end_date = today - timedelta(days=1 + 7 * week)
            start_date = end_date - timedelta(days=6)
        elif period == "monthly":
            if month:
                try:
                    y, m = int(month[:4]), int(month[5:7])
                    year = max(1, min(y, today.year))
                    month_num = max(1, min(m, 12))
                    if year == today.year and month_num > today.month:
                        month_num = today.month
                except (ValueError, IndexError):
                    year = today.year
                    month_num = today.month
            else:
                year = today.year
                month_num = today.month
            start_date = datetime(year, month_num, 1).date()
            if month_num == 12:
                end_date = datetime(year + 1, 1, 1).date() - timedelta(days=1)
            else:
                end_date = datetime(year, month_num + 1, 1).date() - timedelta(days=1)
        elif period == "yearly":
            year = max(1, min(year, today.year))
            start_date = datetime(year, 1, 1).date()
            end_date = datetime(year, 12, 31).date()

        counts = {}
        revenue = {}
        display_names = {}
        
        try:
            done_docs = self._agg_procedure_docs(self._agg_load_all())
            for data in done_docs:
                for p in data.get("procedures", []):
                    # Filter by date if a period is selected (not overall)
                    if start_date is not None:
                        date_str = str(p.get("date", "")).strip()
                        if not date_str:
                            continue
                        try:
                            proc_date = datetime.fromisoformat(date_str).date()
                            if proc_date < start_date or proc_date > end_date:
                                continue
                        except ValueError:
                            continue # Skip invalid dates
                    
                    name = str(p.get("procedure", "")).strip()
                    if not name:
                        continue
                    key = name.lower()
                    display_names.setdefault(key, name)
                    counts[key] = counts.get(key, 0) + 1
                    revenue[key] = revenue.get(key, 0) + self.safe_float(p.get("paid", 0))
        except Exception as e:
            print("PROCEDURE CHART DATA ERROR:", e)
            return jsonify({"success": False, "message": "Something went wrong. Please try again."}), 500

        # Earliest year with data, for the year/month pickers.
        earliest_year = today.year - 4
        try:
            for data in done_docs:
                for p in data.get("procedures", []):
                    date_str = str(p.get("date", "")).strip()
                    if not date_str:
                        continue
                    try:
                        d = datetime.fromisoformat(date_str).date()
                        if d.year < earliest_year:
                            earliest_year = d.year
                    except ValueError:
                        continue
        except Exception:
            pass
        min_year = max(earliest_year, today.year - 4)
        max_year = today.year
        max_month = today.month

        # Range label + stepper flags for the procedure chart picker.
        if period == "today":
            range_label = f"{today:%B} {today.day}, {today.year}"
            can_prev = False
            can_next = False
        elif period == "weekly":
            range_label = (
                f"{start_date:%b} {start_date.day} – {end_date:%b} {end_date.day}, {end_date.year}"
            )
            can_prev = True
            can_next = week > 0
        elif period == "monthly":
            range_label = f"{datetime(year, month_num, 1):%B} {year}"
            can_prev = year > min_year or (year == min_year and month_num > 1)
            can_next = year < today.year or (year == today.year and month_num < today.month)
        elif period == "yearly":
            range_label = str(year)
            can_prev = year > min_year
            can_next = year < today.year
        else:
            range_label = "All time"
            can_prev = False
            can_next = False

        def top_n(metric_dict, limit=10):
            sorted_keys = sorted(metric_dict.keys(), key=lambda k: metric_dict[k], reverse=True)
            top_keys = sorted_keys[:limit]
            other_keys = sorted_keys[limit:]
            labels = [display_names[k] for k in top_keys]
            values = [round(metric_dict[k], 2) for k in top_keys]
            if other_keys:
                other_total = round(sum(metric_dict[k] for k in other_keys), 2)
                if other_total > 0:
                    labels.append("Other")
                    values.append(other_total)
            return labels, values

        count_labels, count_values = top_n(counts)
        revenue_labels, revenue_values = top_n(revenue)
        
        return jsonify({
            "success": True,
            "counts": {"labels": count_labels, "data": count_values},
            "revenue": {"labels": revenue_labels, "data": revenue_values},
            "period": period,
            "week": week,
            "month": f"{year}-{month_num:02d}" if period == "monthly" else "",
            "year": year if period == "yearly" else None,
            "range_label": range_label,
            "can_prev": can_prev,
            "can_next": can_next,
            "min_year": min_year,
            "max_year": max_year,
            "max_month": max_month,
        })
    def health_check(self):
        return jsonify(status="healthy"), 200
    
    
    def _register_routes(self):
        """Polymorphism: Register all routes"""
        # PayMongo online payment was discontinued: payments are now confirmed
        # by the clinic (Record Payment). The old handlers stay in this file,
        # unreachable, until the clinic has confirmed nothing is still in
        # flight; then they can be deleted. See online_payment_disabled().
        self.app.route("/health")(self.health_check)
        self.app.route("/payment-success", endpoint="paymongo_off_success")(self.online_payment_disabled)
        self.app.route("/update-profile", methods=["POST"])(self.update_profile)
        self.app.route("/update-profile-details", methods=["POST"])(self.update_profile_details)
        self.app.route("/upload_profile_pic", methods=["POST"])(self.upload_profile_pic)
        self.app.route("/remove_profile_pic", methods=["POST"])(self.remove_profile_pic)
        self.app.route("/payment-cancel", endpoint="paymongo_off_cancel")(self.online_payment_disabled)
        self.app.route("/webhook/paymongo", methods=["POST"], endpoint="paymongo_off_webhook")(self.paymongo_webhook_disabled)
        self.app.route("/create_gcash_payment", methods=["POST"], endpoint="paymongo_off_create")(self.online_payment_disabled)
        self.app.route("/", methods=["GET"])(self.index)
        self.app.route("/google_index", methods=["GET"])(self.google_index)
        self.app.route("/login", methods=["POST"])(self.login_manual)
        self.app.route("/google-auth", methods=["POST"])(self.login_g_auth)
        self.app.route("/sign-up", methods=["POST"])(self.sign_up)
        self.app.route("/logout")(self.logout)
        self.app.route("/logoutadmin")(self.logoutadmin)
        self.app.route("/admin/keepalive", methods=["POST"])(self.admin_keepalive)
        self.app.route("/patient_forms")(self.p_forms)
        self.app.route("/about")(self.about_customer)
        self.app.route("/google_booked_customer", methods=["POST"])(self.google_bookedCustomer)
        self.app.route("/booked_customer", methods=["POST"])(self.bookedCustomer)
        self.app.route("/approve", methods=["POST"])(self.approve)
        self.app.route("/patient-profile")(self.p_profile)
        self.app.route("/admin_dashboard")(self.adminDashboard)
        self.app.route("/admin/dashboard_stats")(self.admin_dashboard_stats)
        self.app.route("/admin/clinic_overview")(self.admin_clinic_overview)
        register_inventory(self.app, self.db, self._is_admin, self._activity_write)
        register_certificates(self.app, self.db, self._is_admin, self._activity_write,
                              self._certificate_patient_info)
        self.app.route("/admin/overview_counts")(self.admin_overview_counts)
        self.app.route("/admin/my_patients_page")(self.admin_my_patients_page)
        self.app.route("/admin/appointments_page")(self.admin_appointments_page)
        self.app.route("/admin/approved_page")(self.admin_approved_page)
        self.app.route("/admin/assign_dentist", methods=["POST"])(self.admin_assign_dentist)
        self.app.route("/admin/delete_accepted", methods=["POST"])(self.admin_delete_accepted)
        self.app.route("/admin/patient_avatar", methods=["POST"])(self.admin_patient_avatar)
        self.app.route("/admin/manageable_accounts_page")(self.admin_manageable_accounts_page)
        self.app.route("/admin/user_management_page")(self.admin_user_management_page)
        self.app.route("/api/heartbeat", methods=["POST"])(self.heartbeat)
        self.app.route("/api/offline", methods=["POST"])(self.go_offline)
        self.app.route("/admin/presence")(self.admin_presence)
        self.app.route("/get_patient/<uid>")(self.get_patient)
        self.app.route("/admin_login", methods=["GET", "POST"])(self.adminLogin)
        self.app.route("/services/<service_id>")(self.service_detail)
        self.app.route("/location")(self.dental_location)
        self.app.route("/prac")(self.prac)
        self.app.route("/medical_records")(self.medical_records)
        self.app.route("/save_dental_record", methods=["POST"])(self.save_dental_record)
        self.app.route("/get_treatment_info/<patient_id>")(self.get_treatment_info)
        self.app.route("/get_approve/<uid>")(self.get_approve)
        self.app.route("/get_my_bookings/<uid>")(self.get_my_bookings)
        self.app.route("/patient/decline_appointment", methods=["POST"])(self.patient_decline_appointment)
        self.app.route("/admin/create_appointment", methods=["POST"])(self.admin_create_appointment)
        self.app.route("/get_blocked_slots")(self.get_blocked_slots)
        self.app.route("/slot_availability")(self.slot_availability)
        self.app.route("/admin/booked_counts")(self.admin_booked_counts)
        self.app.route("/admin/block_slot", methods=["POST"])(self.admin_block_slot)
        self.app.route("/admin/unblock_slot", methods=["POST"])(self.admin_unblock_slot)
        self.app.route("/admin/block_range", methods=["POST"])(self.admin_block_range)
        self.app.route("/admin/unblock_range", methods=["POST"])(self.admin_unblock_range)
        self.app.route("/admin/mark_past_closed", methods=["POST"])(self.admin_mark_past_closed)
        self.app.route("/admin/closure_summary")(self.admin_closure_summary)
        self.app.route("/admin/activity_log")(self.admin_activity_log)
        self.app.route("/get_clinic_notices")(self.get_clinic_notices)
        self.app.route("/archive_clinic_notice", methods=["POST"])(self.archive_clinic_notice)
        self.app.route("/unarchive_clinic_notice", methods=["POST"])(self.unarchive_clinic_notice)
        self.app.route("/get_schedule_notifications")(self.get_schedule_notifications)
        self.app.route("/mark_schedule_notifications_read", methods=["POST"])(self.mark_schedule_notifications_read)
        self.app.route("/archive_schedule_notification", methods=["POST"])(self.archive_schedule_notification)
        self.app.route("/unarchive_schedule_notification", methods=["POST"])(self.unarchive_schedule_notification)
        self.app.route("/delete_schedule_notification", methods=["POST"])(self.delete_schedule_notification)
        self.app.route("/admin/day_schedule")(self.admin_day_schedule)
        self.app.route("/admin/reschedule_appointment", methods=["POST"])(self.admin_reschedule_appointment)
        self.app.route("/search_patients", methods=["POST"])(self.search_patients)
        self.app.route("/admin/update_patient", methods=["POST"])(self.update_patient)
        self.app.route("/admin/patient_details/<patient_id>")(self.admin_patient_details)
        self.app.route("/admin/delete_patient", methods=["POST"])(self.delete_patient)
        self.app.route("/admin/delete_account", methods=["POST"])(self.delete_account)
        self.app.route("/admin/toggle_user_block", methods=["POST"])(self.toggle_user_block)
        self.app.route("/admin/update_treatment_record", methods=["POST"])(self.update_treatment_record)
        self.app.route("/admin/open_plans/<patient_id>")(self.open_plans)
        self.app.route("/admin/treatment_plan/<uid>")(self.get_treatment_plan)
        self.app.route("/admin/save_treatment_plan", methods=["POST"])(self.save_treatment_plan)
        self.app.route("/admin/billing_cleanup")(self.billing_cleanup_page)
        self.app.route("/admin/billing_cleanup/preview")(self.billing_cleanup_preview)
        self.app.route("/admin/billing_cleanup/apply", methods=["POST"])(self.billing_cleanup_apply)
        self.app.route("/admin/payment_settings", methods=["GET"])(self.get_payment_settings)
        self.app.route("/admin/payment_settings", methods=["POST"])(self.save_payment_settings)
        self.app.route("/payment-info")(self.get_payment_info)
        self.app.route("/admin/record_payment", methods=["POST"])(self.record_plan_payment)
        self.app.route("/admin/mark_plan_paid", methods=["POST"])(self.mark_plan_paid)
        self.app.route("/admin/delete_treatment_record", methods=["POST"])(self.delete_treatment_record)
        self.app.route("/admin/check_duplicate_patient", methods=["POST"])(self.check_duplicate_patient)
        self.app.route("/link_patient_account", methods=["POST"])(self.link_patient_account)
        self.app.route("/previous_booking_info")(self.previous_booking_info)
        self.app.route("/get_patient_profile_data")(self.get_patient_profile_data)
        self.app.route("/get_my_treatment_record")(self.get_my_treatment_record)
        self.app.route("/get_my_treatment_plan")(self.get_my_treatment_plan)
        self.app.route("/admin/merge_patients", methods=["POST"])(self.admin_merge_patients)
        self.app.route("/admin/financial_chart_data")(self.admin_financial_chart_data)
        self.app.route("/admin/unpaid_procedures")(self.admin_unpaid_procedures)
        self.app.route("/privacy-policy")(self.privacy_policy)
        self.app.route("/terms-of-service")(self.terms_of_service)
        self.app.route("/admin/procedure_chart_data")(self.admin_procedure_chart_data)
        self.app.route("/admin/aggregates/repair")(self.admin_aggregates_repair)
        self.app.route("/admin/aggregates/compare")(self.admin_aggregates_compare)
        self.app.route("/admin/aggregates/switch")(self.admin_aggregates_switch)
        self.app.route("/cron/send-reminders", methods=["GET"])(self.cron_send_reminders)
        self.app.route("/cron/auto-confirm-proposals", methods=["GET"])(self.cron_auto_confirm_proposals)
        self.app.route("/braces_open_times")(self.braces_open_times)
        self.app.route("/braces_proposal/accept", methods=["POST"])(self.braces_proposal_accept)
        self.app.route("/braces_proposal/reschedule", methods=["POST"])(self.braces_proposal_reschedule)
        self.app.route("/braces_proposal/reject", methods=["POST"])(self.braces_proposal_reject)
        self.app.route("/admin/braces_proposals")(self.admin_braces_proposals)
        self.app.route("/admin/braces_proposals/seen", methods=["POST"])(self.admin_braces_proposals_seen)
        self._register_message_routes()
        self._register_backup_routes()
        self._register_patient_docx_routes()
        self._register_reminder_routes()
        self._register_settings_routes()
        self._register_services_routes()
        self._register_dentist_routes()
        self._register_clinic_info_routes()
        self._register_about_info_routes()
        self._register_location_info_routes()
        self._register_change_login_routes()



app_instance = DentalClinicApp()
app = app_instance.app

if __name__ == "__main__":
    print("🦷 Capizonda Dental Clinic Server Starting...")
    app.run(debug=False, port=5000, use_reloader=False)