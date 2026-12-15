"""多源增量检测、三方完整性交叉校验与冷静期裁决引擎.

支持三个优先级来源：
  1. 官方回放（4 位成员官方直播回放列表，priority=10）
  2. 民间 UP 录播（如 @小海獭kiku 无弹幕合集 priority=20、@愉光Omega 无弹幕录播 priority=22、@丸子弹幕版录播机 priority=25）
  3. 云主机自录 OSS（阿里云主机四房间监录 + OSS 暂存，priority=30）

核心设计：
  - 所有观察期事件与候选快照均存放在隔离缓存库（data/incremental_cache.db）的
    ms_events / ms_candidates 表中，主库零结构改动、零中间态污染；
  - 完整性采用三方最大有效净时长交叉校验（民间多 P 自动去重弹幕/纯净双版本）；
  - 官方完整当晚零延迟直通入库；官方缺/残时进入冷静期，在 OSS 到期日 21:00（或无 OSS 满 48h）
    按 官方 > 民间 > OSS 选出完整源；
  - 仅在必须启用 OSS 兜底时先写 `.hold` 锁定 OSS 目录，遵守云主机「录制优先」空闲后经内网
    流式抽音频缓存至本机，缓存完即释放 `.hold` 并进入 Qwen3-ASR -> CAM++ 声纹 -> 合入主库。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .bilibili_client import BilibiliClient, SpaceVideoBrief, VideoInfo, VideoPageInfo
from .config import AppConfig, CommunitySourceConfig, MultiSourceSyncConfig
from .db import CorpusDB, VideoRecord
from .oss_bridge import (
    BEIJING_TZ,
    CloudProbeResult,
    CloudRecorderBusyError,
    OSS_AUDIO_CACHE_DIR,
    OssLiveSession,
    clear_oss_hold,
    extract_oss_segment_to_local_wav,
    get_oss_cached_wav_path,
    probe_cloud_oss_sessions,
    set_oss_hold,
)
from .sessions import MEMBER_PREFIX_MAP, parse_live_start_time

ProgressCallback = Callable[[str], None]

MIN_ASR_DURATION_SEC = 15

SOURCE_PRIORITY_OFFICIAL = 10
SOURCE_PRIORITY_COMMUNITY_CLEAN = 20
SOURCE_PRIORITY_COMMUNITY_DANMU = 25
SOURCE_PRIORITY_OSS = 30

_RE_GROUP_TAG = re.compile(r"四禧丸子|团播|全员|四连坐|双播|三播", re.IGNORECASE)
_RE_CLEAN_PAGE = re.compile(r"纯净版|无弹幕|去弹幕", re.IGNORECASE)
_RE_DANMU_PAGE = re.compile(r"弹幕版|内嵌弹幕|有弹幕", re.IGNORECASE)
_RE_TITLE_NOISE = re.compile(
    r"【[^】]*?(?:直播回放|直播录播|直播录像|无弹幕|弹幕版|纯净版|水印|沐霂是mumu呀|又一充电中|恬豆发芽了|梨安不迷路|四禧丸子|团播)[^】]*?】"
    r"|【(?:沐霂|又一|恬豆|梨安)】"
    r"|直播回放|直播录播|弹幕版|无弹幕|纯净版|录播|回放"
    r"|20\d{2}[年.\-/]\d{1,2}[月.\-/]\d{1,2}[日]?(?:[-_\s]+\d{2}[:\-]\d{2}(?:[:\-]\d{2}(?:-\d{3})?)?|\d{1,2}点(?:\d{1,2}分)?场?)?"
    r"|(?<!\d)2[2-9][.\-/]\d{1,2}[.\-/]\d{1,2}(?!\d)",
    re.IGNORECASE,
)
_RE_NON_ALNUM_ZH = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_RE_OSS_FILE_TITLE = re.compile(r"^(.+?)\+\d{4}-\d{2}-\d{2}\+\d{2}-\d{2}-\d{2}(?:\.[^.]+)?$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: Optional[datetime] = None) -> str:
    return (dt or _utc_now()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_dt(text: str) -> Optional[datetime]:
    s = (text or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BEIJING_TZ)
        return dt
    except ValueError:
        return None


def normalize_live_title(title: str) -> str:
    """提取用于跨源比对的归一化直播主题."""
    s = _RE_TITLE_NOISE.sub(" ", (title or "").strip())
    s = _RE_NON_ALNUM_ZH.sub("", s.lower())
    return s


def title_similarity(norm_a: str, norm_b: str) -> float:
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    if norm_a in norm_b or norm_b in norm_a:
        shorter = min(len(norm_a), len(norm_b))
        longer = max(len(norm_a), len(norm_b))
        return max(0.75, shorter / longer)
    return SequenceMatcher(None, norm_a, norm_b).ratio()


def parse_member_from_community_title(
    title: str,
    cfg: AppConfig,
) -> Tuple[Optional[str], bool]:
    """从民间录播标题识别成员简称与团播标记.

    返回 (up_name, is_group_hint)：
      - 若明确匹配四成员之一 -> (成员简称, 是否含团播词)
      - 若未指明具体成员但含「四禧丸子」/「团播」-> (group_up_name 如 "团播", True)
      - 否则 -> (None, False)（视为非四禧丸子相关投稿，忽略）
    """
    raw = (title or "").strip()
    lowered = raw.lower()
    is_group_hint = bool(_RE_GROUP_TAG.search(raw))

    # 优先匹配方括号前缀如 【沐霂是MUMU呀】 / 【恬豆发芽了】 / 【四禧丸子】
    brackets = re.findall(r"[【\[]([^】\]]+)[】\]]", raw)
    for btxt in brackets:
        bl = btxt.strip().lower()
        for m in cfg.members:
            if m.official_name.lower() in bl or m.up_name.lower() == bl:
                return m.up_name, is_group_hint
        if "四禧丸子" in btxt or "团播" in btxt:
            return cfg.multi_source.group_up_name, True

    for m in cfg.members:
        if m.official_name.lower() in lowered or m.up_name in raw:
            return m.up_name, is_group_hint

    if is_group_hint:
        return cfg.multi_source.group_up_name, True
    return None, False


def extract_live_date_and_start(
    title: str,
    fallback_pub_date: str = "",
    part_titles: Sequence[str] = (),
) -> Tuple[str, Optional[int]]:
    """提取直播开播日期 YYYY-MM-DD（北京时间）与近似开播 epoch（秒）."""
    candidates: List[Tuple[datetime, str]] = []
    dt_t, prec_t = parse_live_start_time(title, fallback_date=fallback_pub_date)
    if dt_t is not None and prec_t is not None:
        candidates.append((dt_t, prec_t))

    for pt in part_titles[:3]:
        dt_p, prec_p = parse_live_start_time(pt, fallback_date=fallback_pub_date)
        if dt_p is not None and prec_p is not None:
            candidates.append((dt_p, prec_p))
            break

    prec_rank = {"second": 3, "minute": 2, "hour": 1, "date": 0}
    if candidates:
        best_dt, best_prec = max(candidates, key=lambda x: prec_rank.get(x[1], -1))
        live_date = best_dt.strftime("%Y-%m-%d")
        if best_prec in ("second", "minute", "hour"):
            start_ts = int(best_dt.replace(tzinfo=BEIJING_TZ).timestamp())
        else:
            start_ts = None
        return live_date, start_ts

    return (fallback_pub_date or "1970-01-01")[:10], None


def deduplicate_community_pages(
    pages: Sequence[VideoPageInfo],
    *,
    prefer_clean: bool = True,
) -> Tuple[List[int], int]:
    """对民间多 P 投稿剔除重复版本（如同时含纯净版与弹幕版），返回 (选中分 P 列表, 有效净时长秒)."""
    if not pages:
        return [], 0

    clean_pages: List[VideoPageInfo] = []
    danmu_pages: List[VideoPageInfo] = []
    neutral_pages: List[VideoPageInfo] = []

    for p in pages:
        pt = p.part_title or ""
        is_c = bool(_RE_CLEAN_PAGE.search(pt))
        is_d = bool(_RE_DANMU_PAGE.search(pt)) and not is_c
        if is_c:
            clean_pages.append(p)
        elif is_d:
            danmu_pages.append(p)
        else:
            neutral_pages.append(p)

    # 仅当同时存在纯净版与弹幕版分 P 时执行双版本去重
    if clean_pages and danmu_pages:
        chosen = list(clean_pages if prefer_clean else danmu_pages)
        chosen_durs = [int(p.duration_sec or 0) for p in chosen]
        for npg in neutral_pages:
            nd = int(npg.duration_sec or 0)
            if not any(abs(nd - cd) <= 90 for cd in chosen_durs if cd > 0):
                chosen.append(npg)
        chosen.sort(key=lambda x: x.page)
        return [p.page for p in chosen], sum(int(p.duration_sec or 0) for p in chosen)

    all_pages = sorted(pages, key=lambda x: x.page)
    return [p.page for p in all_pages], sum(int(p.duration_sec or 0) for p in all_pages)


def ensure_multi_source_schema(cache_db: CorpusDB) -> None:
    """在隔离缓存库中幂等创建多源观察池与候选快照表（主库零侵入）."""
    cache_db.init_db()
    with cache_db.session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ms_events (
                event_key            TEXT PRIMARY KEY,
                up_name              TEXT NOT NULL,
                live_date            TEXT NOT NULL,
                live_start_ts        INTEGER,
                title_norm           TEXT NOT NULL DEFAULT '',
                display_title        TEXT NOT NULL DEFAULT '',
                is_group             INTEGER NOT NULL DEFAULT 0,
                status               TEXT NOT NULL DEFAULT 'observing',
                selected_source_type TEXT NOT NULL DEFAULT '',
                selected_source_key  TEXT NOT NULL DEFAULT '',
                selected_bvid        TEXT NOT NULL DEFAULT '',
                decision_reason      TEXT NOT NULL DEFAULT '',
                ref_duration_sec     INTEGER NOT NULL DEFAULT 0,
                oss_expires_at       TEXT NOT NULL DEFAULT '',
                oss_broadcaster      TEXT NOT NULL DEFAULT '',
                oss_live_date        TEXT NOT NULL DEFAULT '',
                oss_held             INTEGER NOT NULL DEFAULT 0,
                first_seen_at        TEXT NOT NULL,
                updated_at           TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ms_candidates (
                event_key              TEXT NOT NULL,
                source_type            TEXT NOT NULL,
                source_key             TEXT NOT NULL,
                source_label           TEXT NOT NULL,
                source_priority        INTEGER NOT NULL,
                up_name                TEXT NOT NULL,
                live_date              TEXT NOT NULL,
                live_start_ts          INTEGER,
                title                  TEXT NOT NULL,
                title_norm             TEXT NOT NULL DEFAULT '',
                effective_duration_sec INTEGER NOT NULL DEFAULT 0,
                raw_duration_sec       INTEGER NOT NULL DEFAULT 0,
                selected_pages_json    TEXT NOT NULL DEFAULT '[]',
                meta_json              TEXT NOT NULL DEFAULT '{}',
                first_seen_at          TEXT NOT NULL,
                last_seen_at           TEXT NOT NULL,
                PRIMARY KEY (event_key, source_type, source_key)
            );

            CREATE TABLE IF NOT EXISTS ms_overlap_holds (
                bvid               TEXT NOT NULL,
                page               INTEGER NOT NULL,
                up_name            TEXT NOT NULL,
                pub_date           TEXT NOT NULL DEFAULT '',
                title              TEXT NOT NULL DEFAULT '',
                hold_kind          TEXT NOT NULL,
                overlap_ratio      REAL NOT NULL DEFAULT 0.0,
                matched_samples    INTEGER NOT NULL DEFAULT 0,
                total_samples      INTEGER NOT NULL DEFAULT 0,
                matched_bvid       TEXT NOT NULL DEFAULT '',
                matched_title      TEXT NOT NULL DEFAULT '',
                matched_pages_json TEXT NOT NULL DEFAULT '[]',
                sample_pairs_json  TEXT NOT NULL DEFAULT '[]',
                trim_plan_json     TEXT NOT NULL DEFAULT '{}',
                status             TEXT NOT NULL DEFAULT 'pending',
                created_at         TEXT NOT NULL,
                updated_at         TEXT NOT NULL,
                PRIMARY KEY (bvid, page)
            );

            CREATE INDEX IF NOT EXISTS idx_ms_events_status ON ms_events(status, live_date);
            CREATE INDEX IF NOT EXISTS idx_ms_events_up_date ON ms_events(up_name, live_date);
            CREATE INDEX IF NOT EXISTS idx_ms_cands_source ON ms_candidates(source_type, source_key);
            CREATE INDEX IF NOT EXISTS idx_ms_overlap_status ON ms_overlap_holds(status, bvid, page);
            """
        )
        hold_cols = {r[1] for r in conn.execute("PRAGMA table_info(ms_overlap_holds)").fetchall()}
        if "trim_plan_json" not in hold_cols:
            conn.execute(
                "ALTER TABLE ms_overlap_holds ADD COLUMN trim_plan_json TEXT NOT NULL DEFAULT '{}'"
            )


