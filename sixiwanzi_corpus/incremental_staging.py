"""隔离缓存库增量引擎：所有增量中间态均在缓存库流转，仅彻底完工的分 P 原子合入主库.

核心保证：
  1. 增量发现（stage）对比「主库已完成记录 + 缓存库已有任务」，只把新分 P / 同 BV 追加分 P
     登记到独立缓存库（默认 data/incremental_cache.db），主库全程零写入；
  2. Qwen3-ASR-1.7B 转录、5-Prototype 声纹打分、v1.3 词表纠错全部在缓存库上执行；
  3. 仅满足严格准入门禁的分 P（ok + asr-qwen3-1.7b + line_count>0 + voiceprint_status='done'
     + song_filter_status='done'，以及终态无语音元数据 asr_empty / <15s 碎片 / 歌词洗空分 P）
     才会单事务原子合入主库，且绝不覆盖主库已有 ok 分 P；
  4. 临时暂停、断电或单场失败时，未完成内容安全保留在缓存库，下次同步自动合并续跑。
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .bilibili_client import BilibiliClient
from .config import AppConfig, PROJECT_ROOT, load_config
from .db import CorpusDB, VideoRecord
from .manual_backfill import check_staged_duplicate_against_main
from .multi_source import (
    ensure_multi_source_schema,
    list_multi_source_events,
    mark_committed_events_in_cache,
    stage_incremental_multi_source,
)
from .oss_bridge import cleanup_oss_cached_wav, is_oss_bvid
from .search import format_sec_hms
from .sessions import assign_part_to_session, assign_sessions_for_parts
from .sync_delta import VIDEO_COLS
from .tokenizer import tokenize_for_fts

ProgressCallback = Callable[[str], None]

DEFAULT_CACHE_DB_PATH = PROJECT_ROOT / "data" / "incremental_cache.db"
QWEN3_LAN_TAG = "asr-qwen3-1.7b"
MIN_ASR_DURATION_SEC = 15


def get_cache_queue_stats(cache_db: CorpusDB) -> Dict[str, Any]:
    """统计缓存库当前各类待处理与待合入分 P 数量."""
    cache_db.init_db()
    with cache_db.session() as conn:
        pending_asr_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_sec), 0) AS total_sec
              FROM videos
             WHERE subtitle_status IN ('pending', 'no_subtitle')
               AND (duration_sec = 0 OR duration_sec >= ?)
            """,
            (MIN_ASR_DURATION_SEC,),
        ).fetchone()
        pending_sv_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_sec), 0) AS total_sec
              FROM videos
             WHERE subtitle_status = 'ok'
               AND line_count > 0
               AND (voiceprint_status IS NULL OR voiceprint_status = '' OR voiceprint_status = 'none')
            """
        ).fetchone()
        pending_song_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_sec), 0) AS total_sec
              FROM videos
             WHERE subtitle_status = 'ok'
               AND line_count > 0
               AND (song_filter_status IS NULL OR song_filter_status = '' OR song_filter_status = 'none')
            """
        ).fetchone()
        ready_ok_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(line_count), 0) AS lines
              FROM videos
             WHERE subtitle_status = 'ok'
               AND subtitle_lan = ?
               AND line_count > 0
               AND voiceprint_status = 'done'
               AND song_filter_status = 'done'
            """,
            (QWEN3_LAN_TAG,),
        ).fetchone()
        ready_term_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
              FROM videos
             WHERE subtitle_status = 'asr_empty'
                OR (subtitle_status = 'no_subtitle' AND duration_sec > 0 AND duration_sec < ?)
                OR (subtitle_status = 'ok' AND line_count = 0 AND song_filter_status = 'done')
            """,
            (MIN_ASR_DURATION_SEC,),
        ).fetchone()
        overlap_hold_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
              FROM videos
             WHERE subtitle_status IN ('duplicate_hold', 'partial_overlap_hold')
            """
        ).fetchone()
        total_parts = int(conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] or 0)

    pending_asr = int(pending_asr_row["cnt"] or 0)
    pending_asr_sec = int(pending_asr_row["total_sec"] or 0)
    pending_sv = int(pending_sv_row["cnt"] or 0)
    pending_sv_sec = int(pending_sv_row["total_sec"] or 0)
    pending_song = int(pending_song_row["cnt"] or 0)
    pending_song_sec = int(pending_song_row["total_sec"] or 0)
    ready_ok = int(ready_ok_row["cnt"] or 0)
    ready_ok_lines = int(ready_ok_row["lines"] or 0)
    ready_term = int(ready_term_row["cnt"] or 0)
    overlap_hold = int(overlap_hold_row["cnt"] or 0)

    return {
        "cache_db_path": str(cache_db.db_path),
        "cache_total_parts": total_parts,
        "pending_asr_parts": pending_asr,
        "pending_asr_hours": round(pending_asr_sec / 3600.0, 2),
        "pending_sv_parts": pending_sv,
        "pending_sv_hours": round(pending_sv_sec / 3600.0, 2),
        "pending_song_parts": pending_song,
        "pending_song_hours": round(pending_song_sec / 3600.0, 2),
        "ready_to_commit_ok_parts": ready_ok,
        "ready_to_commit_ok_lines": ready_ok_lines,
        "ready_to_commit_terminal_parts": ready_term,
        "overlap_hold_parts": overlap_hold,
        "has_gpu_work": (pending_asr > 0) or (pending_sv > 0) or (pending_song > 0),
        "has_commit_work": (ready_ok > 0) or (ready_term > 0),
    }


def _cache_has_bvid(cache_db: CorpusDB, bvid: str) -> bool:
    with cache_db.session() as conn:
        row = conn.execute(
            "SELECT 1 FROM videos WHERE bvid = ? LIMIT 1",
            (bvid,),
        ).fetchone()
        return row is not None


def stage_incremental_from_ups(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    config: AppConfig,
    *,
    targets: Optional[Sequence[str]] = None,
    limit: int = 10,
    cooldown_every: int = 30,
    cooldown_sec: float = 8.0,
    client: Optional[BilibiliClient] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """对比主库与缓存库，仅将新分 P / 同 BV 追加新分 P 登记到缓存库（主库只读、零写入）."""
    main_db.init_db()
    cache_db.init_db()
    run_id = uuid.uuid4().hex[:12]

    def emit(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    target_members = (
        [config.resolve_member(t) for t in targets]
        if targets
        else list(config.members)
    )
    members = [m for m in target_members if m is not None]
    eff_limit = None if (limit is not None and int(limit) == 0) else limit

    own_client = client is None
    bili = client or BilibiliClient(
        cookie=config.bilibili_cookie,
        delay=config.request_delay,
        jitter=config.request_jitter,
        max_retries=config.max_retries,
    )

    videos_seen = 0
    parts_staged_pending = 0
    parts_staged_short = 0
    parts_skipped_main = 0
    parts_skipped_cache = 0
    parts_failed = 0
    errors: List[str] = []
    fetched_network_videos = 0

    try:
        for member in members:
            up_name = member.up_name
            mid = member.uid
            series_id = member.replay_series_id
            season_id = member.replay_season_id
            try:
                if series_id is not None:
                    briefs = bili.list_series_videos(
                        mid=mid, series_id=series_id, limit=eff_limit
                    )
                elif season_id is not None:
                    briefs = bili.list_season_videos(
                        mid=mid, season_id=season_id, limit=eff_limit
                    )
                else:
                    briefs = bili.list_up_videos(
                        mid=mid, limit=eff_limit, keyword="回放"
                    )
            except Exception as exc:
                parts_failed += 1
                msg = f"[{up_name}] 拉取回放清单失败: {exc}"
                errors.append(msg)
                emit(msg)
                continue

            emit(f"[{up_name}] 扫描最新 {len(briefs)} 场回放（对比主库与缓存库）...")
            for brief in briefs:
                bvid = (brief.bvid or "").strip()
                if not bvid:
                    continue
                videos_seen += 1
                exp_dur = int(brief.duration_sec or 0) or None

                # 秒级跳过：主库该 BV 已完整入库且远端总时长未增长，且缓存库无该 BV 残留
                if main_db.is_bvid_completed(
                    bvid,
                    allow_no_subtitle=True,
                    expected_total_duration=exp_dur,
                ) and not _cache_has_bvid(cache_db, bvid):
                    parts_skipped_main += 1
                    continue

                if exp_dur is not None and main_db.is_bvid_completed(bvid, allow_no_subtitle=True):
                    local_dur = main_db.get_bvid_total_duration(bvid)
                    emit(
                        f"  [{up_name}] 检测到远端总时长增加 ({local_dur}s -> {exp_dur}s)，"
                        f"复检同 BV 新增分 P: {bvid}"
                    )

                if cooldown_every > 0 and fetched_network_videos > 0 and fetched_network_videos % cooldown_every == 0:
                    time.sleep(cooldown_sec)
                fetched_network_videos += 1

                try:
                    vinfo = bili.get_video_info(bvid)
                except Exception as exc:
                    parts_failed += 1
                    msg = f"[{up_name}] {bvid} 获取视频详情失败: {exc}"
                    errors.append(msg)
                    emit(msg)
                    cache_db.log_ingest(run_id, bvid, 0, "failed", msg)
                    continue

                extra_meta = {
                    "aid": vinfo.aid,
                    "desc_snippet": (vinfo.desc or "")[:500],
                }
                for p in vinfo.pages:
                    main_existing = main_db.get_video(vinfo.bvid, p.page)
                    if main_existing and str(main_existing.get("subtitle_status") or "") in (
                        "ok",
                        "asr_empty",
                        "no_subtitle",
                    ):
                        parts_skipped_main += 1
                        continue

                    cache_existing = cache_db.get_video(vinfo.bvid, p.page)
                    if cache_existing and str(cache_existing.get("subtitle_status") or "") in (
                        "ok",
                        "asr_empty",
                        "pending",
                        "no_subtitle",
                    ):
                        parts_skipped_cache += 1
                        continue

                    part_dur = int(p.duration_sec or vinfo.duration_sec or 0)
                    is_short_frag = 0 < part_dur < MIN_ASR_DURATION_SEC
                    status = "no_subtitle" if is_short_frag else "pending"
                    vid_rec = VideoRecord(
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
                        extra_meta=extra_meta,
                    )
                    cache_db.save_video_and_subtitles(vid_rec, [], replace_existing=False)
                    if is_short_frag:
                        parts_staged_short += 1
                        emit(
                            f"  [缓存登记·碎片<{MIN_ASR_DURATION_SEC}s] {up_name} {vinfo.bvid} P{p.page} ({part_dur}s)"
                        )
                    else:
                        parts_staged_pending += 1
                        emit(
                            f"  [缓存登记·待转录] {up_name} {vinfo.bvid} P{p.page} "
                            f"({vinfo.pub_date}, {part_dur}s) | {vinfo.title[:28]}"
                        )
                    cache_db.log_ingest(run_id, vinfo.bvid, p.page, status, "staged in cache_db")
    finally:
        if own_client:
            bili.close()

    queue_stats = get_cache_queue_stats(cache_db)
    return {
        "status": "ok" if parts_failed == 0 else "partial_failed",
        "run_id": run_id,
        "videos_seen": videos_seen,
        "parts_staged_pending": parts_staged_pending,
        "parts_staged_short": parts_staged_short,
        "parts_skipped_main": parts_skipped_main,
        "parts_skipped_cache": parts_skipped_cache,
        "parts_failed": parts_failed,
        "errors": errors,
        "queue": queue_stats,
    }


def _find_nearby_other_up_names(
    main_db: CorpusDB,
    bvid: str,
    up_name: str,
    pub_date: str,
) -> List[str]:
    """零 GPU 秒级预筛：主库同成员（或团播全成员）在 pub_date ±2 天内是否存在其他可见 ok BV."""
    d_min = ""
    d_max = ""
    if pub_date and len(pub_date) >= 10:
        try:
            d0 = datetime.strptime(pub_date[:10], "%Y-%m-%d").date()
            d_min = (d0 - timedelta(days=2)).isoformat()
            d_max = (d0 + timedelta(days=2)).isoformat()
        except ValueError:
            pass

    with main_db.session() as conn:
        if up_name == "团播":
            if d_min and d_max:
                rows = conn.execute(
                    """
                    SELECT DISTINCT up_name FROM videos
                     WHERE bvid != ? AND subtitle_status = 'ok' AND is_visible = 1
                       AND pub_date BETWEEN ? AND ?
                    """,
                    (bvid, d_min, d_max),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT DISTINCT up_name FROM videos
                     WHERE bvid != ? AND subtitle_status = 'ok' AND is_visible = 1
                    """,
                    (bvid,),
                ).fetchall()
            return [str(r["up_name"]) for r in rows if r["up_name"]]

        if d_min and d_max:
            row = conn.execute(
                """
                SELECT 1 FROM videos
                 WHERE bvid != ? AND up_name = ? AND subtitle_status = 'ok' AND is_visible = 1
                   AND pub_date BETWEEN ? AND ?
                 LIMIT 1
                """,
                (bvid, up_name, d_min, d_max),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT 1 FROM videos
                 WHERE bvid != ? AND up_name = ? AND subtitle_status = 'ok' AND is_visible = 1
                 LIMIT 1
                """,
                (bvid, up_name),
            ).fetchone()
        return [up_name] if row else []


_RE_ALIGN_STRIP = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")


def _norm_align_text(text: str) -> str:
    return _RE_ALIGN_STRIP.sub("", (text or "").lower())


def _parse_time_token_sec(token: str) -> float:
    s = (token or "").strip()
    if not s:
        raise ValueError("空时间戳")
    if ":" in s:
        parts = s.split(":")
        if len(parts) == 2:
            return float(parts[0]) * 60.0 + float(parts[1])
        if len(parts) == 3:
            return float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
        raise ValueError(f"无法解析时间戳: {token!r}")
    return float(s)


def parse_trim_ranges_str(spec: str) -> List[Tuple[float, float]]:
    """解析裁剪区间字符串（支持秒或 HH:MM:SS，如 '0-3604' 或 '00:00:00-01:00:04,02:10:00-02:15:00'）."""
    out: List[Tuple[float, float]] = []
    for seg in (spec or "").split(","):
        item = seg.strip()
        if not item:
            continue
        if "-" not in item:
            raise ValueError(f"裁剪区间格式无效（应为 起点-终点）: {item!r}")
        l_str, r_str = item.split("-", 1)
        s_val = max(0.0, _parse_time_token_sec(l_str))
        e_val = max(0.0, _parse_time_token_sec(r_str))
        if e_val <= s_val:
            raise ValueError(f"裁剪区间终点必须大于起点: {item!r}")
        out.append((round(s_val, 2), round(e_val, 2)))
    out.sort()
    return out


def compute_overlap_trim_plan(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    staged_bvid: str,
    staged_page: int,
    matched_bvid: str,
    matched_pages: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """精准对齐缓存分 P 与主库已有 BV 的重叠时间段，生成建议裁剪区间、边界预览与同场先后顺序."""
    with cache_db.session() as cconn:
        srows = [
            dict(r)
            for r in cconn.execute(
                """
                SELECT id, start_sec, end_sec, content
                  FROM subtitles
                 WHERE bvid = ? AND page = ?
                 ORDER BY start_sec ASC, id ASC
                """,
                (staged_bvid, int(staged_page)),
            ).fetchall()
        ]
    if not srows or not matched_bvid:
        return {
            "can_trim": False,
            "reason": "no_subtitles_or_match",
            "total_lines": len(srows),
            "trimmed_lines": 0,
            "kept_lines": len(srows),
            "trim_intervals": [],
            "kept_ranges": [],
            "relative_order": "after",
            "boundary_preview": [],
        }

    with main_db.session() as mconn:
        if matched_pages:
            p_list = sorted({int(p) for p in matched_pages})
            ph = ", ".join("?" for _ in p_list)
            mrows = [
                dict(r)
                for r in mconn.execute(
                    f"""
                    SELECT page, start_sec, end_sec, content
                      FROM subtitles
                     WHERE bvid = ? AND page IN ({ph}) AND is_visible = 1
                     ORDER BY page ASC, start_sec ASC, id ASC
                    """,
                    [matched_bvid, *p_list],
                ).fetchall()
            ]
        else:
            mrows = [
                dict(r)
                for r in mconn.execute(
                    """
                    SELECT page, start_sec, end_sec, content
                      FROM subtitles
                     WHERE bvid = ? AND is_visible = 1
                     ORDER BY page ASC, start_sec ASC, id ASC
                    """,
                    (matched_bvid,),
                ).fetchall()
            ]

    if not mrows:
        return {
            "can_trim": False,
            "reason": "no_main_subtitles",
            "total_lines": len(srows),
            "trimmed_lines": 0,
            "kept_lines": len(srows),
            "trim_intervals": [],
            "kept_ranges": [],
            "relative_order": "after",
            "boundary_preview": [],
        }

    # 1. 对主库字幕构建 5 字 shingle 倒排索引（过滤超高频口癖短语）
    main_norm: List[str] = [_norm_align_text(str(r["content"])) for r in mrows]
    shingle_index: Dict[str, List[int]] = defaultdict(list)
    for m_idx, mt in enumerate(main_norm):
        if len(mt) < 5:
            continue
        seen_sh: set[str] = set()
        step = 1 if len(mt) <= 24 else 2
        for i in range(0, len(mt) - 4, step):
            sh = mt[i : i + 5]
            if sh not in seen_sh:
                seen_sh.add(sh)
                shingle_index[sh].append(m_idx)
    shingle_index = {k: v for k, v in shingle_index.items() if len(v) <= 12}

    # 2. 逐句找文本锚点
    staged_norm: List[str] = [_norm_align_text(str(r["content"])) for r in srows]
    anchors: List[Dict[str, Any]] = []
    for s_idx, st in enumerate(staged_norm):
        if len(st) < 5:
            continue
        cand_counts: Dict[int, int] = defaultdict(int)
        seen_sh = set()
        step = 1 if len(st) <= 24 else 2
        for i in range(0, len(st) - 4, step):
            sh = st[i : i + 5]
            if sh in seen_sh:
                continue
            seen_sh.add(sh)
            for m_idx in shingle_index.get(sh, ()):
                cand_counts[m_idx] += 1
        if not cand_counts:
            continue
        best_m_idx, best_cnt = max(cand_counts.items(), key=lambda kv: kv[1])
        if best_cnt < 2 and len(st) > 8:
            continue
        sim = SequenceMatcher(None, st, main_norm[best_m_idx]).ratio()
        if sim < 0.55:
            continue
        s_t = float(srows[s_idx]["start_sec"])
        m_t = float(mrows[best_m_idx]["start_sec"])
        anchors.append(
            {
                "s_idx": s_idx,
                "s_t": s_t,
                "m_page": int(mrows[best_m_idx]["page"]),
                "m_t": m_t,
                "delta": m_t - s_t,
                "sim": sim,
            }
        )

    if len(anchors) < 3:
        return {
            "can_trim": False,
            "reason": "too_few_anchors",
            "total_lines": len(srows),
            "trimmed_lines": 0,
            "kept_lines": len(srows),
            "trim_intervals": [],
            "kept_ranges": [],
            "relative_order": "after",
            "boundary_preview": [],
        }

    # 3. 按 (main_page, 时间偏移桶) 聚类，支持民间中段断流后的多段重叠
    clusters: Dict[Tuple[int, int], List[Dict[str, Any]]] = defaultdict(list)
    for a in anchors:
        bucket = int(round(float(a["delta"]) / 25.0))
        clusters[(int(a["m_page"]), bucket)].append(a)

    # 合并相邻偏移桶（±1 桶）的同 main_page 簇
    merged_clusters: List[Tuple[int, List[Dict[str, Any]]]] = []
    by_mp: Dict[int, List[Tuple[int, List[Dict[str, Any]]]]] = defaultdict(list)
    for (mp, bkt), items in clusters.items():
        by_mp[mp].append((bkt, items))
    for mp, b_list in by_mp.items():
        b_list.sort(key=lambda x: x[0])
        cur_bkt: Optional[int] = None
        cur_items: List[Dict[str, Any]] = []
        for bkt, items in b_list:
            if cur_bkt is not None and bkt - cur_bkt <= 1:
                cur_items.extend(items)
                cur_bkt = bkt
            else:
                if len(cur_items) >= 3:
                    merged_clusters.append((mp, cur_items))
                cur_bkt = bkt
                cur_items = list(items)
        if len(cur_items) >= 3:
            merged_clusters.append((mp, cur_items))

    if not merged_clusters:
        return {
            "can_trim": False,
            "reason": "no_consistent_cluster",
            "total_lines": len(srows),
            "trimmed_lines": 0,
            "kept_lines": len(srows),
            "trim_intervals": [],
            "kept_ranges": [],
            "relative_order": "after",
            "boundary_preview": [],
        }

    # 4. 逐簇在时间偏移窗口内精校准首尾边界，并贴合视频首尾（<=20s）
    mrows_by_mp: Dict[int, List[Tuple[float, str]]] = defaultdict(list)
    for m_idx, mr in enumerate(mrows):
        mrows_by_mp[int(mr["page"])].append((float(mr["start_sec"]), main_norm[m_idx]))

    staged_max_t = max(float(r["end_sec"] or r["start_sec"]) for r in srows)
    raw_intervals: List[Dict[str, Any]] = []

    for mp, c_anchors in merged_clusters:
        med_offset = float(statistics.median(a["delta"] for a in c_anchors))
        min_a_t = min(a["s_t"] for a in c_anchors)
        max_a_t = max(a["s_t"] for a in c_anchors)
        first_t = min_a_t
        last_t = max_a_t

        mp_list = mrows_by_mp.get(mp, [])
        for s_idx, sr in enumerate(srows):
            st_t = float(sr["start_sec"])
            if st_t < min_a_t - 45.0 or st_t > max_a_t + 45.0:
                continue
            st_txt = staged_norm[s_idx]
            if len(st_txt) < 4:
                continue
            exp_m_t = st_t + med_offset
            for mt_t, mt_txt in mp_list:
                if abs(mt_t - exp_m_t) <= 20.0 and len(mt_txt) >= 4:
                    if SequenceMatcher(None, st_txt, mt_txt).ratio() >= 0.45:
                        if st_t < first_t:
                            first_t = st_t
                        if st_t > last_t:
                            last_t = st_t
                        break

        cut_start = 0.0 if first_t <= 20.0 else max(0.0, first_t - 0.5)
        cut_end = (staged_max_t + 1.0) if (staged_max_t - last_t <= 20.0) else (last_t + 0.5)
        raw_intervals.append(
            {
                "start_sec": round(cut_start, 2),
                "end_sec": round(cut_end, 2),
                "start_hms": format_sec_hms(cut_start),
                "end_hms": format_sec_hms(cut_end),
                "matched_bvid": matched_bvid,
                "matched_page": mp,
                "offset_sec": round(med_offset, 2),
                "anchor_count": len(c_anchors),
            }
        )

    # 5. 合并重叠或间距 <=15s 的相邻裁剪区间
    raw_intervals.sort(key=lambda x: (x["start_sec"], x["end_sec"]))
    trim_intervals: List[Dict[str, Any]] = []
    for iv in raw_intervals:
        if trim_intervals and iv["start_sec"] <= trim_intervals[-1]["end_sec"] + 15.0:
            prev = trim_intervals[-1]
            prev["end_sec"] = round(max(prev["end_sec"], iv["end_sec"]), 2)
            prev["end_hms"] = format_sec_hms(prev["end_sec"])
            prev["anchor_count"] = int(prev["anchor_count"]) + int(iv["anchor_count"])
        else:
            trim_intervals.append(dict(iv))

    def _in_trim(t_val: float) -> bool:
        return any(iv["start_sec"] <= t_val <= iv["end_sec"] for iv in trim_intervals)

    trimmed_rows: List[Dict[str, Any]] = []
    kept_rows: List[Dict[str, Any]] = []
    for r in srows:
        if _in_trim(float(r["start_sec"])):
            trimmed_rows.append(r)
        else:
            kept_rows.append(r)

    # 6. 计算保留区间段与相对时间先后（before = 独有部分在重叠前；after = 独有部分在重叠后）
    kept_ranges: List[Dict[str, Any]] = []
    if kept_rows:
        cur_start = float(kept_rows[0]["start_sec"])
        cur_end = float(kept_rows[0]["end_sec"] or kept_rows[0]["start_sec"])
        cur_cnt = 1
        for prev_r, cur_r in zip(kept_rows, kept_rows[1:]):
            gap_has_trim = any(
                float(prev_r["start_sec"]) < iv["start_sec"] and iv["end_sec"] < float(cur_r["start_sec"])
                for iv in trim_intervals
            )
            if gap_has_trim:
                kept_ranges.append(
                    {
                        "start_sec": round(cur_start, 2),
                        "end_sec": round(cur_end, 2),
                        "start_hms": format_sec_hms(cur_start),
                        "end_hms": format_sec_hms(cur_end),
                        "lines": cur_cnt,
                    }
                )
                cur_start = float(cur_r["start_sec"])
                cur_end = float(cur_r["end_sec"] or cur_r["start_sec"])
                cur_cnt = 1
            else:
                cur_end = max(cur_end, float(cur_r["end_sec"] or cur_r["start_sec"]))
                cur_cnt += 1
        kept_ranges.append(
            {
                "start_sec": round(cur_start, 2),
                "end_sec": round(cur_end, 2),
                "start_hms": format_sec_hms(cur_start),
                "end_hms": format_sec_hms(cur_end),
                "lines": cur_cnt,
            }
        )

    relative_order = "after"
    if kept_rows and trimmed_rows:
        med_kept = float(statistics.median(float(r["start_sec"]) for r in kept_rows))
        med_trim = float(statistics.median(float(r["start_sec"]) for r in trimmed_rows))
        relative_order = "before" if med_kept < med_trim else "after"

    # 边界预览：截取切点附近最多 6 条字幕供人工一眼核对
    boundary_preview: List[Dict[str, Any]] = []
    for iv in trim_intervals[:2]:
        for edge_label, edge_t in (("cut_start", iv["start_sec"]), ("cut_end", iv["end_sec"])):
            near = sorted(srows, key=lambda r: abs(float(r["start_sec"]) - edge_t))[:2]
            for nr in sorted(near, key=lambda r: float(r["start_sec"])):
                st_t = float(nr["start_sec"])
                boundary_preview.append(
                    {
                        "edge": edge_label,
                        "action": "trim" if _in_trim(st_t) else "keep",
                        "start_sec": st_t,
                        "start_hms": format_sec_hms(st_t),
                        "content": str(nr["content"]),
                    }
                )

    return {
        "can_trim": bool(trim_intervals and kept_rows),
        "reason": "ok" if (trim_intervals and kept_rows) else "full_overlap_no_unique_lines",
        "total_lines": len(srows),
        "trimmed_lines": len(trimmed_rows),
        "kept_lines": len(kept_rows),
        "trim_intervals": trim_intervals,
        "kept_ranges": kept_ranges,
        "relative_order": relative_order,
        "boundary_preview": boundary_preview[:8],
    }


def _screen_ready_ok_overlaps(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    ready_ok_rows: Sequence[Any],
    emit: ProgressCallback,
) -> Tuple[set[Tuple[str, int]], List[Dict[str, Any]]]:
    """合入主库前的分 P 级 FTS5 重叠门禁：放行干净分 P，仅暂扣与主库高度/局部重叠的分 P."""
    ensure_multi_source_schema(cache_db)
    by_bvid: Dict[str, List[Dict[str, Any]]] = {}
    for vr in ready_ok_rows:
        d = {c: vr[c] for c in VIDEO_COLS}
        by_bvid.setdefault(str(d["bvid"]), []).append(d)

    held_keys: set[Tuple[str, int]] = set()
    held_records: List[Dict[str, Any]] = []
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    for bvid, vrows in by_bvid.items():
        up_name = str(vrows[0].get("up_name") or "")
        pub_date = str(vrows[0].get("pub_date") or "")
        check_ups = _find_nearby_other_up_names(main_db, bvid, up_name, pub_date)
        if not check_ups:
            continue

        pages = sorted({int(v["page"]) for v in vrows})
        row_by_page = {int(v["page"]): v for v in vrows}

        # 对每个候选成员执行分 P 级 FTS5 查重，取每 P 重合度最高的命中
        best_pr_by_page: Dict[int, Dict[str, Any]] = {}
        for cup in check_ups:
            rep = check_staged_duplicate_against_main(
                main_db, cache_db, bvid, cup, pages=pages
            )
            for pr in rep.get("page_reports") or []:
                if not pr.get("is_duplicate"):
                    continue
                pg = int(pr["page"])
                prev = best_pr_by_page.get(pg)
                if prev is None or float(pr.get("overlap_ratio") or 0.0) > float(prev.get("overlap_ratio") or 0.0):
                    best_pr_by_page[pg] = pr

        if not best_pr_by_page:
            continue

        with cache_db.session() as cconn:
            for pg, pr in sorted(best_pr_by_page.items()):
                vr = row_by_page[pg]
                ratio = float(pr.get("overlap_ratio") or 0.0)
                hold_kind = "duplicate_hold" if ratio >= 0.75 else "partial_overlap_hold"
                bm = pr.get("best_match") or {}
                matched_bvid = str(bm.get("bvid") or "")
                matched_title = str(bm.get("title") or "")
                matched_pages = list(bm.get("main_pages") or [])
                sample_pairs = list(pr.get("sample_pairs") or [])[:5]
                trim_plan = compute_overlap_trim_plan(
                    main_db, cache_db, bvid, pg, matched_bvid, matched_pages=matched_pages
                )

                cconn.execute(
                    """
                    UPDATE videos
                       SET subtitle_status = ?,
                           updated_at = ?
                     WHERE bvid = ? AND page = ?
                    """,
                    (hold_kind, now_iso, bvid, pg),
                )
                cconn.execute(
                    """
                    INSERT INTO ms_overlap_holds (
                        bvid, page, up_name, pub_date, title, hold_kind,
                        overlap_ratio, matched_samples, total_samples,
                        matched_bvid, matched_title, matched_pages_json, sample_pairs_json,
                        trim_plan_json, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    ON CONFLICT(bvid, page) DO UPDATE SET
                        hold_kind = excluded.hold_kind,
                        overlap_ratio = excluded.overlap_ratio,
                        matched_samples = excluded.matched_samples,
                        total_samples = excluded.total_samples,
                        matched_bvid = excluded.matched_bvid,
                        matched_title = excluded.matched_title,
                        matched_pages_json = excluded.matched_pages_json,
                        sample_pairs_json = excluded.sample_pairs_json,
                        trim_plan_json = excluded.trim_plan_json,
                        status = 'pending',
                        updated_at = excluded.updated_at
                    """,
                    (
                        bvid,
                        pg,
                        str(vr.get("up_name") or ""),
                        str(vr.get("pub_date") or ""),
                        str(vr.get("title") or ""),
                        hold_kind,
                        ratio,
                        int(pr.get("matched_samples") or 0),
                        int(pr.get("total_samples") or 0),
                        matched_bvid,
                        matched_title,
                        json.dumps(matched_pages, ensure_ascii=False),
                        json.dumps(sample_pairs, ensure_ascii=False),
                        json.dumps(trim_plan, ensure_ascii=False),
                        now_iso,
                        now_iso,
                    ),
                )
                held_keys.add((bvid, pg))
                rec_info = {
                    "bvid": bvid,
                    "page": pg,
                    "up_name": str(vr.get("up_name") or ""),
                    "hold_kind": hold_kind,
                    "overlap_ratio": ratio,
                    "matched_bvid": matched_bvid,
                    "matched_pages": matched_pages,
                    "trim_plan": trim_plan,
                }
                held_records.append(rec_info)
                kind_cn = "高度重叠" if hold_kind == "duplicate_hold" else "局部重叠"
                trim_hint = ""
                if trim_plan.get("can_trim"):
                    ivs_txt = ", ".join(
                        f"{iv['start_hms']}~{iv['end_hms']}" for iv in trim_plan.get("trim_intervals") or []
                    )
                    trim_hint = (
                        f" | 可一键 trim-merge：裁掉 {ivs_txt} ({trim_plan['trimmed_lines']}条)，"
                        f"保留独有 {trim_plan['kept_lines']}条并合入同场"
                    )
                emit(
                    f"  [重叠门禁暂扣·{kind_cn}] {vr.get('up_name')} {bvid} P{pg} "
                    f"与主库 {matched_bvid} P{matched_pages} 重合率 {round(ratio * 100, 1)}%{trim_hint}"
                )

    return held_keys, held_records


def commit_completed_from_cache(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    *,
    optimize_main: bool = True,
    check_overlap: bool = True,
    only_keys: Optional[Sequence[Tuple[str, int]]] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """严格按门禁将缓存库中已彻底完工的分 P 原子合入主库，并从缓存库清理已合入条目.

    准入门禁：
      1. 有效转录分 P：subtitle_status='ok' AND subtitle_lan='asr-qwen3-1.7b'
         AND line_count > 0 AND voiceprint_status='done' AND song_filter_status='done'
      2. 分 P 级 FTS5 重叠门禁（check_overlap=True）：若主库同成员 ±2 天内存在其他可见 BV，
         逐 P 抽样比对，干净分 P 正常合入，重叠分 P 暂扣缓存库（duplicate_hold / partial_overlap_hold）
      3. 终态无语音分 P（防重复下载）：subtitle_status='asr_empty'
         OR (subtitle_status='no_subtitle' AND duration_sec > 0 AND duration_sec < 15)
         OR (subtitle_status='ok' AND line_count = 0 AND song_filter_status='done')
    硬保护：绝不覆盖主库中已存在的 subtitle_status='ok' 分 P。
    """
    main_db.init_db()
    cache_db.init_db()

    def emit(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    allowed_key_set = {(str(b), int(p)) for b, p in only_keys} if only_keys else None
    cols_sql = ", ".join(VIDEO_COLS)
    with cache_db.session() as cconn:
        ready_ok_rows = cconn.execute(
            f"""
            SELECT {cols_sql}
              FROM videos
             WHERE subtitle_status = 'ok'
               AND subtitle_lan = ?
               AND line_count > 0
               AND voiceprint_status = 'done'
               AND song_filter_status = 'done'
             ORDER BY pub_date ASC, bvid ASC, page ASC
            """,
            (QWEN3_LAN_TAG,),
        ).fetchall()
        ready_term_rows = cconn.execute(
            f"""
            SELECT {cols_sql}
              FROM videos
             WHERE subtitle_status = 'asr_empty'
                OR (subtitle_status = 'no_subtitle' AND duration_sec > 0 AND duration_sec < ?)
                OR (subtitle_status = 'ok' AND line_count = 0 AND song_filter_status = 'done')
             ORDER BY pub_date ASC, bvid ASC, page ASC
            """,
            (MIN_ASR_DURATION_SEC,),
        ).fetchall()

    if allowed_key_set is not None:
        ready_ok_rows = [
            vr for vr in ready_ok_rows if (str(vr["bvid"]), int(vr["page"])) in allowed_key_set
        ]
        ready_term_rows = [
            vr for vr in ready_term_rows if (str(vr["bvid"]), int(vr["page"])) in allowed_key_set
        ]

    overlap_held_keys: set[Tuple[str, int]] = set()
    overlap_holds: List[Dict[str, Any]] = []
    if check_overlap and ready_ok_rows:
        overlap_held_keys, overlap_holds = _screen_ready_ok_overlaps(
            main_db, cache_db, ready_ok_rows, emit
        )

    bundle: List[Tuple[Dict[str, Any], List[Dict[str, Any]], bool]] = []
    with cache_db.session() as cconn:
        for vr in ready_ok_rows:
            vdict = {c: vr[c] for c in VIDEO_COLS}
            if (str(vdict["bvid"]), int(vdict["page"])) in overlap_held_keys:
                continue
            srows = cconn.execute(
                """
                SELECT up_name, bvid, page, pub_date,
                       start_sec, end_sec, content, scene_type, is_visible, source,
                       speaker_label, speaker_name, speaker_sim,
                       content_locked, speaker_locked
                  FROM subtitles
                 WHERE bvid = ? AND page = ?
                 ORDER BY start_sec ASC, id ASC
                """,
                (vdict["bvid"], int(vdict["page"])),
            ).fetchall()
            if not srows:
                # 防御：若字幕表实际为空则拒绝合入，留在缓存库排查
                continue
            bundle.append((vdict, [dict(s) for s in srows], True))

        for vr in ready_term_rows:
            vdict = {c: vr[c] for c in VIDEO_COLS}
            if str(vdict.get("subtitle_status") or "") == "ok" and int(vdict.get("line_count") or 0) == 0:
                vdict["subtitle_status"] = "asr_empty"
            bundle.append((vdict, [], False))

    placeholders = ", ".join("?" for _ in VIDEO_COLS)
    update_assigns = ", ".join(
        f"{c} = excluded.{c}" for c in VIDEO_COLS if c not in ("bvid", "page", "created_at")
    )
    upsert_sql = f"""
        INSERT INTO videos ({cols_sql})
        VALUES ({placeholders})
        ON CONFLICT(bvid, page) DO UPDATE SET
            {update_assigns}
    """

    committed_ok_parts = 0
    committed_terminal_parts = 0
    committed_subtitles = 0
    skipped_existing_ok = 0
    committed_keys: List[Tuple[str, int]] = []

    if bundle:
        with main_db.session() as mconn:
            for vdict, srows, is_ok_part in bundle:
                bvid = str(vdict["bvid"])
                page = int(vdict["page"])

                existing_main = mconn.execute(
                    "SELECT subtitle_status FROM videos WHERE bvid = ? AND page = ?",
                    (bvid, page),
                ).fetchone()
                if existing_main and str(existing_main["subtitle_status"] or "") == "ok":
                    # 硬保护：增量同步绝不覆盖主库已有 ok 分 P
                    skipped_existing_ok += 1
                    committed_keys.append((bvid, page))
                    emit(f"  [跳过保护] 主库已存在 ok 分 P，不覆盖: {bvid} P{page}")
                    continue

                # 删除主库中该分 P 可能存在的非 ok 残留，再原子插入完整字幕与元信息
                mconn.execute(
                    "DELETE FROM subtitles WHERE bvid = ? AND page = ?",
                    (bvid, page),
                )
                actual_count = 0
                if is_ok_part and srows:
                    rows_to_insert = [
                        (
                            str(s["up_name"]),
                            bvid,
                            page,
                            str(s["pub_date"]),
                            round(float(s["start_sec"]), 2),
                            round(float(s["end_sec"]), 2),
                            str(s["content"]),
                            tokenize_for_fts(str(s["content"])),
                            str(s["scene_type"] or "unknown"),
                            int(s["is_visible"] if s["is_visible"] is not None else 1),
                            str(s["source"] or "qwen3_asr"),
                            str(s["speaker_label"] or "unknown"),
                            str(s["speaker_name"] or ""),
                            round(float(s["speaker_sim"]), 4) if s["speaker_sim"] is not None else None,
                            int(s["content_locked"] or 0),
                            int(s["speaker_locked"] or 0),
                        )
                        for s in srows
                    ]
                    mconn.executemany(
                        """
                        INSERT OR IGNORE INTO subtitles (
                            up_name, bvid, page, pub_date,
                            start_sec, end_sec, content, content_fts,
                            scene_type, is_visible, source, speaker_label, speaker_name, speaker_sim,
                            content_locked, speaker_locked
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows_to_insert,
                    )
                    actual_count = int(
                        mconn.execute(
                            "SELECT COUNT(*) FROM subtitles WHERE bvid = ? AND page = ?",
                            (bvid, page),
                        ).fetchone()[0]
                    )

                vdict["line_count"] = actual_count
                if not vdict.get("song_filter_status"):
                    vdict["song_filter_status"] = "none"
                vdict["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                mconn.execute(upsert_sql, [vdict.get(c) for c in VIDEO_COLS])
                committed_keys.append((bvid, page))

                if is_ok_part:
                    committed_ok_parts += 1
                    committed_subtitles += actual_count
                    emit(
                        f"  [原子合入主库] {vdict['up_name']} {bvid} P{page} "
                        f"({vdict['pub_date']}) +{actual_count} 条字幕"
                    )
                else:
                    committed_terminal_parts += 1
                    emit(
                        f"  [同步终态元信息] {vdict['up_name']} {bvid} P{page} "
                        f"({vdict['subtitle_status']})"
                    )

    # 主库事务成功提交后，再从缓存库移除已合入的分 P 并清理 OSS 本地共享音频缓存
    if committed_keys:
        with cache_db.session() as cconn:
            for bvid, page in committed_keys:
                cconn.execute(
                    "DELETE FROM subtitles WHERE bvid = ? AND page = ?",
                    (bvid, page),
                )
                cconn.execute(
                    "DELETE FROM videos WHERE bvid = ? AND page = ?",
                    (bvid, page),
                )
        for bvid, page in committed_keys:
            if is_oss_bvid(bvid):
                cleanup_oss_cached_wav(bvid, page)
        try:
            mark_committed_events_in_cache(cache_db, [b for b, _ in committed_keys])
        except Exception as exc:
            emit(f"  [WARN] 更新多源观察池结案状态失败（不影响主库合入）: {exc}")
        conn = cache_db.connect()
        try:
            remaining = int(conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] or 0)
            if remaining == 0:
                conn.isolation_level = None
                conn.execute("VACUUM;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            conn.close()

    # 为新合入的分 P 自动分配直播场次索引（毫秒级、零 GPU）
    session_res = None
    if committed_keys:
        try:
            session_res = assign_sessions_for_parts(main_db, committed_keys)
        except Exception as exc:
            emit(f"  [WARN] 自动归类直播场次失败（不影响字幕入库）: {exc}")

    opt_res = None
    if optimize_main and committed_ok_parts > 0:
        opt_res = main_db.optimize_db()

    remaining_stats = get_cache_queue_stats(cache_db)
    return {
        "status": "ok",
        "committed_ok_parts": committed_ok_parts,
        "committed_terminal_parts": committed_terminal_parts,
        "committed_subtitles": committed_subtitles,
        "skipped_existing_ok": skipped_existing_ok,
        "overlap_held_parts": len(overlap_holds),
        "overlap_holds": overlap_holds,
        "sessions_assigned": session_res,
        "main_optimized": opt_res is not None,
        "cache_remaining": remaining_stats,
    }


def resolve_cache_overlap_hold(
    main_db: CorpusDB,
    cache_db: CorpusDB,
    bvid: str,
    action: str,
    *,
    pages: Optional[Sequence[int]] = None,
    hide_bvid: Optional[str] = None,
    trim_ranges: Optional[Sequence[Tuple[float, float]]] = None,
    optimize_main: bool = True,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """人工裁决被 FTS5 重叠门禁暂扣在隔离缓存库的分 P.

    action:
      - discard    : 丢弃缓存库中的重叠分 P（不动主库）
      - commit     : 强行合入主库（保留新旧两版）
      - replace    : 合入新版并自动软隐藏主库中被替换的旧残缺 BV（is_visible=0，可逆）
      - trim-merge : 裁掉该分 P 中与主库重叠的字幕行（保留独有字幕与原时间戳），
                     记录 trimmed_overlap_intervals 并合入主库，自动并入同场 live_session
    """
    act = (action or "").strip().lower()
    if act not in ("discard", "commit", "replace", "trim-merge"):
        raise ValueError(
            f"不支持的裁决动作: {action!r}（仅支持 discard / commit / replace / trim-merge）"
        )

    main_db.init_db()
    ensure_multi_source_schema(cache_db)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    with cache_db.session() as cconn:
        if pages:
            p_list = sorted({int(p) for p in pages})
            ph = ", ".join("?" for _ in p_list)
            vrows = cconn.execute(
                f"""
                SELECT bvid, page, subtitle_status, extra_meta FROM videos
                 WHERE bvid = ? AND page IN ({ph})
                   AND subtitle_status IN ('duplicate_hold', 'partial_overlap_hold')
                 ORDER BY page ASC
                """,
                [bvid, *p_list],
            ).fetchall()
        else:
            vrows = cconn.execute(
                """
                SELECT bvid, page, subtitle_status, extra_meta FROM videos
                 WHERE bvid = ?
                   AND subtitle_status IN ('duplicate_hold', 'partial_overlap_hold')
                 ORDER BY page ASC
                """,
                (bvid,),
            ).fetchall()

        if not vrows:
            return {
                "status": "not_found",
                "bvid": bvid,
                "action": act,
                "message": f"缓存库中未找到处于重叠暂扣状态的 {bvid}",
            }

        target_pages = [int(r["page"]) for r in vrows]
        extra_by_page = {int(r["page"]): str(r["extra_meta"] or "{}") for r in vrows}
        ph_t = ", ".join("?" for _ in target_pages)
        hold_rows = [
            dict(r)
            for r in cconn.execute(
                f"""
                SELECT page, matched_bvid, matched_pages_json, trim_plan_json
                  FROM ms_overlap_holds
                 WHERE bvid = ? AND page IN ({ph_t})
                """,
                [bvid, *target_pages],
            ).fetchall()
        ]
        hold_by_page = {int(r["page"]): r for r in hold_rows}
        matched_bvids = sorted({str(r["matched_bvid"]) for r in hold_rows if r.get("matched_bvid")})

        if act == "discard":
            for pg in target_pages:
                cconn.execute("DELETE FROM subtitles WHERE bvid = ? AND page = ?", (bvid, pg))
                cconn.execute("DELETE FROM videos WHERE bvid = ? AND page = ?", (bvid, pg))
                cconn.execute(
                    "UPDATE ms_overlap_holds SET status = 'discarded', updated_at = ? WHERE bvid = ? AND page = ?",
                    (now_iso, bvid, pg),
                )
        elif act in ("commit", "replace"):
            for pg in target_pages:
                cconn.execute(
                    "UPDATE videos SET subtitle_status = 'ok', updated_at = ? WHERE bvid = ? AND page = ?",
                    (now_iso, bvid, pg),
                )

    if act == "discard":
        for pg in target_pages:
            if is_oss_bvid(bvid):
                cleanup_oss_cached_wav(bvid, pg)
        mark_committed_events_in_cache(cache_db, [bvid])
        return {
            "status": "discarded",
            "bvid": bvid,
            "pages": target_pages,
            "action": act,
            "cache_remaining": get_cache_queue_stats(cache_db),
        }

    trim_details: Dict[int, Dict[str, Any]] = {}
    if act == "trim-merge":
        # 1. 为每个目标分 P 确定裁剪区间并校验裁剪后仍有独有字幕
        for pg in target_pages:
            hr = hold_by_page.get(pg) or {}
            m_bv = str(hr.get("matched_bvid") or "")
            m_pgs = json.loads(hr.get("matched_pages_json") or "[]")
            stored_plan = json.loads(hr.get("trim_plan_json") or "{}")
            if trim_ranges:
                ivs = [
                    {
                        "start_sec": round(float(s), 2),
                        "end_sec": round(float(e), 2),
                        "start_hms": format_sec_hms(float(s)),
                        "end_hms": format_sec_hms(float(e)),
                        "matched_bvid": m_bv,
                        "matched_page": m_pgs[0] if m_pgs else None,
                        "manual_override": True,
                    }
                    for s, e in trim_ranges
                ]
                rel_order = str(stored_plan.get("relative_order") or "after")
            else:
                plan = stored_plan if stored_plan.get("trim_intervals") else compute_overlap_trim_plan(
                    main_db, cache_db, bvid, pg, m_bv, matched_pages=m_pgs or None
                )
                ivs = list(plan.get("trim_intervals") or [])
                rel_order = str(plan.get("relative_order") or "after")

            if not ivs:
                return {
                    "status": "error",
                    "bvid": bvid,
                    "page": pg,
                    "action": act,
                    "message": f"{bvid} P{pg} 未能识别出重叠裁剪区间，请手动指定 --trim-range 或改用 commit/discard",
                }
            trim_details[pg] = {
                "intervals": ivs,
                "matched_bvid": m_bv,
                "matched_pages": m_pgs,
                "relative_order": rel_order,
            }

        # 2. 在缓存库内先执行字幕裁剪、写 extra_meta.trimmed_overlap_intervals 并恢复 subtitle_status='ok'
        with cache_db.session() as cconn:
            for pg in target_pages:
                td = trim_details[pg]
                ivs = td["intervals"]
                all_rows = cconn.execute(
                    "SELECT id, start_sec FROM subtitles WHERE bvid = ? AND page = ?",
                    (bvid, pg),
                ).fetchall()
                del_ids = [
                    int(r["id"])
                    for r in all_rows
                    if any(float(iv["start_sec"]) <= float(r["start_sec"]) <= float(iv["end_sec"]) for iv in ivs)
                ]
                kept_cnt = len(all_rows) - len(del_ids)
                if kept_cnt <= 0:
                    return {
                        "status": "error",
                        "bvid": bvid,
                        "page": pg,
                        "action": act,
                        "message": f"{bvid} P{pg} 裁剪后无剩余独有字幕（共 {len(all_rows)} 条全在重叠区内），请直接改用 discard",
                    }
                if del_ids:
                    ph_d = ", ".join("?" for _ in del_ids)
                    cconn.execute(f"DELETE FROM subtitles WHERE id IN ({ph_d})", del_ids)
                try:
                    meta_obj = json.loads(extra_by_page.get(pg) or "{}")
                    if not isinstance(meta_obj, dict):
                        meta_obj = {}
                except Exception:
                    meta_obj = {}
                meta_obj["trimmed_overlap_intervals"] = ivs
                cconn.execute(
                    """
                    UPDATE videos
                       SET line_count = ?,
                           extra_meta = ?,
                           subtitle_status = 'ok',
                           updated_at = ?
                     WHERE bvid = ? AND page = ?
                    """,
                    (kept_cnt, json.dumps(meta_obj, ensure_ascii=False), now_iso, bvid, pg),
                )
                td["trimmed_lines"] = len(del_ids)
                td["kept_lines"] = kept_cnt

    commit_res = commit_completed_from_cache(
        main_db,
        cache_db,
        optimize_main=optimize_main,
        check_overlap=False,
        only_keys=[(bvid, pg) for pg in target_pages],
        progress_cb=progress_cb,
    )

    hidden_bvids: List[str] = []
    if act == "replace" and int(commit_res.get("committed_ok_parts") or 0) > 0:
        targets_to_hide = [hide_bvid.strip()] if hide_bvid else matched_bvids
        for hbv in targets_to_hide:
            if hbv and hbv != bvid:
                main_db.update_visibility(hbv, None, 0)
                hidden_bvids.append(hbv)

    merged_sessions: List[Dict[str, Any]] = []
    if act == "trim-merge" and int(commit_res.get("committed_ok_parts") or 0) > 0:
        # 3. 将去重叠合入的新分 P 自动归入 matched_bvid 所在的同一场 live_session 并排好顺序（加锁保护）
        for pg in target_pages:
            td = trim_details[pg]
            m_bv = str(td.get("matched_bvid") or "")
            if not m_bv:
                continue
            with main_db.session() as mconn:
                seg_row = mconn.execute(
                    "SELECT session_id FROM session_video_segments WHERE bvid = ? ORDER BY segment_order ASC LIMIT 1",
                    (m_bv,),
                ).fetchone()
            target_sid = str(seg_row["session_id"]) if seg_row else ""
            if not target_sid:
                # 若旧主库 BV 尚未分配场次，先为其自动生成场次再并入
                m_pgs = td.get("matched_pages") or [1]
                assign_sessions_for_parts(main_db, [(m_bv, int(p)) for p in m_pgs])
                with main_db.session() as mconn:
                    seg_row = mconn.execute(
                        "SELECT session_id FROM session_video_segments WHERE bvid = ? ORDER BY segment_order ASC LIMIT 1",
                        (m_bv,),
                    ).fetchone()
                target_sid = str(seg_row["session_id"]) if seg_row else ""
            if not target_sid:
                continue

            with main_db.session() as mconn:
                existing_segs = mconn.execute(
                    """
                    SELECT bvid, page, segment_order
                      FROM session_video_segments
                     WHERE session_id = ? AND NOT (bvid = ? AND page = ?)
                     ORDER BY segment_order ASC, bvid ASC, page ASC
                    """,
                    (target_sid, bvid, pg),
                ).fetchall()
                if td.get("relative_order") == "before":
                    # 独有部分在重叠之前：将旧段重排为 2..N+1，新去重段排在第 1 位
                    for idx_es, es in enumerate(existing_segs, start=2):
                        mconn.execute(
                            """
                            UPDATE session_video_segments
                               SET segment_order = ?
                             WHERE bvid = ? AND page = ?
                            """,
                            (idx_es, es["bvid"], int(es["page"])),
                        )
                    order_start = 1
                else:
                    # 独有部分在重叠之后：将旧段重排为 1..N，新去重段紧跟其后
                    for idx_es, es in enumerate(existing_segs, start=1):
                        mconn.execute(
                            """
                            UPDATE session_video_segments
                               SET segment_order = ?
                             WHERE bvid = ? AND page = ?
                            """,
                            (idx_es, es["bvid"], int(es["page"])),
                        )
                    order_start = len(existing_segs) + 1

            s_assign = assign_part_to_session(
                main_db,
                bvid=bvid,
                pages=[pg],
                session_id=target_sid,
                segment_order_start=order_start,
                lock=True,
                notes=f"trim-merge with {m_bv} (trimmed {td.get('trimmed_lines', 0)} overlap lines)",
            )
            merged_sessions.append(
                {
                    "bvid": bvid,
                    "page": pg,
                    "session_id": s_assign["session_id"],
                    "segment_order": order_start,
                    "relative_order": td.get("relative_order"),
                    "trimmed_lines": td.get("trimmed_lines", 0),
                    "kept_lines": td.get("kept_lines", 0),
                    "trim_intervals": td.get("intervals", []),
                }
            )

    final_hold_status = {
        "replace": "replaced",
        "commit": "committed",
        "trim-merge": "trim_merged",
    }[act]
    with cache_db.session() as cconn:
        for pg in target_pages:
            cconn.execute(
                "UPDATE ms_overlap_holds SET status = ?, updated_at = ? WHERE bvid = ? AND page = ?",
                (final_hold_status, now_iso, bvid, pg),
            )

    return {
        "status": final_hold_status,
        "bvid": bvid,
        "pages": target_pages,
        "action": act,
        "hidden_main_bvids": hidden_bvids,
        "merged_sessions": merged_sessions,
        "commit": commit_res,
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sixiwanzi-incremental-staging",
        description="隔离缓存库增量发现、队列查询与严格门禁原子合入工具",
    )
    parser.add_argument("--main-db", default=None, help="主库路径（默认读配置）")
    parser.add_argument("--cache-db", default=str(DEFAULT_CACHE_DB_PATH), help="缓存库路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_stage = sub.add_parser("stage", help="扫描最新回放（默认多源交叉校验模式）并将主库缺失的新分 P 写入缓存库")
    p_stage.add_argument("--limit", type=int, default=10, help="每位成员检查最近场数（默认 10）")
    p_stage.add_argument("--up", default="all", help="成员简称或 all")
    p_stage.add_argument(
        "--mode",
        choices=("multi", "official"),
        default="multi",
        help="增量发现模式：multi=多源交叉校验（官方>民间>OSS，默认）；official=仅官方回放列表",
    )
    p_stage.add_argument("--no-community", action="store_true", help="多源模式下跳过民间 UP 探测")
    p_stage.add_argument("--no-oss", action="store_true", help="多源模式下跳过云主机 OSS 探测")

    sub.add_parser("status", help="查看缓存库待处理与待合入队列状态")

    p_events = sub.add_parser("events", help="查看多源增量观察池、候选完整度与裁决状态")
    p_events.add_argument("--all", action="store_true", help="包含已结案（committed/skipped）的历史观察事件")
    p_events.add_argument("--limit", type=int, default=50, help="最多显示条数（默认 50）")

    p_commit = sub.add_parser("commit", help="将缓存库中彻底完工的分 P 原子合入主库并清理缓存")
    p_commit.add_argument("--no-optimize", action="store_true", help="合入后跳过主库 FTS5 优化")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    cfg = load_config(db_path=args.main_db)
    main_db = CorpusDB(cfg.db_path)
    cache_db = CorpusDB(Path(args.cache_db))

    if args.cmd == "stage":
        targets = None if args.up.lower() == "all" else [args.up]
        use_multi = (args.mode == "multi") and bool(cfg.multi_source.enabled)
        if use_multi:
            res = stage_incremental_multi_source(
                main_db,
                cache_db,
                cfg,
                targets=targets,
                limit=args.limit,
                enable_community=not args.no_community,
                enable_oss=not args.no_oss,
                progress_cb=lambda m: print(m, file=sys.stderr, flush=True),
            )
        else:
            res = stage_incremental_from_ups(
                main_db,
                cache_db,
                cfg,
                targets=targets,
                limit=args.limit,
                progress_cb=lambda m: print(m, file=sys.stderr, flush=True),
            )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("parts_failed", 0) == 0 else 1

    if args.cmd == "status":
        res = get_cache_queue_stats(cache_db)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "events":
        res = list_multi_source_events(
            cache_db, include_committed=bool(args.all), limit=int(args.limit)
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "commit":
        res = commit_completed_from_cache(
            main_db,
            cache_db,
            optimize_main=not args.no_optimize,
            progress_cb=lambda m: print(m, file=sys.stderr, flush=True),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
