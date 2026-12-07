"""Movie candidate parsing and deterministic AutoList policy evaluation."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from .util import to_int


# AutoList's built-in canonical names and aliases. The order matters: preferred
# groups are evaluated before broader site-family expressions.

def _has_uneven_alternation(rule: str) -> bool:
    """交替式指数回溯检测：组后带量词且组内存在交替分支时，若分支长度不等、含通配/字符类或前缀重叠，
    失败路径呈指数级回溯；互不相交的等长字面量分支（如 ``(?:AB|CD)+``）保持线性，仍允许。
    """
    stack: list[int] = []
    for index, char in enumerate(rule):
        if char == "(":
            stack.append(index)
        elif char == ")" and stack:
            start = stack.pop()
            inner = rule[start + 1:index]
            after = rule[index + 1:index + 2]
            if after in ("*", "+", "{"):
                if inner.startswith("?:"):
                    inner = inner[2:]
                if "|" in inner:
                    parts = inner.split("|")
                    if len({len(p) for p in parts}) > 1:
                        return True
                    # 含通配符/字符类/转义类的等长交替（如 (?:a.|.a)+）同样存在歧义指数回溯
                    if any(ch in p for p in parts for ch in (".", "[", "\\", "?")):
                        return True
                    if len({p.casefold() for p in parts}) < len(parts):
                        return True
    return False

NESTED_QUANTIFIER = re.compile(r"\([^()]*[+*][^()]*\)\s*[+*{]")


def _has_nested_quantifier(rule: str) -> bool:
    """Detect nested quantifiers (e.g. ``(?:A+)+``) that enable catastrophic backtracking.

    A quantified group whose own body contains another quantifier is the dangerous
    shape; a single quantifier over a plain alternation (``(?:AB|CD)+``) stays
    linear and remains allowed.
    """
    if re.search(r"[+*][+*{]", rule):
        return True
    stack: list[int] = []
    for index, char in enumerate(rule):
        if char == "(":
            stack.append(index)
        elif char == ")" and stack:
            start = stack.pop()
            inner = rule[start + 1:index]
            after = rule[index + 1:index + 2]
            if re.search(r"[+*{]", inner) and after in ("*", "+", "{"):
                return True
    return False

BUILTIN_RELEASE_GROUP_RULES: tuple[tuple[str, str], ...] = (
    ("ADE", r"ADE"),
    ("FRDS", r"FRDS"),
    # HDSPad / CHDPAD 是面向 iPad 的小体积压制，不算正规组发布，不归入 HDS / CHD。
    ("HDS", r"HDS(?:ky|TV|WEB|)"),
    ("HDS", r"AQLJ"),
    ("CHD", r"CHD(?:Bits|HKTV|TV|WEB|)"),
    ("CHD", r"StBOX|OneHD|Lee|xiaopie"),
    ("CMCT", r"CMCT(?:V|)"),
    ("0FF", r"FF(?:(?:A|WE)B|CD|E(?:DU|B)|TV)"),
    ("AUDIENCES", r"Audies|AD(?:Audio|E(?:book|)|Music|Web)"),
    ("BEITAI", r"BeiTai"),
    ("BTSCHOOL", r"Bts(?:CHOOL|HD|PAD|TV)|Zone"),
    ("CARPT", r"CarPT"),
    ("TLF", r"(?:(?:iNT|(?:HALFC|Mini(?:S|H|FH)D))-|)TLF"),
    ("GAINBOUND", r"(?:DG|GBWE)B"),
    ("HARES", r"Hares(?:(?:M|T)V|Web|)"),
    ("HDAREA", r"HDA(?:pad|rea|TV)|EPiC"),
    ("HDCHINA", r"HDC(?:hina|TV|)|k9611|tudou|iHD"),
    ("HDDOLBY", r"D(?:ream|BTV)|(?:HD|QHstudI)o"),
    ("HDFANS", r"beAst(?:TV|)"),
    ("HDHOME", r"HDH(?:ome|Pad|TV|WEB|)"),
    ("HDPT", r"HDPT(?:Web|)"),
    ("HDZONE", r"HDZ(?:one|)"),
    ("HHWEB", r"HHWEB"),
    ("HTPT", r"HTPT"),
    ("YUMI", r"Yumi"),
    ("CXCY", r"cXcY"),
    ("LEMONHD", r"L(?:eague(?:(?:C|H)D|(?:M|T)V|NF|WEB)|HD)|i18n|CiNT"),
    ("MTEAM", r"MTeam(?:TV|)|MPAD|MWeb"),
    ("OURBITS", r"Our(?:Bits|TV)|FLTTH|Ao|PbK|MGs|iLove(?:HD|TV)"),
    ("PANDA", r"Panda|AilMWeb"),
    ("PIGGO", r"PiGo(?:NF|(?:H|WE)B)"),
    ("PTER", r"PTer(?:DIY|Game|(?:M|T)V|WEB|)"),
    ("PTHOME", r"PTH(?:Audio|eBook|music|ome|tv|WEB|)"),
    ("PTSBAO", r"PTsbao|OPS|F(?:Fans(?:AIeNcE|BD|D(?:VD|IY)|TV|WEB)|HDMv)|SGXT"),
    ("PUTAO", r"PuTao"),
    ("SHARKPT", r"Shark(?:WEB|DIY|TV|MV|)"),
    ("TJUPT", r"TJUPT"),
    ("TTG", r"TTG|WiKi|NGB|DoA|(?:ARi|ExRE)N"),
    ("BMDru", r"BMDru"),
    ("BEYONDHD", r"BeyondHD"),
    ("BTN", r"BTN"),
    ("CFANDORA", r"Cfandora"),
    ("CTRLHD", r"CtrlHD"),
    ("CMRG", r"CMRG"),
    ("DON", r"DON"),
    ("EVO", r"EVO"),
    ("FLUX", r"FLUX"),
    ("HONEY", r"HONE(?:yG|)"),
    ("NTB", r"NTb"),
    ("NTG", r"NTG"),
    ("NOGROUP", r"NoGroup"),
    ("PANDAMOON", r"PandaMoon"),
    ("SMURF", r"SMURF"),
    ("TEPES", r"TEPES"),
    ("FURY", r"Fury"),
    ("SPM", r"SPM"),
    ("TAENGOO", r"Taengoo"),
    ("TROLLHD", r"TrollHD"),
    ("ANI", r"ANi"),
    ("HYSUB", r"HYSUB"),
    ("KTXP", r"KTXP"),
    ("LOLIHOUSE", r"LoliHouse"),
    ("MCE", r"MCE"),
    ("NEKOMOE", r"Nekomoe kissaten"),
    ("SWEETSUB", r"SweetSub"),
    ("MINGY", r"MingY"),
    ("RAWS", r"(?:Lilith|NC)-Raws"),
    ("FROG", r"FROG(?:E|Web|)"),
    ("UBITS", r"UB(?:its|WEB|TV)"),
    ("喵萌奶茶屋", r"喵萌奶茶屋"),
    ("织梦字幕组", r"织梦字幕组"),
    ("银色子弹字幕组", r"银色子弹字幕组"),
    ("绿茶字幕组", r"绿茶字幕组"),
    ("枫叶字幕组", r"枫叶字幕组"),
    ("猎户手抄部", r"猎户手抄部"),
    ("漫猫字幕社", r"漫猫字幕社"),
    ("霜庭云花SUB", r"霜庭云花Sub"),
    ("北宇治字幕组", r"北宇治字幕组"),
    ("氢气烤肉架", r"氢气烤肉架"),
    ("云歌字幕组", r"云歌字幕组"),
    ("萌樱字幕组", r"萌樱字幕组"),
    ("极影字幕社", r"极影字幕社"),
    ("悠哈璃羽字幕社", r"悠哈璃羽字幕社"),
    ("拨雪寻春", r"❀拨雪寻春❀"),
    ("沸羊羊", r"沸羊羊(?:制作|字幕组)"),
    ("樱都字幕组", r"(?:桜|樱)都字幕组"),
)

# 知名压制组的惯例编码：组名出现但标题编码与惯例不符时，判定为冒用组名的发布。
# Fury 是 x265 压制组、SPM 是 x264 压制组；HDSky 等站点上常见组名被其他发布借用。
KNOWN_GROUP_CODECS: dict[str, str] = {
    "FURY": "x265",
    "SPM": "x264",
}


DEFAULT_HARD_EXCLUSIONS: tuple[dict[str, Any], ...] = (
    {"id": "diy", "label": "DIY", "enabled": True},
    {"id": "remux", "label": "REMUX", "enabled": True},
    {"id": "webdl", "label": "WEB-DL / WEBDL", "enabled": True},
    {"id": "webrip", "label": "WEBRip", "enabled": True},
    {"id": "bdmv", "label": "BDMV", "enabled": True},
    {"id": "iso", "label": "ISO", "enabled": True},
    {"id": "complete_bluray", "label": "COMPLETE BLU-RAY", "enabled": True},
    {"id": "full_bluray", "label": "FULL BLU-RAY", "enabled": True},
    {"id": "raw_disc", "label": "原盘结构 / AVC、MPEG-2 原盘", "enabled": True},
)

DEFAULT_POLICY: dict[str, Any] = {
    "profiles": [
        {"id": "primary_x265", "label": "首选 x265", "enabled": True,
         "codecs": ["x265"], "groups": ["ADE", "FRDS", "HDS", "CHD"], "tier": 1},
        {"id": "fallback_x264", "label": "保底 x264", "enabled": True,
         "codecs": ["x264"], "groups": ["CMCT"], "tier": 2},
    ],
    "resolution_order": ["2160p", "1080p"],
    "hard_exclusions": list(DEFAULT_HARD_EXCLUSIONS),
    "custom_release_groups": [],
    "candidate_limit": 6,
}


_BLOCKED_OVERRIDE_MARKERS = ("片名不匹配", "IMDb 编号不匹配", "0 人做种", "已被站点删除", "冒用组名", "不高于现有")


@lru_cache(maxsize=256)
def _exclusion_overridable_str(text: str) -> bool:
    if not text:
        return False
    for marker in _BLOCKED_OVERRIDE_MARKERS:
        if marker in text:
            return False
    return True


def exclusion_overridable(reason: Any) -> bool:
    """被排除的原因里，哪些允许人工放行：只是不符合入馆标准（格式、制作组、编码组合……）的可以；
    资源其实是别的影片、没有做种者、已被站点删除、疑似冒用组名这几类不能放行。"""
    if not reason:
        return False
    return _exclusion_overridable_str(reason if type(reason) is str else str(reason))


def short_exclusion_reason(reason: Any) -> str:
    """放行说明里用的简短原因：去掉“不在电影策略范围”之类的套话，“WEB-DL / WEBDL”只留 WEB-DL。"""
    text = str(reason or "").strip().replace("WEB-DL / WEBDL", "WEB-DL")
    return text.removesuffix(" 不在电影策略范围") or "不符合入馆标准"


def normalized_policy(value: Any) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    default_profiles_value = DEFAULT_POLICY.get("profiles")
    default_profiles = default_profiles_value if isinstance(default_profiles_value, list) else []
    profiles_value = source.get("profiles")
    profiles = profiles_value if isinstance(profiles_value, list) else default_profiles
    cleaned_profiles: list[dict[str, Any]] = []
    for index, profile in enumerate(profiles[:8]):
        if not isinstance(profile, dict):
            continue
        codecs = list(dict.fromkeys(str(item).strip().lower() for item in profile.get("codecs", []) if str(item).strip()))
        groups = list(dict.fromkeys(str(item).strip().upper() for item in profile.get("groups", []) if str(item).strip()))
        if not codecs or not groups:
            continue
        cleaned_profiles.append({
            "id": str(profile.get("id") or f"profile_{index + 1}")[:40],
            "label": str(profile.get("label") or f"策略 {index + 1}")[:40],
            "enabled": bool(profile.get("enabled", True)),
            "codecs": codecs, "groups": groups,
            "tier": max(1, min(to_int(profile.get("tier"), index + 1), 9)),
        })
    if not cleaned_profiles:
        cleaned_profiles = [dict(item) for item in DEFAULT_POLICY["profiles"]]

    default_exclusions = {item["id"]: item for item in DEFAULT_HARD_EXCLUSIONS}
    configured = {
        str(item.get("id")): item for item in source.get("hard_exclusions", [])
        if isinstance(item, dict) and item.get("id") in default_exclusions
    }
    exclusions = [
        {**default, "enabled": bool(configured.get(rule_id, {}).get("enabled", default["enabled"]))}
        for rule_id, default in default_exclusions.items()
    ]
    resolutions = [value for value in source.get("resolution_order", []) if value in {"2160p", "1080p", "720p"}]
    resolutions = list(dict.fromkeys(resolutions)) or list(DEFAULT_POLICY["resolution_order"])
    custom = merge_custom_rules(source.get("custom_release_groups", []))
    return {
        "profiles": cleaned_profiles,
        "resolution_order": resolutions,
        "hard_exclusions": exclusions,
        "custom_release_groups": custom,
        "candidate_limit": max(1, min(to_int(source.get("candidate_limit"), 6), 20)),
    }


def merge_custom_rules(values: Any) -> list[str]:
    if isinstance(values, str):
        values = values.splitlines()
    if not isinstance(values, list):
        return []
    builtins = {pattern.casefold() for _, pattern in BUILTIN_RELEASE_GROUP_RULES}
    seen: set[str] = set()
    result: list[str] = []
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
    names = list(dict.fromkeys(name for name, _ in BUILTIN_RELEASE_GROUP_RULES))
    return {
        "builtin_count": len(BUILTIN_RELEASE_GROUP_RULES),
        "custom_count": len(custom),
        "merged_count": len(BUILTIN_RELEASE_GROUP_RULES) + len(custom),
        "builtin_names": names,
        "custom_rules": custom,
    }


_AT_SITE_RE = re.compile(r"@[A-Za-z0-9._-]+")
_LEFT_BOUND = r"(?<=[\-@\[￡【&._\s])"
_RIGHT_BOUND = r"(?=$|[@.\s\]\[】&/_-])"
_DELIM_TO_SPACE = str.maketrans({ch: " " for ch in "-@[￡【&._\t\r\n]/】"})


def _expand_group_pattern(pat: str) -> list[str]:
    def split_top(s: str) -> list[str]:
        parts, depth, cur = [], 0, []
        for ch in s:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "|" and depth == 0:
                parts.append("".join(cur))
                cur = []
                continue
            cur.append(ch)
        parts.append("".join(cur))
        return parts

    alts = split_top(pat)
    if len(alts) > 1:
        out: list[str] = []
        for a in alts:
            out.extend(_expand_group_pattern(a))
        return out
    idx = pat.find("(?:")
    if idx == -1:
        return [pat]
    depth = 0
    for j in range(idx, len(pat)):
        if pat[j] == "(":
            depth += 1
        elif pat[j] == ")":
            depth -= 1
            if depth == 0:
                prefix, inner, suffix = pat[:idx], pat[idx + 3:j], pat[j + 1:]
                return [prefix + m + r for m in _expand_group_pattern(inner) for r in _expand_group_pattern(suffix)]
    return [pat]


_GROUP_EXACT_MAP: dict[str, tuple[int, str]] = {}
_GROUP_MULTI_TOKENS: tuple[tuple[int, str, str], ...] = ()
_multi_acc: list[tuple[int, str, str]] = []
_delim_set = set("-@[￡【&._ \t\r\n]/】")
for _rank, (_gname, _gpat) in enumerate(BUILTIN_RELEASE_GROUP_RULES):
    _up = _gname.upper()
    for _form in _expand_group_pattern(_gpat):
        if any(c in _delim_set for c in _form):
            if _up != "TLF":  # TLF 变体尾词本身就是 tlf，已由单词表以同优先级命中
                _multi_acc.append((_rank, _up, _form.lower()))
        else:
            _GROUP_EXACT_MAP.setdefault(_form.lower(), (_rank, _up))
_GROUP_MULTI_TOKENS = tuple(_multi_acc)
_CUSTOM_GROUP_CACHE: dict[tuple[str, ...], re.Pattern[str] | None] = {}


def _compiled_custom_group(rules: tuple[str, ...]) -> re.Pattern[str] | None:
    if not rules:
        return None
    cached = _CUSTOM_GROUP_CACHE.get(rules)
    if cached is not None:
        return cached
    pat = re.compile(f"{_LEFT_BOUND}(?:{'|'.join(f'({r})' for r in rules)}){_RIGHT_BOUND}", re.I)
    if len(_CUSTOM_GROUP_CACHE) > 64:
        _CUSTOM_GROUP_CACHE.clear()
    _CUSTOM_GROUP_CACHE[rules] = pat
    return pat


def match_release_group(title: str, policy: dict[str, Any], _custom_re: re.Pattern[str] | None = None, _has_custom: bool | None = None) -> str | None:
    # 先剥掉 @站点名 后缀（如 Fury@HDSky / SPM@HDSky），站点名不能参与组名识别。
    cleaned = _AT_SITE_RE.sub(" ", title) if "@" in title else title
    lower = cleaned.lower()
    best_rank = 10**9
    best_name: str | None = None
    gmap = _GROUP_EXACT_MAP
    for tok in lower.translate(_DELIM_TO_SPACE).split():
        hit = gmap.get(tok)
        if hit is not None and hit[0] < best_rank:
            best_rank, best_name = hit
            if best_rank == 0:
                return best_name
    if "raws" in lower or "kissaten" in lower:
        for rank, name, phrase in _GROUP_MULTI_TOKENS:
            if rank < best_rank and phrase in lower:
                best_rank, best_name = rank, name
    if best_name is not None:
        return best_name
    if _has_custom is False:
        return None
    custom_re = _custom_re
    if custom_re is None:
        custom_rules = tuple(merge_custom_rules(policy.get("custom_release_groups", [])))
        custom_re = _compiled_custom_group(custom_rules)
    if custom_re is not None:
        wrapped = f" {cleaned} "
        best_match: re.Match[str] | None = None
        best_c = 10**9
        for m in custom_re.finditer(wrapped):
            idx = m.lastindex
            if idx is not None and idx < best_c:
                best_c = idx
                best_match = m
        if best_match is not None:
            return str(best_match.group(0)).upper()
    return None


# 只认 2160p / 1080i 这类写法；“4K REMASTERED”之类的说明不算分辨率。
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
_ALL_HARD_REASONS: tuple[str, ...] = tuple(reason for _, reason, _ in _HARD_CHECKS)
_ALL_HARD_IDS: frozenset[str] = frozenset(item["id"] for item in DEFAULT_HARD_EXCLUSIONS)


def parse_resolution(upper: str) -> str:
    if "2160P" in upper or ("4K" in upper and _RE_4K.search(upper)):
        return "2160p"
    if "1080P" in upper or "1080I" in upper:
        return "1080p"
    if "720P" in upper:
        return "720p"
    return "其他"


def parse_codec(upper: str) -> str:
    if "X265" in upper or "H.265" in upper or "H265" in upper or "HEVC" in upper:
        return "x265"
    if "X264" in upper or "H.264" in upper or "H264" in upper:
        return "x264"
    # Bare AVC is kept as x264 metadata, but raw-disc detection can still reject it.
    if "AVC" in upper and _RE_AVC.search(upper):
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
    if "BLURAY" in upper or "BLU-RAY" in upper or "BDRIP" in upper:
        return "BLURAY"
    return "其他"


def _hard_exclusion_upper(upper: str, enabled: frozenset[str]) -> str | None:
    if enabled == _ALL_HARD_IDS:
        # 纯 C 子串快检：95%+ 常规压制标题不含任何硬排除词，零正则调用。
        if (
            "DIY" in upper or "REMUX" in upper or "WEB" in upper
            or "BDMV" in upper or "ISO" in upper or "COMPLETE" in upper or "FULL" in upper
        ):
            m = _ALL_HARD_DEFAULT_RE.search(upper)
            if m is not None and m.lastindex is not None:
                return _ALL_HARD_REASONS[m.lastindex - 1]
    else:
        for rule_id, reason, pattern in _HARD_CHECKS:
            if rule_id in enabled and pattern.search(upper):
                return reason
    if "raw_disc" in enabled and ("AVC" in upper or "MPEG" in upper):
        if ("BLURAY" in upper or "BLU-RAY" in upper or "UHD BD" in upper) and _RE_RAW_CODEC.search(upper):
            if not ("X264" in upper or "X265" in upper or "H264" in upper or "H265" in upper or "H.264" in upper or "H.265" in upper or "HEVC" in upper):
                if "BDRIP" not in upper and not _RE_REENCODE.search(upper):
                    return "检测到 AVC / MPEG-2 完整蓝光原盘结构"
    return None


def hard_exclusion_reason(title: str, policy: dict[str, Any]) -> str | None:
    enabled = frozenset(item["id"] for item in policy.get("hard_exclusions", []) if item.get("enabled"))
    return _hard_exclusion_upper(title.upper(), enabled)


class _CompiledPolicy:
    __slots__ = ("policy", "enabled_exclusions", "profile_map", "res_rank", "custom_re", "has_custom")

    def __init__(self, policy: dict[str, Any]) -> None:
        self.policy = policy
        self.enabled_exclusions = frozenset(item["id"] for item in policy["hard_exclusions"] if item.get("enabled"))
        pmap: dict[tuple[str, str], dict[str, Any]] = {}
        for item in policy["profiles"]:
            if not item["enabled"]:
                continue
            for c in item["codecs"]:
                for g in item["groups"]:
                    pmap.setdefault((c, g), item)
        self.profile_map = pmap
        self.res_rank = {res: idx for idx, res in enumerate(policy["resolution_order"])}
        custom = tuple(policy["custom_release_groups"])
        self.has_custom = bool(custom)
        self.custom_re = _compiled_custom_group(custom) if custom else None


_DEFAULT_COMPILED = _CompiledPolicy(normalized_policy(DEFAULT_POLICY))
_POLICY_CACHE: dict[str, _CompiledPolicy] = {}


def _compile_policy(policy_value: Any) -> _CompiledPolicy:
    if policy_value is DEFAULT_POLICY or policy_value is None:
        return _DEFAULT_COMPILED
    try:
        key = repr(policy_value)
    except Exception:
        return _CompiledPolicy(normalized_policy(policy_value))
    cached = _POLICY_CACHE.get(key)
    if cached is not None:
        return cached
    compiled = _CompiledPolicy(normalized_policy(policy_value))
    if len(_POLICY_CACHE) > 32:
        _POLICY_CACHE.clear()
    _POLICY_CACHE[key] = compiled
    return compiled


def analyze(title: str, index: int, policy_value: Any, torrent: dict[str, Any] | None = None) -> dict[str, Any]:
    cp = _compile_policy(policy_value)
    upper = title.upper()
    resolution = parse_resolution(upper)
    codec = parse_codec(upper)
    source = parse_source(upper)
    group = match_release_group(title, cp.policy, cp.custom_re, cp.has_custom)
    exclusion = _hard_exclusion_upper(upper, cp.enabled_exclusions)
    # 同时打包多个分辨率（如 2160p&1080p）体积翻倍且多半是原盘合集，不作为单一资源入馆。
    if not exclusion and (
        ("2160" in upper) + ("1080" in upper) + ("720" in upper) + ("1440" in upper) + ("576" in upper) + ("480" in upper)
    ) >= 2 and len(set(MULTI_RESOLUTION.findall(upper))) >= 2:
        exclusion = "同时包含多个分辨率版本"
    if torrent:
        raw_seeders = torrent.get("seeders")
        if not raw_seeders:
            raw_seeders = torrent.get("seeder")
        seeders = raw_seeders if type(raw_seeders) is int else to_int(raw_seeders)
        if not exclusion and seeders == 0:
            exclusion = "0 人做种，无法下载"
        volume_raw = torrent.get("volume_factor", 1.0)
        if type(volume_raw) is float or type(volume_raw) is int:
            volume = float(volume_raw)
        else:
            try:
                volume = float(volume_raw)
            except (TypeError, ValueError):
                volume = 1.0
        sp_raw = torrent.get("_site_priority")
        site_priority = sp_raw if type(sp_raw) is int else to_int(sp_raw, 100)
        if site_priority < 1:
            site_priority = 1
        elif site_priority > 999:
            site_priority = 999
    else:
        seeders = 0
        volume = 1.0
        site_priority = 100
    # 组名与知名压制组的惯例编码不符时判定为冒用组名（Fury=x265、SPM=x264）。
    if not exclusion and group:
        expected_codec = KNOWN_GROUP_CODECS.get(group)
        if expected_codec and codec != expected_codec:
            exclusion = f"{group} 组为 {expected_codec} 编码，疑似冒用组名"
    profile = cp.profile_map.get((codec, group)) if group else None
    eligible = exclusion is None and profile is not None
    if not exclusion:
        if not group:
            exclusion = "制作组未识别"
        elif profile is None:
            exclusion = f"{codec} 与 {group} 不在允许组合中"

    resolution_rank = cp.res_rank.get(resolution, 9)
    profile_tier = profile["tier"] if profile else 9
    # Strict non-overlapping lexicographic bases:
    # eligible(1e16) > tier(1e14) > site(1e11) > res(1e10) > promo(1e8) > seeders(1e4) > index(1)
    promotion_rank = max(0, min(10, round(volume * 10))) if seeders >= 3 else 10
    seeder_part = 9999 - (seeders if seeders < 9999 else 9999)
    idx_part = index if 0 <= index <= 9999 else (0 if index < 0 else 9999)
    ranking = (
        (0 if eligible else 10**16)
        + profile_tier * 10**14
        + site_priority * 10**11
        + resolution_rank * 10**10
        + promotion_rank * 10**8
        + seeder_part * 10**4
        + idx_part
    )
    score = 0 if not eligible else max(1, 100 - (profile_tier - 1) * 25 - resolution_rank * 5)
    recommendation = "excluded" if not eligible else ("preferred" if profile_tier == 1 else "fallback")
    profile_label = profile["label"] if profile else "未命中允许组合"
    breakdown = [
        {"label": profile_label, "score": score},
        {"label": f"站点优先级 {site_priority}", "score": 0},
        {"label": resolution, "score": 0},
        {"label": f"{seeders} 做种", "score": 0},
    ]
    reason = exclusion or f"{profile_label} · 站点优先级 {site_priority} · {resolution}"
    return {
        "ranking": ranking, "score": score, "breakdown": breakdown,
        "tier": profile_tier, "group": group, "resolution": resolution,
        "codec": codec, "source": source, "recommendation": recommendation,
        "reason": reason, "manual": not eligible, "manual_reasons": [exclusion] if exclusion else [],
        "eligible": eligible, "exclusion_reason": exclusion,
        "profile_id": profile["id"] if profile else None,
        "profile_label": profile["label"] if profile else None,
    }
