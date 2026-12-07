from __future__ import annotations
import base64
import hashlib
import json
from typing import Any
from Crypto.Cipher import AES  # nosec B413
from Crypto.Util.Padding import unpad  # nosec B413
IGNORED_COOKIES = {"CookieAutoDeleteBrowsingDataCleanup", "CookieAutoDeleteCleaningDiscarded"}
def decrypt_cookiecloud(uuid: str, password: str, encrypted: str, crypto_type: str = "legacy") -> dict[str, Any]:
    key = hashlib.md5(f"{uuid}-{password}".encode(), usedforsecurity=False).hexdigest()[:16].encode()
    raw = base64.b64decode(encrypted)
    if crypto_type == "aes-128-cbc-fixed":
        plaintext = unpad(AES.new(key, AES.MODE_CBC, b"\0" * 16).decrypt(raw), AES.block_size)
    else:
        if not raw.startswith(b"Salted__") or len(raw) < 32:
            raise ValueError("CookieCloud 密文格式无效")
        salt, ct, mat, prev = raw[8:16], raw[16:], b"", b""
        while len(mat) < 48:
            prev = hashlib.md5(prev + key + salt, usedforsecurity=False).digest()
            mat += prev
        plaintext = unpad(AES.new(mat[:32], AES.MODE_CBC, mat[32:48]).decrypt(ct), AES.block_size)
    payload = json.loads(plaintext.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("CookieCloud 解密结果无效")
    return payload
def normalize_domain(value: str) -> str:
    return str(value or "").strip().lower().lstrip(".").split(":", 1)[0]
def cookie_groups(payload: dict[str, Any]) -> dict[str, str]:
    source = payload.get("cookie_data") if isinstance(payload.get("cookie_data"), dict) else payload
    grouped: dict[str, list[dict[str, Any]]] = {}
    for src_domain, cookies in source.items():
        if isinstance(cookies, list):
            for c in cookies:
                if isinstance(c, dict) and (dom := normalize_domain(c.get("domain") or src_domain)):
                    grouped.setdefault(dom, []).append(c)
    result: dict[str, str] = {}
    for domain, cookies in grouped.items():
        vals = [f"{i['name']}={i['value']}" for i in cookies if i.get("name") and i.get("value") is not None and i.get("name") not in IGNORED_COOKIES]
        if vals and any(not v.startswith("cf_clearance=") for v in vals):
            result[domain] = "; ".join(vals)
    return result
def cookie_for_host(groups: dict[str, str], host: str) -> tuple[str, str] | None:
    norm = normalize_domain(host)
    matches = [(d, v) for d, v in groups.items() if norm == d or norm.endswith(f".{d}")]
    return max(matches, key=lambda i: len(i[0])) if matches else None
