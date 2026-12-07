"""同一发布的跨站聚类（置换不变与传递性）。"""
from __future__ import annotations
from typing import Any
from ..util import resource_fingerprint, to_int
SIZE_TOLERANCE = 0.01
class ReleaseClusters:
    def __init__(self) -> None:
        self._buckets: dict[tuple[str, str], list[list[Any]]] = {}
    def key(self, title: str, size: Any, group: str | None, resolution: str | None) -> str:
        sz, gk, rk = to_int(size), str(group or "").strip().casefold(), str(resolution or "").strip().casefold()
        if not gk or not rk or sz <= 0:
            return resource_fingerprint(title, sz or None)
        bucket = self._buckets.setdefault((gk, rk), [])
        matched = [i for i, c in enumerate(bucket) if (c[0] <= sz <= c[1]) or abs(c[0] - sz) <= max(c[0], sz) * SIZE_TOLERANCE or abs(c[1] - sz) <= max(c[1], sz) * SIZE_TOLERANCE]
        if matched:
            first = bucket[matched[0]]
            first[0], first[1] = min(first[0], sz), max(first[1], sz)
            for idx in reversed(matched[1:]):
                other = bucket.pop(idx)
                first[0], first[1] = min(first[0], other[0]), max(first[1], other[1])
            return first[2]
        k = f"release:{gk}:{rk}:{sz}"
        bucket.append([sz, sz, k])
        return k
def cluster_releases(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    buckets: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
    fallback: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        sz, gk, rk = to_int(item.get("size")), str(item.get("group_name") or "").strip().casefold(), str(item.get("resolution") or "").strip().casefold()
        if not gk or not rk or sz <= 0:
            fallback.setdefault(resource_fingerprint(item["title"], sz or None), []).append(item)
        else:
            buckets.setdefault((gk, rk), []).append((sz, item))
    groups: list[list[dict[str, Any]]] = list(fallback.values())
    for entries in buckets.values():
        entries.sort(key=lambda pair: pair[0])
        cur, prev = [entries[0][1]], entries[0][0]
        for sz, item in entries[1:]:
            if sz - prev <= sz * SIZE_TOLERANCE:
                cur.append(item)
            else:
                groups.append(cur)
                cur = [item]
            prev = sz
        groups.append(cur)
    return groups
