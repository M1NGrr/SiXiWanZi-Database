"""直播回放元信息抓取、登记与本地字幕导入模块（全量转录统一交由本地 Qwen3-ASR 流水线）."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .bilibili_client import BilibiliClient
from .cleaner import clean_bcc_payload, clean_srt_text
from .config import AppConfig
from .db import CorpusDB, SubtitleRow, VideoRecord

ProgressCallback = Callable[[str], None]


@dataclass
class IngestSummary:
    run_id: str
    videos_seen: int = 0
    parts_processed: int = 0
    parts_registered: int = 0
    parts_skipped: int = 0
    parts_failed: int = 0
    errors: List[str] = field(default_factory=list)


def ingest_bvids(
    db: CorpusDB,
    config: AppConfig,
    bvids: Sequence[str],
    *,
    up_name_override: Optional[str] = None,
    pages_filter: Optional[Sequence[int]] = None,
    force: bool = False,
    expected_durations: Optional[Dict[str, int]] = None,
    check_new_parts: bool = False,
    cooldown_every: int = 30,
    cooldown_sec: float = 8.0,
    client: Optional[BilibiliClient] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> IngestSummary:
    """拉取指定 BV 号的视频与分 P 元信息并登记为 pending，供本地 Qwen3-ASR 统一转录."""
    db.init_db()
    run_id = uuid.uuid4().hex[:12]
    summary = IngestSummary(run_id=run_id)
    page_allow = set(pages_filter) if pages_filter else None

    def emit(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    own_client = client is None
    bili = client or BilibiliClient(
        cookie=config.bilibili_cookie,
        delay=config.request_delay,
        jitter=config.request_jitter,
        max_retries=config.max_retries,
    )

    fetched_network_videos = 0
    try:
        total_bvids = len(bvids)
        for idx, raw_bvid in enumerate(bvids, start=1):
            bvid = raw_bvid.strip()
            if not bvid:
                continue
            summary.videos_seen += 1

            # 断点续抓秒级预判：整部视频全部分 P 均已转录或无有效人声，且远端总时长未增长时直接跳过
            exp_dur = (
                int(expected_durations[bvid])
                if expected_durations and bvid in expected_durations and expected_durations[bvid]
                else None
            )
            if not force and page_allow is None and not check_new_parts:
                if db.is_bvid_completed(
                    bvid,
                    allow_no_subtitle=True,
                    expected_total_duration=exp_dur,
                ):
                    summary.parts_skipped += 1
                    emit(f"[{idx}/{total_bvids}] 已完整入库，跳过网络请求: {bvid}")
                    continue
                if exp_dur is not None and db.is_bvid_completed(bvid, allow_no_subtitle=True):
                    local_dur = db.get_bvid_total_duration(bvid)
                    emit(
                        f"[{idx}/{total_bvids}] 检测到远端总时长增加 "
                        f"({local_dur}s -> {exp_dur}s)，复检同 BV 新增分 P: {bvid}"
                    )

            if cooldown_every > 0 and fetched_network_videos > 0 and fetched_network_videos % cooldown_every == 0:
                emit(f"[限速冷却] 已连续抓取 {fetched_network_videos} 场，休息 {cooldown_sec:.0f} 秒降低风控风险...")
                time.sleep(cooldown_sec)
            fetched_network_videos += 1

            try:
                vinfo = bili.get_video_info(bvid)
            except Exception as exc:
                summary.parts_failed += 1
                msg = f"[{idx}/{total_bvids}] {bvid} 获取视频详情失败: {exc}"
                summary.errors.append(msg)
                emit(msg)
                db.log_ingest(run_id, bvid, 0, "failed", msg)
                continue

            up_name = up_name_override or config.resolve_up_name(
                uid=vinfo.up_uid, raw_name=vinfo.raw_up_name
            )
            extra_meta = {
                "aid": vinfo.aid,
                "desc_snippet": (vinfo.desc or "")[:500],
            }

            for p in vinfo.pages:
                if page_allow is not None and p.page not in page_allow:
                    continue
                summary.parts_processed += 1

                existing = db.get_video(vinfo.bvid, p.page)
                if existing and not force:
                    st = existing.get("subtitle_status")
                    if st in ("ok", "asr_empty", "pending", "no_subtitle"):
                        summary.parts_skipped += 1
                        emit(
                            f"[{idx}/{total_bvids}] 跳过已登记分 P ({st}): {up_name} {vinfo.bvid} P{p.page} ({vinfo.pub_date})"
                        )
                        db.log_ingest(run_id, vinfo.bvid, p.page, "skipped", f"already {st}")
                        continue

                part_dur = int(p.duration_sec or vinfo.duration_sec or 0)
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
                    subtitle_status="pending",
                    line_count=0,
                    extra_meta=extra_meta,
                )
                db.save_video_and_subtitles(vid_rec, [], replace_existing=False)
                summary.parts_registered += 1
                emit(
                    f"[{idx}/{total_bvids}] 已登记待 Qwen3 转录: {up_name} {vinfo.bvid} P{p.page} "
                    f"({vinfo.pub_date}, {part_dur}s) | {vinfo.title[:28]}"
                )
                db.log_ingest(run_id, vinfo.bvid, p.page, "pending", "registered for qwen3_asr")
    finally:
        if own_client:
            bili.close()

    return summary


def ingest_from_up(
    db: CorpusDB,
    config: AppConfig,
    up_or_uid: str,
    *,
    limit: Optional[int] = 5,
    source: str = "auto",  # auto | series | season | space
    series_id: Optional[int] = None,
    season_id: Optional[int] = None,
    keyword: str = "回放",
    title_contains: Optional[str] = None,
    since_date: Optional[str] = None,
    until_date: Optional[str] = None,
    force: bool = False,
    check_new_parts: bool = False,
    client: Optional[BilibiliClient] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> IngestSummary:
    """按 UP 主简称或 UID 拉取「直播回放」合集/系列并登记待 Qwen3 转录分 P.

    默认 source='auto'：优先使用 config/up_list.json 中已核实的「直播回放」series_id，
    直接精准拉取该成员全部回放，不混入切片/Vlog/MV！
    """
    member = config.resolve_member(up_or_uid)
    if member is not None:
        mid = member.uid
        up_name = member.up_name
        eff_series_id = series_id if series_id is not None else member.replay_series_id
        eff_season_id = season_id if season_id is not None else member.replay_season_id
    elif str(up_or_uid).strip().isdigit():
        mid = int(str(up_or_uid).strip())
        up_name = config.resolve_up_name(uid=mid)
        eff_series_id = series_id
        eff_season_id = season_id
    else:
        raise ValueError(f"无法识别 UP 主或 UID: {up_or_uid!r}")

    def emit(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    own_client = client is None
    bili = client or BilibiliClient(
        cookie=config.bilibili_cookie,
        delay=config.request_delay,
        jitter=config.request_jitter,
        max_retries=config.max_retries,
    )
    try:
        if source == "series" or (source == "auto" and eff_series_id is not None):
            if eff_series_id is None:
                raise ValueError(f"{up_name} 未配置 replay_series_id，请通过 --series-id 指定")
            emit(
                f"正在从 [{up_name}] 的「直播回放」合集/列表 (series_id={eff_series_id}) 拉取视频清单..."
            )
            briefs = bili.list_series_videos(
                mid=mid,
                series_id=eff_series_id,
                limit=limit,
                since_date=since_date,
                until_date=until_date,
            )
        elif source == "season" or (source == "auto" and eff_season_id is not None):
            if eff_season_id is None:
                raise ValueError(f"{up_name} 未配置 replay_season_id，请通过 --season-id 指定")
            emit(f"正在从 [{up_name}] 的合集 (season_id={eff_season_id}) 拉取视频清单...")
            briefs = bili.list_season_videos(
                mid=mid,
                season_id=eff_season_id,
                limit=limit,
                since_date=since_date,
                until_date=until_date,
            )
        else:
            emit(f"正在从 [{up_name}] 投稿空间按关键词 {keyword!r} 拉取视频清单...")
            briefs = bili.list_up_videos(
                mid=mid,
                limit=limit,
                keyword=keyword,
                since_date=since_date,
                until_date=until_date,
            )

        if title_contains:
            briefs = [b for b in briefs if title_contains in b.title]
        bvids = [b.bvid for b in briefs if b.bvid]
        expected_durations = {
            b.bvid: int(b.duration_sec)
            for b in briefs
            if b.bvid and int(b.duration_sec or 0) > 0
        }
        emit(f"[{up_name}] 获取到 {len(bvids)} 个回放视频，开始登记分 P 元信息...")
        return ingest_bvids(
            db,
            config,
            bvids,
            up_name_override=up_name,
            force=force,
            expected_durations=expected_durations,
            check_new_parts=check_new_parts,
            client=bili,
            progress_cb=progress_cb,
        )
    finally:
        if own_client:
            bili.close()


def ingest_local_file(
    db: CorpusDB,
    file_path: str | Path,
    *,
    up_name: str,
    bvid: str,
    page: int = 1,
    pub_date: str = "1970-01-01",
    title: str = "",
    part_title: str = "",
    scene_type: str = "unknown",
    force: bool = False,
) -> tuple[int, int]:
    """导入本地 JSON 或 SRT 字幕文件（用于离线验证或人工归档导入）."""
    db.init_db()
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"字幕文件不存在: {path}")

    suffix = path.suffix.lower()
    if suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        cleaned = clean_bcc_payload(payload, up_name=up_name, pub_date=pub_date)
        lan = "local-bcc"
    elif suffix == ".srt":
        cleaned = clean_srt_text(
            path.read_text(encoding="utf-8"), up_name=up_name, pub_date=pub_date
        )
        lan = "local-srt"
    else:
        raise ValueError(f"暂不支持的文件扩展名 {suffix}，请提供 .json (BCC) 或 .srt")

    rows = [
        SubtitleRow(
            up_name=up_name,
            bvid=bvid,
            page=page,
            pub_date=pub_date,
            start_sec=item.start_sec,
            end_sec=item.end_sec,
            content=item.content,
            scene_type=scene_type,
            is_visible=1,
            source="local_import",
        )
        for item in cleaned
    ]
    duration = int(cleaned[-1].end_sec) if cleaned else 0
    vid = VideoRecord(
        bvid=bvid,
        page=page,
        up_name=up_name,
        title=title or path.stem,
        part_title=part_title,
        pub_date=pub_date,
        duration_sec=duration,
        subtitle_lan=lan,
        subtitle_status="ok" if rows else "no_subtitle",
        line_count=len(rows),
        scene_type=scene_type,
    )
    return db.save_video_and_subtitles(vid, rows, replace_existing=force)

