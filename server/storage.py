#!/usr/bin/env python3
"""
Order storage for the Create My Film server — one small interface, two
implementations, standard library only.

Interface (object-store shaped, keys are slash-separated strings):

    put_bytes(key, data: bytes, content_type=None)
    get_bytes(key) -> bytes | None
    exists(key) -> bool

Order layout is identical in both stores (Ken's Step 2 layout, unchanged):

    orders/<ORDER_ID>/order.json
    orders/<ORDER_ID>/photos/<stored photo files, byte-intact>

Implementations:

- LocalFolderStore — the original Step 2 behavior: keys map to files under
  a root folder. Default for local proof; behavior unchanged.
- SpacesStore — DigitalOcean Spaces (S3-compatible) via hand-rolled AWS
  Signature V4 signing (hmac/hashlib) and urllib. No boto3, no dependencies.
  Configured purely by environment variables:
      SPACES_ENDPOINT      e.g. nyc3.digitaloceanspaces.com
                           (or https://nyc3.digitaloceanspaces.com)
      SPACES_BUCKET        bucket name
      SPACES_ACCESS_KEY    Spaces access key
      SPACES_SECRET_KEY    Spaces secret key
      SPACES_REGION        signing region (default "us-east-1"; Spaces
                           accepts this for its datacenter endpoints)

Selection: STORAGE_BACKEND=local (default) or =spaces, via make_store().
"""
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import quote, urlparse


# --------------------------------------------------------------------------
# AWS Signature V4 (generic; used with service "s3" for Spaces)
# --------------------------------------------------------------------------
def _hmac_sha256(key_bytes, msg):
    return hmac.new(key_bytes, msg.encode("utf-8"), hashlib.sha256).digest()


def derive_signing_key(secret_key, date_stamp, region, service):
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def canonical_query_string(query):
    """Sort and encode a raw query string per SigV4 rules."""
    if not query:
        return ""
    pairs = []
    for part in query.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
        else:
            k, v = part, ""
        pairs.append((quote(k, safe=""), quote(v, safe="")))
    pairs.sort()
    return "&".join(f"{k}={v}" for k, v in pairs)


def build_canonical_request(method, canonical_uri, canonical_qs, headers, payload_hash):
    """headers: dict with lowercase names. Returns (canonical_request, signed_headers)."""
    names = sorted(headers)
    canon_headers = "".join(f"{n}:{str(headers[n]).strip()}\n" for n in names)
    signed_headers = ";".join(names)
    canonical_request = "\n".join(
        [method, canonical_uri, canonical_qs, canon_headers, signed_headers, payload_hash]
    )
    return canonical_request, signed_headers


