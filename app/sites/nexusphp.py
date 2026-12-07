"""通用 NexusPHP 页面搜索：按站点档案拼请求，按表头识别列，解析种子列表。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from lxml import etree
import lxml.html
from cssselect import GenericTranslator

from .errors import CloudflareChallenge, CookieExpired, SearchCaptcha, SiteMaintenance, TwoFactorRequired
from .models import Torrent
from .profiles import SiteProfile

# 表头排序链接 sort=N 是 NexusPHP 的通用约定，改过主题的站点也保留了它。
SORT_COLUMNS = {"3": "comments", "4": "time", "5": "size", "6": "grabs", "7": "seeders", "8": "leechers"}
# 表头文字或图标说明；“做种/下载”合在一列时单独识别。按顺序匹配，先匹配更具体的写法。
HEADER_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("peers", ("做种/下载", "做種/下載")),
    ("size", ("size", "大小", "體積", "体积")),
    ("seeders", ("seeders", "做种", "做種", "种子数")),
    ("leechers", ("leechers", "下载数", "下載數")),
    ("grabs", ("snatched", "完成")),
    ("time", ("time", "存活", "添加", "发布时间")),
    ("comments", ("comments", "评论", "評論")),
)
# NexusPHP 优惠图标：下载折扣与上传倍数。
PROMOTIONS: dict[str, tuple[float, float]] = {
    "free2up": (0.0, 2.0),
    "free": (0.0, 1.0),
    "2up": (1.0, 2.0),
    "50pctdown2up": (0.5, 2.0),
    "50pctdown": (0.5, 1.0),
    "30pctdown": (0.3, 1.0),
}
PROMOTION_CLASS = re.compile(r"\bpro_(free2up|50pctdown2up|free|2up|50pctdown|30pctdown)\b", re.I)
IMDB_LINK = re.compile(r"imdb\.com/title/(tt\d{5,10})", re.I)
SIZE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(B|Ki?B|Mi?B|Gi?B|Ti?B)\b", re.I)
SIZE_UNITS = {"b": 1, "kb": 1024, "kib": 1024, "mb": 1024**2, "mib": 1024**2,
              "gb": 1024**3, "gib": 1024**3, "tb": 1024**4, "tib": 1024**4}
# 登录页与权限提示：沿用 MoviePilot 的判断词，另加密码表单特征。
LOGIN_MARKERS = ("未登录", "登录 / 注册", "必须在登录后才能访问", "你需要启用cookies才能登录")
# 详情页上“种子不存在或已被删除”的提示：NexusPHP 简繁英语言包与常见改版（某站点写作“没有此 ID 的种子”）。
# “你没有该权限”既可能是种子不存在也可能是权限不足，不算删除。
SEARCH_CAPTCHA = re.compile(r"人机验证未通过|人機驗證未通過")
DELETED_MARKERS = re.compile(
    r"[没沒]有[该該此]\s*ID\s*的[种種]子|[种種]子不存在|[种種]子已被[删刪]除|No torrent with ID|Invalid ID|[无無]效的\s*ID",
    re.I,
)


def build_params(profile: SiteProfile, title: str, imdb_id: str | None) -> dict[str, Any]:
    """搜索参数：AND 模式、不计入站点热搜；IMDb 搜索按档案选择写法，不支持时改用片名。"""
    params: dict[str, Any] = dict(profile.extra_params)
    keyword = title
    if imdb_id and profile.imdb_search == "keyword":
        keyword = profile.imdb_format.format(imdb=imdb_id, imdb_num=imdb_id[2:])
    elif imdb_id and profile.imdb_search == "area":
        keyword = imdb_id
    params[profile.keyword_param] = keyword
    if profile.keyword_param == "search":
        # NexusPHP 的 search_area：0 = 标题，4 = IMDb 链接。
        params.update({"search_area": 4 if imdb_id and profile.imdb_search == "area" else 0, "search_mode": 0, "notnewword": 1})
    return params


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
_RE_REL_UNITS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"(\d+)\s*年"), 365),
    (re.compile(r"(\d+)\s*月"), 30),
    (re.compile(r"(\d+)\s*周"), 7),
    (re.compile(r"(\d+)\s*天"), 1),
)
_RE_RECENT_TIME = re.compile(r"\d+\s*(?:时|小时|分)")
_RE_FREE_TEXT = re.compile(r"(?:^|[\s_/.-])(freeleech|free)(?:[\s_/.-]|$)", re.I)
_RE_DL_HREF = re.compile(r"download\.php\?[^\"'\s<>]+")

_XP_CELLS = etree.XPath("./td|./th")
_XP_TD = etree.XPath("./td")
_XP_TH_OR_COLHEAD = etree.XPath("./th|./td[contains(@class,'colhead')]")
_XP_LINKS = etree.XPath(".//a[@href]")
_XP_HREFS = etree.XPath(".//a/@href")
_XP_FORMS = etree.XPath(".//form[@action]")
_XP_TITLES = etree.XPath(".//@title")
_XP_CLASSES = etree.XPath(".//@class")
_XP_FREE_ATTRS = etree.XPath(".//img/@src|.//img/@alt|.//@class")
_XP_PRO_HINTS = etree.XPath('.//img[starts-with(@class, "pro_")]/@onmouseover')
_XP_HEADER_DESC = etree.XPath(".//@alt|.//@title|.//@class")
_CSS_XP_CACHE: dict[str, etree.XPath] = {}


def _css_xpath(selector: str) -> etree.XPath:
    xp = _CSS_XP_CACHE.get(selector)
    if xp is None:
        xp = etree.XPath(GenericTranslator().css_to_xpath(selector))
        _CSS_XP_CACHE[selector] = xp
    return xp


def detect_interruption(final_path: str, html: str) -> None:
    """Cookie 能用不代表能搜：登录页、二次验证、维护公告、Cloudflare 都要明确报出来。"""
    path = (final_path or "").lower()
    head = html[:200_000]
    if path.endswith(("/login.php", "/takelogin.php")):
        raise CookieExpired()
    if _RE_2FA.search(path):
        raise TwoFactorRequired()
    if _RE_MAINT.search(path):
        raise SiteMaintenance()
    if "<title>Just a moment...</title>" in head:
        raise CloudflareChallenge()
    title = _RE_TITLE.search(head)
    if title and (title.group(1).strip() == "登录" or ":: 登录" in title.group(1)):
        raise CookieExpired()
    if ("password" in head or "passwd" in head or "PASSWORD" in head) and _RE_PWD_INPUT.search(head):
        if _RE_LOGIN_FORM.search(head) or _RE_USER_INPUT.search(head):
            raise CookieExpired()
    if any(marker in head for marker in LOGIN_MARKERS) and "logout.php" not in head:
        raise CookieExpired()
    if ("人机" in head or "人機" in head) and SEARCH_CAPTCHA.search(head):
        raise SearchCaptcha()
    if "challenges.cloudflare.com" in head[:5000] and "logout.php" not in head:
        raise CloudflareChallenge()


# 部分站点的下载按钮带时效签名（download.php?id=…&t=…&sign=…），约一小时后失效，提交时需要从详情页换新的。
SIGNED_DOWNLOAD = re.compile(r"download\.php\?id=(\d+)(?:&amp;|&)t=([^&\"'\s<>]+)(?:&amp;|&)sign=([^&\"'\s<>]+)")


def is_signed_download(url: str | None) -> bool:
    query = parse_qs(urlsplit(str(url or "")).query)
    return bool(query.get("t") and query.get("sign"))


def fresh_signed_download(html: str, torrent_id: str, base_url: str) -> str | None:
    """从详情页找到这个种子当前有效的签名下载地址（任意参数顺序，不含打包下载 type=zip）。"""
    for match in _RE_DL_HREF.finditer(html):
        raw_qs = match.group(0).split("?", 1)[1].replace("&amp;", "&")
        qs = parse_qs(raw_qs)
        if qs.get("type") == ["zip"]:
            continue
        if (qs.get("id") or [""])[0] == torrent_id and qs.get("t") and qs.get("sign"):
            return urljoin(base_url, f"download.php?id={torrent_id}&t={qs['t'][0]}&sign={qs['sign'][0]}")
    return None


def torrent_deleted(status_code: int, html: str) -> bool:
    """详情页是否表明种子已不存在；只认明确的提示，拿不准时按仍然存在处理。"""
    if status_code in (404, 410):
        return True
    return bool(DELETED_MARKERS.search(html[:200_000]))


def _text(element: Any) -> str:
    raw = element.text_content()
    return " ".join(raw.split()) if raw else ""


def _own_rows(table: Any) -> list[Any]:
    """列表表格自己的行：跳过单元格里嵌套的小表格，兼容行被 <form> 或 <tbody> 包住的站点。"""
    return [row for row in table.iter("tr") if next(row.iterancestors("table"), None) is table]


def _header_columns(row: Any, profile: SiteProfile) -> dict[str, int]:
    columns: dict[str, int] = {}
    for index, cell in enumerate(_XP_CELLS(row)):
        field = None
        if profile.header_by_sort:
            for link in _XP_HREFS(cell):
                match = _RE_SORT.search(link)
                if match and match.group(1) in SORT_COLUMNS:
                    field = SORT_COLUMNS[match.group(1)]
                    break
        if field is None:
            described = " ".join([_text(cell), *_XP_HEADER_DESC(cell)]).lower()
            field = next((name for name, words in HEADER_WORDS if any(word.lower() in described for word in words)), None)
        if field and field not in columns:
            columns[field] = index
    return columns


def _number(text: str) -> int:
    match = _RE_NUM.search(text or "")
    return int(match.group(0).replace(",", "")) if match else 0


def _size(text: str) -> int:
    match = SIZE.search(text or "")
    if not match:
        return 0
    return int(float(match.group(1).replace(",", ".")) * SIZE_UNITS[match.group(2).lower()])


def _publish_time(cell: Any, now: datetime) -> str | None:
    """时间列：优先读 title 里的完整时间，其次是日期文字或“2月 3天”这类存活时间。"""
    cell_text = _text(cell)
    for value in (*_XP_TITLES(cell), cell_text):
        match = _RE_DATE.search(value)
        if match:
            return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    if "昨天" in cell_text:
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    days = 0
    for pattern, factor in _RE_REL_UNITS:
        match = pattern.search(cell_text)
        if match:
            days += int(match.group(1)) * factor
    return (now - timedelta(days=days)).strftime("%Y-%m-%d") if days or _RE_RECENT_TIME.search(cell_text) else None


PROMOTION_UNTIL = re.compile(r"title\s*=\s*(?:&quot;|[\"'])?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _promotion_until(row: Any) -> str | None:
    """促销图标的悬浮提示里有“剩余时间：<span title=到期时间>”；没有时限的促销没有这一段。"""
    for hint in _XP_PRO_HINTS(row):
        match = PROMOTION_UNTIL.search(str(hint))
        if match:
            return match.group(1)
    return None


def _promotion(row: Any) -> tuple[float, float, list[str]]:
    classes = " ".join(_XP_CLASSES(row))
    match = PROMOTION_CLASS.search(classes) if "pro_" in classes or "PRO_" in classes else None
    if match:
        down, up = PROMOTIONS[match.group(1).lower()]
    else:
        attrs = " ".join(_XP_FREE_ATTRS(row))
        if ("free" in attrs or "FREE" in attrs or "Free" in attrs) and _RE_FREE_TEXT.search(attrs):
            down, up = 0.0, 1.0
        else:
            down, up = 1.0, 1.0
    labels = []
    if down == 0:
        labels.append("FREE")
    elif down < 1:
        labels.append(f"{int(down * 100)}%")
    if up > 1:
        labels.append(f"{up:g}X")
    return down, up, labels


def parse_page(html: str, profile: SiteProfile, base_url: str, *, now: datetime | None = None) -> list[Torrent]:
    """解析一页搜索结果（纯函数，测试直接喂保存下来的页面）。"""
    now = now or datetime.now()
    document = lxml.html.fromstring(html)
    detail_regex, download_regex = profile.detail_regex, profile.download_regex
    tables = _css_xpath(profile.list_selector)(document)
    if not tables:
        scored = [
            (sum(1 for row in _own_rows(table) if any(detail_regex.search(href) for href in _XP_HREFS(row))), table)
            for table in document.iter("table")
        ]
        tables = [table for count, table in sorted(scored, key=lambda pair: -pair[0]) if count][:1]
    if not tables:
        return []
    rows = _own_rows(tables[0])
    header = next((row for row in rows if _XP_TH_OR_COLHEAD(row)), None)
    if header is None and rows and not any(detail_regex.search(href) for href in _XP_HREFS(rows[0])):
        header = rows[0]
    columns = _header_columns(header, profile) if header is not None else {}
    results: dict[str, Torrent] = {}
    has_seeders_col = "seeders" in columns or "peers" in columns
    for row in rows:
        if row is header:
            continue
        links = _XP_LINKS(row)
        detail = None
        download = None
        imdb = None
        for link in links:
            href = link.get("href", "")
            if detail is None and detail_regex.search(href):
                detail = link
            if download is None and download_regex.search(href):
                download = href
            if imdb is None and "imdb.com/title/" in href:
                m_imdb = IMDB_LINK.search(href)
                if m_imdb:
                    imdb = "tt" + m_imdb.group(1)[2:].zfill(7)
        if detail is None:
            continue
        method = "get"
        if not download:
            action = next((form.get("action") for form in _XP_FORMS(row) if download_regex.search(form.get("action", ""))), None)
            download, method = action, "post"
        if not download:
            continue
        detail_text = _text(detail)
        title = (detail.get("title") or detail_text).strip()
        if not title:
            continue
        cells = _XP_TD(row)
        n_cells = len(cells)
        cell_texts: dict[int, str] = {}

        def _ct(idx: int) -> str:
            val = cell_texts.get(idx)
            if val is None:
                val = _text(cells[idx])
                cell_texts[idx] = val
            return val

        def value(field: str) -> str:
            idx = columns.get(field)
            return _ct(idx) if idx is not None and idx < n_cells else ""

        seeders, leechers = _number(value("seeders")), _number(value("leechers"))
        grabs = _number(value("grabs"))
        if not has_seeders_col:
            size_index = next((index for index in range(n_cells) if SIZE.search(_ct(index))), None)
            counts = [_number(_ct(i)) for i in range(size_index + 1, n_cells) if _RE_DIGITS_ONLY.fullmatch(_ct(i))] if size_index is not None else []
            seeders, leechers, grabs = (counts + [0, 0, 0])[:3]
        peers_str = value("peers")
        if peers_str:
            peers = _RE_PEERS.fullmatch(peers_str)
            if peers:
                seeders, leechers = _number(peers.group(1)), _number(peers.group(2))
        size_text = value("size") or next((_ct(i) for i in range(n_cells) if SIZE.search(_ct(i))), "")
        detail_cell = next(detail.iterancestors("td"), None)
        description = _text(detail_cell).replace(detail_text, "", 1).strip()[:200] if detail_cell is not None else ""
        down, up, labels = _promotion(row)
        promotion_until = _promotion_until(row) if down < 1 or up > 1 else None
        time_idx = columns.get("time")
        time_cell = cells[time_idx] if time_idx is not None and time_idx < n_cells else None
        torrent = Torrent(
            title=title,
            description=description,
            detail_url=urljoin(base_url, detail.get("href")),
            download_url=urljoin(base_url, download),
            size=_size(size_text),
            seeders=seeders,
            leechers=leechers,
            grabs=grabs,
            publish_time=_publish_time(time_cell, now) if time_cell is not None else None,
            download_factor=down,
            upload_factor=up,
            imdb_id=imdb,
            download_method=method,
            labels=labels,
            promotion_until=promotion_until,
        )
        current = results.get(torrent.download_url)
        if current is None or torrent.size > current.size:
            results[torrent.download_url] = torrent
    return list(results.values())
