"""全局直播场次映射索引引擎（live_sessions + session_video_segments + v_session_manifest）.

核心能力：
  1. 支持多对多映射：一场直播可由多个 BV（如官方+民间互补、官方断流续播）共同构成，
     一个 BV 的不同分 P 也可拆分为多场直播；
  2. 稳定语义化 session_id（如 yy_20261201_21），方便云端下载/归档服务按场次统一建目录；
  3. 完整支持人工锁定（is_locked=1）、全量试算/重建（rebuild_live_sessions）、
     增量分 P 自动归类（assign_sessions_for_parts）以及人工合场/拆场/改名（assign_part_to_session）。
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .db import CorpusDB

_BEIJING_TZ = timezone(timedelta(hours=8))

MEMBER_PREFIX_MAP: Dict[str, str] = {
    "沐霂": "mm",
    "又一": "yy",
    "恬豆": "td",
    "梨安": "la",
    "团播": "grp",
}

_RE_OFFICIAL_DT = re.compile(
    r"(20\d{2})年(\d{1,2})月(\d{1,2})日(\d{1,2})点(?:(\d{1,2})分)?(?:场)?"
)
_RE_REC_SEC_COMPACT = re.compile(r"(20\d{2})(\d{2})(\d{2})[-_](\d{2})(\d{2})(\d{2})")
_RE_REC_SEC = re.compile(
    r"(20\d{2})[-./]?(\d{2})[-./]?(\d{2})[\s_+-]+(\d{2})[-:](\d{2})[-:](\d{2})"
)
_RE_REC_HM = re.compile(r"(20\d{2})(\d{2})(\d{2})[-_](\d{2})(\d{2})(?!\d)")
_RE_MD_HM = re.compile(r"(\d{1,2})月(\d{1,2})日(\d{1,2})点(\d{1,2})分")
_RE_YMD = re.compile(r"(?<!\d)(20\d{2})[.\-/年](\d{1,2})[.\-/月](\d{1,2})(?:日)?(?!\d)")
_RE_YYMD = re.compile(r"(?<!\d)(2[2-9])[.\-/](\d{1,2})[.\-/](\d{1,2})(?!\d)")

_RE_REC_PREFIX = re.compile(
    r"^(?:录制[-_]\d+[-_]|(?:沐霂是mumu呀|又一充电中|恬豆发芽了|梨安不迷路)[-_]\d+[-_])?"
    r"\d{8}[-_]\d{6}(?:[-_]\d+)?[-_]?",
    re.IGNORECASE,
)
_RE_DT_PREFIX = re.compile(r"^20\d{2}-\d{2}-\d{2}\s+\d{2}-\d{2}-\d{2}\s*")
_RE_NUM_PREFIX = re.compile(r"^\d+[-_](?=\S)")
_RE_PART_GENERIC = re.compile(
    r"^(?:P?\d+|上|中|下|内嵌弹幕版\d*|弹幕版\d*|纯净版\d*|\d+月\d+日|录制.*|\d{4}\.\d+\.\d+)$",
    re.IGNORECASE,
)
_RE_NORM_STRIP = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")

_GENERIC_SESSION_TITLES = {
    "杂谈",
    "歌回",
    "聊天",
    "电台",
    "突击",
    "直播",
    "唱歌",
    "游戏",
    "日常",
    "晚安",
}

_PREC_RANK = {"second": 3, "minute": 2, "hour": 1, "date": 0}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _member_code(up_name: str) -> str:
    code = MEMBER_PREFIX_MAP.get((up_name or "").strip())
    if code:
        return code
    slug = re.sub(r"[^0-9a-zA-Z]+", "", (up_name or "").strip()).lower()
    return slug[:6] or "up"


def parse_live_start_time(
    text: str, fallback_date: str = ""
) -> Tuple[Optional[datetime], Optional[str]]:
    """从视频标题或分 P 标题解析开播时间（北京时间无时区 datetime）及时间精度."""
    s = (text or "").strip()
    if not s:
        return None, None

    m = _RE_REC_SEC_COMPACT.search(s) or _RE_REC_SEC.search(s)
    if m:
        try:
            return (
                datetime(
                    int(m.group(1)),
                    int(m.group(2)),
                    int(m.group(3)),
                    int(m.group(4)),
                    int(m.group(5)),
                    int(m.group(6)),
                ),
                "second",
            )
        except ValueError:
            pass

    m = _RE_OFFICIAL_DT.search(s)
    if m:
        try:
            minute = int(m.group(5)) if m.group(5) else 0
            prec = "minute" if m.group(5) else "hour"
            return (
                datetime(
                    int(m.group(1)),
                    int(m.group(2)),
                    int(m.group(3)),
                    int(m.group(4)),
                    minute,
                    0,
                ),
                prec,
            )
        except ValueError:
            pass

    m = _RE_REC_HM.search(s)
    if m:
        try:
            return (
                datetime(
                    int(m.group(1)),
                    int(m.group(2)),
                    int(m.group(3)),
                    int(m.group(4)),
                    int(m.group(5)),
                    0,
                ),
                "minute",
            )
        except ValueError:
            pass

    m = _RE_MD_HM.search(s)
    if m and fallback_date and len(fallback_date) >= 10:
        try:
            yr = int(fallback_date[:4])
            dt = datetime(yr, int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), 0)
            fb = datetime.strptime(fallback_date[:10], "%Y-%m-%d")
            if (dt - fb).days > 45:
                dt = dt.replace(year=yr - 1)
            return dt, "minute"
        except ValueError:
            pass

    m = _RE_YMD.search(s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0), "date"
        except ValueError:
            pass

    m = _RE_YYMD.search(s)
    if m:
        try:
            return (
                datetime(2000 + int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0),
                "date",
            )
        except ValueError:
            pass

    return None, None


def clean_session_title(text: str) -> str:
    """清洗官方与民间录播标题中的固定前后缀、日期与录制文件名，保留干净的直播主题."""
    s = (text or "").strip()
    s = _RE_REC_PREFIX.sub("", s)
    s = _RE_DT_PREFIX.sub("", s)
    s = _RE_NUM_PREFIX.sub("", s)
    s = _RE_OFFICIAL_DT.sub("", s)
    for _ in range(5):
        ns = re.sub(
            r"^[【\[]\s*(?:直播回放|直播录像|四禧丸子|沐霂是mumu呀|又一充电中|恬豆发芽了|梨安不迷路"
            r"|沐霂|又一|恬豆|梨安"
            r"|无弹幕|内嵌弹幕版|弹幕版|纯净版|弹幕|含弹幕|民间录播|恬豆录播|又一录播|沐霂录播|梨安录播)\s*[】\]]\s*",
            "",
            s,
            flags=re.IGNORECASE,
        )
        ns = re.sub(
            r"^(?:(?:直播)?录播\s*[（(][^）)]*[）)]|(?:直播回放|直播录像|直播录播|录播))\s*[|｜:：\-—]+\s*",
            "",
            ns,
            flags=re.IGNORECASE,
        )
        ns = re.sub(
            r"^(?:沐霂是mumu呀|又一充电中|恬豆发芽了|梨安不迷路|沐霂|又一|恬豆|梨安)[\s\-—:：]+",
            "",
            ns,
            flags=re.IGNORECASE,
        )
        if ns == s:
            break
        s = ns
    # 剥离任意位置的固定录播标签括号（如尾部的【直播录像】【含弹幕】）
    s = re.sub(
        r"[【\[]\s*(?:直播录像|直播回放|内嵌弹幕版|弹幕版|纯净版|含弹幕|无弹幕|弹幕)\s*[】\]]",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    # 仅剥离尾部带分隔符的版本后缀（避免误切开头的 [弹幕版] 之后的正文）
    s = re.sub(
        r"[-—\s]+(?:直播录播弹幕版|直播录播|直播回放|直播录像|内嵌弹幕版|弹幕版|纯净版|无弹幕)(?:[-—\s]*(?:20\d{2}|2[2-9])[.\-/]\d{1,2}[.\-/]\d{1,2})?\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # 剥离尾部的「—26.06.20直播回放」格式
    s = re.sub(
        r"[-—\s]*(?:20\d{2}|2[2-9])[.\-/]\d{1,2}[.\-/]\d{1,2}\s*(?:直播回放|直播录像|直播录播)\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # 剥离日期/时间戳词元本身（含毫秒/分段编号后缀如 2026-11-22 16-33-40-308，不带 .*$，完整保留日期之后的主题正文）
    s = re.sub(
        r"(?<!\d)(?:20\d{2}|2[2-9])[.\-/]\d{1,2}[.\-/]\d{1,2}(?:[-_\s]+\d{2}[:\-]\d{2}(?:[:\-]\d{2}(?:-\d{3})?)?)?(?!\d)",
        " ",
        s,
    )
    s = re.sub(r"(?<!\d)20\d{6}(?:[-_]\d{4,6})?(?!\d)", " ", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip(" -—~_·|｜")


def _norm_title_key(text: str) -> str:
    return _RE_NORM_STRIP.sub("", clean_session_title(text).lower())


def _title_similarity(norm_a: str, norm_b: str) -> float:
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    if len(norm_a) >= 3 and len(norm_b) >= 3 and (norm_a in norm_b or norm_b in norm_a):
        return max(0.8, min(len(norm_a), len(norm_b)) / max(len(norm_a), len(norm_b)))
    if len(norm_a) < 2 or len(norm_b) < 2:
        return 0.0
    ba = {norm_a[i : i + 2] for i in range(len(norm_a) - 1)}
    bb = {norm_b[i : i + 2] for i in range(len(norm_b) - 1)}
    return len(ba & bb) / max(1, len(ba | bb))


def _infer_source_type(extra_meta_raw: Any) -> str:
    meta: Dict[str, Any] = {}
    if isinstance(extra_meta_raw, dict):
        meta = extra_meta_raw
    elif isinstance(extra_meta_raw, str) and extra_meta_raw.strip():
        try:
            parsed = json.loads(extra_meta_raw)
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            pass
    return "community" if bool(meta.get("community_upload")) else "official"


def _build_bv_blocks(rows: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """将按 BV 聚合的分 P 列表转换为场次候选块，必要时将超长间隔的多场民间合集拆块."""
    by_bv: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_bv[str(r["bvid"])].append(dict(r))

    blocks: List[Dict[str, Any]] = []
    intra_splits: List[Dict[str, Any]] = []

    for bvid, plist in by_bv.items():
        plist.sort(key=lambda x: int(x["page"]))
        src = _infer_source_type(plist[0].get("extra_meta"))
        pub_date = str(plist[0].get("pub_date") or "")
        pub_ts = int(plist[0].get("pub_ts") or 0)
        bv_title = str(plist[0].get("title") or "")

        bv_dt, bv_prec = parse_live_start_time(bv_title, pub_date)
        if bv_dt is None:
            try:
                bv_dt = datetime.strptime(pub_date[:10], "%Y-%m-%d")
            except ValueError:
                bv_dt = datetime(2022, 1, 1)
            bv_prec = "date"

        enriched: List[Dict[str, Any]] = []
        cum_sec = 0
        for p in plist:
            pt = str(p.get("part_title") or "")
            pdt, pprec = parse_live_start_time(pt, pub_date)
            if pdt is None or (pprec == "date" and bv_prec != "date"):
                if bv_prec in ("second", "minute", "hour"):
                    pdt = bv_dt + timedelta(seconds=cum_sec)
                    pprec = bv_prec
                elif pdt is None:
                    pdt, pprec = bv_dt, bv_prec
            pt_clean = clean_session_title(pt)
            if _RE_PART_GENERIC.fullmatch(pt.strip()) or not _norm_title_key(pt_clean):
                pt_clean = clean_session_title(bv_title)
            enriched.append(
                {
                    **p,
                    "source_type": src,
                    "pdt": pdt,
                    "pprec": pprec or "date",
                    "topic": pt_clean or bv_title,
                    "ntopic": _norm_title_key(pt_clean or bv_title),
                }
            )
            cum_sec += int(p.get("duration_sec") or 0)

        # 单 BV 拆多场：仅当民间多 P 明确带有精确录制时间且两段间隔 > 4 小时（确属不同场次）
        sub_groups: List[List[Dict[str, Any]]] = [[enriched[0]]]
        for cur in enriched[1:]:
            prev = sub_groups[-1][-1]
            should_split = False
            if (
                src == "community"
                and prev["pprec"] in ("second", "minute")
                and cur["pprec"] in ("second", "minute")
            ):
                prev_end = prev["pdt"] + timedelta(seconds=int(prev.get("duration_sec") or 0))
                gap_sec = (cur["pdt"] - prev_end).total_seconds()
                if gap_sec > 4 * 3600:
                    should_split = True
            if should_split:
                sub_groups.append([cur])
            else:
                sub_groups[-1].append(cur)

        if len(sub_groups) > 1:
            intra_splits.append(
                {
                    "bvid": bvid,
                    "up_name": str(plist[0]["up_name"]),
                    "raw_title": bv_title,
                    "groups": [
                        {
                            "pages": [int(x["page"]) for x in g],
                            "start_time": g[0]["pdt"].strftime("%Y-%m-%d %H:%M:%S"),
                            "title": g[0]["topic"],
                        }
                        for g in sub_groups
                    ],
                }
            )

        for g in sub_groups:
            tot_dur = sum(int(x.get("duration_sec") or 0) for x in g)
            dt = g[0]["pdt"]
            prec = g[0]["pprec"]
            stitle = g[0]["topic"] if len(sub_groups) > 1 else (clean_session_title(bv_title) or g[0]["topic"])

            # 同小时内官方回放排序估算：用 pub_ts - duration 推算真实开播秒，并严格钳制在该 HH点场 1 小时窗内
            # 注意：延迟投稿导致 est_off > dt+3599 时钳制到该小时末尾 dt+3599（绝不回退到整点 dt，避免把晚播长录播排到早播短录播前）
            est_sort_ts = dt.timestamp()
            if src == "official" and prec == "hour" and pub_ts > 0:
                pub_dt_bj = datetime.fromtimestamp(pub_ts, _BEIJING_TZ).replace(tzinfo=None)
                est_off = pub_dt_bj - timedelta(seconds=tot_dur)
                diff_from_hour = (est_off - dt).total_seconds()
                if diff_from_hour >= -1800:
                    clamped = max(dt, min(dt + timedelta(seconds=3599), est_off))
                    est_sort_ts = clamped.timestamp()

            blocks.append(
                {
                    "up_name": str(plist[0]["up_name"]),
                    "bvid": bvid,
                    "source_type": src,
                    "start_dt": dt,
                    "prec": prec,
                    "est_sort_ts": est_sort_ts,
                    "first_cid": int(g[0].get("cid") or 0),
                    "duration_sec": tot_dur,
                    "title": stitle or bv_title,
                    "ntitle": _norm_title_key(stitle or bv_title),
                    "pub_date": pub_date,
                    "pub_ts": pub_ts,
                    "pages": [int(x["page"]) for x in g],
                    "parts": g,
                }
            )

    return blocks, intra_splits


def _can_merge_block_into_session(
    sess_start: datetime,
    sess_end: datetime,
    sess_prec: str,
    sess_ntitle: str,
    sess_sources: Iterable[str],
    sess_bvids: Iterable[str],
    block: Dict[str, Any],
) -> Optional[str]:
    """判定候选块是否应与已有场次合并，返回 match_reason 或 None."""
    if block["bvid"] in sess_bvids:
        return None
    b_ntitle = block["ntitle"]
    if not sess_ntitle or not b_ntitle:
        return None

    day_diff = abs((block["start_dt"].date() - sess_start.date()).days)
    if day_diff > 2:
        return None

    sim = _title_similarity(sess_ntitle, b_ntitle)
    is_generic = sess_ntitle in _GENERIC_SESSION_TITLES or b_ntitle in _GENERIC_SESSION_TITLES
    both_timed = sess_prec != "date" and block["prec"] != "date"

    if both_timed:
        lo = sess_start - timedelta(hours=2)
        hi = sess_end + timedelta(hours=4)
        start_diff = abs((block["start_dt"] - sess_start).total_seconds())
        if not is_generic and sim >= 0.65 and lo <= block["start_dt"] <= hi and start_diff <= 10 * 3600:
            return "same_title_merge"
        if (
            is_generic
            and sim == 1.0
            and (sess_start - timedelta(hours=1)) <= block["start_dt"] <= (sess_end + timedelta(minutes=90))
            and start_diff <= 5 * 3600
        ):
            return "same_title_merge"
        return None

    # 至少一方为 date 级（常见于无时刻后缀的民间补档）：需日期差 <= 1 天、非泛化标题且相似度 >= 0.65
    if day_diff <= 1 and not is_generic and len(sess_ntitle) >= 3 and len(b_ntitle) >= 3 and sim >= 0.65:
        srcs = set(sess_sources) | {block["source_type"]}
        if len(srcs) > 1 or day_diff == 0:
            return "same_title_merge"
    return None


def _sort_session_blocks(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """对同一场次内的多个 BV 块按真实时间轴排定播放先后顺序."""
    # 纯官方多 BV 场次：先按标题开播时刻（不同 HH点场），同小时内按 B 站录制创建 cid 升序
    # （cid 在直播录播入列转码前分配，不受审核延迟投稿干扰，远比 pub_ts 稳定）
    if blocks and all(b["source_type"] == "official" and b["prec"] != "date" for b in blocks):
        return sorted(
            blocks,
            key=lambda b: (
                b["start_dt"],
                int(b.get("first_cid") or 0) if int(b.get("first_cid") or 0) > 0 else int(b["pub_ts"]),
                b["bvid"],
            ),
        )

    def _block_key(b: Dict[str, Any]) -> Tuple[int, float, int, int, str]:
        min_page = min(b["pages"]) if b["pages"] else 1
        cid_val = int(b.get("first_cid") or 0)
        # date 级民间补档且从 P2+ 开始（如官方有 P1、民间补 P2~P5），排在 P1 之后
        if b["prec"] == "date":
            if min_page > 1:
                return (2, float(min_page), cid_val, int(b["pub_ts"]), b["bvid"])
            # date 级 P1 民间补档通常补的是官方开播前的缺失前段
            return (0, float(min_page), cid_val, int(b["pub_ts"]), b["bvid"])
        return (1, float(b["est_sort_ts"]), cid_val, min_page, b["bvid"])

    return sorted(blocks, key=_block_key)


def _choose_session_scene_type(parts: Sequence[Dict[str, Any]]) -> str:
    scenes = [str(p.get("scene_type") or "unknown") for p in parts]
    if "group" in scenes:
        return "group"
    if "solo" in scenes:
        return "solo"
    return "unknown"


def _choose_session_title(blocks: Sequence[Dict[str, Any]]) -> str:
    for b in blocks:
        if b["source_type"] == "official" and b["title"]:
            return str(b["title"])
    for b in blocks:
        if b["title"]:
            return str(b["title"])
    return ""


def _generate_session_id(
    up_name: str,
    start_dt: datetime,
    prec: str,
    used_ids: set[str],
) -> str:
    code = _member_code(up_name)
    ymd = start_dt.strftime("%Y%m%d")
    if prec == "date":
        base = f"{code}_{ymd}_d"
    else:
        base = f"{code}_{ymd}_{start_dt.strftime('%H')}"
    if base not in used_ids:
        used_ids.add(base)
        return base
    idx = 2
    while f"{base}_{idx}" in used_ids:
        idx += 1
    sid = f"{base}_{idx}"
    used_ids.add(sid)
    return sid


def _compute_session_plan(
    rows: Sequence[Dict[str, Any]],
    *,
    existing_locked_ids: Optional[set[str]] = None,
    existing_seg_to_sid: Optional[Dict[Tuple[str, int], str]] = None,
    existing_all_sids: Optional[set[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """根据给定可见分 P 集合计算完整的场次聚类计划（纯内存只读计算，保留已有场次 ID 防抢占）."""
    blocks, intra_splits = _build_bv_blocks(rows)
    by_up: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for b in blocks:
        by_up[b["up_name"]].append(b)

    locked_ids = set(existing_locked_ids or set())
    seg_to_old_sid = dict(existing_seg_to_sid or {})
    old_sid_to_keys: Dict[str, set[Tuple[str, int]]] = defaultdict(set)
    for k, old_sid in seg_to_old_sid.items():
        old_sid_to_keys[old_sid].add(k)

    # Pass 0: 先完成全部成员的聚类与段内排序，暂不分配 session_id
    pending_sessions: List[Dict[str, Any]] = []
    for up_name, blist in sorted(by_up.items()):
        blist.sort(
            key=lambda x: (
                x["start_dt"].strftime("%Y-%m-%d"),
                0 if x["prec"] != "date" else 1,
                x["est_sort_ts"],
                x["bvid"],
            )
        )
        up_sessions: List[Dict[str, Any]] = []
        for b in blist:
            matched: Optional[Dict[str, Any]] = None
            reason: Optional[str] = None
            for s in reversed(up_sessions):
                if (b["start_dt"].date() - s["start_dt"].date()).days > 2:
                    break
                r = _can_merge_block_into_session(
                    s["start_dt"],
                    s["end_dt"],
                    s["prec"],
                    s["ntitle"],
                    (x["source_type"] for x in s["blocks"]),
                    (x["bvid"] for x in s["blocks"]),
                    b,
                )
                if r:
                    matched = s
                    reason = r
                    break

            if matched is not None:
                matched["blocks"].append(b)
                matched["match_reason"] = reason or "same_title_merge"
                if b["prec"] != "date":
                    end_dt = b["start_dt"] + timedelta(seconds=int(b["duration_sec"] or 0))
                    if end_dt > matched["end_dt"]:
                        matched["end_dt"] = end_dt
                    if matched["prec"] == "date" or b["start_dt"] < matched["start_dt"]:
                        matched["start_dt"] = b["start_dt"]
                        matched["prec"] = b["prec"]
                    elif b["start_dt"] == matched["start_dt"] and _PREC_RANK[b["prec"]] > _PREC_RANK[matched["prec"]]:
                        matched["prec"] = b["prec"]
            else:
                up_sessions.append(
                    {
                        "up_name": up_name,
                        "start_dt": b["start_dt"],
                        "end_dt": b["start_dt"] + timedelta(seconds=int(b["duration_sec"] or 0)),
                        "prec": b["prec"],
                        "ntitle": b["ntitle"],
                        "match_reason": "single_bv",
                        "blocks": [b],
                    }
                )

        up_sessions.sort(key=lambda s: (s["start_dt"], s["blocks"][0]["bvid"], s["blocks"][0]["pages"][0]))
        for s in up_sessions:
            ordered_blocks = _sort_session_blocks(s["blocks"])
            first_timed = [b for b in ordered_blocks if b["prec"] != "date"]
            if first_timed:
                earliest = min(first_timed, key=lambda b: (b["start_dt"], -_PREC_RANK[b["prec"]]))
                s["start_dt"] = earliest["start_dt"]
                s["prec"] = earliest["prec"]
            part_keys: List[Tuple[str, int]] = []
            part_durs: Dict[Tuple[str, int], int] = {}
            for blk in ordered_blocks:
                for p in blk["parts"]:
                    pk = (str(p["bvid"]), int(p["page"]))
                    part_keys.append(pk)
                    part_durs[pk] = int(p.get("duration_sec") or 0)
            pending_sessions.append(
                {
                    "up_name": up_name,
                    "start_dt": s["start_dt"],
                    "prec": s["prec"],
                    "match_reason": s["match_reason"],
                    "ordered_blocks": ordered_blocks,
                    "part_keys": part_keys,
                    "part_key_set": set(part_keys),
                    "part_durs": part_durs,
                }
            )

    # Pass 1: 优先按 (bvid, page) 交集继承旧 session_id（同一场次保留原 ID，合场优先沿用非 _d 且主时长最大的旧 ID）
    assigned_sids: Dict[int, str] = {}
    claimed_old_sids: set[str] = set()
    claims: List[Tuple[int, int, int, int, str, int]] = []
    for idx, ps in enumerate(pending_sessions):
        overlap_by_sid: Dict[str, List[Tuple[str, int]]] = defaultdict(list)
        for pk in ps["part_keys"]:
            old_sid = seg_to_old_sid.get(pk)
            if old_sid and old_sid not in locked_ids:
                overlap_by_sid[old_sid].append(pk)
        for old_sid, ov_keys in overlap_by_sid.items():
            is_exact = 1 if (ps["part_key_set"] == old_sid_to_keys.get(old_sid)) else 0
            prefer_timed = 1 if (ps["prec"] != "date" and not old_sid.endswith("_d")) else 0
            ov_dur = sum(ps["part_durs"].get(k, 0) for k in ov_keys)
            ov_cnt = len(ov_keys)
            claims.append((is_exact, prefer_timed, ov_dur, ov_cnt, old_sid, idx))

    claims.sort(key=lambda t: (-t[0], -t[1], -t[2], -t[3], t[4], t[5]))
    for _exact, _timed, _dur, _cnt, old_sid, idx in claims:
        if idx in assigned_sids or old_sid in claimed_old_sids:
            continue
        assigned_sids[idx] = old_sid
        claimed_old_sids.add(old_sid)

    # Pass 2: 为新增/拆出的场次分配全新 ID；保留全部历史旧 ID 在 used_ids 中，严禁无交集的新场次复用/抢占旧 ID
    used_ids: set[str] = set(locked_ids) | set(claimed_old_sids) | set(existing_all_sids or set()) | set(old_sid_to_keys.keys())

    all_sessions: List[Dict[str, Any]] = []
    for idx, ps in enumerate(pending_sessions):
        sid = assigned_sids.get(idx)
        if sid is None:
            sid = _generate_session_id(ps["up_name"], ps["start_dt"], ps["prec"], used_ids)

        ordered_blocks = ps["ordered_blocks"]
        flat_parts: List[Dict[str, Any]] = []
        seg_order = 1
        for blk in ordered_blocks:
            for p in blk["parts"]:
                flat_parts.append(
                    {
                        "bvid": str(p["bvid"]),
                        "page": int(p["page"]),
                        "cid": p.get("cid"),
                        "session_id": sid,
                        "segment_order": seg_order,
                        "source_type": blk["source_type"],
                        "part_start_time": p["pdt"].strftime("%Y-%m-%d %H:%M:%S"),
                        "match_reason": ps["match_reason"] if len(ordered_blocks) > 1 else "single_bv",
                        "duration_sec": int(p.get("duration_sec") or 0),
                        "scene_type": str(p.get("scene_type") or "unknown"),
                    }
                )
                seg_order += 1

        all_sessions.append(
            {
                "session_id": sid,
                "up_name": ps["up_name"],
                "live_date": ps["start_dt"].strftime("%Y-%m-%d"),
                "live_start_time": ps["start_dt"].strftime("%Y-%m-%d %H:%M:%S"),
                "time_precision": ps["prec"],
                "session_title": _choose_session_title(ordered_blocks),
                "scene_type": _choose_session_scene_type(flat_parts),
                "bv_count": len({p["bvid"] for p in flat_parts}),
                "part_count": len(flat_parts),
                "sources": sorted({p["source_type"] for p in flat_parts}),
                "segments": flat_parts,
            }
        )

    return all_sessions, intra_splits


def rebuild_live_sessions(
    db: CorpusDB,
    *,
    dry_run: bool = False,
    force_locked: bool = False,
) -> Dict[str, Any]:
    """全量试算或重建全局直播场次索引（默认保护 is_locked=1 人工锁定场次与分 P，且保留已有场次 ID 防抢占）."""
    db.init_db()
    with db.session() as conn:
        all_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT bvid, page, cid, up_name, title, part_title,
                       pub_date, pub_ts, duration_sec, subtitle_status,
                       scene_type, extra_meta
                  FROM videos
                 WHERE is_visible = 1
                   AND subtitle_status IN ('ok', 'asr_empty', 'no_subtitle')
                 ORDER BY up_name ASC, pub_date ASC, pub_ts ASC, bvid ASC, page ASC
                """
            ).fetchall()
        ]

        # 读取现有全部映射作为 ID 稳定锚点（防止增补新分 P 时抢占已有场次 ID）
        existing_all_sids: set[str] = {
            str(r["session_id"])
            for r in conn.execute("SELECT session_id FROM live_sessions").fetchall()
        }
        existing_seg_to_sid: Dict[Tuple[str, int], str] = {}
        old_sid_to_keys: Dict[str, set[Tuple[str, int]]] = defaultdict(set)
        for r in conn.execute("SELECT bvid, page, session_id FROM session_video_segments").fetchall():
            pk = (str(r["bvid"]), int(r["page"]))
            osid = str(r["session_id"])
            existing_seg_to_sid[pk] = osid
            old_sid_to_keys[osid].add(pk)
            existing_all_sids.add(osid)

        locked_seg_keys: set[Tuple[str, int]] = set()
        locked_session_ids: set[str] = set()
        if not force_locked:
            for r in conn.execute(
                "SELECT session_id FROM live_sessions WHERE is_locked = 1"
            ).fetchall():
                locked_session_ids.add(str(r["session_id"]))
            for r in conn.execute(
                """
                SELECT m.bvid, m.page, m.session_id
                  FROM session_video_segments AS m
                  LEFT JOIN live_sessions AS s ON s.session_id = m.session_id
                 WHERE m.is_locked = 1 OR s.is_locked = 1
                """
            ).fetchall():
                locked_seg_keys.add((str(r["bvid"]), int(r["page"])))
                locked_session_ids.add(str(r["session_id"]))

    unlocked_rows = [
        r for r in all_rows if (str(r["bvid"]), int(r["page"])) not in locked_seg_keys
    ]
    plan, intra_splits = _compute_session_plan(
        unlocked_rows,
        existing_locked_ids=locked_session_ids,
        existing_seg_to_sid=existing_seg_to_sid,
        existing_all_sids=existing_all_sids,
    )

    # 自检：确认没有任何旧 ID 被无交集的新场次复用
    id_reuse_violations: List[str] = []
    for s in plan:
        sid = s["session_id"]
        if sid in old_sid_to_keys:
            new_keys = {(seg["bvid"], int(seg["page"])) for seg in s["segments"]}
            if not (old_sid_to_keys[sid] & new_keys):
                id_reuse_violations.append(sid)

    merged_sessions = [s for s in plan if s["bv_count"] > 1]
    off_comm_merges = [s for s in merged_sessions if len(s["sources"]) > 1]
    off_only_merges = [s for s in merged_sessions if s["sources"] == ["official"]]
    comm_only_merges = [s for s in merged_sessions if s["sources"] == ["community"]]

    if not dry_run:
        now = _utc_now_iso()
        with db.session() as conn:
            if force_locked:
                conn.execute("DELETE FROM session_video_segments")
                conn.execute("DELETE FROM live_sessions")
            else:
                conn.execute(
                    """
                    DELETE FROM session_video_segments
                     WHERE is_locked = 0
                       AND session_id NOT IN (SELECT session_id FROM live_sessions WHERE is_locked = 1)
                    """
                )
                conn.execute(
                    """
                    DELETE FROM live_sessions
                     WHERE is_locked = 0
                       AND session_id NOT IN (SELECT DISTINCT session_id FROM session_video_segments)
                    """
                )

            for s in plan:
                conn.execute(
                    """
                    INSERT INTO live_sessions (
                        session_id, up_name, live_date, live_start_time,
                        time_precision, session_title, scene_type,
                        is_locked, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        up_name = excluded.up_name,
                        live_date = excluded.live_date,
                        live_start_time = excluded.live_start_time,
                        time_precision = excluded.time_precision,
                        session_title = excluded.session_title,
                        scene_type = excluded.scene_type,
                        updated_at = excluded.updated_at
                    """,
                    (
                        s["session_id"],
                        s["up_name"],
                        s["live_date"],
                        s["live_start_time"],
                        s["time_precision"],
                        s["session_title"],
                        s["scene_type"],
                        now,
                        now,
                    ),
                )
                for seg in s["segments"]:
                    conn.execute(
                        """
                        INSERT INTO session_video_segments (
                            bvid, page, cid, session_id, segment_order,
                            source_type, part_start_time, match_reason,
                            is_locked, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                        ON CONFLICT(bvid, page) DO UPDATE SET
                            cid = excluded.cid,
                            session_id = excluded.session_id,
                            segment_order = excluded.segment_order,
                            source_type = excluded.source_type,
                            part_start_time = excluded.part_start_time,
                            match_reason = excluded.match_reason,
                            updated_at = excluded.updated_at
                        """,
                        (
                            seg["bvid"],
                            seg["page"],
                            seg["cid"],
                            seg["session_id"],
                            seg["segment_order"],
                            seg["source_type"],
                            seg["part_start_time"],
                            seg["match_reason"],
                            now,
                        ),
                    )

    return {
        "dry_run": dry_run,
        "total_visible_parts": len(all_rows),
        "locked_parts_preserved": len(locked_seg_keys),
        "sessions_built": len(plan),
        "id_reuse_violations": id_reuse_violations,
        "segments_built": sum(s["part_count"] for s in plan),
        "cross_bv_merged_sessions": len(merged_sessions),
        "official_community_merges": len(off_comm_merges),
        "official_only_merges": len(off_only_merges),
        "community_only_merges": len(comm_only_merges),
        "intra_bv_splits": len(intra_splits),
        "official_community_details": [
            {
                "session_id": s["session_id"],
                "up_name": s["up_name"],
                "live_start_time": s["live_start_time"],
                "session_title": s["session_title"],
                "segments": [
                    {
                        "order": seg["segment_order"],
                        "bvid": seg["bvid"],
                        "page": seg["page"],
                        "source_type": seg["source_type"],
                        "duration_sec": seg["duration_sec"],
                    }
                    for seg in s["segments"]
                ],
            }
            for s in off_comm_merges
        ],
    }


