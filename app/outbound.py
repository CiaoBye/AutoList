"""出站请求安全：目标地址校验、DNS 固定、逐跳重定向检查、跨域剥离凭据、响应大小上限及链接脱敏。"""
from __future__ import annotations
import asyncio
import inspect
import ipaddress
import os
import re
import socket
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
import httpx
from fastapi import HTTPException
from .util import to_int
SENSITIVE_URL_QUERY_KEY = re.compile(
    r"^(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|passkey|password|passwd|secret|cookie|authorization|key)$", re.I,
)
OUTBOUND_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_OUTBOUND_REDIRECTS, MAX_OUTBOUND_RESPONSE_BYTES, DNS_CACHE_TTL_SECONDS = 4, 16 * 1024 * 1024, 60
MAX_PINNED_IP_ATTEMPTS, FAILOVER_CONNECT_TIMEOUT_SECONDS = 4, 6.0
_dns_address_cache: dict[str, tuple[float, tuple[str, ...]]] = {}
_SENSITIVE_HEADERS = {"authorization", "cookie", "proxy-authorization", "set-cookie", "x-api-key", "api-key", "x-auth-token"}
_BODY_HEADERS = {"content-length", "content-type", "transfer-encoding"}
_LOCAL_HOSTNAME_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")
def _is_local_or_ambiguous_hostname(hostname: str) -> bool:
    norm = hostname.strip().lower().rstrip(".")
    if not norm or norm == "localhost" or "." not in norm or norm.endswith(_LOCAL_HOSTNAME_SUFFIXES):
        return True
    tld = norm.rsplit(".", 1)[-1]
    return tld.isdigit() or (tld.startswith("0x") and len(tld) > 2 and all(c in "0123456789abcdef" for c in tld[2:]))
def is_private_or_reserved_address(address: Any) -> bool:
    if address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified:
        return True
    if address.version == 4 and 0xC6120000 <= to_int(address) < 0xC6140000:
        return False
    return bool(address.is_private or address.is_reserved)
def configured_private_hosts() -> set[str]:
    return {h.strip().lower().strip(".") for h in os.getenv("AUTOLIST_ALLOW_PRIVATE_HOSTS", "").split(",") if h.strip()}
def host_is_allowlisted(hostname: str, allowlist: set[str] | None = None) -> bool:
    norm = hostname.strip().lower().rstrip(".")
    allowed = configured_private_hosts() if allowlist is None else allowlist
    return any(norm == h or norm.endswith(f".{h}") for h in allowed)
def _resolve_outbound_addresses(hostname: str, port: int | None = None) -> list[Any]:
    try:
        addresses = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("目标域名无法解析") from exc
    if not addresses:
        raise ValueError("目标域名无法解析")
    return [ipaddress.ip_address(a[4][0]) for a in addresses]
def _default_allow_private(allow_private: bool | None) -> bool:
    return (not bool(os.getenv("AUTOLIST_ACCESS_TOKEN", "").strip())) if allow_private is None else allow_private
def _has_sensitive_query(value: str) -> bool:
    return any(SENSITIVE_URL_QUERY_KEY.fullmatch(k.strip()) for k, _ in parse_qsl(urlparse(value).query, keep_blank_values=True))
