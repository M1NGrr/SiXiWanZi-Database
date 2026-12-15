"""多源增量同步（官方 > 民间 > 云主机 OSS）、三方完整度交叉验证与 .hold 协同单测."""

from __future__ import annotations

import json
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from sixiwanzi_corpus.bilibili_client import SpaceVideoBrief, VideoInfo, VideoPageInfo
from sixiwanzi_corpus.config import load_config
from sixiwanzi_corpus.db import CorpusDB, SubtitleRow, VideoRecord
from sixiwanzi_corpus.incremental_staging import (
    QWEN3_LAN_TAG,
    commit_completed_from_cache,
    get_cache_queue_stats,
    parse_trim_ranges_str,
    resolve_cache_overlap_hold,
)
from sixiwanzi_corpus.multi_source import (
    deduplicate_community_pages,
    list_multi_source_events,
    parse_member_from_community_title,
    stage_incremental_multi_source,
)
from sixiwanzi_corpus.oss_bridge import (
    BEIJING_TZ,
    CloudProbeResult,
    OssLiveSession,
    OssSegmentInfo,
    get_oss_cached_wav_path,
    is_oss_bvid,
)
from sixiwanzi_corpus.search import SearchQuery, SearchService
from sixiwanzi_corpus.sessions import _member_code, parse_live_start_time
from sixiwanzi_corpus.voiceprint import classify_part_stream_scene


def _write_dummy_wav(path: Path, dur_sec: float = 0.5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = max(2000, int(16000 * dur_sec))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * n_samples)
    return path


class _FakeBilibiliClient:
    def __init__(
        self,
        *,
        series_map: Optional[Dict[int, List[SpaceVideoBrief]]] = None,
        season_map: Optional[Dict[int, List[SpaceVideoBrief]]] = None,
        upload_map: Optional[Dict[int, List[SpaceVideoBrief]]] = None,
        video_infos: Optional[Dict[str, VideoInfo]] = None,
    ):
        self.series_map = series_map or {}
        self.season_map = season_map or {}
        self.upload_map = upload_map or {}
        self.video_infos = video_infos or {}
        self.season_sort_reverse_calls: List[bool] = []

    def list_series_videos(self, mid: int, series_id: int, limit: Optional[int] = 20) -> List[SpaceVideoBrief]:
        items = self.series_map.get(mid, [])
        return items[:limit] if limit else list(items)

    def list_season_videos(
        self,
        mid: int,
        season_id: int,
        *,
        limit: Optional[int] = 20,
        sort_reverse: bool = False,
        **kwargs: Any,
    ) -> List[SpaceVideoBrief]:
        self.season_sort_reverse_calls.append(bool(sort_reverse))
        items = self.season_map.get(season_id, [])
        return items[:limit] if limit else list(items)

    def list_up_videos(self, mid: int, *, limit: Optional[int] = 20, **kwargs: Any) -> List[SpaceVideoBrief]:
        items = self.upload_map.get(mid, [])
        return items[:limit] if limit else list(items)

    def get_video_info(self, bvid: str) -> VideoInfo:
        if bvid not in self.video_infos:
            raise KeyError(f"Fake video info missing: {bvid}")
        return self.video_infos[bvid]

    def close(self) -> None:
        pass


def test_parse_member_and_deduplicate_community_pages() -> None:
    cfg = load_config()
    assert parse_member_from_community_title("【恬豆发芽了】【无弹幕】金铲铲师徒杯—26.12.20直播回放", cfg) == ("恬豆", False)
    assert parse_member_from_community_title("【四禧丸子】【无弹幕】三人行！必有斗地主天才！—26.12.20直播回放", cfg) == ("团播", True)
    assert parse_member_from_community_title("【梨安不迷路】团播大乱斗-直播录播弹幕版-2026.12.20", cfg) == ("梨安", True)
    assert parse_member_from_community_title("无关其他主播录播 2026-12-20", cfg) == (None, False)

    # 双版本多 P 去重：同时含弹幕版与纯净版，默认仅保留纯净版并算有效净时长
    pages = [
        VideoPageInfo(page=1, cid=101, part_title="20261220-190000-杂谈-弹幕版", duration_sec=7200),
        VideoPageInfo(page=2, cid=102, part_title="20261220-190000-杂谈-纯净版", duration_sec=7195),
        VideoPageInfo(page=3, cid=103, part_title="20261220-210000-杂谈-弹幕版", duration_sec=3600),
        VideoPageInfo(page=4, cid=104, part_title="20261220-210000-杂谈-纯净版", duration_sec=3598),
    ]
    sel, eff_dur = deduplicate_community_pages(pages, prefer_clean=True)
    assert sel == [2, 4]
    assert eff_dur == 7195 + 3598


