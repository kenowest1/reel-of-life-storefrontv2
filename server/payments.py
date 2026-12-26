#!/usr/bin/env python3
"""
Payment adapter for the Create My Film server — build-order step 3,
pay-after-viewing (Ken's confirmed flow, 2026-12-19: no payment at order
time; the customer watches first, then pays to keep the film).

Stripe-shaped interface, TEST MODE ONLY:

    create_checkout(order, success_url, cancel_url) -> session dict
        {id, url, status, payment_status, amount_total_cents, currency,
         order_id, mode}
    retrieve_checkout(session_id) -> session dict | None
    complete_stub_checkout(session_id) -> Stripe-shaped event dict
        (stub provider only — simulates the customer paying on the
        hosted checkout page, and returns the checkout.session.completed
        event a real Stripe webhook would deliver)
    construct_event(payload_bytes, signature_header) -> event dict
        (webhook-shaped status updates; verifies the signature when a
        webhook secret is configured)

Provider selection is config-only:
- STRIPE_SECRET_KEY unset  -> StubPaymentsProvider (local, in-repo stub).
  Sessions persist through the storage interface at
  payments/<session_id>.json, and the stub checkout page is served by
  this server under /pay/stub/<session_id>. The stub exercises the same
  state transitions as a real Stripe test flow: open/unpaid ->
  complete/paid, surfaced to the server as a checkout.session.completed
  webhook event.
- STRIPE_SECRET_KEY set to a TEST key (sk_test_... / rk_test_...) ->
  StripeTestProvider, which talks to api.stripe.com with urllib.
  Swapping the stub for real Stripe test mode is a config-only change:
  set STRIPE_SECRET_KEY (test) and STRIPE_WEBHOOK_SECRET.
- STRIPE_SECRET_KEY set to anything else — in particular any LIVE key
  (sk_live_...) — is REFUSED: get_provider() raises. There is no live
  mode anywhere in this build.

Standard library only, like the rest of the server.
"""
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

STRIPE_API = "https://api.stripe.com/v1"


class PaymentError(Exception):
    pass


def _now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------
# Stub provider (default when no Stripe test key is configured)
# --------------------------------------------------------------------------
class StubPaymentsProvider:
    name = "stub"
    mode = "test"

    def __init__(self, store):
        self.store = store

    def _key(self, session_id):
        return f"payments/{session_id}.json"

    def _save(self, session):
        self.store.put_bytes(self._key(session["id"]),
                             json.dumps(session, indent=2).encode("utf-8"),
                             content_type="application/json")

    def _load(self, session_id):
        raw = self.store.get_bytes(self._key(session_id))
        if raw is None:
            return None
        return json.loads(raw.decode("utf-8"))

    def create_checkout(self, order, success_url, cancel_url):
        session = {
            "id": "cs_test_stub_" + secrets.token_hex(12),
            "object": "checkout.session",
            "mode": "test",
            "provider": self.name,
            "status": "open",               # -> "complete" when paid
            "payment_status": "unpaid",     # -> "paid"
            "amount_total_cents": int(round(order["payment"]["amount_due_usd"] * 100)),
            "currency": "usd",
            "order_id": order["order_id"],
            "customer_email": order["customer"]["email"],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "created_at": _now_iso(),
            "paid_at": None,
        }
        session["url"] = f"/pay/stub/{session['id']}"
        self._save(session)
        return session

    def retrieve_checkout(self, session_id):
        return self._load(session_id)

    def complete_stub_checkout(self, session_id):
        """Simulate the customer paying on the stub checkout page.

        Flips the session open/unpaid -> complete/paid and returns the
        Stripe-shaped checkout.session.completed event. The server feeds
        this event through the exact webhook handler a real Stripe
        delivery would hit, so the order-side transition is identical.
        """
        session = self._load(session_id)
        if session is None:
            raise PaymentError(f"unknown stub session {session_id}")
        if session["payment_status"] == "paid":
            raise PaymentError("stub session already paid")
        session["status"] = "complete"
        session["payment_status"] = "paid"
        session["paid_at"] = _now_iso()
        self._save(session)
        return {
            "id": "evt_stub_" + secrets.token_hex(12),
            "object": "event",
            "type": "checkout.session.completed",
            "livemode": False,
            "created": int(time.time()),
            "data": {"object": session},
        }

    def construct_event(self, payload_bytes, signature_header):
        """Stub-mode webhook intake: accept the event only if it names a
        session this stub actually issued and completed. (Real signature
        verification exists on the Stripe test provider; the stub's
        sessions never leave this machine.)"""
        try:
            event = json.loads(payload_bytes.decode("utf-8"))
        except Exception as e:
            raise PaymentError(f"bad webhook payload: {e}")
        obj = (event.get("data") or {}).get("object") or {}
        session = self._load(obj.get("id", "")) if obj.get("id") else None
        if session is None or session.get("payment_status") != "paid":
            raise PaymentError("stub webhook event does not match a paid stub session")
        return event