def sign_request(method, url, body, access_key, secret_key, region, service,
                 extra_headers=None, now=None):
    """Return the full header dict to send for a SigV4-signed request.

    `now` is injectable for testing against published AWS test vectors.
    """
    parsed = urlparse(url)
    now = now or datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body or b"").hexdigest()

    headers = {"host": parsed.netloc, "x-amz-date": amz_date}
    if service == "s3":
        # S3 (and Spaces) require the payload hash as a signed header.
        headers["x-amz-content-sha256"] = payload_hash
    if extra_headers:
        for k, v in extra_headers.items():
            headers[k.lower()] = v

    canonical_uri = quote(parsed.path or "/", safe="/~")
    canonical_qs = canonical_query_string(parsed.query)
    canonical_request, signed_headers = build_canonical_request(
        method, canonical_uri, canonical_qs, headers, payload_hash)

    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signing_key = derive_signing_key(secret_key, date_stamp, region, service)
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"),
                         hashlib.sha256).hexdigest()

    out = dict(headers)
    out["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return out


# --------------------------------------------------------------------------
# Local folder store (original Step 2 behavior)
# --------------------------------------------------------------------------
class LocalFolderStore:
    """Keys map to files under <root>/ — the root is the folder that
    HOLDS orders/ (for the server package, the server folder itself),
    so the on-disk layout is exactly the original Step 2 layout:
    <root>/orders/<ORDER_ID>/order.json + photos/."""

    name = "local"

    def __init__(self, root):
        self.root = os.path.abspath(root)

    def _path(self, key):
        parts = [p for p in key.split("/") if p not in ("", ".", "..")]
        return os.path.join(self.root, *parts)

    def put_bytes(self, key, data, content_type=None):
        path = self._path(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def get_bytes(self, key):
        path = self._path(key)
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as f:
            return f.read()

    def exists(self, key):
        return os.path.isfile(self._path(key))


# --------------------------------------------------------------------------
# DigitalOcean Spaces store (S3-compatible, SigV4, stdlib only)
# --------------------------------------------------------------------------
class SpacesStore:
    name = "spaces"

    def __init__(self, endpoint, bucket, access_key, secret_key, region="us-east-1"):
        endpoint = endpoint.strip()
        if "://" not in endpoint:
            endpoint = "https://" + endpoint
        self.endpoint_host = urlparse(endpoint).netloc
        self.bucket = bucket
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region

    def _url(self, key):
        # Virtual-hosted style: https://<bucket>.<endpoint>/<key>
        encoded = quote(key, safe="/~")
        return f"https://{self.bucket}.{self.endpoint_host}/{encoded}"

    def _request(self, method, key, data=None, content_type=None):
        body = data or b""
        extra = {}
        if content_type:
            extra["content-type"] = content_type
        headers = sign_request(method, self._url(key), body,
                               self.access_key, self.secret_key,
                               self.region, "s3", extra_headers=extra)
        req = urllib.request.Request(self._url(key), data=(body if method in ("PUT", "POST") else None),
                                     method=method, headers=headers)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read() if hasattr(e, "read") else b""

    def put_bytes(self, key, data, content_type=None):
        status, body = self._request("PUT", key, data=data,
                                     content_type=content_type or "application/octet-stream")
        if status not in (200, 201, 204):
            raise IOError(f"Spaces PUT {key} failed: HTTP {status}: {body[:200]!r}")

    def get_bytes(self, key):
        status, body = self._request("GET", key)
        if status == 404:
            return None
        if status != 200:
            raise IOError(f"Spaces GET {key} failed: HTTP {status}: {body[:200]!r}")
        return body

    def exists(self, key):
        status, _ = self._request("HEAD", key)
        return status == 200


# --------------------------------------------------------------------------
# Order-level helpers (same layout in every store)
# --------------------------------------------------------------------------
def order_key(order_id):
    return f"orders/{order_id}/order.json"


def photo_key(order_id, stored_name):
    return f"orders/{order_id}/photos/{stored_name}"


def film_key(order_id):
    return f"orders/{order_id}/film/film.mp4"


def local_path(store, key):
    """Absolute filesystem path for a key when the store is the local
    folder store (so the server can stream large films from disk with
    range support); None for object stores, where callers fall back to
    get_bytes."""
    if isinstance(store, LocalFolderStore):
        return store._path(key)
    return None


def save_order(store, record, photos):
    """photos: list of (stored_name, bytes). order.json is written LAST —
    its presence is the commit marker for a complete order."""
    oid = record["order_id"]
    for stored_name, data in photos:
        store.put_bytes(photo_key(oid, stored_name), data)
    store.put_bytes(order_key(oid),
                    json.dumps(record, indent=2).encode("utf-8"),
                    content_type="application/json")


def update_order(store, record):
    store.put_bytes(order_key(record["order_id"]),
                    json.dumps(record, indent=2).encode("utf-8"),
                    content_type="application/json")


def load_order(store, order_id):
    raw = store.get_bytes(order_key(order_id))
    if raw is None:
        return None
    return json.loads(raw.decode("utf-8"))


def make_store(base_dir):
    """Pick the store from the environment. Local is the default so the
    proven Step 2 behavior is what runs unless Spaces is configured."""
    backend = (os.environ.get("STORAGE_BACKEND") or "local").strip().lower()
    if backend == "spaces":
        missing = [v for v in ("SPACES_ENDPOINT", "SPACES_BUCKET",
                               "SPACES_ACCESS_KEY", "SPACES_SECRET_KEY")
                   if not os.environ.get(v)]
        if missing:
            raise RuntimeError(
                "STORAGE_BACKEND=spaces but missing env vars: " + ", ".join(missing))
        return SpacesStore(
            endpoint=os.environ["SPACES_ENDPOINT"],
            bucket=os.environ["SPACES_BUCKET"],
            access_key=os.environ["SPACES_ACCESS_KEY"],
            secret_key=os.environ["SPACES_SECRET_KEY"],
            region=os.environ.get("SPACES_REGION", "us-east-1"),
        )
    # Local: the root is the folder that holds orders/ — ORDERS_ROOT if
    # set, else the server folder itself (orders land in ./orders,
    # exactly the Step 2 layout).
    root = os.environ.get("ORDERS_ROOT") or base_dir
    return LocalFolderStore(root)