def test_multi_source_fastpath_official_complete(tmp_path: Path) -> None:
    """官方回放已上架且相对 OSS 完整（>=93% 或差值 <=600s）-> 当晚零延迟直通入队."""
    cfg = load_config()
    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()

    td_uid = cfg.members_by_name["恬豆"].uid
    off_bvid = "BV1OFF20261220"
    bili = _FakeBilibiliClient(
        series_map={
            td_uid: [
                SpaceVideoBrief(
                    bvid=off_bvid,
                    title="【直播回放】金铲铲师徒杯 2026年12月20日18点场",
                    pub_ts=1797760800,
                    pub_date="2026-12-20",
                    duration_sec=15200,
                    author="恬豆发芽了",
                    mid=td_uid,
                )
            ]
        },
        video_infos={
            off_bvid: VideoInfo(
                bvid=off_bvid,
                aid=1,
                title="【直播回放】金铲铲师徒杯 2026年12月20日18点场",
                desc="",
                up_uid=td_uid,
                raw_up_name="恬豆发芽了",
                pub_ts=1797760800,
                pub_date="2026-12-20",
                duration_sec=15200,
                pages=[VideoPageInfo(page=1, cid=111, part_title="P1", duration_sec=15200)],
            )
        },
    )

    oss_probe = CloudProbeResult(
        ok=True,
        cloud_host="fake-host",
        recorder_busy=False,
        sessions=[
            OssLiveSession(
                job_name="23771189-20261220175800",
                room_id="23771189",
                broadcaster="恬豆发芽了",
                live_date="2026-12-20",
                platform_start=1797760680,
                recorded_duration_sec=15350.0,
                result="complete_within_60_seconds",
                expires_at="2026-12-23T23:59:00+08:00",
                segments=[
                    OssSegmentInfo(
                        index=1,
                        filename="金铲铲师徒杯+2026-12-20+17-58-00.flv",
                        oss_key="staging/live/恬豆发芽了/2026-12-20/金铲铲师徒杯+2026-12-20+17-58-00.flv",
                        duration_sec=15350.0,
                        bytes_size=1024,
                        exists_in_oss=True,
                    )
                ],
            )
        ],
    )

    now_day0 = datetime(2026, 12, 20, 21, 0, tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    res = stage_incremental_multi_source(
        main_db,
        cache_db,
        cfg,
        now_utc=now_day0,
        client=bili,
        probe_oss_fn=lambda **kw: oss_probe,
        audio_cache_dir=tmp_path / "oss_audio",
    )
    assert res["status"] == "ok"
    assert res["events_staged"] == 1
    assert res["events_observing"] == 0
    assert res["parts_staged_pending"] == 1
    assert cache_db.get_video(off_bvid, 1) is not None
    assert bili.season_sort_reverse_calls and all(bili.season_sort_reverse_calls)


def test_multi_source_cooldown_then_community_beats_incomplete_official_and_oss(tmp_path: Path) -> None:
    """官方残缺 -> 冷静期观察 -> OSS 到期日 21:00 拍板选用完整民间无弹幕源（保证 B 站跳转）."""
    cfg = load_config()
    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()

    td_uid = cfg.members_by_name["恬豆"].uid
    off_bv = "BV1OFFSHORT"
    kiku_bv = "BV1KIKUFULL"
    danmu_bv = "BV1DANMUFULL"

    bili = _FakeBilibiliClient(
        series_map={
            td_uid: [
                SpaceVideoBrief(
                    bvid=off_bv,
                    title="【直播回放】迈阿密风云 2026年12月20日19点场",
                    pub_ts=1797764400,
                    pub_date="2026-12-20",
                    duration_sec=6000,  # 严重残缺（仅 1.6h）
                    author="恬豆发芽了",
                    mid=td_uid,
                )
            ]
        },
        season_map={
            8601442: [
                SpaceVideoBrief(
                    bvid=kiku_bv,
                    title="【恬豆发芽了】【无弹幕】迈阿密风云—26.12.20直播回放",
                    pub_ts=1797790000,
                    pub_date="2026-12-21",
                    duration_sec=18020,
                    author="小海獭kiku",
                    mid=3691006457285517,
                )
            ]
        },
        upload_map={
            1497560529: [
                SpaceVideoBrief(
                    bvid=danmu_bv,
                    title="【恬豆发芽了】迈阿密风云-直播录播弹幕版-2026.12.20",
                    pub_ts=1797785000,
                    pub_date="2026-12-21",
                    duration_sec=17980,
                    author="丸子弹幕版录播机",
                    mid=1497560529,
                )
            ]
        },
        video_infos={
            kiku_bv: VideoInfo(
                bvid=kiku_bv,
                aid=2,
                title="【恬豆发芽了】【无弹幕】迈阿密风云—26.12.20直播回放",
                desc="",
                up_uid=3691006457285517,
                raw_up_name="小海獭kiku",
                pub_ts=1797790000,
                pub_date="2026-12-21",
                duration_sec=18020,
                pages=[VideoPageInfo(page=1, cid=201, part_title="P1", duration_sec=18020)],
            ),
            danmu_bv: VideoInfo(
                bvid=danmu_bv,
                aid=3,
                title="【恬豆发芽了】迈阿密风云-直播录播弹幕版-2026.12.20",
                desc="",
                up_uid=1497560529,
                raw_up_name="丸子弹幕版录播机",
                pub_ts=1797785000,
                pub_date="2026-12-21",
                duration_sec=17980,
                pages=[VideoPageInfo(page=1, cid=301, part_title="P1", duration_sec=17980)],
            ),
        },
    )

    oss_probe = CloudProbeResult(
        ok=True,
        cloud_host="fake-host",
        recorder_busy=False,
        sessions=[
            OssLiveSession(
                job_name="23771189-20261220190000",
                room_id="23771189",
                broadcaster="恬豆发芽了",
                live_date="2026-12-20",
                platform_start=1797764400,
                recorded_duration_sec=18000.0,
                result="complete_within_60_seconds",
                expires_at="2026-12-23T23:59:00+08:00",
                segments=[
                    OssSegmentInfo(
                        index=1,
                        filename="迈阿密风云+2026-12-20+19-00-00.flv",
                        oss_key="staging/live/恬豆发芽了/2026-12-20/迈阿密风云+2026-12-20+19-00-00.flv",
                        duration_sec=18000.0,
                        bytes_size=1024,
                        exists_in_oss=True,
                    )
                ],
            )
        ],
    )

    # 第 1 天 21:00：官方残缺，冷静期观察不入队
    day1 = datetime(2026, 12, 21, 21, 0, tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    res1 = stage_incremental_multi_source(
        main_db, cache_db, cfg, now_utc=day1, client=bili, probe_oss_fn=lambda **kw: oss_probe
    )
    assert res1["events_observing"] == 1
    assert res1["parts_staged_pending"] == 0
    assert cache_db.get_video(off_bv, 1) is None

    # 第 3 天（到期日 2026-12-23）21:00：官方仍残缺 -> 拍板选用 @小海獭kiku（无弹幕完整版，优于弹幕版与 OSS）
    day3 = datetime(2026, 12, 23, 21, 0, tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    res3 = stage_incremental_multi_source(
        main_db, cache_db, cfg, now_utc=day3, client=bili, probe_oss_fn=lambda **kw: oss_probe
    )
    assert res3["events_staged"] == 1
    assert res3["parts_staged_pending"] == 1
    assert cache_db.get_video(kiku_bv, 1) is not None
    assert cache_db.get_video(off_bv, 1) is None
    assert cache_db.get_video(danmu_bv, 1) is None


def test_multi_source_oss_fallback_hold_busy_then_commit_and_search(tmp_path: Path) -> None:
    """官方与民间均缺失 -> 到期日 21:00 先挂 .hold 避让直播 -> 空闲抽音频 -> 释放 .hold -> 合入并清空跳转链接."""
    cfg = load_config()
    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()
    audio_dir = tmp_path / "oss_audio"

    bili = _FakeBilibiliClient()
    hold_log: List[str] = []

    def fake_set_hold(broadcaster: str, live_date: str, **kw: Any) -> bool:
        hold_log.append(f"SET:{broadcaster}/{live_date}")
        return True

    def fake_clear_hold(broadcaster: str, live_date: str, **kw: Any) -> bool:
        hold_log.append(f"CLEAR:{broadcaster}/{live_date}")
        return True

    def fake_extract_wav(oss_key: str, out_wav: Path, **kw: Any) -> Path:
        return _write_dummy_wav(out_wav)

    def _make_probe(busy: bool, held: bool) -> CloudProbeResult:
        return CloudProbeResult(
            ok=True,
            cloud_host="fake-host",
            recorder_busy=busy,
            busy_rooms=["沐霂是MUMU呀"] if busy else [],
            sessions=[
                OssLiveSession(
                    job_name="23771189-20261220200000",
                    room_id="23771189",
                    broadcaster="恬豆发芽了",
                    live_date="2026-12-20",
                    platform_start=1797768000,
                    recorded_duration_sec=7200.0,
                    result="complete_within_60_seconds",
                    expires_at="2026-12-23T23:59:00+08:00",
                    held=held,
                    segments=[
                        OssSegmentInfo(
                            index=1,
                            filename="深夜电台+2026-12-20+20-00-00.flv",
                            oss_key="staging/live/恬豆发芽了/2026-12-20/深夜电台+2026-12-20+20-00-00.flv",
                            duration_sec=3600.0,
                            bytes_size=1024,
                            exists_in_oss=True,
                        ),
                        OssSegmentInfo(
                            index=2,
                            filename="深夜电台+2026-12-20+21-00-00.flv",
                            oss_key="staging/live/恬豆发芽了/2026-12-20/深夜电台+2026-12-20+21-00-00.flv",
                            duration_sec=3600.0,
                            bytes_size=1024,
                            exists_in_oss=True,
                        ),
                    ],
                )
            ],
        )

    day3 = datetime(2026, 12, 23, 21, 0, tzinfo=BEIJING_TZ).astimezone(timezone.utc)

    # 1) 第一次：云主机正在录制 -> 立即写 .hold 保护文件，并标记 waiting_cloud_idle 不抢资源
    res_busy = stage_incremental_multi_source(
        main_db,
        cache_db,
        cfg,
        now_utc=day3,
        client=bili,
        probe_oss_fn=lambda **kw: _make_probe(busy=True, held=False),
        set_hold_fn=fake_set_hold,
        clear_hold_fn=fake_clear_hold,
        extract_wav_fn=fake_extract_wav,
        audio_cache_dir=audio_dir,
    )
    assert res_busy["events_waiting_cloud_idle"] == 1
    assert res_busy["parts_staged_pending"] == 0
    assert hold_log == ["SET:恬豆发芽了/2026-12-20"]

    # 2) 第二次：云主机空闲 -> 内网抽取 2 段 WAV 到本地 -> 立即释放 .hold -> 登记 2 个 OSS_* 分 P
    res_idle = stage_incremental_multi_source(
        main_db,
        cache_db,
        cfg,
        now_utc=day3 + timedelta(hours=1),
        client=bili,
        probe_oss_fn=lambda **kw: _make_probe(busy=False, held=True),
        set_hold_fn=fake_set_hold,
        clear_hold_fn=fake_clear_hold,
        extract_wav_fn=fake_extract_wav,
        audio_cache_dir=audio_dir,
    )
    assert res_idle["events_staged"] == 1
    assert res_idle["parts_staged_pending"] == 2
    assert hold_log == ["SET:恬豆发芽了/2026-12-20", "CLEAR:恬豆发芽了/2026-12-20"]

    synth_bvid = "OSS_20261220_TD_01"
    assert is_oss_bvid(synth_bvid)
    v1 = cache_db.get_video(synth_bvid, 1)
    v2 = cache_db.get_video(synth_bvid, 2)
    assert v1 is not None and v2 is not None
    wav1 = get_oss_cached_wav_path(synth_bvid, 1, cache_dir=audio_dir)
    wav2 = get_oss_cached_wav_path(synth_bvid, 2, cache_dir=audio_dir)
    assert wav1.exists() and wav2.exists()

    # 模拟完成 Qwen3-ASR + 声纹 + 歌词过滤，合入主库
    for p in (1, 2):
        rec = VideoRecord(
            bvid=synth_bvid,
            page=p,
            cid=None,
            up_uid=cfg.members_by_name["恬豆"].uid,
            up_name="恬豆",
            raw_up_name="恬豆发芽了",
            title="深夜电台",
            part_title=f"深夜电台+2026-12-20+{19+p:02d}-00-00",
            pub_date="2026-12-20",
            pub_ts=1797768000,
            duration_sec=3600,
            subtitle_lan=QWEN3_LAN_TAG,
            subtitle_status="ok",
            line_count=1,
            extra_meta=json.loads(cache_db.get_video(synth_bvid, p)["extra_meta"]),
        )
        cache_db.save_video_and_subtitles(
            rec,
            [
                SubtitleRow(
                    up_name="恬豆",
                    bvid=synth_bvid,
                    page=p,
                    pub_date="2026-12-20",
                    start_sec=10.0,
                    end_sec=13.0,
                    content=f"晚上好这里是第{p}段深夜电台测试台词",
                )
            ],
            replace_existing=True,
        )
        with cache_db.session() as conn:
            conn.execute(
                "UPDATE videos SET voiceprint_status='done', song_filter_status='done' WHERE bvid=? AND page=?",
                (synth_bvid, p),
            )

    commit_res = commit_completed_from_cache(main_db, cache_db, optimize_main=True)
    assert commit_res["committed_ok_parts"] == 2

    # 合入后事件自动结案为 committed
    ev_dump = list_multi_source_events(cache_db, include_committed=True)
    assert ev_dump["counts"].get("committed", 0) >= 1

    # 检索 OSS 条目：jump_url/video_url 为空且标记不可外部跳转
    svc = SearchService(main_db)
    sres = svc.search(SearchQuery(q="深夜电台测试台词"))
    assert sres["pagination"]["total"] == 2
    it0 = sres["items"][0]
    assert it0["bvid"] == synth_bvid
    assert it0["jump_url"] == ""
    assert it0["video_url"] == ""
    assert it0["is_external_playable"] is False

    stats = main_db.get_stats()
    assert stats["latest_video"]["bvid"] == synth_bvid
    assert stats["latest_video"]["video_url"] == ""
    assert stats["latest_video"]["is_external_playable"] is False


def test_community_standalone_group_stream_attribution_and_session_parsing(tmp_path: Path) -> None:
    """无成员房匹配的民间【四禧丸子】团播 -> 归属为 up_name='团播', scene_type='group'，且声纹保留 group."""
    cfg = load_config()
    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()

    grp_bv = "BV1GRP20261221"
    bili = _FakeBilibiliClient(
        season_map={
            8601442: [
                SpaceVideoBrief(
                    bvid=grp_bv,
                    title="【四禧丸子】【无弹幕】尖叫浴场特别篇—26.12.21直播回放",
                    pub_ts=1797860000,
                    pub_date="2026-12-21",
                    duration_sec=7100,
                    author="小海獭kiku",
                    mid=3691006457285517,
                )
            ]
        },
        video_infos={
            grp_bv: VideoInfo(
                bvid=grp_bv,
                aid=9,
                title="【四禧丸子】【无弹幕】尖叫浴场特别篇—26.12.21直播回放",
                desc="",
                up_uid=3691006457285517,
                raw_up_name="小海獭kiku",
                pub_ts=1797860000,
                pub_date="2026-12-21",
                duration_sec=7100,
                pages=[VideoPageInfo(page=1, cid=901, part_title="P1", duration_sec=7100)],
            )
        },
    )

    t0 = datetime(2026, 12, 21, 21, 0, tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    r0 = stage_incremental_multi_source(
        main_db, cache_db, cfg, now_utc=t0, client=bili, enable_oss=False
    )
    assert r0["events_observing"] == 1

    # 满 48 小时后仍无官方上架 -> 选用民间无弹幕源，归属为 团播 + scene_type='group'
    r2 = stage_incremental_multi_source(
        main_db, cache_db, cfg, now_utc=t0 + timedelta(hours=49), client=bili, enable_oss=False
    )
    assert r2["events_staged"] == 1
    vrow = cache_db.get_video(grp_bv, 1)
    assert vrow is not None
    assert vrow["up_name"] == "团播"
    assert vrow["scene_type"] == "group"

    # 声纹分类器保留 up_name='团播' 的 group 标签
    cls_res = classify_part_stream_scene([], up_name="团播", title=vrow["title"])
    assert cls_res["scene_type"] == "group"

    # sessions.py 对 团播 前缀与 OSS `+` 分隔时间解析
    assert _member_code("团播") == "grp"
    dt_oss, prec_oss = parse_live_start_time("金铲铲师徒杯+2026-12-12+17-58-18")
    assert prec_oss == "second"
    assert dt_oss == datetime(2026, 12, 12, 17, 58, 18)


def test_oss_strict_segment_verification_rejects_partial_oss(tmp_path: Path) -> None:
    """OSS 分段只要缺失一段或字节数与 report.json 不符，严禁拉取半成品."""
    cfg = load_config()
    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()

    bili = _FakeBilibiliClient()
    extract_called: List[str] = []

    partial_probe = CloudProbeResult(
        ok=True,
        cloud_host="fake-host",
        recorder_busy=False,
        sessions=[
            OssLiveSession(
                job_name="23771189-20261220200000",
                room_id="23771189",
                broadcaster="恬豆发芽了",
                live_date="2026-12-20",
                platform_start=1797768000,
                recorded_duration_sec=7200.0,
                result="complete_within_60_seconds",
                expires_at="2026-12-23T23:59:00+08:00",
                segment_count=2,
                all_segments_verified=False,
                segments=[
                    OssSegmentInfo(
                        index=1,
                        filename="深夜电台+2026-12-20+20-00-00.flv",
                        oss_key="staging/live/恬豆发芽了/2026-12-20/深夜电台+2026-12-20+20-00-00.flv",
                        duration_sec=3600.0,
                        bytes_size=2048,
                        exists_in_oss=True,
                        oss_size=2048,
                        size_matches=True,
                    ),
                    OssSegmentInfo(
                        index=2,
                        filename="深夜电台+2026-12-20+21-00-00.flv",
                        oss_key="staging/live/恬豆发芽了/2026-12-20/深夜电台+2026-12-20+21-00-00.flv",
                        duration_sec=3600.0,
                        bytes_size=2048,
                        exists_in_oss=False,
                        oss_size=0,
                        size_matches=False,
                    ),
                ],
            )
        ],
    )

    day3 = datetime(2026, 12, 23, 21, 0, tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    res = stage_incremental_multi_source(
        main_db,
        cache_db,
        cfg,
        now_utc=day3,
        client=bili,
        probe_oss_fn=lambda **kw: partial_probe,
        extract_wav_fn=lambda oss_key, out_wav, **kw: (extract_called.append(oss_key), _write_dummy_wav(out_wav))[1],
        audio_cache_dir=tmp_path / "oss_audio",
    )
    assert res["parts_staged_pending"] == 0
    assert extract_called == []


def test_official_fastpath_deferred_while_cloud_uploading_oss(tmp_path: Path) -> None:
    """云主机仍在上传 OSS（尚未生成 report.json）时，即使官方先上架也暂缓直通，防残缺官方抢跑."""
    cfg = load_config()
    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()

    td_uid = cfg.members_by_name["恬豆"].uid
    off_bv = "BV1FASTGUARD1"
    bili = _FakeBilibiliClient(
        series_map={
            td_uid: [
                SpaceVideoBrief(
                    bvid=off_bv,
                    title="【直播回放】刚下播前半场 2026年12月20日19点场",
                    pub_ts=1797764400,
                    pub_date="2026-12-20",
                    duration_sec=5400,
                    author="恬豆发芽了",
                    mid=td_uid,
                )
            ]
        },
        video_infos={
            off_bv: VideoInfo(
                bvid=off_bv,
                aid=77,
                title="【直播回放】刚下播前半场 2026年12月20日19点场",
                desc="",
                up_uid=td_uid,
                raw_up_name="恬豆发芽了",
                pub_ts=1797764400,
                pub_date="2026-12-20",
                duration_sec=5400,
                pages=[VideoPageInfo(page=1, cid=771, part_title="P1", duration_sec=5400)],
            )
        },
    )

    uploading_probe = CloudProbeResult(
        ok=True,
        cloud_host="fake-host",
        recorder_busy=False,
        in_progress_jobs=[
            {
                "job_name": "23771189-20261220190000",
                "room_id": "23771189",
                "broadcaster": "恬豆发芽了",
                "live_date": "2026-12-20",
            }
        ],
        sessions=[],
    )

    t0 = datetime(2026, 12, 20, 21, 0, tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    res = stage_incremental_multi_source(
        main_db,
        cache_db,
        cfg,
        now_utc=t0,
        client=bili,
        probe_oss_fn=lambda **kw: uploading_probe,
    )
    assert res["events_observing"] == 1
    assert res["parts_staged_pending"] == 0
    assert cache_db.get_video(off_bv, 1) is None


def test_commit_overlap_gate_partial_and_duplicate_hold_then_resolve(tmp_path: Path) -> None:
    """合入前分 P 级 FTS5 重叠门禁：放行干净 P1，暂扣重叠 P2/P3，并验证 replace 与 discard 裁决."""
    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()

    # 主库已存在官方前半场 BV1MAINHALF
    shared_lines = [
        f"今晚大家一起玩金铲铲师徒杯第{i}回合这波三星五费太离谱了吧"
        for i in range(1, 25)
    ]
    main_rec = VideoRecord(
        bvid="BV1MAINHALF",
        page=1,
        cid=10,
        up_uid=1660392980,
        up_name="恬豆",
        raw_up_name="恬豆发芽了",
        title="【直播回放】金铲铲师徒杯 2026年12月20日",
        part_title="P1",
        pub_date="2026-12-20",
        pub_ts=1797764400,
        duration_sec=7200,
        subtitle_lan=QWEN3_LAN_TAG,
        subtitle_status="ok",
        line_count=len(shared_lines),
    )
    main_db.save_video_and_subtitles(
        main_rec,
        [
            SubtitleRow(
                up_name="恬豆",
                bvid="BV1MAINHALF",
                page=1,
                pub_date="2026-12-20",
                start_sec=float(i * 10),
                end_sec=float(i * 10 + 4),
                content=txt,
            )
            for i, txt in enumerate(shared_lines, start=1)
        ],
        replace_existing=True,
    )

    # 缓存库完成一个 3 分 P 的民间录播：
    #   P1：完全独有的后半场（应直接放行合入主库）
    #   P2：与主库高度重合（应暂扣为 duplicate_hold）
    #   P3：前半与主库重叠、后半为独有内容（应暂扣为 partial_overlap_hold）
    comm_bv = "BV1COMMOVERLAP"
    p1_lines = [f"这里是官方完全漏录的深夜杂谈独有段落第{i}句讲讲今天吃到的好吃火锅" for i in range(1, 21)]
    p2_lines = list(shared_lines)
    p3_lines = shared_lines[:10] + [f"后面这段是民间独家补录的新游戏实况内容第{i}句非常精彩" for i in range(1, 15)]

    for pg, lines in ((1, p1_lines), (2, p2_lines), (3, p3_lines)):
        rec = VideoRecord(
            bvid=comm_bv,
            page=pg,
            cid=200 + pg,
            up_uid=3691006457285517,
            up_name="恬豆",
            raw_up_name="小海獭kiku",
            title="【恬豆发芽了】金铲铲师徒杯完整版",
            part_title=f"P{pg}",
            pub_date="2026-12-20",
            pub_ts=1797764400,
            duration_sec=3600,
            subtitle_lan=QWEN3_LAN_TAG,
            subtitle_status="ok",
            line_count=len(lines),
        )
        cache_db.save_video_and_subtitles(
            rec,
            [
                SubtitleRow(
                    up_name="恬豆",
                    bvid=comm_bv,
                    page=pg,
                    pub_date="2026-12-20",
                    start_sec=float(i * 10 + 2),
                    end_sec=float(i * 10 + 6),
                    content=txt,
                )
                for i, txt in enumerate(lines, start=1)
            ],
            replace_existing=True,
        )
        with cache_db.session() as conn:
            conn.execute(
                "UPDATE videos SET voiceprint_status='done', song_filter_status='done' WHERE bvid=? AND page=?",
                (comm_bv, pg),
            )

    cres = commit_completed_from_cache(main_db, cache_db, optimize_main=True, check_overlap=True)
    assert cres["committed_ok_parts"] == 1
    assert cres["overlap_held_parts"] == 2
    assert main_db.get_video(comm_bv, 1) is not None
    assert main_db.get_video(comm_bv, 2) is None
    assert main_db.get_video(comm_bv, 3) is None

    hold_kinds = {h["page"]: h["hold_kind"] for h in cres["overlap_holds"]}
    assert hold_kinds[2] == "duplicate_hold"
    assert hold_kinds[3] == "partial_overlap_hold"

    # 暂扣分 P 不会反复触发 GPU 或 commit 循环
    qstats = get_cache_queue_stats(cache_db)
    assert qstats["overlap_hold_parts"] == 2
    assert qstats["has_gpu_work"] is False
    assert qstats["has_commit_work"] is False

    # 裁决 1：丢弃高度重复的 P2
    d_res = resolve_cache_overlap_hold(main_db, cache_db, comm_bv, "discard", pages=[2])
    assert d_res["status"] == "discarded"
    assert cache_db.get_video(comm_bv, 2) is None
    assert main_db.get_video(comm_bv, 2) is None

    # 裁决 2：用含独有内容的 P3 替换并软隐藏主库旧残缺 BV1MAINHALF
    r_res = resolve_cache_overlap_hold(main_db, cache_db, comm_bv, "replace", pages=[3])
    assert r_res["status"] == "replaced"
    assert "BV1MAINHALF" in r_res["hidden_main_bvids"]
    assert main_db.get_video(comm_bv, 3) is not None
    old_main = main_db.get_video("BV1MAINHALF", 1)
    assert old_main is not None and int(old_main["is_visible"]) == 0


def test_partial_overlap_trim_merge_after_and_before_session_ordering(tmp_path: Path) -> None:
    """验证单分 P 局部重叠：自动算边界 -> trim-merge 裁掉重叠行保留原时间戳 -> 并入同一场 live_session 且排好先后序."""
    assert parse_trim_ranges_str("0-3604,02:00:00-02:10:05") == [(0.0, 3604.0), (7200.0, 7805.0)]

    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()

    # ── 场景 1：官方录前半（0~1000s），民间录后半（0~1000s，其中 0~400s 与官方 600~1000s 重叠，450~1000s 独有）──
    off_only = [
        (float(i * 30), f"官方前半场独有开场闲聊话题第{i}句今天天气非常不错")
        for i in range(1, 16)
    ]  # 30s..450s
    overlap_mid = [
        (float(600 + i * 25), f"官方和民间都录到的中间重叠段经典台词第{i}句四禧丸子冲冲冲")
        for i in range(1, 15)
    ]  # 官方 625s..950s；对应民间 25s..350s (offset = +600s)
    comm_only_after = [
        (float(450 + i * 30), f"官方漏掉的民间后半场独家收尾剧情第{i}句真的太好笑了")
        for i in range(1, 16)
    ]  # 民间 480s..900s

    main_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFFFIRST",
            page=1,
            cid=11,
            up_uid=1660392980,
            up_name="恬豆",
            raw_up_name="恬豆发芽了",
            title="【直播回放】星露谷物语 2026年12月22日19点场",
            part_title="P1",
            pub_date="2026-12-22",
            pub_ts=1797937200,
            duration_sec=1000,
            subtitle_lan=QWEN3_LAN_TAG,
            subtitle_status="ok",
            line_count=len(off_only) + len(overlap_mid),
        ),
        [
            SubtitleRow(
                up_name="恬豆",
                bvid="BV1OFFFIRST",
                page=1,
                pub_date="2026-12-22",
                start_sec=t,
                end_sec=t + 4.0,
                content=txt,
            )
            for t, txt in (off_only + overlap_mid)
        ],
        replace_existing=True,
    )

    comm_rows_1 = [(t - 600.0, txt) for t, txt in overlap_mid] + comm_only_after
    cache_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1COMMSECOND",
            page=1,
            cid=22,
            up_uid=3691006457285517,
            up_name="恬豆",
            raw_up_name="小海獭kiku",
            title="【恬豆发芽了】星露谷物语后半补档",
            part_title="P1",
            pub_date="2026-12-22",
            pub_ts=1797937200,
            duration_sec=1000,
            subtitle_lan=QWEN3_LAN_TAG,
            subtitle_status="ok",
            line_count=len(comm_rows_1),
        ),
        [
            SubtitleRow(
                up_name="恬豆",
                bvid="BV1COMMSECOND",
                page=1,
                pub_date="2026-12-22",
                start_sec=t,
                end_sec=t + 4.0,
                content=txt,
            )
            for t, txt in comm_rows_1
        ],
        replace_existing=True,
    )
    with cache_db.session() as conn:
        conn.execute(
            "UPDATE videos SET voiceprint_status='done', song_filter_status='done' WHERE bvid='BV1COMMSECOND'"
        )

    c1 = commit_completed_from_cache(main_db, cache_db, check_overlap=True)
    assert c1["overlap_held_parts"] == 1
    hold1 = c1["overlap_holds"][0]
    assert hold1["hold_kind"] == "partial_overlap_hold"
    plan1 = hold1["trim_plan"]
    assert plan1["can_trim"] is True
    assert plan1["relative_order"] == "after"
    assert plan1["trimmed_lines"] == len(overlap_mid)
    assert plan1["kept_lines"] == len(comm_only_after)

    # 执行一键 trim-merge
    tm1 = resolve_cache_overlap_hold(main_db, cache_db, "BV1COMMSECOND", "trim-merge", pages=[1])
    assert tm1["status"] == "trim_merged"
    assert len(tm1["merged_sessions"]) == 1
    ms1 = tm1["merged_sessions"][0]
    assert ms1["trimmed_lines"] == len(overlap_mid)
    assert ms1["kept_lines"] == len(comm_only_after)
    assert ms1["segment_order"] == 2

    # 验证检索：重叠台词仅命中官方 1 次；独有台词命中民间且保留原精确跳转时间戳 (>=480s)
    svc = SearchService(main_db)
    ov_hits = svc.search(SearchQuery(q="中间重叠段经典台词第5句"))
    assert ov_hits["pagination"]["total"] == 1
    assert ov_hits["items"][0]["bvid"] == "BV1OFFFIRST"

    uniq_hits = svc.search(SearchQuery(q="民间后半场独家收尾剧情第1句"))
    assert uniq_hits["pagination"]["total"] == 1
    assert uniq_hits["items"][0]["bvid"] == "BV1COMMSECOND"
    assert uniq_hits["items"][0]["start_sec"] == 480.0
    assert "t=480" in uniq_hits["items"][0]["jump_url"]

    # 验证 extra_meta 记录了 trimmed_overlap_intervals 且两个 BV 归入同一个 live_session
    v_comm = main_db.get_video("BV1COMMSECOND", 1)
    assert v_comm is not None
    meta_comm = json.loads(v_comm["extra_meta"])
    assert len(meta_comm.get("trimmed_overlap_intervals") or []) == 1

    with main_db.session() as conn:
        segs = conn.execute(
            """
            SELECT bvid, page, segment_order FROM session_video_segments
             WHERE session_id = ?
             ORDER BY segment_order ASC
            """,
            (ms1["session_id"],),
        ).fetchall()
    assert [(r["bvid"], int(r["segment_order"])) for r in segs] == [
        ("BV1OFFFIRST", 1),
        ("BV1COMMSECOND", 2),
    ]

    # ── 场景 2：民间录前半 + 尾部重叠官方头部（relative_order == 'before' -> 民间自动排第 1 位，官方顺延第 2 位）──
    off2_head = [
        (float(i * 25), f"周三场官方开头与民间尾部重叠的对白第{i}句大家晚上好呀")
        for i in range(1, 15)
    ]  # 官方 25s..350s
    off2_tail = [
        (float(450 + i * 30), f"周三场官方后半场独有唱歌互动聊天第{i}句太棒了")
        for i in range(1, 12)
    ]
    comm2_head = [
        (float(i * 30), f"周三场官方漏录的民间开场热身前半段第{i}句欢迎来到直播间")
        for i in range(1, 15)
    ]  # 民间 30s..420s
    comm2_overlap_tail = [(t + 500.0, txt) for t, txt in off2_head]  # 民间 525s..850s

    main_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFFSECOND2",
            page=1,
            cid=33,
            up_uid=1878154667,
            up_name="沐霂",
            raw_up_name="沐霂是MUMU呀",
            title="【直播回放】周三杂谈 2026年12月23日20点场",
            part_title="P1",
            pub_date="2026-12-23",
            pub_ts=1798027200,
            duration_sec=900,
            subtitle_lan=QWEN3_LAN_TAG,
            subtitle_status="ok",
            line_count=len(off2_head) + len(off2_tail),
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1OFFSECOND2",
                page=1,
                pub_date="2026-12-23",
                start_sec=t,
                end_sec=t + 4.0,
                content=txt,
            )
            for t, txt in (off2_head + off2_tail)
        ],
        replace_existing=True,
    )

    cache_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1COMMFIRST2",
            page=1,
            cid=44,
            up_uid=3691006457285517,
            up_name="沐霂",
            raw_up_name="小海獭kiku",
            title="【沐霂是MUMU呀】周三杂谈前半补档",
            part_title="P1",
            pub_date="2026-12-23",
            pub_ts=1798027200,
            duration_sec=900,
            subtitle_lan=QWEN3_LAN_TAG,
            subtitle_status="ok",
            line_count=len(comm2_head) + len(comm2_overlap_tail),
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1COMMFIRST2",
                page=1,
                pub_date="2026-12-23",
                start_sec=t,
                end_sec=t + 4.0,
                content=txt,
            )
            for t, txt in (comm2_head + comm2_overlap_tail)
        ],
        replace_existing=True,
    )
    with cache_db.session() as conn:
        conn.execute(
            "UPDATE videos SET voiceprint_status='done', song_filter_status='done' WHERE bvid='BV1COMMFIRST2'"
        )

    c2 = commit_completed_from_cache(main_db, cache_db, check_overlap=True)
    assert c2["overlap_held_parts"] == 1
    assert c2["overlap_holds"][0]["trim_plan"]["relative_order"] == "before"

    tm2 = resolve_cache_overlap_hold(main_db, cache_db, "BV1COMMFIRST2", "trim-merge", pages=[1])
    assert tm2["status"] == "trim_merged"
    ms2 = tm2["merged_sessions"][0]
    assert ms2["segment_order"] == 1
    with main_db.session() as conn:
        segs2 = conn.execute(
            """
            SELECT bvid, page, segment_order FROM session_video_segments
             WHERE session_id = ?
             ORDER BY segment_order ASC
            """,
            (ms2["session_id"],),
        ).fetchall()
    assert [(r["bvid"], int(r["segment_order"])) for r in segs2] == [
        ("BV1COMMFIRST2", 1),
        ("BV1OFFSECOND2", 2),
    ]