@dataclass
class SourceCandidate:
    source_type: str  # official | community_clean | community_danmu | oss
    source_key: str   # bvid or oss job_name
    source_label: str
    source_priority: int
    up_name: str
    live_date: str
    title: str
    effective_duration_sec: int
    raw_duration_sec: int
    live_start_ts: Optional[int] = None
    is_group_hint: bool = False
    selected_pages: List[int] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)


def _date_diff_days(d1: str, d2: str) -> int:
    try:
        t1 = datetime.strptime(d1[:10], "%Y-%m-%d").date()
        t2 = datetime.strptime(d2[:10], "%Y-%m-%d").date()
        return abs((t1 - t2).days)
    except ValueError:
        return 999


def is_duration_complete(
    duration_sec: int,
    ref_duration_sec: int,
    *,
    ratio: float = 0.93,
    diff_sec: int = 600,
) -> bool:
    """判定某候选有效时长相对参考基准是否完整."""
    if ref_duration_sec <= 0:
        return duration_sec > 0
    if duration_sec <= 0:
        return False
    return (duration_sec >= ref_duration_sec * ratio) or (
        (ref_duration_sec - duration_sec) <= diff_sec
    )


def compute_oss_decision_deadline(
    oss_expires_at: str,
    first_seen_at: str,
    *,
    decision_hour_bjt: int = 21,
) -> datetime:
    """计算带 OSS 候选事件的拍板时刻（OSS 到期日当晚 21:00 北京时间，留 15 分钟提前缓冲）."""
    exp_dt = _parse_iso_dt(oss_expires_at)
    if exp_dt is not None:
        exp_bjt = exp_dt.astimezone(BEIJING_TZ)
        dec = datetime(
            exp_bjt.year,
            exp_bjt.month,
            exp_bjt.day,
            int(decision_hour_bjt),
            0,
            0,
            tzinfo=BEIJING_TZ,
        ) - timedelta(minutes=15)
        alt = exp_bjt - timedelta(hours=3)
        return min(dec, alt)

    fs_dt = _parse_iso_dt(first_seen_at) or _utc_now()
    return fs_dt.astimezone(BEIJING_TZ) + timedelta(hours=72)


def _is_oss_candidate_verified(cand: Dict[str, Any]) -> bool:
    """严格校验 OSS 候选的全部录制分段均存在且字节数与 report.json 一致，杜绝拉取半成品."""
    ometa = (
        json.loads(cand.get("meta_json") or "{}")
        if isinstance(cand.get("meta_json"), str)
        else (cand.get("meta_json") or {})
    )
    if ometa.get("all_segments_verified") is False:
        return False
    segs = ometa.get("segments") or []
    if not segs:
        return False
    expected_cnt = int(ometa.get("segment_count") or len(segs))
    if expected_cnt > 0 and len(segs) != expected_cnt:
        return False
    return all(
        bool(sg.get("exists_in_oss")) and bool(sg.get("size_matches", True))
        for sg in segs
    )


