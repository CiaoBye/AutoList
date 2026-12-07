"""Movie candidate parsing and deterministic AutoList policy evaluation."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from .util import to_int

NESTED_QUANTIFIER = re.compile(r"\([^()]*[+*][^()]*\)\s*[+*{]")


def _has_uneven_alternation(rule: str) -> bool:
    stack: list[int] = []
    for index, char in enumerate(rule):
        if char == "(":
            stack.append(index)
        elif char == ")" and stack:
            inner = rule[stack.pop() + 1:index]
            if rule[index + 1:index + 2] in ("*", "+", "{"):
                inner = inner[2:] if inner.startswith("?:") else inner
                if "|" in inner:
                    parts = inner.split("|")
                    if len({len(p) for p in parts}) > 1 or any(ch in p for p in parts for ch in (".", "[", "\\", "?")) or len({p.casefold() for p in parts}) < len(parts):
                        return True
    return False


def _has_nested_quantifier(rule: str) -> bool:
    if re.search(r"[+*][+*{]", rule):
        return True
    stack: list[int] = []
    for index, char in enumerate(rule):
        if char == "(":
            stack.append(index)
        elif char == ")" and stack:
            inner = rule[stack.pop() + 1:index]
            if re.search(r"[+*{]", inner) and rule[index + 1:index + 2] in ("*", "+", "{"):
                return True
    return False


BUILTIN_RELEASE_GROUP_RULES: tuple[tuple[str, str], ...] = (
    ("ADE", r"ADE"), ("FRDS", r"FRDS"), ("HDS", r"HDS(?:ky|TV|WEB|)"), ("HDS", r"AQLJ"),
    ("CHD", r"CHD(?:Bits|HKTV|TV|WEB|)"), ("CHD", r"StBOX|OneHD|Lee|xiaopie"), ("CMCT", r"CMCT(?:V|)"),
    ("0FF", r"FF(?:(?:A|WE)B|CD|E(?:DU|B)|TV)"), ("AUDIENCES", r"Audies|AD(?:Audio|E(?:book|)|Music|Web)"),
    ("BEITAI", r"BeiTai"), ("BTSCHOOL", r"Bts(?:CHOOL|HD|PAD|TV)|Zone"), ("CARPT", r"CarPT"),
    ("TLF", r"(?:(?:iNT|(?:HALFC|Mini(?:S|H|FH)D))-|)TLF"), ("GAINBOUND", r"(?:DG|GBWE)B"),
    ("HARES", r"Hares(?:(?:M|T)V|Web|)"), ("HDAREA", r"HDA(?:pad|rea|TV)|EPiC"),
    ("HDCHINA", r"HDC(?:hina|TV|)|k9611|tudou|iHD"), ("HDDOLBY", r"D(?:ream|BTV)|(?:HD|QHstudI)o"),
    ("HDFANS", r"beAst(?:TV|)"), ("HDHOME", r"HDH(?:ome|Pad|TV|WEB|)"), ("HDPT", r"HDPT(?:Web|)"),
    ("HDZONE", r"HDZ(?:one|)"), ("HHWEB", r"HHWEB"), ("HTPT", r"HTPT"), ("YUMI", r"Yumi"), ("CXCY", r"cXcY"),
    ("LEMONHD", r"L(?:eague(?:(?:C|H)D|(?:M|T)V|NF|WEB)|HD)|i18n|CiNT"), ("MTEAM", r"MTeam(?:TV|)|MPAD|MWeb"),
    ("OURBITS", r"Our(?:Bits|TV)|FLTTH|Ao|PbK|MGs|iLove(?:HD|TV)"), ("PANDA", r"Panda|AilMWeb"),
    ("PIGGO", r"PiGo(?:NF|(?:H|WE)B)"), ("PTER", r"PTer(?:DIY|Game|(?:M|T)V|WEB|)"),
    ("PTHOME", r"PTH(?:Audio|eBook|music|ome|tv|WEB|)"),
    ("PTSBAO", r"PTsbao|OPS|F(?:Fans(?:AIeNcE|BD|D(?:VD|IY)|TV|WEB)|HDMv)|SGXT"), ("PUTAO", r"PuTao"),
    ("SHARKPT", r"Shark(?:WEB|DIY|TV|MV|)"), ("TJUPT", r"TJUPT"), ("TTG", r"TTG|WiKi|NGB|DoA|(?:ARi|ExRE)N"),
    ("BMDru", r"BMDru"), ("BEYONDHD", r"BeyondHD"), ("BTN", r"BTN"), ("CFANDORA", r"Cfandora"),
    ("CTRLHD", r"CtrlHD"), ("CMRG", r"CMRG"), ("DON", r"DON"), ("EVO", r"EVO"), ("FLUX", r"FLUX"),
    ("HONEY", r"HONE(?:yG|)"), ("NTB", r"NTb"), ("NTG", r"NTG"), ("NOGROUP", r"NoGroup"),
    ("PANDAMOON", r"PandaMoon"), ("SMURF", r"SMURF"), ("TEPES", r"TEPES"), ("FURY", r"Fury"),
    ("SPM", r"SPM"), ("TAENGOO", r"Taengoo"), ("TROLLHD", r"TrollHD"), ("ANI", r"ANi"),
    ("HYSUB", r"HYSUB"), ("KTXP", r"KTXP"), ("LOLIHOUSE", r"LoliHouse"), ("MCE", r"MCE"),
    ("NEKOMOE", r"Nekomoe kissaten"), ("SWEETSUB", r"SweetSub"), ("MINGY", r"MingY"),
    ("RAWS", r"(?:Lilith|NC)-Raws"), ("FROG", r"FROG(?:E|Web|)"), ("UBITS", r"UB(?:its|WEB|TV)"),
    ("喵萌奶茶屋", r"喵萌奶茶屋"), ("织梦字幕组", r"织梦字幕组"), ("银色子弹字幕组", r"银色子弹字幕组"),
    ("绿茶字幕组", r"绿茶字幕组"), ("枫叶字幕组", r"枫叶字幕组"), ("猎户手抄部", r"猎户手抄部"),
    ("漫猫字幕社", r"漫猫字幕社"), ("霜庭云花SUB", r"霜庭云花Sub"), ("北宇治字幕组", r"北宇治字幕组"),
    ("氢气烤肉架", r"氢气烤肉架"), ("云歌字幕组", r"云歌字幕组"), ("萌樱字幕组", r"萌樱字幕组"),
    ("极影字幕社", r"极影字幕社"), ("悠哈璃羽字幕社", r"悠哈璃羽字幕社"), ("拨雪寻春", r"❀拨雪寻春❀"),
    ("沸羊羊", r"沸羊羊(?:制作|字幕组)"), ("樱都字幕组", r"(?:桜|樱)都字幕组"),
)
KNOWN_GROUP_CODECS: dict[str, str] = {"FURY": "x265", "SPM": "x264"}
DEFAULT_HARD_EXCLUSIONS: tuple[dict[str, Any], ...] = tuple(
    {"id": eid, "label": label, "enabled": True}
    for eid, label in (
        ("diy", "DIY"), ("remux", "REMUX"), ("webdl", "WEB-DL / WEBDL"), ("webrip", "WEBRip"),
        ("bdmv", "BDMV"), ("iso", "ISO"), ("complete_bluray", "COMPLETE BLU-RAY"),
        ("full_bluray", "FULL BLU-RAY"), ("raw_disc", "原盘结构 / AVC、MPEG-2 原盘"),
    )
)
DEFAULT_POLICY: dict[str, Any] = {
    "profiles": [
        {"id": "primary_x265", "label": "首选 x265", "enabled": True, "codecs": ["x265"], "groups": ["ADE", "FRDS", "HDS", "CHD"], "tier": 1},
        {"id": "fallback_x264", "label": "保底 x264", "enabled": True, "codecs": ["x264"], "groups": ["CMCT"], "tier": 2},
    ],
    "resolution_order": ["2160p", "1080p"],
    "hard_exclusions": list(DEFAULT_HARD_EXCLUSIONS),
    "custom_release_groups": [],
    "candidate_limit": 6,
}
_BLOCKED_OVERRIDE_MARKERS = ("片名不匹配", "IMDb 编号不匹配", "0 人做种", "已被站点删除", "冒用组名", "不高于现有")


@lru_cache(maxsize=256)
def _exclusion_overridable_str(text: str) -> bool:
    return bool(text) and not any(m in text for m in _BLOCKED_OVERRIDE_MARKERS)


def exclusion_overridable(reason: Any) -> bool:
    return bool(reason) and _exclusion_overridable_str(reason if type(reason) is str else str(reason))


def short_exclusion_reason(reason: Any) -> str:
    return str(reason or "").strip().replace("WEB-DL / WEBDL", "WEB-DL").removesuffix(" 不在电影策略范围") or "不符合入馆标准"


def normalized_policy(value: Any) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    profiles = source.get("profiles") if isinstance(source.get("profiles"), list) else DEFAULT_POLICY["profiles"]
    cleaned: list[dict[str, Any]] = []
    for index, p in enumerate(profiles[:8]):
        if not isinstance(p, dict):
            continue
        codecs = list(dict.fromkeys(str(i).strip().lower() for i in p.get("codecs", []) if str(i).strip()))
        groups = list(dict.fromkeys(str(i).strip().upper() for i in p.get("groups", []) if str(i).strip()))
        if codecs and groups:
            cleaned.append({
                "id": str(p.get("id") or f"profile_{index + 1}")[:40], "label": str(p.get("label") or f"策略 {index + 1}")[:40],
                "enabled": bool(p.get("enabled", True)), "codecs": codecs, "groups": groups, "tier": max(1, min(to_int(p.get("tier"), index + 1), 9)),
            })
    if not cleaned:
        cleaned = [dict(i) for i in DEFAULT_POLICY["profiles"]]
    defaults = {i["id"]: i for i in DEFAULT_HARD_EXCLUSIONS}
    configured = {str(i.get("id")): i for i in source.get("hard_exclusions", []) if isinstance(i, dict) and i.get("id") in defaults}
    exclusions = [{**d, "enabled": bool(configured.get(rid, {}).get("enabled", d["enabled"]))} for rid, d in defaults.items()]
    res = list(dict.fromkeys(v for v in source.get("resolution_order", []) if v in {"2160p", "1080p", "720p"})) or list(DEFAULT_POLICY["resolution_order"])
    return {
        "profiles": cleaned, "resolution_order": res, "hard_exclusions": exclusions,
        "custom_release_groups": merge_custom_rules(source.get("custom_release_groups", [])),
        "candidate_limit": max(1, min(to_int(source.get("candidate_limit"), 6), 20)),
    }


def merge_custom_rules(values: Any) -> list[str]:
    if isinstance(values, str):
        values = values.splitlines()
    if not isinstance(values, list):
        return []
    builtins, seen, result = {p.casefold() for _, p in BUILTIN_RELEASE_GROUP_RULES}, set(), []
    for value in values:
        rule = str(value or "").strip()
        key = rule.casefold()
        if not rule or key in seen or key in builtins:
            continue
        if len(rule) > 160:
            raise ValueError("单条自定义制作组规则不能超过 160 个字符")
        try:
            re.compile(rule, re.I)
        except re.error as exc:
            raise ValueError(f"无效的制作组规则：{rule}") from exc
        if NESTED_QUANTIFIER.search(rule) or _has_nested_quantifier(rule):
            raise ValueError("规则包含嵌套量词（如 (?:A+)+），可能造成匹配性能问题")
        if _has_uneven_alternation(rule):
            raise ValueError("规则包含不等长交替分支的量词（如 (a|aa)+），可能造成匹配性能问题")
        seen.add(key)
        result.append(rule)
    return result[:300]


def release_group_catalog(policy: dict[str, Any]) -> dict[str, Any]:
    custom = merge_custom_rules(policy.get("custom_release_groups", []))
    return {
        "builtin_count": len(BUILTIN_RELEASE_GROUP_RULES), "custom_count": len(custom),
        "merged_count": len(BUILTIN_RELEASE_GROUP_RULES) + len(custom),
        "builtin_names": list(dict.fromkeys(n for n, _ in BUILTIN_RELEASE_GROUP_RULES)), "custom_rules": custom,
    }


_AT_SITE_RE = re.compile(r"@[A-Za-z0-9._-]+")
_LEFT_BOUND, _RIGHT_BOUND = r"(?<=[\-@\[￡【&._\s])", r"(?=$|[@.\s\]\[】&/_-])"
_DELIM_TO_SPACE = str.maketrans({ch: " " for ch in "-@[￡【&._\t\r\n]/】"})


def _expand_group_pattern(pat: str) -> list[str]:
    parts, depth, cur = [], 0, []
    for ch in pat:
        depth += (ch == "(") - (ch == ")")
        if ch == "|" and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    if len(parts) > 1:
        return [x for p in parts for x in _expand_group_pattern(p)]
    if (idx := pat.find("(?:")) == -1:
        return [pat]
    depth = 0
    for j in range(idx, len(pat)):
        depth += (pat[j] == "(") - (pat[j] == ")")
        if depth == 0:
            return [pat[:idx] + m + r for m in _expand_group_pattern(pat[idx + 3:j]) for r in _expand_group_pattern(pat[j + 1:])]
    return [pat]


_GROUP_EXACT_MAP: dict[str, tuple[int, str]] = {}
_multi_acc: list[tuple[int, str, str]] = []
_delim_set = set("-@[￡【&._ \t\r\n]/】")
for _rank, (_gname, _gpat) in enumerate(BUILTIN_RELEASE_GROUP_RULES):
    _up = _gname.upper()
    for _form in _expand_group_pattern(_gpat):
        if any(c in _delim_set for c in _form):
            if _up != "TLF":
                _multi_acc.append((_rank, _up, _form.lower()))
        else:
            _GROUP_EXACT_MAP.setdefault(_form.lower(), (_rank, _up))
_GROUP_MULTI_TOKENS = tuple(_multi_acc)
_CUSTOM_GROUP_CACHE: dict[tuple[str, ...], re.Pattern[str] | None] = {}


def _compiled_custom_group(rules: tuple[str, ...]) -> re.Pattern[str] | None:
    if not rules:
        return None
    if (cached := _CUSTOM_GROUP_CACHE.get(rules)) is not None:
        return cached
    pat = re.compile(f"{_LEFT_BOUND}(?:{'|'.join(f'({r})' for r in rules)}){_RIGHT_BOUND}", re.I)
    if len(_CUSTOM_GROUP_CACHE) > 64:
        _CUSTOM_GROUP_CACHE.clear()
    _CUSTOM_GROUP_CACHE[rules] = pat
    return pat


def match_release_group(title: str, policy: dict[str, Any], _custom_re: re.Pattern[str] | None = None, _has_custom: bool | None = None) -> str | None:
    cleaned = _AT_SITE_RE.sub(" ", title) if "@" in title else title
    lower, best_rank, best_name, gmap = cleaned.lower(), 10**9, None, _GROUP_EXACT_MAP
    for tok in lower.translate(_DELIM_TO_SPACE).split():
        if (hit := gmap.get(tok)) is not None and hit[0] < best_rank:
            best_rank, best_name = hit
            if best_rank == 0:
                return best_name
    if "raws" in lower or "kissaten" in lower:
        for rank, name, phrase in _GROUP_MULTI_TOKENS:
            if rank < best_rank and phrase in lower:
                best_rank, best_name = rank, name
    if best_name is not None or _has_custom is False:
        return best_name
    custom_re = _custom_re if _custom_re is not None else _compiled_custom_group(tuple(merge_custom_rules(policy.get("custom_release_groups", []))))
    if custom_re is not None:
        best_match, best_c = None, 10**9
        for m in custom_re.finditer(f" {cleaned} "):
            if m.lastindex is not None and m.lastindex < best_c:
                best_c, best_match = m.lastindex, m
        if best_match is not None:
            return str(best_match.group(0)).upper()
    return None


MULTI_RESOLUTION = re.compile(r"(?<![0-9])(2160|1440|1080|720|576|480)[PI](?![0-9A-Z])", re.I)
_RE_4K = re.compile(r"(?:^|\W)4K(?:$|\W)")
_RE_AVC = re.compile(r"(?:^|[ ._-])AVC(?:$|[ ._-])")
_RE_WEBDL = re.compile(r"WEB[ ._-]?DL")
_RE_WEBRIP = re.compile(r"WEB[ ._-]?RIP")
_RE_RAW_CODEC = re.compile(r"(?:^|[ ._-])(?:AVC|MPEG[ ._-]?2)(?:$|[ ._-])")
_RE_REENCODE = re.compile(r"(?:^|[ ._-])RE(?:-|_)?ENCODE(?:$|[ ._-])")
_HARD_CHECKS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("diy", "包含 DIY", re.compile(r"DIY")),
    ("remux", "包含 REMUX", re.compile(r"(?:^|[ ._-])REMUX(?:$|[ ._-])")),
    ("webdl", "WEB-DL / WEBDL 不在电影策略范围", _RE_WEBDL),
    ("webrip", "WEBRip 不在电影策略范围", _RE_WEBRIP),
    ("bdmv", "检测到 BDMV 原盘结构", re.compile(r"(?:^|[ ._-])BDMV(?:$|[ ._-])")),
    ("iso", "检测到 ISO 原盘镜像", re.compile(r"(?:^|[ ._-])ISO(?:$|[ ._-])")),
    ("complete_bluray", "检测到 COMPLETE BLU-RAY", re.compile(r"COMPLETE[ ._-]+BLU[ ._-]?RAY")),
    ("full_bluray", "检测到 FULL BLU-RAY", re.compile(r"FULL[ ._-]+BLU[ ._-]?RAY")),
)
_ALL_HARD_DEFAULT_RE = re.compile(
    r"(DIY)|((?:^|[ ._-])REMUX(?:$|[ ._-]))|(WEB[ ._-]?DL)|(WEB[ ._-]?RIP)|"
    r"((?:^|[ ._-])BDMV(?:$|[ ._-]))|((?:^|[ ._-])ISO(?:$|[ ._-]))|"
    r"(COMPLETE[ ._-]+BLU[ ._-]?RAY)|(FULL[ ._-]+BLU[ ._-]?RAY)"
)
_ALL_HARD_REASONS = tuple(r for _, r, _ in _HARD_CHECKS)
_ALL_HARD_IDS = frozenset(i["id"] for i in DEFAULT_HARD_EXCLUSIONS)


def parse_resolution(upper: str) -> str:
    if "2160P" in upper or ("4K" in upper and _RE_4K.search(upper)):
        return "2160p"
    if "1080P" in upper or "1080I" in upper:
        return "1080p"
    return "720p" if "720P" in upper else "其他"


def parse_codec(upper: str) -> str:
    if "X265" in upper or "H.265" in upper or "H265" in upper or "HEVC" in upper:
        return "x265"
    if "X264" in upper or "H.264" in upper or "H264" in upper or ("AVC" in upper and _RE_AVC.search(upper)):
        return "x264"
    return "其他"


def parse_source(upper: str) -> str:
    if "REMUX" in upper:
        return "REMUX"
    if "WEB" in upper:
        if _RE_WEBDL.search(upper):
            return "WEB-DL"
        if _RE_WEBRIP.search(upper):
            return "WEBRIP"
    return "BLURAY" if ("BLURAY" in upper or "BLU-RAY" in upper or "BDRIP" in upper) else "其他"


def _hard_exclusion_upper(upper: str, enabled: frozenset[str]) -> str | None:
    if enabled == _ALL_HARD_IDS:
        if ("DIY" in upper or "REMUX" in upper or "WEB" in upper or "BDMV" in upper or "ISO" in upper or "COMPLETE" in upper or "FULL" in upper):
            if (m := _ALL_HARD_DEFAULT_RE.search(upper)) is not None and m.lastindex is not None:
                return _ALL_HARD_REASONS[m.lastindex - 1]
    else:
        for rid, reason, pat in _HARD_CHECKS:
            if rid in enabled and pat.search(upper):
                return reason
    if (
        "raw_disc" in enabled and ("AVC" in upper or "MPEG" in upper)
        and ("BLURAY" in upper or "BLU-RAY" in upper or "UHD BD" in upper) and _RE_RAW_CODEC.search(upper)
        and not any(k in upper for k in ("X264", "X265", "H264", "H265", "H.264", "H.265", "HEVC", "BDRIP"))
        and not _RE_REENCODE.search(upper)
    ):
        return "检测到 AVC / MPEG-2 完整蓝光原盘结构"
    return None


def hard_exclusion_reason(title: str, policy: dict[str, Any]) -> str | None:
    return _hard_exclusion_upper(title.upper(), frozenset(i["id"] for i in policy.get("hard_exclusions", []) if i.get("enabled")))


class _CompiledPolicy:
    __slots__ = ("policy", "enabled_exclusions", "profile_map", "res_rank", "custom_re", "has_custom")

    def __init__(self, policy: dict[str, Any]) -> None:
        self.policy = policy
        self.enabled_exclusions = frozenset(i["id"] for i in policy["hard_exclusions"] if i.get("enabled"))
        pmap: dict[tuple[str, str], dict[str, Any]] = {}
        for item in policy["profiles"]:
            if item["enabled"]:
                for c in item["codecs"]:
                    for g in item["groups"]:
                        pmap.setdefault((c, g), item)
        self.profile_map = pmap
        self.res_rank = {res: idx for idx, res in enumerate(policy["resolution_order"])}
        custom = tuple(policy["custom_release_groups"])
        self.has_custom, self.custom_re = bool(custom), _compiled_custom_group(custom) if custom else None


_DEFAULT_COMPILED = _CompiledPolicy(normalized_policy(DEFAULT_POLICY))
_POLICY_CACHE: dict[str, _CompiledPolicy] = {}


def _compile_policy(policy_value: Any) -> _CompiledPolicy:
    if policy_value is DEFAULT_POLICY or policy_value is None:
        return _DEFAULT_COMPILED
    try:
        key = repr(policy_value)
    except Exception:
        return _CompiledPolicy(normalized_policy(policy_value))
    if (cached := _POLICY_CACHE.get(key)) is not None:
        return cached
    compiled = _CompiledPolicy(normalized_policy(policy_value))
    if len(_POLICY_CACHE) > 32:
        _POLICY_CACHE.clear()
    _POLICY_CACHE[key] = compiled
    return compiled


def analyze(title: str, index: int, policy_value: Any, torrent: dict[str, Any] | None = None) -> dict[str, Any]:
    cp, upper = _compile_policy(policy_value), title.upper()
    resolution, codec, source = parse_resolution(upper), parse_codec(upper), parse_source(upper)
    group = match_release_group(title, cp.policy, cp.custom_re, cp.has_custom)
    exclusion = _hard_exclusion_upper(upper, cp.enabled_exclusions)
    if not exclusion and (("2160" in upper) + ("1080" in upper) + ("720" in upper) + ("1440" in upper) + ("576" in upper) + ("480" in upper)) >= 2 and len(set(MULTI_RESOLUTION.findall(upper))) >= 2:
        exclusion = "同时包含多个分辨率版本"
    if torrent:
        raw_s = torrent.get("seeders") or torrent.get("seeder")
        seeders = raw_s if type(raw_s) is int else to_int(raw_s)
        if not exclusion and seeders == 0:
            exclusion = "0 人做种，无法下载"
        v_raw = torrent.get("volume_factor", 1.0)
        try:
            volume = float(v_raw)
        except (TypeError, ValueError):
            volume = 1.0
        sp_raw = torrent.get("_site_priority")
        site_priority = max(1, min(sp_raw if type(sp_raw) is int else to_int(sp_raw, 100), 999))
    else:
        seeders, volume, site_priority = 0, 1.0, 100
    if not exclusion and group and (exp := KNOWN_GROUP_CODECS.get(group)) and codec != exp:
        exclusion = f"{group} 组为 {exp} 编码，疑似冒用组名"
    profile = cp.profile_map.get((codec, group)) if group else None
    eligible = exclusion is None and profile is not None
    if not exclusion:
        exclusion = "制作组未识别" if not group else (f"{codec} 与 {group} 不在允许组合中" if profile is None else None)
    res_rank, tier = cp.res_rank.get(resolution, 9), profile["tier"] if profile else 9
    promo_rank = max(0, min(10, round(volume * 10))) if seeders >= 3 else 10
    ranking = (
        (0 if eligible else 10**16) + tier * 10**14 + site_priority * 10**11 + res_rank * 10**10
        + promo_rank * 10**8 + (9999 - min(seeders, 9999)) * 10**4 + max(0, min(index, 9999))
    )
    score = 0 if not eligible else max(1, 100 - (tier - 1) * 25 - res_rank * 5)
    profile_label = profile["label"] if profile else "未命中允许组合"
    return {
        "ranking": ranking, "score": score,
        "breakdown": [{"label": profile_label, "score": score}, {"label": f"站点优先级 {site_priority}", "score": 0}, {"label": resolution, "score": 0}, {"label": f"{seeders} 做种", "score": 0}],
        "tier": tier, "group": group, "resolution": resolution, "codec": codec, "source": source,
        "recommendation": "excluded" if not eligible else ("preferred" if tier == 1 else "fallback"),
        "reason": exclusion or f"{profile_label} · 站点优先级 {site_priority} · {resolution}",
        "manual": not eligible, "manual_reasons": [exclusion] if exclusion else [], "eligible": eligible,
        "exclusion_reason": exclusion, "profile_id": profile["id"] if profile else None, "profile_label": profile["label"] if profile else None,
    }
