"""Server-side email verification for the partner portal."""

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

from .partner_mail import send_access_code

CODE_TTL = 600
RESEND_DELAY = 60
MAX_ATTEMPTS = 5
SESSION_TTL = 30 * 24 * 60 * 60

# The checks and writes run together, including when requests reach different
# instances of the serverless function.
ISSUE = """
if not redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3], 'NX') then
  return 0
end
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[4])
redis.call('DEL', KEYS[3])
return 1
"""

VERIFY = """
local digest = redis.call('GET', KEYS[1])
if not digest then return 0 end
if digest ~= ARGV[1] then
  local attempts = redis.call('INCR', KEYS[2])
  if attempts == 1 then
    redis.call('EXPIRE', KEYS[2], redis.call('TTL', KEYS[1]) + 1)
  end
  if attempts >= tonumber(ARGV[2]) then redis.call('DEL', KEYS[1], KEYS[2]) end
  return 0
end
redis.call('SET', KEYS[3], ARGV[3], 'EX', ARGV[4])
redis.call('DEL', KEYS[1], KEYS[2])
return 1
"""

CANCEL = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1], KEYS[2])
end
return 1
"""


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


def storage_keys(email):
    base = "castelo:partner:" + digest("email:" + email)
    return base + ":cooldown", base + ":code", base + ":attempts"


def request_code(email):
    """Report whether a code was sent, recently requested, or the address is unregistered."""
    email = normalize(email)
    audit_event(email, "code_requested")
    if not allowed(email):
        audit_event(email, "email_not_registered")
        return "unregistered"
    cooldown, code_key, attempts = storage_keys(email)
    code = f"{secrets.randbelow(1_000_000):06d}"
    code_digest = digest(f"code:{email}:{code}")
    if not redis("EVAL", ISSUE, 3, cooldown, code_key, attempts,
                 code_digest, code_digest, RESEND_DELAY, CODE_TTL):
        audit_event(email, "code_request_throttled")
        return "recent"
    try:
        send_access_code(email, code)
    except Exception as error:
        audit_event(email, "email_submission_failed", type(error).__name__)
        redis("EVAL", CANCEL, 2, cooldown, code_key, code_digest)
        raise
    audit_event(email, "email_accepted_by_smtp")
    return "sent"


def session_key(token):
    return "castelo:session:" + hashlib.sha256(token.encode()).hexdigest()


def verify_code(email, code):
    """Consume the code and create a session in the same Redis operation."""
    email = normalize(email)
    if not allowed(email) or not re.fullmatch(r"[0-9]{6}", code):
        audit_event(email, "code_rejected")
        return None
    _, code_key, attempts = storage_keys(email)
    token = secrets.token_urlsafe(32)
    verified = redis("EVAL", VERIFY, 3, code_key, attempts, session_key(token),
                     digest(f"code:{email}:{code}"), MAX_ATTEMPTS, email, SESSION_TTL)
    audit_event(email, "login_verified" if verified else "code_rejected")
    return token if verified else None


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
        redis("DEL", session_key(token))
        if email:
            audit_event(email, "signed_out")
