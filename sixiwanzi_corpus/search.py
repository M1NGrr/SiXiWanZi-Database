"""关键词检索与上下文浏览服务（基于 SQLite FTS5 + 复合过滤索引）."""

from __future__ import annotations

import csv
import io
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .db import CorpusDB
from .normalizer import build_fuzzy_fts_query
from .oss_bridge import is_oss_bvid


@dataclass
class SearchQuery:
    q: str = ""
    up_names: Optional[Sequence[str]] = None
    scene_type: Optional[str] = None  # all | solo | group
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    bvid: Optional[str] = None
    session_id: Optional[str] = None
    part_page: Optional[int] = None
    include_hidden: bool = False
    host_only: bool = False
    speaker_source: Optional[str] = None  # all | host | host_verified | external | unknown
    fuzzy: bool = True
    context_lines: int = 0
    sort: str = "date_desc"  # date_desc | date_asc | relevance | hits_desc
    limit: int = 20
    offset: int = 0


def build_bilibili_video_url(bvid: str, page: int = 1) -> str:
    """生成规范的 B 站视频播放页链接（OSS 自录归档无外部链接，返回空串）."""
    if is_oss_bvid(bvid):
        return ""
    if page and int(page) > 1:
        return f"https://www.bilibili.com/video/{bvid}/?p={int(page)}"
    return f"https://www.bilibili.com/video/{bvid}/"


def build_bilibili_jump_url(bvid: str, page: int, start_sec: float) -> str:
    """生成带时间戳的 B 站空降链接（OSS 自录归档无外部跳转链接，返回空串）.

    细节修正：
      - 带尾部斜杠 /video/{bvid}/ 避免触发 B 站 301 跳转丢失参数；
      - 单 P（page == 1）省略冗余 p=1，降低播放器忽略 t= 参数的概率；
      - t 参数严格取非负整数秒。
    """
    if is_oss_bvid(bvid):
        return ""
    sec = max(0, int(start_sec))
    if page and int(page) > 1:
        return f"https://www.bilibili.com/video/{bvid}/?p={int(page)}&t={sec}"
    return f"https://www.bilibili.com/video/{bvid}/?t={sec}"