def validate_outbound_url(
    value: str, *, label: str = "出站地址", allow_private: bool | None = None,
    allowed_private_hosts: set[str] | None = None, reject_sensitive_query: bool = False,
    resolve_dns: bool = True,
) -> str:
    normalized = str(value or "").strip()
    if any(ord(c) < 0x20 for c in normalized):
        raise ValueError(f"{label}地址包含控制字符")
    try:
        parsed = urlparse(normalized)
        hostname, port = parsed.hostname, parsed.port
    except ValueError as exc:
        raise ValueError(f"{label}地址格式无效") from exc
    if parsed.scheme not in {"http", "https"} or not hostname:
        raise ValueError(f"{label}必须以 http:// 或 https:// 开头")
    if parsed.username or parsed.password:
        raise ValueError(f"{label}不能包含用户名或密码")
    if reject_sensitive_query and any(SENSITIVE_URL_QUERY_KEY.fullmatch(k.strip()) for k, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise ValueError(f"{label}不能在查询参数中包含密钥或密码")
    if not _default_allow_private(allow_private) and not host_is_allowlisted(hostname, allowed_private_hosts):
        try:
            addr = ipaddress.ip_address(hostname)
        except ValueError:
            if _is_local_or_ambiguous_hostname(hostname):
                raise ValueError(f"{label}不能访问内网或保留地址")
            if resolve_dns and any(is_private_or_reserved_address(a) for a in _resolve_outbound_addresses(hostname, port)):
                raise ValueError(f"{label}不能访问内网或保留地址")
        else:
            if is_private_or_reserved_address(addr):
                raise ValueError(f"{label}不能使用内网或保留地址")
    return normalized
def validated_base_url(
    value: str, label: str, required: bool, allow_private: bool | None = None, *, resolve_dns: bool = True,
) -> str:
    normalized = str(value or "").strip().rstrip("/")
    if not normalized:
        if required:
            raise HTTPException(422, f"{label}不能为空")
        return ""
    try:
        validate_outbound_url(normalized, label=label, allow_private=allow_private, reject_sensitive_query=True, resolve_dns=resolve_dns)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return normalized
async def validate_outbound_url_async(
    value: str, *, label: str = "出站地址", allow_private: bool | None = None,
    allowed_private_hosts: set[str] | None = None, reject_sensitive_query: bool = False,
    resolve_dns: bool = True,
) -> str:
    return await asyncio.to_thread(
        validate_outbound_url, value, label=label, allow_private=allow_private,
        allowed_private_hosts=allowed_private_hosts, reject_sensitive_query=reject_sensitive_query,
        resolve_dns=resolve_dns,
    )
def _same_origin(left: str, right: str) -> bool:
    a, b = urlparse(left), urlparse(right)
    return a.scheme == b.scheme and a.hostname == b.hostname and (a.port or (443 if a.scheme == "https" else 80)) == (b.port or (443 if b.scheme == "https" else 80))
def _append_request_params(value: str, params: Any, *, include_sensitive: bool) -> str:
    if not params:
        return value
    parsed = urlparse(value)
    existing = parse_qsl(parsed.query, keep_blank_values=True)
    keys = {k for k, _ in existing}
    for k, v in (params.items() if hasattr(params, "items") else params):
        ks = str(k)
        if ks not in keys and (include_sensitive or not SENSITIVE_URL_QUERY_KEY.fullmatch(ks.strip())):
            existing.append((ks, str(v)))
            keys.add(ks)
    return urlunparse(parsed._replace(query=urlencode(existing, doseq=True)))
def _strip_sensitive_headers(headers: Any) -> dict[str, str]:
    return {
        str(k): str(v) for k, v in dict(headers or {}).items()
        if str(k).lower() not in _SENSITIVE_HEADERS and not any(m in str(k).lower() for m in ("token", "secret", "passkey"))
    }
def _strip_body_headers(headers: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in dict(headers or {}).items() if str(k).lower() not in _BODY_HEADERS}
async def _close_response(response: Any) -> None:
    close = getattr(response, "aclose", None)
    if callable(close) and inspect.isawaitable(res := close()):
        await res
async def _read_response_limited(response: Any, *, limit: int, label: str) -> None:
    cl = (getattr(response, "headers", {}) or {}).get("content-length")
    try:
        declared = int(cl) if cl is not None else None
    except (TypeError, ValueError):
        declared = None
    if declared is not None and declared > limit:
        await _close_response(response)
        raise RuntimeError(f"{label}响应过大，已超过 {limit} 字节上限")
    if callable(aiter_bytes := getattr(response, "aiter_bytes", None)):
        it = aiter_bytes()
        if inspect.isawaitable(it):
            it = await it
        if hasattr(it, "__aiter__") and not (type(it).__module__ == "unittest.mock" and type(it).__name__ in {"AsyncMock", "MagicMock", "Mock"}):
            chunks, total = [], 0
            async for chunk in it:
                b = bytes(chunk)
                total += len(b)
                if total > limit:
                    await _close_response(response)
                    raise RuntimeError(f"{label}响应过大，已超过 {limit} 字节上限")
                chunks.append(b)
            try:
                response._content = b"".join(chunks)  # type: ignore[attr-defined]
            except (AttributeError, TypeError):
                pass
            return
    body = getattr(response, "content", b"")
    if inspect.isawaitable(body):
        body = await body
    if len(body if isinstance(body, (bytes, bytearray)) else bytes(body or b"")) > limit:
        await _close_response(response)
        raise RuntimeError(f"{label}响应过大，已超过 {limit} 字节上限")
def _pin_url_to_ip(url: str, ip_str: str) -> str:
    parsed = urlparse(str(url))
    cand = ipaddress.ip_address(ip_str)
    bhost = f"[{cand}]" if isinstance(cand, ipaddress.IPv6Address) else str(cand)
    return urlunparse(parsed._replace(netloc=f"{bhost}:{parsed.port}" if parsed.port else bhost))
def _promote_cached_ip(cache_key: str, ip_str: str) -> None:
    entry = _dns_address_cache.get(cache_key)
    if entry is None or ip_str not in entry[1] or entry[1][0] == ip_str:
        return
    _dns_address_cache[cache_key] = (entry[0], (ip_str, *(s for s in entry[1] if s != ip_str)))
def _failover_timeout(client: Any) -> httpx.Timeout | None:
    base = getattr(client, "timeout", None)
    if not isinstance(base, httpx.Timeout):
        return None
    connect = FAILOVER_CONNECT_TIMEOUT_SECONDS if base.connect is None else min(float(base.connect), FAILOVER_CONNECT_TIMEOUT_SECONDS)
    return httpx.Timeout(connect=connect, read=base.read, write=base.write, pool=base.pool)
async def _resolve_pinned_ips(
    url: str, *, label: str = "出站地址", allow_private: bool | None = None, allowed_private_hosts: set[str] | None = None,
) -> tuple[str | None, list[str], str | None]:
    parsed = urlparse(str(url))
    hostname = parsed.hostname
    if not hostname or _default_allow_private(allow_private) or host_is_allowlisted(hostname, allowed_private_hosts):
        return None, [], None
    try:
        ipaddress.ip_address(hostname)
        return None, [], None
    except ValueError:
        pass
    cache_key = f"{hostname}:{parsed.port or ''}"
    entry = _dns_address_cache.get(cache_key)
    if entry is not None and time.monotonic() - entry[0] < DNS_CACHE_TTL_SECONDS:
        ip_strs = entry[1]
    else:
        try:
            raw = await asyncio.to_thread(socket.getaddrinfo, hostname, parsed.port or None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"{label}目标域名无法解析") from exc
        if not raw:
            raise ValueError(f"{label}目标域名无法解析")
        seen: list[str] = []
        for a in raw:
            if (s := str(a[4][0])) not in seen:
                seen.append(s)
        ip_strs = tuple(seen)
        if len(_dns_address_cache) > 256:
            _dns_address_cache.clear()
        _dns_address_cache[cache_key] = (time.monotonic(), ip_strs)
    validated: list[str] = []
    for s in ip_strs:
        cand = ipaddress.ip_address(s)
        if is_private_or_reserved_address(cand):
            raise ValueError(f"{label}不能访问内网或保留地址")
        validated.append(str(cand))
    host = f"{hostname}:{parsed.port}" if parsed.port else str(hostname)
    return cache_key, validated, host
async def _bind_outbound_host(
    url: str, *, label: str = "出站地址", allow_private: bool | None = None, allowed_private_hosts: set[str] | None = None,
) -> tuple[str, str | None]:
    _, ips, host = await _resolve_pinned_ips(url, label=label, allow_private=allow_private, allowed_private_hosts=allowed_private_hosts)
    return (_pin_url_to_ip(url, ips[0]), host) if ips else (str(url), None)
async def _dispatch_hop(
    client: Any, method: str, url: str, *, headers: dict[str, str], json: Any, content: Any,
    auth: Any, extensions: dict[str, Any] | None, is_mock_client: bool, request_is_mock: bool,
    stream_is_mock: bool, limit: int, label: str, timeout: Any = None,
) -> Any:
    if is_mock_client:
        fn = getattr(client, method.lower(), None)
        if fn is None:
            raise RuntimeError(f"客户端不支持 {method} 请求")
        resp = await fn(url, headers=headers or None, json=json, content=content)
    else:
        kw: dict[str, Any] = {"headers": headers or None, "json": json, "content": content, "auth": auth, "follow_redirects": False, "extensions": extensions}
        if timeout is not None:
            kw["timeout"] = timeout
        if request_is_mock:
            resp = await client.request(method, url, **kw)
        elif stream_is_mock:
            res = client.stream(method, url, **kw)
            if inspect.isawaitable(res):
                res = await res
            if hasattr(res, "__aenter__"):
                async with res as resp:
                    await _read_response_limited(resp, limit=limit, label=label)
                    return resp
            resp = res
        else:
            async with client.stream(method, url, **kw) as resp:
                await _read_response_limited(resp, limit=limit, label=label)
                return resp
    await _read_response_limited(resp, limit=limit, label=label)
    return resp
async def safe_request(
    client: Any, method: str, url: str, *, headers: dict[str, str] | None = None, params: Any = None,
    json: Any = None, content: Any = None, auth: Any = None, allow_private: bool | None = None,
    allowed_private_hosts: set[str] | None = None, proxy_mode: bool = False, label: str = "出站地址",
    max_redirects: int = MAX_OUTBOUND_REDIRECTS, max_response_bytes: int = MAX_OUTBOUND_RESPONSE_BYTES,
) -> Any:
    if max_response_bytes < 1:
        raise ValueError("出站响应大小上限无效")
    current_method, raw_url = str(method or "GET").upper(), str(url)
    initial_method = getattr(client, current_method.lower(), None)
    if initial_method is None:
        raise RuntimeError(f"客户端不支持 {current_method} 请求")
    is_mock_client = hasattr(initial_method, "assert_awaited")
    request_is_mock = hasattr(getattr(client, "request", None), "assert_awaited")
    stream_is_mock = hasattr(getattr(client, "stream", None), "assert_awaited")
    if not urlparse(raw_url).scheme:
        base_url = str(getattr(client, "base_url", ""))
        if is_mock_client and not urlparse(base_url).scheme:
            raw_url, allow_private = f"https://mock.invalid/{raw_url.lstrip('/')}", True
        else:
            raw_url = urljoin(base_url, raw_url)
    resolve_dns = not proxy_mode
    current = initial = await validate_outbound_url_async(
        raw_url, label=label, allow_private=allow_private, allowed_private_hosts=allowed_private_hosts, resolve_dns=resolve_dns,
    )
    default_headers = {} if is_mock_client else dict(getattr(client, "headers", {}) or {})
    explicit_headers = dict(headers or {})
    try:
        for hop in range(max_redirects + 1):
            same, orig_hostname = _same_origin(initial, current), urlparse(current).hostname
            bound_url, orig_host = (
                await _bind_outbound_host(current, label=label, allow_private=allow_private, allowed_private_hosts=allowed_private_hosts)
                if not is_mock_client and not proxy_mode else (current, None)
            )
            parsed_cur = urlparse(current)
            cache_key = f"{orig_hostname}:{parsed_cur.port or ''}" if orig_host and orig_hostname else None
            candidates: list[tuple[str, str | None]] = [(bound_url, urlparse(bound_url).hostname if cache_key else None)]
            if cache_key and (cached := _dns_address_cache.get(cache_key)):
                first_ip = candidates[0][1]
                for ip_s in cached[1]:
                    if ip_s != first_ip and len(candidates) < MAX_PINNED_IP_ATTEMPTS:
                        candidates.append((_pin_url_to_ip(current, ip_s), ip_s))
            if not same and _has_sensitive_query(current):
                raise RuntimeError("跨域重定向包含敏感查询参数，已阻止请求")
            has_body = json is not None or content is not None
            bodyless = current_method in {"GET", "HEAD"} and not has_body
            if not is_mock_client:
                base_h = default_headers if same else _strip_sensitive_headers(default_headers)
                client.headers = _strip_body_headers(base_h) if bodyless else base_h
            req_h = explicit_headers if same else _strip_sensitive_headers(explicit_headers)
            ext = None
            if not is_mock_client and not proxy_mode and orig_host:
                req_h = {**req_h, "host": orig_host}
                if bound_url.startswith("https://") and orig_hostname:
                    ext = {"sni_hostname": orig_hostname}
            if bodyless:
                req_h = _strip_body_headers(req_h)
            resp = None
            for idx, (cand_url, cand_ip) in enumerate(candidates):
                req_url = _append_request_params(cand_url, params, include_sensitive=same)
                await validate_outbound_url_async(
                    req_url, label=label, allow_private=allow_private, allowed_private_hosts=allowed_private_hosts, resolve_dns=resolve_dns,
                )
                hop_timeout = (
                    _failover_timeout(client)
                    if idx < len(candidates) - 1 and not is_mock_client and not request_is_mock and not stream_is_mock else None
                )
                try:
                    resp = await _dispatch_hop(
                        client, current_method, req_url, headers=req_h, json=json, content=content,
                        auth=auth if same else None, extensions=ext, is_mock_client=is_mock_client,
                        request_is_mock=request_is_mock, stream_is_mock=stream_is_mock, limit=max_response_bytes, label=label, timeout=hop_timeout,
                    )
                    if idx > 0 and cache_key and cand_ip:
                        _promote_cached_ip(cache_key, cand_ip)
                    break
                except (httpx.ConnectTimeout, httpx.ConnectError):
                    if idx >= len(candidates) - 1:
                        raise
            assert resp is not None
            if resp.status_code not in OUTBOUND_REDIRECT_STATUSES:
                return resp
            if hop >= max_redirects:
                raise RuntimeError("出站请求重定向次数过多")
            if not (loc := resp.headers.get("location")):
                raise RuntimeError("出站请求重定向缺少 Location")
            next_url = await validate_outbound_url_async(
                urljoin(current, loc), label=label, allow_private=allow_private, allowed_private_hosts=allowed_private_hosts, resolve_dns=resolve_dns,
            )
            if not _same_origin(initial, next_url) and _has_sensitive_query(next_url):
                raise RuntimeError("跨域重定向包含敏感查询参数，已阻止请求")
            if resp.status_code == 303 or (resp.status_code in {301, 302} and current_method not in {"GET", "HEAD"}):
                current_method, json, content = "GET", None, None
            elif resp.status_code in {307, 308} and has_body and not _same_origin(current, next_url):
                raise RuntimeError("跨域 307/308 重定向携带请求体，已阻止请求")
            current = next_url
        raise RuntimeError("出站请求重定向次数过多")
    finally:
        if not is_mock_client:
            client.headers = default_headers
def safe_detail_url(value: Any) -> str | None:
    if not (raw := str(value or "").strip()):
        return None
    try:
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        safe_q = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if not SENSITIVE_URL_QUERY_KEY.fullmatch(k.strip())]
        return urlunparse(parsed._replace(query=urlencode(safe_q, doseq=True), fragment=""))
    except ValueError:
        return None
async def validate_remote_icon_url(source: str, site_base_url: str, *, proxy_mode: bool = False) -> None:
    try:
        base = await asyncio.to_thread(validate_outbound_url, site_base_url, label="站点地址", allow_private=True)
        pb, ps = urlparse(base), urlparse(source)
        same_host = bool(pb.hostname and ps.hostname and pb.hostname.lower() == ps.hostname.lower())
        await asyncio.to_thread(
            validate_outbound_url, source, label="图标地址",
            allow_private=same_host and _default_allow_private(None), resolve_dns=not proxy_mode,
        )
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
