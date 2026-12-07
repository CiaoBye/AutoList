from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

REDACTED_SECRET = ""
APP_VERSION = "3.21"
ACCESS_TOKEN_MIN_LENGTH, ACCESS_TOKEN_MAX_LENGTH = 32, 256
PUBLIC_URL_SENSITIVE_QUERY_KEYS = {
    "api-key", "api_key", "apikey", "access_token", "authorization", "cookie", "password", "passwd",
    "passkey", "refresh_token", "secret", "token", "key",
}
_STR_KEYS = (
    "mp_base_url", "mp_api_key", "emby_base_url", "emby_api_key", "tmdb_api_key", "tmdb_language",
    "fanart_api_key", "mdblist_api_key", "cookiecloud_url", "cookiecloud_key", "cookiecloud_password",
    "outbound_proxy_url", "ai_base_url", "ai_api_key", "ai_model", "tr_base_url", "tr_username", "tr_password", "sync_token",
)
_BOOL_KEYS = ("tmdb_proxy_enabled", "pt_proxy_enabled", "dashboard_random_posters", "upgrade_enabled", "search_slow_as_supplement")
_SECRET_PUBLIC_KEYS = (
    "mp_api_key", "emby_api_key", "tmdb_api_key", "fanart_api_key", "mdblist_api_key",
    "cookiecloud_key", "cookiecloud_password", "ai_api_key", "tr_username", "tr_password",
)
_PLAIN_PUBLIC_KEYS = (
    "mp_base_url", "mp_timeout_seconds", "emby_base_url", "tmdb_language", "cookiecloud_interval_minutes",
    "pt_proxy_enabled", "tmdb_proxy_enabled", "ai_base_url", "ai_model", "tr_base_url",
    "dashboard_random_posters", "upgrade_enabled", "search_slow_as_supplement",
)


def public_endpoint_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        hostname, port = parsed.hostname, parsed.port
        if parsed.scheme not in {"http", "https"} or not hostname or parsed.username or parsed.password:
            return ""
    except ValueError:
        return ""
    host = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
    netloc = f"{host}:{port}" if port else host
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k.strip().lower() not in PUBLIC_URL_SENSITIVE_QUERY_KEYS]
    return urlunparse(parsed._replace(netloc=netloc, query=urlencode(query, doseq=True), fragment=""))