def test_multi_source_dual_clean_community_sources_and_yuguang_title_norm(tmp_path: Path) -> None:
    """多位无弹幕民间 UP（小海獭kiku + 愉光Omega）归并入同一 event_key，且愉光标题能干净归一化并参与完整度裁决."""
    from sixiwanzi_corpus.multi_source import normalize_live_title
    from sixiwanzi_corpus.sessions import clean_session_title

    # 1. 愉光Omega 典型标题清洗 & 归一化验证
    assert (
        clean_session_title("【梨安不迷路】录播(无弹幕)| 【GTA6】清纯女大初次玩~~~-2026-11-22 16-33-40-308~")
        == "【GTA6】清纯女大初次玩"
    )
    assert (
        clean_session_title("【梨安不迷路】录播(无弹幕)|2026-12-15 17-59-10 一起看回魂夜！！")
        == "一起看回魂夜！！"
    )
    assert (
        clean_session_title("【恬豆】直播回放|旅行小豆回来啦！|2025-5-13")
        == "旅行小豆回来啦！"
    )
    assert normalize_live_title("【梨安不迷路】录播(无弹幕)|2026-12-15 17-59-10 一起看回魂夜！！") == "一起看回魂夜"

    # 2. 双无弹幕民间 UP 同场归并：小海獭残缺(3600s) vs 愉光完整(14400s) -> 归入同一 event_key 且满 48h 选中愉光完整版
    cfg = load_config()
    assert any(s.uid == 3546873990219945 and s.enabled for s in cfg.community_sources)

    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    main_db.init_db()
    cache_db.init_db()

    kiku_bv = "BV1KIKUSHORT"
    yg_bv = "BV1YUGUANFULL"
    yg_mirror_bv = "BV1YUGUANMIRR"
    bili = _FakeBilibiliClient()
    bili.season_map[8601442] = [
        SpaceVideoBrief(
            bvid=kiku_bv,
            title="【梨安不迷路】【无弹幕】一起看回魂夜！！—26.12.22直播回放",
            pub_ts=1797940800,
            pub_date="2026-12-22",
            duration_sec=3600,
            author="小海獭kiku",
            mid=3691006457285517,
        )
    ]
    bili.upload_map[3546873990219945] = [
        SpaceVideoBrief(
            bvid=yg_bv,
            title="【梨安不迷路】录播(无弹幕)|2026-12-22 18-00-10 一起看回魂夜！！",
            pub_ts=1797940900,
            pub_date="2026-12-22",
            duration_sec=14400,
            author="愉光Omega",
            mid=3546873990219945,
        ),
        SpaceVideoBrief(
            bvid=yg_mirror_bv,
            title="【梨安不迷路】录播(无弹幕)| 一起看回魂夜！！-2026-12-22 18-00-25-422~",
            pub_ts=1797940920,
            pub_date="2026-12-22",
            duration_sec=14390,
            author="愉光Omega",
            mid=3546873990219945,
        ),
    ]
    bili.video_infos[kiku_bv] = VideoInfo(
        bvid=kiku_bv,
        aid=1001,
        title="【梨安不迷路】【无弹幕】一起看回魂夜！！—26.12.22直播回放",
        desc="",
        up_uid=3691006457285517,
        raw_up_name="小海獭kiku",
        pub_ts=1797940800,
        pub_date="2026-12-22",
        duration_sec=3600,
        pages=[VideoPageInfo(page=1, cid=10001, part_title="P1", duration_sec=3600)],
    )
    bili.video_infos[yg_bv] = VideoInfo(
        bvid=yg_bv,
        aid=1002,
        title="【梨安不迷路】录播(无弹幕)|2026-12-22 18-00-10 一起看回魂夜！！",
        desc="",
        up_uid=3546873990219945,
        raw_up_name="愉光Omega",
        pub_ts=1797940900,
        pub_date="2026-12-22",
        duration_sec=14400,
        pages=[
            VideoPageInfo(page=1, cid=20001, part_title="P1", duration_sec=7200),
            VideoPageInfo(page=2, cid=20002, part_title="P2", duration_sec=7200),
        ],
    )
    bili.video_infos[yg_mirror_bv] = VideoInfo(
        bvid=yg_mirror_bv,
        aid=1003,
        title="【梨安不迷路】录播(无弹幕)| 一起看回魂夜！！-2026-12-22 18-00-25-422~",
        desc="",
        up_uid=3546873990219945,
        raw_up_name="愉光Omega",
        pub_ts=1797940920,
        pub_date="2026-12-22",
        duration_sec=14390,
        pages=[
            VideoPageInfo(page=1, cid=30001, part_title="P1", duration_sec=7200),
            VideoPageInfo(page=2, cid=30002, part_title="P2", duration_sec=7190),
        ],
    )

    t0 = datetime(2026, 12, 22, 22, 0, tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    r1 = stage_incremental_multi_source(
        main_db,
        cache_db,
        cfg,
        now_utc=t0,
        client=bili,
        enable_oss=False,
    )
    # 三个候选（小海獭 + 愉光双投稿）必须全部归并入唯一的 1 个事件，绝不裂成多个事件
    evs = list_multi_source_events(cache_db, include_committed=True)["events"]
    assert len(evs) == 1
    assert len(evs[0]["candidates"]) == 3
    assert r1["events_observing"] == 1

    # 满 48 小时后拍板：自动选中更完整的愉光Omega（14400s），不选残缺的小海獭（3600s）
    r2 = stage_incremental_multi_source(
        main_db,
        cache_db,
        cfg,
        now_utc=t0 + timedelta(hours=49),
        client=bili,
        enable_oss=False,
    )
    assert r2["parts_staged_pending"] == 2
    assert cache_db.get_video(yg_bv, 1) is not None
    assert cache_db.get_video(kiku_bv, 1) is None