def evaluate_event_decision(
    event: Dict[str, Any],
    candidates: Sequence[Dict[str, Any]],
    *,
    now_utc: Optional[datetime] = None,
    ms_cfg: Optional[MultiSourceSyncConfig] = None,
    cloud_pending_up_dates: Optional[set[Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    """根据优先级（官方 > 民间 > OSS）、三方完整度交叉验证与冷静期窗口做出拍板决策.

    返回：
      {
        "action": "stage_bili" | "stage_oss" | "observe" | "skip",
        "winner": candidate_dict | None,
        "ref_duration_sec": int,
        "reason": str,
        "deadline_bjt": str,
      }
    """
    cfg = ms_cfg or MultiSourceSyncConfig()
    now_bjt = (now_utc or _utc_now()).astimezone(BEIJING_TZ)
    if not candidates:
        return {
            "action": "skip",
            "winner": None,
            "ref_duration_sec": 0,
            "reason": "无有效候选源",
            "deadline_bjt": "",
        }

    # 1. 计算三方交叉验证基准时长（OSS complete_within_60_seconds 具备最高基准可信度）
    max_all = max(int(c.get("effective_duration_sec") or 0) for c in candidates)
    oss_cands = [c for c in candidates if c.get("source_type") == "oss"]
    ref_dur = max_all
    for oc in oss_cands:
        ometa = json.loads(oc.get("meta_json") or "{}") if isinstance(oc.get("meta_json"), str) else (oc.get("meta_json") or {})
        if ometa.get("oss_result") == "complete_within_60_seconds":
            ref_dur = max(int(oc.get("effective_duration_sec") or 0), max_all)

    def _cand_complete(c: Dict[str, Any]) -> bool:
        return is_duration_complete(
            int(c.get("effective_duration_sec") or 0),
            ref_dur,
            ratio=cfg.completeness_ratio,
            diff_sec=cfg.completeness_diff_sec,
        )

    # 2. 零延迟快通：官方回放已出现且通过三方完整度校验，立刻放行官方入库
    #    防呆：若尚无 OSS report.json 且云主机当前正在录制/上传该主播当天场次，暂缓一轮避免残缺官方抢跑
    official_cands = [c for c in candidates if c.get("source_type") == "official"]
    complete_officials = [c for c in official_cands if _cand_complete(c)]
    if complete_officials:
        ev_up = str(event.get("up_name") or "")
        ev_date = str(event.get("live_date") or "")
        cloud_uploading_same = False
        if not oss_cands and cloud_pending_up_dates and ev_up and ev_date:
            for p_up, p_date in cloud_pending_up_dates:
                if p_up == ev_up and (not p_date or _date_diff_days(p_date, ev_date) <= 1):
                    cloud_uploading_same = True
                    break
        if cloud_uploading_same:
            return {
                "action": "observe",
                "winner": None,
                "ref_duration_sec": ref_dur,
                "reason": "云主机仍在录制或上传 OSS（尚未生成 report.json），暂缓官方直通待三方完整度校验",
                "deadline_bjt": "",
            }
        winner = max(complete_officials, key=lambda c: int(c.get("effective_duration_sec") or 0))
        return {
            "action": "stage_bili",
            "winner": winner,
            "ref_duration_sec": ref_dur,
            "reason": f"官方回放完整({winner['effective_duration_sec']}s / 基准 {ref_dur}s)，零延迟直通入库",
            "deadline_bjt": "",
        }

    # 3. 计算冷静期截止时刻
    first_seen = str(event.get("first_seen_at") or _utc_iso())
    if oss_cands:
        oss_exp = str(event.get("oss_expires_at") or "")
        if not oss_exp:
            for oc in oss_cands:
                ometa = json.loads(oc.get("meta_json") or "{}") if isinstance(oc.get("meta_json"), str) else (oc.get("meta_json") or {})
                if ometa.get("expires_at"):
                    oss_exp = str(ometa["expires_at"])
                    break
        deadline = compute_oss_decision_deadline(
            oss_exp, first_seen, decision_hour_bjt=cfg.oss_decision_hour_bjt
        )
    else:
        fs_dt = _parse_iso_dt(first_seen) or _utc_now()
        deadline = fs_dt.astimezone(BEIJING_TZ) + timedelta(hours=int(cfg.community_wait_hours))

    deadline_str = deadline.isoformat()

    # 4. 未到截止时刻：继续观察等待官方上架/补全
    if now_bjt < deadline:
        has_off = bool(official_cands)
        reason = (
            f"官方暂残缺({official_cands[0]['effective_duration_sec']}s < 基准 {ref_dur}s)，冷静期观察至 {deadline.strftime('%m-%d %H:%M')}"
            if has_off
            else f"官方尚未上架，冷静期观察至 {deadline.strftime('%m-%d %H:%M')}"
        )
        return {
            "action": "observe",
            "winner": None,
            "ref_duration_sec": ref_dur,
            "reason": reason,
            "deadline_bjt": deadline_str,
        }

    # 5. 已到截止时刻：在所有可用完整候选中按优先级（官方 > 民间无弹幕 > 民间弹幕 > OSS）裁决
    playable_complete: List[Dict[str, Any]] = []
    for c in candidates:
        if c.get("source_type") == "oss" and not _is_oss_candidate_verified(c):
            continue
        if _cand_complete(c):
            playable_complete.append(c)

    if playable_complete:
        playable_complete.sort(
            key=lambda c: (int(c.get("source_priority") or 99), -int(c.get("effective_duration_sec") or 0))
        )
        winner = playable_complete[0]
    else:
        # 极端兜底：取有效时长最长的可用源（时长差 <= 600s 时优先 B 站可跳转源）
        usable = []
        for c in candidates:
            if c.get("source_type") == "oss" and not _is_oss_candidate_verified(c):
                continue
            usable.append(c)
        if not usable:
            return {
                "action": "skip",
                "winner": None,
                "ref_duration_sec": ref_dur,
                "reason": "到期时无可用源（OSS 已清理且无 B 站录播）",
                "deadline_bjt": deadline_str,
            }
        best_dur = max(int(c.get("effective_duration_sec") or 0) for c in usable)
        near_best = [c for c in usable if best_dur - int(c.get("effective_duration_sec") or 0) <= cfg.completeness_diff_sec]
        near_best.sort(
            key=lambda c: (int(c.get("source_priority") or 99), -int(c.get("effective_duration_sec") or 0))
        )
        winner = near_best[0]

    wtype = str(winner.get("source_type") or "")
    if wtype == "oss":
        return {
            "action": "stage_oss",
            "winner": winner,
            "ref_duration_sec": ref_dur,
            "reason": f"已达 OSS 到期拍板线，官方/民间缺失或残缺，启用 OSS 兜底 ({winner['effective_duration_sec']}s / 基准 {ref_dur}s)",
            "deadline_bjt": deadline_str,
        }
    return {
        "action": "stage_bili",
        "winner": winner,
        "ref_duration_sec": ref_dur,
        "reason": f"已达拍板线，选用高优完整源 {winner.get('source_label')} ({winner['effective_duration_sec']}s / 基准 {ref_dur}s)",
        "deadline_bjt": deadline_str,
    }


def _find_or_create_event_key(
    cache_db: CorpusDB,
    cand: SourceCandidate,
    group_up_name: str,
) -> str:
    """将候选归入已有观察事件或新建唯一 event_key."""
    norm_t = normalize_live_title(cand.title)
    with cache_db.session() as conn:
        # 1. 同 (source_type, source_key) 已存在：直接复用
        existing = conn.execute(
            """
            SELECT event_key FROM ms_candidates
             WHERE source_type = ? AND source_key = ?
             LIMIT 1
            """,
            (cand.source_type, cand.source_key),
        ).fetchone()
        if existing:
            return str(existing["event_key"])

        # 2. 在 live_date ±1 天内查找兼容事件
        rows = conn.execute(
            """
            SELECT * FROM ms_events
             WHERE status NOT IN ('skipped')
             ORDER BY live_date DESC, event_key ASC
            """
        ).fetchall()

        best_key: Optional[str] = None
        best_score = -1.0

        for ev in rows:
            ddiff = _date_diff_days(str(ev["live_date"]), cand.live_date)
            if ddiff > 1:
                continue

            ev_up = str(ev["up_name"])
            same_up = (ev_up == cand.up_name)
            group_bridge = (
                (ev_up == group_up_name and cand.up_name != group_up_name)
                or (cand.up_name == group_up_name and ev_up != group_up_name)
            )
            if not same_up and not group_bridge:
                continue

            # 不把同一来源主体（同 source_type + 同 source_label）的两个不同 source_key 混为同一场；
            # 允许不同民间 UP（如 小海獭kiku 与 愉光Omega）共享同一 event_key，也允许同一民间 UP 对同场次的双投稿归并。
            sim = title_similarity(str(ev["title_norm"] or ""), norm_t)
            if cand.source_type in ("official", "oss"):
                same_src_conflict = conn.execute(
                    """
                    SELECT 1 FROM ms_candidates
                     WHERE event_key = ? AND source_type = ? AND source_key != ?
                     LIMIT 1
                    """,
                    (ev["event_key"], cand.source_type, cand.source_key),
                ).fetchone()
                if same_src_conflict:
                    continue
            else:
                same_up_conflict = conn.execute(
                    """
                    SELECT 1 FROM ms_candidates
                     WHERE event_key = ? AND source_type = ? AND source_label = ? AND source_key != ?
                     LIMIT 1
                    """,
                    (ev["event_key"], cand.source_type, cand.source_label, cand.source_key),
                ).fetchone()
                if same_up_conflict and sim < 0.70:
                    continue

            # 若均有开播时间戳，且间隔超过 3 小时则视为不同场次
            ev_ts = ev["live_start_ts"]
            if ev_ts and cand.live_start_ts:
                if abs(int(ev_ts) - int(cand.live_start_ts)) > 3 * 3600:
                    continue

            ev_dur = int(ev["ref_duration_sec"] or 0)
            dur_close = (
                ev_dur > 0
                and cand.effective_duration_sec > 0
                and min(ev_dur, cand.effective_duration_sec) / max(ev_dur, cand.effective_duration_sec) >= 0.85
            )

            if group_bridge:
                # 团播跨成员桥接要求更严格：同日且标题相似或时长高度吻合
                if ddiff > 0 or (sim < 0.45 and not dur_close):
                    continue
            elif ddiff == 1:
                # 跨天合并要求标题相似或开播时间在 3 小时内
                time_close = bool(ev_ts and cand.live_start_ts and abs(int(ev_ts) - int(cand.live_start_ts)) <= 3 * 3600)
                if sim < 0.40 and not time_close:
                    continue
            else:
                # 同日同成员：若标题完全不同且均有非空标题（且存在不同开播时段嫌疑），检查相似度
                if ev["title_norm"] and norm_t and sim < 0.20 and not dur_close and not (
                    ev_ts and cand.live_start_ts and abs(int(ev_ts) - int(cand.live_start_ts)) <= 2 * 3600
                ):
                    continue

            score = sim * 2.0 + (1.0 if same_up else 0.0) + (0.5 if ddiff == 0 else 0.0) + (0.5 if dur_close else 0.0)
            if score > best_score:
                best_score = score
                best_key = str(ev["event_key"])

        if best_key:
            return best_key

        # 3. 创建新 event_key
        seq = 1
        while True:
            key = f"{cand.up_name}|{cand.live_date}|{seq:02d}"
            exists = conn.execute(
                "SELECT 1 FROM ms_events WHERE event_key = ?", (key,)
            ).fetchone()
            if not exists:
                return key
            seq += 1


def _upsert_candidate_into_pool(
    cache_db: CorpusDB,
    cand: SourceCandidate,
    group_up_name: str,
    now_iso: str,
) -> str:
    """将标准化候选写入隔离缓存库 ms_events / ms_candidates."""
    ev_key = _find_or_create_event_key(cache_db, cand, group_up_name)
    norm_t = normalize_live_title(cand.title)
    with cache_db.session() as conn:
        ev = conn.execute(
            "SELECT * FROM ms_events WHERE event_key = ?", (ev_key,)
        ).fetchone()
        oss_exp = str(cand.meta.get("expires_at") or "") if cand.source_type == "oss" else ""
        oss_bc = str(cand.meta.get("broadcaster") or "") if cand.source_type == "oss" else ""
        oss_ld = str(cand.meta.get("live_date") or "") if cand.source_type == "oss" else ""
        oss_held = 1 if (cand.source_type == "oss" and cand.meta.get("held")) else 0

        if ev is None:
            conn.execute(
                """
                INSERT INTO ms_events (
                    event_key, up_name, live_date, live_start_ts,
                    title_norm, display_title, is_group, status,
                    ref_duration_sec, oss_expires_at, oss_broadcaster, oss_live_date, oss_held,
                    first_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'observing', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_key,
                    cand.up_name,
                    cand.live_date,
                    cand.live_start_ts,
                    norm_t,
                    cand.title,
                    1 if (cand.is_group_hint or cand.up_name == group_up_name) else 0,
                    int(cand.effective_duration_sec),
                    oss_exp,
                    oss_bc,
                    oss_ld,
                    oss_held,
                    now_iso,
                    now_iso,
                ),
            )
        else:
            new_up = str(ev["up_name"])
            # 若原事件是团播占位，现来了具体成员官方/OSS 候选，则归正为该成员同时保留 is_group=1
            if new_up == group_up_name and cand.up_name != group_up_name:
                new_up = cand.up_name
            new_is_group = 1 if (int(ev["is_group"] or 0) or cand.is_group_hint or cand.up_name == group_up_name) else 0
            new_start = ev["live_start_ts"] or cand.live_start_ts
            new_norm = str(ev["title_norm"] or "") or norm_t
            new_disp = str(ev["display_title"] or "") or cand.title
            new_ref = max(int(ev["ref_duration_sec"] or 0), int(cand.effective_duration_sec))
            new_exp = oss_exp or str(ev["oss_expires_at"] or "")
            new_bc = oss_bc or str(ev["oss_broadcaster"] or "")
            new_ld = oss_ld or str(ev["oss_live_date"] or "")
            new_held = oss_held if cand.source_type == "oss" else int(ev["oss_held"] or 0)
            conn.execute(
                """
                UPDATE ms_events
                   SET up_name = ?,
                       live_start_ts = ?,
                       title_norm = ?,
                       display_title = ?,
                       is_group = ?,
                       ref_duration_sec = ?,
                       oss_expires_at = ?,
                       oss_broadcaster = ?,
                       oss_live_date = ?,
                       oss_held = ?,
                       updated_at = ?
                 WHERE event_key = ?
                """,
                (
                    new_up,
                    new_start,
                    new_norm,
                    new_disp,
                    new_is_group,
                    new_ref,
                    new_exp,
                    new_bc,
                    new_ld,
                    new_held,
                    now_iso,
                    ev_key,
                ),
            )

        conn.execute(
            """
            INSERT INTO ms_candidates (
                event_key, source_type, source_key, source_label, source_priority,
                up_name, live_date, live_start_ts, title, title_norm,
                effective_duration_sec, raw_duration_sec, selected_pages_json, meta_json,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_key, source_type, source_key) DO UPDATE SET
                source_label = excluded.source_label,
                source_priority = excluded.source_priority,
                up_name = excluded.up_name,
                live_date = excluded.live_date,
                live_start_ts = COALESCE(excluded.live_start_ts, ms_candidates.live_start_ts),
                title = excluded.title,
                title_norm = excluded.title_norm,
                effective_duration_sec = excluded.effective_duration_sec,
                raw_duration_sec = excluded.raw_duration_sec,
                selected_pages_json = excluded.selected_pages_json,
                meta_json = excluded.meta_json,
                last_seen_at = excluded.last_seen_at
            """,
            (
                ev_key,
                cand.source_type,
                cand.source_key,
                cand.source_label,
                int(cand.source_priority),
                cand.up_name,
                cand.live_date,
                cand.live_start_ts,
                cand.title,
                norm_t,
                int(cand.effective_duration_sec),
                int(cand.raw_duration_sec),
                json.dumps(cand.selected_pages, ensure_ascii=False),
                json.dumps(cand.meta, ensure_ascii=False),
                now_iso,
                now_iso,
            ),
        )
    return ev_key


def _main_db_covers_event(
    main_db: CorpusDB,
    up_name: str,
    live_date: str,
    title_norm: str,
    ref_dur: int,
    ms_cfg: MultiSourceSyncConfig,
    candidate_bvids: Sequence[str],
) -> Optional[str]:
    """检查主库是否已完整收录该场直播（返回命中的主库 bvid 或 None）."""
    with main_db.session() as conn:
        # 1. 精确 bvid 命中（且所有已记录分 P 为终态）
        for bv in candidate_bvids:
            if not bv:
                continue
            rows = conn.execute(
                "SELECT subtitle_status, duration_sec FROM videos WHERE bvid = ?",
                (bv,),
            ).fetchall()
            if rows and all(str(r["subtitle_status"] or "") in ("ok", "asr_empty", "no_subtitle") for r in rows):
                tot = sum(int(r["duration_sec"] or 0) for r in rows)
                if is_duration_complete(tot, ref_dur, ratio=ms_cfg.completeness_ratio, diff_sec=ms_cfg.completeness_diff_sec):
                    return bv

        # 2. 按 (up_name, live_date ±1 天) 比对主库已有可见 ok 分 P
        try:
            d0 = datetime.strptime(live_date[:10], "%Y-%m-%d").date()
            d_min = (d0 - timedelta(days=1)).isoformat()
            d_max = (d0 + timedelta(days=1)).isoformat()
        except ValueError:
            return None

        rows = conn.execute(
            """
            SELECT bvid, title, pub_date,
                   SUM(duration_sec) AS tot_dur,
                   COUNT(*) AS cnt
              FROM videos
             WHERE up_name = ?
               AND subtitle_status = 'ok'
               AND is_visible = 1
               AND pub_date BETWEEN ? AND ?
             GROUP BY bvid
            """,
            (up_name, d_min, d_max),
        ).fetchall()
        for r in rows:
            r_tot = int(r["tot_dur"] or 0)
            r_norm = normalize_live_title(str(r["title"] or ""))
            r_ld, _ = extract_live_date_and_start(str(r["title"] or ""), str(r["pub_date"] or ""))
            if _date_diff_days(r_ld, live_date) > 1:
                continue
            sim = title_similarity(r_norm, title_norm)
            if (sim >= 0.45 or r_ld == live_date) and is_duration_complete(
                r_tot, ref_dur, ratio=ms_cfg.completeness_ratio, diff_sec=ms_cfg.completeness_diff_sec
            ):
                return str(r["bvid"])
    return None


def _build_oss_synthetic_bvid(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    up_name: str,
    live_date: str,
) -> str:
    """生成稳定且唯一的 OSS 合成 ID：OSS_<YYYYMMDD>_<MEMBER_CODE>_<SEQ>."""
    day_compact = live_date.replace("-", "")[:8]
    mcode = MEMBER_PREFIX_MAP.get(up_name, "grp").upper()
    prefix = f"OSS_{day_compact}_{mcode}_"
    seq = 1
    while True:
        cand = f"{prefix}{seq:02d}"
        in_main = main_db.get_video(cand, 1) is not None
        in_cache = cache_db.get_video(cand, 1) is not None
        if not in_main and not in_cache:
            return cand
        seq += 1


def _stage_bili_candidate_to_cache(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    bili: BilibiliClient,
    *,
    bvid: str,
    up_name: str,
    is_group: bool,
    selected_pages: Optional[Sequence[int]],
    source_type: str,
    source_label: str,
    run_id: str,
    emit: ProgressCallback,
) -> Tuple[int, int, int]:
    """将选中的 B 站候选（官方或民间）按分 P 登记到隔离缓存库."""
    vinfo = bili.get_video_info(bvid)
    allow_pages = set(int(p) for p in selected_pages) if selected_pages else None
    scene_hint = "group" if (is_group or up_name == "团播") else "unknown"
    extra_meta = {
        "aid": vinfo.aid,
        "desc_snippet": (vinfo.desc or "")[:500],
        "source_type": source_type,
        "source_label": source_label,
    }
    staged_pending = 0
    staged_short = 0
    skipped = 0

    for p in vinfo.pages:
        if allow_pages is not None and p.page not in allow_pages:
            continue
        main_ex = main_db.get_video(vinfo.bvid, p.page)
        if main_ex and str(main_ex.get("subtitle_status") or "") in ("ok", "asr_empty", "no_subtitle"):
            skipped += 1
            continue
        cache_ex = cache_db.get_video(vinfo.bvid, p.page)
        if cache_ex and str(cache_ex.get("subtitle_status") or "") in ("ok", "asr_empty", "pending", "no_subtitle"):
            skipped += 1
            continue

        part_dur = int(p.duration_sec or vinfo.duration_sec or 0)
        is_short = 0 < part_dur < MIN_ASR_DURATION_SEC
        status = "no_subtitle" if is_short else "pending"
        rec = VideoRecord(
            bvid=vinfo.bvid,
            page=p.page,
            cid=p.cid,
            up_uid=vinfo.up_uid,
            up_name=up_name,
            raw_up_name=vinfo.raw_up_name,
            title=vinfo.title,
            part_title=p.part_title,
            pub_date=vinfo.pub_date,
            pub_ts=vinfo.pub_ts,
            duration_sec=part_dur,
            subtitle_lan="",
            subtitle_status=status,
            line_count=0,
            scene_type=scene_hint,
            extra_meta=extra_meta,
        )
        cache_db.save_video_and_subtitles(rec, [], replace_existing=False)
        if is_short:
            staged_short += 1
        else:
            staged_pending += 1
            emit(
                f"  [多源入队·{source_label}] {up_name} {vinfo.bvid} P{p.page} "
                f"({vinfo.pub_date}, {part_dur}s) | {vinfo.title[:30]}"
            )
        cache_db.log_ingest(run_id, vinfo.bvid, p.page, status, f"multi-source staged ({source_type})")

    return staged_pending, staged_short, skipped


def _stage_oss_candidate_to_cache(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    *,
    event: Dict[str, Any],
    cand: Dict[str, Any],
    cfg: AppConfig,
    run_id: str,
    cloud_host: Optional[str],
    recorder_busy: bool,
    set_hold_fn: Callable[..., bool],
    clear_hold_fn: Callable[..., bool],
    extract_wav_fn: Callable[..., Path],
    audio_cache_dir: Path,
    emit: ProgressCallback,
) -> Dict[str, Any]:
    """执行 OSS 兜底入队：先挂 .hold -> 遵守录制优先 -> 内网流式抽音频缓存 -> 释放 .hold -> 写缓存库."""
    meta = json.loads(cand.get("meta_json") or "{}") if isinstance(cand.get("meta_json"), str) else (cand.get("meta_json") or {})
    broadcaster = str(meta.get("broadcaster") or event.get("oss_broadcaster") or "").strip()
    live_date = str(meta.get("live_date") or event.get("oss_live_date") or event.get("live_date") or "").strip()
    job_name = str(meta.get("job_name") or cand.get("source_key") or "").strip()
    raw_segments = list(meta.get("segments") or [])
    expected_cnt = int(meta.get("segment_count") or len(raw_segments))
    segments = [
        s
        for s in raw_segments
        if s.get("oss_key") and s.get("exists_in_oss") and s.get("size_matches", True)
    ]

    if not segments or (expected_cnt > 0 and len(segments) != expected_cnt):
        return {
            "status": "failed",
            "error": (
                f"OSS 场次 {job_name} 分段完整性校验未通过"
                f"（校验通过 {len(segments)}/{expected_cnt} 段，拒绝拉取半成品）"
            ),
        }

    # 1. 立即写入 .hold 防止 23:59 被云主机清理
    held_now = bool(event.get("oss_held"))
    if broadcaster and live_date and not held_now:
        try:
            set_hold_fn(broadcaster, live_date, cloud_host=cloud_host, reason=f"fallback:{job_name}")
            held_now = True
            emit(f"  [OSS .hold 已加锁] staging/live/{broadcaster}/{live_date}/.hold")
        except Exception as exc:
            emit(f"  [WARN] 写入 OSS .hold 失败（继续尝试拉取）: {exc}")

    if recorder_busy:
        emit(
            f"  [录制优先避让] 云主机当前正在直播录制，保留 OSS .hold 并将 {job_name} 延后至下次空闲抽取"
        )
        return {"status": "waiting_cloud_idle", "held": held_now, "bvid": ""}

    up_name = str(event.get("up_name") or cand.get("up_name") or "")
    synth_bvid = str(event.get("selected_bvid") or "").strip()
    if not synth_bvid.startswith("OSS_"):
        synth_bvid = _build_oss_synthetic_bvid(main_db, cache_db, up_name, live_date)

    # 2. 逐段内网流式抽音频至本机共享缓存目录
    extracted_paths: List[Tuple[int, Dict[str, Any], Path]] = []
    try:
        for idx, seg in enumerate(segments, start=1):
            wav_path = get_oss_cached_wav_path(synth_bvid, idx, cache_dir=audio_cache_dir)
            emit(
                f"  [OSS 内网抽音频] {up_name} {synth_bvid} P{idx}/{len(segments)} "
                f"<- {seg.get('filename')} ({int(float(seg.get('duration_sec') or 0))}s)"
            )
            extract_wav_fn(
                str(seg["oss_key"]),
                wav_path,
                cloud_host=cloud_host,
                check_live_priority=True,
            )
            extracted_paths.append((idx, seg, wav_path))
    except CloudRecorderBusyError as exc:
        emit(f"  [录制优先中断] {exc}，保留 .hold 延后至下次空闲")
        return {"status": "waiting_cloud_idle", "held": held_now, "bvid": synth_bvid}
    except Exception as exc:
        return {"status": "failed", "held": held_now, "bvid": synth_bvid, "error": str(exc)}

    # 3. 全部音频已安全落盘到本机：立即解除 OSS .hold！
    if broadcaster and live_date and held_now:
        try:
            clear_hold_fn(broadcaster, live_date, cloud_host=cloud_host)
            held_now = False
            emit(f"  [OSS .hold 已释放] 本地已缓存全部 {len(extracted_paths)} 段音频，交还云端清理")
        except Exception as exc:
            emit(f"  [WARN] 释放 OSS .hold 失败（不影响本地入库）: {exc}")

    # 4. 将 OSS 分段登记到隔离缓存库 videos（后续走标准 Qwen3-ASR + CAM++ 声纹 + 合入主库）
    member_cfg = cfg.members_by_name.get(up_name)
    up_uid = int(member_cfg.uid) if member_cfg else 0
    raw_up = member_cfg.official_name if member_cfg else broadcaster
    pub_ts = int(meta.get("platform_start") or event.get("live_start_ts") or 0)
    base_title = str(cand.get("title") or event.get("display_title") or f"{up_name} {live_date} 自录回放")
    scene_hint = "group" if (int(event.get("is_group") or 0) or up_name == cfg.multi_source.group_up_name) else "unknown"

    staged_pending = 0
    staged_short = 0
    for idx, seg, wav_path in extracted_paths:
        dur = int(round(float(seg.get("duration_sec") or 0)))
        is_short = 0 < dur < MIN_ASR_DURATION_SEC
        status = "no_subtitle" if is_short else "pending"
        fname = str(seg.get("filename") or f"P{idx}")
        part_title = Path(fname).stem
        extra_meta = {
            "source_type": "oss_live",
            "source_label": "云主机OSS自录",
            "job_name": job_name,
            "room_id": str(meta.get("room_id") or ""),
            "broadcaster": broadcaster,
            "live_date": live_date,
            "oss_key": str(seg.get("oss_key") or ""),
            "oss_result": str(meta.get("oss_result") or ""),
            "local_wav_path": str(wav_path),
            "opened_at_epoch": seg.get("opened_at_epoch"),
        }
        rec = VideoRecord(
            bvid=synth_bvid,
            page=idx,
            cid=None,
            up_uid=up_uid,
            up_name=up_name,
            raw_up_name=raw_up,
            title=base_title,
            part_title=part_title,
            pub_date=live_date,
            pub_ts=pub_ts,
            duration_sec=dur,
            subtitle_lan="",
            subtitle_status=status,
            line_count=0,
            scene_type=scene_hint,
            extra_meta=extra_meta,
        )
        cache_db.save_video_and_subtitles(rec, [], replace_existing=False)
        if is_short:
            staged_short += 1
        else:
            staged_pending += 1
            emit(f"  [OSS 兜底入队] {up_name} {synth_bvid} P{idx} ({live_date}, {dur}s) | {part_title[:30]}")
        cache_db.log_ingest(run_id, synth_bvid, idx, status, f"oss fallback staged ({job_name})")

    return {
        "status": "staged",
        "held": held_now,
        "bvid": synth_bvid,
        "staged_pending": staged_pending,
        "staged_short": staged_short,
    }


def _oss_session_to_title(sess: OssLiveSession) -> str:
    """从 OSS 首个分段文件名提取直播标题."""
    for seg in sess.segments:
        m = _RE_OSS_FILE_TITLE.match(seg.filename)
        if m:
            return m.group(1).strip()
    return f"{sess.broadcaster} {sess.live_date} 直播自录"


def stage_incremental_multi_source(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    config: AppConfig,
    *,
    targets: Optional[Sequence[str]] = None,
    limit: int = 10,
    enable_community: bool = True,
    enable_oss: bool = True,
    cloud_host: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    client: Optional[BilibiliClient] = None,
    probe_oss_fn: Optional[Callable[..., CloudProbeResult]] = None,
    set_hold_fn: Optional[Callable[..., bool]] = None,
    clear_hold_fn: Optional[Callable[..., bool]] = None,
    extract_wav_fn: Optional[Callable[..., Path]] = None,
    audio_cache_dir: Path = OSS_AUDIO_CACHE_DIR,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """多源增量发现 + 三方完整性交叉校验 + 冷静期拍板 + 缓存库入队（主库只读、零写入）."""
    from .incremental_staging import get_cache_queue_stats

    main_db.init_db()
    ensure_multi_source_schema(cache_db)

    run_id = uuid.uuid4().hex[:12]
    now_dt = now_utc or _utc_now()
    now_iso = _utc_iso(now_dt)
    ms_cfg = config.multi_source
    watermark = ms_cfg.watermark_date

    _probe_oss = probe_oss_fn or probe_cloud_oss_sessions
    _set_hold = set_hold_fn or set_oss_hold
    _clear_hold = clear_hold_fn or clear_oss_hold
    _extract_wav = extract_wav_fn or extract_oss_segment_to_local_wav

    def emit(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    target_members = (
        [config.resolve_member(t) for t in targets]
        if targets
        else list(config.members)
    )
    members = [m for m in target_members if m is not None]
    target_up_names = {m.up_name for m in members}
    eff_limit = None if (limit is not None and int(limit) == 0) else limit

    own_client = client is None
    bili = client or BilibiliClient(
        cookie=config.bilibili_cookie,
        delay=config.request_delay,
        jitter=config.request_jitter,
        max_retries=config.max_retries,
    )

    errors: List[str] = []
    source_counts = {"official": 0, "community": 0, "oss": 0}
    parts_staged_pending = 0
    parts_staged_short = 0
    parts_skipped_main = 0
    parts_failed = 0
    recorder_busy = False
    cloud_pending_up_dates: set[Tuple[str, str]] = set()

    try:
        # ── 1. 探测官方 4 位成员最新直播回放 ──
        for member in members:
            up_name = member.up_name
            try:
                if member.replay_series_id is not None:
                    briefs = bili.list_series_videos(
                        mid=member.uid, series_id=member.replay_series_id, limit=eff_limit
                    )
                elif member.replay_season_id is not None:
                    briefs = bili.list_season_videos(
                        mid=member.uid, season_id=member.replay_season_id, limit=eff_limit, sort_reverse=True
                    )
                else:
                    briefs = bili.list_up_videos(mid=member.uid, limit=eff_limit, keyword="回放")
            except Exception as exc:
                parts_failed += 1
                msg = f"[官方·{up_name}] 拉取回放清单失败: {exc}"
                errors.append(msg)
                emit(msg)
                continue

            emit(f"[官方·{up_name}] 扫描最新 {len(briefs)} 场回放...")
            for brief in briefs:
                bvid = (brief.bvid or "").strip()
                if not bvid:
                    continue
                exp_dur = int(brief.duration_sec or 0) or None

                # 秒级跳过：主库该官方 BV 已完整入库且远端总时长未增长，且缓存库无残留
                if main_db.is_bvid_completed(
                    bvid, allow_no_subtitle=True, expected_total_duration=exp_dur
                ) and cache_db.get_video(bvid, 1) is None:
                    # 仍需核对是否需要关闭缓存池里同场观察事件
                    live_date, start_ts = extract_live_date_and_start(brief.title, brief.pub_date)
                    if not watermark or live_date >= watermark:
                        cand = SourceCandidate(
                            source_type="official",
                            source_key=bvid,
                            source_label="官方回放",
                            source_priority=SOURCE_PRIORITY_OFFICIAL,
                            up_name=up_name,
                            live_date=live_date,
                            live_start_ts=start_ts,
                            title=brief.title,
                            effective_duration_sec=int(brief.duration_sec or 0),
                            raw_duration_sec=int(brief.duration_sec or 0),
                            is_group_hint=bool(_RE_GROUP_TAG.search(brief.title or "")),
                            meta={"bvid": bvid, "pub_date": brief.pub_date, "already_in_main": True},
                        )
                        _upsert_candidate_into_pool(cache_db, cand, ms_cfg.group_up_name, now_iso)
                    parts_skipped_main += 1
                    continue

                # 若主库已有该官方 BV 但远端总时长增长（官方追加分 P），立刻补齐新增分 P
                if exp_dur is not None and main_db.is_bvid_completed(bvid, allow_no_subtitle=True):
                    emit(f"  [官方·{up_name}] 检测到同 BV 追加分 P，直接登记增量: {bvid}")
                    try:
                        sp, ss, _ = _stage_bili_candidate_to_cache(
                            main_db, cache_db, bili,
                            bvid=bvid, up_name=up_name,
                            is_group=bool(_RE_GROUP_TAG.search(brief.title or "")),
                            selected_pages=None,
                            source_type="official", source_label="官方回放",
                            run_id=run_id, emit=emit,
                        )
                        parts_staged_pending += sp
                        parts_staged_short += ss
                    except Exception as exc:
                        parts_failed += 1
                        errors.append(f"[官方·{up_name}] {bvid} 追加分 P 失败: {exc}")
                    continue

                live_date, start_ts = extract_live_date_and_start(brief.title, brief.pub_date)
                cand = SourceCandidate(
                    source_type="official",
                    source_key=bvid,
                    source_label="官方回放",
                    source_priority=SOURCE_PRIORITY_OFFICIAL,
                    up_name=up_name,
                    live_date=live_date,
                    live_start_ts=start_ts,
                    title=brief.title,
                    effective_duration_sec=int(brief.duration_sec or 0),
                    raw_duration_sec=int(brief.duration_sec or 0),
                    is_group_hint=bool(_RE_GROUP_TAG.search(brief.title or "")),
                    meta={"bvid": bvid, "pub_date": brief.pub_date},
                )
                _upsert_candidate_into_pool(cache_db, cand, ms_cfg.group_up_name, now_iso)
                source_counts["official"] += 1

        # ── 2. 探测云主机自录与 OSS 暂存清单 ──
        if enable_oss:
            probe = _probe_oss(cloud_host=cloud_host, since_date=watermark)
            if not probe.ok:
                emit(f"[WARN][OSS] 探测失败（不影响 B 站源正常流转）: {probe.error}")
            else:
                recorder_busy = probe.recorder_busy
                today_bjt = now_dt.astimezone(BEIJING_TZ).strftime("%Y-%m-%d")
                for broom in probe.busy_rooms:
                    b_up = config.resolve_up_name(raw_name=broom)
                    if b_up and b_up != "unknown":
                        cloud_pending_up_dates.add((b_up, today_bjt))
                for ipj in probe.in_progress_jobs:
                    j_up = config.resolve_up_name(raw_name=str(ipj.get("broadcaster") or ""))
                    j_day = str(ipj.get("live_date") or today_bjt)
                    if j_up and j_up != "unknown":
                        cloud_pending_up_dates.add((j_up, j_day))
                busy_note = f"（当前在录: {','.join(probe.busy_rooms)}）" if recorder_busy else "（空闲）"
                ipj_note = f"，上传中任务={len(probe.in_progress_jobs)}" if probe.in_progress_jobs else ""
                emit(f"[云主机OSS] 探测到 {len(probe.sessions)} 场已完结自录 {busy_note}{ipj_note}")
                for sess in probe.sessions:
                    up_name = config.resolve_up_name(raw_name=sess.broadcaster)
                    if targets and up_name not in target_up_names:
                        continue
                    if watermark and sess.live_date and sess.live_date < watermark:
                        continue
                    title = _oss_session_to_title(sess)
                    cand = SourceCandidate(
                        source_type="oss",
                        source_key=sess.job_name,
                        source_label="云主机OSS自录",
                        source_priority=SOURCE_PRIORITY_OSS,
                        up_name=up_name,
                        live_date=sess.live_date,
                        live_start_ts=sess.platform_start or None,
                        title=title,
                        effective_duration_sec=int(round(sess.recorded_duration_sec)),
                        raw_duration_sec=int(round(sess.recorded_duration_sec)),
                        is_group_hint=bool(_RE_GROUP_TAG.search(title)),
                        meta={
                            "job_name": sess.job_name,
                            "room_id": sess.room_id,
                            "broadcaster": sess.broadcaster,
                            "live_date": sess.live_date,
                            "platform_start": sess.platform_start,
                            "oss_result": sess.result,
                            "finalized_at": sess.finalized_at,
                            "baidu_completed_at": sess.baidu_completed_at,
                            "expires_at": sess.expires_at,
                            "held": sess.held,
                            "oss_prefix": sess.oss_prefix,
                            "segment_count": sess.segment_count or len(sess.segments),
                            "all_segments_verified": sess.all_segments_verified,
                            "segments": [
                                {
                                    "index": sg.index,
                                    "filename": sg.filename,
                                    "oss_key": sg.oss_key,
                                    "duration_sec": sg.duration_sec,
                                    "bytes_size": sg.bytes_size,
                                    "opened_at_epoch": sg.opened_at_epoch,
                                    "closed_at_epoch": sg.closed_at_epoch,
                                    "exists_in_oss": sg.exists_in_oss,
                                    "oss_size": sg.oss_size,
                                    "size_matches": sg.size_matches,
                                }
                                for sg in sess.segments
                            ],
                        },
                    )
                    _upsert_candidate_into_pool(cache_db, cand, ms_cfg.group_up_name, now_iso)
                    source_counts["oss"] += 1

        # ── 3. 探测民间 UP 主最新录播（小海獭kiku / 愉光Omega / 丸子弹幕版录播机等） ──
        if enable_community and config.community_sources:
            for csrc in config.community_sources:
                if not csrc.enabled:
                    continue
                try:
                    c_lim = csrc.limit if eff_limit is None else max(int(eff_limit), int(csrc.limit))
                    if csrc.kind == "season" and csrc.season_id is not None:
                        cbriefs = bili.list_season_videos(
                            mid=csrc.uid,
                            season_id=csrc.season_id,
                            limit=c_lim,
                            sort_reverse=csrc.sort_reverse,
                        )
                    elif csrc.kind == "series" and csrc.series_id is not None:
                        cbriefs = bili.list_series_videos(
                            mid=csrc.uid, series_id=csrc.series_id, limit=c_lim
                        )
                    else:
                        cbriefs = bili.list_up_videos(mid=csrc.uid, limit=c_lim)
                except Exception as exc:
                    msg = f"[民间·{csrc.label}] 拉取列表失败（降级跳过）: {exc}"
                    emit(f"[WARN] {msg}")
                    continue

                emit(f"[民间·{csrc.label}] 扫描最新 {len(cbriefs)} 条投稿...")
                for brief in cbriefs:
                    bvid = (brief.bvid or "").strip()
                    if not bvid:
                        continue
                    # 单个投稿标题若明确标为弹幕版（且非无弹幕），自动降级为 community_danmu
                    title_is_danmu = bool(_RE_DANMU_PAGE.search(brief.title or "")) and not bool(
                        _RE_CLEAN_PAGE.search(brief.title or "")
                    )
                    if csrc.prefer_clean and not title_is_danmu:
                        stype = "community_clean"
                        eff_priority = int(csrc.priority)
                    else:
                        stype = "community_danmu"
                        eff_priority = max(int(csrc.priority), SOURCE_PRIORITY_COMMUNITY_DANMU)
                    up_name, is_grp = parse_member_from_community_title(brief.title, config)
                    if not up_name:
                        continue
                    if targets and up_name not in target_up_names and up_name != ms_cfg.group_up_name:
                        continue

                    live_date, start_ts = extract_live_date_and_start(brief.title, brief.pub_date)
                    if watermark and live_date < watermark:
                        continue

                    # 若缓存池尚未记录该民间 BV 的分 P 净时长，或远端总时长变化，则查一次详情计算净时长
                    raw_dur = int(brief.duration_sec or 0)
                    eff_dur = raw_dur
                    sel_pages: List[int] = []
                    with cache_db.session() as conn:
                        prev_c = conn.execute(
                            """
                            SELECT raw_duration_sec, effective_duration_sec, selected_pages_json, live_start_ts
                              FROM ms_candidates
                             WHERE source_type = ? AND source_key = ?
                             LIMIT 1
                            """,
                            (stype, bvid),
                        ).fetchone()
                    if prev_c and int(prev_c["raw_duration_sec"] or 0) == raw_dur and raw_dur > 0:
                        eff_dur = int(prev_c["effective_duration_sec"] or raw_dur)
                        sel_pages = json.loads(prev_c["selected_pages_json"] or "[]")
                        if not start_ts and prev_c["live_start_ts"]:
                            start_ts = int(prev_c["live_start_ts"])
                    else:
                        try:
                            vinfo = bili.get_video_info(bvid)
                            sel_pages, eff_dur = deduplicate_community_pages(
                                vinfo.pages, prefer_clean=True
                            )
                            if not start_ts:
                                live_date, start_ts = extract_live_date_and_start(
                                    vinfo.title,
                                    vinfo.pub_date,
                                    [p.part_title for p in vinfo.pages],
                                )
                        except Exception as exc:
                            emit(f"  [WARN][民间·{csrc.label}] 获取 {bvid} 分 P 详情失败，回退总时长: {exc}")

                    cand = SourceCandidate(
                        source_type=stype,
                        source_key=bvid,
                        source_label=csrc.label,
                        source_priority=eff_priority,
                        up_name=up_name,
                        live_date=live_date,
                        live_start_ts=start_ts,
                        title=brief.title,
                        effective_duration_sec=eff_dur,
                        raw_duration_sec=raw_dur,
                        is_group_hint=is_grp,
                        selected_pages=sel_pages,
                        meta={"bvid": bvid, "pub_date": brief.pub_date, "uid": csrc.uid},
                    )
                    _upsert_candidate_into_pool(cache_db, cand, ms_cfg.group_up_name, now_iso)
                    source_counts["community"] += 1

        # ── 4. 逐事件执行三方交叉校验与拍板裁决 ──
        with cache_db.session() as conn:
            active_events = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM ms_events
                     WHERE status IN ('observing', 'waiting_cloud_idle')
                     ORDER BY live_date ASC, event_key ASC
                    """
                ).fetchall()
            ]

        events_observing = 0
        events_waiting_cloud = 0
        events_staged = 0
        events_already_covered = 0

        for ev in active_events:
            ev_key = str(ev["event_key"])
            with cache_db.session() as conn:
                cands = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM ms_candidates WHERE event_key = ? ORDER BY source_priority ASC",
                        (ev_key,),
                    ).fetchall()
                ]
            if not cands:
                continue

            ref_dur = max(int(c.get("effective_duration_sec") or 0) for c in cands)
            cand_bvids = [
                str(c["source_key"])
                for c in cands
                if c.get("source_type") in ("official", "community_clean", "community_danmu")
            ]
            if ev.get("selected_bvid"):
                cand_bvids.append(str(ev["selected_bvid"]))

            # 检查主库是否已经完整收录该场
            covered_bvid = _main_db_covers_event(
                main_db,
                str(ev["up_name"]),
                str(ev["live_date"]),
                str(ev["title_norm"] or ""),
                ref_dur,
                ms_cfg,
                cand_bvids,
            )
            if covered_bvid:
                held_flag = int(ev.get("oss_held") or 0)
                if held_flag and ev.get("oss_broadcaster") and ev.get("oss_live_date"):
                    try:
                        _clear_hold(str(ev["oss_broadcaster"]), str(ev["oss_live_date"]), cloud_host=cloud_host)
                        held_flag = 0
                    except Exception:
                        pass
                with cache_db.session() as conn:
                    conn.execute(
                        """
                        UPDATE ms_events
                           SET status = 'committed',
                               selected_bvid = COALESCE(NULLIF(selected_bvid, ''), ?),
                               decision_reason = ?,
                               ref_duration_sec = ?,
                               oss_held = ?,
                               updated_at = ?
                         WHERE event_key = ?
                        """,
                        (
                            covered_bvid,
                            f"主库已完整收录 ({covered_bvid})",
                            ref_dur,
                            held_flag,
                            now_iso,
                            ev_key,
                        ),
                    )
                events_already_covered += 1
                continue

            decision = evaluate_event_decision(
                ev,
                cands,
                now_utc=now_dt,
                ms_cfg=ms_cfg,
                cloud_pending_up_dates=cloud_pending_up_dates,
            )
            action = decision["action"]
            winner = decision["winner"]
            reason = decision["reason"]

            if action == "observe":
                events_observing += 1
                with cache_db.session() as conn:
                    conn.execute(
                        """
                        UPDATE ms_events
                           SET status = 'observing',
                               ref_duration_sec = ?,
                               decision_reason = ?,
                               updated_at = ?
                         WHERE event_key = ?
                        """,
                        (int(decision["ref_duration_sec"]), reason, now_iso, ev_key),
                    )
                emit(
                    f"  [冷静期观察] {ev['up_name']} {ev['live_date']} | {str(ev['display_title'])[:26]} -> {reason}"
                )
                continue

            if action == "skip":
                with cache_db.session() as conn:
                    conn.execute(
                        """
                        UPDATE ms_events
                           SET status = 'skipped',
                               decision_reason = ?,
                               updated_at = ?
                         WHERE event_key = ?
                        """,
                        (reason, now_iso, ev_key),
                    )
                continue

            if action == "stage_bili" and winner is not None:
                sel_pages = json.loads(winner.get("selected_pages_json") or "[]") or None
                try:
                    sp, ss, _ = _stage_bili_candidate_to_cache(
                        main_db,
                        cache_db,
                        bili,
                        bvid=str(winner["source_key"]),
                        up_name=str(ev["up_name"]),
                        is_group=bool(ev.get("is_group")),
                        selected_pages=sel_pages,
                        source_type=str(winner["source_type"]),
                        source_label=str(winner["source_label"]),
                        run_id=run_id,
                        emit=emit,
                    )
                    parts_staged_pending += sp
                    parts_staged_short += ss
                    events_staged += 1

                    # 若此前对 OSS 挂过 .hold，既然已选用 B 站源则立刻释放
                    held_flag = int(ev.get("oss_held") or 0)
                    if held_flag and ev.get("oss_broadcaster") and ev.get("oss_live_date"):
                        try:
                            _clear_hold(str(ev["oss_broadcaster"]), str(ev["oss_live_date"]), cloud_host=cloud_host)
                            held_flag = 0
                        except Exception:
                            pass

                    with cache_db.session() as conn:
                        conn.execute(
                            """
                            UPDATE ms_events
                               SET status = 'staged',
                                   selected_source_type = ?,
                                   selected_source_key = ?,
                                   selected_bvid = ?,
                                   decision_reason = ?,
                                   ref_duration_sec = ?,
                                   oss_held = ?,
                                   updated_at = ?
                             WHERE event_key = ?
                            """,
                            (
                                str(winner["source_type"]),
                                str(winner["source_key"]),
                                str(winner["source_key"]),
                                reason,
                                int(decision["ref_duration_sec"]),
                                held_flag,
                                now_iso,
                                ev_key,
                            ),
                        )
                except Exception as exc:
                    parts_failed += 1
                    msg = f"[多源入队失败] {ev_key} ({winner['source_key']}): {exc}"
                    errors.append(msg)
                    emit(msg)
                continue

            if action == "stage_oss" and winner is not None:
                oss_res = _stage_oss_candidate_to_cache(
                    main_db,
                    cache_db,
                    event=ev,
                    cand=winner,
                    cfg=config,
                    run_id=run_id,
                    cloud_host=cloud_host,
                    recorder_busy=recorder_busy,
                    set_hold_fn=_set_hold,
                    clear_hold_fn=_clear_hold,
                    extract_wav_fn=_extract_wav,
                    audio_cache_dir=audio_cache_dir,
                    emit=emit,
                )
                ost = oss_res.get("status")
                if ost == "staged":
                    parts_staged_pending += int(oss_res.get("staged_pending") or 0)
                    parts_staged_short += int(oss_res.get("staged_short") or 0)
                    events_staged += 1
                    with cache_db.session() as conn:
                        conn.execute(
                            """
                            UPDATE ms_events
                               SET status = 'staged',
                                   selected_source_type = 'oss',
                                   selected_source_key = ?,
                                   selected_bvid = ?,
                                   decision_reason = ?,
                                   ref_duration_sec = ?,
                                   oss_held = ?,
                                   updated_at = ?
                             WHERE event_key = ?
                            """,
                            (
                                str(winner["source_key"]),
                                str(oss_res.get("bvid") or ""),
                                reason,
                                int(decision["ref_duration_sec"]),
                                1 if oss_res.get("held") else 0,
                                now_iso,
                                ev_key,
                            ),
                        )
                elif ost == "waiting_cloud_idle":
                    events_waiting_cloud += 1
                    with cache_db.session() as conn:
                        conn.execute(
                            """
                            UPDATE ms_events
                               SET status = 'waiting_cloud_idle',
                                   selected_source_type = 'oss',
                                   selected_source_key = ?,
                                   selected_bvid = ?,
                                   decision_reason = '已挂 OSS .hold，云主机录制中延后抽取',
                                   ref_duration_sec = ?,
                                   oss_held = ?,
                                   updated_at = ?
                             WHERE event_key = ?
                            """,
                            (
                                str(winner["source_key"]),
                                str(oss_res.get("bvid") or ""),
                                int(decision["ref_duration_sec"]),
                                1 if oss_res.get("held") else 0,
                                now_iso,
                                ev_key,
                            ),
                        )
                else:
                    parts_failed += 1
                    msg = f"[OSS 兜底失败] {ev_key}: {oss_res.get('error') or '未知错误'}"
                    errors.append(msg)
                    emit(msg)
                    with cache_db.session() as conn:
                        conn.execute(
                            """
                            UPDATE ms_events
                               SET decision_reason = ?,
                                   oss_held = ?,
                                   updated_at = ?
                             WHERE event_key = ?
                            """,
                            (msg[:240], 1 if oss_res.get("held") else int(ev.get("oss_held") or 0), now_iso, ev_key),
                        )
    finally:
        if own_client:
            bili.close()

    queue_stats = get_cache_queue_stats(cache_db)
    return {
        "status": "ok" if parts_failed == 0 else "partial_failed",
        "mode": "multi_source",
        "run_id": run_id,
        "watermark_date": watermark,
        "sources_detected": source_counts,
        "recorder_busy": recorder_busy,
        "events_staged": events_staged,
        "events_observing": events_observing,
        "events_waiting_cloud_idle": events_waiting_cloud,
        "events_already_covered": events_already_covered,
        "parts_staged_pending": parts_staged_pending,
        "parts_staged_short": parts_staged_short,
        "parts_skipped_main": parts_skipped_main,
        "parts_failed": parts_failed,
        "errors": errors,
        "queue": queue_stats,
    }


