"""进程内只读检索索引。每层发布后只读，旧请求可继续持有旧代。"""

from __future__ import annotations

import heapq
import logging
import sqlite3
import threading
import weakref
from bisect import bisect_left
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from .db import hidden_line_counts

PartKey = tuple[str, int]
_Span = tuple[int, int, PartKey]
_HOST, _MIXED, _EXTERNAL, _UNKNOWN, _OTHER = 1, 2, 4, 8, 16
VISIBLE, PRESENT = 32, 64
# host 与 SQL 的 != 'external' 一致，保留未识别及旧库的其他非空标签。
MASKS = {
    "all": PRESENT,
    "host": _HOST | _MIXED | _UNKNOWN | _OTHER,
    "host_verified": _HOST | _MIXED,
    "external": _EXTERNAL,
    "unknown": _UNKNOWN,
}


def read_connection(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=60.0,
        check_same_thread=False,
    )
    conn.execute("PRAGMA busy_timeout = 60000")
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.row_factory = sqlite3.Row
    return conn


@dataclass(frozen=True, slots=True)
class SearchIndex:
    data_version: int
    spans: tuple[_Span, ...]
    by_part: Mapping[PartKey, tuple[tuple[int, int], ...]]
    hidden: Mapping[PartKey, int]
    blocks: Mapping[int, bytes] | None = None
    counts: Mapping[PartKey, tuple[int, ...]] | None = None


def _ranges(conn: sqlite3.Connection, version: int) -> SearchIndex:
    pending = [(lo, hi, (bv, pg)) for bv, pg, lo, hi in conn.execute(
        "SELECT bvid, page, MIN(id), MAX(id) FROM subtitles "
        "INDEXED BY idx_subtitles_bvid_page_start GROUP BY bvid, page"
    )]
    heapq.heapify(pending)
    spans = []
    by_part = {}
    split = {}
    while pending:
        lo, hi, key = heapq.heappop(pending)
        # 只在范围跨过另一分 P 的首个实际 id 时拆分。单纯删行留下的空洞不拆。
        if pending and hi >= pending[0][0]:
            if key not in split:
                split[key] = [r[0] for r in conn.execute(
                    "SELECT id FROM subtitles INDEXED BY idx_subtitles_bvid_page_start "
                    "WHERE bvid=? AND page=? ORDER BY id", key,
                )]
            ids = split[key]
            pos = bisect_left(ids, pending[0][0])
            heapq.heappush(pending, (ids[pos], hi, key))
            hi = ids[pos - 1]
        else:
            split.pop(key, None)
        spans.append((lo, hi, key))
        by_part.setdefault(key, []).append((lo, hi))
    return SearchIndex(version, tuple(spans),
                       MappingProxyType({k: tuple(v) for k, v in by_part.items()}),
                       MappingProxyType(hidden_line_counts(conn)))


def _voices(conn: sqlite3.Connection, index: SearchIndex) -> SearchIndex:
    # 表按 rowid 顺序扫一次，复用第一层的归属，避免为每行解码 BV 和正文。
    rows = conn.execute(f"""
        SELECT id, is_visible, CASE speaker_label
            WHEN 'host' THEN {_HOST} WHEN 'mixed' THEN {_MIXED}
            WHEN 'external' THEN {_EXTERNAL} WHEN 'unknown' THEN {_UNKNOWN}
            ELSE {_OTHER} END
        FROM subtitles NOT INDEXED ORDER BY id
    """)
    rows.row_factory = None
    spans = iter(index.spans)
    end = block_no = None
    blocks = {}
    counts = {}
    for rowid, visible, label in rows:
        if end is None or rowid > end:
            _, end, key = next(spans)
            totals = counts.setdefault(key, [0] * 10)
        if rowid >> 16 != block_no:
            block_no = rowid >> 16
            block = blocks[block_no] = bytearray(65536)
        shown = visible == 1
        block[rowid & 65535] = PRESENT | label | (VISIBLE if shown else 0)
        totals[label.bit_length() - 1 + (0 if shown else 5)] += 1
    # 原地逐块冻结，避免同时保留两份全库数组。
    for number, block in blocks.items():
        blocks[number] = bytes(block)
    return replace(index, blocks=MappingProxyType(blocks),
                   counts=MappingProxyType({k: tuple(v) for k, v in counts.items()}))


def source_count(counts: tuple[int, ...], source: str, include_hidden: bool) -> int:
    mask = MASKS[source]
    return sum(counts[i] + (counts[i + 5] if include_hidden else 0)
               for i in range(5) if mask == PRESENT or mask & (1 << i))


class IndexCache:
    """同一路径的 data_version 只在同一条监视连接上比较。"""

    _instances = weakref.WeakValueDictionary()
    _registry_lock = threading.Lock()

    @classmethod
    def for_path(cls, path: Path) -> IndexCache:
        path = path.resolve()
        with cls._registry_lock:
            cache = cls._instances.get(path)
            if cache is None:
                cache = cls._instances[path] = cls(path)
            return cache

    def __init__(self, path: Path):
        self.path = path
        self.current: SearchIndex | None = None
        self._monitor = None
        self._lock = threading.Lock()
        self._worker = None

    def version(self) -> int:
        with self._lock:
            if self._monitor is None:
                self._monitor = read_connection(self.path)
                weakref.finalize(self, self._monitor.close)
            return self._monitor.execute("PRAGMA data_version").fetchone()[0]

    def warmup(self, *, wait: bool = False) -> None:
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._build, name="search-index", daemon=True)
                self._worker.start()
            worker = self._worker
        if wait:
            worker.join()

    def _build(self) -> None:
        try:
            version = self.version()
            index = self.current
            with closing(read_connection(self.path)) as conn:
                conn.execute("BEGIN")
                if index is None or index.data_version != version:
                    index = _ranges(conn, version)
                    if self.version() != version:
                        return  # 期间有提交，下次请求再调度
                    self.current = index
                if index.blocks is None:
                    full = _voices(conn, index)
                    if self.version() == version:
                        self.current = full
        except Exception:
            logging.getLogger(__name__).exception("检索索引预热失败，保留 SQL 回退路径")

    def begin(self, conn: sqlite3.Connection) -> SearchIndex | None:
        before = self.version()
        conn.execute("BEGIN")
        conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        after = self.version()
        index = self.current
        if index is None or before != after or index.data_version != after:
            self.warmup()
            return None
        if index.blocks is None:
            self.warmup()
        return index
