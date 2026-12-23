"""关键词检索与上下文浏览服务（基于 SQLite FTS5 + 复合过滤索引）."""

from __future__ import annotations

import csv
import heapq
import io
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import batched, chain
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, cast

from .db import CorpusDB, PART_METADATA_SQL, hidden_line_counts
from .normalizer import build_fuzzy_fts_query
from .oss_bridge import is_oss_bvid
from .search_index import MASKS, VISIBLE, IndexCache, SearchIndex, read_connection, source_count


class SearchTimeoutError(RuntimeError):
    """只读检索超过 SQLite progress handler 熔断时限."""


class SearchQueryError(ValueError):
    """检索条件无效或包含无法走全文索引的宽泛纯符号查询."""


def _escape_like(value: str) -> str:
    """转义 SQLite LIKE 通配符（配合 ESCAPE '!' 使用）."""
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


_DEFAULT_SEARCH_TIMEOUT_SEC = 15.0
_DEFAULT_EXPORT_TIMEOUT_SEC = 45.0
_PROGRESS_HANDLER_STEP = 10_000
_monotonic = time.monotonic


def _read_timeout_env(env_key: str, default: float) -> float:
    raw = os.getenv(env_key, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@contextmanager
def _query_timeout(
    conn: sqlite3.Connection,
    timeout_sec: float,
    *,
    step: Optional[int] = None,
) -> Iterator[Optional[float]]:
    """为只读 SQLite 查询附加 progress handler，防止慢查询在 HTTP 断开后继续占死 CPU."""
    if timeout_sec <= 0:
        yield None
        return
    eff_step = max(1, int(_PROGRESS_HANDLER_STEP if step is None else step))
    deadline = _monotonic() + timeout_sec
    timed_out = False

    def _check_timeout() -> int:
        nonlocal timed_out
        if _monotonic() >= deadline:
            timed_out = True
            return 1
        return 0

    conn.set_progress_handler(_check_timeout, eff_step)
    try:
        yield deadline
    except sqlite3.OperationalError as exc:
        if timed_out or "interrupted" in str(exc).lower():
            raise SearchTimeoutError(
                "检索超时，请尝试更精确的关键词或缩小日期、主播范围"
            ) from exc
        raise
    finally:
        try:
            conn.set_progress_handler(None, 0)
        except sqlite3.Error:
            pass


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


_PART_LIMIT = 32
_HIT_LIMIT = 10_000
_PartKey = Tuple[str, int]
_Hit = Tuple[float, int]  # start_sec, id


def _matching_parts(conn: Any, req: SearchQuery) -> Dict[_PartKey, Any]:
    """只筛选小型分 P 表。按场次排序，场内始终按播放顺序。"""
    sql = PART_METADATA_SQL
    where = []
    args: List[Any] = []
    if not req.include_hidden:
        where.extend(["is_visible = 1", "subtitle_status = 'ok'"])
    if req.session_id:
        sid = req.session_id.strip()
        if conn.execute("SELECT 1 FROM live_sessions WHERE session_id = ?", (sid,)).fetchone():
            sql += " WHERE m.session_id = ?"
        else:
            sql += " WHERE v.bvid = ? AND ls.session_id IS NULL"
        args.append(sid)
    for field, value in (("bvid = ?", req.bvid), ("live_date >= ?", req.date_from),
                         ("live_date <= ?", req.date_to)):
        if value:
            where.append(field)
            args.append(value.strip())
    if req.part_page and int(req.part_page) > 0:
        where.append("page = ?")
        args.append(int(req.part_page))

    names = {n.strip() for n in req.up_names or [] if n and n.strip()}
    group = bool(names & {"团播", "group"})
    names -= {"团播", "group"}
    union = ["scene_type = 'group'"] if group else []
    if names:
        union.append(f"up_name IN ({','.join('?' for _ in names)})")
        args.extend(names)
    if union:
        where.append("(" + " OR ".join(union) + ")")
    scene = (req.scene_type or "").strip().lower()
    if not group and scene in ("solo", "group"):
        where.append("scene_type = 'group'" if scene == "group" else "scene_type != 'group'")

    direction = "ASC" if req.sort == "date_asc" else "DESC"
    order = f"live_date {direction}, live_start_time {direction}, sid {direction}, "
    if req.session_id:
        order = ""
    query = (
        f"SELECT * FROM ({sql}) WHERE {' AND '.join(where) or '1'} "
        f"ORDER BY {order}segment_order, page, bvid"
    )
    return {(r["bvid"], r["page"]): r for r in conn.execute(query, args)}


class _SearchPlan:
    """在同一次读事务内共享分 P 计数、低频命中和页面范围读取。"""

    def __init__(self, conn: Any, req: SearchQuery, *, rank_limit: int = 0,
                 index: Optional[SearchIndex] = None, deadline: Optional[float] = None):
        self.conn = conn
        self.index = index
        self.deadline = deadline
        self.sort = req.sort
        self.include_hidden = req.include_hidden
        self.parts = _matching_parts(conn, req)
        self.expr, self.expanded = build_fuzzy_fts_query(req.q, fuzzy=req.fuzzy)
        self.source = (req.speaker_source or "").strip().lower() or ("host" if req.host_only else "all")
        self.filters = "" if req.include_hidden else " AND s.is_visible = 1"
        self.filters += {
            "host": " AND s.speaker_label != 'external'",
            "host_verified": " AND s.speaker_label IN ('host', 'mixed')",
            "external": " AND s.speaker_label = 'external'",
            "unknown": " AND s.speaker_label = 'unknown'",
        }.get(self.source, "")
        self.params = []
        self.symbol_only = bool(not self.expr and req.q.strip())
        if self.symbol_only:
            self.filters += " AND s.content LIKE ? ESCAPE '!'"
            self.params.append(f"%{_escape_like(req.q.strip())}%")

        self.counts: Dict[_PartKey, int] = {}
        self.hits: Optional[Dict[_PartKey, List[_Hit]]] = None
        self.ranked: Optional[List[int]] = None
        if self.parts:
            scoped = bool(req.bvid or req.session_id) or len(self.parts) <= _PART_LIMIT
            if self.symbol_only and not scoped:
                raise SearchQueryError(
                    "全库检索需包含至少一个中文、英文或数字字符；纯标点或符号请先选定单场直播或缩小日期范围后再搜"
                )
            rank_k = rank_limit if req.sort == "relevance" else 0
            if (self.expr and index and not scoped
                    and self.source in MASKS and (self.source == "all" or index.blocks is not None)):
                self._scan_index(index, rank_k)
            elif self.expr:
                self._scan_fts(scoped, rank_k)
            elif not self.params and index and index.counts is not None and self.source in MASKS:
                for key in self.parts:
                    if key in index.counts:
                        self.counts[key] = source_count(index.counts[key], self.source, req.include_hidden)
            elif not scoped and not self.params and self.source == "all":
                hidden = {} if req.include_hidden else hidden_line_counts(conn)
                for key, part in self.parts.items():
                    self.counts[key] = max(0, part["line_count"] - hidden.get(key, 0))
            else:
                for key in self.parts:
                    self.counts[key] = conn.execute(
                        "SELECT COUNT(*) FROM subtitles s INDEXED BY idx_subtitles_bvid_page_start "
                        "WHERE s.bvid = ? AND s.page = ?" + self.filters, (*key, *self.params),
                    ).fetchone()[0]

        self.groups: Dict[str, List[_PartKey]] = {}
        for key, part in self.parts.items():
            if self.counts.get(key):
                self.groups.setdefault(part["sid"], []).append(key)
        self.total = sum(self.counts.values())

    def _fts_rows(self, key: Optional[_PartKey], rank: bool = False) -> Iterator[Any]:
        fields = "s.bvid, s.page, s.start_sec, s.id"
        if rank:
            fields += ", bm25(subtitles_fts)"
        sql = (f"SELECT {fields} FROM subtitles_fts f CROSS JOIN subtitles s ON s.id = f.rowid "
               "WHERE subtitles_fts MATCH ?")
        args = [self.expr]
        if key is not None:
            if self.index:
                for low, high in self.index.by_part.get(key, ()):
                    yield from self.conn.execute(
                        sql + " AND f.rowid BETWEEN ? AND ?" + self.filters, (*args, low, high),
                    )
                return
            low, high = self.conn.execute(
                "SELECT MIN(id), MAX(id) FROM subtitles INDEXED BY idx_subtitles_bvid_page_start "
                "WHERE bvid = ? AND page = ?", key,
            ).fetchone()
            if low is None:
                return
            # 人工重分句会插入新 id，范围内可能穿插其他分 P，必须复核归属。
            sql += " AND f.rowid BETWEEN ? AND ? AND s.bvid = ? AND s.page = ?"
            args.extend((low, high, *key))
        yield from self.conn.execute(sql + self.filters, args)

    def _scan_index(self, index: SearchIndex, rank_limit: int = 0) -> None:
        if rank_limit > 0:
            rows = self.conn.execute(
                "SELECT rowid, bm25(subtitles_fts) FROM subtitles_fts "
                "WHERE subtitles_fts MATCH ? ORDER BY rowid",
                (self.expr,),
            )
            rows.row_factory = None
            order = {key: n for n, key in enumerate(self.parts)}
            spans = iter(index.spans)
            blocks = index.blocks
            mask = MASKS[self.source]
            end = None
            allowed = False
            low = 0
            key: _PartKey = ("", 0)
            part_ord = 0
            partial = set()
            # 维护容量为 rank_limit 的最小堆（取反后堆顶即当前最差候选），零主表回表。
            top: List[Tuple[float, int, int]] = []
            for n, (line_id, score) in enumerate(rows):
                if n % 4096 == 0 and self.deadline is not None and _monotonic() >= self.deadline:
                    raise SearchTimeoutError("检索超时，请尝试更精确的关键词或缩小日期、主播范围")
                if end is None or line_id > end:
                    exhausted = False
                    while end is None or line_id > end:
                        nxt = next(spans, None)
                        if nxt is None:
                            exhausted = True
                            break
                        low, end, key = nxt
                    if exhausted:
                        break
                    allowed = key in self.parts
                    if allowed:
                        part_ord = order[key]
                        if blocks is None and not self.include_hidden and key in index.hidden:
                            partial.add(key)
                            allowed = False
                if not allowed or line_id < low:
                    continue
                if blocks is not None:
                    flags = blocks[line_id >> 16][line_id & 65535]
                    if not flags & mask or (not self.include_hidden and not flags & VISIBLE):
                        continue
                self.counts[key] = self.counts.get(key, 0) + 1
                cand = (-score, -part_ord, -line_id)
                if len(top) < rank_limit:
                    heapq.heappush(top, cand)
                elif cand > top[0]:
                    heapq.heapreplace(top, cand)
            for pkey in partial:
                part_ord = order[pkey]
                cnt = 0
                for row in self._fts_rows(pkey, rank=True):
                    cnt += 1
                    cand = (-row[4], -part_ord, -row[3])
                    if len(top) < rank_limit:
                        heapq.heappush(top, cand)
                    elif cand > top[0]:
                        heapq.heapreplace(top, cand)
                if cnt:
                    self.counts[pkey] = cnt
            top.sort(reverse=True)
            self.ranked = [-line_id for _, _, line_id in top]
            return

        rows = self.conn.execute(
            "SELECT rowid FROM subtitles_fts WHERE subtitles_fts MATCH ? ORDER BY rowid",
            (self.expr,),
        )
        rows.row_factory = None
        first = rows.fetchmany(_HIT_LIMIT + 1)
        if len(first) <= _HIT_LIMIT:
            self.hits = {}
            for batch in batched(first, 900):
                sql = ("SELECT s.bvid, s.page, s.start_sec, s.id FROM subtitles s "
                       f"WHERE s.id IN ({','.join('?' for _ in batch)})" + self.filters)
                for bv, pg, start, line_id in self.conn.execute(sql, [r[0] for r in batch]):
                    if (bv, pg) in self.parts:
                        self.hits.setdefault((bv, pg), []).append((start, line_id))
            self.counts = {key: len(hits) for key, hits in self.hits.items()}
            return

        # 两个有序游标归并。仅按分 P 累加，不为高频命中构造明细或回表。
        spans = iter(index.spans)
        blocks = index.blocks
        mask = MASKS[self.source]
        end = None
        partial = set()
        for n, (line_id,) in enumerate(chain(first, rows)):
            if n % 4096 == 0 and self.deadline is not None and _monotonic() >= self.deadline:
                raise SearchTimeoutError("检索超时，请尝试更精确的关键词或缩小日期、主播范围")
            if end is None or line_id > end:
                exhausted = False
                while end is None or line_id > end:
                    nxt = next(spans, None)
                    if nxt is None:
                        exhausted = True
                        break
                    low, end, key = nxt
                if exhausted:
                    break
                allowed = key in self.parts
                if allowed and blocks is None and not self.include_hidden and key in index.hidden:
                    partial.add(key)
                    allowed = False
            if not allowed or line_id < low:
                continue
            if blocks is not None:
                flags = blocks[line_id >> 16][line_id & 65535]
                if not flags & mask or (not self.include_hidden and not flags & VISIBLE):
                    continue
            self.counts[key] = self.counts.get(key, 0) + 1
        for key in partial:
            self.counts[key] = sum(1 for _ in self._fts_rows(key))

    def _scan_fts(self, scoped: bool, rank_limit: int) -> None:
        # 同一游标边读边按分 P 累计。超过阈值便释放明细，只对本页再做范围读取。
        def scan() -> Iterator[Tuple[_PartKey, Any]]:
            for scope in (self.parts if scoped else [None]):
                for row in self._fts_rows(scope, bool(rank_limit)):
                    key = (row[0], row[1])
                    if key not in self.parts:
                        continue
                    self.counts[key] = self.counts.get(key, 0) + 1
                    yield key, row

        if rank_limit:
            order = {key: n for n, key in enumerate(self.parts)}
            ranked = ((row[4], order[key], row[3]) for key, row in scan())
            self.ranked = [r[-1] for r in heapq.nsmallest(rank_limit, ranked)]
            return

        self.hits = {}
        for matched, (key, row) in enumerate(scan(), 1):
            if self.hits is None:
                continue
            if matched > _HIT_LIMIT:
                self.hits = None
            else:
                self.hits.setdefault(key, []).append((row[2], row[3]))

    def part_hits(self, key: _PartKey, offset: int = 0, limit: int = -1) -> List[_Hit]:
        if self.expr:
            if self.hits is not None:
                hits = self.hits.get(key, [])
            else:
                hits = [(r[2], r[3]) for r in self._fts_rows(key)]
            hits.sort()
            return hits[offset:offset + limit if limit >= 0 else None]
        return [(r[0], r[1]) for r in self.conn.execute(
            "SELECT s.start_sec, s.id FROM subtitles s INDEXED BY idx_subtitles_bvid_page_start "
            "WHERE s.bvid = ? AND s.page = ?" + self.filters +
            " ORDER BY s.start_sec, s.id LIMIT ? OFFSET ?", (*key, *self.params, limit, offset),
        )]

    def page_ids(self, offset: int, limit: int) -> Iterator[int]:
        if self.ranked is not None:
            yield from self.ranked[offset:offset + limit]
            return
        if self.sort == "hits_desc":
            session_counts = {
                sid: sum(self.counts[k] for k in keys)
                for sid, keys in self.groups.items()
            }
            ordered_sids = sorted(self.groups, key=session_counts.get, reverse=True)
            ordered_keys = [k for sid in ordered_sids for k in self.groups[sid]]
        else:
            ordered_keys = list(self.parts)
        for key in ordered_keys:
            count = self.counts.get(key, 0)
            if offset >= count:
                offset -= count
                continue
            for _, line_id in self.part_hits(key, offset, limit):
                yield line_id
                limit -= 1
            if not limit:
                return
            offset = 0

    def sample_ids(self, sid: str, parts: List[Dict[str, Any]], k: int) -> List[int]:
        offsets = {(p["bvid"], p["page"]): p["offset_sec"] for p in parts}
        hits = [(offsets.get(key, 0) + start, line_id)
                for key in self.groups[sid] for start, line_id in self.part_hits(key)]
        if len(hits) <= k or k == 1:
            return [line_id for _, line_id in hits[:k]]
        if k == 2:
            return [hits[0][1], hits[-1][1]]
        if k == 3:
            target = (hits[0][0] + hits[-1][0]) / 2
            middle = min(hits[1:-1], key=lambda h: abs(h[0] - target))
            return [hits[0][1], middle[1], hits[-1][1]]
        return [hits[round(i * (len(hits) - 1) / (k - 1))][1] for i in range(k)]

    def lines(self, ids: Sequence[int]) -> Iterator[Dict[str, Any]]:
        if not ids:
            return
        rows = self.conn.execute(
            "SELECT id, bvid, page, start_sec, end_sec, content, speaker_label, speaker_name, "
            "speaker_sim, content_locked, speaker_locked, is_visible FROM subtitles "
            f"WHERE id IN ({','.join('?' for _ in ids)})", ids,
        )
        by_id = {r["id"]: r for r in rows}
        for line_id in ids:
            row = by_id[line_id]
            part = self.parts[row["bvid"], row["page"]]
            yield {**part, **row, "session_id": part["sid"]}


class SearchService:
    """语料检索核心类，同时被 CLI 和 FastAPI 接口复用."""

    def __init__(
        self,
        db: CorpusDB,
        *,
        search_timeout_sec: Optional[float] = None,
        export_timeout_sec: Optional[float] = None,
    ):
        self.db = db
        self._index_cache: Optional[IndexCache] = None
        self._search_timeout_sec = search_timeout_sec
        self._export_timeout_sec = export_timeout_sec

    def warmup(self, *, wait: bool = False) -> None:
        """仅服务 lifespan 或显式调用启用。CLI 可用 wait=True 等待两层。"""
        self._index_cache = IndexCache.for_path(self.db.db_path)
        self._index_cache.warmup(wait=wait)

    def _begin(self, conn: sqlite3.Connection) -> Optional[SearchIndex]:
        if self._index_cache is not None:
            return self._index_cache.begin(conn)
        conn.execute("BEGIN")
        return None

    def _effective_search_timeout(self) -> float:
        if self._search_timeout_sec is not None:
            return float(self._search_timeout_sec)
        return _read_timeout_env("ZJ_SEARCH_TIMEOUT_SEC", _DEFAULT_SEARCH_TIMEOUT_SEC)

    def _effective_export_timeout(self) -> float:
        if self._export_timeout_sec is not None:
            return float(self._export_timeout_sec)
        return _read_timeout_env("ZJ_EXPORT_TIMEOUT_SEC", _DEFAULT_EXPORT_TIMEOUT_SEC)

    def _load_session_parts_map(
        self, conn: Any, session_ids: Sequence[str], *, include_hidden: bool = False
    ) -> Dict[str, List[Dict[str, Any]]]:
        """批量加载一批 session_id 的有序分 P 列表，并自动计算可读分段标签."""
        ids = [sid for sid in dict.fromkeys(session_ids) if sid]
        if not ids:
            return {}
        if len(ids) > 500:
            result = {}
            for batch in batched(ids, 500):
                result.update(self._load_session_parts_map(conn, batch, include_hidden=include_hidden))
            return result
        visible = "" if include_hidden else " AND v.is_visible = 1 AND v.subtitle_status = 'ok'"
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
               {visible}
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
                  FROM videos v
                 WHERE bvid IN ({m_ph}) {visible}
                   AND NOT EXISTS (SELECT 1 FROM session_video_segments m
                                   WHERE m.bvid = v.bvid AND m.page = v.page)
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
        with closing(read_connection(self.db.db_path)) as conn:
            with _query_timeout(conn, self._effective_search_timeout()) as deadline:
                plan = _SearchPlan(conn, req, rank_limit=offset + limit,
                                   index=self._begin(conn), deadline=deadline)
                total, sessions_total = plan.total, len(plan.groups)
                fts_expr, fuzzy_expanded, eff_source = plan.expr, plan.expanded, plan.source
                rows = list(plan.lines(list(plan.page_ids(offset, limit))))
                parts_map = self._load_session_parts_map(
                    conn, [str(r["session_id"]) for r in rows], include_hidden=req.include_hidden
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
                        "session_up_name": r["up_name"],
                        "session_scene_type": r["scene_type"],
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
                        visible = "" if req.include_hidden else "AND is_visible = 1"
                        before = conn.execute(
                            f"""
                            SELECT id, start_sec, end_sec, content
                              FROM subtitles
                             WHERE bvid = ? AND page = ? AND (start_sec, id) < (?, ?) {visible}
                             ORDER BY start_sec DESC, id DESC
                             LIMIT ?
                            """,
                            (bv, pg, start_sec, r["id"], ctx_n),
                        ).fetchall()
                        after = conn.execute(
                            f"""
                            SELECT id, start_sec, end_sec, content
                              FROM subtitles
                             WHERE bvid = ? AND page = ? AND (start_sec, id) > (?, ?) {visible}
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
        with closing(read_connection(self.db.db_path)) as conn:
            with _query_timeout(conn, self._effective_search_timeout()) as deadline:
                plan = _SearchPlan(conn, req, index=self._begin(conn), deadline=deadline)
                fts_expr, fuzzy_expanded = plan.expr, plan.expanded
                total_lines, total_sessions = plan.total, len(plan.groups)
                counts = {sid: sum(plan.counts[key] for key in keys) for sid, keys in plan.groups.items()}
                ordered = list(plan.groups)
                if req.sort == "hits_desc":
                    ordered.sort(key=counts.get, reverse=True)
                page_sids = ordered[offset:offset + limit]
                parts_map = self._load_session_parts_map(conn, page_sids, include_hidden=req.include_hidden)
                groups_out: List[Dict[str, Any]] = []
                for sid in page_sids:
                    gr = plan.parts[plan.groups[sid][0]]
                    parts = parts_map.get(sid, [])
                    label_lookup = {
                        (p["bvid"], int(p["page"])): p["label"] for p in parts
                    }
                    is_multi_bv = len({p["bvid"] for p in parts}) > 1

                    picked_ids = plan.sample_ids(sid, parts, sample_k)
                    samples: List[Dict[str, Any]] = []
                    for r in plan.lines(picked_ids):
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
                            "hit_count": counts[sid],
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
                    like = f"%{_escape_like(word)}%"
                    clauses.append(
                        "(ls.session_title LIKE ? ESCAPE '!' OR ls.live_date LIKE ? ESCAPE '!' OR ls.up_name LIKE ? ESCAPE '!')"
                    )
                    params.extend([like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}"
        with self.db.session() as conn:
            with _query_timeout(conn, self._effective_search_timeout()):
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
            with _query_timeout(conn, self._effective_search_timeout()):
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
            with _query_timeout(conn, self._effective_search_timeout()):
                conn.execute("BEGIN")
                # 和检索共用归属规则。若 BV 只有部分分 P 建立映射，回退只取其余分 P。
                plan = _SearchPlan(conn, SearchQuery(session_id=sid))
                if not plan.parts:
                    return None
                parts = self._load_session_parts_map(conn, [sid]).get(sid, [])
                if not parts:
                    return None
                for part in parts:
                    part["line_count"] = plan.counts[(part["bvid"], part["page"])]
                first = parts[0]
                row = plan.parts[first["bvid"], first["page"]]
                return {
                    "session_id": sid,
                    "up_name": row["up_name"],
                    "live_date": row["live_date"],
                    "start_hm": extract_start_hm(row["live_start_time"], row["time_precision"], sid),
                    "time_precision": row["time_precision"],
                    "session_title": row["session_title"] or sid,
                    "scene_type": row["scene_type"],
                    "total_duration_sec": sum(part["duration_sec"] for part in parts),
                    "total_lines": plan.total,
                    "bvid": first["bvid"],
                    "page": first["page"],
                    "video_url": first["video_url"],
                    "is_external_playable": first["is_external_playable"],
                    "is_multi_bv": len({p["bvid"] for p in parts}) > 1,
                    "parts": parts,
                }

    def export_csv_chunks(
        self, req: SearchQuery, *, max_rows: int = 2000
    ) -> Tuple[int, bool, Iterator[bytes]]:
        """生成当前检索条件下的 UTF-8 BOM RFC-4180 CSV 流（最多导出 max_rows 条以保护服务内存）."""
        cap = max(1, min(100000, int(max_rows)))
        # StreamingResponse 可在不同工作线程串行调用 next()。计数与所有批次共用
        # 同一个只读快照，避免同步/人工编辑期间总数和实际内容发生漂移。
        def _gen() -> Iterator[int | bytes]:
            conn = read_connection(self.db.db_path)
            try:
                with _query_timeout(conn, self._effective_export_timeout()) as deadline:
                    plan = _SearchPlan(conn, req, rank_limit=cap,
                                       index=self._begin(conn), deadline=deadline)
                    yield plan.total
                    yield from _write(plan)
            finally:
                conn.close()

        def _write(plan: _SearchPlan) -> Iterator[bytes]:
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

            idx = 0
            labels = {}
            for ids in batched(plan.page_ids(0, cap), 500):
                rows = list(plan.lines(ids))
                missing = [r["sid"] for r in rows if r["sid"] not in labels]
                for sid, parts in self._load_session_parts_map(
                    plan.conn, missing, include_hidden=req.include_hidden
                ).items():
                    labels[sid] = {(p["bvid"], p["page"]): p["label"] for p in parts}
                for r in rows:
                    idx += 1
                    sid = str(r["session_id"])
                    bv = str(r["bvid"])
                    pg = int(r["page"])
                    st = float(r["start_sec"])
                    host = str(r["up_name"])
                    if str(r["scene_type"]) == "group":
                        host = f"{host}（团播）"
                    start_hm = extract_start_hm(
                        str(r["live_start_time"]), str(r["time_precision"]), sid
                    )
                    live_time = f"{r['live_date']} {start_hm or '时间未录'}"
                    part_label = labels.get(sid, {}).get((bv, pg), f"P{pg}")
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

        stream = _gen()
        # 首项只用于响应头，随后迭代器只返回 CSV 字节块。提前关闭也会释放快照。
        total = cast(int, next(stream))
        return total, total > cap, cast(Iterator[bytes], stream)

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
            with _query_timeout(conn, self._effective_search_timeout()):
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
        include_hidden: bool = False,
        q: str = "",
        fuzzy: bool = True,
        speaker_source: Optional[str] = None,
        host_only: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """读取指定视频时间窗口内的连续字幕（供剪辑师微调切片入出点）."""
        clauses = ["bvid = ?", "page = ?"]
        params: List[Any] = [bvid, page]
        if not include_hidden:
            clauses.append("is_visible = 1")
        if start_sec is not None:
            clauses.append("end_sec >= ?")
            params.append(float(start_sec))
        if end_sec is not None:
            clauses.append("start_sec <= ?")
            params.append(float(end_sec))

        with closing(read_connection(self.db.db_path)) as conn:
            with _query_timeout(conn, self._effective_search_timeout()) as deadline:
                index = self._begin(conn)
                vid = conn.execute(
                    "SELECT bvid, page, up_name, title, part_title, pub_date, duration_sec, scene_type "
                    f"FROM ({PART_METADATA_SQL}) WHERE bvid = ? AND page = ?" + ("" if include_hidden else " AND is_visible = 1"),
                    (bvid, page),
                ).fetchone()
                if vid is None:
                    return None
                rows = conn.execute(
                    f"""
                    SELECT id, start_sec, end_sec, content, ? AS scene_type, is_visible,
                           speaker_label, speaker_name, speaker_sim,
                           content_locked, speaker_locked
                      FROM subtitles
                     WHERE {' AND '.join(clauses)}
                     ORDER BY start_sec ASC, id ASC
                     LIMIT ?
                    """,
                    [vid["scene_type"], *params, max(1, min(15000, limit))],
                ).fetchall()
                matched_ids = []
                source = (speaker_source or "").strip().lower() or ("host" if host_only else "all")
                if rows and (q.strip() or source != "all"):
                    req = SearchQuery(q=q, fuzzy=fuzzy, bvid=bvid, part_page=page,
                                      include_hidden=include_hidden, speaker_source=source)
                    plan = _SearchPlan(conn, req, index=index, deadline=deadline)
                    matches = set(plan.page_ids(0, plan.total))
                    matched_ids = [r["id"] for r in rows if r["id"] in matches]

        return {
            "video": {
                **dict(vid),
                "video_url": build_bilibili_video_url(bvid, page),
                "is_external_playable": not is_oss_bvid(bvid),
            },
            "count": len(rows),
            "matched_ids": matched_ids,
            "items": [dict(r) for r in rows],
        }
