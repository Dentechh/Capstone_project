"""Inventory: supplies with stock in / out history."""
import threading
import uuid
from datetime import datetime, timedelta, timezone

from flask import jsonify, request, session
from google.cloud import firestore

from cache_store import SimpleCache

COLLECTION = "Inventory"
PH = timezone(timedelta(hours=8))
CACHE_SECONDS = 600


def _number(value):
    n = float(value or 0)
    if not 0 <= n <= 1_000_000:  # also rejects "nan"
        raise ValueError
    return int(n) if n.is_integer() else round(n, 2)


def register_inventory(app, db, is_admin, write_log):
    cache = SimpleCache()
    lock = threading.Lock()

    def refresh():
        # waits for a list that is being loaded, so old data is not kept
        with lock:
            cache.invalidate("items")

    def who():
        return str(session.get("admin_name") or session.get("admin_email") or "Staff")[:80]

    def log(action, detail):
        now = datetime.now(timezone.utc)
        try:
            write_log({
                "id": uuid.uuid4().hex[:12], "ts": now.isoformat(),
                "day": now.astimezone(PH).strftime("%Y-%m-%d"),
                "category": "inventory", "action": action, "detail": detail, "target": "",
                "actor_name": who(), "actor_email": session.get("admin_email", ""),
                "actor_uid": session.get("admin_uid", ""),
                "actor_role": session.get("admin_role") or "admin",
            })
        except Exception as e:
            print("Inventory log skipped:", e)

    def denied():
        return jsonify({"success": False, "message": "Unauthorized"}), 403

    def list_items():
        if not is_admin():
            return denied()
        with lock:
            items = cache.get("items")
            if items is None:
                items = [dict(d.to_dict(), id=d.id) for d in db.collection(COLLECTION).stream()]
                items.sort(key=lambda i: str(i.get("name", "")).lower())
                cache.set("items", items, ttl_seconds=CACHE_SECONDS)
        return jsonify({"success": True, "items": items})

    def save_item():
        if not is_admin():
            return denied()
        form = request.form
        try:
            item = {
                "name": form.get("name", "").strip()[:80],
                "category": form.get("category", "").strip()[:40],
                "unit": form.get("unit", "").strip()[:20],
                "quantity": _number(form.get("quantity")),
                "minimum": _number(form.get("minimum")),
            }
            item["expiry"] = form.get("expiry", "")
            if item["expiry"]:
                datetime.strptime(item["expiry"], "%Y-%m-%d")
        except ValueError:
            return jsonify({"success": False, "message": "Check the quantity and expiry date."}), 400
        if not item["name"]:
            return jsonify({"success": False, "message": "Item name is required."}), 400
        item_id = form.get("id", "")
        ref = db.collection(COLLECTION).document(item_id or None)
        if item_id and not ref.get().exists:
            return jsonify({"success": False, "message": "Item no longer exists."}), 404
        if item_id:
            del item["quantity"]  # changes only through stock in / out
        ref.set(item, merge=True)
        refresh()
        log("Edited supply" if item_id else "Added supply", item["name"])
        return jsonify({"success": True})

    def delete_item():
        if not is_admin():
            return denied()
        item_id = request.form.get("id", "")
        if not item_id:
            return jsonify({"success": False, "message": "Missing item."}), 400
        ref = db.collection(COLLECTION).document(item_id)
        name = (ref.get().to_dict() or {}).get("name", "")
        ref.delete()
        refresh()
        log("Deleted supply", name)
        return jsonify({"success": True})

    def move_stock():
        if not is_admin():
            return denied()
        form = request.form
        direction = form.get("direction")
        try:
            amount = _number(form.get("amount"))
        except ValueError:
            amount = 0
        if amount <= 0 or direction not in ("in", "out") or not form.get("id"):
            return jsonify({"success": False, "message": "Enter an amount above zero."}), 400
        ref = db.collection(COLLECTION).document(form["id"])

        @firestore.transactional
        def apply(transaction):
            # transaction: two people can update stock at the same time
            item = ref.get(transaction=transaction).to_dict()
            if item is None:
                raise ValueError("Item no longer exists.")
            total = round(item.get("quantity", 0) + (amount if direction == "in" else -amount), 2)
            if total < 0:
                raise ValueError("Not enough stock.")
            entry = {"at": datetime.now(PH).strftime("%Y-%m-%d %H:%M"), "by": who(),
                     "type": direction, "amount": amount, "balance": total,
                     "note": form.get("note", "").strip()[:120]}
            transaction.update(ref, {"quantity": total,
                                     "history": (item.get("history", []) + [entry])[-50:]})
            return item

        try:
            item = apply(db.transaction())
        except ValueError as e:
            return jsonify({"success": False, "message": str(e)}), 400
        refresh()
        log("Stock " + direction, f'{item.get("name", "")}: {amount} {item.get("unit", "")}')
        return jsonify({"success": True})

    app.add_url_rule("/admin/inventory/move", "inventory_move", move_stock, methods=["POST"])
    app.add_url_rule("/admin/inventory", "inventory_list", list_items)
    app.add_url_rule("/admin/inventory/save", "inventory_save", save_item, methods=["POST"])
    app.add_url_rule("/admin/inventory/delete", "inventory_delete", delete_item, methods=["POST"])