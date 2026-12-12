"""站点档案：描述一个站点怎么搜、结果在哪、链接长什么样。"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse
NEXUS_DETAIL = r"(?<![a-z])details\.php\?[^#]*\bid=\d+"
NEXUS_DOWNLOAD = r"(?<![a-z])download\.php\?"
@dataclass(frozen=True)
class SiteProfile:
    key: str
    framework: str = "nexusphp"
    domains: tuple[str, ...] = ()
    search_path: str = "torrents.php"
    keyword_param: str = "search"
    extra_params: dict[str, str] = field(default_factory=dict)
    imdb_search: str | None = "area"
    imdb_format: str = "{imdb}"
    list_selector: str = "table.torrents"
    detail_pattern: str = NEXUS_DETAIL
    download_pattern: str = NEXUS_DOWNLOAD
    header_by_sort: bool = True
    hit_and_run: bool = False
    def matches(self, host: str) -> bool:
        return any(host == d or host.endswith(f".{d}") for d in self.domains)
    @property
    def detail_regex(self) -> re.Pattern[str]:
        return re.compile(self.detail_pattern, re.I)
    @property
    def download_regex(self) -> re.Pattern[str]:
        return re.compile(self.download_pattern, re.I)
NEXUSPHP = SiteProfile(key="nexusphp")
PROFILES: tuple[SiteProfile, ...] = (
    SiteProfile(
        key="alt_layout", domains=("totheglory.im",), search_path="browse.php", keyword_param="search_field",
        extra_params={"c": "M"}, imdb_search="keyword", imdb_format="imdb{imdb_num}", list_selector="#torrent_table",
        detail_pattern=r"(?:^|/)t/\d+/?$", download_pattern=r"(?:^|/)dl/\d+/", header_by_sort=False, hit_and_run=True,
    ),
    SiteProfile(key="official_api_site", framework="official_api", domains=("uhddolby.com", "hddolby.com")),
)
def profile_for(base_url: str, *, has_api_key: bool = False) -> SiteProfile:
    host = (urlparse(str(base_url or "")).hostname or "").lower()
    for profile in PROFILES:
        if profile.matches(host):
            return NEXUSPHP if profile.framework.endswith("_api") and not has_api_key else profile
    return NEXUSPHP
