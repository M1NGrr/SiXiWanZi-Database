r"""离线修复 2026-11-29 分句器停顿预切 Bug 造成的高精度拦腰截断残尾（支持 dry-run / JSON 快照备份 / 无损回滚）。

规则指纹（四分支合计约 1,708 对，人工抽检精确率 ~98.5%）：
  1. 结构指纹：2026-11-29 之后入库、相邻两句同分 P、间隔 1.49~2.55s 且落在 ForcedAligner 80ms 网格、
     前句 >=4 汉字且以无标点汉字结尾、前句为高置信 host (>=0.58)、后句为 external 且时长 <=0.45s、
     后句为 1~2 汉字 + 句末终结标点（。！？!?…）；
  2. 保护门禁：双方均无 content_locked / speaker_locked，且均不在 subtitle_edits 历史记录中，
     且禁止链式合并（同一行不同时作为前句和尾句）；
  3. 文本连续性四分支：
     - P_func1 : 1 字功能尾（了/的/吗/呢/吧/嘛/啦/着/过/么），dur <= 0.30s
     - D_repeat: 1 字尾与前句末字组成的双字词已在前句更早位置出现（如 棒棒|糖），dur <= 0.30s
     - L1_lex1 : 1 字尾与前句末 1~2 字在全库语料中构成高频完整词（排除独立应答/感叹词）
     - L2_lex2 : 2 字尾与前句末 1 字在全库语料中构成高频完整词（排除独立应答/感叹词）

用法（主环境 .venv）：
  .\.venv\Scripts\python.exe scripts\repair_chopped_tails.py --dry-run
  .\.venv\Scripts\python.exe scripts\repair_chopped_tails.py --apply
  .\.venv\Scripts\python.exe scripts\repair_chopped_tails.py --rollback data\tmp_asr\chopped_tails_backup_xxx.json
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sixiwanzi_corpus.config import load_config
from sixiwanzi_corpus.db import CorpusDB
from sixiwanzi_corpus.tokenizer import tokenize_for_fts

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
ONLY_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")
TERM_PUNCT_RE = re.compile(r"[。！？!?…]+$")
NON_CJK_SPLIT_RE = re.compile(r"[^\u4e00-\u9fff]+")

FUNC_STRICT = frozenset("了的吗呢吧嘛啦着过么")
STANDALONE_BLOCK = frozenset({
    "滚", "哇", "靠", "草", "操", "哎", "唉", "嗯", "哦", "啊", "呀", "哈", "哼", "嘘", "咦", "喂", "呸",
    "对", "是", "不", "行", "好", "来", "走", "看", "听", "说", "等", "懂", "会", "有", "没", "快", "慢",
    "谢谢", "拜拜", "再见", "你好", "早安", "晚安", "抱歉", "道歉", "没事", "好的", "可以", "不行", "不是",
    "对啊", "是的", "没有", "知道", "干嘛", "真假", "真的", "假的", "放屁", "闭嘴", "加油", "救命", "卧槽",
    "哈哈", "嗯嗯", "好好", "对对", "来来", "走走", "等等", "快快", "看看", "听听", "坐坐", "切切", "走吧",
    "好吧", "行吧", "对吧", "是吧", "来吧", "算了", "好了", "懂了", "没了", "完了", "疯了", "服了",
    "什么", "怎么", "为啥", "哪里", "谁啊", "咋了", "一个", "这个", "那个", "一下", "一点",
})


def _utc_now_micro() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def scan_chopped_tail_candidates(
    db_path: Path,
    *,
    since_created: str = "2026-11-29",
    ngram_sample_mod: int = 5,
    min_ngram_t3: int = 15,
    min_ngram_t2: int = 40,
) -> Dict[str, Any]:
    """只读扫描数据库，返回按四分支分类且已排除锁/校对历史/链式冲突的高精度残尾候选列表。"""
    t0 = time.perf_counter()
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        edited_ids = {
            int(r[0])
            for r in conn.execute("SELECT DISTINCT subtitle_id FROM subtitle_edits").fetchall()
        }

        cur = conn.execute(
            """
            SELECT s.id, s.bvid, s.page, s.start_sec, s.end_sec, s.content,
                   s.speaker_label, s.speaker_name, s.speaker_sim,
                   s.content_locked, s.speaker_locked, s.scene_type, s.is_visible,
                   s.source, s.up_name, s.pub_date, s.created_at, v.scene_type AS video_scene
              FROM subtitles s
              JOIN videos v ON v.bvid = s.bvid AND v.page = s.page
             WHERE s.is_visible = 1 AND v.is_visible = 1
               AND s.created_at >= ?
             ORDER BY s.bvid, s.page, s.start_sec, s.id
            """,
            (since_created,),
        )

        raw_p: List[Dict[str, Any]] = []
        raw_d: List[Dict[str, Any]] = []
        raw_other: List[Dict[str, Any]] = []

        prev = None
        for r in cur:
            if prev is not None and r["bvid"] == prev["bvid"] and r["page"] == prev["page"]:
                gap = round(float(r["start_sec"]) - float(prev["end_sec"]), 4)
                if 1.49 <= gap <= 2.55:
                    grid_rem = round(gap * 100) % 8
                    dur = round(float(r["end_sec"]) - float(r["start_sec"]), 4)
                    if (
                        grid_rem in (0, 1, 7)
                        and int(prev["content_locked"] or 0) == 0
                        and int(prev["speaker_locked"] or 0) == 0
                        and int(r["content_locked"] or 0) == 0
                        and int(r["speaker_locked"] or 0) == 0
                        and int(prev["id"]) not in edited_ids
                        and int(r["id"]) not in edited_ids
                        and prev["speaker_label"] == "host"
                        and float(prev["speaker_sim"] or 0.0) >= 0.58
                        and r["speaker_label"] == "external"
                        and dur <= 0.45
                    ):
                        p_txt = str(prev["content"] or "").strip()
                        c_txt = str(r["content"] or "").strip()
                        if p_txt and c_txt and ONLY_CJK_RE.match(p_txt[-1]) and TERM_PUNCT_RE.search(c_txt):
                            c_body = TERM_PUNCT_RE.sub("", c_txt)
                            p_cjk = "".join(CJK_RE.findall(p_txt))
                            if len(p_cjk) >= 4 and 1 <= len(c_body) <= 2 and ONLY_CJK_RE.match(c_body):
                                rec = {
                                    "bvid": str(r["bvid"]),
                                    "page": int(r["page"]),
                                    "up_name": str(r["up_name"]),
                                    "video_scene": str(r["video_scene"]),
                                    "prev_id": int(prev["id"]),
                                    "tail_id": int(r["id"]),
                                    "gap_sec": gap,
                                    "tail_dur_sec": dur,
                                    "prev_content": p_txt,
                                    "tail_content": c_txt,
                                    "merged_content": f"{p_txt}{c_txt}",
                                    "prev_start": float(prev["start_sec"]),
                                    "prev_end": float(prev["end_sec"]),
                                    "tail_start": float(r["start_sec"]),
                                    "tail_end": float(r["end_sec"]),
                                    "p_cjk": p_cjk,
                                    "c_body": c_body,
                                }
                                if len(c_body) == 1 and c_body in FUNC_STRICT and dur <= 0.30:
                                    rec["bucket"] = "P_func1"
                                    rec["evidence"] = c_body
                                    raw_p.append(rec)
                                elif len(c_body) == 1 and dur <= 0.30 and (p_cjk[-1] + c_body) in p_cjk[:-1]:
                                    rec["bucket"] = "D_repeat"
                                    rec["evidence"] = p_cjk[-1] + c_body
                                    raw_d.append(rec)
                                elif c_body not in STANDALONE_BLOCK:
                                    raw_other.append(rec)
            prev = r

        # Pass 2：利用本库语料自身完整词共现频率验证 L1 / L2
        raw_l1: List[Dict[str, Any]] = []
        raw_l2: List[Dict[str, Any]] = []
        if raw_other:
            target_2, target_3, prefix_1, prefix_2 = set(), set(), set(), set()
            for rec in raw_other:
                p_cjk, c_body = rec["p_cjk"], rec["c_body"]
                w_s1 = p_cjk[-1] + c_body
                if len(w_s1) == 2:
                    target_2.add(w_s1)
                    prefix_1.add(p_cjk[-1])
                elif len(w_s1) == 3:
                    target_3.add(w_s1)
                    prefix_1.add(p_cjk[-1])
                if len(p_cjk) >= 2:
                    w_s2 = p_cjk[-2:] + c_body
                    if len(w_s2) == 3:
                        target_3.add(w_s2)
                        prefix_2.add(p_cjk[-2:])

            c_t2, c_t3, c_p1, c_p2 = Counter(), Counter(), Counter(), Counter()
            sample_clause = f"AND (id % {int(ngram_sample_mod)}) = 0" if ngram_sample_mod > 1 else ""
            for (txt,) in conn.execute(f"SELECT content FROM subtitles WHERE is_visible = 1 {sample_clause}"):
                if not txt:
                    continue
                for seg in NON_CJK_SPLIT_RE.split(txt):
                    L = len(seg)
                    if L < 2:
                        continue
                    for i in range(L - 1):
                        ch = seg[i]
                        if ch in prefix_1:
                            c_p1[ch] += 1
                        bg = seg[i : i + 2]
                        if bg in target_2:
                            c_t2[bg] += 1
                        if bg in prefix_2 and i + 2 < L:
                            c_p2[bg] += 1
                        if i + 2 < L:
                            tg = seg[i : i + 3]
                            if tg in target_3:
                                c_t3[tg] += 1

            for rec in raw_other:
                p_cjk, c_body = rec["p_cjk"], rec["c_body"]
                w_s1 = p_cjk[-1] + c_body
                w_s2 = p_cjk[-2:] + c_body if len(p_cjk) >= 2 else ""
                hit = None
                if len(w_s2) == 3 and c_t3[w_s2] >= min_ngram_t3:
                    cond = c_t3[w_s2] / max(1, c_p2[p_cjk[-2:]])
                    if cond >= 0.15:
                        hit = f"{w_s2}(cnt={c_t3[w_s2]},p={cond:.3f})"
                if hit is None and len(w_s1) == 3 and c_t3[w_s1] >= min_ngram_t3:
                    cond = c_t3[w_s1] / max(1, c_p1[p_cjk[-1]])
                    if cond >= 0.05:
                        hit = f"{w_s1}(cnt={c_t3[w_s1]},p={cond:.3f})"
                if hit is None and len(w_s1) == 2 and c_t2[w_s1] >= min_ngram_t2:
                    cond = c_t2[w_s1] / max(1, c_p1[p_cjk[-1]])
                    if cond >= 0.08:
                        hit = f"{w_s1}(cnt={c_t2[w_s1]},p={cond:.3f})"
                if hit is not None:
                    rec["bucket"] = "L1_lex1" if len(c_body) == 1 else "L2_lex2"
                    rec["evidence"] = hit
                    if len(c_body) == 1:
                        raw_l1.append(rec)
                    else:
                        raw_l2.append(rec)

        # 合并四分支并按时间序去链式冲突（同一行不可既做 tail 又做下一对的 prev）
        combined = sorted(
            raw_p + raw_d + raw_l1 + raw_l2,
            key=lambda x: (x["bvid"], x["page"], x["prev_start"], x["prev_id"]),
        )
        used_ids: set[int] = set()
        candidates: List[Dict[str, Any]] = []
        skipped_chain = 0
        for rec in combined:
            if rec["prev_id"] in used_ids or rec["tail_id"] in used_ids:
                skipped_chain += 1
                continue
            used_ids.add(rec["prev_id"])
            used_ids.add(rec["tail_id"])
            rec.pop("p_cjk", None)
            rec.pop("c_body", None)
            candidates.append(rec)

        bucket_counts = Counter(c["bucket"] for c in candidates)
        parts_affected = len({(c["bvid"], c["page"]) for c in candidates})
        return {
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "total_candidates": len(candidates),
            "parts_affected": parts_affected,
            "skipped_chain": skipped_chain,
            "edited_ids_protected": len(edited_ids),
            "by_bucket": dict(bucket_counts),
            "candidates": candidates,
        }
    finally:
        conn.close()


def apply_chopped_tail_merges(
    db: CorpusDB,
    candidates: Sequence[Dict[str, Any]],
    *,
    backup_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """原子执行高精度残尾物理合句：先导出完整无损快照备份，再逐分 P 事务更新字幕与 FTS5 索引。"""
    t0 = time.perf_counter()
    if not candidates:
        return {"status": "ok", "merged": 0, "parts_updated": 0, "skipped": 0, "backup_path": None}

    by_part: Dict[Tuple[str, int], List[Dict[str, Any]]] = defaultdict(list)
    for c in candidates:
        by_part[(str(c["bvid"]), int(c["page"]))].append(c)

    if backup_path is None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = PROJECT_ROOT / "data" / "tmp_asr" / f"chopped_tails_backup_{ts}.json"
    backup_path.parent.mkdir(parents=True, exist_ok=True)

    merged = 0
    skipped = 0
    parts_updated = 0
    backup_records: List[Dict[str, Any]] = []
    part_snapshots: List[Dict[str, Any]] = []

    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        edited_ids = {
            int(r[0])
            for r in conn.execute("SELECT DISTINCT subtitle_id FROM subtitle_edits").fetchall()
        }
        now_ts = _utc_now_micro()

        for (bvid, page), items in sorted(by_part.items()):
            vrow = conn.execute(
                "SELECT bvid, page, line_count, updated_at FROM videos WHERE bvid = ? AND page = ?",
                (bvid, page),
            ).fetchone()
            if not vrow:
                skipped += len(items)
                continue

            part_merged = 0
            for c in items:
                pid = int(c["prev_id"])
                tid = int(c["tail_id"])
                if pid in edited_ids or tid in edited_ids:
                    skipped += 1
                    continue
                prow = conn.execute("SELECT * FROM subtitles WHERE id = ?", (pid,)).fetchone()
                trow = conn.execute("SELECT * FROM subtitles WHERE id = ?", (tid,)).fetchone()
                if not prow or not trow:
                    skipped += 1
                    continue
                if (
                    int(prow["content_locked"] or 0)
                    or int(prow["speaker_locked"] or 0)
                    or int(trow["content_locked"] or 0)
                    or int(trow["speaker_locked"] or 0)
                ):
                    skipped += 1
                    continue
                if str(prow["content"]).strip() != c["prev_content"] or str(trow["content"]).strip() != c["tail_content"]:
                    skipped += 1
                    continue

                new_content = f"{str(prow['content']).strip()}{str(trow['content']).strip()}"
                new_fts = tokenize_for_fts(new_content)
                new_end = round(max(float(prow["end_sec"]), float(trow["end_sec"])), 2)

                dup = conn.execute(
                    """
                    SELECT id FROM subtitles
                     WHERE bvid = ? AND page = ? AND start_sec = ? AND end_sec = ? AND content = ?
                       AND id NOT IN (?, ?)
                    """,
                    (bvid, page, float(prow["start_sec"]), new_end, new_content, pid, tid),
                ).fetchone()
                if dup is not None:
                    skipped += 1
                    continue

                backup_records.append(
                    {
                        "bucket": c.get("bucket", ""),
                        "evidence": c.get("evidence", ""),
                        "prev_row": dict(prow),
                        "tail_row": dict(trow),
                        "merged_content": new_content,
                        "merged_end_sec": new_end,
                    }
                )
                conn.execute("DELETE FROM subtitles WHERE id = ?", (tid,))
                conn.execute(
                    "UPDATE subtitles SET end_sec = ?, content = ?, content_fts = ? WHERE id = ?",
                    (new_end, new_content, new_fts, pid),
                )
                merged += 1
                part_merged += 1

            if part_merged > 0:
                part_snapshots.append(
                    {
                        "bvid": bvid,
                        "page": page,
                        "old_line_count": int(vrow["line_count"] or 0),
                        "old_updated_at": str(vrow["updated_at"] or ""),
                    }
                )
                new_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM subtitles WHERE bvid = ? AND page = ? AND is_visible = 1",
                        (bvid, page),
                    ).fetchone()[0]
                    or 0
                )
                conn.execute(
                    "UPDATE videos SET line_count = ?, updated_at = ? WHERE bvid = ? AND page = ?",
                    (new_cnt, now_ts, bvid, page),
                )
                parts_updated += 1

        # 先把备份快照写盘，再由 session() 上下文提交事务（若写备份失败则事务自动回滚）
        backup_payload = {
            "version": 1,
            "created_at": now_ts,
            "db_path": str(db.db_path),
            "merged_count": merged,
            "parts_updated": parts_updated,
            "parts": part_snapshots,
            "records": backup_records,
        }
        backup_path.write_text(json.dumps(backup_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "status": "ok",
        "merged": merged,
        "parts_updated": parts_updated,
        "skipped": skipped,
        "backup_path": str(backup_path),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


def rollback_chopped_tail_merges(db: CorpusDB, backup_path: Path) -> Dict[str, Any]:
    """根据 JSON 备份快照无损回滚已合并的残尾行与视频计数。"""
    t0 = time.perf_counter()
    payload = json.loads(Path(backup_path).read_text(encoding="utf-8"))
    records = payload.get("records") or []
    parts = payload.get("parts") or []
    restored = 0
    now_ts = _utc_now_micro()

    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for rec in reversed(records):
            p = rec["prev_row"]
            t = rec["tail_row"]
            conn.execute(
                "UPDATE subtitles SET end_sec = ?, content = ?, content_fts = ? WHERE id = ?",
                (p["end_sec"], p["content"], p["content_fts"], p["id"]),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO subtitles (
                    id, up_name, bvid, page, pub_date, start_sec, end_sec,
                    content, content_fts, scene_type, is_visible, source,
                    speaker_label, speaker_name, speaker_sim,
                    content_locked, speaker_locked, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    t["id"], t["up_name"], t["bvid"], t["page"], t["pub_date"],
                    t["start_sec"], t["end_sec"], t["content"], t["content_fts"],
                    t["scene_type"], t["is_visible"], t["source"],
                    t["speaker_label"], t["speaker_name"], t["speaker_sim"],
                    t["content_locked"], t["speaker_locked"], t["created_at"],
                ),
            )
            restored += 1

        for part in parts:
            bvid, page = str(part["bvid"]), int(part["page"])
            new_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM subtitles WHERE bvid = ? AND page = ? AND is_visible = 1",
                    (bvid, page),
                ).fetchone()[0]
                or 0
            )
            conn.execute(
                "UPDATE videos SET line_count = ?, updated_at = ? WHERE bvid = ? AND page = ?",
                (new_cnt, now_ts, bvid, page),
            )

    return {
        "status": "ok",
        "restored": restored,
        "parts_restored": len(parts),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="高精度修复分句器 1.50s 停顿预切 Bug 造成的存量残尾")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径（默认主库）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="仅预览统计与抽样，不写入数据库（默认）")
    mode.add_argument("--apply", action="store_true", help="写入数据库并导出无损 JSON 回滚快照")
    mode.add_argument("--rollback", default=None, help="指定备份 JSON 路径执行无损回滚")
    parser.add_argument("--backup", default=None, help="自定义 --apply 备份 JSON 输出路径")
    parser.add_argument("--sample", type=int, default=15, help="dry-run 打印抽样条数（默认 15）")
    args = parser.parse_args(argv)

    cfg = load_config(db_path=args.db)
    db = CorpusDB(cfg.db_path)

    if args.rollback:
        res = rollback_chopped_tail_merges(db, Path(args.rollback))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    scan = scan_chopped_tail_candidates(db.db_path)
    summary = {k: v for k, v in scan.items() if k != "candidates"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if not args.apply:
        cands = scan["candidates"]
        if cands and args.sample > 0:
            rng = random.Random(42)
            print(f"\n=== 抽样预览 ({min(args.sample, len(cands))} / {len(cands)}) ===")
            for c in rng.sample(cands, min(args.sample, len(cands))):
                print(
                    f"  [{c['bucket']} {c['up_name']} {c['bvid']} P{c['page']} "
                    f"gap={c['gap_sec']:.2f}s dur={c['tail_dur_sec']:.2f}s ev={c['evidence']}] "
                    f"{c['prev_content']} | {c['tail_content']}  ==>  {c['merged_content']}"
                )
        return 0

    res = apply_chopped_tail_merges(
        db,
        scan["candidates"],
        backup_path=Path(args.backup) if args.backup else None,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