def format_sec_hms(sec: float) -> str:
    total = max(0.0, float(sec))
    h = int(total // 3600)
    m = int((total % 3600) // 60)
    s = total % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:05.2f}"
    return f"{m:02d}:{s:05.2f}"


def format_sec_hms_int(sec: float) -> str:
    total = max(0, int(sec))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def extract_start_hm(live_start_time: str, time_precision: str, session_id: str = "") -> str:
    """提取可读的 HH:MM 开播时刻；精度为 date 或 _d 场次返回空串."""
    if time_precision == "date" or session_id.endswith("_d"):
        return ""
    m = re.search(r" (\d{2}:\d{2})(?::\d{2})?$", str(live_start_time or "").strip())
    return m.group(1) if m else ""


def compute_part_labels(parts: Sequence[Dict[str, Any]]) -> List[str]:
    """为同一场次的有序分段生成可读标签（单 BV 用 P1/P2；跨 BV 用 17点场/19点场 或 第1段/第2段）."""
    sources: Dict[str, Dict[str, Any]] = {}
    for p in parts:
        bv = str(p.get("bvid") or "")
        if bv not in sources:
            m = re.search(r" (\d{2}):\d{2}:\d{2}$", str(p.get("part_start_time") or "").strip())
            hour = int(m.group(1)) if m else None
            sources[bv] = {"order": len(sources) + 1, "hour": hour, "count": 0}
        sources[bv]["count"] += 1

    hours = [info["hour"] for info in sources.values()]
    distinct_hours = (None not in hours) and (len(set(hours)) == len(hours))

    labels: List[str] = []
    for p in parts:
        bv = str(p.get("bvid") or "")
        page = int(p.get("page") or 1)
        if len(sources) <= 1:
            labels.append(f"P{page}")
            continue
        info = sources[bv]
        prefix = f"{info['hour']}点场" if distinct_hours else f"第{info['order']}段"
        labels.append(f"{prefix} · P{page}" if info["count"] > 1 else prefix)
    return labels


def format_speaker_export_label(speaker_label: str, speaker_name: str, fallback_up: str) -> str:
    lab = str(speaker_label or "unknown")
    name = str(speaker_name or "").strip() or str(fallback_up or "").strip()
    if lab == "unknown":
        return "未识别"
    if lab == "external":
        return "无关音轨"
    if lab == "mixed":
        return f"{name}·混" if name else "混音"
    if lab == "host":
        return name or "主播"
    return name or "未识别"


class SearchService:
    """语料检索核心类，同时被 CLI 和 FastAPI 接口复用."""

    def __init__(self, db: CorpusDB):
        self.db = db

    def _resolve_session_pairs(
        self, conn: Any, session_id: str
    ) -> List[Tuple[str, int]]:
        """将 session_id 解析为有序 (bvid, page) 列表，避免对 subtitles 做全表 LEFT JOIN 扫描."""
        rows = conn.execute(
            """
            SELECT bvid, page
              FROM session_video_segments
             WHERE session_id = ?
             ORDER BY segment_order ASC, page ASC
            """,
            (session_id,),
        ).fetchall()
        return [(str(r["bvid"]), int(r["page"])) for r in rows]

    @staticmethod
    def _build_pairs_predicate(pairs: Sequence[Tuple[str, int]]) -> Tuple[str, List[Any]]:
        if len(pairs) == 1:
            bv, pg = pairs[0]
            return "(s.bvid = ? AND s.page = ?)", [bv, pg]
        expr = "(" + " OR ".join("(s.bvid = ? AND s.page = ?)" for _ in pairs) + ")"
        params: List[Any] = []
        for bv, pg in pairs:
            params.extend([bv, pg])
        return expr, params

    def _build_filter_sql(
        self,
        req: SearchQuery,
        *,
        conn: Any = None,
        prefer_exists_fts: bool = False,
        bare_subtitles: bool = False,
    ) -> Tuple[str, str, List[Any], str, Dict[str, List[str]], bool, str, bool]:
        """构建公共的 FROM / WHERE / params 片段，供平铺检索、场次聚合检索与 CSV 导出复用."""
        fts_expr, fuzzy_expanded = build_fuzzy_fts_query(req.q, fuzzy=req.fuzzy)
        has_q = bool(req.q and req.q.strip())

        where_clauses: List[str] = []
        params: List[Any] = []

        if not req.include_hidden:
            where_clauses.append("s.is_visible = 1")

        eff_source = (req.speaker_source or "").strip().lower()
        if not eff_source and req.host_only:
            eff_source = "host"
        if eff_source == "host":
            where_clauses.append("s.speaker_label != 'external'")
        elif eff_source == "host_verified":
            where_clauses.append("s.speaker_label IN ('host', 'mixed')")
        elif eff_source == "unknown":
            where_clauses.append("s.speaker_label = 'unknown'")
        elif eff_source == "external":
            where_clauses.append("s.speaker_label = 'external'")

        eff_scene = (req.scene_type or "").strip().lower()
        cleaned_ups = [u.strip() for u in (req.up_names or []) if u and u.strip()]
        wants_group_union = any(u in ("团播", "group") for u in cleaned_ups)
        member_ups = [u for u in cleaned_ups if u not in ("团播", "group")]

        if wants_group_union and member_ups:
            placeholders = ",".join("?" for _ in member_ups)
            where_clauses.append(
                f"(s.scene_type = 'group' OR (s.up_name IN ({placeholders}) AND s.scene_type != 'group'))"
            )
            params.extend(member_ups)
        elif wants_group_union:
            where_clauses.append("s.scene_type = 'group'")
        elif member_ups:
            placeholders = ",".join("?" for _ in member_ups)
            where_clauses.append(f"s.up_name IN ({placeholders})")
            params.extend(member_ups)
            if eff_scene == "solo":
                where_clauses.append("s.scene_type != 'group'")
            elif eff_scene == "group":
                where_clauses.append("s.scene_type = 'group'")
        else:
            if eff_scene == "solo":
                where_clauses.append("s.scene_type != 'group'")
            elif eff_scene == "group":
                where_clauses.append("s.scene_type = 'group'")

        if req.date_from:
            where_clauses.append("s.pub_date >= ?")
            params.append(req.date_from.strip())

        if req.date_to:
            where_clauses.append("s.pub_date <= ?")
            params.append(req.date_to.strip())

        if req.bvid:
            where_clauses.append("s.bvid = ?")
            params.append(req.bvid.strip())

        if req.part_page is not None and int(req.part_page) > 0:
            where_clauses.append("s.page = ?")
            params.append(int(req.part_page))

        if req.session_id:
            sid = req.session_id.strip()
            if conn is not None:
                pairs = self._resolve_session_pairs(conn, sid)
            else:
                with self.db.session() as tmp_conn:
                    pairs = self._resolve_session_pairs(tmp_conn, sid)
            if pairs:
                pred, p_vals = self._build_pairs_predicate(pairs)
                where_clauses.append(pred)
                params.extend(p_vals)
            else:
                # 兜底：未建 live_sessions 时直接按 bvid 命中 idx_subtitles_bvid_page_start
                where_clauses.append("s.bvid = ?")
                params.append(sid)

        use_fts = bool(fts_expr)
        if has_q and not use_fts:
            where_clauses.append("s.content LIKE ?")
            params.append(f"%{req.q.strip()}%")

        # 锁定单场(session_id)或单视频(bvid)且非按 bm25 排序时，改由 idx_subtitles_bvid_page_start
        # 驱动并通过 EXISTS 探查 FTS5，避免搜高频词（如「好」）时先扫全库 50 万+ 倒排记录
        use_exists_fts = (
            use_fts
            and req.sort != "relevance"
            and (prefer_exists_fts or bool(req.session_id) or bool(req.bvid))
        )

        joins_sql = (
            ""
            if bare_subtitles
            else """
                LEFT JOIN videos v ON v.bvid = s.bvid AND v.page = s.page
                LEFT JOIN session_video_segments m ON m.bvid = s.bvid AND m.page = s.page
                LEFT JOIN live_sessions ls ON ls.session_id = m.session_id
            """
        )

        if use_exists_fts:
            from_sql = f"FROM subtitles s {joins_sql}"
            where_clauses.append(
                "EXISTS (SELECT 1 FROM subtitles_fts f WHERE f.rowid = s.id AND subtitles_fts MATCH ?)"
            )
            params.append(fts_expr)
        elif use_fts:
            from_sql = f"""
                FROM subtitles_fts f
                CROSS JOIN subtitles s ON s.id = f.rowid
                {joins_sql}
            """
            where_clauses.insert(0, "subtitles_fts MATCH ?")
            params.insert(0, fts_expr)
        else:
            from_sql = f"FROM subtitles s {joins_sql}"

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        resolved_scene = eff_scene or ("group" if (wants_group_union and not member_ups) else "all")
        return (
            from_sql,
            where_sql,
            params,
            fts_expr,
            fuzzy_expanded,
            use_fts,
            eff_source,
            resolved_scene == "group",
        )

    def _load_session_parts_map(
        self, conn: Any, session_ids: Sequence[str]
    ) -> Dict[str, List[Dict[str, Any]]]:
        """批量加载一批 session_id 的有序分 P 列表，并自动计算可读分段标签."""
        ids = [sid for sid in dict.fromkeys(session_ids) if sid]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"""
            SELECT m.session_id, m.segment_order, m.bvid, m.page,
                   COALESCE(v.duration_sec, 0) AS duration_sec,
                   COALESCE(v.line_count, 0) AS line_count,
                   m.part_start_time,
                   COALESCE(v.title, '') AS raw_title,
                   COALESCE(v.part_title, '') AS raw_part_title
              FROM session_video_segments m
              JOIN videos v ON v.bvid = m.bvid AND v.page = m.page
             WHERE m.session_id IN ({placeholders})
               AND v.is_visible = 1
             ORDER BY m.session_id ASC, m.segment_order ASC, m.page ASC
            """,
            ids,
        ).fetchall()

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            sid = str(r["session_id"])
            bv = str(r["bvid"])
            pg = int(r["page"])
            grouped.setdefault(sid, []).append(
                {
                    "bvid": bv,
                    "page": pg,
                    "segment_order": int(r["segment_order"]),
                    "duration_sec": int(r["duration_sec"] or 0),
                    "line_count": int(r["line_count"] or 0),
                    "part_start_time": str(r["part_start_time"] or ""),
                    "video_url": build_bilibili_video_url(bv, pg),
                    "is_external_playable": not is_oss_bvid(bv),
                }
            )

        # Fallback for sessions not yet in session_video_segments (e.g. unit test DBs using bvid as session_id)
        missing = [sid for sid in ids if sid not in grouped]
        if missing:
            m_ph = ",".join("?" for _ in missing)
            fb_rows = conn.execute(
                f"""
                SELECT bvid, page, COALESCE(duration_sec, 0) AS duration_sec,
                       COALESCE(line_count, 0) AS line_count, pub_date
                  FROM videos
                 WHERE bvid IN ({m_ph}) AND is_visible = 1
                 ORDER BY bvid ASC, page ASC
                """,
                missing,
            ).fetchall()
            for r in fb_rows:
                bv = str(r["bvid"])
                pg = int(r["page"])
                grouped.setdefault(bv, []).append(
                    {
                        "bvid": bv,
                        "page": pg,
                        "segment_order": pg,
                        "duration_sec": int(r["duration_sec"] or 0),
                        "line_count": int(r["line_count"] or 0),
                        "part_start_time": "",
                        "video_url": build_bilibili_video_url(bv, pg),
                        "is_external_playable": not is_oss_bvid(bv),
                    }
                )

        for sid, parts in grouped.items():
            labels = compute_part_labels(parts)
            offset_sec = 0
            for idx, part in enumerate(parts):
                part["label"] = labels[idx]
                part["offset_sec"] = offset_sec
                offset_sec += int(part["duration_sec"] or 0)
        return grouped

    def search(self, req: SearchQuery) -> Dict[str, Any]:
        t0 = time.perf_counter()
        limit = max(1, min(200, int(req.limit)))
        offset = max(0, int(req.offset))
        ctx_n = max(0, min(10, int(req.context_lines)))
        has_q = bool(req.q and req.q.strip())

        with self.db.session() as conn:
            (
                from_sql,
                where_sql,
                params,
                fts_expr,
                fuzzy_expanded,
                use_fts,
                eff_source,
                _,
            ) = self._build_filter_sql(req, conn=conn)

            # 无关键词且未锁单场时，直接按 s.pub_date 排序命中 idx_subtitles_filter，避免对百万行做临时 B-Tree 排序
            use_index_pub_order = (
                (not use_fts) and (not req.session_id) and (not req.bvid)
            )
            if use_fts and req.sort == "relevance":
                order_sql = "ORDER BY bm25(subtitles_fts) ASC, COALESCE(ls.live_start_time, s.pub_date) DESC, s.start_sec ASC"
            elif req.session_id:
                order_sql = "ORDER BY COALESCE(m.segment_order, s.page) ASC, s.start_sec ASC, s.id ASC"
            elif use_index_pub_order and req.sort == "date_asc":
                order_sql = "ORDER BY s.pub_date ASC, s.bvid ASC, s.page ASC, s.start_sec ASC"
            elif use_index_pub_order:
                order_sql = "ORDER BY s.pub_date DESC, s.bvid DESC, s.page ASC, s.start_sec ASC"
            elif req.sort == "date_asc":
                order_sql = "ORDER BY COALESCE(ls.live_start_time, s.pub_date) ASC, COALESCE(m.segment_order, s.page) ASC, s.start_sec ASC, s.id ASC"
            else:
                order_sql = "ORDER BY COALESCE(ls.live_start_time, s.pub_date) DESC, COALESCE(m.segment_order, s.page) ASC, s.start_sec ASC, s.id ASC"

            if req.session_id:
                bare_from, bare_where, bare_params, *_ = self._build_filter_sql(
                    req, conn=conn, bare_subtitles=True
                )
                total = int(
                    conn.execute(f"SELECT COUNT(*) {bare_from} {bare_where}", bare_params).fetchone()[0]
                )
                sessions_total = 1 if total > 0 else 0
            elif (
                (not has_q)
                and (eff_source in ("", "all"))
                and (not req.bvid)
                and (req.part_page is None)
                and (not req.include_hidden)
                and int(conn.execute("SELECT COUNT(*) FROM live_sessions").fetchone()[0]) > 0
            ):
                # 无关键词全量/按成员/按日期浏览：直接从 4,200 行 videos+live_sessions 汇总计数（~2ms，避免扫 665 万行字幕）
                s_where = ["v.is_visible = 1", "v.subtitle_status = 'ok'", "v.line_count > 0"]
                s_params: List[Any] = []
                eff_scene_c = (req.scene_type or "").strip().lower()
                cleaned_ups_c = [u.strip() for u in (req.up_names or []) if u and u.strip()]
                wants_group_c = any(u in ("团播", "group") for u in cleaned_ups_c)
                member_ups_c = [u for u in cleaned_ups_c if u not in ("团播", "group")]
                if wants_group_c and member_ups_c:
                    ph = ",".join("?" for _ in member_ups_c)
                    s_where.append(
                        f"(v.scene_type = 'group' OR (v.up_name IN ({ph}) AND v.scene_type != 'group'))"
                    )
                    s_params.extend(member_ups_c)
                elif wants_group_c:
                    s_where.append("v.scene_type = 'group'")
                elif member_ups_c:
                    ph = ",".join("?" for _ in member_ups_c)
                    s_where.append(f"v.up_name IN ({ph})")
                    s_params.extend(member_ups_c)
                    if eff_scene_c == "solo":
                        s_where.append("v.scene_type != 'group'")
                    elif eff_scene_c == "group":
                        s_where.append("v.scene_type = 'group'")
                else:
                    if eff_scene_c == "solo":
                        s_where.append("v.scene_type != 'group'")
                    elif eff_scene_c == "group":
                        s_where.append("v.scene_type = 'group'")
                if req.date_from:
                    s_where.append("v.pub_date >= ?")
                    s_params.append(req.date_from.strip())
                if req.date_to:
                    s_where.append("v.pub_date <= ?")
                    s_params.append(req.date_to.strip())
                cnt_row = conn.execute(
                    f"""
                    SELECT COALESCE(SUM(v.line_count), 0),
                           COUNT(DISTINCT COALESCE(m.session_id, v.bvid))
                      FROM videos v
                      LEFT JOIN session_video_segments m ON m.bvid = v.bvid AND m.page = v.page
                     WHERE {' AND '.join(s_where)}
                    """,
                    s_params,
                ).fetchone()
                total = int(cnt_row[0])
                sessions_total = int(cnt_row[1])
            elif not use_fts and not req.bvid:
                # 有 speaker_source 过滤但无关键词时，跳过 3 张 LEFT JOIN 仅扫单表 subtitles
                bare_from, bare_where, bare_params, *_ = self._build_filter_sql(
                    req, conn=conn, bare_subtitles=True
                )
                cnt_row = conn.execute(
                    f"SELECT COUNT(*), COUNT(DISTINCT s.bvid) {bare_from} {bare_where}",
                    bare_params,
                ).fetchone()
                total = int(cnt_row[0])
                sessions_total = int(cnt_row[1])
            else:
                count_sql = f"SELECT COUNT(*), COUNT(DISTINCT COALESCE(m.session_id, s.bvid)) {from_sql} {where_sql}"
                cnt_row = conn.execute(count_sql, params).fetchone()
                total = int(cnt_row[0])
                sessions_total = int(cnt_row[1])

            data_sql = f"""
                SELECT
                    s.id,
                    s.up_name,
                    s.bvid,
                    s.page,
                    s.pub_date,
                    s.start_sec,
                    s.end_sec,
                    s.content,
                    s.scene_type,
                    s.is_visible,
                    s.source,
                    s.speaker_label,
                    s.speaker_name,
                    s.speaker_sim,
                    s.content_locked,
                    s.speaker_locked,
                    COALESCE(v.title, '') AS title,
                    COALESCE(v.part_title, '') AS part_title,
                    COALESCE(v.duration_sec, 0) AS video_duration_sec,
                    COALESCE(m.session_id, s.bvid) AS session_id,
                    COALESCE(m.segment_order, s.page) AS segment_order,
                    COALESCE(ls.session_title, v.title, '') AS session_title,
                    COALESCE(ls.live_date, s.pub_date) AS live_date,
                    COALESCE(ls.live_start_time, '') AS live_start_time,
                    COALESCE(ls.time_precision, 'date') AS time_precision,
                    COALESCE(ls.scene_type, s.scene_type) AS session_scene_type,
                    COALESCE(ls.up_name, s.up_name) AS session_up_name
                {from_sql}
                {where_sql}
                {order_sql}
                LIMIT ? OFFSET ?
            """
            rows = conn.execute(data_sql, [*params, limit, offset]).fetchall()

            parts_map = self._load_session_parts_map(
                conn, [str(r["session_id"]) for r in rows]
            )
            label_lookup: Dict[Tuple[str, str, int], str] = {}
            multi_lookup: Dict[str, bool] = {}
            for sid, plist in parts_map.items():
                bvs = {p["bvid"] for p in plist}
                multi_lookup[sid] = len(bvs) > 1
                for p in plist:
                    label_lookup[(sid, p["bvid"], int(p["page"]))] = p["label"]

            items: List[Dict[str, Any]] = []
            for r in rows:
                start_sec = float(r["start_sec"])
                end_sec = float(r["end_sec"])
                sid = str(r["session_id"])
                bv = str(r["bvid"])
                pg = int(r["page"])

                item: Dict[str, Any] = {
                    "id": int(r["id"]),
                    "up_name": r["up_name"],
                    "bvid": bv,
                    "page": pg,
                    "pub_date": r["pub_date"],
                    "start_sec": start_sec,
                    "end_sec": end_sec,
                    "start_hms": format_sec_hms(start_sec),
                    "end_hms": format_sec_hms(end_sec),
                    "start_hms_int": format_sec_hms_int(start_sec),
                    "content": r["content"],
                    "scene_type": r["scene_type"],
                    "is_visible": int(r["is_visible"]),
                    "speaker_label": str(r["speaker_label"] or "unknown"),
                    "speaker_name": str(r["speaker_name"] or ""),
                    "speaker_sim": float(r["speaker_sim"]) if r["speaker_sim"] is not None else None,
                    "content_locked": int(r["content_locked"] or 0),
                    "speaker_locked": int(r["speaker_locked"] or 0),
                    "title": r["title"],
                    "part_title": r["part_title"],
                    "session_id": sid,
                    "session_title": r["session_title"] or r["title"],
                    "session_up_name": r["session_up_name"] or r["up_name"],
                    "session_scene_type": r["session_scene_type"] or r["scene_type"],
                    "live_date": r["live_date"] or r["pub_date"],
                    "start_hm": extract_start_hm(
                        r["live_start_time"], r["time_precision"], sid
                    ),
                    "part_label": label_lookup.get((sid, bv, pg), f"P{pg}"),
                    "is_multi_bv": multi_lookup.get(sid, False),
                    "video_url": build_bilibili_video_url(bv, pg),
                    "jump_url": build_bilibili_jump_url(bv, pg, start_sec),
                    "is_external_playable": not is_oss_bvid(bv),
                    "jump_sec": max(0, int(start_sec)),
                }

                if ctx_n > 0:
                    before = conn.execute(
                        """
                        SELECT id, start_sec, end_sec, content
                          FROM subtitles
                         WHERE bvid = ? AND page = ? AND start_sec <= ? AND id != ?
                         ORDER BY start_sec DESC, id DESC
                         LIMIT ?
                        """,
                        (bv, pg, start_sec, r["id"], ctx_n),
                    ).fetchall()
                    after = conn.execute(
                        """
                        SELECT id, start_sec, end_sec, content
                          FROM subtitles
                         WHERE bvid = ? AND page = ? AND start_sec >= ? AND id != ?
                         ORDER BY start_sec ASC, id ASC
                         LIMIT ?
                        """,
                        (bv, pg, start_sec, r["id"], ctx_n),
                    ).fetchall()
                    item["context_before"] = [dict(x) for x in reversed(before)]
                    item["context_after"] = [dict(x) for x in after]

                items.append(item)

        eff_scene = (req.scene_type or "").strip().lower()
        cleaned_ups = [u.strip() for u in (req.up_names or []) if u and u.strip()]
        wants_group_union = any(u in ("团播", "group") for u in cleaned_ups)
        member_ups = [u for u in cleaned_ups if u not in ("团播", "group")]
        elapsed_ms = int((time.perf_counter() - t0) * 1000)

        return {
            "query": req.q,
            "fts_expr": fts_expr,
            "fuzzy": req.fuzzy,
            "fuzzy_expanded": fuzzy_expanded,
            "elapsed_ms": elapsed_ms,
            "totals": {
                "lines": total,
                "sessions": sessions_total,
            },
            "filters": {
                "up_names": list(req.up_names) if req.up_names else None,
                "scene_type": eff_scene or ("group" if (wants_group_union and not member_ups) else "all"),
                "date_from": req.date_from,
                "date_to": req.date_to,
                "bvid": req.bvid,
                "session_id": req.session_id,
                "part_page": req.part_page,
                "include_hidden": req.include_hidden,
                "host_only": req.host_only or eff_source == "host",
                "speaker_source": eff_source or "all",
            },
            "pagination": {
                "total": total,
                "limit": limit,
                "offset": offset,
                "page": (offset // limit) + 1 if limit > 0 else 1,
                "total_pages": ((total + limit - 1) // limit) if (total > 0 and limit > 0) else 0,
                "has_more": (offset + len(items)) < total,
            },
            "items": items,
        }

    def search_grouped(self, req: SearchQuery, *, sample_size: int = 3) -> Dict[str, Any]:
        """按直播场次聚合检索，每场返回跨时段代表性命中样例（供前端「按场次」默认视图）."""
        t0 = time.perf_counter()
        limit = max(1, min(50, int(req.limit)))
        offset = max(0, int(req.offset))
        sample_k = max(1, min(10, int(sample_size)))
        has_q = bool(req.q and req.q.strip())

        with self.db.session() as conn:
            (
                from_sql,
                where_sql,
                params,
                fts_expr,
                fuzzy_expanded,
                use_fts,
                eff_source,
                _,
            ) = self._build_filter_sql(req, conn=conn)

            can_use_fast_session_path = (
                (not has_q)
                and (eff_source in ("", "all"))
                and (not req.bvid)
                and (not req.session_id)
                and (req.part_page is None)
            )
            has_live_sessions = (
                int(conn.execute("SELECT COUNT(*) FROM live_sessions").fetchone()[0]) > 0
            )
            if can_use_fast_session_path and has_live_sessions:
                s_where = ["v.is_visible = 1", "v.subtitle_status = 'ok'", "v.line_count > 0"]
                s_params: List[Any] = []
                eff_scene = (req.scene_type or "").strip().lower()
                cleaned_ups = [u.strip() for u in (req.up_names or []) if u and u.strip()]
                wants_group = any(u in ("团播", "group") for u in cleaned_ups)
                member_ups = [u for u in cleaned_ups if u not in ("团播", "group")]
                if wants_group and member_ups:
                    ph = ",".join("?" for _ in member_ups)
                    s_where.append(
                        f"(ls.scene_type = 'group' OR (ls.up_name IN ({ph}) AND ls.scene_type != 'group'))"
                    )
                    s_params.extend(member_ups)
                elif wants_group:
                    s_where.append("ls.scene_type = 'group'")
                elif member_ups:
                    ph = ",".join("?" for _ in member_ups)
                    s_where.append(f"ls.up_name IN ({ph})")
                    s_params.extend(member_ups)
                    if eff_scene == "solo":
                        s_where.append("ls.scene_type != 'group'")
                    elif eff_scene == "group":
                        s_where.append("ls.scene_type = 'group'")
                else:
                    if eff_scene == "solo":
                        s_where.append("ls.scene_type != 'group'")
                    elif eff_scene == "group":
                        s_where.append("ls.scene_type = 'group'")
                if req.date_from:
                    s_where.append("ls.live_date >= ?")
                    s_params.append(req.date_from.strip())
                if req.date_to:
                    s_where.append("ls.live_date <= ?")
                    s_params.append(req.date_to.strip())

                s_order = (
                    "ORDER BY ls.live_date ASC, ls.live_start_time ASC"
                    if req.sort == "date_asc"
                    else (
                        "ORDER BY hit_count DESC, ls.live_date DESC, ls.live_start_time DESC"
                        if req.sort == "hits_desc"
                        else "ORDER BY ls.live_date DESC, ls.live_start_time DESC"
                    )
                )
                all_groups = [
                    dict(r)
                    for r in conn.execute(
                        f"""
                        SELECT ls.session_id AS sid,
                               ls.up_name AS up_name,
                               ls.live_date AS live_date,
                               ls.live_start_time AS live_start_time,
                               ls.time_precision AS time_precision,
                               ls.session_title AS session_title,
                               ls.scene_type AS scene_type,
                               SUM(v.line_count) AS hit_count
                          FROM live_sessions ls
                          JOIN session_video_segments m ON m.session_id = ls.session_id
                          JOIN videos v ON v.bvid = m.bvid AND v.page = m.page
                         WHERE {' AND '.join(s_where)}
                         GROUP BY ls.session_id
                         {s_order}
                        """,
                        s_params,
                    ).fetchall()
                ]
            elif not use_fts and has_live_sessions:
                # 无关键词但含 speaker_source / bvid 过滤：先在纯 subtitles 表按 (bvid, page) 聚合，
                # 避免在百万行上做 3 张 LEFT JOIN；再于内存中按 session_video_segments 归并到场次
                bare_from, bare_where, bare_params, *_ = self._build_filter_sql(
                    req, conn=conn, bare_subtitles=True
                )
                bp_rows = conn.execute(
                    f"""
                    SELECT s.bvid, s.page, COUNT(*) AS cnt,
                           MAX(s.up_name) AS up_name,
                           MAX(s.pub_date) AS pub_date,
                           MAX(s.scene_type) AS scene_type
                    {bare_from}
                    {bare_where}
                     GROUP BY s.bvid, s.page
                    """,
                    bare_params,
                ).fetchall()
                seg_meta: Dict[Tuple[str, int], Dict[str, Any]] = {}
                for sr in conn.execute(
                    """
                    SELECT m.bvid, m.page, ls.session_id, ls.up_name, ls.live_date,
                           ls.live_start_time, ls.time_precision, ls.session_title, ls.scene_type
                      FROM session_video_segments m
                      JOIN live_sessions ls ON ls.session_id = m.session_id
                    """
                ).fetchall():
                    seg_meta[(str(sr["bvid"]), int(sr["page"]))] = dict(sr)
                rolled: Dict[str, Dict[str, Any]] = {}
                for br in bp_rows:
                    key = (str(br["bvid"]), int(br["page"]))
                    sm = seg_meta.get(key)
                    sid = str(sm["session_id"]) if sm else str(br["bvid"])
                    if sid not in rolled:
                        rolled[sid] = {
                            "sid": sid,
                            "up_name": str(sm["up_name"]) if sm else str(br["up_name"]),
                            "live_date": str(sm["live_date"]) if sm else str(br["pub_date"]),
                            "live_start_time": (
                                str(sm["live_start_time"])
                                if sm
                                else f"{br['pub_date']} 00:00:00"
                            ),
                            "time_precision": str(sm["time_precision"]) if sm else "date",
                            "session_title": str(sm["session_title"]) if sm else str(br["bvid"]),
                            "scene_type": str(sm["scene_type"]) if sm else str(br["scene_type"] or "solo"),
                            "hit_count": 0,
                        }
                    rolled[sid]["hit_count"] += int(br["cnt"])
                all_groups = list(rolled.values())
                if req.sort == "date_asc":
                    all_groups.sort(key=lambda x: (x["live_start_time"], x["sid"]))
                elif req.sort == "hits_desc":
                    all_groups.sort(
                        key=lambda x: (x["hit_count"], x["live_start_time"], x["sid"]),
                        reverse=True,
                    )
                else:
                    all_groups.sort(
                        key=lambda x: (x["live_start_time"], x["sid"]), reverse=True
                    )
            else:
                g_order = (
                    "ORDER BY sort_time ASC, sid ASC"
                    if req.sort == "date_asc"
                    else (
                        "ORDER BY hit_count DESC, sort_time DESC, sid DESC"
                        if req.sort == "hits_desc"
                        else "ORDER BY sort_time DESC, sid DESC"
                    )
                )
                all_groups = [
                    dict(r)
                    for r in conn.execute(
                        f"""
                        SELECT COALESCE(m.session_id, s.bvid) AS sid,
                               COALESCE(MAX(ls.up_name), MAX(s.up_name)) AS up_name,
                               COALESCE(MAX(ls.live_date), MAX(s.pub_date)) AS live_date,
                               COALESCE(MAX(ls.live_start_time), MAX(s.pub_date) || ' 00:00:00') AS live_start_time,
                               COALESCE(MAX(ls.time_precision), 'date') AS time_precision,
                               COALESCE(MAX(ls.session_title), MAX(v.title), '') AS session_title,
                               COALESCE(MAX(ls.scene_type), MAX(s.scene_type), 'solo') AS scene_type,
                               COUNT(*) AS hit_count,
                               COALESCE(MAX(ls.live_start_time), MAX(s.pub_date) || ' 00:00:00') AS sort_time
                        {from_sql}
                        {where_sql}
                         GROUP BY sid
                         {g_order}
                        """,
                        params,
                    ).fetchall()
                ]

            total_sessions = len(all_groups)
            total_lines = sum(int(r["hit_count"]) for r in all_groups)
            page_groups = all_groups[offset : offset + limit]
            page_sids = [str(r["sid"]) for r in page_groups]
            parts_map = self._load_session_parts_map(conn, page_sids)

            groups_out: List[Dict[str, Any]] = []
            for gr in page_groups:
                sid = str(gr["sid"])
                parts = parts_map.get(sid, [])
                offset_lookup = {
                    (p["bvid"], int(p["page"])): int(p.get("offset_sec", 0))
                    for p in parts
                }
                order_lookup = {
                    (p["bvid"], int(p["page"])): int(p.get("segment_order", p["page"]))
                    for p in parts
                }
                label_lookup = {
                    (p["bvid"], int(p["page"])): p["label"] for p in parts
                }
                is_multi_bv = len({p["bvid"] for p in parts}) > 1

                # 为当前场次挑选最多 sample_k 条跨时段代表性命中（首、时间中点、尾）
                # 统一走单场显式 (bvid, page) 索引 + EXISTS FTS5 探查，杜绝全库重复扫描
                sub_req = SearchQuery(
                    q=req.q,
                    up_names=req.up_names,
                    scene_type=req.scene_type,
                    date_from=req.date_from,
                    date_to=req.date_to,
                    bvid=req.bvid,
                    session_id=sid,
                    part_page=req.part_page,
                    include_hidden=req.include_hidden,
                    host_only=req.host_only,
                    speaker_source=req.speaker_source,
                    fuzzy=req.fuzzy,
                    sort="date_asc",
                )
                sub_from, sub_where, sub_params, *_ = self._build_filter_sql(
                    sub_req, conn=conn, prefer_exists_fts=True, bare_subtitles=True
                )
                cand_rows = conn.execute(
                    f"""
                    SELECT s.id, s.bvid, s.page, s.start_sec
                    {sub_from}
                    {sub_where}
                    """,
                    sub_params,
                ).fetchall()
                cand_rows.sort(
                    key=lambda x: (
                        order_lookup.get((str(x["bvid"]), int(x["page"])), int(x["page"])),
                        float(x["start_sec"]),
                        int(x["id"]),
                    )
                )

                if len(cand_rows) <= sample_k:
                    picked_ids = [int(x["id"]) for x in cand_rows]
                elif sample_k == 3:
                    a = cand_rows[0]
                    b = cand_rows[-1]
                    t_a = offset_lookup.get((a["bvid"], int(a["page"])), 0) + float(a["start_sec"])
                    t_b = offset_lookup.get((b["bvid"], int(b["page"])), 0) + float(b["start_sec"])
                    mid_target = (t_a + t_b) / 2.0
                    best_mid = cand_rows[1]
                    best_dist = abs(
                        (offset_lookup.get((best_mid["bvid"], int(best_mid["page"])), 0) + float(best_mid["start_sec"]))
                        - mid_target
                    )
                    for cand in cand_rows[2:-1]:
                        dist = abs(
                            (offset_lookup.get((cand["bvid"], int(cand["page"])), 0) + float(cand["start_sec"]))
                            - mid_target
                        )
                        if dist < best_dist:
                            best_dist = dist
                            best_mid = cand
                    picked_ids = [int(a["id"]), int(best_mid["id"]), int(b["id"])]
                else:
                    step = (len(cand_rows) - 1) / float(sample_k - 1)
                    picked_ids = [int(cand_rows[round(i * step)]["id"]) for i in range(sample_k)]

                samples: List[Dict[str, Any]] = []
                if picked_ids:
                    id_ph = ",".join("?" for _ in picked_ids)
                    line_rows = conn.execute(
                        f"""
                        SELECT s.id, s.up_name, s.bvid, s.page, s.pub_date,
                               s.start_sec, s.end_sec, s.content, s.scene_type,
                               s.speaker_label, s.speaker_name, s.speaker_sim
                          FROM subtitles s
                         WHERE s.id IN ({id_ph})
                        """,
                        picked_ids,
                    ).fetchall()
                    by_id = {int(r["id"]): r for r in line_rows}
                    for pid in picked_ids:
                        r = by_id.get(pid)
                        if not r:
                            continue
                        st = float(r["start_sec"])
                        ed = float(r["end_sec"])
                        bv = str(r["bvid"])
                        pg = int(r["page"])
                        samples.append(
                            {
                                "id": int(r["id"]),
                                "up_name": r["up_name"],
                                "bvid": bv,
                                "page": pg,
                                "part_label": label_lookup.get((bv, pg), f"P{pg}"),
                                "is_multi_bv": is_multi_bv,
                                "start_sec": st,
                                "end_sec": ed,
                                "start_hms": format_sec_hms(st),
                                "start_hms_int": format_sec_hms_int(st),
                                "content": r["content"],
                                "speaker_label": str(r["speaker_label"] or "unknown"),
                                "speaker_name": str(r["speaker_name"] or ""),
                                "jump_url": build_bilibili_jump_url(bv, pg, st),
                                "is_external_playable": not is_oss_bvid(bv),
                                "jump_sec": max(0, int(st)),
                            }
                        )

                first_part = parts[0] if parts else None
                first_bv = first_part["bvid"] if first_part else (samples[0]["bvid"] if samples else sid)
                first_pg = int(first_part["page"]) if first_part else 1
                groups_out.append(
                    {
                        "session_id": sid,
                        "up_name": str(gr["up_name"]),
                        "live_date": str(gr["live_date"]),
                        "start_hm": extract_start_hm(
                            str(gr["live_start_time"]), str(gr["time_precision"]), sid
                        ),
                        "time_precision": str(gr["time_precision"]),
                        "session_title": str(gr["session_title"] or first_bv),
                        "scene_type": str(gr["scene_type"] or "solo"),
                        "hit_count": int(gr["hit_count"]),
                        "bvid": first_bv,
                        "page": first_pg,
                        "video_url": build_bilibili_video_url(first_bv, first_pg),
                        "is_external_playable": not is_oss_bvid(first_bv),
                        "is_multi_bv": is_multi_bv,
                        "parts": parts,
                        "samples": samples,
                    }
                )

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "query": req.q,
            "fts_expr": fts_expr,
            "fuzzy": req.fuzzy,
            "fuzzy_expanded": fuzzy_expanded,
            "elapsed_ms": elapsed_ms,
            "totals": {
                "lines": total_lines,
                "sessions": total_sessions,
            },
            "pagination": {
                "total": total_sessions,
                "limit": limit,
                "offset": offset,
                "page": (offset // limit) + 1 if limit > 0 else 1,
                "total_pages": ((total_sessions + limit - 1) // limit)
                if (total_sessions > 0 and limit > 0)
                else 0,
                "has_more": (offset + len(groups_out)) < total_sessions,
            },
            "groups": groups_out,
        }

    def list_sessions(
        self,
        *,
        up_name: Optional[str] = None,
        q: Optional[str] = None,
        scene_type: Optional[str] = None,
        limit: int = 32,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """按开播时间倒序列出已入库直播场次（供首页「最近直播」与场次目录检索使用）."""
        lim = max(1, min(200, int(limit)))
        off = max(0, int(offset))
        clauses = ["v.is_visible = 1", "v.subtitle_status = 'ok'", "v.line_count > 0"]
        params: List[Any] = []

        if up_name and up_name.strip():
            up = up_name.strip()
            if up in ("团播", "group"):
                clauses.append("ls.scene_type = 'group'")
            else:
                clauses.append("ls.up_name = ?")
                params.append(up)

        if scene_type and scene_type.strip() in ("solo", "group"):
            clauses.append("ls.scene_type = ?")
            params.append(scene_type.strip())

        if q and q.strip():
            for word in q.strip().split():
                if word == "团播":
                    clauses.append("ls.scene_type = 'group'")
                else:
                    like = f"%{word}%"
                    clauses.append(
                        "(ls.session_title LIKE ? OR ls.live_date LIKE ? OR ls.up_name LIKE ?)"
                    )
                    params.extend([like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}"
        with self.db.session() as conn:
            total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) FROM (
                        SELECT ls.session_id
                          FROM live_sessions ls
                          JOIN session_video_segments m ON m.session_id = ls.session_id
                          JOIN videos v ON v.bvid = m.bvid AND v.page = m.page
                        {where_sql}
                         GROUP BY ls.session_id
                    )
                    """,
                    params,
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT ls.session_id, ls.up_name, ls.live_date, ls.live_start_time,
                       ls.time_precision, ls.session_title, ls.scene_type,
                       COUNT(*) AS part_count,
                       SUM(COALESCE(v.duration_sec, 0)) AS total_duration_sec,
                       SUM(COALESCE(v.line_count, 0)) AS total_lines
                  FROM live_sessions ls
                  JOIN session_video_segments m ON m.session_id = ls.session_id
                  JOIN videos v ON v.bvid = m.bvid AND v.page = m.page
                {where_sql}
                 GROUP BY ls.session_id
                 ORDER BY ls.live_date DESC, ls.live_start_time DESC, ls.session_id DESC
                 LIMIT ? OFFSET ?
                """,
                [*params, lim, off],
            ).fetchall()

            parts_map = self._load_session_parts_map(
                conn, [str(r["session_id"]) for r in rows]
            )

        items: List[Dict[str, Any]] = []
        for r in rows:
            sid = str(r["session_id"])
            parts = parts_map.get(sid, [])
            first = parts[0] if parts else None
            bv = first["bvid"] if first else ""
            pg = int(first["page"]) if first else 1
            items.append(
                {
                    "session_id": sid,
                    "up_name": str(r["up_name"]),
                    "live_date": str(r["live_date"]),
                    "live_start_time": str(r["live_start_time"]),
                    "start_hm": extract_start_hm(
                        str(r["live_start_time"]), str(r["time_precision"]), sid
                    ),
                    "time_precision": str(r["time_precision"]),
                    "session_title": str(r["session_title"]),
                    "scene_type": str(r["scene_type"] or "solo"),
                    "part_count": int(r["part_count"]),
                    "total_duration_sec": int(r["total_duration_sec"] or 0),
                    "total_lines": int(r["total_lines"] or 0),
                    "bvid": bv,
                    "page": pg,
                    "video_url": build_bilibili_video_url(bv, pg) if bv else "",
                    "is_external_playable": bool(bv) and (not is_oss_bvid(bv)),
                    "parts": parts,
                }
            )
        return {"total": total, "limit": lim, "offset": off, "items": items}

    def get_session_catalog(self) -> Dict[str, Any]:
        """返回全量可见直播场次的轻量紧凑目录，供前端筛选弹窗 0ms 本地联想."""
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT ls.session_id,
                       ls.live_date,
                       ls.up_name,
                       ls.scene_type,
                       ls.session_title,
                       ls.live_start_time,
                       ls.time_precision,
                       MIN(CASE WHEN m.segment_order = 1 THEN m.bvid END) AS first_bvid,
                       MIN(m.bvid) AS any_bvid,
                       MIN(CASE WHEN m.segment_order = 1 THEN m.page END) AS first_page
                  FROM live_sessions ls
                  JOIN session_video_segments m ON m.session_id = ls.session_id
                  JOIN videos v ON v.bvid = m.bvid AND v.page = m.page
                 WHERE v.is_visible = 1
                   AND v.subtitle_status = 'ok'
                   AND v.line_count > 0
                 GROUP BY ls.session_id
                 ORDER BY ls.live_date DESC, ls.live_start_time DESC, ls.session_id DESC
                """
            ).fetchall()

        # Compact tuple layout: [id, date, up_name, is_group(0/1), title, bvid, start_hm, page]
        compact: List[List[Any]] = []
        for r in rows:
            sid = str(r["session_id"])
            bv = str(r["first_bvid"] or r["any_bvid"] or "")
            pg = int(r["first_page"] or 1)
            compact.append(
                [
                    sid,
                    str(r["live_date"]),
                    str(r["up_name"]),
                    1 if str(r["scene_type"]) == "group" else 0,
                    str(r["session_title"]),
                    bv,
                    extract_start_hm(str(r["live_start_time"]), str(r["time_precision"]), sid),
                    pg,
                ]
            )
        return {"total": len(compact), "items": compact}

    def get_session_detail(self, session_id: str) -> Optional[Dict[str, Any]]:
        """获取单场直播元信息与全部有序分段（供全场时间轴模式展示）."""
        sid = session_id.strip()
        if not sid:
            return None
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT ls.session_id, ls.up_name, ls.live_date, ls.live_start_time,
                       ls.time_precision, ls.session_title, ls.scene_type,
                       SUM(COALESCE(v.duration_sec, 0)) AS total_duration_sec,
                       SUM(COALESCE(v.line_count, 0)) AS total_lines
                  FROM live_sessions ls
                  JOIN session_video_segments m ON m.session_id = ls.session_id
                  JOIN videos v ON v.bvid = m.bvid AND v.page = m.page
                 WHERE ls.session_id = ? AND v.is_visible = 1
                 GROUP BY ls.session_id
                """,
                (sid,),
            ).fetchone()
            if row:
                parts = self._load_session_parts_map(conn, [sid]).get(sid, [])
                first = parts[0] if parts else None
                bv = first["bvid"] if first else ""
                pg = int(first["page"]) if first else 1
                return {
                    "session_id": sid,
                    "up_name": str(row["up_name"]),
                    "live_date": str(row["live_date"]),
                    "start_hm": extract_start_hm(
                        str(row["live_start_time"]), str(row["time_precision"]), sid
                    ),
                    "time_precision": str(row["time_precision"]),
                    "session_title": str(row["session_title"]),
                    "scene_type": str(row["scene_type"] or "solo"),
                    "total_duration_sec": int(row["total_duration_sec"] or 0),
                    "total_lines": int(row["total_lines"] or 0),
                    "bvid": bv,
                    "page": pg,
                    "video_url": build_bilibili_video_url(bv, pg) if bv else "",
                    "is_external_playable": bool(bv) and (not is_oss_bvid(bv)),
                    "is_multi_bv": len({p["bvid"] for p in parts}) > 1,
                    "parts": parts,
                }

            # Fallback: allow direct bvid lookup if live_sessions row absent
            v_rows = conn.execute(
                """
                SELECT bvid, page, up_name, title, pub_date, duration_sec, line_count, scene_type
                  FROM videos
                 WHERE bvid = ? AND is_visible = 1
                 ORDER BY page ASC
                """,
                (sid,),
            ).fetchall()
            if not v_rows:
                return None
            parts = self._load_session_parts_map(conn, [sid]).get(sid, [])
            r0 = v_rows[0]
            return {
                "session_id": sid,
                "up_name": str(r0["up_name"]),
                "live_date": str(r0["pub_date"]),
                "start_hm": "",
                "time_precision": "date",
                "session_title": str(r0["title"]),
                "scene_type": str(r0["scene_type"] or "solo"),
                "total_duration_sec": sum(int(x["duration_sec"] or 0) for x in v_rows),
                "total_lines": sum(int(x["line_count"] or 0) for x in v_rows),
                "bvid": sid,
                "page": int(r0["page"]),
                "video_url": build_bilibili_video_url(sid, int(r0["page"])),
                "is_external_playable": not is_oss_bvid(sid),
                "is_multi_bv": False,
                "parts": parts,
            }

    def export_csv_chunks(
        self, req: SearchQuery, *, max_rows: int = 50000
    ) -> Tuple[int, bool, Iterator[bytes]]:
        """生成当前检索条件下的 UTF-8 BOM RFC-4180 CSV 流（最多导出 max_rows 条以保护服务内存）."""
        cap = max(1, min(100000, int(max_rows)))
        with self.db.session() as conn:
            (
                from_sql,
                where_sql,
                params,
                _,
                _,
                use_fts,
                _,
                _,
            ) = self._build_filter_sql(req, conn=conn)
            bare_from, bare_where, bare_params, *_ = self._build_filter_sql(
                req, conn=conn, bare_subtitles=True
            )
            total = int(
                conn.execute(f"SELECT COUNT(*) {bare_from} {bare_where}", bare_params).fetchone()[0]
            )

        use_index_pub_order = (
            (not use_fts) and (not req.session_id) and (not req.bvid)
        )
        if use_fts and req.sort == "relevance":
            order_sql = "ORDER BY bm25(subtitles_fts) ASC, COALESCE(ls.live_start_time, s.pub_date) DESC, s.start_sec ASC"
        elif req.session_id:
            order_sql = "ORDER BY COALESCE(m.segment_order, s.page) ASC, s.start_sec ASC, s.id ASC"
        elif use_index_pub_order and req.sort == "date_asc":
            order_sql = "ORDER BY s.pub_date ASC, s.bvid ASC, s.page ASC, s.start_sec ASC"
        elif use_index_pub_order:
            order_sql = "ORDER BY s.pub_date DESC, s.bvid DESC, s.page ASC, s.start_sec ASC"
        elif req.sort == "date_asc":
            order_sql = "ORDER BY COALESCE(ls.live_start_time, s.pub_date) ASC, COALESCE(m.segment_order, s.page) ASC, s.start_sec ASC, s.id ASC"
        else:
            order_sql = "ORDER BY COALESCE(ls.live_start_time, s.pub_date) DESC, COALESCE(m.segment_order, s.page) ASC, s.start_sec ASC, s.id ASC"

        data_sql = f"""
            SELECT
                s.up_name,
                s.bvid,
                s.page,
                s.pub_date,
                s.start_sec,
                s.content,
                s.speaker_label,
                s.speaker_name,
                COALESCE(v.title, '') AS title,
                COALESCE(m.session_id, s.bvid) AS session_id,
                COALESCE(ls.session_title, v.title, '') AS session_title,
                COALESCE(ls.up_name, s.up_name) AS session_up_name,
                COALESCE(ls.scene_type, s.scene_type) AS session_scene_type,
                COALESCE(ls.live_date, s.pub_date) AS live_date,
                COALESCE(ls.live_start_time, '') AS live_start_time,
                COALESCE(ls.time_precision, 'date') AS time_precision
            {from_sql}
            {where_sql}
            {order_sql}
            LIMIT ?
        """
        truncated = total > cap

        def _gen() -> Iterator[bytes]:
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\r\n")
            buf.write("\ufeff")
            writer.writerow(
                [
                    "序号",
                    "直播场次",
                    "主播",
                    "直播时间",
                    "分段/分P",
                    "时间戳",
                    "发言人",
                    "字幕内容",
                    "B站跳转链接",
                ]
            )
            yield buf.getvalue().encode("utf-8")
            buf.seek(0)
            buf.truncate(0)

            with self.db.session() as conn:
                # 预加载所有可见场次的分 P 标签映射（仅 ~4,200 行，< 5ms）
                all_sids = [
                    str(x[0])
                    for x in conn.execute(
                        "SELECT DISTINCT session_id FROM session_video_segments"
                    ).fetchall()
                ]
                parts_map = self._load_session_parts_map(conn, all_sids)
                label_lookup: Dict[Tuple[str, str, int], str] = {}
                for sid_k, plist in parts_map.items():
                    for p in plist:
                        label_lookup[(sid_k, p["bvid"], int(p["page"]))] = p["label"]

                cur = conn.execute(data_sql, [*params, cap])
                idx = 0
                batch_sz = 500
                while True:
                    rows = cur.fetchmany(batch_sz)
                    if not rows:
                        break
                    for r in rows:
                        idx += 1
                        sid = str(r["session_id"])
                        bv = str(r["bvid"])
                        pg = int(r["page"])
                        st = float(r["start_sec"])
                        host = str(r["session_up_name"] or r["up_name"])
                        if str(r["session_scene_type"]) == "group":
                            host = f"{host}（团播）"
                        start_hm = extract_start_hm(
                            str(r["live_start_time"]), str(r["time_precision"]), sid
                        )
                        live_time = f"{r['live_date']} {start_hm or '时间未录'}"
                        part_label = label_lookup.get((sid, bv, pg), f"P{pg}")
                        spk = format_speaker_export_label(
                            str(r["speaker_label"]), str(r["speaker_name"]), str(r["up_name"])
                        )
                        writer.writerow(
                            [
                                idx,
                                str(r["session_title"] or r["title"]),
                                host,
                                live_time,
                                part_label,
                                format_sec_hms_int(st),
                                spk,
                                str(r["content"]),
                                build_bilibili_jump_url(bv, pg, st),
                            ]
                        )
                    yield buf.getvalue().encode("utf-8")
                    buf.seek(0)
                    buf.truncate(0)

        return total, truncated, _gen()

    def list_videos(
        self,
        *,
        up_name: Optional[str] = None,
        status: Optional[str] = None,
        include_hidden: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        clauses: List[str] = []
        params: List[Any] = []
        if not include_hidden:
            clauses.append("is_visible = 1")
        if up_name:
            clauses.append("up_name = ?")
            params.append(up_name.strip())
        if status:
            clauses.append("subtitle_status = ?")
            params.append(status.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self.db.session() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM videos {where_sql}", params).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT bvid, page, up_name, title, part_title, pub_date,
                       duration_sec, subtitle_lan, subtitle_status, line_count,
                       voiceprint_status, is_visible
                  FROM videos
                {where_sql}
                 ORDER BY pub_date DESC, bvid DESC, page ASC
                 LIMIT ? OFFSET ?
                """,
                [*params, max(1, min(200, limit)), max(0, offset)],
            ).fetchall()
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [
                {
                    **dict(r),
                    "video_url": build_bilibili_video_url(str(r["bvid"]), int(r["page"])),
                    "is_external_playable": not is_oss_bvid(str(r["bvid"])),
                }
                for r in rows
            ],
        }

    def get_subtitle_window(
        self,
        bvid: str,
        page: int = 1,
        *,
        start_sec: Optional[float] = None,
        end_sec: Optional[float] = None,
        limit: int = 200,
    ) -> Dict[str, Any]:
        """读取指定视频时间窗口内的连续字幕（供剪辑师微调切片入出点）."""
        clauses = ["bvid = ?", "page = ?"]
        params: List[Any] = [bvid, page]
        if start_sec is not None:
            clauses.append("end_sec >= ?")
            params.append(float(start_sec))
        if end_sec is not None:
            clauses.append("start_sec <= ?")
            params.append(float(end_sec))

        with self.db.session() as conn:
            vid = conn.execute(
                "SELECT bvid, page, up_name, title, part_title, pub_date, duration_sec, scene_type "
                "FROM videos WHERE bvid = ? AND page = ?",
                (bvid, page),
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT id, start_sec, end_sec, content, scene_type, is_visible,
                       speaker_label, speaker_name, speaker_sim,
                       content_locked, speaker_locked
                  FROM subtitles
                 WHERE {' AND '.join(clauses)}
                 ORDER BY start_sec ASC, id ASC
                 LIMIT ?
                """,
                [*params, max(1, min(15000, limit))],
            ).fetchall()

        return {
            "video": {
                **(dict(vid) if vid else {"bvid": bvid, "page": page}),
                "video_url": build_bilibili_video_url(bvid, page),
                "is_external_playable": not is_oss_bvid(bvid),
            },
            "count": len(rows),
            "items": [dict(r) for r in rows],
        }
