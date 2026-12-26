#!/usr/bin/env python3
"""
Order-confirmation email for the Create My Film server — Resend adapter,
standard library only (urllib).

Behavior:
- If RESEND_API_KEY is set: POST https://api.resend.com/emails with the
  confirmation. Returns a result dict describing what happened.
- If RESEND_API_KEY is NOT set: clean no-op. Returns
  {"sent": False, "status": "not_sent_no_api_key", ...} and the server
  logs that result into the order record, so the record always says
  honestly whether the customer was emailed.

This module NEVER raises into the order flow: an email failure must not
fail an order. Failures come back as result dicts.

Copy rules (Ken's, from the Step 2 flow page, kept consistent):
- NO turnaround time is promised anywhere — no hours, no days, no dates.
- It states plainly that NO payment has been taken yet; payment is the
  next step (build-order step 3) and arrives as a separate secure link.

Environment:
    RESEND_API_KEY   Resend API key (secret; set in the host's env only)
    RESEND_FROM      From header, e.g. "Reel of Life <orders@reeloflife.com>"
                     (default "Reel of Life <onboarding@resend.dev>" —
                     Resend's own test sender, for pre-domain-verification
                     testing only; the real sender needs the verified domain)
"""
import json
import os
import urllib.error
import urllib.request

RESEND_URL = "https://api.resend.com/emails"
DEFAULT_FROM = "Reel of Life <onboarding@resend.dev>"


def confirmation_copy(record):
    """Build (subject, text) for an order record. Pure function — testable."""
    lane = record["lane"]
    if record.get("song_pick"):
        song_line = f"Song: {record['song_pick']['title']} (your pick from the Sound Lab)"
    else:
        song_line = "Song: the Director will choose the song that fits your photos best"
    subject = f"Your Reel of Life order {record['order_id']} — received"
    text = f"""Hello {record['customer']['name']},

Thank you — we've received your Reel of Life order.

Order number: {record['order_id']}
Film: {lane['name']} — ${lane['price_usd']:.2f}
{song_line}
Photos received: {record['photo_count']}
Delivery email: {record['customer']['email']}

No payment has been taken yet. Payment is the next step: we'll email you a
secure payment link for the amount above, and no charge happens until you
complete it.

Once payment is complete, the Director will make your film from your
photos, and we'll email your film to you when it's ready.

If anything above looks wrong, just reply to this email.

— Reel of Life
"""
    return subject, text


