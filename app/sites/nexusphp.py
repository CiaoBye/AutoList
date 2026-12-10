"""通用 NexusPHP 页面搜索：按站点档案拼请求，按表头识别列，解析种子列表。"""
from __future__ import annotations
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit
import lxml.html
from cssselect import GenericTranslator
from lxml import etree
from .errors import CloudflareChallenge, CookieExpired, SearchCaptcha, SiteMaintenance, TwoFactorRequired
from .models import Torrent
from .profiles import SiteProfile
SORT_COLUMNS = {"3": "comments", "4": "time", "5": "size", "6": "grabs", "7": "seeders", "8": "leechers"}
HEADER_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("peers", ("做种/下载", "做種/下載")), ("size", ("size", "大小", "體積", "体积")),
    ("seeders", ("seeders", "做种", "做種", "种子数")), ("leechers", ("leechers", "下载数", "下載數")),
    ("grabs", ("snatched", "完成")), ("time", ("time", "存活", "添加", "发布时间")), ("comments", ("comments", "评论", "評論")),
)
PROMOTIONS: dict[str, tuple[float, float]] = {
    "free2up": (0.0, 2.0), "free": (0.0, 1.0), "2up": (1.0, 2.0),
    "50pctdown2up": (0.5, 2.0), "50pctdown": (0.5, 1.0), "30pctdown": (0.3, 1.0),
}
PROMOTION_CLASS = re.compile(r"\bpro_(free2up|50pctdown2up|free|2up|50pctdown|30pctdown)\b", re.I)
IMDB_LINK = re.compile(r"imdb\.com/title/(tt\d{5,10})", re.I)
SIZE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(B|Ki?B|Mi?B|Gi?B|Ti?B)\b", re.I)
SIZE_UNITS = {"b": 1, "kb": 1024, "kib": 1024, "mb": 1024**2, "mib": 1024**2, "gb": 1024**3, "gib": 1024**3, "tb": 1024**4, "tib": 1024**4}
LOGIN_MARKERS = ("未登录", "登录 / 注册", "必须在登录后才能访问", "你需要启用cookies才能登录")
SEARCH_CAPTCHA = re.compile(r"人机验证未通过|人機驗證未通過")
DELETED_MARKERS = re.compile(r"[没沒]有[该該此]\s*ID\s*的[种種]子|[种種]子不存在|[种種]子已被[删刪]除|No torrent with ID|Invalid ID|[无無]效的\s*ID", re.I)
SIGNED_DOWNLOAD = re.compile(r"download\.php\?id=(\d+)(?:&amp;|&)t=([^&\"'\s<>]+)(?:&amp;|&)sign=([^&\"'\s<>]+)")
PROMOTION_UNTIL = re.compile(r"title\s*=\s*(?:&quot;|[\"'])?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_RE_2FA = re.compile(r"2fa|twofactor|two_factor")
_RE_MAINT = re.compile(r"/(?:claim|maintain|maintenance|upgrade)\b")
_RE_TITLE = re.compile(r"<title>(.*?)</title>", re.I | re.S)
_RE_PWD_INPUT = re.compile(r"<input[^>]+(?:name|type)=[\"'](?:password|passwd)[\"']", re.I)
_RE_LOGIN_FORM = re.compile(r"<form[^>]+action=[\"'][^\"']*(?:take)?login\.php", re.I)
_RE_USER_INPUT = re.compile(r"<input[^>]+name=[\"'](?:username|user|uid)[\"']", re.I)
_RE_SORT = re.compile(r"[?&]sort=(\d+)")
_RE_NUM = re.compile(r"\d[\d,]*")
_RE_DIGITS_ONLY = re.compile(r"[\d,]+")
_RE_PEERS = re.compile(r"\s*([\d,]+)\s*/\s*([\d,]+)\s*")
_RE_DATE = re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})")
_RE_REL_UNITS = ((re.compile(r"(\d+)\s*年"), 365), (re.compile(r"(\d+)\s*月"), 30), (re.compile(r"(\d+)\s*周"), 7), (re.compile(r"(\d+)\s*天"), 1))
_RE_RECENT_TIME = re.compile(r"\d+\s*(?:时|小时|分)")
_RE_FREE_TEXT = re.compile(r"(?:^|[\s_/.-])(freeleech|free)(?:[\s_/.-]|$)", re.I)
_RE_DL_HREF = re.compile(r"download\.php\?[^\"'\s<>]+")
_RE_HR_CLASS = re.compile(r"(?:^|\s)(?:hit[-_]?(?:and[-_]?)?run|(?:ico|icon|tag|torrent|badge)[-_]?hn?r|hn?r[-_]?(?:ico|icon|tag|badge)|hn?r)(?=\s|$)", re.I)
_RE_HR_SRC = re.compile(r"(?:hit[-_]?(?:and[-_]?)?run|ico[-_]?hn?r|/(?:hn?r|hit[-_]?(?:and[-_]?)?run)\.(?:gif|png|jpe?g|svg|webp)(?:[?#]|$))", re.I)
_RE_HR_LABEL = re.compile(r"[\[\(【]?\s*(?:h\s*&\s*r|hit\s*(?:&|and)?\s*run|hn?r)\s*[\]\)】]?[：:]?", re.I)
_RE_HR_CIRCLE_CLASS = re.compile(r"(?:^|\s)(?:circle(?:[-_][a-z0-9_-]+)?|hn?r[-_]?circle)(?=\s|$)", re.I)
_RE_HR_DAYS = re.compile(r"h([1-9]\d?)", re.I)
_HR_MAX_DAYS = 30
_HR_BADGE_TAGS = frozenset({"span", "font", "b", "strong", "i", "em", "small", "label", "div"})
_XP_CELLS, _XP_TD, _XP_TH_OR_COLHEAD = etree.XPath("./td|./th"), etree.XPath("./td"), etree.XPath("./th|./td[contains(@class,'colhead')]")
_XP_LINKS, _XP_HREFS, _XP_FORMS = etree.XPath(".//a[@href]"), etree.XPath(".//a/@href"), etree.XPath(".//form[@action]")
_XP_TITLES, _XP_CLASSES = etree.XPath(".//@title"), etree.XPath(".//@class")
_XP_FREE_ATTRS = etree.XPath(".//img/@src|.//img/@alt|.//@class")
_XP_PRO_HINTS = etree.XPath('.//img[starts-with(@class, "pro_")]/@onmouseover')
_XP_HEADER_DESC = etree.XPath(".//@alt|.//@title|.//@class")
_CSS_XP_CACHE: dict[str, etree.XPath] = {}
def _css_xpath(selector: str) -> etree.XPath:
    if (xp := _CSS_XP_CACHE.get(selector)) is None:
        xp = _CSS_XP_CACHE[selector] = etree.XPath(GenericTranslator().css_to_xpath(selector))
    return xp