def _truthy_environment(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def access_token() -> str:
    return os.getenv("AUTOLIST_ACCESS_TOKEN", "").strip()


def access_token_required() -> bool:
    return bool(access_token())


def access_token_validation_error(value: str | None = None) -> str | None:
    token = access_token() if value is None else str(value).strip()
    if not token:
        return "未配置访问令牌"
    if len(token) < ACCESS_TOKEN_MIN_LENGTH:
        return f"访问令牌至少需要 {ACCESS_TOKEN_MIN_LENGTH} 个字符"
    if len(token) > ACCESS_TOKEN_MAX_LENGTH:
        return f"访问令牌不能超过 {ACCESS_TOKEN_MAX_LENGTH} 个字符"
    if len(set(token)) < 8:
        return "访问令牌字符多样性不足"
    return None


def access_token_is_strong(value: str | None = None) -> bool:
    return access_token_validation_error(value) is None


def access_token_strength_enforced() -> bool:
    configured = os.getenv("AUTOLIST_REQUIRE_STRONG_TOKEN")
    return _truthy_environment("AUTOLIST_REQUIRE_STRONG_TOKEN") if (configured is not None and configured.strip()) else access_token_required()


def access_token_strength() -> str:
    return "missing" if not access_token_required() else ("strong" if access_token_is_strong() else "weak")


def _env_float(name: str, default: str) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


@dataclass
class Settings:
    data_dir: str = os.getenv("DATA_DIR", "/data")
    mp_base_url: str = os.getenv("MP_BASE_URL", "").rstrip("/")
    mp_api_key: str = os.getenv("MP_API_KEY", "")
    mp_timeout_seconds: float = _env_float("MP_TIMEOUT_SECONDS", "30")
    emby_base_url: str = os.getenv("EMBY_BASE_URL", "").rstrip("/")
    emby_api_key: str = os.getenv("EMBY_API_KEY", "")
    tmdb_api_key: str = os.getenv("TMDB_API_KEY", "")
    tmdb_language: str = os.getenv("TMDB_LANGUAGE", "zh-CN")
    fanart_api_key: str = os.getenv("FANART_API_KEY", "")
    mdblist_api_key: str = os.getenv("MDBLIST_API_KEY", "")
    cookiecloud_url: str = os.getenv("COOKIECLOUD_URL", "").rstrip("/")
    cookiecloud_key: str = os.getenv("COOKIECLOUD_KEY", "")
    cookiecloud_password: str = os.getenv("COOKIECLOUD_PASSWORD", "")
    cookiecloud_interval_minutes: int = int(os.getenv("COOKIECLOUD_INTERVAL_MINUTES", "1440") or "1440")
    outbound_proxy_url: str = os.getenv("OUTBOUND_PROXY_URL", "")
    tmdb_proxy_enabled: bool = os.getenv("TMDB_PROXY_ENABLED", "false").lower() == "true"
    pt_proxy_enabled: bool = os.getenv("PT_PROXY_ENABLED", "false").lower() == "true"
    ai_base_url: str = os.getenv("AI_BASE_URL", "").rstrip("/")
    ai_api_key: str = os.getenv("AI_API_KEY", "")
    ai_model: str = os.getenv("AI_MODEL", "")
    tr_base_url: str = os.getenv("TR_BASE_URL", "").rstrip("/")
    tr_username: str = os.getenv("TR_USERNAME", "")
    tr_password: str = os.getenv("TR_PASSWORD", "")
    dashboard_random_posters: bool = os.getenv("DASHBOARD_RANDOM_POSTERS", "false").lower() == "true"
    upgrade_enabled: bool = os.getenv("UPGRADE_ENABLED", "true").lower() == "true"
    search_slow_as_supplement: bool = os.getenv("SEARCH_SLOW_AS_SUPPLEMENT", "true").lower() == "true"
    sync_token: str = ""

    def apply(self, values: dict[str, Any]) -> None:
        for key in _STR_KEYS:
            if key in values and values[key] is not None:
                v = str(values[key]).strip()
                setattr(self, key, v.rstrip("/") if key.endswith("_url") else v)
        for key in _BOOL_KEYS:
            if key in values and values[key] is not None:
                setattr(self, key, bool(values[key]))
        if values.get("cookiecloud_interval_minutes") is not None:
            try:
                self.cookiecloud_interval_minutes = max(0, min(10080, int(values["cookiecloud_interval_minutes"])))
            except (TypeError, ValueError):
                pass
        if values.get("mp_timeout_seconds") is not None:
            try:
                self.mp_timeout_seconds = float(values["mp_timeout_seconds"])
            except (TypeError, ValueError):
                pass

    def public_values(self) -> dict[str, Any]:
        out: dict[str, Any] = {k: getattr(self, k) for k in _PLAIN_PUBLIC_KEYS}
        for k in _SECRET_PUBLIC_KEYS:
            out[k] = REDACTED_SECRET
            out[f"{k}_configured"] = bool(getattr(self, k))
        out.update({
            "cookiecloud_url": public_endpoint_url(self.cookiecloud_url) if self.cookiecloud_url else "",
            "cookiecloud_url_configured": bool(self.cookiecloud_url),
            "outbound_proxy_configured": bool(self.outbound_proxy_url),
            "outbound_proxy_url_configured": bool(self.outbound_proxy_url),
            "outbound_proxy_url": public_endpoint_url(self.outbound_proxy_url),
            "access_token_required": access_token_required(),
            "access_token_strength": access_token_strength(),
            "access_token_strength_enforced": access_token_strength_enforced(),
        })
        return out


settings = Settings()
_runtime_settings_thread_lock = threading.RLock()


def runtime_settings_path() -> Path:
    return Path(settings.data_dir) / "runtime-settings.json"


def load_runtime_settings() -> Settings:
    path = runtime_settings_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                settings.apply(data)
        except (OSError, json.JSONDecodeError):
            pass
    return settings


@contextmanager
def _runtime_settings_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with _runtime_settings_thread_lock:
        with lock_path.open("a+", encoding="utf-8") as lf:
            lock_path.chmod(0o600)
            if fcntl is not None:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def save_runtime_settings(values: dict[str, Any]) -> Settings:
    path = runtime_settings_path()
    with _runtime_settings_lock(path):
        load_runtime_settings()
        settings.apply(values)
        payload = {k: v for k, v in asdict(settings).items() if k != "data_dir"}
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = -1
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        path.chmod(0o600)
    return settings