def send_order_confirmation(record):
    """Send (or cleanly skip) the confirmation email for an order record.

    Returns a result dict; never raises.
    """
    api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    if not api_key:
        return {
            "sent": False,
            "status": "not_sent_no_api_key",
            "provider": "resend",
            "detail": "RESEND_API_KEY is not set; confirmation email skipped by design.",
        }
    subject, text = confirmation_copy(record)
    payload = {
        "from": os.environ.get("RESEND_FROM", DEFAULT_FROM),
        "to": [record["customer"]["email"]],
        "subject": subject,
        "text": text,
    }
    req = urllib.request.Request(
        RESEND_URL,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "ReelOfLife/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
        return {
            "sent": True,
            "status": "sent",
            "provider": "resend",
            "provider_id": body.get("id"),
            "to": record["customer"]["email"],
        }
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        print(f"resend: send failed HTTP {e.code}: {detail}", flush=True)
        return {
            "sent": False,
            "status": f"send_failed_http_{e.code}",
            "provider": "resend",
            "detail": detail,
        }
    except Exception as e:  # network down, DNS, timeout — order still stands
        return {
            "sent": False,
            "status": "send_failed_error",
            "provider": "resend",
            "detail": f"{type(e).__name__}: {e}",
        }


# --------------------------------------------------------------------------
# Step 4 messages: delivery alert + thank-you (Ken's spec, 2026-12-19)
#
# Copy rules (Ken's, settled — do not improvise around them):
# - The delivery alert says ONLY that the film is ready, with the private
#   link. No coupon, no thank-you — it goes out before the customer has
#   watched anything.
# - The thank-you wording is IDENTICAL on the film page, in the thank-you
#   text, and in the thank-you email (Ken's verbatim dictation). Below
#   the prose sit only the functional pieces Ken set: the "Use my $5"
#   link, the plain good-through date, and his thank-you code line.
# - No turnaround time is promised anywhere.
# --------------------------------------------------------------------------

THANK_YOU_PROSE = (
    "Thank you for loving your film. We are delighted to have helped "
    "you bring your memories to life. To show you our appreciation, "
    "here is a $5 off coupon for your next film, either Classic or "
    "Living Memory."
)
THANK_YOU_SUBJECT = "A thank-you from Reel of Life"
BACKUP_CODE_LINE = (
    "Ordering from a different phone, tablet, or computer instead? "
    "Type this thank-you code at checkout: {code}"
)


def delivery_alert_copy(film_url):
    """(subject, text) for the delivery alert email. Pure — testable."""
    subject = "Your film is ready"
    text = f"Your film is ready to watch. Tap your private link any time: {film_url}"
    return subject, text


def delivery_text_copy(film_url):
    """The delivery alert as a text message. Pure — testable."""
    return f"Your Reel of Life film is ready! Watch it here: {film_url}"


def thank_you_copy(coupon, good_through_label, use_coupon_url):
    """(subject, text) for the thank-you email. Pure — testable.

    The prose is Ken's verbatim wording; below it sit only the button
    link, the plain good-through date, and his code line."""
    subject = THANK_YOU_SUBJECT
    text = (
        f"{THANK_YOU_PROSE}\n\n"
        f"Use my $5: {use_coupon_url}\n"
        f"Good through {good_through_label}.\n"
        + BACKUP_CODE_LINE.format(code=coupon["code"])
    )
    return subject, text


def _send(to_email, subject, text):
    """Shared Resend send used by the step-4 messages. Same contract as
    send_order_confirmation: never raises; without RESEND_API_KEY it is
    a clean, honestly-logged no-op."""
    api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    if not api_key:
        return {
            "sent": False,
            "status": "not_sent_no_api_key",
            "provider": "resend",
            "detail": "RESEND_API_KEY is not set; message skipped by design.",
        }
    payload = {
        "from": os.environ.get("RESEND_FROM", DEFAULT_FROM),
        "to": [to_email],
        "subject": subject,
        "text": text,
    }
    req = urllib.request.Request(
        RESEND_URL,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "ReelOfLife/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
        return {
            "sent": True,
            "status": "sent",
            "provider": "resend",
            "provider_id": body.get("id"),
            "to": to_email,
        }
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        print(f"resend: send failed HTTP {e.code}: {detail}", flush=True)
        return {
            "sent": False,
            "status": f"send_failed_http_{e.code}",
            "provider": "resend",
            "detail": detail,
        }
    except Exception as e:
        return {
            "sent": False,
            "status": "send_failed_error",
            "provider": "resend",
            "detail": f"{type(e).__name__}: {e}",
        }


def send_delivery_alert(record, film_url):
    """Send (or cleanly skip) the delivery alert email for a ready film.
    The composed copy is included in the result so the order record
    always shows exactly what the alert says."""
    subject, text = delivery_alert_copy(film_url)
    result = _send(record["customer"]["email"], subject, text)
    result["subject"] = subject
    result["body"] = text
    return result


def send_thank_you(record, coupon, good_through_label, use_coupon_url):
    """Send (or cleanly skip) the thank-you email after an 'I love it!'
    tap. Copy included in the result for the order record."""
    subject, text = thank_you_copy(coupon, good_through_label, use_coupon_url)
    result = _send(record["customer"]["email"], subject, text)
    result["subject"] = subject
    result["body"] = text
    return result
