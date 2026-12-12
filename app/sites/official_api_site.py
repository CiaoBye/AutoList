"""某站点官方搜索接口：不经过网页，因此不受二次验证影响。"""
from __future__ import annotations
from typing import Any
from urllib.parse import urlparse
from ..util import to_int
from .errors import ApiError
from .models import Torrent
MOVIE_CATEGORIES = [401, 405]
PAGE_SIZE = 100
DOWNLOAD_FACTORS = {2: 0.0, 4: 0.0, 5: 0.5, 6: 0.5, 7: 0.3}
UPLOAD_FACTORS = {3: 2.0, 4: 2.0, 6: 2.0}
def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "y", "on"}
def search_url(base_url: str) -> str:
    parsed = urlparse(str(base_url or "").strip())
    scheme = parsed.scheme or "https"
    host = (parsed.hostname or "").lower()
    if host == "uhddolby.com":
        host = "www.uhddolby.com"
    netloc = f"{host}:{parsed.port}" if host and parsed.port else (host or parsed.netloc)
    return f"{scheme}://{netloc}/api/v1/torrent/search"
def request_body(title: str, imdb_id: str | None) -> dict[str, Any]:
    return {"keyword": imdb_id or title, "page_number": 0, "page_size": PAGE_SIZE, "categories": MOVIE_CATEGORIES, "visible": 1}
def parse_results(payload: Any, base_url: str) -> list[Torrent]:
    if not isinstance(payload, dict):
        raise ApiError("某站点接口返回格式无效")
    if err := payload.get("error"):
        raise ApiError(f"某站点接口返回错误：{(err.get('message') if isinstance(err, dict) else err) or '未知错误'}")
    base, torrents = base_url.rstrip("/") + "/", []
    for item in payload.get("data") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        promo = to_int(item.get("sp_state"))
        down, up = DOWNLOAD_FACTORS.get(promo, 1.0), UPLOAD_FACTORS.get(promo, 1.0)
        labels = (["FREE"] if down == 0 else [f"{int(down * 100)}%"] if down < 1 else []) + ([f"{up:g}X"] if up > 1 else [])
        raw_until = str(item.get("promotion_until") or "").strip()
        promo_until = raw_until if (down < 1 or up > 1) and to_int(item.get("promotion_time_type")) == 2 and raw_until and not raw_until.startswith("0000-00-00") else None
        torrents.append(Torrent(
            title=str(item.get("name") or ""), description=str(item.get("small_descr") or ""),
            detail_url=f"{base}details.php?id={item['id']}&hit=1", download_url=f"{base}download.php?id={item['id']}&downhash={item.get('downhash') or ''}",
            size=to_int(item.get("size")), seeders=to_int(item.get("seeders")), leechers=to_int(item.get("leechers")),
            grabs=to_int(item.get("times_completed")), publish_time=str(item.get("added") or "")[:10] or None,
            download_factor=down, upload_factor=up, imdb_id=str(item.get("imdb_id") or "") or None,
            tmdb_id=int(item["tmdb_id"]) if str(item.get("tmdb_id") or "").isdigit() else None, labels=labels,
            promotion_until=promo_until, hit_and_run=_parse_bool(item.get("hr")),
        ))
    return [t for t in torrents if t.title]