def mark_committed_events_in_cache(
    cache_db: CorpusDB,
    committed_bvids: Sequence[str],
) -> int:
    """在缓存库分 P 原子合入主库后，将对应已清空的 ms_events 标记为 committed."""
    bvids = sorted({str(b) for b in committed_bvids if b})
    if not bvids:
        return 0
    ensure_multi_source_schema(cache_db)
    now_iso = _utc_iso()
    updated = 0
    with cache_db.session() as conn:
        for bv in bvids:
            still_left = conn.execute(
                "SELECT 1 FROM videos WHERE bvid = ? LIMIT 1", (bv,)
            ).fetchone()
            if still_left:
                continue
            cur = conn.execute(
                """
                UPDATE ms_events
                   SET status = 'committed',
                       updated_at = ?
                 WHERE selected_bvid = ?
                   AND status = 'staged'
                """,
                (now_iso, bv),
            )
            updated += int(cur.rowcount or 0)
        # 清理 30 天前已结案的旧观察记录，避免缓存库无限增长
        cutoff = _utc_iso(_utc_now() - timedelta(days=30))
        old_keys = [
            str(r["event_key"])
            for r in conn.execute(
                "SELECT event_key FROM ms_events WHERE status IN ('committed', 'skipped') AND updated_at < ?",
                (cutoff,),
            ).fetchall()
        ]
        for k in old_keys:
            conn.execute("DELETE FROM ms_candidates WHERE event_key = ?", (k,))
            conn.execute("DELETE FROM ms_events WHERE event_key = ?", (k,))
    return updated