# --------------------------------------------------------------------------
# Real Stripe provider, TEST keys only
# --------------------------------------------------------------------------
class StripeTestProvider:
    name = "stripe"
    mode = "test"

    def __init__(self, secret_key, webhook_secret=None):
        self.secret_key = secret_key
        self.webhook_secret = webhook_secret

    def _api(self, method, path, form=None):
        data = urllib.parse.urlencode(form or {}).encode("utf-8") if form is not None else None
        req = urllib.request.Request(
            STRIPE_API + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.secret_key}",
                     "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300] if hasattr(e, "read") else ""
            raise PaymentError(f"Stripe API HTTP {e.code}: {detail}")
        except Exception as e:
            raise PaymentError(f"Stripe API error: {type(e).__name__}: {e}")

    def create_checkout(self, order, success_url, cancel_url):
        amount = int(round(order["payment"]["amount_due_usd"] * 100))
        lane_name = order["lane"]["name"]
        form = {
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "customer_email": order["customer"]["email"],
            "client_reference_id": order["order_id"],
            "metadata[order_id]": order["order_id"],
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": str(amount),
            "line_items[0][price_data][product_data][name]":
                f"Reel of Life — {lane_name} film ({order['order_id']})",
        }
        s = self._api("POST", "/checkout/sessions", form)
        return {
            "id": s["id"], "object": "checkout.session", "mode": "test",
            "provider": self.name,
            "status": s.get("status"), "payment_status": s.get("payment_status"),
            "amount_total_cents": s.get("amount_total", amount),
            "currency": "usd", "order_id": order["order_id"],
            "customer_email": order["customer"]["email"],
            "url": s.get("url"), "created_at": _now_iso(), "paid_at": None,
        }

    def retrieve_checkout(self, session_id):
        s = self._api("GET", f"/checkout/sessions/{session_id}")
        return {"id": s["id"], "status": s.get("status"),
                "payment_status": s.get("payment_status"),
                "amount_total_cents": s.get("amount_total"),
                "order_id": (s.get("metadata") or {}).get("order_id")}

    def complete_stub_checkout(self, session_id):
        raise PaymentError("the Stripe test provider has no stub completion; "
                           "pay on the hosted Stripe test checkout page instead")

    def construct_event(self, payload_bytes, signature_header):
        if self.webhook_secret:
            # Stripe signature scheme: header "t=<ts>,v1=<hmac-sha256 hex>"
            # over "<ts>.<payload>", keyed by the webhook secret.
            parts = {}
            for piece in (signature_header or "").split(","):
                if "=" in piece:
                    k, v = piece.split("=", 1)
                    parts.setdefault(k.strip(), v.strip())
            ts = parts.get("t")
            sig = parts.get("v1")
            if not ts or not sig:
                raise PaymentError("missing Stripe webhook signature")
            signed = ts.encode("utf-8") + b"." + payload_bytes
            expected = hmac.new(self.webhook_secret.encode("utf-8"), signed,
                                hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, sig):
                raise PaymentError("Stripe webhook signature mismatch")
        try:
            return json.loads(payload_bytes.decode("utf-8"))
        except Exception as e:
            raise PaymentError(f"bad webhook payload: {e}")


# --------------------------------------------------------------------------
# Selection — config only, live keys refused
# --------------------------------------------------------------------------
def get_provider(store):
    key = (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
    if not key:
        return StubPaymentsProvider(store)
    if key.startswith("sk_live_") or key.startswith("rk_live_") or key.startswith("pk_live_"):
        raise RuntimeError(
            "Refusing to start: STRIPE_SECRET_KEY is a LIVE Stripe key. "
            "This build is test-mode only; live payments are not authorized.")
    if not (key.startswith("sk_test_") or key.startswith("rk_test_")):
        raise RuntimeError(
            "Refusing to start: STRIPE_SECRET_KEY is set but is not a "
            "recognizable Stripe TEST key (sk_test_... / rk_test_...).")
    return StripeTestProvider(
        key, (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip())