def build_params(profile: SiteProfile, title: str, imdb_id: str | None) -> dict[str, Any]:
    params: dict[str, Any] = dict(profile.extra_params)
    keyword = profile.imdb_format.format(imdb=imdb_id, imdb_num=imdb_id[2:]) if imdb_id and profile.imdb_search == "keyword" else (imdb_id if imdb_id and profile.imdb_search == "area" else title)
    params[profile.keyword_param] = keyword
    if profile.keyword_param == "search":
        params.update({"search_area": 4 if imdb_id and profile.imdb_search == "area" else 0, "search_mode": 0, "notnewword": 1})
    return params
def detect_interruption(final_path: str, html: str) -> None:
    path, head = (final_path or "").lower(), html[:200_000]
    if path.endswith(("/login.php", "/takelogin.php")):
        raise CookieExpired()
    if _RE_2FA.search(path):
        raise TwoFactorRequired()
    if _RE_MAINT.search(path):
        raise SiteMaintenance()
    if "<title>Just a moment...</title>" in head:
        raise CloudflareChallenge()
    if (title := _RE_TITLE.search(head)) and (title.group(1).strip() == "登录" or ":: 登录" in title.group(1)):
        raise CookieExpired()
    if ("password" in head or "passwd" in head or "PASSWORD" in head) and _RE_PWD_INPUT.search(head) and (_RE_LOGIN_FORM.search(head) or _RE_USER_INPUT.search(head)):
        raise CookieExpired()
    if any(m in head for m in LOGIN_MARKERS) and "logout.php" not in head:
        raise CookieExpired()
    if ("人机" in head or "人機" in head) and SEARCH_CAPTCHA.search(head):
        raise SearchCaptcha()
    if "challenges.cloudflare.com" in head[:5000] and "logout.php" not in head:
        raise CloudflareChallenge()
