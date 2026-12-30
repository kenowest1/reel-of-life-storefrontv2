#!/usr/bin/env python3
"""
Reel of Life — Create My Film server (deploy build, steps 2 + 3 + 4).

Step 2 (unchanged behavior): the two-doors order flow. Orders land in
status "received_awaiting_payment_step" with payment "not_collected" —
NO payment is taken at order time (Ken's confirmed flow, 2026-12-19).

Step 3 — payment, pay-after-viewing:
  - When the Director marks an order's film ready (POST
    /api/orders/<id>/film-ready, operator route), the order gets a
    private film page at /film/<unguessable token>.
  - Before payment the customer may watch the film up to 3 FULL
    watches. A "full watch" = playback reaching >= 90% of the film's
    duration (or the player's ended event) within one play session;
    each play session can count at most once. Download and sharing do
    not exist before payment: the download route refuses and no share
    link can be created.
  - Payment runs through payments.py — Stripe-shaped, TEST MODE ONLY.
    Without STRIPE_SECRET_KEY a local stub provider serves a stub
    checkout page and delivers checkout.session.completed through the
    real webhook route (POST /api/payments/webhook). Live keys are
    refused at startup.
  - On payment the order flips to "paid", the payment record is stored
    on the order, and the film page unlocks download + sharing.

Step 4 — delivery & sharing (Ken's spec, 2026-12-19):
  - Marking a film ready produces the ONE delivery alert (email via
    mailer/notify; text via a stub adapter): it says only that the film
    is ready, with the private link. Composed copy + outcome are logged
    into the order record; locally nothing is actually sent.
  - The film page carries exactly two gentle options, Ken's wording:
    "I love it!" and "Anything you'd like changed?" (a private note
    stored on the order — the selective-redo door). No stars, no
    ratings, no negative framing anywhere.
  - "I love it!" instantly issues the $5 thank-you coupon on the film
    page (coupons.py): Ken's verbatim thank-you wording, the "Use my
    $5" button, the plain good-through date (60 days), and the backup
    4-character code with Ken's verbatim explanation line.
  - Sharing is post-payment only: the owner creates a share link
    (/s/<token>); recipients watch with no account; ONLY the owner can
    revoke, and revoking blocks future access through that share. (A
    copy already downloaded can't be clawed back — no page copy here
    promises otherwise.)
  - After the 3rd watch without payment the film stays theirs to buy:
    the page says so in plain friendly copy and payment stays offered.
    Nothing is ever deleted automatically. (That page state is a
    Gandalf choice awaiting Ken's ruling — flagged in the build report.)

Still deliberately NOT here:
  - No live Stripe, no real charges, no real email/text sends.
  - No customer accounts/auth; the film-page token is the owner's
    credential.
  - Operator routes (POST /api/orders/<id>/film-ready and
    GET /api/orders/<id>) require the OPERATOR_TOKEN env var, sent as
    "Authorization: Bearer <token>" (or X-Operator-Token) and compared
    in constant time. Fail closed: with OPERATOR_TOKEN unset/empty the
    operator routes refuse (503) rather than run open. The token is a
    host SECRET only — never in code, files, or logs.
"""
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import coupons  # noqa: E402
import mailer  # noqa: E402
import notify  # noqa: E402
import payments  # noqa: E402
import storage  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(BASE, "public")
AUDIO_DIR = os.environ.get("AUDIO_DIR") or os.path.join(BASE, "audio")
BASE_PATH = (os.environ.get("APP_BASE_PATH") or "").rstrip("/")

STORE = storage.make_store(BASE)
# Raises at startup if a live (or unrecognized) Stripe key is configured:
# this build is test-mode only, by design and by Ken's authorization.
PROVIDER = payments.get_provider(STORE)

with open(os.path.join(BASE, "catalog.json"), encoding="utf-8") as f:
    CATALOG = json.load(f)
SONGS = {s["file"]: s for s in CATALOG}

LANES = {
    "classic": {"id": "classic", "name": "Classic", "price_usd": 14.99},
    "living-memory": {"id": "living-memory", "name": "Living Memory", "price_usd": 29.99},
}
DOORS = {
    "director": "Let the Director create it",
    "song": "I'll choose the song",
}
ALLOWED_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".tif", ".tiff"}
MAX_BODY_BYTES = 2 * 1024 * 1024 * 1024  # generous: photo count is open; still a sanity ceiling
WATCHES_ALLOWED = 3          # Ken's ruling: 3 full watches before paying
FULL_WATCH_FRACTION = 0.90   # a full watch = reaching >=90% in one play session
ORDER_ID_RE = r"ROL-\d{8}-[0-9A-F]{6}"


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def new_order_id():
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"ROL-{stamp}-{secrets.token_hex(3).upper()}"


def sanitize_filename(name):
    name = os.path.basename(name or "photo")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "photo"
    return name[:120]


def is_paid(record):
    return record.get("payment", {}).get("status") == "paid"


# ------------------------------------------------------------ token indexes
def _load_index(key):
    raw = STORE.get_bytes(key)
    if raw is None:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def _save_index(key, index):
    STORE.put_bytes(key, json.dumps(index, indent=2).encode("utf-8"),
                    content_type="application/json")


def order_id_for_film_token(token):
    return _load_index("films/index.json").get(token)


def order_id_for_share_token(token):
    return _load_index("shares/index.json").get(token)


def register_film_token(token, order_id):
    index = _load_index("films/index.json")
    index[token] = order_id
    _save_index("films/index.json", index)


