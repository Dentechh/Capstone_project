"""Location page content, editable from Admin > Clinic Management.

Stored in Firestore at Settings/location_info. The public /location page reads
it through the `location_info` template variable (injected by a context
processor registered in _register_location_info_routes). Anything never saved
falls back to DEFAULTS, so the page looks exactly as before until staff edit it.
"""
import time

from flask import jsonify, request, session

LOCATION_DEFAULTS = {
    "intro": "Visit us at our Iloilo City branch for professional dental care.",
    "map_embed": (
        "https://www.google.com/maps/embed?pb=!1m18!1m12!1m3!1d1386.1258752551635"
        "!2d122.547809540144!3d10.691528390163079!2m3!1f0!2f0!3f0!3m2!1i1920!2i1080"
        "!4f13.1!3m3!1m2!1s0x33aee5004495b601%3A0xc688e2331fc39ebb!2sCapizonda%20Dental%20Clinic"
        "!5e0!3m2!1sen!2sph!4v1774356375938!5m2!1sen!2sph"
    ),
    "directions_query": "Capizonda Dental Clinic",
    "weekday_hours": "8:00 AM - 5:00 PM",
    "sunday_hours": "No walk-in, early appointments only",
    "parking": (
        "Two designated parking spots are available for patients, with street "
        "parking also nearby. Please allow extra time during peak hours."
    ),
    "transport": [
        "Jeepneys along Lopez Jaena St. and nearby routes in Molo, Iloilo City.",
        "Near Baluarte Elementary School and Molo Church \u2014 crossing through San Juan "
        "to Villa (Villa-Oton Blvd.), easy to spot from main roads.",
    ],
    "landmarks": [
        "Baluarte Elementary School",
        "Molo Church (St. Anne Parish)",
        "Crossing through San Juan to Villa (Villa-Oton Blvd.)",
    ],
}

# field -> (max length, required)
_TEXT_FIELDS = {
    "intro": (200, True),
    "weekday_hours": (60, True),
    "sunday_hours": (80, True),
    "parking": (400, True),
    "directions_query": (120, False),
    "map_embed": (1500, False),
}
_LIST_FIELDS = {"transport": (6, 240), "landmarks": (8, 120)}   # field -> (max lines, max line length)
_MAP_PREFIX = "https://www.google.com/maps/embed"


def _clean(text):
    return " ".join(str(text or "").split())


def _clean_lines(raw, max_lines, max_len):
    if isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        parts = str(raw or "").splitlines()
    out = []
    for p in parts:
        p = _clean(p)
        if p:
            out.append(p[:max_len])
    return out[:max_lines]


class LocationInfoMixin:
    _location_cache = {"data": None, "at": 0.0}
    _LOCATION_TTL = 60  # seconds

    def get_location_info(self):
        """Saved values merged over the defaults. Never raises."""
        cache = LocationInfoMixin._location_cache
        if cache["data"] is not None and time.time() - cache["at"] < self._LOCATION_TTL:
            return dict(cache["data"])
        merged = {k: (list(v) if isinstance(v, list) else v) for k, v in LOCATION_DEFAULTS.items()}
        try:
            snap = self.db.collection("Settings").document("location_info").get()
            saved = (snap.to_dict() or {}) if snap.exists else {}
            for key in _TEXT_FIELDS:
                if key in saved and isinstance(saved[key], str):
                    merged[key] = saved[key]
            for key, (mx, ml) in _LIST_FIELDS.items():
                if key in saved and isinstance(saved[key], list):
                    merged[key] = _clean_lines(saved[key], mx, ml)
        except Exception as e:
            print("LOCATION INFO READ ERROR:", e)
            return merged            # don't cache a failed read
        # blank optional fields fall back to the built-in value
        for key in ("map_embed", "directions_query"):
            if not merged.get(key):
                merged[key] = LOCATION_DEFAULTS[key]
        cache["data"], cache["at"] = dict(merged), time.time()
        return merged

    def admin_location_get(self):
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403
        LocationInfoMixin._location_cache["data"] = None     # always show what is really saved
        return jsonify({"success": True, "location": self.get_location_info()})

    def admin_location_save(self):
        if not session.get("admin_logged_in"):
            return jsonify({"success": False, "message": "Unauthorized"}), 403

        data = {}
        labels = {
            "intro": "the introduction", "weekday_hours": "the Monday - Saturday hours",
            "sunday_hours": "the Sunday hours", "parking": "the parking information",
        }
        for key, (max_len, required) in _TEXT_FIELDS.items():
            value = request.form.get(key, "")
            value = value.strip() if key == "map_embed" else _clean(value)
            if len(value) > max_len:
                return jsonify({"success": False, "message": "That text is too long (max %d characters)." % max_len}), 400
            if required and not value:
                return jsonify({"success": False, "message": "Please fill in %s." % labels[key]}), 400
            data[key] = value

        if data["map_embed"] and not data["map_embed"].startswith(_MAP_PREFIX):
            return jsonify({"success": False, "message": (
                "The map link must be a Google Maps embed link. On Google Maps choose "
                "Share > Embed a map, then copy only the address inside src=\"...\".")}), 400

        for key, (mx, ml) in _LIST_FIELDS.items():
            data[key] = _clean_lines(request.form.get(key, ""), mx, ml)

        try:
            self.db.collection("Settings").document("location_info").set(data)
        except Exception as e:
            print("LOCATION INFO SAVE ERROR:", e)
            return jsonify({"success": False, "message": "Could not save it. Please try again."}), 500

        LocationInfoMixin._location_cache["data"] = None
        return jsonify({"success": True, "location": self.get_location_info()})

    def _register_location_info_routes(self):
        self.app.route("/admin/settings/location")(self.admin_location_get)
        self.app.route("/admin/settings/location/save", methods=["POST"])(self.admin_location_save)

        @self.app.context_processor
        def inject_location_info():
            return {"location_info": self.get_location_info()}