def assign_sessions_for_parts(
    db: CorpusDB,
    parts: Sequence[Tuple[str, int]],
) -> Dict[str, Any]:
    """为增量合入的新分 P 自动分配场次（毫秒级、不改动无关旧场次 ID、尊重人工锁定）."""
    db.init_db()
    unique_keys = sorted({(str(b), int(p)) for b, p in parts})
    if not unique_keys:
        return {"assigned_parts": 0, "created_sessions": 0, "attached_sessions": 0}

    now = _utc_now_iso()
    assigned = 0
    created = 0
    attached = 0

    with db.session() as conn:
        # 若整库尚未初始化场次索引，仅针对本批分 P 建档即可（避免在测试库意外全扫）
        target_rows: List[Dict[str, Any]] = []
        for bv, pg in unique_keys:
            row = conn.execute(
                """
                SELECT bvid, page, cid, up_name, title, part_title,
                       pub_date, pub_ts, duration_sec, subtitle_status,
                       scene_type, extra_meta, is_visible
                  FROM videos
                 WHERE bvid = ? AND page = ?
                """,
                (bv, pg),
            ).fetchone()
            if not row:
                continue
            if int(row["is_visible"] or 0) != 1:
                continue
            if str(row["subtitle_status"] or "") not in ("ok", "asr_empty", "no_subtitle"):
                continue
            existing_seg = conn.execute(
                "SELECT is_locked FROM session_video_segments WHERE bvid = ? AND page = ?",
                (bv, pg),
            ).fetchone()
            if existing_seg and int(existing_seg["is_locked"] or 0) == 1:
                continue
            target_rows.append(dict(row))

        if not target_rows:
            return {"assigned_parts": 0, "created_sessions": 0, "attached_sessions": 0}

        used_ids = {
            str(r["session_id"])
            for r in conn.execute("SELECT session_id FROM live_sessions").fetchall()
        }

        blocks, _ = _build_bv_blocks(target_rows)
        for blk in blocks:
            up_name = blk["up_name"]
            bvid = blk["bvid"]

            # 1. 优先检查同 BV 的其他分 P 是否已有场次（如同 BV 追加新分 P）
            same_bv_row = conn.execute(
                "SELECT session_id FROM session_video_segments WHERE bvid = ? ORDER BY page ASC LIMIT 1",
                (bvid,),
            ).fetchone()

            target_sid: Optional[str] = None
            match_reason = "single_bv"

            if same_bv_row:
                target_sid = str(same_bv_row["session_id"])
                match_reason = "same_bv_append"
            else:
                # 2. 在近 ±2 天同成员已有场次中寻找可合并场次
                lo_date = (blk["start_dt"].date() - timedelta(days=2)).strftime("%Y-%m-%d")
                hi_date = (blk["start_dt"].date() + timedelta(days=2)).strftime("%Y-%m-%d")
                cand_sessions = conn.execute(
                    """
                    SELECT session_id, live_start_time, time_precision, session_title, is_locked
                      FROM live_sessions
                     WHERE up_name = ?
                       AND live_date >= ?
                       AND live_date <= ?
                     ORDER BY live_start_time DESC
                    """,
                    (up_name, lo_date, hi_date),
                ).fetchall()

                for cs in cand_sessions:
                    csid = str(cs["session_id"])
                    try:
                        cs_start = datetime.strptime(str(cs["live_start_time"]), "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        continue
                    seg_rows = conn.execute(
                        """
                        SELECT m.bvid, m.source_type, COALESCE(v.duration_sec, 0) AS duration_sec
                          FROM session_video_segments AS m
                          LEFT JOIN videos AS v ON v.bvid = m.bvid AND v.page = m.page
                         WHERE m.session_id = ?
                        """,
                        (csid,),
                    ).fetchall()
                    tot_dur = sum(int(sr["duration_sec"] or 0) for sr in seg_rows)
                    cs_end = cs_start + timedelta(seconds=tot_dur)
                    reason = _can_merge_block_into_session(
                        cs_start,
                        cs_end,
                        str(cs["time_precision"] or "hour"),
                        _norm_title_key(str(cs["session_title"] or "")),
                        (str(sr["source_type"] or "official") for sr in seg_rows),
                        (str(sr["bvid"]) for sr in seg_rows),
                        blk,
                    )
                    if reason:
                        target_sid = csid
                        match_reason = reason
                        break

            if target_sid is None:
                target_sid = _generate_session_id(up_name, blk["start_dt"], blk["prec"], used_ids)
                conn.execute(
                    """
                    INSERT INTO live_sessions (
                        session_id, up_name, live_date, live_start_time,
                        time_precision, session_title, scene_type,
                        is_locked, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
                    """,
                    (
                        target_sid,
                        up_name,
                        blk["start_dt"].strftime("%Y-%m-%d"),
                        blk["start_dt"].strftime("%Y-%m-%d %H:%M:%S"),
                        blk["prec"],
                        blk["title"],
                        _choose_session_scene_type(blk["parts"]),
                        now,
                        now,
                    ),
                )
                created += 1
                next_order = 1
            else:
                attached += 1
                max_ord = conn.execute(
                    "SELECT COALESCE(MAX(segment_order), 0) FROM session_video_segments WHERE session_id = ?",
                    (target_sid,),
                ).fetchone()[0]
                next_order = int(max_ord or 0) + 1
                # 若新分 P 为团播且场次未锁定，自动同步提升场次 scene_type
                if _choose_session_scene_type(blk["parts"]) == "group":
                    conn.execute(
                        "UPDATE live_sessions SET scene_type = 'group', updated_at = ? WHERE session_id = ? AND is_locked = 0",
                        (now, target_sid),
                    )

            for idx, p in enumerate(blk["parts"]):
                conn.execute(
                    """
                    INSERT INTO session_video_segments (
                        bvid, page, cid, session_id, segment_order,
                        source_type, part_start_time, match_reason,
                        is_locked, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(bvid, page) DO UPDATE SET
                        cid = excluded.cid,
                        session_id = excluded.session_id,
                        segment_order = excluded.segment_order,
                        source_type = excluded.source_type,
                        part_start_time = excluded.part_start_time,
                        match_reason = excluded.match_reason,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(p["bvid"]),
                        int(p["page"]),
                        p.get("cid"),
                        target_sid,
                        next_order + idx,
                        blk["source_type"],
                        p["pdt"].strftime("%Y-%m-%d %H:%M:%S"),
                        match_reason,
                        now,
                    ),
                )
                assigned += 1

    return {
        "assigned_parts": assigned,
        "created_sessions": created,
        "attached_sessions": attached,
    }


def assign_part_to_session(
    db: CorpusDB,
    *,
    bvid: str,
    pages: Optional[Sequence[int]] = None,
    session_id: Optional[str] = None,
    session_title: Optional[str] = None,
    live_start_time: Optional[str] = None,
    segment_order_start: Optional[int] = None,
    lock: bool = True,
    notes: str = "",
) -> Dict[str, Any]:
    """人工合场 / 拆场 / 改标题 / 调序并默认加锁（支持把一个 BV 的不同 P 拆入不同场次）."""
    db.init_db()
    now = _utc_now_iso()
    lock_int = 1 if lock else 0

    with db.session() as conn:
        if pages:
            ph = ", ".join("?" for _ in pages)
            vrows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM videos WHERE bvid = ? AND page IN ({ph}) ORDER BY page ASC",
                    [bvid, *[int(p) for p in pages]],
                ).fetchall()
            ]
        else:
            vrows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM videos WHERE bvid = ? ORDER BY page ASC", (bvid,)
                ).fetchall()
            ]

        if not vrows:
            raise ValueError(f"主库中未找到指定视频分 P: {bvid} pages={pages}")

        up_name = str(vrows[0]["up_name"])
        src = _infer_source_type(vrows[0].get("extra_meta"))
        dt0, prec0 = parse_live_start_time(
            str(vrows[0].get("part_title") or "") or str(vrows[0].get("title") or ""),
            str(vrows[0].get("pub_date") or ""),
        )
        if dt0 is None:
            dt0 = datetime.strptime(str(vrows[0]["pub_date"])[:10], "%Y-%m-%d")
            prec0 = "date"

        eff_start = (live_start_time or "").strip() or dt0.strftime("%Y-%m-%d %H:%M:%S")
        eff_date = eff_start[:10]
        eff_title = (session_title or "").strip() or clean_session_title(str(vrows[0].get("title") or ""))

        if session_id and session_id.strip():
            sid = session_id.strip()
            existing_s = conn.execute(
                "SELECT session_id FROM live_sessions WHERE session_id = ?", (sid,)
            ).fetchone()
            if existing_s:
                if session_title:
                    conn.execute(
                        "UPDATE live_sessions SET session_title = ?, is_locked = ?, updated_at = ? WHERE session_id = ?",
                        (eff_title, lock_int, now, sid),
                    )
                if live_start_time:
                    conn.execute(
                        "UPDATE live_sessions SET live_start_time = ?, live_date = ?, is_locked = ?, updated_at = ? WHERE session_id = ?",
                        (eff_start, eff_date, lock_int, now, sid),
                    )
                if notes:
                    conn.execute(
                        "UPDATE live_sessions SET notes = ?, is_locked = ?, updated_at = ? WHERE session_id = ?",
                        (notes.strip(), lock_int, now, sid),
                    )
                elif lock_int:
                    conn.execute(
                        "UPDATE live_sessions SET is_locked = 1, updated_at = ? WHERE session_id = ?",
                        (now, sid),
                    )
            else:
                conn.execute(
                    """
                    INSERT INTO live_sessions (
                        session_id, up_name, live_date, live_start_time,
                        time_precision, session_title, scene_type,
                        is_locked, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        up_name,
                        eff_date,
                        eff_start,
                        prec0 or "hour",
                        eff_title,
                        _choose_session_scene_type(vrows),
                        lock_int,
                        notes.strip(),
                        now,
                        now,
                    ),
                )
        else:
            used_ids = {
                str(r["session_id"])
                for r in conn.execute("SELECT session_id FROM live_sessions").fetchall()
            }
            sid = _generate_session_id(up_name, dt0, prec0 or "hour", used_ids)
            conn.execute(
                """
                INSERT INTO live_sessions (
                    session_id, up_name, live_date, live_start_time,
                    time_precision, session_title, scene_type,
                    is_locked, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    up_name,
                    eff_date,
                    eff_start,
                    prec0 or "hour",
                    eff_title,
                    _choose_session_scene_type(vrows),
                    lock_int,
                    notes.strip(),
                    now,
                    now,
                ),
            )

        if segment_order_start is not None:
            base_ord = int(segment_order_start)
        else:
            cur_max = conn.execute(
                "SELECT COALESCE(MAX(segment_order), 0) FROM session_video_segments WHERE session_id = ?",
                (sid,),
            ).fetchone()[0]
            base_ord = int(cur_max or 0) + 1

        old_sids: set[str] = set()
        for idx, vr in enumerate(vrows):
            pg = int(vr["page"])
            prev = conn.execute(
                "SELECT session_id FROM session_video_segments WHERE bvid = ? AND page = ?",
                (bvid, pg),
            ).fetchone()
            if prev and str(prev["session_id"]) != sid:
                old_sids.add(str(prev["session_id"]))
            conn.execute(
                """
                INSERT INTO session_video_segments (
                    bvid, page, cid, session_id, segment_order,
                    source_type, part_start_time, match_reason,
                    is_locked, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?)
                ON CONFLICT(bvid, page) DO UPDATE SET
                    cid = excluded.cid,
                    session_id = excluded.session_id,
                    segment_order = excluded.segment_order,
                    source_type = excluded.source_type,
                    part_start_time = excluded.part_start_time,
                    match_reason = 'manual',
                    is_locked = excluded.is_locked,
                    updated_at = excluded.updated_at
                """,
                (
                    bvid,
                    pg,
                    vr.get("cid"),
                    sid,
                    base_ord + idx,
                    src,
                    eff_start,
                    lock_int,
                    now,
                ),
            )

        # 清理拆出后已变空的旧未锁定场次
        for old_sid in old_sids:
            rem = conn.execute(
                "SELECT COUNT(*) FROM session_video_segments WHERE session_id = ?", (old_sid,)
            ).fetchone()[0]
            if int(rem or 0) == 0:
                conn.execute(
                    "DELETE FROM live_sessions WHERE session_id = ? AND is_locked = 0",
                    (old_sid,),
                )

    return {
        "status": "ok",
        "session_id": sid,
        "bvid": bvid,
        "pages": [int(v["page"]) for v in vrows],
        "locked": bool(lock_int),
    }


def get_session_manifest(
    db: CorpusDB,
    *,
    up_name: Optional[str] = None,
    session_id: Optional[str] = None,
    merged_only: bool = False,
    limit: int = 0,
) -> List[Dict[str, Any]]:
    """查询扁平只读视图 v_session_manifest."""
    db.init_db()
    clauses: List[str] = []
    params: List[Any] = []
    if up_name:
        clauses.append("up_name = ?")
        params.append(up_name.strip())
    if session_id:
        clauses.append("session_id = ?")
        params.append(session_id.strip())
    if merged_only:
        clauses.append(
            "session_id IN (SELECT session_id FROM v_session_manifest GROUP BY session_id HAVING COUNT(DISTINCT bvid) > 1)"
        )
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""
    with db.session() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM v_session_manifest
            {where_sql}
             ORDER BY live_start_time DESC, session_id ASC, segment_order ASC
            {limit_sql}
            """,
            params,
        ).fetchall()
    return [dict(r) for r in rows]