def register_share_token(token, order_id):
    index = _load_index("shares/index.json")
    index[token] = order_id
    _save_index("shares/index.json", index)


# ---------------------------------------------------------------- multipart
def parse_multipart(body, content_type):
    """Minimal, careful multipart/form-data parser (stdlib only).

    Returns (fields: dict[str,str], files: list[dict]) where each file dict
    has field, filename, content_type, data (bytes)."""
    m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;]+))", content_type or "")
    if not m:
        raise ValueError("missing multipart boundary")
    boundary = (m.group(1) or m.group(2)).strip().encode()
    delimiter = b"--" + boundary
    fields, files = {}, []
    for part in body.split(delimiter):
        if not part or part in (b"--\r\n", b"--", b"\r\n"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        if part == b"--":
            continue
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        headers = {}
        for line in head.decode("utf-8", "replace").split("\r\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        disp = headers.get("content-disposition", "")
        name_m = re.search(r'name="([^"]*)"', disp)
        if not name_m:
            continue
        field = name_m.group(1)
        file_m = re.search(r'filename="([^"]*)"', disp)
        if file_m is not None:
            if file_m.group(1) == "":
                continue
            files.append({
                "field": field,
                "filename": file_m.group(1),
                "content_type": headers.get("content-type", "application/octet-stream"),
                "data": data,
            })
        else:
            fields[field] = data.decode("utf-8", "replace")
    return fields, files


# ---------------------------------------------------------------- pages
PAGE_CSS = """
:root{--ink:#1d1a14;--gold:#b98a1c;--gold-soft:#f3e5bd;--line:#ddd3ba;--bg:#faf7ef;--card:#fffdf7;--muted:#6d6455}
*{box-sizing:border-box}
body{margin:0;font-family:Georgia,'Times New Roman',serif;background:var(--bg);color:var(--ink)}
.wrap{max-width:760px;margin:0 auto;padding:28px 18px 60px}
.eyebrow{letter-spacing:.18em;text-transform:uppercase;font-size:.72rem;color:var(--gold);margin:0 0 6px}
h1{font-size:1.8rem;margin:0 0 8px}h2{font-size:1.25rem;margin:26px 0 10px}
p{line-height:1.55}.lede{color:var(--muted)}
video{width:100%;border-radius:14px;background:#000}
.card{background:var(--card);border:1.5px solid var(--line);border-radius:14px;padding:18px;margin-top:18px}
.btn{font:inherit;border-radius:999px;padding:11px 22px;cursor:pointer;border:1.5px solid var(--gold);background:#fff;color:var(--gold)}
.btn.solid{background:var(--gold);color:#fff}
.btn:disabled{opacity:.45;cursor:not-allowed}
input[type=text]{width:100%;padding:11px 12px;border:1.5px solid var(--line);border-radius:10px;font:inherit;background:#fff}
textarea{width:100%;padding:11px 12px;border:1.5px solid var(--line);border-radius:10px;font:inherit;background:#fff;min-height:90px}
.msg{margin-top:12px}.price{font-size:1.3rem}
code{font-size:1.15rem;letter-spacing:.12em}
.share-row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:8px}
.share-row input{flex:1;min-width:220px}
"""


def _page(title, body):
    return ("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{html.escape(title)}</title><style>{PAGE_CSS}</style></head>"
            f"<body><div class=\"wrap\">{body}</div></body></html>")


def render_film_page(record, base):
    """The customer's private film page. Server-rendered so every state
    (watches left, paid/unpaid, coupon waiting, shares) is exact."""
    film = record["film"]
    token = film["token"]
    paid = is_paid(record)
    lane = record["lane"]
    due = record["payment"]["amount_due_usd"]
    discount = record["payment"].get("discount_usd", 0.0)
    name = html.escape(record["customer"]["name"])
    parts = [
        "<p class=\"eyebrow\">Reel of Life · Your film</p>",
        f"<h1>{html.escape(lane['name'])} — made for {name}</h1>",
    ]

    # --- the film itself -------------------------------------------------
    if paid or film["watches_used"] < WATCHES_ALLOWED:
        parts.append(
            f"<video id=\"film\" controls preload=\"metadata\" "
            f"src=\"/film/{token}/video\"></video>")
    if not paid:
        left = WATCHES_ALLOWED - film["watches_used"]
        if left > 0:
            parts.append(
                f"<p class=\"lede\">You can watch your film {WATCHES_ALLOWED} times "
                f"before you decide. Watches left: {left}.</p>")
        else:
            # Gandalf-choice copy, awaiting Ken's ruling (see build report):
            # plain and friendly, the film stays theirs to buy.
            parts.append(
                "<div class=\"card\"><p>You've had your three watches — and your "
                "film is still right here, ready when you are. "
                f"Pay ${due:.2f} to keep it: download it, share it, and watch it "
                "as often as you like.</p></div>")

    # --- payment (before payment only) -----------------------------------
    if not paid:
        price_lines = [f"<p class=\"price\">{html.escape(lane['name'])} — ${lane['price_usd']:.2f}</p>"]
        if discount:
            price_lines.append(
                f"<p>Your $5 thank-you coupon is applied. "
                f"Due: <b>${due:.2f}</b></p>")
        waiting = coupons.waiting_coupon(STORE, record["customer"]["email"],
                                         exclude_order_id=record["order_id"])
        if waiting and not discount:
            price_lines.append(
                "<p>You have a $5 thank-you coupon waiting.</p>"
                f"<form method=\"post\" action=\"/film/{token}/apply-waiting-coupon\">"
                "<button class=\"btn\" type=\"submit\">Apply my $5 coupon</button></form>")
        code_msg = film.get("code_entry_message")
        code_form = (
            f"<form method=\"post\" action=\"/film/{token}/apply-code\">"
            "<label for=\"ccode\">Have a thank-you code?</label>"
            "<input type=\"text\" id=\"ccode\" name=\"code\" autocomplete=\"off\">"
            "<p><button class=\"btn\" type=\"submit\">Apply code</button></p></form>")
        if code_msg:
            code_form = f"<p class=\"msg\">{html.escape(code_msg)}</p>" + code_form
        parts.append(
            "<div class=\"card\"><h2>Keep your film</h2>"
            + "".join(price_lines)
            + f"<form method=\"post\" action=\"/film/{token}/pay\">"
              f"<button class=\"btn solid\" type=\"submit\">Pay ${due:.2f} to keep my film</button></form>"
            + code_form
            + "<p class=\"lede\">Paying unlocks downloading and sharing, right here on this page.</p>"
            + "</div>")

    # --- download + sharing (after payment only) --------------------------
    if paid:
        parts.append(
            "<div class=\"card\"><h2>Your film is yours</h2>"
            f"<p><a class=\"btn solid\" href=\"/film/{token}/download\">Download my film</a></p>"
            "<h2>Share your film</h2>"
            "<p class=\"lede\">Anyone with a share link can watch — no account needed. "
            "Only you can turn a share link off.</p>"
            f"<form method=\"post\" action=\"/film/{token}/share\">"
            "<button class=\"btn\" type=\"submit\">Create a share link</button></form>")
        for s in film.get("shares", []):
            url = f"{base}/s/{s['token']}"
            if s["status"] == "active":
                parts.append(
                    "<div class=\"share-row\">"
                    f"<input type=\"text\" readonly value=\"{html.escape(url)}\">"
                    f"<form method=\"post\" action=\"/film/{token}/share/{s['token']}/revoke\">"
                    "<button class=\"btn\" type=\"submit\">Turn off this link</button></form></div>")
            else:
                parts.append(
                    f"<p class=\"lede\">Share link turned off: {html.escape(url)}</p>")
        parts.append("</div>")

    # --- the two gentle options (Ken's exact wording) ---------------------
    loved = film.get("happiness", {}).get("signal") == "loved"
    parts.append("<div class=\"card\">")
    if not loved:
        parts.append(
            f"<form method=\"post\" action=\"/film/{token}/love\">"
            "<button class=\"btn solid\" type=\"submit\">I love it!</button></form>")
    change_note = ""
    if film.get("change_requests"):
        change_note = ("<p class=\"lede\">Thank you — we've got your note, "
                       "and we'll write to you about your film.</p>")
    parts.append(
        "<p style=\"margin-top:18px\">"
        f"<button class=\"btn\" type=\"button\" onclick=\"document.getElementById('chg').style.display='block'\">"
        "Anything you'd like changed?</button></p>"
        f"<form id=\"chg\" method=\"post\" action=\"/film/{token}/change-request\" style=\"display:none\">"
        "<textarea name=\"text\" placeholder=\"Tell us what you'd like changed\"></textarea>"
        "<p><button class=\"btn\" type=\"submit\">Send my note</button></p></form>"
        + change_note)
    parts.append("</div>")

    # --- the thank-you coupon (stays on this page for the 60 days) --------
    issued = record.get("coupon_issued")
    if loved and issued:
        coupon = coupons.load_coupon(STORE, issued["code"])
        if coupon:
            label = coupons.good_through_label(coupon["expires_at"])
            parts.append(
                "<div class=\"card\">"
                f"<p>{html.escape(mailer.THANK_YOU_PROSE)}</p>"
                f"<p><a class=\"btn solid\" href=\"{base}/?coupon={coupon['code']}\">Use my $5</a></p>"
                f"<p>Good through {label}.</p>"
                f"<p>{html.escape(mailer.BACKUP_CODE_LINE.format(code=coupon['code']))}</p>"
                "</div>")

    parts.append(f"""
<script>
var video = document.getElementById('film');
if (video) {{
  var sid = null, needNew = true;
  function newSession() {{
    sid = 'ps-' + Math.random().toString(36).slice(2) + Date.now().toString(36);
    video.src = '/film/{token}/video?s=' + sid;
    needNew = false;
  }}
  function report(frac) {{
    if (!sid) return;
    fetch('/film/{token}/watch-progress', {{method:'POST',
      headers:{{'Content-Type':'application/json'}},
      body: JSON.stringify({{session: sid, progress: frac}})}}).catch(function(){{}});
  }}
  video.addEventListener('play', function() {{
    if (needNew) {{ newSession(); video.play(); }}
  }});
  setInterval(function() {{
    if (!video.paused && video.duration) report(video.currentTime / video.duration);
  }}, 4000);
  video.addEventListener('ended', function() {{ report(1.0); needNew = true; }});
}}
</script>""")
    return _page("Your Reel of Life film", "".join(parts))


def render_share_page(record, share):
    name = html.escape(record["customer"]["name"])
    if share["status"] != "active":
        return _page("Share link turned off",
                     "<p class=\"eyebrow\">Reel of Life</p>"
                     "<h1>This share link has been turned off</h1>"
                     "<p>The film's owner turned this link off, so the film "
                     "can't be watched here any more.</p>")
    body = ("<p class=\"eyebrow\">Reel of Life · A film shared with you</p>"
            f"<h1>{html.escape(record['lane']['name'])} — shared by {name}</h1>"
            f"<video controls preload=\"metadata\" src=\"/s/{share['token']}/video\"></video>"
            "<p class=\"lede\">You're watching through a private share link. "
            "No account needed.</p>")
    return _page("A Reel of Life film shared with you", body)


# ---------------------------------------------------------------- handler
class Handler(BaseHTTPRequestHandler):
    server_version = "ReelOfLifeCreateMyFilm/0.3"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _route_path(self):
        path = urlparse(self.path).path
        if BASE_PATH and (path == BASE_PATH or path.startswith(BASE_PATH + "/")):
            path = path[len(BASE_PATH):] or "/"
        return path

    def _base(self):
        configured = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
        if configured:
            return configured
        return "http://" + (self.headers.get("Host") or "127.0.0.1")

    def _send_json(self, obj, status=200):
        payload = json.dumps(obj, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_html(self, text, status=200):
        payload = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _redirect(self, location, status=303):
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_file(self, path, content_type, download_name=None):
        if not os.path.isfile(path):
            return self._send_json({"error": "not found"}, 404)
        size = os.path.getsize(path)
        start, end = 0, size - 1
        status = 200
        range_h = self.headers.get("Range")
        if range_h:
            rm = re.match(r"bytes=(\d*)-(\d*)", range_h)
            if rm:
                start = int(rm.group(1)) if rm.group(1) else 0
                end = int(rm.group(2)) if rm.group(2) else size - 1
                end = min(end, size - 1)
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if download_name:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{download_name}"')
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _send_bytes(self, data, content_type, download_name=None):
        size = len(data)
        start, end = 0, size - 1
        status = 200
        range_h = self.headers.get("Range")
        if range_h:
            rm = re.match(r"bytes=(\d*)-(\d*)", range_h)
            if rm:
                start = int(rm.group(1)) if rm.group(1) else 0
                end = int(rm.group(2)) if rm.group(2) else size - 1
                end = min(end, size - 1)
                status = 206
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if download_name:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{download_name}"')
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        self.wfile.write(data[start:end + 1])

    def _stream_film(self, record, download=False):
        key = storage.film_key(record["order_id"])
        path = storage.local_path(STORE, key)
        name = f"ReelOfLife-{record['order_id']}.mp4" if download else None
        if path is not None:
            return self._send_file(path, "video/mp4", download_name=name)
        data = STORE.get_bytes(key)
        if data is None:
            return self._send_json({"error": "film file missing"}, 404)
        return self._send_bytes(data, "video/mp4", download_name=name)

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            return None
        return self.rfile.read(length)

    def _read_json(self):
        body = self._read_body()
        if body is None:
            return None
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            return None

    def _read_form(self):
        body = self._read_body()
        if body is None:
            return {}
        parsed = parse_qs(body.decode("utf-8", "replace"))
        return {k: v[0] for k, v in parsed.items()}

    # ------------------------------------------------------ operator auth
    def _require_operator(self):
        """Gate for operator routes. Returns True when the request may
        proceed; otherwise sends the refusal and returns False.

        Fail closed: if OPERATOR_TOKEN is unset/empty the route refuses
        (503) — there is no default token and no open local mode. A
        missing or wrong token gets a generic 401. The comparison is
        constant-time and the token is never logged."""
        configured = (os.environ.get("OPERATOR_TOKEN") or "").strip()
        if not configured:
            self._drain_body()
            self._send_json({"error": "operator route not configured"}, 503)
            return False
        provided = ""
        auth = self.headers.get("Authorization") or ""
        scheme, _, value = auth.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            provided = value.strip()
        else:
            provided = (self.headers.get("X-Operator-Token") or "").strip()
        if not provided or not hmac.compare_digest(
                provided.encode("utf-8"), configured.encode("utf-8")):
            self._drain_body()
            self._send_json({"error": "unauthorized"}, 401)
            return False
        return True

    def _drain_body(self, limit=256 * 1024 * 1024):
        """Discard an unread request body (bounded) before refusing, so
        a client uploading a film with a wrong/missing token gets a
        clean 401/503 instead of a broken pipe mid-upload."""
        try:
            remaining = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        remaining = min(remaining, limit)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1024 * 256))
                if not chunk:
                    break
                remaining -= len(chunk)
        except Exception:
            pass

    # ------------------------------------------------------- film helpers
    def _film_record(self, token):
        oid = order_id_for_film_token(token)
        if not oid:
            return None
        record = storage.load_order(STORE, oid)
        if record is None or "film" not in record:
            return None
        return record

    def _save(self, record):
        storage.update_order(STORE, record)

    # ------------------------------------------------------------ GET
    def do_GET(self):
        path = self._route_path()
        if path in ("/", "/index.html"):
            return self._send_file(os.path.join(PUBLIC, "index.html"), "text/html; charset=utf-8")
        if path == "/privacy.html":
            return self._send_file(os.path.join(PUBLIC, "privacy.html"), "text/html; charset=utf-8")
        if path == "/terms.html":
            return self._send_file(os.path.join(PUBLIC, "terms.html"), "text/html; charset=utf-8")
        if path == "/health":
            return self._send_json({"ok": True, "service": "create-my-film",
                                    "storage_backend": STORE.name,
                                    "payments_provider": PROVIDER.name,
                                    "payments_mode": PROVIDER.mode})
        if path == "/api/songs":
            return self._send_json({"count": len(CATALOG), "songs": CATALOG})
        if path.startswith("/audio/"):
            fname = sanitize_filename(unquote(path[len("/audio/"):]))
            if fname not in SONGS:
                return self._send_json({"error": "unknown song file"}, 404)
            return self._send_file(os.path.join(AUDIO_DIR, fname), "audio/mpeg")
        if path.startswith("/api/orders/"):
            # Operator-only: the full record carries the film token,
            # share tokens, coupon code, and customer email. No
            # customer page reads this route.
            if not self._require_operator():
                return
            oid = path[len("/api/orders/"):].strip("/")
            if not re.fullmatch(ORDER_ID_RE, oid):
                return self._send_json({"error": "bad order id"}, 400)
            record = storage.load_order(STORE, oid)
            if record is None:
                return self._send_json({"error": "order not found"}, 404)
            return self._send_json(record)
        if path.startswith("/film/"):
            return self._get_film(path)
        if path.startswith("/s/"):
            return self._get_share(path)
        if path.startswith("/pay/stub/"):
            return self._get_stub_checkout(path)
        return self._send_json({"error": "not found"}, 404)

    def _get_film(self, path):
        rest = path[len("/film/"):]
        token, _, sub = rest.partition("/")
        record = self._film_record(token)
        if record is None:
            return self._send_json({"error": "film not found"}, 404)
        film = record["film"]
        if sub == "":
            return self._send_html(render_film_page(record, self._base()))
        if sub == "video":
            if film.get("status") != "ready":
                return self._send_json({"error": "film not ready"}, 404)
            if not is_paid(record):
                query = parse_qs(urlparse(self.path).query)
                sid = (query.get("s") or [None])[0]
                sessions = film.setdefault("watch_sessions", {})
                if sid and sid in sessions:
                    pass  # a play session already under way may finish
                elif film.get("watches_used", 0) >= WATCHES_ALLOWED:
                    return self._send_json(
                        {"error": "preview watches used",
                         "detail": "All 3 preview watches are used. "
                                   "Paying on the film page keeps the film."}, 403)
                elif sid:
                    sessions[sid] = {"max_progress": 0.0, "counted": False}
                    self._save(record)
            return self._stream_film(record)
        if sub == "download":
            if not is_paid(record):
                return self._send_json(
                    {"error": "download locked",
                     "detail": "Downloading opens once the film is paid for."}, 403)
            return self._stream_film(record, download=True)
        return self._send_json({"error": "not found"}, 404)

    def _get_share(self, path):
        rest = path[len("/s/"):]
        token, _, sub = rest.partition("/")
        oid = order_id_for_share_token(token)
        if not oid:
            return self._send_json({"error": "share not found"}, 404)
        record = storage.load_order(STORE, oid)
        if record is None or "film" not in record:
            return self._send_json({"error": "share not found"}, 404)
        share = next((s for s in record["film"].get("shares", [])
                      if s["token"] == token), None)
        if share is None:
            return self._send_json({"error": "share not found"}, 404)
        if sub == "":
            return self._send_html(render_share_page(record, share))
        if sub == "video":
            if share["status"] != "active":
                return self._send_json(
                    {"error": "share turned off",
                     "detail": "The film's owner turned this share link off."}, 410)
            return self._stream_film(record)
        return self._send_json({"error": "not found"}, 404)

    def _get_stub_checkout(self, path):
        session_id = path[len("/pay/stub/"):].strip("/")
        session = PROVIDER.retrieve_checkout(session_id) \
            if PROVIDER.name == "stub" else None
        if session is None:
            return self._send_json({"error": "checkout session not found"}, 404)
        record = storage.load_order(STORE, session["order_id"])
        token = record["film"]["token"] if record and "film" in record else ""
        amount = session["amount_total_cents"] / 100.0
        body = (
            "<p class=\"eyebrow\">Reel of Life · Test checkout</p>"
            "<h1>Test mode — no real charge</h1>"
            f"<p>Order {html.escape(session['order_id'])} · "
            f"{html.escape(record['lane']['name']) if record else ''} film</p>"
            f"<p class=\"price\">${amount:.2f}</p>"
            "<p class=\"lede\">This is the local stub checkout standing in for "
            "Stripe's test checkout page. Pressing the button simulates a "
            "successful test payment and delivers the same "
            "checkout.session.completed event a Stripe webhook would send.</p>"
            f"<form method=\"post\" action=\"/pay/stub/{session_id}/complete\">"
            f"<button class=\"btn solid\" type=\"submit\">Pay ${amount:.2f} (test)</button></form>"
            f"<p><a href=\"/film/{token}\">Back to my film</a></p>")
        return self._send_html(_page("Test checkout — Reel of Life", body))

    # ------------------------------------------------------------ POST
    def do_POST(self):
        path = self._route_path()
        if path == "/api/orders":
            return self._post_order()
        if path == "/api/payments/webhook":
            return self._post_webhook()
        if path == "/api/coupons/validate":
            return self._post_coupon_validate()
        m = re.fullmatch(r"/api/orders/(" + ORDER_ID_RE + r")/film-ready", path)
        if m:
            return self._post_film_ready(m.group(1))
        if path.startswith("/film/"):
            return self._post_film(path)
        m = re.fullmatch(r"/pay/stub/([^/]+)/complete", path)
        if m:
            return self._post_stub_complete(m.group(1))
        return self._send_json({"error": "not found"}, 404)

    # ------------------------------------------------------- order intake
    def _post_order(self):
        body = self._read_body()
        if body is None:
            return self._send_json({"error": "bad or oversized body"}, 413)
        try:
            fields, files = parse_multipart(body, self.headers.get("Content-Type", ""))
        except ValueError as e:
            return self._send_json({"error": str(e)}, 400)

        errors = []
        door = (fields.get("door") or "").strip()
        if door not in DOORS:
            errors.append("door must be 'director' or 'song'")
        lane_id = (fields.get("lane") or "").strip()
        if lane_id not in LANES:
            errors.append("lane must be 'classic' or 'living-memory'")
        name = (fields.get("customer_name") or "").strip()
        email = (fields.get("customer_email") or "").strip()
         sms_optin = (fields.get("sms_optin") or "").strip().lower() in {"true", "1", "on", "yes"}
        customer_phone = (fields.get("customer_phone") or "").strip()
        if not name:
            errors.append("customer_name is required")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            errors.append("a valid customer_email is required")
        

        song_pick = None
        song_source = "DIRECTOR"
        if door == "song":
            song_file = (fields.get("song_file") or "").strip()
            if song_file not in SONGS:
                errors.append("door 'song' requires a song_file from the Sound Lab catalog")
            else:
                s = SONGS[song_file]
                song_pick = {"title": s["title"], "file": s["file"],
                             "duration_seconds": s["duration_seconds"]}
                song_source = "CUSTOMER"
        # door == 'director': any submitted song_file is ignored by design;
        # the Director chooses. song_pick stays null, song_source DIRECTOR.

        photos = [f for f in files if f["field"] == "photos"]
        if not photos:
            errors.append("at least one photo is required")
        for p in photos:
            ext = os.path.splitext(p["filename"])[1].lower()
            if ext not in ALLOWED_PHOTO_EXTS:
                errors.append(f"unsupported photo type: {p['filename']}")
        if errors:
            return self._send_json({"error": "validation failed", "details": errors}, 422)

        # Optional thank-you coupon (the "Use my $5" button lands here
        # with the code prefilled; a typed code takes the same path).
        # Validated against the ordering email; a wrong or foreign code
        # gets Ken's gentle Oops line, never an accusation.
        coupon = None
        raw_code = (fields.get("coupon_code") or "").strip()
        if raw_code:
            coupon, message = coupons.validate_code(STORE, raw_code, email)
            if coupon is None:
                return self._send_json(
                    {"error": "validation failed", "details": [message]}, 422)

        order_id = new_order_id()
        photo_records = []
        photo_blobs = []
        used_names = set()
        for i, p in enumerate(photos, start=1):
            stored = sanitize_filename(p["filename"])
            if stored in used_names:
                stem, ext = os.path.splitext(stored)
                stored = f"{stem}_{i}{ext}"
            used_names.add(stored)
            photo_blobs.append((stored, p["data"]))
            photo_records.append({
                "original_name": p["filename"],
                "stored_name": stored,
                "bytes": len(p["data"]),
                "sha256": hashlib.sha256(p["data"]).hexdigest(),
            })

        lane = LANES[lane_id]
        record = {
            "order_id": order_id,
            "created_at": now_iso(),
            "status": "received_awaiting_payment_step",
            "door": door,
            "door_label": DOORS[door],
            "song_source": song_source,
            "song_pick": song_pick,
            "lane": lane,
            "customer": {"name": name, "email": email, "sms_optin": sms_optin, "customer_phone": customer_phone},
            "photo_count": len(photo_records),
            "photos": photo_records,
            "photos_dir": f"orders/{order_id}/photos",
            "storage_backend": STORE.name,
            "payment": {
                "status": "not_collected",
                "step": 3,
                "note": "Payment is collected in build-order step 3 (test mode first). No payment was taken by this flow.",
                "amount_due_usd": lane["price_usd"],
            },
        }
        if coupon is not None:
            coupons.attach_coupon(STORE, coupon, record)
        try:
            storage.save_order(STORE, record, photo_blobs)
        except Exception as e:
            return self._send_json(
                {"error": "order storage failed", "detail": f"{type(e).__name__}: {e}"}, 500)

        # Confirmation email: sends via Resend when configured, cleanly
        # no-ops otherwise. Either way the outcome is logged into the
        # order record, and an email failure never fails the order.
        email_result = mailer.send_order_confirmation(record)
        record["email"] = {"confirmation": email_result}
        try:
            storage.update_order(STORE, record)
        except Exception:
            pass  # the order itself is already durably saved

        summary = {
            "door": record["door_label"],
            "song": (song_pick["title"] if song_pick else "The Director will choose"),
            "lane": f"{lane['name']} — ${lane['price_usd']:.2f}",
            "photos": len(photo_records),
            "email": email,
        }
        if coupon is not None:
            summary["coupon_applied"] = True
            summary["amount_due"] = (f"${record['payment']['amount_due_usd']:.2f} "
                                     f"after your $5 thank-you coupon")
        return self._send_json({
            "ok": True,
            "order_id": order_id,
            "status": record["status"],
            "email_confirmation": email_result["status"],
            "summary": summary,
        }, 201)

    # --------------------------------------------------------- film-ready
    def _post_film_ready(self, order_id):
        """Operator route (the Director's side): attach the finished
        film to an order, open its private film page, and produce the
        one delivery alert. Requires OPERATOR_TOKEN (see
        _require_operator); checked before any order lookup so an
        unauthenticated caller learns nothing about the order."""
        if not self._require_operator():
            return
        record = storage.load_order(STORE, order_id)
        if record is None:
            return self._send_json({"error": "order not found"}, 404)
        body = self._read_body()
        if body is None:
            return self._send_json({"error": "bad or oversized body"}, 413)
        try:
            fields, files = parse_multipart(body, self.headers.get("Content-Type", ""))
        except ValueError as e:
            return self._send_json({"error": str(e)}, 400)
        film_files = [f for f in files if f["field"] == "film"]
        if not film_files:
            return self._send_json({"error": "a film file is required"}, 422)
        data = film_files[0]["data"]

        already = record.get("film", {}).get("status") == "ready"
        if "film" not in record:
            token = secrets.token_urlsafe(24)
            record["film"] = {
                "status": "ready",
                "token": token,
                "ready_at": now_iso(),
                "watches_used": 0,
                "watches_allowed": WATCHES_ALLOWED,
                "watch_sessions": {},
                "happiness": {"signal": "none", "loved_at": None},
                "change_requests": [],
                "shares": [],
                "delivery": None,
            }
            register_film_token(token, order_id)
        record["film"]["file"] = {
            "stored_name": "film.mp4",
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        record["film"]["status"] = "ready"
        STORE.put_bytes(storage.film_key(order_id), data,
                        content_type="video/mp4")
        record["status"] = "film_ready_awaiting_payment"

        film_url = f"{self._base()}/film/{record['film']['token']}"
        if not already:
            # The ONE delivery alert: says only the film is ready, with
            # the private link. Produced and logged; locally not sent.
            record["film"]["delivery"] = {
                "alert": notify.produce_delivery_alert(record, film_url),
                "film_url": film_url,
                "produced_at": now_iso(),
            }
        self._save(record)
        return self._send_json({
            "ok": True,
            "order_id": order_id,
            "film_url": film_url,
            "delivery_alert": ("already_produced" if already
                               else record["film"]["delivery"]["alert"]["email"]["status"]),
        })

    # ------------------------------------------------------------ webhook
    def _post_webhook(self):
        body = self._read_body()
        if body is None:
            return self._send_json({"error": "bad body"}, 400)
        try:
            event = PROVIDER.construct_event(
                body, self.headers.get("Stripe-Signature", ""))
        except payments.PaymentError as e:
            return self._send_json({"error": str(e)}, 400)
        if event.get("type") == "checkout.session.completed":
            result = self._apply_payment_event(event)
            if result is None:
                return self._send_json({"error": "unknown order in event"}, 400)
            return self._send_json({"received": True, "order_id": result})
        return self._send_json({"received": True, "ignored": event.get("type")})

    def _apply_payment_event(self, event):
        """The single place a completed checkout flips an order to paid
        — used by the webhook route, so the stub and real Stripe test
        events take the identical path."""
        obj = (event.get("data") or {}).get("object") or {}
        order_id = (obj.get("order_id")
                    or (obj.get("metadata") or {}).get("order_id")
                    or obj.get("client_reference_id"))
        if not order_id or not re.fullmatch(ORDER_ID_RE, str(order_id)):
            return None
        record = storage.load_order(STORE, order_id)
        if record is None:
            return None
        if is_paid(record):
            return order_id  # idempotent: duplicate deliveries are fine
        amount_cents = obj.get("amount_total_cents", obj.get("amount_total"))
        record["payment"].update({
            "status": "paid",
            "mode": "test",
            "provider": PROVIDER.name,
            "checkout_session_id": obj.get("id"),
            "amount_paid_usd": (round(amount_cents / 100.0, 2)
                                if amount_cents is not None
                                else record["payment"]["amount_due_usd"]),
            "paid_at": now_iso(),
            "event_id": event.get("id"),
        })
        record["status"] = "paid"
        coupons.redeem_coupon_for_order(STORE, record)
        self._save(record)
        return order_id

    # -------------------------------------------------------- stub pay page
    def _post_stub_complete(self, session_id):
        if PROVIDER.name != "stub":
            return self._send_json({"error": "stub checkout not active"}, 404)
        try:
            event = PROVIDER.complete_stub_checkout(session_id)
        except payments.PaymentError as e:
            return self._send_json({"error": str(e)}, 400)
        # Deliver the event through the real webhook route, exactly as
        # Stripe would — the order-side transition is the webhook's.
        req = urllib.request.Request(
            f"{self._base()}/api/payments/webhook",
            data=json.dumps(event).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read()
        except Exception as e:
            return self._send_json(
                {"error": "webhook delivery failed",
                 "detail": f"{type(e).__name__}: {e}"}, 502)
        session = PROVIDER.retrieve_checkout(session_id)
        record = storage.load_order(STORE, session["order_id"])
        token = record["film"]["token"] if record and "film" in record else ""
        return self._redirect(f"/film/{token}?paid=1")

    # --------------------------------------------------------- film posts
    def _post_film(self, path):
        rest = path[len("/film/"):]
        token, _, sub = rest.partition("/")
        record = self._film_record(token)
        if record is None:
            return self._send_json({"error": "film not found"}, 404)
        film = record["film"]
        film_url = f"/film/{token}"

        if sub == "watch-progress":
            payload = self._read_json() or {}
            sid = str(payload.get("session") or "")[:80]
            try:
                progress = float(payload.get("progress") or 0)
            except (TypeError, ValueError):
                progress = 0.0
            if not sid:
                return self._send_json({"error": "session required"}, 400)
            sessions = film.setdefault("watch_sessions", {})
            sess = sessions.setdefault(sid, {"max_progress": 0.0, "counted": False})
            sess["max_progress"] = max(sess["max_progress"], min(progress, 1.0))
            if (not is_paid(record) and not sess["counted"]
                    and sess["max_progress"] >= FULL_WATCH_FRACTION):
                sess["counted"] = True
                film["watches_used"] = film.get("watches_used", 0) + 1
            self._save(record)
            return self._send_json({
                "ok": True,
                "watches_used": film.get("watches_used", 0),
                "watches_left": max(0, WATCHES_ALLOWED - film.get("watches_used", 0)),
                "paid": is_paid(record),
            })

        if sub == "pay":
            if is_paid(record):
                return self._send_json({"error": "already paid"}, 400)
            try:
                session = PROVIDER.create_checkout(
                    record,
                    success_url=f"{self._base()}{film_url}?paid=1",
                    cancel_url=f"{self._base()}{film_url}")
            except payments.PaymentError as e:
                print(f"pay: checkout creation failed for "
                      f"{record['order_id']}: {e}", flush=True)
                return self._send_json({"error": str(e)}, 502)
            record["payment"]["checkout_session_id"] = session["id"]
            record["payment"]["provider"] = PROVIDER.name
            self._save(record)
            return self._redirect(session["url"])

        if sub == "apply-waiting-coupon":
            waiting = coupons.waiting_coupon(
                STORE, record["customer"]["email"],
                exclude_order_id=record["order_id"])
            if waiting is not None and not record["payment"].get("discount_usd"):
                coupons.attach_coupon(STORE, waiting, record)
                self._save(record)
            return self._redirect(film_url)

        if sub == "apply-code":
            form = self._read_form()
            coupon, message = coupons.validate_code(
                STORE, form.get("code", ""), record["customer"]["email"])
            if coupon is None:
                film["code_entry_message"] = message
            else:
                coupons.attach_coupon(STORE, coupon, record)
                film["code_entry_message"] = (
                    f"Your $5 thank-you coupon is applied — "
                    f"${record['payment']['amount_due_usd']:.2f} is due.")
            self._save(record)
            return self._redirect(film_url)

        if sub == "love":
            happiness = film.setdefault(
                "happiness", {"signal": "none", "loved_at": None})
            if happiness.get("signal") != "loved":
                happiness["signal"] = "loved"
                happiness["loved_at"] = now_iso()
                coupon = coupons.issue_coupon(STORE, record)
                record["coupon_issued"] = {
                    "code": coupon["code"],
                    "amount_usd": coupon["amount_usd"],
                    "issued_at": coupon["issued_at"],
                    "expires_at": coupon["expires_at"],
                }
                # The thank-you: same wording on the page, in text, and
                # in email. Produced and logged; locally not sent.
                film["thank_you"] = notify.produce_thank_you(
                    record, coupon,
                    coupons.good_through_label(coupon["expires_at"]),
                    f"{self._base()}/?coupon={coupon['code']}")
                self._save(record)
            return self._redirect(film_url)

        if sub == "change-request":
            form = self._read_form()
            text = (form.get("text") or "").strip()
            if not text:
                return self._send_json({"error": "a note is required"}, 422)
            film.setdefault("change_requests", []).append(
                {"at": now_iso(), "text": text})
            happiness = film.setdefault(
                "happiness", {"signal": "none", "loved_at": None})
            if happiness.get("signal") != "loved":
                happiness["signal"] = "change_requested"
            self._save(record)
            return self._redirect(film_url)

        if sub == "share":
            if not is_paid(record):
                return self._send_json(
                    {"error": "sharing locked",
                     "detail": "Sharing opens once the film is paid for."}, 403)
            share_token = secrets.token_urlsafe(18)
            film.setdefault("shares", []).append({
                "token": share_token,
                "created_at": now_iso(),
                "status": "active",
                "revoked_at": None,
            })
            register_share_token(share_token, record["order_id"])
            self._save(record)
            return self._redirect(film_url)

        m = re.fullmatch(r"share/([^/]+)/revoke", sub)
        if m:
            share = next((s for s in film.get("shares", [])
                          if s["token"] == m.group(1)), None)
            if share is None:
                return self._send_json({"error": "share not found"}, 404)
            share["status"] = "revoked"
            share["revoked_at"] = now_iso()
            self._save(record)
            return self._redirect(film_url)

        return self._send_json({"error": "not found"}, 404)

    # ------------------------------------------------------ coupon check
    def _post_coupon_validate(self):
        payload = self._read_json() or {}
        coupon, message = coupons.validate_code(
            STORE, payload.get("code", ""), payload.get("email", ""))
        if coupon is None:
            return self._send_json({"ok": False, "message": message})
        return self._send_json({
            "ok": True,
            "message": None,
            "amount_usd": coupon["amount_usd"],
            "good_through": coupons.good_through_label(coupon["expires_at"]),
        })


def main():
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8791"))
    print(f"create-my-film server on {host}:{port} (storage: {STORE.name}, "
          f"payments: {PROVIDER.name}/{PROVIDER.mode})", file=sys.stderr)
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
