#!/usr/bin/env python3
"""
The $5 thank-you coupon — build-order step 4, per Ken's settled spec
(workspace/proactivity/reel-of-life-delivery-happiness-coupon-spec-2026-12-19.md).

Rules implemented here, all Ken's:
- Issued INSTANTLY when a customer taps "I love it!" on their film page.
  No tap, no coupon, no follow-up contact, ever.
- The code is JUST a 4-character tail (e.g. 7K2Q) — no prefix — drawn
  from a look-alike-free alphabet (no 0/O, 1/I). Unique per customer,
  tied to that customer's email, single-use, good for 60 days from the
  tap.
- Redeemable on a Classic or toward a Living Memory ($5 off either).
- Primary redemption is the "Use my $5" button on the film page (starts
  the next order with the coupon attached). The typed code is a backup;
  entry is forgiving: case, spaces and hyphens are ignored.
- A code that isn't theirs / doesn't match the ordering email / is
  mistyped gets the gentle Oops line — never an accusation. (The spec's
  draft Oops line pointed at the "delivery email"; Ken's alert ruling
  governs — the code never appears in the delivery alert — so the line
  here points at the customer's FILM PAGE.)

Storage, through the server's storage interface:
    coupons/<CODE>.json     one record per coupon
    coupons/index.json      {email_lower: [CODE, ...]} lookup index
The issuing order also carries a mirror under record["coupon_issued"].
"""
import json
import secrets
from datetime import datetime, timedelta, timezone

# No 0/O, no 1/I — nothing that can be misread or mistyped.
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 4
AMOUNT_USD = 5.00
VALID_DAYS = 60

OOPS_MESSAGE = ("Oops — that code doesn't look right. "
                "Check the code on your film page and try again.")
USED_MESSAGE = "That code has already been used."


def now_dt():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def good_through_label(iso_str):
    """Plain readable date, e.g. 'February 17, 2027' — never small print."""
    d = _parse_iso(iso_str)
    return f"{d:%B} {d.day}, {d.year}"


def normalize_code(raw):
    """Forgiving entry: case, spaces and hyphens are ignored."""
    if not raw:
        return ""
    return "".join(ch for ch in str(raw).upper() if ch.isalnum())


def _coupon_key(code):
    return f"coupons/{code}.json"


def _load_index(store):
    raw = store.get_bytes("coupons/index.json")
    if raw is None:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def _save_index(store, index):
    store.put_bytes("coupons/index.json",
                    json.dumps(index, indent=2).encode("utf-8"),
                    content_type="application/json")


def load_coupon(store, code):
    code = normalize_code(code)
    if len(code) != CODE_LENGTH:
        return None
    raw = store.get_bytes(_coupon_key(code))
    if raw is None:
        return None
    return json.loads(raw.decode("utf-8"))


def save_coupon(store, coupon):
    store.put_bytes(_coupon_key(coupon["code"]),
                    json.dumps(coupon, indent=2).encode("utf-8"),
                    content_type="application/json")


def issue_coupon(store, order):
    """Create the coupon for an order whose customer tapped 'I love it!'.

    One coupon per film loved: if this order already issued one, that
    same coupon is returned (the tap is idempotent)."""
    existing = order.get("coupon_issued")
    if existing and existing.get("code"):
        found = load_coupon(store, existing["code"])
        if found:
            return found
    email = order["customer"]["email"]
    while True:
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
        if load_coupon(store, code) is None:
            break
    issued = now_dt()
    coupon = {
        "code": code,
        "amount_usd": AMOUNT_USD,
        "email": email,
        "issued_for_order_id": order["order_id"],
        "issued_at": _iso(issued),
        "expires_at": _iso(issued + timedelta(days=VALID_DAYS)),
        "status": "active",  # active -> attached -> redeemed
        "attached_order_id": None,
        "redeemed_order_id": None,
        "redeemed_at": None,
    }
    save_coupon(store, coupon)
    index = _load_index(store)
    index.setdefault(email.strip().lower(), [])
    if code not in index[email.strip().lower()]:
        index[email.strip().lower()].append(code)
    _save_index(store, index)
    return coupon


def coupons_for_email(store, email):
    index = _load_index(store)
    out = []
    for code in index.get((email or "").strip().lower(), []):
        c = load_coupon(store, code)
        if c:
            out.append(c)
    return out


def is_expired(coupon, at=None):
    return (at or now_dt()) > _parse_iso(coupon["expires_at"])


def validate_code(store, raw_code, email):
    """Validate a typed code for an ordering email.

    Returns (coupon, None) when usable, else (None, message) where the
    message is the exact customer-facing line. A code belonging to a
    different email returns the same Oops line as a mistyped code — it
    never accuses anyone of sharing."""
    code = normalize_code(raw_code)
    coupon = load_coupon(store, code) if len(code) == CODE_LENGTH else None
    if coupon is None:
        return None, OOPS_MESSAGE
    if coupon["email"].strip().lower() != (email or "").strip().lower():
        return None, OOPS_MESSAGE
    if coupon["status"] == "redeemed":
        return None, USED_MESSAGE
    if coupon["status"] == "attached":
        return None, USED_MESSAGE
    if is_expired(coupon):
        return None, (f"That code was good through "
                      f"{good_through_label(coupon['expires_at'])}, "
                      f"and that date has passed.")
    return coupon, None


def waiting_coupon(store, email, exclude_order_id=None):
    """The customer's oldest still-active coupon, if one is waiting —
    used for the 'a coupon is waiting' offer at checkout."""
    for c in coupons_for_email(store, email):
        if c["status"] == "active" and not is_expired(c):
            if exclude_order_id and c["issued_for_order_id"] == exclude_order_id:
                continue
            return c
    return None


def attach_coupon(store, coupon, order):
    """Attach a validated coupon to a new order: $5 off its amount due.
    Single-use is enforced by status: attached coupons can't re-attach;
    the coupon becomes 'redeemed' when that order is paid."""
    coupon["status"] = "attached"
    coupon["attached_order_id"] = order["order_id"]
    save_coupon(store, coupon)
    order["coupon"] = {
        "code": coupon["code"],
        "amount_usd": coupon["amount_usd"],
        "issued_for_order_id": coupon["issued_for_order_id"],
        "attached_at": _iso(now_dt()),
        "status": "attached",
    }
    order["payment"]["discount_usd"] = coupon["amount_usd"]
    order["payment"]["amount_due_usd"] = round(
        order["lane"]["price_usd"] - coupon["amount_usd"], 2)
    return coupon


def redeem_coupon_for_order(store, order):
    """Called when an order with an attached coupon is paid."""
    block = order.get("coupon")
    if not block or block.get("status") != "attached":
        return None
    coupon = load_coupon(store, block["code"])
    if coupon is None:
        return None
    coupon["status"] = "redeemed"
    coupon["redeemed_order_id"] = order["order_id"]
    coupon["redeemed_at"] = _iso(now_dt())
    save_coupon(store, coupon)
    block["status"] = "redeemed"
    block["redeemed_at"] = coupon["redeemed_at"]
    return coupon