def list_multi_source_events(
    cache_db: CorpusDB,
    *,
    include_committed: bool = False,
    limit: int = 50,
) -> Dict[str, Any]:
    """查看隔离缓存库中的多源观察池、候选清单与裁决原因."""
    ensure_multi_source_schema(cache_db)
    with cache_db.session() as conn:
        if include_committed:
            rows = conn.execute(
                "SELECT * FROM ms_events ORDER BY live_date DESC, updated_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM ms_events
                 WHERE status IN ('observing', 'waiting_cloud_idle', 'staged')
                 ORDER BY live_date DESC, updated_at DESC
                 LIMIT ?
                """,
                (int(limit),),
            ).fetchall()

        items = []
        for r in rows:
            ev = dict(r)
            cands = [
                dict(c)
                for c in conn.execute(
                    """
                    SELECT source_type, source_key, source_label, source_priority,
                           effective_duration_sec, raw_duration_sec, title, last_seen_at
                      FROM ms_candidates
                     WHERE event_key = ?
                     ORDER BY source_priority ASC
                    """,
                    (ev["event_key"],),
                ).fetchall()
            ]
            ev["candidates"] = cands
            items.append(ev)

        counts_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM ms_events GROUP BY status"
        ).fetchall()
        counts = {str(r["status"]): int(r["cnt"] or 0) for r in counts_rows}

        if include_committed:
            hold_rows = conn.execute(
                "SELECT * FROM ms_overlap_holds ORDER BY updated_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            hold_rows = conn.execute(
                """
                SELECT * FROM ms_overlap_holds
                 WHERE status = 'pending'
                 ORDER BY updated_at DESC
                 LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        overlap_holds = []
        for hr in hold_rows:
            hd = dict(hr)
            hd["matched_pages"] = json.loads(hd.pop("matched_pages_json", "[]") or "[]")
            hd["sample_pairs"] = json.loads(hd.pop("sample_pairs_json", "[]") or "[]")
            hd["trim_plan"] = json.loads(hd.pop("trim_plan_json", "{}") or "{}")
            overlap_holds.append(hd)

    return {
        "cache_db_path": str(cache_db.db_path),
        "counts": counts,
        "events": items,
        "overlap_holds_pending": sum(1 for h in overlap_holds if h.get("status") == "pending"),
        "overlap_holds": overlap_holds,
    }
