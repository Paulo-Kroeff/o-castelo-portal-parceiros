"""Server-side allowlisted email access and private access history."""

import hashlib
import hmac
import json
import os
import logging
import time
from datetime import datetime, timezone
import re
import secrets
from urllib.request import Request, urlopen


SESSION_TTL = 30 * 24 * 60 * 60


def redis(*command):
    endpoint = (os.environ.get("KV_REST_API_URL")
                or os.environ["UPSTASH_REDIS_REST_URL"]).rstrip("/")
    token = os.environ.get("KV_REST_API_TOKEN") or os.environ["UPSTASH_REDIS_REST_TOKEN"]
    if not endpoint.startswith("https://"):
        raise ValueError("Redis endpoint must use HTTPS")
    request = Request(
        endpoint,
        data=json.dumps(command).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urlopen(request, timeout=5) as response:
        payload = json.load(response)
    if "error" in payload:
        raise RuntimeError("Partner access storage is unavailable")
    return payload["result"]


AUDIT_KEY = "castelo:audit:access:v1"
AUDIT_DAYS = 90
AUDIT_LIMIT = 10000
AUDIT_WRITE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[3])
redis.call('ZADD', KEYS[1], ARGV[1], ARGV[2])
redis.call('ZREMRANGEBYRANK', KEYS[1], 0, -10001)
redis.call('EXPIRE', KEYS[1], ARGV[4])
return 1
"""


def audit_event(email, event, detail=""):
    """Private history: never include codes, tokens, cookies or SMTP messages."""
    now = time.time()
    record = {"id": secrets.token_hex(8),
              "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
              "email": normalize(email)[:254], "event": event, "detail": detail}
    try:
        redis("EVAL", AUDIT_WRITE, 1, AUDIT_KEY, now,
              json.dumps(record, ensure_ascii=False), now - AUDIT_DAYS * 86400,
              AUDIT_DAYS * 86400)
        print("partner_access_audit " + json.dumps(record, ensure_ascii=False), flush=True)
    except Exception as error:
        # Access must remain available when only history storage fails.
        logging.error("Partner audit persistence failed: %s", type(error).__name__)


def audit_admin(email):
    admins = os.environ.get("PARTNER_AUDIT_ADMIN_EMAILS", "paulosskroeff@gmail.com")
    return bool(email) and normalize(email) in {normalize(e) for e in admins.split(",")}


def audit_records():
    values = redis("ZREVRANGEBYSCORE", AUDIT_KEY, "+inf",
                   time.time() - AUDIT_DAYS * 86400, "LIMIT", 0, AUDIT_LIMIT)
    return [json.loads(value) for value in values]


def normalize(email):
    return email.strip().lower()


def allowed(email):
    configured = os.environ.get("PARTNER_ALLOWED_EMAILS", "")
    return bool(email) and email in {normalize(item) for item in configured.split(",")}


def digest(value):
    key = os.environ["PARTNER_AUTH_SECRET"].encode()
    if len(key) < 32:
        raise RuntimeError("Invalid partner access secret")
    return hmac.digest(key, value.encode(), "sha256").hex()


def session_key(token):
    return "castelo:session:" + hashlib.sha256(token.encode()).hexdigest()


def enter_with_email(email):
    """Allowlist access requested by Paulo; this does not verify email ownership."""
    email = normalize(email)
    if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or not allowed(email):
        audit_event(email, "email_not_registered")
        return None
    token = secrets.token_urlsafe(32)
    redis("EVAL", """
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
redis.call('SET', KEYS[2], '1', 'EX', ARGV[3])
return 1
""", 2, session_key(token), session_key(token) + ":email-only",
          email, SESSION_TTL, SESSION_TTL + 3600)
    audit_event(email, "login_email_only")
    return token


def audit_admin_session(email, token):
    # A typed admin address must never grant access to private access history.
    return audit_admin(email) and not redis("EXISTS", session_key(token) + ":email-only")


def session_email(token, *, renew=False):
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return None
    key = session_key(token)
    email = redis("GET", key)
    if not email or not allowed(email):
        return None
    if renew and not redis("EXPIRE", key, SESSION_TTL):
        return None
    if renew:
        redis("EXPIRE", key + ":email-only", SESSION_TTL + 3600)
        try:
            # One return event per email/hour; routine asset requests are excluded.
            if redis("SET", "castelo:audit:return:" + digest("email:" + email),
                     "1", "EX", 3600, "NX"):
                audit_event(email, "session_return")
        except Exception as error:
            logging.error("Partner return audit failed: %s", type(error).__name__)
    return email


def sign_out(token):
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        email = redis("GET", session_key(token))
        redis("DEL", session_key(token), session_key(token) + ":email-only")
        if email:
            audit_event(email, "signed_out")
