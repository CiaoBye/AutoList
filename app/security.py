import hashlib
import hmac
import os
import re
import time
from typing import Any
from urllib.parse import unquote_plus, urlparse

SENSITIVE_ASSIGNMENT = re.compile(r"(?i)([\"']?\b(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|cookie|passkey|authorization|password|passwd|secret)\b[\"']?\s*[:=]\s*)([\"']?)([^\s,&}\]#\"']+|[^\"']+)(\2)")
BEARER_TOKEN = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]+")
COOKIECLOUD_KEY_PATH = re.compile(r"(?i)(/get/)[A-Za-z0-9_\-]{5,128}")
URL_USERINFO = re.compile(r"(?i)(https?://)([^/@\s]+)@")
SENSITIVE_HEADER_LINE = re.compile(r"(?im)^(\s*(?:Authorization|Cookie|Set-Cookie)\s*:\s*).+$")
DIAGNOSTIC_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
URL_QUERY_PARAM = re.compile(r"([?&])([^=&#?]+)=([^&#]*)")
SENSITIVE_QUERY_KEY = re.compile(r"(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|cookie|passkey|authorization|password|passwd|secret|key)", re.I)
MEDIA_SIGNATURE_TTL_SECONDS = 5 * 60
MEDIA_PATH = re.compile(r"^/api/(?:sites/\d+/icon|playlist-items/\d+/(?:poster|tmdb-poster|fanart-poster|backdrop)|downloads/[0-9a-f]{40}/poster)$")


def sanitize_sensitive_text(value: Any, limit: int = 500) -> str:
    text = COOKIECLOUD_KEY_PATH.sub(r"\1***", str(value or ""))
    text = URL_USERINFO.sub(lambda m: f"{m.group(1)}***:***@" if ":" in m.group(2) else f"{m.group(1)}***@", text)
    text = DIAGNOSTIC_URL.sub(lambda m: URL_QUERY_PARAM.sub(lambda p: f"{p.group(1)}{p.group(2)}=***" if SENSITIVE_QUERY_KEY.fullmatch(unquote_plus(p.group(2)).strip()) else p.group(0), m.group(0)), text)
    text = SENSITIVE_HEADER_LINE.sub(r"\1***", BEARER_TOKEN.sub(r"\1***", text))
    return SENSITIVE_ASSIGNMENT.sub(lambda m: f"{m.group(1)}{m.group(2) or ''}***{m.group(2) or ''}", text)[:limit]


def safe_error(exc: Exception, limit: int = 500) -> str:
    return sanitize_sensitive_text(str(exc) or type(exc).__name__, limit)


def token_matches(provided: str | None, expected: str | None) -> bool:
    left, right = str(provided or "").encode("utf-8"), str(expected or "").encode("utf-8")
    return bool(left and right) and hmac.compare_digest(hashlib.sha256(left).digest(), hashlib.sha256(right).digest())


def extract_access_token(authorization: str | None, header_token: str | None = None) -> str:
    if header_token and header_token.strip():
        return header_token.strip()
    auth = str(authorization or "").strip()
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


def is_signed_media_path(path: str) -> bool:
    return bool(MEDIA_PATH.fullmatch(str(path or "")))


def _media_signature_value(path: str, expires_at: int) -> str:
    token = os.getenv("AUTOLIST_ACCESS_TOKEN", "").strip()
    return hmac.new(token.encode("utf-8"), f"{path}\n{expires_at}".encode("utf-8"), hashlib.sha256).hexdigest()


def signed_media_url(path: str, now: int | None = None) -> str:
    if not os.getenv("AUTOLIST_ACCESS_TOKEN", "").strip():
        return path
    expires_at = int(now if now is not None else time.time()) + MEDIA_SIGNATURE_TTL_SECONDS
    sig = _media_signature_value(urlparse(path).path or str(path), expires_at)
    return f"{path}{'&' if '?' in path else '?'}expires={expires_at}&signature={sig}"


def media_signature_matches(path: str, expires: str | None, signature: str | None, now: int | None = None) -> bool:
    if not os.getenv("AUTOLIST_ACCESS_TOKEN", "").strip() or not is_signed_media_path(path):
        return False
    try:
        expires_at = int(str(expires or ""))
    except (TypeError, ValueError):
        return False
    cur = int(time.time() if now is None else now)
    return cur <= expires_at <= cur + MEDIA_SIGNATURE_TTL_SECONDS + 30 and hmac.compare_digest(_media_signature_value(path, expires_at), str(signature or ""))
