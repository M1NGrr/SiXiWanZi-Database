r"""零音频下载、零 GPU：基于本地已有 FP16 声纹缓存批量执行 Guard v2 重判（仅回写有变动的分 P）。

设计要点：
  - 仅读取 data/cache/voiceprint/v2_campplus/*.npz，绝不触发 B 站音频下载；
  - 对缓存缺失或时间轴已变更的分 P 静默记为 skipped_cache_miss；
  - 仅当某分 P 至少有 1 条未锁定字幕的声纹判定发生变化时才落库并刷新 videos.updated_at，
    避免无谓脏写数千个未变动分 P 导致云端 sync_delta 传输冗余载荷。

用法（主环境 .venv）：
  .\.venv\Scripts\python.exe scripts\rescore_guard_cache.py --dry-run
  .\.venv\Scripts\python.exe scripts\rescore_guard_cache.py --apply
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sixiwanzi_corpus.config import load_config
from sixiwanzi_corpus.db import CorpusDB
from sixiwanzi_corpus.voiceprint import (
    DEFAULT_MODEL_PATH,
    DEFAULT_VOICEPRINTS_PATH,
    VoiceprintCacheMiss,
    _cache_path,
    _file_sha,
    _metadata,
    _part_rows,
    _read_cache_with_version,
    _resolve_model_path,
    _save_decisions,
    build_member_prototype_matrix,
    load_voiceprints,
)
from sixiwanzi_corpus.voiceprint_guard import decide


def rescore_corpus_from_cache(
    db: CorpusDB,
    *,
    apply: bool = False,
    bvid: Optional[str] = None,
    page: Optional[int] = None,
    limit: int = 0,
    voiceprints_path: Path = DEFAULT_VOICEPRINTS_PATH,
    model_path: Optional[Path] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    resolved_model = _resolve_model_path(model_path or DEFAULT_MODEL_PATH)
    if not resolved_model.is_file():
        raise FileNotFoundError(f"缺少本地 CAM++ 模型: {resolved_model}")
    model_sha = _file_sha(resolved_model)

    vp = load_voiceprints(voiceprints_path)
    names, mat, owners = build_member_prototype_matrix(vp["members"])
    thrs = vp["thresholds"]
    dim = mat.shape[1]

    clauses = ["subtitle_status = 'ok'", "line_count > 0", "voiceprint_status = 'done'"]
    params: List[Any] = []
    if bvid:
        clauses.append("bvid = ?")
        params.append(bvid.strip())
    if page is not None:
        clauses.append("page = ?")
        params.append(int(page))

    with db.session() as conn:
        targets = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT bvid, page, up_name, extra_meta
                  FROM videos
                 WHERE {' AND '.join(clauses)}
                 ORDER BY pub_date DESC, bvid DESC, page ASC
                """,
                params,
            ).fetchall()
        ]
    if limit and limit > 0:
        targets = targets[:limit]

    parts_checked = 0
    parts_cache_miss = 0
    parts_changed = 0
    lines_changed = 0
    short_smoothed_total = 0
    transition_counts: Counter[str] = Counter()
    samples: List[Dict[str, Any]] = []

    for idx, target in enumerate(targets, start=1):
        t_bvid = str(target["bvid"])
        t_page = int(target["page"])
        t_up = str(target["up_name"])
        parts_checked += 1

        with db.session() as conn:
            rows = _part_rows(conn, t_bvid, t_page)
            if not rows:
                continue
            try:
                data, feat_ver = _read_cache_with_version(_cache_path(t_bvid, t_page), rows, model_sha, dim)
            except VoiceprintCacheMiss:
                parts_cache_miss += 1
                continue

            meta = _metadata(target["extra_meta"])
            t_arr = np.asarray([r["start_sec"] for r in rows])
            e_arr = np.asarray([r["end_sec"] for r in rows])
            results, summary = decide(
                data, t_arr, e_arr, t_up, names, mat, owners, thrs, meta.get("voiceprint_override") or {}
            )

            changed_rows = []
            for r, res in zip(rows, results, strict=True):
                if r["speaker_locked"]:
                    continue
                old = (r["speaker_label"], r["speaker_sim"], r["speaker_name"])
                # 仅以标签或归属成员发生实质变化为准，忽略 0.0001 级浮点舍入微颤
                if old[0] != res[0] or old[2] != res[2]:
                    changed_rows.append((r, old, res))
                    transition_counts[f"{old[0]}->{res[0]}"] += 1

            if not changed_rows:
                continue

            parts_changed += 1
            lines_changed += len(changed_rows)
            short_smoothed_total += int(summary.get("short_smoothed", 0))

            if len(samples) < 20:
                r0, old0, res0 = changed_rows[0]
                txt = conn.execute("SELECT content FROM subtitles WHERE id = ?", (r0["id"],)).fetchone()
                samples.append(
                    {
                        "bvid": t_bvid,
                        "page": t_page,
                        "up_name": t_up,
                        "id": int(r0["id"]),
                        "dur": round(float(r0["end_sec"]) - float(r0["start_sec"]), 2),
                        "old": old0,
                        "new": res0,
                        "content": str(txt[0]) if txt else "",
                    }
                )

            if apply:
                conn.execute("BEGIN IMMEDIATE")
                _save_decisions(
                    db,
                    conn,
                    t_bvid,
                    t_page,
                    rows,
                    data,
                    names,
                    mat,
                    owners,
                    thrs,
                    feature_version=feat_ver,
                )

        if idx % 500 == 0:
            print(
                f"  进度 {idx}/{len(targets)} | changed_parts={parts_changed}, "
                f"changed_lines={lines_changed}, cache_miss={parts_cache_miss}, "
                f"elapsed={time.perf_counter() - t0:.1f}s",
                flush=True,
            )

    return {
        "status": "ok",
        "mode": "apply" if apply else "dry_run",
        "parts_total": len(targets),
        "parts_checked": parts_checked,
        "parts_cache_miss": parts_cache_miss,
        "parts_changed": parts_changed,
        "lines_changed": lines_changed,
        "short_smoothed_total": short_smoothed_total,
        "transitions": dict(transition_counts),
        "samples": samples,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="基于本地 FP16 声纹缓存批量执行 Guard v2 重判（零音频下载）")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径（默认主库）")
    parser.add_argument("--bvid", default=None, help="仅重判指定 BV")
    parser.add_argument("--page", type=int, default=None, help="仅重判指定分 P")
    parser.add_argument("--limit", type=int, default=0, help="最多检查的分 P 数（0=全部）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="仅预览变更统计与抽样（默认）")
    mode.add_argument("--apply", action="store_true", help="将有变动的分 P 落库")
    args = parser.parse_args(argv)

    cfg = load_config(db_path=args.db)
    db = CorpusDB(cfg.db_path)
    res = rescore_corpus_from_cache(
        db,
        apply=bool(args.apply),
        bvid=args.bvid,
        page=args.page,
        limit=int(args.limit or 0),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
