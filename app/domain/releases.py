"""同一发布的判断：跨站转载的同一种子，标题写法常不同，但制作组、分辨率与体积一致。"""

from __future__ import annotations

from typing import Any

from ..util import resource_fingerprint, to_int

# 站点页面显示的体积多保留两位小数（如 13.22 GB），各站换算后会有少量出入。
SIZE_TOLERANCE = 0.01


class ReleaseClusters:
    """逐条或成批归类资源，返回所属发布的键；同一部影片用一个实例。

    制作组与分辨率都识别到、且体积相差不超过 1% 时视为同一发布；
    使用按 (group, resolution) 分桶 + 区间合并保持置换不变与传递性。"""

    def __init__(self) -> None:
        self._buckets: dict[tuple[str, str], list[list[Any]]] = {}

    def key(self, title: str, size: Any, group: str | None, resolution: str | None) -> str:
        size_bytes = to_int(size)
        group_key = str(group or "").strip().casefold()
        resolution_key = str(resolution or "").strip().casefold()
        if not group_key or not resolution_key or size_bytes <= 0:
            return resource_fingerprint(title, size_bytes or None)
        bucket = self._buckets.setdefault((group_key, resolution_key), [])
        # Merge any clusters whose [min_size, max_size] interval is within SIZE_TOLERANCE of size_bytes
        matched = [
            idx for idx, cl in enumerate(bucket)
            if (cl[0] <= size_bytes <= cl[1])
            or abs(cl[0] - size_bytes) <= max(cl[0], size_bytes) * SIZE_TOLERANCE
            or abs(cl[1] - size_bytes) <= max(cl[1], size_bytes) * SIZE_TOLERANCE
        ]
        if matched:
            first = bucket[matched[0]]
            first[0] = min(first[0], size_bytes)
            first[1] = max(first[1], size_bytes)
            for idx in reversed(matched[1:]):
                other = bucket.pop(idx)
                first[0] = min(first[0], other[0])
                first[1] = max(first[1], other[1])
            return first[2]
        key = f"release:{group_key}:{resolution_key}:{size_bytes}"
        bucket.append([size_bytes, size_bytes, key])
        return key


def cluster_releases(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Order-independent connected-component clustering by (group, resolution) and 1% size tolerance."""
    buckets: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
    fallback: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        size_bytes = to_int(item.get("size"))
        group_key = str(item.get("group_name") or "").strip().casefold()
        resolution_key = str(item.get("resolution") or "").strip().casefold()
        if not group_key or not resolution_key or size_bytes <= 0:
            fp = resource_fingerprint(item["title"], size_bytes or None)
            fallback.setdefault(fp, []).append(item)
        else:
            buckets.setdefault((group_key, resolution_key), []).append((size_bytes, item))
    groups: list[list[dict[str, Any]]] = list(fallback.values())
    for entries in buckets.values():
        entries.sort(key=lambda pair: pair[0])
        current_group = [entries[0][1]]
        prev_size = entries[0][0]
        for sz, item in entries[1:]:
            if sz - prev_size <= sz * SIZE_TOLERANCE:
                current_group.append(item)
            else:
                groups.append(current_group)
                current_group = [item]
            prev_size = sz
        groups.append(current_group)
    return groups