def is_signed_download(url: str | None) -> bool:
    query = parse_qs(urlsplit(str(url or "")).query)
    return bool(query.get("t") and query.get("sign"))
def fresh_signed_download(html: str, torrent_id: str, base_url: str) -> str | None:
    for match in _RE_DL_HREF.finditer(html):
        qs = parse_qs(match.group(0).split("?", 1)[1].replace("&amp;", "&"))
        if qs.get("type") != ["zip"] and (qs.get("id") or [""])[0] == torrent_id and qs.get("t") and qs.get("sign"):
            return urljoin(base_url, f"download.php?id={torrent_id}&t={qs['t'][0]}&sign={qs['sign'][0]}")
    return None
def torrent_deleted(status_code: int, html: str) -> bool:
    return status_code in (404, 410) or bool(DELETED_MARKERS.search(html[:200_000]))
def _text(element: Any) -> str:
    return " ".join(raw.split()) if (raw := element.text_content()) else ""
def _own_rows(table: Any) -> list[Any]:
    return [row for row in table.iter("tr") if next(row.iterancestors("table"), None) is table]
def _header_columns(row: Any, profile: SiteProfile) -> dict[str, int]:
    columns: dict[str, int] = {}
    for idx, cell in enumerate(_XP_CELLS(row)):
        field = None
        if profile.header_by_sort:
            field = next((SORT_COLUMNS[m.group(1)] for link in _XP_HREFS(cell) if (m := _RE_SORT.search(link)) and m.group(1) in SORT_COLUMNS), None)
        if field is None:
            desc = " ".join([_text(cell), *_XP_HEADER_DESC(cell)]).lower()
            field = next((name for name, words in HEADER_WORDS if any(w.lower() in desc for w in words)), None)
        if field and field not in columns:
            columns[field] = idx
    return columns
def _number(text: str) -> int:
    return int(m.group(0).replace(",", "")) if (m := _RE_NUM.search(text or "")) else 0
def _size(text: str) -> int:
    return int(float(m.group(1).replace(",", ".")) * SIZE_UNITS[m.group(2).lower()]) if (m := SIZE.search(text or "")) else 0
def _publish_time(cell: Any, now: datetime) -> str | None:
    cell_text = _text(cell)
    for val in (*_XP_TITLES(cell), cell_text):
        if m := _RE_DATE.search(val):
            return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    if "昨天" in cell_text:
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    days = sum(int(m.group(1)) * f for p, f in _RE_REL_UNITS if (m := p.search(cell_text)))
    return (now - timedelta(days=days)).strftime("%Y-%m-%d") if days or _RE_RECENT_TIME.search(cell_text) else None
def _promotion_until(row: Any) -> str | None:
    return next((m.group(1) for hint in _XP_PRO_HINTS(row) if (m := PROMOTION_UNTIL.search(str(hint)))), None)
def _promotion(row: Any) -> tuple[float, float, list[str]]:
    classes = " ".join(_XP_CLASSES(row))
    if (m := (PROMOTION_CLASS.search(classes) if ("pro_" in classes or "PRO_" in classes) else None)):
        down, up = PROMOTIONS[m.group(1).lower()]
    else:
        attrs = " ".join(_XP_FREE_ATTRS(row))
        down, up = (0.0, 1.0) if (("free" in attrs or "FREE" in attrs or "Free" in attrs) and _RE_FREE_TEXT.search(attrs)) else (1.0, 1.0)
    labels = (["FREE"] if down == 0 else ([f"{int(down * 100)}%"] if down < 1 else [])) + ([f"{up:g}X"] if up > 1 else [])
    return down, up, labels
def _hit_and_run(row: Any, site_hr: bool = False) -> bool:
    if site_hr:
        return True
    for el in row.iter():
        if el is row:
            continue
        if (cls := (el.get("class") or "").strip()) and _RE_HR_CLASS.search(cls):
            return True
        if el.tag == "img" and (src := (el.get("src") or "").strip()) and _RE_HR_SRC.search(src):
            return True
        if el.tag != "a":
            if any((val := (el.get(attr) or "").strip()) and _RE_HR_LABEL.fullmatch(val) for attr in ("alt", "title")):
                return True
            if el.tag in _HR_BADGE_TAGS and el.find(".//a") is None and next(el.iterancestors("a"), None) is None:
                if (txt := _text(el)) and len(txt) <= 16:
                    if _RE_HR_LABEL.fullmatch(txt):
                        return True
                    if cls and _RE_HR_CIRCLE_CLASS.search(cls) and (dm := _RE_HR_DAYS.fullmatch(txt)) and int(dm.group(1)) <= _HR_MAX_DAYS:
                        return True
    return False
