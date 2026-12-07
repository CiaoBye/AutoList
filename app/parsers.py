"""站点 HTML 表格解析器与数值工具。"""
from __future__ import annotations
import re
from html.parser import HTMLParser
from typing import Any
from .config import settings
from .util import to_float, to_int
_SIZE_UNITS = {"b": 1, "kb": 1024, "kib": 1024, "mb": 1024**2, "mib": 1024**2, "gb": 1024**3, "gib": 1024**3, "tb": 1024**4, "tib": 1024**4, "pb": 1024**5, "pib": 1024**5}
class AccountTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.text: list[str] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._row = []
        elif t in {"td", "th"} and self._row is not None:
            self._cell = []
    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"td", "th"} and self._row is not None and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", " ".join(self._cell)).strip())
            self._cell = None
        elif t == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None
    def handle_data(self, data: str) -> None:
        if data.strip():
            self.text.append(data)
        if self._cell is not None:
            self._cell.append(data)
def human_size_bytes(value: Any) -> int | None:
    if isinstance(value, (int, float)):
        return max(0, to_int(value))
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(B|Ki?B|Mi?B|Gi?B|Ti?B|Pi?B)\b", str(value or ""), re.I)
    return to_int(to_float(m.group(1).replace(",", ".")) * _SIZE_UNITS[m.group(2).lower()]) if m else None
def numeric_value(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return to_float(value)
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(value or "").replace(",", ""))
    return to_float(m.group(0)) if m else None
def site_proxy(site: dict[str, Any]) -> str | None:
    return settings.outbound_proxy_url if settings.pt_proxy_enabled and site.get("proxy") and settings.outbound_proxy_url else None
