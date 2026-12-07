"""候选下载上下文：AES-GCM 加密存数据库，密钥单独 0600 存放于 candidate-context.key。"""
from __future__ import annotations
import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator, MutableMapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from Crypto.Cipher import AES
from .config import settings
CONTEXT_TTL = timedelta(days=7)
KEY_FILE = "candidate-context.key"
TRANSIENT_TORRENT_FIELDS = ("site_cookie",)
_key_cache: tuple[str, int, int, bytes, str] | None = None
def _now() -> datetime:
    return datetime.now(timezone.utc)
def _load_key(path: Path) -> tuple[bytes, str]:
    global _key_cache
    raw, st = path.read_bytes(), path.stat()
    kid = hashlib.sha256(raw).hexdigest()[:16]
    _key_cache = (str(path), st.st_mtime_ns, st.st_size, raw, kid)
    return raw, kid
def _key_and_id() -> tuple[bytes, str]:
    path = Path(settings.data_dir) / KEY_FILE
    try:
        st = path.stat()
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return _load_key(path)
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(os.urandom(32))
        return _load_key(path)
    if (st.st_mode & 0o777) != 0o600:
        path.chmod(0o600)
        st = path.stat()
    if (c := _key_cache) and c[0] == str(path) and c[1] == st.st_mtime_ns and c[2] == st.st_size:
        return c[3], c[4]
    return _load_key(path)
def _key() -> bytes:
    return _key_and_id()[0]
def _key_id() -> str:
    return _key_and_id()[1]
def _encrypt(value: dict[str, Any]) -> bytes:
    cipher = AES.new(_key(), AES.MODE_GCM)
    ct, tag = cipher.encrypt_and_digest(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    return cipher.nonce + tag + ct
def _decrypt(payload: bytes) -> dict[str, Any] | None:
    try:
        val = json.loads(AES.new(_key(), AES.MODE_GCM, nonce=payload[:16]).decrypt_and_verify(payload[32:], payload[16:32]).decode("utf-8"))
    except (ValueError, KeyError, json.JSONDecodeError):
        return None
    return val if isinstance(val, dict) else None
def _connect() -> sqlite3.Connection:
    from .database import connect
    return connect()
class CandidateContexts(MutableMapping[str, dict[str, Any]]):
    def __getitem__(self, candidate_id: str) -> dict[str, Any]:
        with _connect() as conn:
            row = conn.execute("SELECT payload FROM candidate_contexts WHERE candidate_id=? AND expires_at>? AND key_id=?", (candidate_id, _now().isoformat(), _key_id())).fetchone()
        value = _decrypt(bytes(row["payload"])) if row else None
        if value is None:
            raise KeyError(candidate_id)
        return value
    def __setitem__(self, candidate_id: str, value: dict[str, Any]) -> None:
        stored = dict(value)
        if isinstance(stored.get("torrent"), dict):
            stored["torrent"] = {k: v for k, v in stored["torrent"].items() if k not in TRANSIENT_TORRENT_FIELDS}
        now = _now()
        with _connect() as conn:
            conn.execute(
                "INSERT INTO candidate_contexts(candidate_id,payload,key_id,created_at,expires_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(candidate_id) DO UPDATE SET payload=excluded.payload,key_id=excluded.key_id,created_at=excluded.created_at,expires_at=excluded.expires_at",
                (candidate_id, _encrypt(stored), _key_id(), now.isoformat(), (now + CONTEXT_TTL).isoformat()),
            )
    def __delitem__(self, candidate_id: str) -> None:
        with _connect() as conn:
            if not conn.execute("DELETE FROM candidate_contexts WHERE candidate_id=?", (candidate_id,)).rowcount:
                raise KeyError(candidate_id)
    def __contains__(self, candidate_id: object) -> bool:
        if not isinstance(candidate_id, str):
            return False
        try:
            with _connect() as conn:
                return conn.execute("SELECT 1 FROM candidate_contexts WHERE candidate_id=? AND expires_at>? AND key_id=?", (candidate_id, _now().isoformat(), _key_id())).fetchone() is not None
        except sqlite3.OperationalError:
            return False
    def available(self, candidate_ids: list[str], conn: sqlite3.Connection | None = None) -> set[str]:
        if not candidate_ids:
            return set()
        sql = f"SELECT candidate_id FROM candidate_contexts WHERE expires_at>? AND key_id=? AND candidate_id IN ({','.join('?' for _ in candidate_ids)})"
        params = (_now().isoformat(), _key_id(), *candidate_ids)
        if conn is not None:
            return {str(r[0]) for r in conn.execute(sql, params).fetchall()}
        with _connect() as local_conn:
            return {str(r[0]) for r in local_conn.execute(sql, params).fetchall()}
    def __iter__(self) -> Iterator[str]:
        with _connect() as conn:
            rows = conn.execute("SELECT candidate_id FROM candidate_contexts WHERE expires_at>? AND key_id=?", (_now().isoformat(), _key_id())).fetchall()
        return iter([str(r["candidate_id"]) for r in rows])
    def __len__(self) -> int:
        with _connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM candidate_contexts WHERE expires_at>? AND key_id=?", (_now().isoformat(), _key_id())).fetchone()[0])
    def clear(self) -> None:
        try:
            with _connect() as conn:
                conn.execute("DELETE FROM candidate_contexts")
        except sqlite3.OperationalError:
            return
    def prune(self) -> None:
        now = _now()
        with _connect() as conn:
            conn.execute(
                "DELETE FROM candidate_contexts WHERE expires_at<=? OR key_id<>? OR (created_at<? AND candidate_id NOT IN (SELECT id FROM candidates))",
                (now.isoformat(), _key_id(), (now - timedelta(hours=1)).isoformat()),
            )