def parse_page(html: str, profile: SiteProfile, base_url: str, *, now: datetime | None = None, site_hit_and_run: bool | None = None) -> list[Torrent]:
    now, document = now or datetime.now(), lxml.html.fromstring(html)
    detail_re, dl_re = profile.detail_regex, profile.download_regex
    tables = _css_xpath(profile.list_selector)(document)
    if not tables:
        scored = [(sum(1 for r in _own_rows(t) if any(detail_re.search(h) for h in _XP_HREFS(r))), t) for t in document.iter("table")]
        tables = [t for c, t in sorted(scored, key=lambda p: -p[0]) if c][:1]
    if not tables:
        return []
    rows = _own_rows(tables[0])
    header = next((r for r in rows if _XP_TH_OR_COLHEAD(r)), None)
    if header is None and rows and not any(detail_re.search(h) for h in _XP_HREFS(rows[0])):
        header = rows[0]
    columns = _header_columns(header, profile) if header is not None else {}
    site_hr = profile.hit_and_run if site_hit_and_run is None else site_hit_and_run
    results, has_seeders_col = {}, "seeders" in columns or "peers" in columns
    for row in rows:
        if row is header:
            continue
        detail = download = imdb = None
        for link in _XP_LINKS(row):
            href = link.get("href", "")
            if detail is None and detail_re.search(href):
                detail = link
            if download is None and dl_re.search(href):
                download = href
            if imdb is None and "imdb.com/title/" in href and (mi := IMDB_LINK.search(href)):
                imdb = "tt" + mi.group(1)[2:].zfill(7)
        if detail is None:
            continue
        method = "get"
        if not download:
            download, method = next((f.get("action") for f in _XP_FORMS(row) if dl_re.search(f.get("action", ""))), None), "post"
        if not download:
            continue
        detail_text = _text(detail)
        if not (title := (detail.get("title") or detail_text).strip()):
            continue
        cells, cell_texts = _XP_TD(row), {}
        n_cells = len(cells)
        def _ct(idx: int) -> str:
            if (val := cell_texts.get(idx)) is None:
                val = cell_texts[idx] = _text(cells[idx])
            return val
        def value(field: str) -> str:
            return _ct(idx) if (idx := columns.get(field)) is not None and idx < n_cells else ""
        seeders, leechers, grabs = _number(value("seeders")), _number(value("leechers")), _number(value("grabs"))
        if not has_seeders_col:
            s_idx = next((i for i in range(n_cells) if SIZE.search(_ct(i))), None)
            counts = [_number(_ct(i)) for i in range(s_idx + 1, n_cells) if _RE_DIGITS_ONLY.fullmatch(_ct(i))] if s_idx is not None else []
            seeders, leechers, grabs = (counts + [0, 0, 0])[:3]
        if (p_str := value("peers")) and (pm := _RE_PEERS.fullmatch(p_str)):
            seeders, leechers = _number(pm.group(1)), _number(pm.group(2))
        size_text = value("size") or next((_ct(i) for i in range(n_cells) if SIZE.search(_ct(i))), "")
        detail_cell = next(detail.iterancestors("td"), None)
        down, up, labels = _promotion(row)
        time_cell = cells[ti] if (ti := columns.get("time")) is not None and ti < n_cells else None
        torrent = Torrent(
            title=title, description=_text(detail_cell).replace(detail_text, "", 1).strip()[:200] if detail_cell is not None else "",
            detail_url=urljoin(base_url, detail.get("href")), download_url=urljoin(base_url, download), size=_size(size_text),
            seeders=seeders, leechers=leechers, grabs=grabs, publish_time=_publish_time(time_cell, now) if time_cell is not None else None,
            download_factor=down, upload_factor=up, imdb_id=imdb, download_method=method, labels=labels,
            promotion_until=_promotion_until(row) if down < 1 or up > 1 else None,
            hit_and_run=_hit_and_run(row, site_hr),
        )
        if (cur := results.get(torrent.download_url)) is None or torrent.size > cur.size:
            results[torrent.download_url] = torrent
    return list(results.values())
