"""端到端自动化测试：建库、清洗、增量去重、FTS5 中文检索、声纹识别、人工校对与 FastAPI."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from sixiwanzi_corpus.bilibili_client import VideoInfo, VideoPageInfo
from sixiwanzi_corpus.cleaner import clean_bcc_payload, clean_srt_text
from sixiwanzi_corpus.config import load_config
from sixiwanzi_corpus.db import CorpusDB, SubtitleRow, VideoRecord
from sixiwanzi_corpus.ingest import ingest_bvids, ingest_local_file
from sixiwanzi_corpus.normalizer import (
    apply_domain_corrections,
    build_fuzzy_fts_query,
    run_corpus_normalization,
)
from sixiwanzi_corpus.search import SearchQuery, SearchService
from sixiwanzi_corpus.wbi import extract_wbi_keys, sign_wbi_params


def seed_demo_data(db: CorpusDB) -> Dict[str, Any]:
    """测试专用：写入覆盖 4 位成员、单播/双播/团播/生日会的演示语料."""
    db.init_db()
    samples: List[Dict[str, Any]] = [
        {
            "video": VideoRecord(
                bvid="BV1DEMO000001",
                page=1,
                cid=100001,
                up_uid=1878154667,
                up_name="沐霂",
                raw_up_name="沐霂是MUMU呀",
                title="【直播回放】晚上好小沐标们！今天杂谈唱歌聊天 2025年05月12日",
                part_title="P1 杂谈与点歌",
                pub_date="2025-05-12",
                duration_sec=7200,
                subtitle_lan="asr-qwen3-1.7b",
                subtitle_status="ok",
                extra_meta={"demo": True},
            ),
            "lines": [
                (12.40, 15.80, "哈喽大家好，我是沐霂，欢迎来到今天的晚间杂谈直播！"),
                (16.10, 19.50, "小沐标们晚上好呀，今天你们晚饭吃什么了？"),
                (185.00, 189.20, "刚才看到弹幕问我为什么笑这么开心，因为今天聊了一堆黑话！"),
                (620.50, 625.10, "等一下我调一下麦，这一段真的羞死了别再刷啦！"),
                (1420.00, 1424.30, "哈哈哈哈大沐博士今天状态拉满，别爆了别爆了。"),
                (2600.20, 2604.90, "今天一个人直播感觉时间过得好快，再唱最后两首歌就下播啦。"),
            ],
        },
        {
            "video": VideoRecord(
                bvid="BV1DEMO000002",
                page=1,
                cid=100002,
                up_uid=1217754423,
                up_name="又一",
                raw_up_name="又一充电中",
                title="【直播回放】周末练歌房日常 2025年06月18日",
                part_title="P1 练歌与聊天",
                pub_date="2025-06-18",
                duration_sec=6800,
                subtitle_lan="asr-qwen3-1.7b",
                subtitle_status="ok",
                extra_meta={"demo": True},
            ),
            "lines": [
                (35.00, 38.40, "大家好，今天我们两个一起在练歌房排练，恬豆你快过来打个招呼！"),
                (39.10, 41.80, "来啦来啦，陈恬豆上线！又神你今天这段节奏好难啊。"),
                (640.00, 643.50, "恬豆你刚才那一拍抢早了，来我们对着节拍器再唱一遍。"),
                (644.00, 647.20, "哈哈哈哈王又一救命，我笑得没气了，咱们先歇两分钟喝口水吧。"),
                (1320.50, 1324.00, "又一你看弹幕都在说我们俩像相声演员，这段黑话太密了！"),
                (1980.00, 1984.40, "唐豆人别跑，轮到你了，刚才抽签抽到你来读这段台词！"),
                (2750.30, 2754.10, "又一你别光笑呀，下一首双人合唱你起个头！"),
            ],
        },
        {
            "video": VideoRecord(
                bvid="BV1DEMO000003",
                page=1,
                cid=100003,
                up_uid=1660392980,
                up_name="恬豆",
                raw_up_name="恬豆发芽了",
                title="【四禧丸子团播回放】游戏夜大乱斗！谁是卧底终极对决 2025年08月20日",
                part_title="P1 谁是卧底",
                pub_date="2025-08-20",
                duration_sec=7600,
                subtitle_lan="asr-qwen3-1.7b",
                subtitle_status="ok",
                extra_meta={"demo": True},
            ),
            "lines": [
                (10.00, 14.50, "大家好我们是四禧丸子，欢迎来到今晚的 MUMU 与全员游戏夜团播！"),
                (15.20, 18.80, "今天沐霂、又一、恬豆还有梨安全员到齐，我们先抽签分组。"),
                (720.00, 723.60, "大梨老师你刚才眼神躲闪，我严重怀疑你就是这轮的卧底！"),
                (724.10, 727.90, "冤枉啊恬豆！明明是沐霂和又一一直在偷偷交换眼神，太爆了！"),
                (1510.20, 1514.00, "梨安快投票，这一波黑话发言直接羞死了哈哈哈哈。"),
                (2240.00, 2244.50, "恭喜裁判宣布本轮平局，全员一起唱一首歌庆祝一下！"),
            ],
        },
        {
            "video": VideoRecord(
                bvid="BV1DEMO000004",
                page=1,
                cid=100004,
                up_uid=1900141897,
                up_name="梨安",
                raw_up_name="梨安不迷路",
                title="【直播回放】梨安生日会特别纪念晚会 2025年09月05日",
                part_title="P1 生日会主舞台",
                pub_date="2025-09-05",
                duration_sec=7100,
                subtitle_lan="asr-qwen3-1.7b",
                subtitle_status="ok",
                extra_meta={"demo": True},
            ),
            "lines": [
                (40.00, 45.00, "欢迎大家来到梨安的生日会特别舞台，向心梨们晚上好！"),
                (520.00, 524.80, "谢谢大家在弹幕里刷生日快乐，这一段黑话回顾看得我羞死了。"),
                (1480.00, 1485.00, "下一首是专为今年生日会准备的歌，希望能一直陪在四禧丸子大家身边。"),
            ],
        },
    ]

    total_inserted = 0
    total_dup = 0
    for item in samples:
        vid: VideoRecord = item["video"]
        rows = [
            SubtitleRow(
                up_name=vid.up_name,
                bvid=vid.bvid,
                page=vid.page,
                pub_date=vid.pub_date,
                start_sec=s,
                end_sec=e,
                content=c,
                scene_type="unknown",
                is_visible=1,
                source="demo_seed",
            )
            for s, e, c in item["lines"]
        ]
        ins, dup = db.save_video_and_subtitles(vid, rows, replace_existing=False)
        total_inserted += ins
        total_dup += dup

    return {
        "videos": len(samples),
        "lines_inserted": total_inserted,
        "lines_duplicate": total_dup,
    }


def test_wbi_signing_deterministic() -> None:
    nav = {
        "wbi_img": {
            "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
            "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
        }
    }
    img_key, sub_key = extract_wbi_keys(nav)
    assert img_key == "7cd084941338484aae1ad9425b84077c"
    assert sub_key == "4932caff0ff746eab6f01bf08b70ac45"
    signed = sign_wbi_params(
        {"bvid": "BV1xx411c7mD", "cid": 123456, "note": "a!b'c(d)e*"},
        img_key,
        sub_key,
        timestamp=1700000000,
    )
    assert signed["wts"] == "1700000000"
    assert signed["note"] == "abcde"
    assert len(signed["w_rid"]) == 32


def test_cleaner_bcc_and_srt() -> None:
    raw_bcc = {
        "body": [
            {"from": 10.126, "to": 12.5, "content": "  沐霂\u200b今天  唱什么 &amp; 聊天  "},
            {"from": 10.13, "to": 12.5, "content": "沐霂今天 唱什么 & 聊天"},  # 完全重复去重
            {"from": 13.0, "to": 14.0, "content": "[音乐]"},
            {"from": 15.0, "to": 14.0, "content": "..."},  # 纯标点噪声
            {"from": -2.0, "to": -1.0, "content": "负时间校正"},
        ]
    }
    cleaned = clean_bcc_payload(raw_bcc)
    assert len(cleaned) == 2
    assert cleaned[0].start_sec == 0.0
    assert cleaned[0].end_sec == 0.0
    assert cleaned[0].content == "负时间校正"
    assert cleaned[1].start_sec == 10.13
    assert cleaned[1].content == "沐霂今天 唱什么 & 聊天"

    # 校验繁转简归一化
    trad = clean_bcc_payload({"body": [{"from": 1.0, "to": 2.0, "content": "元宵節快樂，看我手語！"}]})
    assert trad[0].content == "元宵节快乐，看我手语！"

    srt = (
        "1\n00:01:02,500 --> 00:01:05,250\n你好，四禧丸子！\n\n"
        "2\n00:01:06,000 --> 00:01:08,000\n（掌声）\n"
    )
    srt_items = clean_srt_text(srt)
    assert len(srt_items) == 1
    assert srt_items[0].start_sec == 62.5
    assert srt_items[0].end_sec == 65.25
    assert srt_items[0].content == "你好，四禧丸子！"


def test_full_pipeline_search_tagging_dedup_and_clips(tmp_path: Path) -> None:
    db_file = tmp_path / "test_corpus.db"
    cfg = load_config(db_path=db_file)
    db = CorpusDB(db_file)

    # 1. 首次写入 demo 数据 + 重复写入验证去重
    first = seed_demo_data(db)
    assert first["videos"] == 4
    assert first["lines_inserted"] >= 20
    assert first["lines_duplicate"] == 0

    second = seed_demo_data(db)
    assert second["lines_inserted"] == 0
    assert second["lines_duplicate"] == first["lines_inserted"]

    # 2. 中文 1字 / 2字 / 长短语 / 英文 / 多关键词 / 过滤 / 分页 / 上下文检索
    svc = SearchService(db)

    # 2字热词 + 跨 UP 命中
    r_heihua = svc.search(SearchQuery(q="黑话"))
    assert r_heihua["pagination"]["total"] == 4

    # 3字中文精确检索 + UP 过滤
    r_xiu = svc.search(SearchQuery(q="羞死了", up_names=["梨安"]))
    assert r_xiu["pagination"]["total"] == 1
    assert r_xiu["items"][0]["bvid"] == "BV1DEMO000004"

    # 1字中文检索
    r_one = svc.search(SearchQuery(q="笑", limit=2, offset=0))
    assert r_one["pagination"]["total"] >= 3
    assert len(r_one["items"]) == 2
    assert r_one["pagination"]["has_more"] is True

    # 英文混排检索
    r_en = svc.search(SearchQuery(q="MUMU", fuzzy=False))
    assert r_en["pagination"]["total"] == 1
    assert r_en["items"][0]["up_name"] == "恬豆"

    # 多词 AND + 日期过滤 + 上下文
    r_multi = svc.search(
        SearchQuery(
            q="卧底 大梨老师",
            date_from="2025-08-01",
            date_to="2025-08-31",
            context_lines=1,
        )
    )
    assert r_multi["pagination"]["total"] == 1
    hit = r_multi["items"][0]
    assert len(hit["context_before"]) == 1
    assert len(hit["context_after"]) == 1

    # 软隐藏 is_visible = 0 默认不可见，include_hidden=True 可见
    db.update_visibility("BV1DEMO000004", 1, 0)
    assert svc.search(SearchQuery(q="羞死了", up_names=["梨安"]))["pagination"]["total"] == 0
    assert (
        svc.search(SearchQuery(q="羞死了", up_names=["梨安"], include_hidden=True))[
            "pagination"
        ]["total"]
        == 1
    )

    # 校验时间窗口上下文读取
    win = svc.get_subtitle_window("BV1DEMO000001", 1)
    assert len(win["items"]) >= 2


def test_local_import_and_mocked_bvid_incremental_ingest(tmp_path: Path) -> None:
    db_file = tmp_path / "ingest.db"
    cfg = load_config(db_path=db_file)
    db = CorpusDB(db_file)

    # 本地 BCC JSON 导入
    bcc_path = tmp_path / "sample_bcc.json"
    bcc_path.write_text(
        json.dumps(
            {
                "body": [
                    {"from": 1.0, "to": 3.5, "content": "欢迎来到测试直播回放"},
                    {"from": 4.0, "to": 6.5, "content": "今天状态很不错"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ins, dup = ingest_local_file(
        db,
        bcc_path,
        up_name="沐霂",
        bvid="BV1LOCAL00001",
        page=1,
        pub_date="2025-02-01",
        title="本地测试回放",
    )
    assert (ins, dup) == (2, 0)

    # 模拟 B 站客户端拉取多 P 视频元信息并登记为待 Qwen3-ASR 转录状态（不再拉取 B 站 ai-zh 字幕）
    class FakeBiliClient:
        def get_video_info(self, bvid: str) -> VideoInfo:
            return VideoInfo(
                bvid=bvid,
                aid=99999,
                title="【直播回放】模拟抓取测试",
                desc="测试简介",
                up_uid=1878154667,
                raw_up_name="沐霂是MUMU呀",
                pub_ts=1739500000,
                pub_date="2025-02-14",
                duration_sec=3600,
                pages=[
                    VideoPageInfo(page=1, cid=111, part_title="P1 上半场", duration_sec=1800),
                    VideoPageInfo(page=2, cid=222, part_title="P2 下半场", duration_sec=1800),
                ],
            )

    fake = FakeBiliClient()
    s1 = ingest_bvids(db, cfg, ["BV1MOCK000001"], client=fake)  # type: ignore[arg-type]
    assert s1.parts_registered == 2
    assert s1.parts_failed == 0
    assert db.get_video("BV1MOCK000001", 1)["subtitle_status"] == "pending"
    assert db.get_video("BV1MOCK000001", 2)["subtitle_status"] == "pending"

    # 再次增量运行：已登记为 pending 的分 P 直接跳过，不重复登记
    s2 = ingest_bvids(db, cfg, ["BV1MOCK000001"], client=fake)  # type: ignore[arg-type]
    assert s2.parts_registered == 0
    assert s2.parts_skipped == 2

    # 当 P1 完成 Qwen3 转录(ok) 且 P2 判定为无有效人声(asr_empty) 后，整部 BV 被秒级预判跳过
    with db.session() as conn:
        conn.execute(
            "UPDATE videos SET subtitle_status = 'ok', subtitle_lan = 'asr-qwen3-1.7b' WHERE bvid = 'BV1MOCK000001' AND page = 1"
        )
        conn.execute(
            "UPDATE videos SET subtitle_status = 'asr_empty', subtitle_lan = 'asr-qwen3-1.7b' WHERE bvid = 'BV1MOCK000001' AND page = 2"
        )
    assert db.is_bvid_completed("BV1MOCK000001", allow_no_subtitle=True) is True
    assert db.is_bvid_completed("BV1MOCK000001", allow_no_subtitle=False) is True
    s3 = ingest_bvids(db, cfg, ["BV1MOCK000001"], client=fake)  # type: ignore[arg-type]
    assert s3.parts_skipped == 1
    assert db.get_video("BV1MOCK000001", 2)["subtitle_status"] == "asr_empty"

    assert db.optimize_db()["status"] == "ok"


def test_public_startup_requires_existing_schema(tmp_path: Path, monkeypatch) -> None:
    import backend.app as backend

    path = tmp_path / "语料 #1.db"
    with pytest.raises(RuntimeError, match="ZJ_DB_PATH"):
        create_app(path, enable_admin=False)
    assert not path.exists()
    path.touch()
    with pytest.raises(RuntimeError, match="缺少核心表") as exc:
        create_app(path, enable_admin=False)
    for table in ("videos", "subtitles", "subtitles_fts", "live_sessions", "session_video_segments"):
        assert table in str(exc.value)
    assert path.stat().st_size == 0

    create_app(path, enable_admin=True)
    monkeypatch.setattr(CorpusDB, "init_db", lambda self: pytest.fail("公网启动不得初始化或迁移数据库"))
    monkeypatch.setattr(CorpusDB, "connect", lambda self: pytest.fail("公网不得使用可写连接"))
    read_connection = backend.read_connection
    checked = []

    def check_read_only(db_path):
        conn = read_connection(db_path)
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        checked.append(db_path)
        return conn

    monkeypatch.setattr(backend, "read_connection", check_read_only)
    app = create_app(path, enable_admin=False)
    assert checked == [path]
    assert TestClient(app).get("/api/v1/stats").status_code == 200
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE subtitles_fts")
    with pytest.raises(RuntimeError, match="subtitles_fts"):
        create_app(path, enable_admin=False)


def test_backend_module_lazy_uvicorn_entries(tmp_path: Path) -> None:
    # 新进程避免 pytest 收集阶段的模块缓存掩盖导入副作用。
    subprocess.run(
        [sys.executable, "-c", """
import os
from pathlib import Path
from uvicorn.importer import import_from_string
from fastapi.testclient import TestClient
import backend.app as module
from backend.app import create_app

path = Path(os.environ['ZJ_DB_PATH'])
names = {'public_app', 'local_app', 'app'}
assert not (names & vars(module).keys()) and not path.exists()
local = import_from_string('backend.app:local_app')
assert path.is_file() and local is module.local_app
assert names & vars(module).keys() == {'local_app'}
assert TestClient(local).get('/debug').status_code == 200
for name in ('public_app', 'app'):
    public = import_from_string('backend.app:' + name)
    assert public is getattr(module, name)
    assert TestClient(public).get('/debug').status_code == 404
"""],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "ZJ_DB_PATH": str(tmp_path / "lazy.db"), "ZJ_ENABLE_ADMIN": "0"},
        check=True,
    )


def test_fastapi_endpoints_public_and_admin_separation(tmp_path: Path) -> None:
    db_file = tmp_path / "api.db"
    db = CorpusDB(db_file)
    seed_demo_data(db)

    # 1. 云端公网只读模式（enable_admin=False）：不暴露任何 admin 接口或调试页
    pub_app = create_app(db_path=db_file, enable_admin=False)
    pub_client = TestClient(pub_app)
    assert pub_client.get("/api/v1/health").status_code == 200
    assert pub_client.get("/api/v1/members").status_code == 200
    assert pub_client.get("/debug").status_code == 404
    assert pub_client.get("/api/v1/admin/auth/status").status_code == 404
    assert pub_client.patch(
        "/api/v1/admin/videos/BV1DEMO000001/visibility",
        json={"page": 1, "is_visible": 0},
    ).status_code == 404

    st = pub_client.get("/api/v1/stats").json()
    assert "db_path" not in st  # 公网统计不暴露服务器本地磁盘路径
    assert st["video_parts_total"] == 4
    assert st["subtitles_total"] >= 20
    assert st["latest_video"] is not None
    assert st["latest_video"]["bvid"].startswith("BV1")
    assert st["latest_video"]["video_url"].startswith("https://www.bilibili.com/video/")
    assert isinstance(st["announcements"], list)
    ann_res = pub_client.get("/api/v1/announcements")
    assert ann_res.status_code == 200
    assert any("四禧丸子" in item["content"] for item in ann_res.json()["items"])

    sr = pub_client.get("/api/v1/search", params={"q": "黑话", "up_name": "沐霂,梨安"}).json()
    assert sr["pagination"]["total"] == 2
    # 校验规范化的 B 站空降 URL（带尾部斜杠、单 P 不带冗余 p=1）
    first_item = sr["items"][0]
    assert first_item["jump_url"].startswith(f"https://www.bilibili.com/video/{first_item['bvid']}/?t=")
    assert first_item["video_url"] == f"https://www.bilibili.com/video/{first_item['bvid']}/"

    # 2. 本地运维模式（enable_admin=True）：允许调用 /api/v1/admin/* 与 /debug
    loc_app = create_app(db_path=db_file, enable_admin=True)
    loc_client = TestClient(loc_app)
    assert loc_client.get("/debug").status_code == 200

    patch = loc_client.patch(
        "/api/v1/admin/videos/BV1DEMO000001/visibility",
        json={"page": 1, "is_visible": 0},
    )
    assert patch.status_code == 200

    sr2 = loc_client.get("/api/v1/search", params={"q": "黑话", "up_name": "沐霂"}).json()
    assert sr2["pagination"]["total"] == 0
    loc_client.patch(
        "/api/v1/admin/videos/BV1DEMO000001/visibility",
        json={"page": 1, "is_visible": 1},
    )


def test_domain_normalization_and_fuzzy_search(tmp_path: Path) -> None:
    # 1. Tier 1 & Tier 2 纠错与保护校验
    assert apply_domain_corrections("欢迎思西丸子、沐沐、田豆、黎安、苏苏又、甜豆包、向心离、肥狸、佑神和王幼仪！") == (
        "欢迎四禧丸子、沐霂、恬豆、梨安、酥酥又、恬豆包、向心梨、肥梨、又神和王又一！"
    )
    # 排除 左右神经，替换 右神 -> 又神；保留 甜豆 / 李安 / 沐霖 / 小目标 / 向心力 等日常语境
    assert apply_domain_corrections("左右神经没问题，右神厉害，先定个小目标，吃甜豆，看李安电影，再看李安不迷路直播！") == (
        "左右神经没问题，又神厉害，先定个小目标，吃甜豆，看李安电影，再看梨安不迷路直播！"
    )
    # v1.3 规则与边界保护校验：友神/男友神仙、提度、甜豆宝/甜豆宝宝、苏苏有/酥酥有
    assert apply_domain_corrections("问友神和男友神仙，续费提度，甜豆宝与甜豆宝宝，苏苏有和酥酥有都来了！") == (
        "问又神和男友神仙，续费提督，恬豆包与甜豆宝宝，酥酥又和酥酥又都来了！"
    )

    # 2. 同音模糊查询表达式校验
    expr, expanded = build_fuzzy_fts_query("四禧丸子", fuzzy=True)
    assert '"四 禧 丸 子"' in expr and '"四 喜 丸 子"' in expr
    assert "四禧丸子" in expanded

    # 4. 存量批量修复 + 模糊搜索端到端校验
    db_file = tmp_path / "norm.db"
    db = CorpusDB(db_file)
    db.init_db()
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord

    db.save_video_and_subtitles(
        VideoRecord(bvid="BV1NORM00001", page=1, up_name="沐霂", pub_date="2026-01-01", subtitle_status="ok"),
        [
            SubtitleRow(up_name="沐霂", bvid="BV1NORM00001", page=1, pub_date="2026-01-01", start_sec=1.0, end_sec=3.0, content="沐沐和田豆欢迎苏苏又和小目标"),
            SubtitleRow(up_name="沐霂", bvid="BV1NORM00001", page=1, pub_date="2026-01-01", start_sec=4.0, end_sec=6.0, content="今天聊聊四喜丸子的向心力"),
        ],
    )
    # 模拟历史遗留未清洗入库后执行批量修复
    res = run_corpus_normalization(db, dry_run=False)
    assert res["updated"] == 1

    svc = SearchService(db)
    # 搜 小沐标（模糊模式）能同时搜到保留原文的 小目标！
    r_fuzzy = svc.search(SearchQuery(q="小沐标", fuzzy=True))
    assert r_fuzzy["pagination"]["total"] == 1
    assert "小目标" in r_fuzzy["items"][0]["content"]
    # 搜 四禧丸子（模糊模式）能同时搜到 四喜丸子！
    r_group = svc.search(SearchQuery(q="四禧丸子", fuzzy=True))
    assert r_group["pagination"]["total"] == 1
    # 精确模式不扩展
    r_exact = svc.search(SearchQuery(q="小沐标", fuzzy=False))
    assert r_exact["pagination"]["total"] == 0
    # 搜 恬豆 能搜到被修复后的 田豆 -> 恬豆
    r_td = svc.search(SearchQuery(q="恬豆", fuzzy=False))
    assert r_td["pagination"]["total"] == 1


def test_incremental_delta_sync_and_live_stats(tmp_path: Path) -> None:
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.sync_delta import apply_delta, build_manifest, export_delta

    local_db = CorpusDB(tmp_path / "local.db")
    cloud_db = CorpusDB(tmp_path / "cloud.db")
    local_db.init_db()
    cloud_db.init_db()

    # 初始共同数据：旧分 P（2026-11-20）
    v_old = VideoRecord(bvid="BV1SYNC00001", page=1, up_name="沐霂", pub_date="2026-11-20", subtitle_status="ok")
    s_old = [SubtitleRow(up_name="沐霂", bvid="BV1SYNC00001", page=1, pub_date="2026-11-20", start_sec=10.0, end_sec=12.0, content="旧直播小沐标测试")]
    local_db.save_video_and_subtitles(v_old, s_old)
    cloud_db.save_video_and_subtitles(v_old, s_old)

    # 本地新入库 1 场最新直播（2026-11-28），云端尚未同步
    v_new = VideoRecord(bvid="BV1SYNC00002", page=1, up_name="梨安", pub_date="2026-11-28", subtitle_status="ok")
    s_new = [
        SubtitleRow(up_name="梨安", bvid="BV1SYNC00002", page=1, pub_date="2026-11-28", start_sec=5.0, end_sec=8.0, content="向心梨增量同步成功啦"),
        SubtitleRow(up_name="梨安", bvid="BV1SYNC00002", page=1, pub_date="2026-11-28", start_sec=9.0, end_sec=12.0, content="首页时间跨度也会自动更新"),
    ]
    local_db.save_video_and_subtitles(v_new, s_new)

    # 1. 拉取云端清单并仅导出增量补丁
    remote_manifest = build_manifest(cloud_db)
    delta_file = tmp_path / "delta.json.gz"
    exp = export_delta(local_db, remote_manifest, delta_file)
    assert exp["parts_new"] == 1
    assert exp["parts_changed"] == 1
    assert exp["subtitles_exported"] == 2

    # 2. 在云端公网只读接口保持挂载的同时热应用补丁
    pub_app = create_app(db_path=cloud_db.db_path, enable_admin=False)
    client = TestClient(pub_app)
    before_stats = client.get("/api/v1/stats").json()
    assert before_stats["date_max"] == "2026-11-20"
    assert before_stats["subtitles_total"] == 1

    res = apply_delta(cloud_db, delta_file)
    assert res["parts_applied"] == 1
    assert res["subtitles_inserted"] == 2

    # 3. 不重启服务，公网 /api/v1/stats 与 /api/v1/search 立刻生效
    after_stats = client.get("/api/v1/stats").json()
    assert after_stats["date_max"] == "2026-11-28"
    assert after_stats["subtitles_total"] == 3
    assert after_stats["video_parts_ok"] == 2

    sr = client.get("/api/v1/search", params={"q": "增量同步成功"}).json()
    assert sr["pagination"]["total"] == 1
    assert sr["items"][0]["bvid"] == "BV1SYNC00002"

    # 4. 再次导出增量应为 0 变动
    exp2 = export_delta(local_db, build_manifest(cloud_db), delta_file)
    assert exp2["parts_changed"] == 0
    assert exp2["parts_total_changed"] == 0
    assert exp2["parts_remaining"] == 0

    # 5. 分批导出（max_parts=1）防低配云主机超大包 OOM：连续两批应完全收敛
    for idx, bvid in enumerate(("BV1CHUNK0001", "BV1CHUNK0002"), start=1):
        local_db.save_video_and_subtitles(
            VideoRecord(bvid=bvid, page=1, up_name="沐霂", pub_date="2026-11-29", subtitle_status="ok"),
            [
                SubtitleRow(
                    up_name="沐霂",
                    bvid=bvid,
                    page=1,
                    pub_date="2026-11-29",
                    start_sec=1.0,
                    end_sec=3.0,
                    content=f"分批同步测试第{idx}场",
                )
            ],
        )

    chunk1 = export_delta(local_db, build_manifest(cloud_db), delta_file, max_parts=1)
    assert chunk1["parts_changed"] == 1
    assert chunk1["parts_total_changed"] == 2
    assert chunk1["parts_remaining"] == 1
    assert apply_delta(cloud_db, delta_file)["parts_applied"] == 1

    chunk2 = export_delta(local_db, build_manifest(cloud_db), delta_file, max_parts=1)
    assert chunk2["parts_changed"] == 1
    assert chunk2["parts_total_changed"] == 1
    assert chunk2["parts_remaining"] == 0
    assert apply_delta(cloud_db, delta_file)["parts_applied"] == 1

    chunk3 = export_delta(local_db, build_manifest(cloud_db), delta_file, max_parts=1)
    assert chunk3["parts_changed"] == 0
    assert chunk3["parts_remaining"] == 0


def test_voiceprint_classification_host_only_search_migration_and_sync(tmp_path: Path) -> None:
    import sqlite3
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.sync_delta import apply_delta, build_manifest, export_delta
    from sixiwanzi_corpus.voiceprint import (
        DEFAULT_VOICEPRINTS_PATH,
        is_re_watch_title,
        load_voiceprints,
        parse_time_to_sec,
    )

    # 1. 校验内置 4 位成员声纹库与工具函数
    vp_cfg = load_voiceprints(DEFAULT_VOICEPRINTS_PATH)
    assert set(vp_cfg["members"].keys()) == {"又一", "沐霂", "梨安", "恬豆"}
    for member, info in vp_cfg["members"].items():
        assert len(info["embedding"]) == vp_cfg["dim"]
        assert info["clean_p50"] >= 0.65

    assert parse_time_to_sec("0:15:00") == 900.0
    assert parse_time_to_sec("04:30") == 270.0
    assert is_re_watch_title("【直播回放】Re:略略略略 2026年11月25日20点场") is True
    assert is_re_watch_title("【直播回放】一起看迪迦奥特曼！！") is True
    assert is_re_watch_title("【直播回放】做个雪花酥【做完了】") is False

    # 2. 校验旧库自动增量列迁移（模拟缺少 speaker_label / speaker_sim / voiceprint_status 的存量库）
    legacy_db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db_path))
    conn.executescript(
        """
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bvid TEXT NOT NULL,
            page INTEGER NOT NULL DEFAULT 1,
            cid INTEGER,
            up_uid INTEGER,
            up_name TEXT NOT NULL,
            raw_up_name TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            part_title TEXT NOT NULL DEFAULT '',
            pub_date TEXT NOT NULL,
            pub_ts INTEGER NOT NULL DEFAULT 0,
            duration_sec INTEGER NOT NULL DEFAULT 0,
            subtitle_lan TEXT NOT NULL DEFAULT '',
            subtitle_status TEXT NOT NULL DEFAULT 'pending',
            line_count INTEGER NOT NULL DEFAULT 0,
            scene_type TEXT NOT NULL DEFAULT 'unknown',
            scene_confidence REAL NOT NULL DEFAULT 0.0,
            scene_reason TEXT NOT NULL DEFAULT '',
            scene_locked INTEGER NOT NULL DEFAULT 0,
            is_visible INTEGER NOT NULL DEFAULT 1,
            extra_meta TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
            UNIQUE (bvid, page)
        );
        CREATE TABLE subtitles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            up_name TEXT NOT NULL,
            bvid TEXT NOT NULL,
            page INTEGER NOT NULL DEFAULT 1,
            pub_date TEXT NOT NULL,
            start_sec REAL NOT NULL,
            end_sec REAL NOT NULL,
            content TEXT NOT NULL,
            content_fts TEXT NOT NULL DEFAULT '',
            scene_type TEXT NOT NULL DEFAULT 'unknown',
            is_visible INTEGER NOT NULL DEFAULT 1,
            source TEXT NOT NULL DEFAULT 'bilibili_ai',
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
            UNIQUE (bvid, page, start_sec, end_sec, content)
        );
        """
    )
    conn.commit()
    conn.close()

    local_db = CorpusDB(legacy_db_path)
    local_db.init_db()  # 应自动补齐 3 个新列

    # 4. 写入 1 场已打分 Re 场次 + 1 场未打分普通场次，验证 host_only 检索与增量同步
    local_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1RETEST0001",
            page=1,
            up_name="又一",
            title="【直播回放】Re:测试综艺",
            pub_date="2026-11-25",
            subtitle_status="ok",
        ),
        [
            SubtitleRow(up_name="又一", bvid="BV1RETEST0001", page=1, pub_date="2026-11-25", start_sec=1.0, end_sec=3.0, content="又一测试台词本人发言"),
            SubtitleRow(up_name="又一", bvid="BV1RETEST0001", page=1, pub_date="2026-11-25", start_sec=4.0, end_sec=7.0, content="又一测试台词半句插嘴"),
            SubtitleRow(up_name="又一", bvid="BV1RETEST0001", page=1, pub_date="2026-11-25", start_sec=8.0, end_sec=11.0, content="又一测试台词综艺原声"),
        ],
    )
    local_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1SOLOTEST1",
            page=1,
            up_name="又一",
            title="【直播回放】普通杂谈",
            pub_date="2026-11-24",
            subtitle_status="ok",
        ),
        [
            SubtitleRow(up_name="又一", bvid="BV1SOLOTEST1", page=1, pub_date="2026-11-24", start_sec=1.0, end_sec=3.0, content="又一测试台词未打分单播"),
        ],
    )

    svc = SearchService(local_db)
    win = svc.get_subtitle_window("BV1RETEST0001", 1)
    ids = [x["id"] for x in win["items"]]
    local_db.update_part_voiceprint_scores(
        "BV1RETEST0001",
        1,
        [(ids[0], "host", 0.742, "又一"), (ids[1], "mixed", 0.546, "梨安"), (ids[2], "external", 0.182, "")],
        status="done",
    )

    pub_app = create_app(db_path=legacy_db_path, enable_admin=False)
    client = TestClient(pub_app)

    all_hits = client.get("/api/v1/search", params={"q": "又一测试台词", "host_only": "false"}).json()
    assert all_hits["pagination"]["total"] == 4

    host_hits = client.get("/api/v1/search", params={"q": "又一测试台词", "host_only": "true"}).json()
    # host_only 过滤掉 external，同时保留 host / mixed / 未打分 unknown
    assert host_hits["pagination"]["total"] == 3
    labels = {x["speaker_label"] for x in host_hits["items"]}
    assert labels == {"host", "mixed", "unknown"}

    # speaker_source 精细筛选：host / host_verified / external
    src_verified = client.get(
        "/api/v1/search", params={"q": "又一测试台词", "speaker_source": "host_verified"}
    ).json()
    assert src_verified["pagination"]["total"] == 2
    assert {x["speaker_label"] for x in src_verified["items"]} == {"host", "mixed"}
    assert {x["speaker_name"] for x in src_verified["items"]} == {"又一", "梨安"}

    src_ext = client.get(
        "/api/v1/search", params={"q": "又一测试台词", "speaker_source": "external"}
    ).json()
    assert src_ext["pagination"]["total"] == 1
    assert src_ext["items"][0]["speaker_label"] == "external"

    # 5. 验证 sync_delta 同步 voiceprint_status 与 speaker_label / speaker_sim
    cloud_db = CorpusDB(tmp_path / "cloud_vp.db")
    cloud_db.init_db()
    delta_file = tmp_path / "vp_delta.json.gz"
    exp = export_delta(local_db, build_manifest(cloud_db), delta_file)
    assert exp["parts_new"] == 2
    apply_delta(cloud_db, delta_file)

    cloud_svc = SearchService(cloud_db)
    c_host = cloud_svc.search(SearchQuery(q="又一测试台词", host_only=True))
    assert c_host["pagination"]["total"] == 3
    c_all = cloud_svc.search(SearchQuery(q="又一测试台词", host_only=False))
    ext_items = [x for x in c_all["items"] if x["speaker_label"] == "external"]
    assert len(ext_items) == 1
    assert ext_items[0]["speaker_sim"] == pytest.approx(0.182, abs=1e-4)
    assert ext_items[0]["speaker_name"] == ""
    assert {x["speaker_name"] for x in c_all["items"] if x["speaker_label"] in ("host", "mixed")} == {
        "又一",
        "梨安",
    }
    assert cloud_db.get_video("BV1RETEST0001", 1)["voiceprint_status"] == "done"


@pytest.fixture
def review_db(tmp_path: Path) -> CorpusDB:
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord

    db = CorpusDB(tmp_path / "review.db")
    db.init_db()
    stream = dict(up_name="恬豆", bvid="BV1AUDIT0001", page=1, pub_date="2026-11-26")
    lines = [
        (1, "四喜丸子来了", "host", "又一", 0.92),
        (2, "四禧丸子来了", "mixed", "又一", 0.80),
        (3, "四禧丸子", "host", "恬豆", 0.51),
        (4, "另一位成员", "host", "梨安", 0.40),
        (5, "进度 20%", "external", "", 0.56),
        (6, "未识别", "unknown", "", None),
        (7, "锁定的来源", "mixed", "又一", 0.49),
        (8, "双锁", "host", "恬豆", 0.72),
    ]
    db.save_video_and_subtitles(
        VideoRecord(**stream, subtitle_status="ok"),
        [
            SubtitleRow(
                **stream, start_sec=start, end_sec=start + 0.5, content=text,
                speaker_label=label, speaker_name=name, speaker_sim=sim,
            )
            for start, text, label, name, sim in lines
        ],
    )
    other = dict(up_name="又一", bvid="BV1AUDIT0002", page=2, pub_date="2026-11-27")
    db.save_video_and_subtitles(
        VideoRecord(**other, subtitle_status="ok"),
        [SubtitleRow(**other, start_sec=9, end_sec=10, content="四喜丸子", speaker_label="host",
                     speaker_name="又一", speaker_sim=0.95)],
    )
    with db.session() as conn:
        conn.execute("UPDATE subtitles SET content_locked = 1 WHERE start_sec IN (3, 8)")
        conn.execute("UPDATE subtitles SET speaker_locked = 1 WHERE start_sec IN (7, 8)")
    return db


def test_review_stream_speaker_filters_and_legacy_queues(review_db: CorpusDB) -> None:
    def starts(**filters: Any) -> list[float]:
        options = {"mode": "all", "bvid": "BV1AUDIT0001", "sort": "timeline", **filters}
        return [item["start_sec"] for item in review_db.list_review_candidates(**options)["items"]]

    assert starts(speaker_name="又一") == [1, 2]
    assert starts(speaker_name="又一", include_locked=True) == [1, 2, 7]
    assert starts(speaker_mismatch=True) == [1, 2, 4]
    assert starts(speaker_mismatch=True, speaker_name=" 又一, 梨安 ", speaker_label="host") == [1, 4]
    assert starts(speaker_label="mixed,external") == [2, 5]
    assert starts(speaker_label="unknown") == [6]
    assert starts(sim_min=0.56) == [1, 2, 5]
    assert starts(sim_max=0.51) == [3, 4]
    assert starts(sim_min=0.40, sim_max=0.56) == [3, 4, 5]
    assert starts(uncertain_only=True) == [2, 3, 4, 5]
    assert starts(uncertain_only=True, sim_min=0, sim_max=0.41) == [2, 4]
    assert starts(sort="boundary") == [3, 5, 4, 2, 1, 6]
    assert starts(sort="sim_asc") == [4, 3, 5, 2, 1, 6]
    assert starts(sort="sim_desc") == [1, 2, 5, 3, 4, 6]
    assert starts(page=1, start_sec=2.5, end_sec=4) == [2, 3, 4]
    assert starts(mode="mixed") == [2]
    assert starts(mode="external") == [5]
    assert starts(mode="timeline", sort=None) == list(range(1, 9))
    default = review_db.list_review_candidates()
    assert default == review_db.list_review_candidates(mode="uncertain")
    assert [row["start_sec"] for row in default["items"]] == [3, 5, 4, 2]
    with pytest.raises(ValueError):
        review_db.list_review_candidates(mode="timeline")


def test_review_lock_filters(review_db: CorpusDB) -> None:
    for lock, expected in [("any", [3, 7, 8]), ("content", [3]), ("speaker", [7]), ("both", [8])]:
        result = review_db.list_review_candidates(mode="locked", lock_filter=lock)
        assert [item["start_sec"] for item in result["items"]] == expected
    assert review_db.list_review_candidates(mode="locked")["total"] == 3
    assert review_db.list_review_candidates(mode="locked", sim_min=0.7)["total"] == 1
    assert review_db.list_review_candidates(mode="all", include_locked=True, lock_filter="speaker")["total"] == 1


def test_review_admin_fts_and_composed_filters(review_db: CorpusDB) -> None:
    route = "/api/v1/admin/review/candidates"
    client = TestClient(create_app(db_path=review_db.db_path, enable_admin=True))
    public = TestClient(create_app(db_path=review_db.db_path, enable_admin=False))
    params = dict(mode="all", q="四禧丸子", bvid="BV1AUDIT0001", speaker_name="又一", sort="relevance")
    assert public.get(route, params=params).status_code == 404
    fuzzy = client.get(route, params=params).json()
    assert fuzzy["total"] == 2 and "四喜丸子" in fuzzy["fuzzy_expanded"]["四禧丸子"]
    assert {item["start_sec"] for item in fuzzy["items"]} == {1, 2}
    exact = client.get(route, params={**params, "fuzzy": False}).json()
    assert exact["total"] == 1 and exact["items"][0]["start_sec"] == 2
    assert exact["fuzzy_expanded"] == {}
    assert client.get(route, params={"mode": "all", "q": "%", "sort": "relevance"}).json()["total"] == 1
    filters = dict(mode="all", speaker_mismatch=True, speaker_label="host,mixed", include_locked=True,
                   date_from="2026-11-26", date_to="2026-11-26", sort="timeline", offset=1, limit=2)
    result = client.get(route, params=filters).json()
    assert result["total"] == 4 and [item["start_sec"] for item in result["items"]] == [2, 4]
    assert client.get(route, params={"mode": "all", "date_from": "2026-11-27"}).json()["total"] == 1
    assert client.get(route, params={"mode": "locked", "lock_filter": "both"}).json()["total"] == 1
    assert client.get(route, params={"mode": "all", "speaker_label": "host,bad"}).status_code == 400
    assert client.get(route, params={"sort": "bad"}).status_code == 422


def test_manual_correction_locks_batch_review_revert_sync_and_public_isolation(tmp_path: Path) -> None:
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.normalizer import append_literal_replace_rule, preview_literal_replace_rule
    from sixiwanzi_corpus.sync_delta import apply_delta, build_manifest, export_delta

    db_file = tmp_path / "manual_edit.db"
    db = CorpusDB(db_file)
    db.init_db()

    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1EDIT00001",
            page=1,
            up_name="恬豆",
            title="【直播回放】四人团播测试",
            pub_date="2026-11-26",
            subtitle_status="ok",
        ),
        [
            SubtitleRow(
                up_name="恬豆",
                bvid="BV1EDIT00001",
                page=1,
                pub_date="2026-11-26",
                start_sec=10.0,
                end_sec=13.0,
                content="今天田豆包和大家一起玩游戏",
            ),
            SubtitleRow(
                up_name="恬豆",
                bvid="BV1EDIT00001",
                page=1,
                pub_date="2026-11-26",
                start_sec=14.0,
                end_sec=17.0,
                content="这句其实是梨安在说话",
            ),
            SubtitleRow(
                up_name="恬豆",
                bvid="BV1EDIT00001",
                page=1,
                pub_date="2026-11-26",
                start_sec=18.0,
                end_sec=21.0,
                content="这句也是电影原声台词",
            ),
        ],
    )

    svc = SearchService(db)
    win = svc.get_subtitle_window("BV1EDIT00001", 1)
    s0, s1, s2 = [x["id"] for x in win["items"]]
    db.update_part_voiceprint_scores(
        "BV1EDIT00001",
        1,
        [
            (s0, "host", 0.72, "恬豆"),
            (s1, "mixed", 0.51, "恬豆"),
            (s2, "host", 0.48, "恬豆"),
        ],
        status="done",
    )

    # 1. 公网只读模式：/admin 及所有人工纠错写接口必须严格返回 404
    pub_client = TestClient(create_app(db_path=db_file, enable_admin=False))
    assert pub_client.get("/admin").status_code == 404
    assert pub_client.patch(f"/api/v1/admin/subtitles/{s0}", json={"content": "非法写入"}).status_code == 404
    assert pub_client.post(
        "/api/v1/admin/subtitles/batch-speaker",
        json={"subtitle_ids": [s1], "speaker_label": "external"},
    ).status_code == 404
    assert pub_client.get("/api/v1/admin/review/candidates").status_code == 404
    assert pub_client.get("/api/v1/admin/edits").status_code == 404

    # 2. 本地后台模式：/admin 可访问，单条修正字幕正文与声音来源
    loc_client = TestClient(create_app(db_path=db_file, enable_admin=True))
    assert loc_client.get("/admin").status_code == 200

    # 边界校对队列应优先命中最接近 0.50 的 s1 (mixed, 0.51) 与 s2 (0.48)
    rv = loc_client.get("/api/v1/admin/review/candidates", params={"mode": "uncertain"}).json()
    assert rv["total"] == 2
    assert {x["id"] for x in rv["items"]} == {s1, s2}
    # 支持逗号分隔多 UP 筛选（供合并后的统一检索与校对台复用多选 UP 标签）
    rv_multi = loc_client.get(
        "/api/v1/admin/review/candidates", params={"mode": "uncertain", "up_name": "沐霂,恬豆"}
    ).json()
    assert rv_multi["total"] == 2
    rv_miss = loc_client.get(
        "/api/v1/admin/review/candidates", params={"mode": "uncertain", "up_name": "沐霂,梨安"}
    ).json()
    assert rv_miss["total"] == 0

    # 修改 s0 字幕正文（故意改成一个容易被规则命中的词，校验后续 normalize 不会覆盖人工锁定行）
    r_edit0 = loc_client.patch(
        f"/api/v1/admin/subtitles/{s0}",
        json={"content": "今天田豆包精校保留测试", "note": "人工精校正文"},
    )
    assert r_edit0.status_code == 200
    d_edit0 = r_edit0.json()
    assert d_edit0["changed"] is True
    assert d_edit0["subtitle"]["content_locked"] == 1
    assert d_edit0["subtitle"]["speaker_locked"] == 0

    # FTS5 触发器应已同步，立刻能搜到修订后的新词，且搜不到旧词
    assert loc_client.get("/api/v1/search", params={"q": "精校保留测试", "fuzzy": "false"}).json()["pagination"]["total"] == 1
    assert loc_client.get("/api/v1/search", params={"q": "一起玩游戏", "fuzzy": "false"}).json()["pagination"]["total"] == 0

    # 批量修改 s1 -> 梨安原声，s2 -> external
    r_edit1 = loc_client.patch(
        f"/api/v1/admin/subtitles/{s1}",
        json={"speaker_label": "host", "speaker_name": "梨安", "note": "团播实际是梨安"},
    )
    assert r_edit1.status_code == 200
    assert r_edit1.json()["subtitle"]["speaker_locked"] == 1
    assert r_edit1.json()["subtitle"]["speaker_name"] == "梨安"

    r_batch = loc_client.post(
        "/api/v1/admin/subtitles/batch-speaker",
        json={"subtitle_ids": [s2], "speaker_label": "external", "note": "电影台词"},
    )
    assert r_batch.status_code == 200
    assert r_batch.json()["updated"] == 1

    # 3. 自动化保护锁校验：
    # (a) 重跑声纹打分默认不得覆盖 s1 / s2 的人工锁定来源
    db.update_part_voiceprint_scores(
        "BV1EDIT00001",
        1,
        [
            (s0, "host", 0.75, "恬豆"),
            (s1, "external", 0.12, ""),
            (s2, "host", 0.88, "恬豆"),
        ],
        status="done",
    )
    win_after_vp = {x["id"]: x for x in svc.get_subtitle_window("BV1EDIT00001", 1)["items"]}
    assert win_after_vp[s1]["speaker_label"] == "host"
    assert win_after_vp[s1]["speaker_name"] == "梨安"
    assert win_after_vp[s2]["speaker_label"] == "external"

    # (b) 批量词表清洗不得覆盖 s0 的人工锁定正文（田豆包在默认规则里本来会被改成恬豆包）
    run_corpus_normalization(db, dry_run=False)
    win_after_norm = {x["id"]: x for x in svc.get_subtitle_window("BV1EDIT00001", 1)["items"]}
    assert win_after_norm[s0]["content"] == "今天田豆包精校保留测试"

    # 4. 增量同步保留人工锁定状态与修正结果
    cloud_db = CorpusDB(tmp_path / "cloud_edit.db")
    cloud_db.init_db()
    delta_file = tmp_path / "edit_delta.json.gz"
    exp = export_delta(local_db := db, build_manifest(cloud_db), delta_file)
    assert exp["parts_changed"] == 1
    apply_delta(cloud_db, delta_file)
    cloud_win = {x["id"]: x for x in SearchService(cloud_db).get_subtitle_window("BV1EDIT00001", 1)["items"]}
    by_start = {round(x["start_sec"], 1): x for x in cloud_win.values()}
    assert by_start[10.0]["content"] == "今天田豆包精校保留测试"
    assert by_start[10.0]["content_locked"] == 1
    assert by_start[14.0]["speaker_name"] == "梨安"
    assert by_start[14.0]["speaker_locked"] == 1
    assert by_start[18.0]["speaker_label"] == "external"

    # 5. 审计日志查询与一键回滚
    edits = loc_client.get("/api/v1/admin/edits", params={"bvid": "BV1EDIT00001"}).json()
    assert edits["total"] == 3
    edit1_id = r_edit1.json()["edit_id"]
    rev = loc_client.post(f"/api/v1/admin/edits/{edit1_id}/revert")
    assert rev.status_code == 200
    assert rev.json()["subtitle"]["speaker_label"] == "mixed"
    assert rev.json()["subtitle"]["speaker_locked"] == 0

    # 6. 全局规则预览与写入测试（使用临时 rules 文件避免污染仓库配置）
    tmp_rules = tmp_path / "rules.json"
    prev = preview_literal_replace_rule(db, "电影原声", "影视原声")
    assert prev["matched_count"] == 1
    add_res = append_literal_replace_rule("电影原声", "影视原声", rules_path=tmp_rules)
    assert add_res["status"] == "added"
    norm2 = run_corpus_normalization(db, dry_run=False, rules_path=tmp_rules)
    assert norm2["updated"] == 1
    assert SearchService(db).search(SearchQuery(q="影视原声", fuzzy=False))["pagination"]["total"] == 1


def test_numeral_fuzzy_search_v12_rules_ingest_quality_and_multiprototype_sv(tmp_path: Path) -> None:
    import numpy as np
    from sixiwanzi_corpus.normalizer import expand_numeral_variants, load_rules
    from sixiwanzi_corpus.voiceprint import (
        build_member_prototype_matrix,
        reduce_prototype_sims,
    )
    from sixiwanzi_corpus.voiceprint_guard import decide as guard_decide

    # 1. 校验 v1.2 扩充纠错规则（Tier 1 零歧义 + Tier 2 语境保护）
    load_rules.cache_clear()
    assert apply_domain_corrections("谢谢小木标和大理老师，猫猫臂拿下，给主播上剑和谢谢建长，抽徐环资格！") == (
        "谢谢小沐标和大梨老师，猫猫币拿下，给主播上舰和谢谢舰长，抽虚环资格！"
    )
    # 语境保护不得误伤日常词：称得上剑豪、健康、小目标、甜豆
    assert apply_domain_corrections("称得上剑豪的人先定个小目标吃甜豆") == "称得上剑豪的人先定个小目标吃甜豆"

    # 2. 校验中阿数字双向模糊扩展（且不误伤 四禧丸子 / 又一）
    assert "百分之三十九" in expand_numeral_variants("39%")
    assert "39%" in expand_numeral_variants("百分之三十九")
    assert "十二点" in expand_numeral_variants("12点")
    assert "12点" in expand_numeral_variants("十二点")
    assert "1500" in expand_numeral_variants("一千五百")
    assert "第1名" in expand_numeral_variants("第一名")
    assert expand_numeral_variants("四禧丸子") == ["四禧丸子"]
    assert expand_numeral_variants("又一") == ["又一"]

    # 端到端 FTS5 检索验证：库内存 Qwen3 中文数字，搜阿拉伯数字可直接命中
    db_file = tmp_path / "num_search.db"
    db = CorpusDB(db_file)
    db.init_db()
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord

    db.save_video_and_subtitles(
        VideoRecord(bvid="BV1NUM000001", page=1, up_name="恬豆", pub_date="2026-11-28", subtitle_status="ok"),
        [
            SubtitleRow(up_name="恬豆", bvid="BV1NUM000001", page=1, pub_date="2026-11-28", start_sec=1.0, end_sec=3.0, content="我已经进度百分之三十九了，周五晚上十二点上线"),
            SubtitleRow(up_name="恬豆", bvid="BV1NUM000001", page=1, pub_date="2026-11-28", start_sec=4.0, end_sec=6.0, content="我有一千五百的猫猫币，不是第一名啊"),
        ],
    )
    svc = SearchService(db)
    assert svc.search(SearchQuery(q="39%", fuzzy=True))["pagination"]["total"] == 1
    assert svc.search(SearchQuery(q="12点", fuzzy=True))["pagination"]["total"] == 1
    assert svc.search(SearchQuery(q="1500", fuzzy=True))["pagination"]["total"] == 1
    assert svc.search(SearchQuery(q="第1名", fuzzy=True))["pagination"]["total"] == 1
    assert svc.search(SearchQuery(q="39%", fuzzy=False))["pagination"]["total"] == 0

    # 3. 校验多原型声纹模板 max 归约与按成员独立阈值
    members_vp = {
        "沐霂": {
            "embedding": [1.0, 0.0, 0.0],
            "sub_embeddings": [{"tag": "excited", "embedding": [0.0, 1.0, 0.0]}],
        },
        "梨安": {
            "embedding": [0.0, 0.0, 1.0],
        },
    }
    names, mat, owners = build_member_prototype_matrix(members_vp)
    assert names == ["沐霂", "梨安"]
    assert mat.shape == (3, 3)
    assert owners == [0, 0, 1]
    # 测试一条靠近沐霂 excited 子原型的向量 [0, 1, 0]
    probe = np.array([[0.0, 1.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    reduced = reduce_prototype_sims(probe @ mat.T, owners, len(names))
    assert reduced.shape == (2, 2)
    assert reduced[0, 0] == pytest.approx(1.0, abs=1e-5)
    assert reduced[1, 1] == pytest.approx(1.0, abs=1e-5)

    # 校验 Guard v2 读取 per_member 独立阈值生效（沐霂 0.47 放行，梨安 0.50 拦下）
    x_mumu = np.array([0.48, 0.0, 0.0, np.sqrt(1.0 - 0.48**2)], dtype=np.float32)
    x_lian = np.array([0.0, 0.0, 0.48, np.sqrt(1.0 - 0.48**2)], dtype=np.float32)
    mat4 = np.hstack([mat, np.zeros((3, 1), dtype=np.float32)])
    feats = {
        "X_fp16": np.stack([x_mumu, x_lian]).astype(np.float16),
        "W_fp16": np.zeros((0, 4), dtype=np.float16),
        "wi": np.zeros(0, dtype=np.int32),
        "rms": np.zeros(0, dtype=np.float32),
        "p90": np.zeros(2, dtype=np.float32),
    }
    res, _ = guard_decide(
        feats,
        np.array([1.0, 4.0], dtype=np.float32),
        np.array([3.0, 6.0], dtype=np.float32),
        "四禧丸子",
        names,
        mat4,
        owners,
        {"host_thr": 0.50, "per_member": {"沐霂": {"host_thr": 0.47}}},
        {"confirmed_members": ["沐霂", "梨安"]},
    )
    assert res[0][0] == "host" and res[0][2] == "沐霂"
    assert res[1][0] == "external"


def test_qwen_segmenter_five_optimizations() -> None:
    from dataclasses import dataclass
    from sixiwanzi_corpus.qwen_segmenter import (
        align_sentences_to_timestamps,
        split_sentences_clean,
        weighted_text_len,
    )

    @dataclass
    class _Tok:
        text: str
        start_time: float
        end_time: float

    # 1. 中英混合加权宽度：28 字母英文短句不应被 24 汉字上限腰斩
    en_line = "best place you will ever be."
    assert weighted_text_len(en_line) < 15.0
    assert split_sentences_clean(en_line) == [en_line]

    # 2. 长句弱标点均衡切分 + 清理行尾孤立逗号（避免 23+3 残尾巴）
    long_zh = "今天下午我们玩完这局游戏，晚上还要去排练新舞蹈，记得准时来看直播。"
    parts = split_sentences_clean(long_zh, max_chars=24)
    assert len(parts) == 2
    assert all(not p.endswith("，") for p in parts)
    assert abs(len(parts[0]) - len(parts[1])) <= 8

    # 3. ForcedAligner 真实语音停顿（>= 0.80s）提前切句
    pause_text = "前半句刚说完，后半句马上来。"
    pause_toks = [
        _Tok("前", 0.0, 0.2), _Tok("半", 0.2, 0.4), _Tok("句", 0.4, 0.6), _Tok("刚", 0.6, 0.8),
        _Tok("说", 0.8, 1.0), _Tok("完", 1.0, 1.2),
        # 中间停顿 1.1s
        _Tok("后", 2.3, 2.5), _Tok("半", 2.5, 2.7), _Tok("句", 2.7, 2.9), _Tok("马", 2.9, 3.1),
        _Tok("上", 3.1, 3.3), _Tok("来", 3.3, 3.6),
    ]
    res_pause = align_sentences_to_timestamps(
        pause_text, pause_toks, 100.0, 105.0, up_name="沐霂", pub_date="2026-11-29", duration_sec=3600.0
    )
    assert len(res_pause) == 2
    assert res_pause[0][2] == "前半句刚说完" and res_pause[1][2] == "后半句马上来。"
    assert res_pause[0][1] == pytest.approx(101.2, abs=0.05)
    assert res_pause[1][0] == pytest.approx(102.3, abs=0.05)

    # 3.1 无标点短句中间偶发卡顿/停顿（如「我发出…了吗？」）不得拦腰切碎
    hesit_toks = [
        _Tok("我", 0.0, 0.2), _Tok("发", 0.2, 0.4), _Tok("出", 0.4, 0.6),
        _Tok("了", 1.8, 2.0), _Tok("吗", 2.0, 2.2),
    ]
    res_hesit = align_sentences_to_timestamps(
        "我发出了吗？", hesit_toks, 100.0, 103.0, up_name="梨安", pub_date="2026-11-29", duration_sec=3600.0
    )
    assert len(res_hesit) == 1 and res_hesit[0][2] == "我发出了吗？"

    # 3.2 句内局部停顿保护：同一音频块后方还有其他句子时，句尾 1~2 字不得因全块剩余字数 >=4 被拦腰切出
    # 复现典型案例：「我想着我要发预约，然后就忘 | 了。」「小孩不能吃棒棒 | 糖。」
    def _build_toks(text: str, gap_before_idx: int, gap_sec: float) -> list[_Tok]:
        toks: list[_Tok] = []
        t = 0.0
        word_i = 0
        for ch in text:
            if ch in "，。！？!?、；： ":
                continue
            if word_i == gap_before_idx:
                t += gap_sec
            toks.append(_Tok(ch, round(t, 3), round(t + 0.16, 3)))
            t += 0.16
            word_i += 1
        return toks

    for sample_text, gap_idx, gap_s, expected_first in [
        ("我想着我要发预约，然后就忘了。我去，我这个记性。", 12, 2.40, "我想着我要发预约，然后就忘了。"),
        ("我想着我要发预约，然后就忘了。我去，我这个记性。", 12, 1.52, "我想着我要发预约，然后就忘了。"),
        ("棒棒糖别吃了，小孩不能吃棒棒糖。后续还有一句。", 13, 1.68, "棒棒糖别吃了，小孩不能吃棒棒糖。"),
        ("我想着我要发预约，然后就忘，了。我去，我这个记性。", 12, 1.36, "我想着我要发预约，然后就忘，了。"),
    ]:
        toks = _build_toks(sample_text, gap_idx, gap_s)
        out_lines = align_sentences_to_timestamps(
            sample_text, toks, 200.0, 220.0, up_name="又一", pub_date="2026-12-23", duration_sec=3600.0
        )
        assert out_lines[0][2] == expected_first
        assert all(line[2] not in ("了。", "糖。") for line in out_lines)

    # 3.3 同句内部真正长停顿（无标点 >=1.5s 且本句左右各 >=4 字）仍正常切句
    long_unpunct = "前半句说了挺长时间后面还有另一整句完整的话"
    toks_long = _build_toks(long_unpunct, 9, 1.80)
    out_long = align_sentences_to_timestamps(
        long_unpunct, toks_long, 300.0, 315.0, up_name="恬豆", pub_date="2026-12-23", duration_sec=3600.0
    )
    assert len(out_long) == 2
    assert out_long[0][2] == "前半句说了挺长时间"
    assert out_long[1][2] == "后面还有另一整句完整的话"

    # 4. 异常拉长时间戳去拉伸（模拟「我去！」被 ForcedAligner 首尾钉到 0.0s 与 10.2s）
    stretch_toks = [_Tok("我", 0.0, 9.4), _Tok("去", 9.6, 10.2)]
    res_stretch = align_sentences_to_timestamps(
        "我去！", stretch_toks, 500.0, 511.0, up_name="恬豆", pub_date="2026-11-29", duration_sec=3600.0
    )
    assert len(res_stretch) == 1
    assert res_stretch[0][2] == "我去！"
    assert (res_stretch[0][1] - res_stretch[0][0]) <= 2.0

    # 5. 相邻极短碎句合并（间隔 <= 0.35s 合并，间隔 >= 0.8s 不合并）
    tiny_text = "卧槽！吓死我了！"
    tiny_toks = [
        _Tok("卧", 1.0, 1.15), _Tok("槽", 1.15, 1.3),
        _Tok("吓", 1.45, 1.6), _Tok("死", 1.6, 1.75), _Tok("我", 1.75, 1.9), _Tok("了", 1.9, 2.05),
    ]
    res_tiny = align_sentences_to_timestamps(
        tiny_text, tiny_toks, 200.0, 203.0, up_name="又一", pub_date="2026-11-29", duration_sec=3600.0
    )
    assert len(res_tiny) == 1
    assert res_tiny[0][2] == "卧槽！吓死我了！"
    assert res_tiny[0][0] == pytest.approx(201.0, abs=0.05)
    assert res_tiny[0][1] == pytest.approx(202.05, abs=0.05)


def test_auto_discover_appended_parts_on_same_bvid(tmp_path: Path) -> None:
    """验证同 BV 后续在 B 站追加新分 P 时的自动发现与零开销跳过机制."""
    from sixiwanzi_corpus.bilibili_client import SpaceVideoBrief
    from sixiwanzi_corpus.ingest import ingest_from_up

    db_file = tmp_path / "append_parts.db"
    cfg = load_config(db_path=db_file)
    db = CorpusDB(db_file)

    class DynamicFakeBiliClient:
        def __init__(self) -> None:
            self.pages: List[VideoPageInfo] = [
                VideoPageInfo(page=1, cid=1001, part_title="P1 上半场", duration_sec=1800),
            ]
            self.brief_duration_override: int | None = None
            self.view_calls: int = 0

        def list_series_videos(self, **kwargs: Any) -> List[SpaceVideoBrief]:
            tot = (
                self.brief_duration_override
                if self.brief_duration_override is not None
                else sum(p.duration_sec for p in self.pages)
            )
            return [
                SpaceVideoBrief(
                    bvid="BV1APPEND0001",
                    title="【直播回放】追加分P测试",
                    pub_ts=1764600000,
                    pub_date="2026-12-01",
                    duration_sec=tot,
                    author="沐霂是MUMU呀",
                    mid=1878154667,
                )
            ]

        def get_video_info(self, bvid: str) -> VideoInfo:
            self.view_calls += 1
            return VideoInfo(
                bvid=bvid,
                aid=88888,
                title="【直播回放】追加分P测试",
                desc="测试简介",
                up_uid=1878154667,
                raw_up_name="沐霂是MUMU呀",
                pub_ts=1764600000,
                pub_date="2026-12-01",
                duration_sec=sum(p.duration_sec for p in self.pages),
                pages=list(self.pages),
            )

    fake = DynamicFakeBiliClient()

    # 1. 首次抓取：仅 P1 存在，登记为 pending
    s1 = ingest_from_up(db, cfg, "沐霂", limit=5, client=fake)  # type: ignore[arg-type]
    assert s1.parts_registered == 1
    assert fake.view_calls == 1
    assert db.get_video("BV1APPEND0001", 1)["subtitle_status"] == "pending"

    # 模拟 P1 已完成 Qwen3 转录
    with db.session() as conn:
        conn.execute(
            "UPDATE videos SET subtitle_status = 'ok', subtitle_lan = 'asr-qwen3-1.7b', line_count = 120 "
            "WHERE bvid = 'BV1APPEND0001' AND page = 1"
        )

    # 2. 远端未追加分 P（总时长仍为 1800s）：秒跳过，不发 get_video_info 请求
    s2 = ingest_from_up(db, cfg, "沐霂", limit=5, client=fake)  # type: ignore[arg-type]
    assert s2.parts_registered == 0
    assert s2.parts_skipped == 1
    assert fake.view_calls == 1

    # 3. 远端追加 P2（总时长 1800s -> 3600s）：自动检测总时长增长，复检并只登记 P2，P1 保持 ok 不变
    fake.pages.append(VideoPageInfo(page=2, cid=1002, part_title="P2 下半场", duration_sec=1800))
    logs: List[str] = []
    s3 = ingest_from_up(db, cfg, "沐霂", limit=5, client=fake, progress_cb=logs.append)  # type: ignore[arg-type]
    assert s3.parts_registered == 1
    assert s3.parts_skipped == 1
    assert fake.view_calls == 2
    assert any("检测到远端总时长增加" in line for line in logs)
    assert db.get_video("BV1APPEND0001", 1)["subtitle_status"] == "ok"
    assert db.get_video("BV1APPEND0001", 1)["line_count"] == 120
    assert db.get_video("BV1APPEND0001", 2)["subtitle_status"] == "pending"
    assert db.get_video("BV1APPEND0001", 2)["duration_sec"] == 1800

    # 模拟 P2 转录完成
    with db.session() as conn:
        conn.execute(
            "UPDATE videos SET subtitle_status = 'ok', subtitle_lan = 'asr-qwen3-1.7b', line_count = 95 "
            "WHERE bvid = 'BV1APPEND0001' AND page = 2"
        )

    # 4. 补齐后再次拉取（总时长 3600s == 本地 3600s）：恢复零请求跳过
    s4 = ingest_from_up(db, cfg, "沐霂", limit=5, client=fake)  # type: ignore[arg-type]
    assert s4.parts_registered == 0
    assert s4.parts_skipped == 1
    assert fake.view_calls == 2

    # 5. 若远端总时长反而变短（例如删剪旧分 P），不得触发死循环重复拉取
    fake.brief_duration_override = 3000
    s5 = ingest_from_up(db, cfg, "沐霂", limit=5, client=fake)  # type: ignore[arg-type]
    assert s5.parts_registered == 0
    assert s5.parts_skipped == 1
    assert fake.view_calls == 2
    fake.brief_duration_override = None

    # 6. 直接通过 ingest_bvids(..., check_new_parts=True) 也能在无列表时长时发现追加的 P3
    fake.pages.append(VideoPageInfo(page=3, cid=1003, part_title="P3 加班场", duration_sec=900))
    s6 = ingest_bvids(db, cfg, ["BV1APPEND0001"], check_new_parts=True, client=fake)  # type: ignore[arg-type]
    assert s6.parts_registered == 1
    assert s6.parts_skipped == 2
    assert fake.view_calls == 3
    assert db.get_video("BV1APPEND0001", 1)["subtitle_status"] == "ok"
    assert db.get_video("BV1APPEND0001", 2)["subtitle_status"] == "ok"
    assert db.get_video("BV1APPEND0001", 3)["subtitle_status"] == "pending"


def test_manual_backfill_community_video_chronological_and_admin_isolation(tmp_path: Path) -> None:
    """验证主动补录民间录播入口：按投稿时间插入时间轴、全流程编排、不冲突现有增量与公网隔离."""
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.manual_backfill import (
        backfill_manual_video,
        extract_bvid,
    )
    from sixiwanzi_corpus.sync_delta import build_manifest, export_delta

    # 1. URL / 裸 BV 解析校验
    assert extract_bvid("BV1COMM000001") == "BV1COMM000001"
    assert extract_bvid("https://www.bilibili.com/video/BV1COMM000001/?p=2&vd_source=abc") == "BV1COMM000001"
    with pytest.raises(ValueError):
        extract_bvid("https://www.bilibili.com/video/not_a_bvid")

    db_file = tmp_path / "manual_backfill.db"
    cfg = load_config(db_path=db_file)
    db = CorpusDB(db_file)
    db.init_db()

    # 先写入一早一晚两场官方录播（2026-11-20 与 2026-11-26）
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFF000001",
            page=1,
            up_uid=1878154667,
            up_name="沐霂",
            title="【直播回放】官方较早场",
            pub_date="2026-11-20",
            pub_ts=1763640000,
            duration_sec=3600,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1OFF000001",
                page=1,
                pub_date="2026-11-20",
                start_sec=10.0,
                end_sec=13.0,
                content="补录时间轴检验早场",
                source="qwen3_asr",
                speaker_label="host",
                speaker_name="沐霂",
            )
        ],
    )
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFF000002",
            page=1,
            up_uid=1878154667,
            up_name="沐霂",
            title="【直播回放】官方较晚场",
            pub_date="2026-11-26",
            pub_ts=1764158400,
            duration_sec=3600,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1OFF000002",
                page=1,
                pub_date="2026-11-26",
                start_sec=10.0,
                end_sec=13.0,
                content="补录时间轴检验晚场",
                source="qwen3_asr",
                speaker_label="host",
                speaker_name="沐霂",
            )
        ],
    )

    # 模拟民间录播组上传的一场官方缺失录播（投稿时间 2026-11-23）
    class FakeCommunityBili:
        def get_video_info(self, bvid: str) -> VideoInfo:
            return VideoInfo(
                bvid=bvid,
                aid=77777,
                title="【民间录播】2026.11.23 沐霂未上传场补档",
                desc="粉丝录播补档",
                up_uid=99999999,
                raw_up_name="四禧民间录播组",
                pub_ts=1763899200,
                pub_date="2026-11-23",
                duration_sec=5400,
                pages=[
                    VideoPageInfo(page=1, cid=55501, part_title="全场录播", duration_sec=5400),
                ],
            )

    fake_bili = FakeCommunityBili()

    # 2. 民间投稿未指定归属成员时，应明确报错防止污染成员列表
    with pytest.raises(ValueError, match="归属成员"):
        backfill_manual_video(
            db,
            cfg,
            "https://www.bilibili.com/video/BV1COMM000001/",
            register_only=True,
            client=fake_bili,  # type: ignore[arg-type]
        )

    # 3. 指定成员别名（大沐博士 -> 沐霂）执行完整补录（模拟隔离暂存库 Qwen3 + 声纹回调）
    def fake_qwen(target_db: CorpusDB, bvid: str, pages: Any, force: bool) -> Dict[str, Any]:
        # 中间态仅写入隔离暂存库，主库此时不应存在该 BV
        assert target_db.db_path != db.db_path
        assert db.get_video(bvid, 1) is None
        rec = target_db.get_video(bvid, 1)
        assert rec is not None
        assert rec["up_name"] == "沐霂"
        assert rec["pub_date"] == "2026-11-23"
        target_db.save_video_and_subtitles(
            VideoRecord(
                bvid=bvid,
                page=1,
                cid=55501,
                up_uid=99999999,
                up_name=rec["up_name"],
                raw_up_name=rec["raw_up_name"],
                title=rec["title"],
                part_title=rec["part_title"],
                pub_date=rec["pub_date"],
                pub_ts=int(rec["pub_ts"]),
                duration_sec=5400,
                subtitle_lan="asr-qwen3-1.7b",
                subtitle_status="ok",
                voiceprint_status="none",
                extra_meta=rec["extra_meta"],
            ),
            [
                SubtitleRow(
                    up_name=rec["up_name"],
                    bvid=bvid,
                    page=1,
                    pub_date=rec["pub_date"],
                    start_sec=20.0,
                    end_sec=23.5,
                    content="补录时间轴检验民间中场沐沐来啦",
                    source="qwen3_asr",
                )
            ],
            replace_existing=True,
        )
        return {"ran": True, "returncode": 0}

    def fake_sv(target_db: CorpusDB, bvid: str, pages: Any, force: bool) -> Dict[str, Any]:
        win = SearchService(target_db).get_subtitle_window(bvid, 1)
        sid = win["items"][0]["id"]
        target_db.update_part_voiceprint_scores(bvid, 1, [(sid, "host", 0.78, "沐霂")], status="done")
        return {"ran": True, "parts_scored": 1, "parts_failed": 0}

    res = backfill_manual_video(
        db,
        cfg,
        "https://www.bilibili.com/video/BV1COMM000001/?vd_source=xyz",
        up_name="大沐博士",
        note="官方未上传，民间补档",
        client=fake_bili,  # type: ignore[arg-type]
        qwen_runner=fake_qwen,
        voiceprint_runner=fake_sv,
    )
    assert res["status"] == "ok"
    assert res["bvid"] == "BV1COMM000001"
    assert res["up_name"] == "沐霂"
    assert res["raw_up_name"] == "四禧民间录播组"
    assert res["community_upload"] is True
    assert res["pub_date"] == "2026-11-23"
    assert res["parts"][0]["subtitle_status"] == "ok"
    assert res["parts"][0]["voiceprint_status"] == "done"
    assert res["parts"][0]["ingest_origin"] == "manual_backfill"

    # 4. 校验按投稿时间准确插入时间轴（2026-11-26 -> 2026-11-23 -> 2026-11-20），且词表纠错已将 沐沐 -> 沐霂
    svc = SearchService(db)
    hits_desc = svc.search(SearchQuery(q="补录时间轴检验", up_names=["沐霂"], sort="date_desc"))
    assert [it["bvid"] for it in hits_desc["items"]] == ["BV1OFF000002", "BV1COMM000001", "BV1OFF000001"]
    assert [it["pub_date"] for it in hits_desc["items"]] == ["2026-11-26", "2026-11-23", "2026-11-20"]
    assert "沐霂来啦" in hits_desc["items"][1]["content"]

    # 5. 校验增量热同步可自动感知并打包该民间补录视频
    delta_file = tmp_path / "manual_delta.json.gz"
    cloud_db = CorpusDB(tmp_path / "cloud_manual.db")
    cloud_db.init_db()
    exp = export_delta(db, build_manifest(cloud_db), delta_file)
    assert exp["parts_new"] == 3

    # 6. register_only + 可选日期覆写校验
    res_reg = backfill_manual_video(
        db,
        cfg,
        "BV1COMM000002",
        up_name="沐霂",
        pub_date_override="2025-05-01",
        register_only=True,
        client=fake_bili,  # type: ignore[arg-type]
    )
    assert res_reg["register_only"] is True
    assert res_reg["qwen3"]["ran"] is False
    assert res_reg["pub_date"] == "2025-05-01"
    v2 = db.get_video("BV1COMM000002", 1)
    assert v2["subtitle_status"] == "pending"
    meta2 = json.loads(v2["extra_meta"])
    assert meta2["orig_pub_date"] == "2026-11-23"

    # 7. 公私路由隔离校验：公网只读模式严禁暴露 /api/v1/admin/videos/backfill
    pub_client = TestClient(create_app(db_path=db_file, enable_admin=False))
    assert pub_client.post(
        "/api/v1/admin/videos/backfill", json={"video": "BV1COMM000001", "up_name": "沐霂"}
    ).status_code == 404
    assert pub_client.get("/api/v1/admin/videos/backfill/status").status_code == 404

    loc_client = TestClient(create_app(db_path=db_file, enable_admin=True))
    assert loc_client.get("/api/v1/admin/videos/backfill/status").status_code == 200
    assert loc_client.post(
        "/api/v1/admin/videos/backfill", json={"video": "not-valid-bvid", "up_name": "沐霂"}
    ).status_code == 400
    assert loc_client.post(
        "/api/v1/admin/videos/backfill", json={"video": "BV1COMM000001", "up_name": "不存在成员"}
    ).status_code == 400


def test_incremental_staging_cache_isolation_pause_merge_and_commit_gate(tmp_path: Path) -> None:
    """验证隔离缓存库增量机制：中间态绝不污染主库、严格门禁原子合入、暂停后下次同步自动合并续跑."""
    from sixiwanzi_corpus.bilibili_client import SpaceVideoBrief
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.incremental_staging import (
        commit_completed_from_cache,
        get_cache_queue_stats,
        stage_incremental_from_ups,
    )

    main_db = CorpusDB(tmp_path / "main.db")
    cache_db = CorpusDB(tmp_path / "cache.db")
    cfg = load_config(db_path=main_db.db_path)
    main_db.init_db()
    cache_db.init_db()

    # 主库已有 1 场旧回放（BV1OLD000001 P1 ok, 1800s）
    main_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OLD000001",
            page=1,
            cid=101,
            up_uid=1878154667,
            up_name="沐霂",
            title="【直播回放】旧场次",
            pub_date="2026-11-28",
            pub_ts=1764330000,
            duration_sec=1800,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1OLD000001",
                page=1,
                pub_date="2026-11-28",
                start_sec=5.0,
                end_sec=8.0,
                content="主库原有稳定字幕",
                source="qwen3_asr",
                speaker_label="host",
                speaker_name="沐霂",
            )
        ],
    )

    class FakeStageBili:
        def __init__(self) -> None:
            # BV1OLD000001 追加了 P2 (1200s)；BV1NEW000001 有 P1 (1500s) + P2 (10s 碎片) + P3 (1600s)
            self.videos: Dict[str, List[VideoPageInfo]] = {
                "BV1OLD000001": [
                    VideoPageInfo(page=1, cid=101, part_title="P1", duration_sec=1800),
                    VideoPageInfo(page=2, cid=102, part_title="P2 追加场", duration_sec=1200),
                ],
                "BV1NEW000001": [
                    VideoPageInfo(page=1, cid=201, part_title="P1 上半场", duration_sec=1500),
                    VideoPageInfo(page=2, cid=202, part_title="P2 短碎片", duration_sec=10),
                    VideoPageInfo(page=3, cid=203, part_title="P3 下半场", duration_sec=1600),
                ],
            }
            self.pub_dates: Dict[str, Tuple[str, int]] = {
                "BV1OLD000001": ("2026-11-28", 1764330000),
                "BV1NEW000001": ("2026-12-01", 1764589200),
            }

        def list_series_videos(self, **kwargs: Any) -> List[SpaceVideoBrief]:
            out: List[SpaceVideoBrief] = []
            for bvid, pages in self.videos.items():
                pd, pts = self.pub_dates[bvid]
                out.append(
                    SpaceVideoBrief(
                        bvid=bvid,
                        title=f"回放 {bvid}",
                        pub_ts=pts,
                        pub_date=pd,
                        duration_sec=sum(p.duration_sec for p in pages),
                        author="沐霂是MUMU呀",
                        mid=1878154667,
                    )
                )
            return out

        def get_video_info(self, bvid: str) -> VideoInfo:
            pages = self.videos[bvid]
            pd, pts = self.pub_dates[bvid]
            return VideoInfo(
                bvid=bvid,
                aid=12345,
                title=f"回放 {bvid}",
                desc="",
                up_uid=1878154667,
                raw_up_name="沐霂是MUMU呀",
                pub_ts=pts,
                pub_date=pd,
                duration_sec=sum(p.duration_sec for p in pages),
                pages=list(pages),
            )

    fake = FakeStageBili()

    # 1. 阶段 1 增量发现：只写入缓存库，主库严格零写入
    st1 = stage_incremental_from_ups(main_db, cache_db, cfg, targets=["沐霂"], limit=10, client=fake)  # type: ignore[arg-type]
    assert st1["parts_staged_pending"] == 3  # BV1OLD P2 + BV1NEW P1 + BV1NEW P3
    assert st1["parts_staged_short"] == 1    # BV1NEW P2 (<15s)
    assert main_db.get_stats()["video_parts_total"] == 1  # 主库纹丝不动！
    assert cache_db.get_stats()["video_parts_total"] == 4

    q1 = get_cache_queue_stats(cache_db)
    assert q1["pending_asr_parts"] == 3
    assert q1["ready_to_commit_terminal_parts"] == 1
    assert q1["has_gpu_work"] is True

    # 2. 模拟「中途暂停」后的中间态：
    #    - BV1OLD P2：已完成 Qwen3 + 声纹 done（彻底完工）
    #    - BV1NEW P1：仅完成 Qwen3，声纹还是 none（中间态，绝不能合入主库！）
    #    - BV1NEW P3：仍为 pending（中间态，绝不能合入主库！）
    cache_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OLD000001",
            page=2,
            cid=102,
            up_uid=1878154667,
            up_name="沐霂",
            title="回放 BV1OLD000001",
            pub_date="2026-11-28",
            pub_ts=1764330000,
            duration_sec=1200,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
            song_filter_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1OLD000001",
                page=2,
                pub_date="2026-11-28",
                start_sec=12.0,
                end_sec=15.0,
                content="缓存库原子合入验证句子",
                source="qwen3_asr",
                speaker_label="host",
                speaker_name="沐霂",
                speaker_sim=0.77,
            )
        ],
        replace_existing=True,
    )
    cache_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1NEW000001",
            page=1,
            cid=201,
            up_uid=1878154667,
            up_name="沐霂",
            title="回放 BV1NEW000001",
            pub_date="2026-12-01",
            pub_ts=1764589200,
            duration_sec=1500,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="none",
            song_filter_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1NEW000001",
                page=1,
                pub_date="2026-12-01",
                start_sec=10.0,
                end_sec=13.0,
                content="未完成声纹中间态不得进入主库",
                source="qwen3_asr",
            )
        ],
        replace_existing=True,
    )

    # 3. 严格门禁合入：仅 BV1OLD P2 (ok+done) 与 BV1NEW P2 (<15s 终态) 合入主库；
    #    未完成声纹的 BV1NEW P1 与 pending 的 BV1NEW P3 严禁进入主库，继续留在缓存库
    c1 = commit_completed_from_cache(main_db, cache_db, optimize_main=True)
    assert c1["committed_ok_parts"] == 1
    assert c1["committed_terminal_parts"] == 1
    assert c1["committed_subtitles"] == 1
    assert main_db.get_video("BV1OLD000001", 2)["subtitle_status"] == "ok"
    assert main_db.get_video("BV1OLD000001", 2)["voiceprint_status"] == "done"
    assert main_db.get_video("BV1NEW000001", 2)["subtitle_status"] == "no_subtitle"
    assert main_db.get_video("BV1NEW000001", 1) is None
    assert main_db.get_video("BV1NEW000001", 3) is None

    # 主库 FTS5 可立刻搜到已合入的 BV1OLD P2，且绝不会搜到未完成声纹的 BV1NEW P1
    svc_main = SearchService(main_db)
    assert svc_main.search(SearchQuery(q="缓存库原子合入验证"))["pagination"]["total"] == 1
    assert svc_main.search(SearchQuery(q="未完成声纹中间态"))["pagination"]["total"] == 0

    # 4. 下次定时同步：远端又新增 BV1NEW000002；缓存库中 BV1NEW P1 的已转录成果应被保留（不重复转录），
    #    BV1NEW P3 与新发现的 BV1NEW000002 合并入队；另验证 song_filter_status='none' 也会被门禁拦住
    fake.videos["BV1NEW000002"] = [VideoPageInfo(page=1, cid=301, part_title="P1", duration_sec=2000)]
    fake.pub_dates["BV1NEW000002"] = ("2026-12-03", 1764762000)
    st2 = stage_incremental_from_ups(main_db, cache_db, cfg, targets=["沐霂"], limit=10, client=fake)  # type: ignore[arg-type]
    assert st2["parts_staged_pending"] == 1  # 仅新增 BV1NEW000002 P1
    assert cache_db.get_video("BV1NEW000001", 1)["subtitle_status"] == "ok"  # 保留上次已转录结果
    assert cache_db.get_video("BV1NEW000001", 3)["subtitle_status"] == "pending"
    q2 = get_cache_queue_stats(cache_db)
    assert q2["pending_asr_parts"] == 2  # BV1NEW000001 P3 + BV1NEW000002 P1
    assert q2["pending_sv_parts"] == 1   # BV1NEW000001 P1
    assert q2["pending_song_parts"] == 0

    # 4b. 验证 song_filter_status='none' 的异常漏洗分 P 绝不能通过合入门禁，且能被队列感知为 pending_song_parts
    cache_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1NOSONG001",
            page=1,
            up_uid=1878154667,
            up_name="沐霂",
            title="未跑歌曲过滤测试",
            pub_date="2026-12-03",
            pub_ts=1764762001,
            duration_sec=1200,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
            song_filter_status="none",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1NOSONG001",
                page=1,
                pub_date="2026-12-03",
                start_sec=1.0,
                end_sec=4.0,
                content="未完成歌曲过滤不得提前合入主库",
                source="qwen3_asr",
                speaker_label="host",
                speaker_name="沐霂",
            )
        ],
        replace_existing=True,
    )
    q_song = get_cache_queue_stats(cache_db)
    assert q_song["pending_song_parts"] == 1
    assert q_song["ready_to_commit_ok_parts"] == 0
    c_block = commit_completed_from_cache(main_db, cache_db, optimize_main=False)
    assert c_block["committed_ok_parts"] == 0
    assert main_db.get_video("BV1NOSONG001", 1) is None
    # 模拟兜底歌词清洗把纯音乐分 P 洗成 0 行（line_count=0, song_filter_status='done'）-> 作为终态 asr_empty 合入清理
    cache_db.apply_part_song_filter(
        "BV1NOSONG001",
        1,
        [int(SearchService(cache_db).get_subtitle_window("BV1NOSONG001", 1)["items"][0]["id"])],
        status="done",
    )
    q_after_clean = get_cache_queue_stats(cache_db)
    assert q_after_clean["pending_song_parts"] == 0
    assert q_after_clean["ready_to_commit_terminal_parts"] == 1
    c_term = commit_completed_from_cache(main_db, cache_db, optimize_main=False)
    assert c_term["committed_terminal_parts"] == 1
    assert main_db.get_video("BV1NOSONG001", 1)["subtitle_status"] == "asr_empty"
    assert main_db.get_video("BV1NOSONG001", 1)["song_filter_status"] == "done"

    # 5. 模拟把剩余分 P 全部补齐（含硬保护校验：即便缓存库强行塞入主库已有 ok 分 P，也不得覆盖主库）
    with cache_db.session() as conn:
        conn.execute(
            "UPDATE videos SET voiceprint_status = 'done', song_filter_status = 'done' WHERE bvid = 'BV1NEW000001' AND page = 1"
        )
    for b, p in (("BV1NEW000001", 3), ("BV1NEW000002", 1)):
        cache_db.save_video_and_subtitles(
            VideoRecord(
                bvid=b,
                page=p,
                up_uid=1878154667,
                up_name="沐霂",
                title=f"回放 {b}",
                pub_date="2026-12-03",
                pub_ts=1764762000,
                duration_sec=1600,
                subtitle_lan="asr-qwen3-1.7b",
                subtitle_status="ok",
                voiceprint_status="done",
                song_filter_status="done",
            ),
            [
                SubtitleRow(
                    up_name="沐霂",
                    bvid=b,
                    page=p,
                    pub_date="2026-12-03",
                    start_sec=1.0,
                    end_sec=4.0,
                    content=f"合并续跑完成 {b} P{p}",
                    source="qwen3_asr",
                    speaker_label="host",
                    speaker_name="沐霂",
                )
            ],
            replace_existing=True,
        )
    # 故意向缓存库写入一个与主库已有 ok 冲突的分 P，验证硬保护不覆盖主库原文
    cache_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OLD000001",
            page=1,
            up_uid=1878154667,
            up_name="沐霂",
            title="恶意覆盖测试",
            pub_date="2026-11-28",
            duration_sec=1800,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
            song_filter_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1OLD000001",
                page=1,
                pub_date="2026-11-28",
                start_sec=5.0,
                end_sec=8.0,
                content="绝不应该覆盖主库原有字幕",
                source="qwen3_asr",
                speaker_label="host",
                speaker_name="沐霂",
            )
        ],
        replace_existing=True,
    )

    c2 = commit_completed_from_cache(main_db, cache_db, optimize_main=True)
    assert c2["committed_ok_parts"] == 3
    assert c2["skipped_existing_ok"] == 1
    assert c2["cache_remaining"]["cache_total_parts"] == 0
    assert svc_main.search(SearchQuery(q="主库原有稳定字幕"))["pagination"]["total"] == 1
    assert svc_main.search(SearchQuery(q="绝不应该覆盖主库原有字幕"))["pagination"]["total"] == 0
    assert svc_main.search(SearchQuery(q="合并续跑完成"))["pagination"]["total"] == 2


def test_admin_correction_rules_crud_preview_and_hot_reload(tmp_path: Path) -> None:
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord

    db_file = tmp_path / "rules_admin.db"
    db = CorpusDB(db_file)
    db.init_db()
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1RULE000001",
            page=1,
            up_name="沐霂",
            pub_date="2026-12-01",
            subtitle_status="ok",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1RULE000001",
                page=1,
                pub_date="2026-12-01",
                start_sec=1.0,
                end_sec=3.0,
                content="欢迎木宝和老木宝来直播间",
            ),
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1RULE000001",
                page=1,
                pub_date="2026-12-01",
                start_sec=4.0,
                end_sec=6.0,
                content="木宝这条被人工锁定不改",
                content_locked=1,
            ),
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1RULE000001",
                page=1,
                pub_date="2026-12-01",
                start_sec=7.0,
                end_sec=9.0,
                content="今天吃脆脆鲨真开心",
            ),
        ],
    )
    with db.session() as conn:
        conn.execute(
            "UPDATE subtitles SET content_locked = 1 WHERE bvid = 'BV1RULE000001' AND start_sec = 4.0"
        )

    rules_file = tmp_path / "correction_rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "version": "1.3",
                "description": "测试错词表",
                "replace_rules": [
                    {
                        "id": "seed_mubao_t1",
                        "tier": 1,
                        "target": "沐宝",
                        "pattern": "木宝",
                        "fts_probes": ["木宝"],
                        "note": "初始测试规则",
                    }
                ],
                "fuzzy_groups": [["四禧丸子", "四喜丸子"]],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # 1. 公网只读模式严格屏蔽全部错词表管理接口
    pub_client = TestClient(create_app(db_path=db_file, enable_admin=False, rules_path=rules_file))
    assert pub_client.get("/api/v1/admin/rules").status_code == 404
    assert pub_client.delete("/api/v1/admin/rules/replace/seed_mubao_t1").status_code == 404
    assert pub_client.post("/api/v1/admin/rules/fuzzy", json={"terms": ["甲", "乙"]}).status_code == 404

    # 2. 本地管理模式：查看现有规则
    client = TestClient(create_app(db_path=db_file, enable_admin=True, rules_path=rules_file))
    r_list = client.get("/api/v1/admin/rules")
    assert r_list.status_code == 200
    body = r_list.json()
    assert body["replace_rules_count"] == 1
    assert body["fuzzy_groups_count"] == 1
    assert body["replace_rules"][0]["id"] == "seed_mubao_t1"

    # 3. 拦截危险空匹配正则与非法正则
    bad_empty = client.post(
        "/api/v1/admin/rules/replace/preview",
        json={"target": "沐宝", "pattern": ".*", "fts_probes": ["木宝"]},
    )
    assert bad_empty.status_code == 400
    bad_syntax = client.post(
        "/api/v1/admin/rules/replace",
        json={"target": "沐宝", "pattern": "(未闭合", "fts_probes": ["木宝"]},
    )
    assert bad_syntax.status_code == 400

    # 4. 预览 Tier 2 边界保护正则（排除 老木宝，同时跳过人工锁定行）
    r_prev = client.post(
        "/api/v1/admin/rules/replace/preview",
        json={
            "tier": 2,
            "target": "沐宝",
            "pattern": "(?<!老)木宝",
            "fts_probes": ["木宝"],
        },
    )
    assert r_prev.status_code == 200
    prev_data = r_prev.json()
    assert prev_data["matched_count"] == 1
    assert prev_data["locked_skipped"] == 1
    assert prev_data["samples"][0]["new"] == "欢迎沐宝和老木宝来直播间"

    # 5. 编辑已有规则为 Tier 2 并仅对该规则立即洗库
    r_edit = client.put(
        "/api/v1/admin/rules/replace/seed_mubao_t1",
        json={
            "tier": 2,
            "target": "沐宝",
            "pattern": "(?<!老)木宝",
            "fts_probes": ["木宝"],
            "note": "保护 老木宝",
            "apply_corpus": True,
        },
    )
    assert r_edit.status_code == 200
    assert r_edit.json()["status"] == "updated"
    assert r_edit.json()["normalization"]["updated"] == 1
    assert apply_domain_corrections("欢迎木宝和老木宝", rules_path=rules_file) == "欢迎沐宝和老木宝"

    # 6. 新建第二条规则 -> 删除初始规则 -> 校验落盘与热重载
    r_add = client.post(
        "/api/v1/admin/rules/replace",
        json={
            "id": "snack_shark_t1",
            "tier": 1,
            "target": "脆脆虾",
            "pattern": "脆脆鲨",
            "fts_probes": ["脆脆鲨"],
            "apply_corpus": True,
        },
    )
    assert r_add.status_code == 200
    assert r_add.json()["normalization"]["updated"] == 1

    r_del = client.delete("/api/v1/admin/rules/replace/seed_mubao_t1")
    assert r_del.status_code == 200
    assert r_del.json()["status"] == "deleted"
    assert apply_domain_corrections("欢迎木宝", rules_path=rules_file) == "欢迎木宝"
    assert apply_domain_corrections("脆脆鲨", rules_path=rules_file) == "脆脆虾"

    # 7. Tier 3 模糊搜索词组 新增 / 编辑 / 删除 + mtime 自动热重载
    r_fadd = client.post("/api/v1/admin/rules/fuzzy", json={"terms": ["沐宝", "木宝"]})
    assert r_fadd.status_code == 200
    idx = r_fadd.json()["index"]
    expr1, _ = build_fuzzy_fts_query("沐宝", fuzzy=True, rules_path=rules_file)
    assert '"木 宝"' in expr1

    r_fupd = client.put(f"/api/v1/admin/rules/fuzzy/{idx}", json={"terms": ["沐宝", "木宝", "慕宝"]})
    assert r_fupd.status_code == 200
    expr2, _ = build_fuzzy_fts_query("沐宝", fuzzy=True, rules_path=rules_file)
    assert '"慕 宝"' in expr2

    r_fdel = client.delete(f"/api/v1/admin/rules/fuzzy/{idx}")
    assert r_fdel.status_code == 200
    expr3, _ = build_fuzzy_fts_query("沐宝", fuzzy=True, rules_path=rules_file)
    assert '"木 宝"' not in expr3


def test_manual_edit_candidate_extraction_consensus_ignore_and_revert(tmp_path: Path) -> None:
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord

    db_file = tmp_path / "cand.db"
    db = CorpusDB(db_file)
    db.init_db()
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1CAND000001",
            page=1,
            up_name="沐霂",
            pub_date="2026-12-03",
            subtitle_status="ok",
        ),
        [
            SubtitleRow(up_name="沐霂", bvid="BV1CAND000001", page=1, pub_date="2026-12-03", start_sec=1.0, end_sec=3.0, content="谢谢星宝的礼物"),
            SubtitleRow(up_name="沐霂", bvid="BV1CAND000001", page=1, pub_date="2026-12-03", start_sec=4.0, end_sec=6.0, content="欢迎星宝来直播间"),
            SubtitleRow(up_name="沐霂", bvid="BV1CAND000001", page=1, pub_date="2026-12-03", start_sec=7.0, end_sec=9.0, content="星宝今天也在吗"),
            SubtitleRow(up_name="沐霂", bvid="BV1CAND000001", page=1, pub_date="2026-12-03", start_sec=10.0, end_sec=12.0, content="大家都在玩脆脆鲨游戏"),
            SubtitleRow(up_name="沐霂", bvid="BV1CAND000001", page=1, pub_date="2026-12-03", start_sec=13.0, end_sec=15.0, content="这条会被回滚不进候选"),
        ],
    )
    rules_file = tmp_path / "cand_rules.json"
    rules_file.write_text(
        json.dumps({"version": "1.3", "replace_rules": [], "fuzzy_groups": []}, ensure_ascii=False),
        encoding="utf-8",
    )

    with db.session() as conn:
        ids = [int(r[0]) for r in conn.execute("SELECT id FROM subtitles ORDER BY start_sec ASC").fetchall()]

    # 两次改同一新词（仅差 星->欣，靠公共后缀 宝 自动共识扩成 星宝->欣宝）
    db.edit_subtitle(ids[0], content="谢谢欣宝的礼物", note="改新外号")
    db.edit_subtitle(ids[1], content="欢迎欣宝来直播间", note="改新外号")
    # 一次单字新词改动（鲨->虾，上下文有 脆脆鲨->脆脆虾 扩词建议）
    db.edit_subtitle(ids[3], content="大家都在玩脆脆虾游戏", note="听错")
    # 一次修改后立即回滚（不应进入候选）
    ev_rev = db.edit_subtitle(ids[4], content="这条会被回滚测试撤回")
    db.revert_subtitle_edit(int(ev_rev["edit_id"]))

    # 公网只读模式屏蔽候选接口
    pub_client = TestClient(create_app(db_path=db_file, enable_admin=False, rules_path=rules_file))
    assert pub_client.get("/api/v1/admin/rules/candidates").status_code == 404

    client = TestClient(create_app(db_path=db_file, enable_admin=True, rules_path=rules_file))

    # 默认隐藏单字改动：星宝->欣宝 自动扩为 2 字候选直接浮现，且统计全库还剩 1 条待修
    r1 = client.get("/api/v1/admin/rules/candidates")
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["total_edits_scanned"] == 3
    assert d1["hidden_single_char_count"] == 1
    assert len(d1["items"]) == 1
    it0 = d1["items"][0]
    assert it0["wrong"] == "星宝" and it0["right"] == "欣宝"
    assert it0["edit_count"] == 2
    assert it0["corpus_hits"] == 1

    # 开启 include_single_char=true：单字 鲨->虾 出现并带 脆鲨->脆虾 / 脆脆鲨->脆脆虾 扩词建议
    r2 = client.get("/api/v1/admin/rules/candidates", params={"include_single_char": "true"})
    assert r2.status_code == 200
    single_items = [x for x in r2.json()["items"] if x["is_single_char"]]
    assert len(single_items) == 1
    assert single_items[0]["wrong"] == "鲨" and single_items[0]["right"] == "虾"
    exp_pairs = {(e["wrong"], e["right"]) for e in single_items[0]["suggested_expansions"]}
    assert ("脆鲨", "脆虾") in exp_pairs or ("脆脆鲨", "脆脆虾") in exp_pairs

    # 忽略 -> 消失；带 include_ignored 可见；恢复 -> 重现
    r_ign = client.post(
        "/api/v1/admin/rules/candidates/ignore",
        json={"wrong_term": "星宝", "right_term": "欣宝", "reason": "临时测试忽略"},
    )
    assert r_ign.status_code == 200
    assert client.get("/api/v1/admin/rules/candidates").json()["candidate_count"] == 0
    r_show_ign = client.get("/api/v1/admin/rules/candidates", params={"include_ignored": "true"})
    assert r_show_ign.json()["items"][0]["status"] == "ignored"

    r_unign = client.post(
        "/api/v1/admin/rules/candidates/unignore",
        json={"wrong_term": "星宝", "right_term": "欣宝"},
    )
    assert r_unign.status_code == 200
    assert client.get("/api/v1/admin/rules/candidates").json()["candidate_count"] == 1


def test_admin_resegment_merge_split_delete_revert_and_guards(tmp_path: Path) -> None:
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord

    db_file = tmp_path / "reseg.db"
    db = CorpusDB(db_file)
    db.init_db()
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1RESEG00001",
            page=1,
            up_name="沐霂",
            pub_date="2026-12-03",
            subtitle_status="ok",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1RESEG00001",
                page=1,
                pub_date="2026-12-03",
                start_sec=10.0,
                end_sec=12.0,
                content="今天晚上咱们",
                speaker_label="host",
                speaker_name="沐霂",
            ),
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1RESEG00001",
                page=1,
                pub_date="2026-12-03",
                start_sec=12.0,
                end_sec=14.5,
                content="一起去打麻将吧",
                speaker_label="host",
                speaker_name="沐霂",
            ),
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1RESEG00001",
                page=1,
                pub_date="2026-12-03",
                start_sec=20.0,
                end_sec=26.0,
                content="视频台词他直接跑了 哈哈哈哈太好笑了",
                speaker_label="mixed",
                speaker_name="沐霂",
            ),
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1RESEG00001",
                page=1,
                pub_date="2026-12-03",
                start_sec=30.0,
                end_sec=31.0,
                content="幻觉乱码废句测试",
                speaker_label="external",
                speaker_name="",
            ),
        ],
    )
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1RESEG00002",
            page=1,
            up_name="沐霂",
            pub_date="2026-12-03",
            subtitle_status="ok",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1RESEG00002",
                page=1,
                pub_date="2026-12-03",
                start_sec=1.0,
                end_sec=2.0,
                content="另一场字幕",
            )
        ],
    )

    with db.session() as conn:
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM subtitles WHERE bvid = 'BV1RESEG00001' ORDER BY start_sec ASC"
            ).fetchall()
        ]
        other_id = int(
            conn.execute("SELECT id FROM subtitles WHERE bvid = 'BV1RESEG00002'").fetchone()[0]
        )

    # 1. 公网只读模式屏蔽重分句接口
    pub_client = TestClient(create_app(db_path=db_file, enable_admin=False))
    assert (
        pub_client.post(
            "/api/v1/admin/subtitles/resegment",
            json={"subtitle_ids": [ids[0]], "segments": []},
        ).status_code
        == 404
    )

    client = TestClient(create_app(db_path=db_file, enable_admin=True))
    svc = SearchService(db)

    # 2. 安全校验：拒绝不连续选区、跨场次选区、非法时间戳
    r_non_contig = client.post(
        "/api/v1/admin/subtitles/resegment",
        json={
            "subtitle_ids": [ids[0], ids[2]],
            "segments": [{"start_sec": 10.0, "end_sec": 26.0, "content": "跨段合并"}],
        },
    )
    assert r_non_contig.status_code == 400
    r_cross = client.post(
        "/api/v1/admin/subtitles/resegment",
        json={
            "subtitle_ids": [ids[0], other_id],
            "segments": [{"start_sec": 1.0, "end_sec": 12.0, "content": "跨BV合并"}],
        },
    )
    assert r_cross.status_code == 400
    r_bad_ts = client.post(
        "/api/v1/admin/subtitles/resegment",
        json={
            "subtitle_ids": [ids[0]],
            "segments": [{"start_sec": 15.0, "end_sec": 10.0, "content": "倒置时间"}],
        },
    )
    assert r_bad_ts.status_code == 400

    # 3. 合并相邻两句 -> 跨行词组立刻可搜 + line_count 减少 + 一键回滚恢复两句
    r_merge = client.post(
        "/api/v1/admin/subtitles/resegment",
        json={
            "subtitle_ids": [ids[0], ids[1]],
            "segments": [
                {
                    "start_sec": 10.0,
                    "end_sec": 14.5,
                    "content": "今天晚上咱们一起去打麻将吧",
                    "speaker_label": "host",
                    "speaker_name": "沐霂",
                    "lock_speaker": True,
                }
            ],
            "note": "合并碎句",
        },
    )
    assert r_merge.status_code == 200
    mdata = r_merge.json()
    assert mdata["edit_type"] == "resegment"
    assert mdata["deleted_count"] == 2
    assert mdata["inserted_count"] == 1
    assert mdata["segments"][0]["content_locked"] == 1
    assert mdata["segments"][0]["speaker_locked"] == 1
    assert db.get_video("BV1RESEG00001", 1)["line_count"] == 3
    assert svc.search(SearchQuery(q="咱们一起去打麻将", fuzzy=False))["pagination"]["total"] == 1

    r_rev_merge = client.post(f"/api/v1/admin/edits/{mdata['edit_id']}/revert")
    assert r_rev_merge.status_code == 200
    assert r_rev_merge.json()["restored_count"] == 2
    assert db.get_video("BV1RESEG00001", 1)["line_count"] == 4
    assert svc.search(SearchQuery(q="咱们一起去打麻将", fuzzy=False))["pagination"]["total"] == 0

    # 4. 拆分一条混音长句为 external + host -> 分别按来源可搜 + 一键回滚恢复单句
    r_split = client.post(
        "/api/v1/admin/subtitles/resegment",
        json={
            "subtitle_ids": [ids[2]],
            "segments": [
                {
                    "start_sec": 20.0,
                    "end_sec": 23.0,
                    "content": "视频台词他直接跑了",
                    "speaker_label": "external",
                    "speaker_name": "",
                    "lock_speaker": True,
                },
                {
                    "start_sec": 23.0,
                    "end_sec": 26.0,
                    "content": "哈哈哈哈太好笑了",
                    "speaker_label": "host",
                    "speaker_name": "沐霂",
                    "lock_speaker": True,
                },
            ],
            "note": "拆分混音句",
        },
    )
    assert r_split.status_code == 200
    sdata = r_split.json()
    assert sdata["inserted_count"] == 2
    assert db.get_video("BV1RESEG00001", 1)["line_count"] == 5
    assert svc.search(SearchQuery(q="太好笑了", speaker_source="host", fuzzy=False))["pagination"]["total"] == 1
    assert svc.search(SearchQuery(q="直接跑了", speaker_source="external", fuzzy=False))["pagination"]["total"] == 1

    r_rev_split = client.post(f"/api/v1/admin/edits/{sdata['edit_id']}/revert")
    assert r_rev_split.status_code == 200
    assert r_rev_split.json()["restored_count"] == 1
    assert db.get_video("BV1RESEG00001", 1)["line_count"] == 4

    # 5. 删除幻觉废句 -> 检索消失 + 审计记录按 edit_type=delete 可查 + 一键回滚无损恢复
    r_del = client.post(
        "/api/v1/admin/subtitles/resegment",
        json={"subtitle_ids": [ids[3]], "segments": [], "note": "删除幻觉废句"},
    )
    assert r_del.status_code == 200
    ddata = r_del.json()
    assert ddata["edit_type"] == "delete"
    assert db.get_video("BV1RESEG00001", 1)["line_count"] == 3
    assert svc.search(SearchQuery(q="幻觉乱码废句测试", fuzzy=False))["pagination"]["total"] == 0
    assert client.get("/api/v1/admin/edits", params={"edit_type": "delete"}).json()["total"] == 1

    r_rev_del = client.post(f"/api/v1/admin/edits/{ddata['edit_id']}/revert")
    assert r_rev_del.status_code == 200
    assert r_rev_del.json()["restored_count"] == 1
    assert db.get_video("BV1RESEG00001", 1)["line_count"] == 4
    assert svc.search(SearchQuery(q="幻觉乱码废句测试", fuzzy=False))["pagination"]["total"] == 1


def test_ast_song_filter_intervals_edge_protection_vad_trim_and_db_clean(tmp_path: Path) -> None:
    import json
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.song_filter import (
        detect_music_song_intervals,
        filter_vad_chunks_by_song_intervals,
        is_hotword_leak_text,
        merge_song_intervals_into_extra_meta,
        should_filter_subtitle,
    )
    from sixiwanzi_corpus.sync_delta import apply_delta, build_manifest, export_delta

    # 1. 构造 2.5s 步长 AST 概率曲线：
    #    0~35s 带响 BGM 正常说话（mu=0.79, sp=0.72 -> 不得误判）
    #    35~85s 唱歌段（mu=0.90, sg=0.12, sp=0.02 -> 精准检测，且首尾各内缩 4.5s）
    #    85~120s 恢复说话（mu=0.45, sp=0.75 -> 不得误判）
    timeline = []
    t = 0.0
    while t <= 110.0:
        if 35.0 <= t <= 75.0:
            timeline.append({"t0": t, "t1": t + 10.0, "sp": 0.02, "sg": 0.12, "mu": 0.90})
        elif t < 35.0:
            timeline.append({"t0": t, "t1": t + 10.0, "sp": 0.72, "sg": 0.01, "mu": 0.79})
        else:
            timeline.append({"t0": t, "t1": t + 10.0, "sp": 0.75, "sg": 0.00, "mu": 0.45})
        t += 2.5

    intervals = detect_music_song_intervals(timeline)
    assert len(intervals) == 1
    iv = intervals[0]
    assert iv.kind == "song"
    # 35.0 + 4.5 = 39.5, 85.0 - 4.5 = 80.5
    assert iv.start_sec == 39.5
    assert iv.end_sec == 80.5

    # 2. 边缘保护与人工锁定保护校验
    # 下播拜拜（36.5~39.8s）仅 0.3s 擦边 -> 完整保留
    assert should_filter_subtitle(36.5, 39.8, intervals, speaker_label="external", speaker_sim=0.45) is False
    # 歌曲内部普通歌词（50.0~55.0s）-> 命中剔除
    assert should_filter_subtitle(50.0, 55.0, intervals, speaker_label="external", speaker_sim=0.35) is True
    # 歌曲内部但已人工锁定（content_locked=1）-> 严格跳过保护
    assert should_filter_subtitle(50.0, 55.0, intervals, speaker_label="external", speaker_sim=0.35, content_locked=1) is False
    # 边缘高置信主播句（78.0~81.5s，重叠 2.5/3.5 = 71% < 85%）-> 高置信 host 保护保留
    assert should_filter_subtitle(78.0, 81.5, intervals, speaker_label="host", speaker_sim=0.62) is False
    # 边缘普通 external 句（78.0~81.5s，重叠 71% >= 65%）-> 剔除
    assert should_filter_subtitle(78.0, 81.5, intervals, speaker_label="external", speaker_sim=0.30) is True

    # 3. 增量转录前 VAD chunk 过滤与边界裁剪校验
    sr = 16000
    chunks = [
        (10.0, 20.0, [0.0] * (10 * sr)),  # 纯说话 -> 原样保留
        (35.0, 45.0, [0.0] * (10 * sr)),  # 跨越起点 39.5 -> 裁剪保留 35.0~39.5
        (50.0, 70.0, [0.0] * (20 * sr)),  # 完全在歌曲内 -> 整块跳过
        (90.0, 100.0, [0.0] * (10 * sr)), # 歌后说话 -> 原样保留
    ]
    kept, skipped_sec = filter_vad_chunks_by_song_intervals(chunks, intervals, sr=sr)
    assert len(kept) == 3
    assert kept[1][0] == 35.0 and abs(kept[1][1] - 39.5) < 0.05
    assert skipped_sec >= 25

    # 4. 热词串联泄露检测
    assert is_hotword_leak_text("虚拟区 SC 电池 弹幕 虚环") is True
    assert is_hotword_leak_text("今天我们聊聊虚环测试和弹幕互动") is False

    # 5. 数据库单事务物理清理 + content_locked 强保护 + extra_meta.song_intervals 持久化 + FTS5 同步
    db_file = tmp_path / "song_clean.db"
    db = CorpusDB(db_file)
    db.init_db()
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1SONG000001",
            page=1,
            up_name="沐霂",
            pub_date="2026-12-08",
            subtitle_status="ok",
            extra_meta={"aid": 987654, "desc_snippet": "原简介保留"},
        ),
        [
            SubtitleRow(up_name="沐霂", bvid="BV1SONG000001", page=1, pub_date="2026-12-08", start_sec=10.0, end_sec=15.0, content="正常杂谈聊天内容"),
            SubtitleRow(up_name="沐霂", bvid="BV1SONG000001", page=1, pub_date="2026-12-08", start_sec=50.0, end_sec=55.0, content="外语舞曲歌词刷屏"),
            SubtitleRow(up_name="沐霂", bvid="BV1SONG000001", page=1, pub_date="2026-12-08", start_sec=60.0, end_sec=65.0, content="人工锁定歌词保留"),
        ],
    )
    with db.session() as conn:
        rows = conn.execute("SELECT id, start_sec FROM subtitles ORDER BY start_sec").fetchall()
        conn.execute("UPDATE subtitles SET content_locked = 1 WHERE id = ?", (int(rows[2]["id"]),))

    res = db.apply_part_song_filter(
        "BV1SONG000001",
        1,
        [int(rows[1]["id"]), int(rows[2]["id"])],
        status="done",
        song_intervals=intervals,
    )
    assert res["deleted"] == 1
    assert res["remaining"] == 2
    vid = db.get_video("BV1SONG000001", 1)
    assert vid["song_filter_status"] == "done"
    assert vid["line_count"] == 2
    meta = json.loads(vid["extra_meta"])
    assert meta["aid"] == 987654
    assert meta["desc_snippet"] == "原简介保留"
    assert len(meta["song_intervals"]) == 1
    assert meta["song_intervals"][0]["start_sec"] == 39.5
    assert meta["song_intervals"][0]["end_sec"] == 80.5
    assert meta["song_intervals"][0]["kind"] == "song"

    # 5b. 无歌曲场次也应显式写入 "song_intervals": []，且经 sync_delta 完整透传到云端
    merged_empty = json.loads(merge_song_intervals_into_extra_meta('{"aid":111}', []))
    assert merged_empty == {"aid": 111, "song_intervals": []}

    cloud_db = CorpusDB(tmp_path / "song_cloud.db")
    cloud_db.init_db()
    delta_file = tmp_path / "song_delta.json.gz"
    export_delta(db, build_manifest(cloud_db), delta_file)
    apply_delta(cloud_db, delta_file)
    cloud_meta = json.loads(cloud_db.get_video("BV1SONG000001", 1)["extra_meta"])
    assert cloud_meta["song_intervals"] == meta["song_intervals"]

    svc = SearchService(db)
    assert svc.search(SearchQuery(q="外语舞曲歌词刷屏", fuzzy=False))["pagination"]["total"] == 0
    assert svc.search(SearchQuery(q="人工锁定歌词保留", fuzzy=False))["pagination"]["total"] == 1


def test_manual_backfill_two_layer_dedup_staging_and_resolve(tmp_path: Path) -> None:
    """验证单视频主动补录两层查重 + 独立暂存库隔离 + 拦截后放弃/免重跑转录强行入库与公私隔离."""
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.manual_backfill import (
        backfill_manual_video,
        check_staged_duplicate_against_main,
        extract_title_dates,
        precheck_manual_video,
        resolve_staged_backfill,
    )

    # 1. 标题日期提取校验（多格式 + 跨年补档保护）
    assert extract_title_dates("【直播回放】2026年11月23日 沐霂歌回") == ["2026-11-23"]
    assert extract_title_dates("【民间录播】2026.11.23 完整补档") == ["2026-11-23"]
    assert extract_title_dates("20261123 录屏备份") == ["2026-11-23"]
    assert extract_title_dates("261123 沐霂杂谈") == ["2026-11-23"]
    assert extract_title_dates("【补档】12月31日 跨年晚会", fallback_date="2027-01-02") == ["2026-12-31"]

    db_file = tmp_path / "dedup_main.db"
    staging_file = tmp_path / "dedup_staging.db"
    cfg = load_config(db_path=db_file)
    main_db = CorpusDB(db_file)
    staging_db = CorpusDB(staging_file)
    main_db.init_db()
    staging_db.init_db()

    # 在主库写入一场两分 P 官方回放（2026-11-23，总时长 3600s + 1800s = 5400s，含 12 句高区分度字幕）
    distinct_lines = [
        "今天下午我们去吃了特别辣的重庆老火锅差点没辣晕过去",
        "刚才快递小哥给我送了一个超级巨大的毛绒熊猫抱枕过来",
        "这把双人成行的木头桥关卡我怎么跳都跳不过去太难了",
        "昨天排练新单曲的副歌舞蹈动作把我的膝盖都磨红了一块",
        "大家有没有看过那部讲深海潜水员探索沉船遗迹的纪录片",
        "我们下周三准备和姐妹们一起连麦打一场恐怖逃生联机游戏",
        "我刚刚把电脑桌面所有文件夹按照彩虹颜色重新整理了一遍",
        "这首爵士钢琴曲的转调部分我练了整整三个星期才顺下来",
        "前几天在宠物店看到一只耳朵折起来的灰色小猫特别粘人",
        "今晚直播结束后我要把之前囤的草莓味布丁全部消灭干净",
        "刚刚那个弹幕说的太空电梯科幻小说结局反转真的太精彩了",
        "接下来让我们一起听完这首压轴原创抒情曲再和大家说晚安",
    ]
    main_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFFDUP0001",
            page=1,
            cid=10001,
            up_uid=1878154667,
            up_name="沐霂",
            raw_up_name="沐霂是MUMU呀",
            title="【直播回放】双人成行与深夜杂谈 2026年11月23日20点场",
            pub_date="2026-11-23",
            pub_ts=1763900000,
            duration_sec=3600,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1OFFDUP0001",
                page=1,
                pub_date="2026-11-23",
                start_sec=100.0 + i * 180.0,
                end_sec=106.0 + i * 180.0,
                content=line,
                source="qwen3_asr",
                speaker_label="host",
                speaker_name="沐霂",
            )
            for i, line in enumerate(distinct_lines[:8])
        ],
    )
    main_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFFDUP0001",
            page=2,
            cid=10002,
            up_uid=1878154667,
            up_name="沐霂",
            raw_up_name="沐霂是MUMU呀",
            title="【直播回放】双人成行与深夜杂谈 2026年11月23日20点场",
            pub_date="2026-11-23",
            pub_ts=1763900000,
            duration_sec=1800,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1OFFDUP0001",
                page=2,
                pub_date="2026-11-23",
                start_sec=60.0 + i * 150.0,
                end_sec=66.0 + i * 150.0,
                content=line,
                source="qwen3_asr",
                speaker_label="host",
                speaker_name="沐霂",
            )
            for i, line in enumerate(distinct_lines[8:])
        ],
    )

    class FakeDedupBili:
        def get_video_info(self, bvid: str) -> VideoInfo:
            if bvid == "BV1COMMDUP001":
                # 民间录播次日上传同一场（单 P 合并 5250s vs 官方 2P 合计 5400s）
                return VideoInfo(
                    bvid=bvid,
                    aid=88801,
                    title="【民间录播】2026.11.23 沐霂双人成行与深夜杂谈 完整版",
                    desc="民间压制合集",
                    up_uid=99999901,
                    raw_up_name="热心录播侠",
                    pub_ts=1763986400,
                    pub_date="2026-11-24",
                    duration_sec=5250,
                    pages=[VideoPageInfo(page=1, cid=888011, part_title="合集", duration_sec=5250)],
                )
            # 完全不同日期的一场新录播
            return VideoInfo(
                bvid=bvid,
                aid=88802,
                title="【民间录播】2026.10.05 沐霂国庆户外游记闲聊",
                desc="全新场次",
                up_uid=99999902,
                raw_up_name="热心录播侠",
                pub_ts=1759665600,
                pub_date="2026-10-05",
                duration_sec=4200,
                pages=[VideoPageInfo(page=1, cid=888021, part_title="全场", duration_sec=4200)],
            )

    fake_bili = FakeDedupBili()

    # 2. 第一层零 GPU 预检：命中同日期 + 相近总时长官方回放（单 P vs 2P 聚合）
    pre_dup = precheck_manual_video(
        main_db, cfg, "BV1COMMDUP001", up_name="沐霂", client=fake_bili  # type: ignore[arg-type]
    )
    assert pre_dup["has_suspected_duplicate"] is True
    assert pre_dup["needs_confirmation"] is True
    assert pre_dup["suspected_duplicates"][0]["bvid"] == "BV1OFFDUP0001"
    assert pre_dup["suspected_duplicates"][0]["severity"] == "high"
    assert pre_dup["suspected_duplicates"][0]["page_count"] == 2

    # 非重复新日期场次预检应直接放行
    pre_clean = precheck_manual_video(
        main_db, cfg, "BV1COMMNEW002", up_name="沐霂", client=fake_bili  # type: ignore[arg-type]
    )
    assert pre_clean["has_suspected_duplicate"] is False
    assert pre_clean["needs_confirmation"] is False

    # 3. 第二层隔离暂存 + FTS5 文本重合拦截（模拟裁掉 900s 片头后的偏移时间轴）
    sv_calls = {"count": 0}
    qwen_calls = {"count": 0}
    stages_seen: List[str] = []

    def fake_qwen_dup(target_db: CorpusDB, bvid: str, pages: Any, force: bool) -> Dict[str, Any]:
        qwen_calls["count"] += 1
        rec = target_db.get_video(bvid, 1)
        assert rec is not None
        # 写入 10 句：其中 8 句与主库 BV1OFFDUP0001 P1 内容重合（但时间戳整体平移 -50s 且有轻微首尾断句变化）
        staged_rows = [
            SubtitleRow(
                up_name="沐霂",
                bvid=bvid,
                page=1,
                pub_date=rec["pub_date"],
                start_sec=50.0 + i * 180.0,
                end_sec=56.0 + i * 180.0,
                content=f"嗯{line}呀",
                source="qwen3_asr",
            )
            for i, line in enumerate(distinct_lines[:8])
        ] + [
            SubtitleRow(
                up_name="沐霂",
                bvid=bvid,
                page=1,
                pub_date=rec["pub_date"],
                start_sec=1600.0,
                end_sec=1605.0,
                content="谢谢老板送来的大航海舰长欢迎来到直播间晚上好",
                source="qwen3_asr",
            ),
            SubtitleRow(
                up_name="沐霂",
                bvid=bvid,
                page=1,
                pub_date=rec["pub_date"],
                start_sec=1700.0,
                end_sec=1705.0,
                content="这是一句全新独有开场白只有民间压制版才附带的片尾花絮",
                source="qwen3_asr",
            ),
        ]
        target_db.save_video_and_subtitles(
            VideoRecord(
                bvid=bvid,
                page=1,
                cid=888011,
                up_uid=99999901,
                up_name=rec["up_name"],
                raw_up_name=rec["raw_up_name"],
                title=rec["title"],
                part_title=rec["part_title"],
                pub_date=rec["pub_date"],
                pub_ts=int(rec["pub_ts"]),
                duration_sec=5250,
                subtitle_lan="asr-qwen3-1.7b",
                subtitle_status="ok",
                voiceprint_status="none",
                extra_meta=rec["extra_meta"],
            ),
            staged_rows,
            replace_existing=True,
        )
        return {"ran": True, "returncode": 0}

    def fake_sv_counter(target_db: CorpusDB, bvid: str, pages: Any, force: bool) -> Dict[str, Any]:
        sv_calls["count"] += 1
        win = SearchService(target_db).get_subtitle_window(bvid, 1)
        pairs = [(it["id"], "host", 0.77, "沐霂") for it in win["items"]]
        target_db.update_part_voiceprint_scores(bvid, 1, pairs, status="done")
        return {"ran": True, "parts_scored": 1, "parts_failed": 0}

    res_blocked = backfill_manual_video(
        main_db,
        cfg,
        "BV1COMMDUP001",
        up_name="沐霂",
        staging_db=staging_db,
        client=fake_bili,  # type: ignore[arg-type]
        qwen_runner=fake_qwen_dup,
        voiceprint_runner=fake_sv_counter,
        stage_cb=lambda st, pct, lbl: stages_seen.append(st),
    )
    assert res_blocked["status"] == "duplicate_blocked"
    assert "blocked_duplicate" in stages_seen
    assert sv_calls["count"] == 0  # 拦截发生在声纹打分之前，省去声纹耗时
    assert main_db.get_video("BV1COMMDUP001", 1) is None  # 主库零写入、零污染
    assert staging_db.get_video("BV1COMMDUP001", 1) is not None  # 暂存库保留转录结果供裁决
    rep = res_blocked["duplicate_report"]
    assert rep["is_duplicate"] is True
    assert rep["best_match"]["bvid"] == "BV1OFFDUP0001"
    assert rep["matched_samples"] >= 8
    assert len(rep["sample_pairs"]) >= 3

    # 4. 人工裁决一：放弃并清理暂存 -> 主库仍无该 BV，暂存库已清空
    res_discard = resolve_staged_backfill(
        main_db, cfg, "BV1COMMDUP001", action="discard", staging_db=staging_db
    )
    assert res_discard["status"] == "discarded"
    assert res_discard["removed_videos"] == 1
    assert staging_db.get_video("BV1COMMDUP001", 1) is None
    assert main_db.get_video("BV1COMMDUP001", 1) is None

    # 5. 人工裁决二：再次拦截后选择「仍强制入库」-> 免重跑 Qwen3，直接声纹+纠错+原子合入主库并清空暂存
    res_blocked2 = backfill_manual_video(
        main_db,
        cfg,
        "BV1COMMDUP001",
        up_name="沐霂",
        staging_db=staging_db,
        client=fake_bili,  # type: ignore[arg-type]
        qwen_runner=fake_qwen_dup,
        voiceprint_runner=fake_sv_counter,
    )
    assert res_blocked2["status"] == "duplicate_blocked"
    qwen_before_commit = qwen_calls["count"]

    res_commit = resolve_staged_backfill(
        main_db,
        cfg,
        "BV1COMMDUP001",
        action="commit",
        staging_db=staging_db,
        voiceprint_runner=fake_sv_counter,
    )
    assert res_commit["status"] == "ok"
    assert res_commit["forced_override"] is True
    assert qwen_calls["count"] == qwen_before_commit  # 免重跑 Qwen3
    assert sv_calls["count"] == 1
    assert staging_db.get_video("BV1COMMDUP001", 1) is None  # 暂存已清理
    committed_main = main_db.get_video("BV1COMMDUP001", 1)
    assert committed_main is not None
    assert committed_main["subtitle_status"] == "ok"
    assert committed_main["voiceprint_status"] == "done"

    # 6. 非重复内容 FTS5 查重不得误报
    staging_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1COMMNEW002",
            page=1,
            up_name="沐霂",
            pub_date="2026-10-05",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1COMMNEW002",
                page=1,
                pub_date="2026-10-05",
                start_sec=10.0 + i * 20.0,
                end_sec=15.0 + i * 20.0,
                content=txt,
                source="qwen3_asr",
            )
            for i, txt in enumerate(
                [
                    "国庆假期第一天我早起去公园散步看到了满湖荷花盛开",
                    "中午在西湖边的小馆子点了一盘清炒虾仁和西湖醋鱼",
                    "下午坐游船逛了三潭印月微风吹过来感觉特别舒服惬意",
                    "晚上去逛夜市买了两串糖葫芦还有一盏手工兔子灯笼",
                    "回酒店之后我拍了好多夜景照片准备明天整理发给大家看",
                    "这次户外旅行 vlog 剪辑完成后一定会第一时间分享给各位",
                ]
            )
        ],
    )
    clean_rep = check_staged_duplicate_against_main(main_db, staging_db, "BV1COMMNEW002", "沐霂")
    assert clean_rep["is_duplicate"] is False

    # 7. 新私有路由公私隔离校验（precheck / resolve 在公网模式必须严格 404）
    pub_client = TestClient(create_app(db_path=db_file, enable_admin=False))
    assert pub_client.post(
        "/api/v1/admin/videos/backfill/precheck", json={"video": "BV1COMMDUP001", "up_name": "沐霂"}
    ).status_code == 404
    assert pub_client.post(
        "/api/v1/admin/videos/backfill/resolve", json={"action": "discard"}
    ).status_code == 404

    loc_client = TestClient(create_app(db_path=db_file, enable_admin=True))
    st_resp = loc_client.get("/api/v1/admin/videos/backfill/status")
    assert st_resp.status_code == 200
    st_json = st_resp.json()
    assert st_json["stage"] == "idle"
    assert st_json["progress"] == 0
    assert "duplicate_report" in st_json
    assert loc_client.post(
        "/api/v1/admin/videos/backfill/precheck", json={"video": "bad-input", "up_name": "沐霂"}
    ).status_code == 400
    assert loc_client.post(
        "/api/v1/admin/videos/backfill/resolve", json={"action": "discard"}
    ).status_code == 400


def test_voiceprint_group_tagging_strict_parallel_search_and_admin_lock(tmp_path: Path) -> None:
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.voiceprint import classify_part_stream_scene, recompute_group_scene_tags

    # 1. 单元测试分类器：真双播 / 单播低分混淆 / 单播看队友短切片 / 非频道主主导双播
    # (a) 真双播：沐霂 + 恬豆跨 6 个 5 分钟桶交替对话
    duo_rows = []
    for bkt in range(6):
        base = bkt * 300.0 + 10.0
        for j in range(6):
            duo_rows.append((base + j * 12.0, "host", "沐霂", 0.72))
            duo_rows.append((base + j * 12.0 + 6.0, "host", "恬豆", 0.71))
    res_duo = classify_part_stream_scene(duo_rows, up_name="沐霂", title="【直播回放】随便聊聊", duration_sec=3600)
    assert res_duo["scene_type"] == "group"
    assert res_duo["rule"] == "vp_strong"
    assert set(res_duo["participants"]) >= {"沐霂", "恬豆"}

    # (b) 单播 + 跨成员低分混淆（<0.65 不计入高置信）
    solo_noisy_rows = [(i * 15.0, "host", "沐霂", 0.72) for i in range(80)]
    solo_noisy_rows += [(i * 15.0 + 5.0, "host", "恬豆", 0.58) for i in range(40)]
    res_solo_noisy = classify_part_stream_scene(solo_noisy_rows, up_name="沐霂", title="【直播回放】日常杂谈", duration_sec=3600)
    assert res_solo_noisy["scene_type"] == "solo"

    # (c) 单播看队友短切片：虽然队友有 30 句 >=0.70 真原声，但全集中在同一个 5 分钟桶内
    watch_clip_rows = [(i * 20.0, "host", "梨安", 0.72) for i in range(120)]
    watch_clip_rows += [(600.0 + i * 4.0, "host", "沐霂", 0.74) for i in range(30)]
    res_watch = classify_part_stream_scene(watch_clip_rows, up_name="梨安", title="【直播回放】边吃边看", duration_sec=3600)
    assert res_watch["scene_type"] == "solo"

    # (d) 非频道主主导双播（梨安账号，恬豆麦更响）
    non_owner_rows = []
    for bkt in range(6):
        base = bkt * 300.0 + 10.0
        for j in range(10):
            non_owner_rows.append((base + j * 10.0, "host", "恬豆", 0.73))
        for j in range(3):
            non_owner_rows.append((base + j * 25.0 + 5.0, "host", "梨安", 0.68))
    res_non_owner = classify_part_stream_scene(non_owner_rows, up_name="梨安", title="【直播回放】生灵重塑", duration_sec=3600)
    assert res_non_owner["scene_type"] == "group"

    # 2. 端到端数据库批量打标 + scene_locked 保护 + 严格并列搜索 + admin 手动覆写与公网隔离
    db_file = tmp_path / "group_scene.db"
    db = CorpusDB(db_file)
    db.init_db()

    # 视频 1：沐霂单播
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1SOLOMM001",
            page=1,
            up_name="沐霂",
            title="【直播回放】沐霂单播杂谈",
            pub_date="2026-12-01",
            duration_sec=3600,
            subtitle_status="ok",
            voiceprint_status="done",
            scene_type="unknown",
        ),
        [
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1SOLOMM001",
                page=1,
                pub_date="2026-12-01",
                start_sec=i * 20.0,
                end_sec=i * 20.0 + 3.0,
                content=f"团播标签测试句子沐霂单播{i}",
                speaker_label="host",
                speaker_name="沐霂",
                speaker_sim=0.73,
            )
            for i in range(40)
        ],
    )
    # 视频 2：沐霂账号上传的团播（原错标为 solo，应被覆盖为 group）
    group_subs = []
    for idx, (t, lbl, sp, sim) in enumerate(duo_rows):
        group_subs.append(
            SubtitleRow(
                up_name="沐霂",
                bvid="BV1GRPMM0001",
                page=1,
                pub_date="2026-12-02",
                start_sec=t,
                end_sec=t + 3.0,
                content=f"团播标签测试句子多人联动{idx}",
                speaker_label=lbl,
                speaker_name=sp,
                speaker_sim=sim,
            )
        )
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1GRPMM0001",
            page=1,
            up_name="沐霂",
            title="【直播回放】四禧丸子一起玩",
            pub_date="2026-12-02",
            duration_sec=3600,
            subtitle_status="ok",
            voiceprint_status="done",
            scene_type="solo",
        ),
        group_subs,
    )
    # 视频 3：梨安单播
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1SOLOLA001",
            page=1,
            up_name="梨安",
            title="【直播回放】梨安单播",
            pub_date="2026-12-03",
            duration_sec=3600,
            subtitle_status="ok",
            voiceprint_status="done",
            scene_type="unknown",
        ),
        [
            SubtitleRow(
                up_name="梨安",
                bvid="BV1SOLOLA001",
                page=1,
                pub_date="2026-12-03",
                start_sec=i * 20.0,
                end_sec=i * 20.0 + 3.0,
                content=f"团播标签测试句子梨安单播{i}",
                speaker_label="host",
                speaker_name="梨安",
                speaker_sim=0.74,
            )
            for i in range(30)
        ],
    )

    rep = recompute_group_scene_tags(db, dry_run=False)
    assert rep["group_parts"] == 1
    assert rep["solo_parts"] == 2
    assert db.get_video("BV1GRPMM0001", 1)["scene_type"] == "group"
    assert db.get_video("BV1SOLOMM001", 1)["scene_type"] == "solo"
    assert db.get_video("BV1SOLOLA001", 1)["scene_type"] == "solo"

    pub_client = TestClient(create_app(db_path=db_file, enable_admin=False))
    loc_client = TestClient(create_app(db_path=db_file, enable_admin=True))

    # 统计接口应返回 group_parts / group_lines 与按成员 solo_parts
    st = pub_client.get("/api/v1/stats").json()
    assert st["group_parts"] == 1
    assert st["group_lines"] == len(group_subs)
    mm_stat = next(x for x in st["by_up"] if x["up_name"] == "沐霂")
    assert mm_stat["solo_parts"] == 1
    assert mm_stat["solo_lines"] == 40

    # 严格并列搜索语义校验
    # (1) 仅选团播：只命中 BV1GRPMM0001
    r_grp = pub_client.get("/api/v1/search", params={"q": "团播标签测试句子", "scene_type": "group"}).json()
    assert r_grp["pagination"]["total"] == len(group_subs)
    assert all(it["scene_type"] == "group" for it in r_grp["items"])

    # (2) 仅选沐霂（单播）：只命中 BV1SOLOMM001，不含沐霂账号的团播
    r_mm_solo = pub_client.get(
        "/api/v1/search", params={"q": "团播标签测试句子", "up_name": "沐霂", "scene_type": "solo"}
    ).json()
    assert r_mm_solo["pagination"]["total"] == 40
    assert {it["bvid"] for it in r_mm_solo["items"]} == {"BV1SOLOMM001"}

    # (3) 严格并列多选：梨安 + 团播 = 梨安单播 (30) ∪ 全部团播 (72)
    r_union = pub_client.get(
        "/api/v1/search", params={"q": "团播标签测试句子", "up_name": "梨安,团播"}
    ).json()
    assert r_union["pagination"]["total"] == 30 + len(group_subs)

    # (4) 兼容旧调用：仅传 up_name=沐霂 不传 scene_type -> 返回沐霂账号全部分 P
    r_legacy = pub_client.get("/api/v1/search", params={"q": "团播标签测试句子", "up_name": "沐霂"}).json()
    assert r_legacy["pagination"]["total"] == 40 + len(group_subs)

    # 3. 人工覆写单播/团播标签并锁定，公网必须 404，重算不得覆盖锁定项
    assert pub_client.patch(
        "/api/v1/admin/videos/BV1SOLOLA001/scene", json={"page": 1, "scene_type": "group", "locked": True}
    ).status_code == 404
    r_patch = loc_client.patch(
        "/api/v1/admin/videos/BV1SOLOLA001/scene",
        json={"page": 1, "scene_type": "group", "locked": True, "note": "外部嘉宾连麦"},
    )
    assert r_patch.status_code == 200
    assert db.get_video("BV1SOLOLA001", 1)["scene_type"] == "group"
    assert db.get_video("BV1SOLOLA001", 1)["scene_locked"] == 1

    rep2 = recompute_group_scene_tags(db, dry_run=False)
    assert rep2["skipped_locked"] == 1
    assert db.get_video("BV1SOLOLA001", 1)["scene_type"] == "group"


def test_manual_backfill_per_part_cross_midnight_dedup(tmp_path: Path) -> None:
    """验证跨午夜多 P 投稿（前 P 全新、后 P 与次日官方重叠）的分 P 级两层查重与仅入库无重复分 P 裁决."""
    from sixiwanzi_corpus.bilibili_client import VideoInfo, VideoPageInfo
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.manual_backfill import (
        backfill_manual_video,
        precheck_manual_video,
        resolve_staged_backfill,
    )
    from sixiwanzi_corpus.search import SearchService

    db_file = tmp_path / "main_perpart.db"
    staging_file = tmp_path / "staging_perpart.db"
    cfg = load_config(db_path=str(db_file))
    main_db = CorpusDB(db_file)
    staging_db = CorpusDB(staging_file)
    main_db.init_db()
    staging_db.init_db()

    # 1. 主库已存在 2025-09-20 次日官方回放《学剪辑：蝙蝠的监守自盗二创》(P1, 8517s)
    p3_shared = [
        f"这段蝙蝠侠二创剪辑教学第{i}步要先对齐音频波形再加转场特写镜头" for i in range(1, 13)
    ]
    p4_shared = [
        f"今天晚上陶喆老师鸟巢演唱会第{i}首安可曲唱完大家周末快乐晚安啦" for i in range(1, 11)
    ]
    official_rows = [
        SubtitleRow(
            up_name="又一",
            bvid="BV1OFFYY0920",
            page=1,
            pub_date="2025-09-20",
            start_sec=104.0 + i * 300.0,
            end_sec=110.0 + i * 300.0,
            content=txt,
            source="qwen3_asr",
        )
        for i, txt in enumerate(p3_shared)
    ] + [
        SubtitleRow(
            up_name="又一",
            bvid="BV1OFFYY0920",
            page=1,
            pub_date="2025-09-20",
            start_sec=7320.0 + i * 100.0,
            end_sec=7326.0 + i * 100.0,
            content=txt,
            source="qwen3_asr",
        )
        for i, txt in enumerate(p4_shared)
    ]
    main_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFFYY0920",
            page=1,
            cid=32497208916,
            up_uid=1878154667,
            up_name="又一",
            raw_up_name="又一充电中",
            title="【直播回放】学剪辑：蝙蝠的监守自盗二创 2025年09月20日00点场",
            part_title="【直播回放】学剪辑：蝙蝠的监守自盗二创 2025年09月20日00点场",
            pub_date="2025-09-20",
            pub_ts=1758300000,
            duration_sec=8517,
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        official_rows,
    )

    # 2. 模拟民间跨午夜 4P 投稿：P1/P2 为 09-19《忙，忙点好啊》（全新），P3/P4 为 09-20《学剪辑》（与官方重叠）
    class FakeCrossMidnightBili:
        def get_video_info(self, bvid: str) -> VideoInfo:
            return VideoInfo(
                bvid=bvid,
                aid=99001,
                title="【又一充电中】忙，忙点好啊-直播录播弹幕版-2025.09.19",
                desc="跨午夜打包投稿",
                up_uid=1497560529,
                raw_up_name="丸子弹幕版录播机",
                pub_ts=1758280000,
                pub_date="2025-09-19",
                duration_sec=21622,
                pages=[
                    VideoPageInfo(page=1, cid=101, part_title="录制-23771092-20250919-210126-091-忙，忙点好啊-弹幕版", duration_sec=7204),
                    VideoPageInfo(page=2, cid=102, part_title="录制-23771092-20250919-230129-754-忙，忙点好啊-弹幕版", duration_sec=5918),
                    VideoPageInfo(page=3, cid=103, part_title="录制-23771092-20250920-004050-934-学剪辑：蝙蝠的监守自盗二创-弹幕版", duration_sec=7204),
                    VideoPageInfo(page=4, cid=104, part_title="录制-23771092-20250920-024055-139-学剪辑：蝙蝠的监守自盗二创-弹幕版", duration_sec=1296),
                ],
            )

    fake_bili = FakeCrossMidnightBili()

    # 第一层预检应通过分 P 标题与聚合时长识别出 P3/P4 与 BV1OFFYY0920 高度疑似重复
    pre = precheck_manual_video(
        main_db, cfg, "BV1COMMYY0919", up_name="又一", client=fake_bili  # type: ignore[arg-type]
    )
    assert pre["has_suspected_duplicate"] is True
    assert pre["needs_confirmation"] is True
    assert "2025-09-20" in pre["part_dates"]
    part_dups = pre["suspected_part_duplicates"]
    assert len(part_dups) == 1
    assert part_dups[0]["bvid"] == "BV1OFFYY0920"
    assert part_dups[0]["pages"] == [3, 4]
    assert part_dups[0]["severity"] == "high"
    assert pre["suspected_duplicates"][0]["matched_pages"] == [3, 4]

    # 第二层隔离暂存 + 分 P 级 FTS5 查重：即使 P1/P2 各有 80 条全新字幕，也不得摊薄漏检 P3/P4
    def fake_qwen_4p(target_db: CorpusDB, bvid: str, pages: Any, force: bool) -> Dict[str, Any]:
        for pg in (1, 2):
            rec = target_db.get_video(bvid, pg)
            assert rec is not None
            uniq_rows = [
                SubtitleRow(
                    up_name="又一",
                    bvid=bvid,
                    page=pg,
                    pub_date=rec["pub_date"],
                    start_sec=10.0 + i * 25.0,
                    end_sec=16.0 + i * 25.0,
                    content=f"九月十九日第{pg}节杂谈第{i}条独有闲聊吐槽今天排练特别忙碌",
                    source="qwen3_asr",
                )
                for i in range(1, 81)
            ]
            target_db.save_video_and_subtitles(
                VideoRecord(
                    bvid=bvid,
                    page=pg,
                    cid=100 + pg,
                    up_uid=1497560529,
                    up_name="又一",
                    raw_up_name="丸子弹幕版录播机",
                    title=rec["title"],
                    part_title=rec["part_title"],
                    pub_date=rec["pub_date"],
                    pub_ts=int(rec["pub_ts"]),
                    duration_sec=int(rec["duration_sec"]),
                    subtitle_lan="asr-qwen3-1.7b",
                    subtitle_status="ok",
                    voiceprint_status="none",
                    extra_meta=rec["extra_meta"],
                ),
                uniq_rows,
                replace_existing=True,
            )

        # P3 与官方 P1 前段重合（offset=+4s），P4 与官方 P1 后段重合（offset=+7220s）
        for pg, lines_src, offset_shift in ((3, p3_shared, 4.0), (4, p4_shared, 7220.0)):
            rec = target_db.get_video(bvid, pg)
            assert rec is not None
            base_t = 104.0 if pg == 3 else 7320.0
            step = 300.0 if pg == 3 else 100.0
            ov_rows = [
                SubtitleRow(
                    up_name="又一",
                    bvid=bvid,
                    page=pg,
                    pub_date=rec["pub_date"],
                    start_sec=(base_t + i * step) - offset_shift,
                    end_sec=(base_t + i * step) - offset_shift + 6.0,
                    content=txt,
                    source="qwen3_asr",
                )
                for i, txt in enumerate(lines_src)
            ]
            target_db.save_video_and_subtitles(
                VideoRecord(
                    bvid=bvid,
                    page=pg,
                    cid=100 + pg,
                    up_uid=1497560529,
                    up_name="又一",
                    raw_up_name="丸子弹幕版录播机",
                    title=rec["title"],
                    part_title=rec["part_title"],
                    pub_date=rec["pub_date"],
                    pub_ts=int(rec["pub_ts"]),
                    duration_sec=int(rec["duration_sec"]),
                    subtitle_lan="asr-qwen3-1.7b",
                    subtitle_status="ok",
                    voiceprint_status="none",
                    extra_meta=rec["extra_meta"],
                ),
                ov_rows,
                replace_existing=True,
            )
        return {"ran": True, "returncode": 0}

    def fake_sv_pages(target_db: CorpusDB, bvid: str, pages: Any, force: bool) -> Dict[str, Any]:
        target_ps = list(pages) if pages else [1, 2, 3, 4]
        for pg in target_ps:
            win = SearchService(target_db).get_subtitle_window(bvid, int(pg))
            pairs = [(it["id"], "host", 0.81, "又一") for it in win["items"]]
            target_db.update_part_voiceprint_scores(bvid, int(pg), pairs, status="done")
        return {"ran": True, "parts_scored": len(target_ps), "parts_failed": 0}

    res_blk = backfill_manual_video(
        main_db,
        cfg,
        "BV1COMMYY0919",
        up_name="又一",
        staging_db=staging_db,
        client=fake_bili,  # type: ignore[arg-type]
        qwen_runner=fake_qwen_4p,
        voiceprint_runner=fake_sv_pages,
    )
    assert res_blk["status"] == "duplicate_blocked"
    rep = res_blk["duplicate_report"]
    assert rep["is_duplicate"] is True
    assert rep["is_partial_duplicate"] is True
    assert rep["duplicate_pages"] == [3, 4]
    assert rep["clean_pages"] == [1, 2]
    assert rep["best_match"]["bvid"] == "BV1OFFYY0920"
    assert rep["best_match"]["matched_staged_pages"] == [3, 4]

    # 3. 人工裁决：仅入库无重复分 P ([1, 2]) 并自动清理暂存库中其余重复分 P ([3, 4])
    res_partial = resolve_staged_backfill(
        main_db,
        cfg,
        "BV1COMMYY0919",
        action="commit",
        pages_filter=rep["clean_pages"],
        discard_other_pages=True,
        staging_db=staging_db,
        voiceprint_runner=fake_sv_pages,
    )
    assert res_partial["status"] == "ok"
    assert main_db.get_video("BV1COMMYY0919", 1) is not None
    assert main_db.get_video("BV1COMMYY0919", 2) is not None
    assert main_db.get_video("BV1COMMYY0919", 3) is None
    assert main_db.get_video("BV1COMMYY0919", 4) is None
    # 暂存库应彻底清空（含未入库的 P3/P4）
    for pg in (1, 2, 3, 4):
        assert staging_db.get_video("BV1COMMYY0919", pg) is None


def test_live_sessions_mapping_merge_split_lock_and_delta_sync(tmp_path: Path) -> None:
    """验证全局直播场次映射：跨 BV 合并（含官方+民间排序）、单 BV 拆多场、人工锁保护、增量归类与云端差量热同步."""
    from sixiwanzi_corpus.db import VideoRecord
    from sixiwanzi_corpus.sessions import (
        assign_part_to_session,
        assign_sessions_for_parts,
        get_session_manifest,
        rebuild_live_sessions,
    )
    from sixiwanzi_corpus.sync_delta import apply_delta, build_manifest, export_delta

    local_db = CorpusDB(tmp_path / "local_sess.db")
    cloud_db = CorpusDB(tmp_path / "cloud_sess.db")
    local_db.init_db()
    cloud_db.init_db()

    # 1. 构造：官方 P1 + 民间 P2/P3 同标题互补、同日不同标题（不得误合）、以及单 BV 内含 2 场（相隔 >4h 自动拆场）
    local_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFFGTA001",
            page=1,
            cid=1001,
            up_name="恬豆",
            pub_date="2026-11-29",
            pub_ts=1795959555,
            duration_sec=5226,
            title="【直播回放】五星号市民【gta6】 2026年11月29日20点场",
            part_title="【直播回放】五星号市民【gta6】 2026年11月29日20点场",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            scene_type="solo",
            voiceprint_status="done",
            song_filter_status="done",
            extra_meta={"community_upload": False},
        ),
        [],
    )
    for pg in (2, 3):
        local_db.save_video_and_subtitles(
            VideoRecord(
                bvid="BV1COMMGTA02",
                page=pg,
                cid=2000 + pg,
                up_name="恬豆",
                pub_date="2026-11-29",
                pub_ts=1795924800,
                duration_sec=5400,
                title="【恬豆发芽了】【无弹幕】五星号市民「gta6」—26.11.29直播回放",
                part_title=f"P{pg}",
                subtitle_lan="asr-qwen3-1.7b",
                subtitle_status="ok",
                scene_type="solo",
                voiceprint_status="done",
                song_filter_status="done",
                extra_meta={"community_upload": True},
            ),
            [],
        )
    # 同日不同标题（白天逛展），绝不能与晚上 gta6 误合
    local_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1OFFDAY003",
            page=1,
            cid=3001,
            up_name="恬豆",
            pub_date="2026-11-29",
            pub_ts=1795932000,
            duration_sec=3600,
            title="【直播回放】逛逛漫展！ 2026年11月29日14点场",
            part_title="【直播回放】逛逛漫展！ 2026年11月29日14点场",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            scene_type="group",
            voiceprint_status="done",
            song_filter_status="done",
            extra_meta={"community_upload": False},
        ),
        [],
    )
    # 单 BV 含两场（P1 下午 14:00，P2 晚上 21:00，间隔 >4h -> 应自动拆为 2 场）
    local_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1MULTISESS",
            page=1,
            cid=4001,
            up_name="又一",
            pub_date="2026-08-01",
            pub_ts=1785560000,
            duration_sec=3600,
            title="【又一充电中】8月1日双场合集",
            part_title="录制-23771092-20260801-140000-000-下午歌回-弹幕版",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            scene_type="solo",
            voiceprint_status="done",
            song_filter_status="done",
            extra_meta={"community_upload": True},
        ),
        [],
    )
    local_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1MULTISESS",
            page=2,
            cid=4002,
            up_name="又一",
            pub_date="2026-08-01",
            pub_ts=1785560000,
            duration_sec=3600,
            title="【又一充电中】8月1日双场合集",
            part_title="录制-23771092-20260801-210000-000-晚间杂谈-弹幕版",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            scene_type="solo",
            voiceprint_status="done",
            song_filter_status="done",
            extra_meta={"community_upload": True},
        ),
        [],
    )

    rep = rebuild_live_sessions(local_db, dry_run=False)
    assert rep["sessions_built"] == 4
    assert rep["cross_bv_merged_sessions"] == 1
    assert rep["official_community_merges"] == 1
    assert rep["intra_bv_splits"] == 1

    # 验证 v_session_manifest 扁平视图：gta6 官方 P1 排第 1，民间 P2/P3 排第 2/3
    merged_rows = get_session_manifest(local_db, merged_only=True)
    assert len(merged_rows) == 3
    assert [(r["segment_order"], r["bvid"], r["page"], r["source_type"]) for r in merged_rows] == [
        (1, "BV1OFFGTA001", 1, "official"),
        (2, "BV1COMMGTA02", 2, "community"),
        (3, "BV1COMMGTA02", 3, "community"),
    ]
    gta_sid = merged_rows[0]["session_id"]

    # 2. 人工拆分/改名并锁定，再次 rebuild_live_sessions 不得覆盖人工锁定项
    assign_part_to_session(
        local_db,
        bvid="BV1OFFDAY003",
        pages=[1],
        session_id="td_custom_bw",
        session_title="漫展特别直播",
        lock=True,
    )
    rep2 = rebuild_live_sessions(local_db, dry_run=False)
    assert rep2["locked_parts_preserved"] == 1
    locked_rows = get_session_manifest(local_db, session_id="td_custom_bw")
    assert len(locked_rows) == 1
    assert locked_rows[0]["session_title"] == "漫展特别直播"

    # 3. 增量合入新分 P（同 BV 追加 P4），自动挂接到已有 gta_sid
    local_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1COMMGTA02",
            page=4,
            cid=2004,
            up_name="恬豆",
            pub_date="2026-11-29",
            pub_ts=1795924800,
            duration_sec=2100,
            title="【恬豆发芽了】【无弹幕】五星号市民「gta6」—26.11.29直播回放",
            part_title="P4",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            scene_type="solo",
            voiceprint_status="done",
            song_filter_status="done",
            extra_meta={"community_upload": True},
        ),
        [],
    )
    inc = assign_sessions_for_parts(local_db, [("BV1COMMGTA02", 4)])
    assert inc["assigned_parts"] == 1
    assert inc["attached_sessions"] == 1
    gta_after = get_session_manifest(local_db, session_id=gta_sid)
    assert [r["page"] for r in gta_after] == [1, 2, 3, 4]

    # 4. 差量热同步到云端（包括纯场次改动时的同步收敛）
    delta_file = tmp_path / "sess_delta.json.gz"
    exp = export_delta(local_db, build_manifest(cloud_db), delta_file)
    assert exp["sessions_changed"] is True
    assert exp["sessions_exported"] == 4
    app = apply_delta(cloud_db, delta_file)
    assert app["sessions_applied"] == 4
    assert app["session_segments_applied"] == 7
    cloud_manifest = get_session_manifest(cloud_db, session_id=gta_sid)
    assert len(cloud_manifest) == 4

    # 再次导出应完全收敛（parts_changed=0 且 sessions_changed=False）
    exp2 = export_delta(local_db, build_manifest(cloud_db), delta_file)
    assert exp2["parts_changed"] == 0
    assert exp2["sessions_changed"] is False

    # 仅改人工场次标题不改 videos 表时，export_delta 仍应感知 sessions_changed=True 并热同步
    assign_part_to_session(
        local_db,
        bvid="BV1OFFDAY003",
        pages=[1],
        session_id="td_custom_bw",
        session_title="漫展特别直播（修订）",
        lock=True,
    )
    exp3 = export_delta(local_db, build_manifest(cloud_db), delta_file)
    assert exp3["parts_changed"] == 0
    assert exp3["sessions_changed"] is True
    apply_delta(cloud_db, delta_file)
    assert get_session_manifest(cloud_db, session_id="td_custom_bw")[0]["session_title"] == "漫展特别直播（修订）"

    # 5. 回归测试：同小时官方 BV 延迟投稿按 cid 升序、可见 no_subtitle 纳入视图、开头 [弹幕版] 与居中日期标题清洗
    from sixiwanzi_corpus.sessions import clean_session_title

    assert clean_session_title("[弹幕版]冰火歌会2023夏日冰火夜-四禧丸子出场") == "冰火歌会2023夏日冰火夜-四禧丸子出场"
    assert clean_session_title("【四禧丸子】团播 2022.12.31 跨年咯！【直播录像】") == "团播 跨年咯！"
    assert clean_session_title("【四禧丸子】 恬豆 杜松子 2022.11.23 豆老板的茶话会【直播录像】") == "杜松子 豆老板的茶话会"

    reg_db = CorpusDB(tmp_path / "reg_sess.db")
    reg_db.init_db()
    # 模拟 la_20261128_21 / mm_20250518_20：早播短段(cid更小但审核晚) vs 晚播长段(cid更大) + 13s no_subtitle
    reg_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1SHORTNO13",
            page=1,
            cid=30001,
            up_name="沐霂",
            pub_date="2025-05-19",
            pub_ts=1747600320,  # 较晚发布（模拟审核延迟）
            duration_sec=13,
            title="【直播回放】梨沐双播 2025年05月18日20点场",
            part_title="【直播回放】梨沐双播 2025年05月18日20点场",
            subtitle_lan="",
            subtitle_status="no_subtitle",
            is_visible=1,
            extra_meta={"community_upload": False},
        ),
        [],
    )
    reg_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1LONGLATE2",
            page=1,
            cid=30002,
            up_name="沐霂",
            pub_date="2025-05-19",
            pub_ts=1747592940,  # 较早发布，但 cid 更大（后播长段）
            duration_sec=14258,
            title="【直播回放】梨沐双播 2025年05月18日20点场",
            part_title="【直播回放】梨沐双播 2025年05月18日20点场",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            is_visible=1,
            extra_meta={"community_upload": False},
        ),
        [],
    )
    reg_rep = rebuild_live_sessions(reg_db, dry_run=False)
    assert reg_rep["total_visible_parts"] == 2
    reg_rows = get_session_manifest(reg_db)
    assert [(r["segment_order"], r["bvid"], r["subtitle_status"]) for r in reg_rows] == [
        (1, "BV1SHORTNO13", "no_subtitle"),
        (2, "BV1LONGLATE2", "ok"),
    ]

    # 6. 回归测试：ID 稳定性（增补同小时字母序靠前短片不抢占旧 ID / 重复重建幂等 / 合场沿用旧 ID / 拆场不复用旧 ID）
    stab_db = CorpusDB(tmp_path / "stab_sess.db")
    stab_db.init_db()
    stab_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1Rr421M7nT",
            page=1,
            cid=1655684708,
            up_name="沐霂",
            pub_date="2024-08-20",
            pub_ts=1724160060,
            duration_sec=1396,
            title="【直播回放】跑 2024年08月20日14点场",
            part_title="【直播回放】跑 2024年08月20日14点场",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            is_visible=1,
            extra_meta={"community_upload": False},
        ),
        [],
    )
    r_init = rebuild_live_sessions(stab_db, dry_run=False)
    assert r_init["id_reuse_violations"] == []
    assert get_session_manifest(stab_db)[0]["session_id"] == "mm_20240820_14"

    # (a) 增补同小时且 BV 字母序更靠前的 13s 短片 -> 旧《跑》必须保留 mm_20240820_14，短片拿 mm_20240820_14_2
    stab_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV17Z421K7n2",
            page=1,
            cid=1655659932,
            up_name="沐霂",
            pub_date="2024-08-20",
            pub_ts=1724136634,
            duration_sec=13,
            title="【直播回放】黑神话打不过就跑 2024年08月20日14点场",
            part_title="【直播回放】黑神话打不过就跑 2024年08月20日14点场",
            subtitle_lan="",
            subtitle_status="no_subtitle",
            is_visible=1,
            extra_meta={"community_upload": False},
        ),
        [],
    )
    r_add = rebuild_live_sessions(stab_db, dry_run=False)
    assert r_add["id_reuse_violations"] == []
    sid_by_bv = {r["bvid"]: r["session_id"] for r in get_session_manifest(stab_db)}
    assert sid_by_bv["BV1Rr421M7nT"] == "mm_20240820_14"
    assert sid_by_bv["BV17Z421K7n2"] == "mm_20240820_14_2"

    # (b) 重复重建完全幂等
    r_idem = rebuild_live_sessions(stab_db, dry_run=False)
    assert r_idem["id_reuse_violations"] == []
    assert {r["bvid"]: r["session_id"] for r in get_session_manifest(stab_db)} == sid_by_bv

    # (c) 合场：新增同标题续播段 -> 合并入 mm_20240820_14 且零违例
    stab_db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV14M4m1y7AT",
            page=1,
            cid=1655685665,
            up_name="沐霂",
            pub_date="2024-08-20",
            pub_ts=1724137899,
            duration_sec=64,
            title="【直播回放】跑 2024年08月20日15点场",
            part_title="【直播回放】跑 2024年08月20日15点场",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            is_visible=1,
            extra_meta={"community_upload": False},
        ),
        [],
    )
    r_merge = rebuild_live_sessions(stab_db, dry_run=False)
    assert r_merge["id_reuse_violations"] == []
    sid_after_merge = {r["bvid"]: r["session_id"] for r in get_session_manifest(stab_db)}
    assert sid_after_merge["BV1Rr421M7nT"] == "mm_20240820_14"
    assert sid_after_merge["BV14M4m1y7AT"] == "mm_20240820_14"
    assert sid_after_merge["BV17Z421K7n2"] == "mm_20240820_14_2"

    # (d) 拆场：若后续某视频标题被改为不同主题导致拆场，主段保留原 ID、拆出段拿全新未使用 ID
    with stab_db.session() as conn:
        conn.execute(
            "UPDATE videos SET title = '【直播回放】全新主题 2024年08月20日15点场' WHERE bvid = 'BV14M4m1y7AT'"
        )
    r_split = rebuild_live_sessions(stab_db, dry_run=False)
    assert r_split["id_reuse_violations"] == []
    sid_after_split = {r["bvid"]: r["session_id"] for r in get_session_manifest(stab_db)}
    assert sid_after_split["BV1Rr421M7nT"] == "mm_20240820_14"
    assert sid_after_split["BV17Z421K7n2"] == "mm_20240820_14_2"
    assert sid_after_split["BV14M4m1y7AT"] == "mm_20240820_15"


def test_public_editorial_session_grouped_search_and_csv_export(tmp_path: Path) -> None:
    """验证新版三层公开前端所需的只读接口：场次目录/详情、按场次聚合检索、分P时间轴与流式 CSV 导出."""
    from fastapi.testclient import TestClient
    from backend.app import create_app
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.sessions import rebuild_live_sessions

    db_path = tmp_path / "editorial_api.db"
    db = CorpusDB(db_path)
    db.init_db()

    # 1. 跨 BV 合并的同一场直播（17点场 + 19点场，同名《早来》）
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1ED000001A",
            page=1,
            cid=9001,
            up_name="恬豆",
            pub_date="2026-12-19",
            pub_ts=1797670800,
            duration_sec=7200,
            title="【直播回放】早来 2026年12月19日17点场",
            part_title="P1",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        [
            SubtitleRow(
                up_name="恬豆", bvid="BV1ED000001A", page=1, pub_date="2026-12-19",
                start_sec=60.0, end_sec=64.0, content="今天开播先点一杯奶茶",
                speaker_label="host", speaker_name="恬豆", speaker_sim=0.82,
            ),
            SubtitleRow(
                up_name="恬豆", bvid="BV1ED000001A", page=1, pub_date="2026-12-19",
                start_sec=3600.0, end_sec=3604.0, content="中段聊一聊奶茶热量",
                speaker_label="host", speaker_name="恬豆", speaker_sim=0.81,
            ),
            SubtitleRow(
                up_name="恬豆", bvid="BV1ED000001A", page=1, pub_date="2026-12-19",
                start_sec=3620.0, end_sec=3624.0, content="外部视频里也在喝奶茶",
                speaker_label="external", speaker_name="", speaker_sim=0.12,
            ),
        ],
    )
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1ED000001B",
            page=1,
            cid=9002,
            up_name="恬豆",
            pub_date="2026-12-19",
            pub_ts=1797678000,
            duration_sec=7500,
            title="【直播回放】早来 2026年12月19日19点场",
            part_title="P1",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        [
            SubtitleRow(
                up_name="恬豆", bvid="BV1ED000001B", page=1, pub_date="2026-12-19",
                start_sec=120.0, end_sec=125.0, content="下半场继续聊奶茶和甜品",
                speaker_label="host", speaker_name="恬豆", speaker_sim=0.85,
            ),
            SubtitleRow(
                up_name="恬豆", bvid="BV1ED000001B", page=1, pub_date="2026-12-19",
                start_sec=5000.0, end_sec=5005.0, content="收尾再提一句奶茶，晚安啦",
                speaker_label="host", speaker_name="恬豆", speaker_sim=0.84,
            ),
        ],
    )

    # 2. 另一位成员的团播场次
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1ED000002G",
            page=1,
            cid=9003,
            up_name="沐霂",
            pub_date="2026-12-20",
            pub_ts=1797768000,
            duration_sec=5400,
            title="【直播回放】3D团播：奶茶大作战 2026年12月20日20点场",
            part_title="P1",
            scene_type="group",
            subtitle_lan="asr-qwen3-1.7b",
            subtitle_status="ok",
            voiceprint_status="done",
        ),
        [
            SubtitleRow(
                up_name="沐霂", bvid="BV1ED000002G", page=1, pub_date="2026-12-20",
                start_sec=300.0, end_sec=305.0, content="大家一起分奶茶喝",
                scene_type="group", speaker_label="mixed", speaker_name="沐霂", speaker_sim=0.62,
            ),
        ],
    )
    rebuild_live_sessions(db, dry_run=False)

    pub_app = create_app(db_path=db_path, enable_admin=False)
    client = TestClient(pub_app)

    # 1. 公网只读隔离 + 新版前端静态文件与 WebP 图片挂载
    assert client.get("/admin").status_code == 404
    assert client.get("/debug").status_code == 404
    r_home = client.get("/")
    assert r_home.status_code == 200 and "直播语料库" in r_home.text and "images/logo.webp" in r_home.text
    assert client.get("/styles.css").status_code == 200
    assert client.get("/app.js").status_code == 200
    assert client.get("/config.js").status_code == 200
    assert client.get("/images/logo.webp").status_code == 200

    # 2. 场次列表与全量轻量目录
    r_sess = client.get("/api/v1/sessions", params={"limit": 10})
    assert r_sess.status_code == 200
    s_data = r_sess.json()
    assert s_data["total"] == 2
    assert s_data["items"][0]["session_id"] == "mm_20261220_20"
    assert s_data["items"][0]["scene_type"] == "group"
    assert s_data["items"][1]["session_id"] == "td_20261219_17"
    assert s_data["items"][1]["part_count"] == 2

    r_cat = client.get("/api/v1/sessions/catalog")
    assert r_cat.status_code == 200
    assert r_cat.json()["total"] == 2

    # 3. 单场详情：跨 BV 自动生成直白分段名「17点场」「19点场」
    r_det = client.get("/api/v1/sessions/td_20261219_17")
    assert r_det.status_code == 200
    det = r_det.json()
    assert det["is_multi_bv"] is True
    assert [p["label"] for p in det["parts"]] == ["17点场", "19点场"]
    assert client.get("/api/v1/sessions/not_exists_999").status_code == 404

    # 4. 按场次聚合检索：命中总数、代表性跨时段 3 抽样、排序 hits_desc、仅主播原声过滤
    r_grp = client.get(
        "/api/v1/search/grouped",
        params={"q": "奶茶", "speaker_source": "host", "sort": "hits_desc"},
    )
    assert r_grp.status_code == 200
    g_data = r_grp.json()
    assert g_data["totals"] == {"lines": 5, "sessions": 2}
    assert g_data["groups"][0]["session_id"] == "td_20261219_17"
    assert g_data["groups"][0]["hit_count"] == 4
    assert len(g_data["groups"][0]["samples"]) == 3
    sample_labels = [x["part_label"] for x in g_data["groups"][0]["samples"]]
    assert sample_labels[0] == "17点场"
    assert sample_labels[-1] == "19点场"

    # 5. 全场时间轴按分 P 过滤
    r_part = client.get(
        "/api/v1/search",
        params={"session_id": "td_20261219_17", "bvid": "BV1ED000001B", "part_page": 1},
    )
    assert r_part.status_code == 200
    p_data = r_part.json()
    assert p_data["pagination"]["total"] == 2
    assert all(it["part_label"] == "19点场" for it in p_data["items"])

    # 6. 流式 CSV 导出（含 UTF-8 BOM、9 列字段、直白分段名与空降链接）
    r_csv = client.get("/api/v1/search/export", params={"q": "奶茶", "speaker_source": "host"})
    assert r_csv.status_code == 200
    assert r_csv.headers.get("X-Export-Total") == "5"
    assert r_csv.headers.get("X-Export-Truncated") == "0"
    raw_bytes = r_csv.content
    assert raw_bytes.startswith(b"\xef\xbb\xbf")
    csv_lines = raw_bytes.decode("utf-8-sig").splitlines()
    assert csv_lines[0] == "序号,直播场次,主播,直播时间,分段/分P,时间戳,发言人,字幕内容,B站跳转链接"
    assert len(csv_lines) == 6  # 1 header + 5 host/mixed rows
    assert "17点场" in "\n".join(csv_lines)
    assert "19点场" in "\n".join(csv_lines)
    assert "https://www.bilibili.com/video/BV1ED000001A/?t=60" in "\n".join(csv_lines)


@pytest.fixture
def public_search_db(tmp_path: Path) -> CorpusDB:
    """跨年同场 A1+B2，A2 另开一场，A3 尚未映射。C1 整 P 隐藏。"""
    db = CorpusDB(tmp_path / "public_search.db")
    db.init_db()
    labels = ("host", "mixed", "unknown", "external")

    def add(bv, page, indices, owner="又一", scene="solo"):
        meta = dict(bvid=bv, page=page, up_name=owner, pub_date="2025-01-01")
        db.save_video_and_subtitles(
            VideoRecord(**meta, title=f"回放{bv}", subtitle_status="ok", duration_sec=100,
                        scene_type=scene, is_visible=int(bv != "C")),
            [
                SubtitleRow(**meta, start_sec=i * 10, end_sec=i * 10 + 2,
                            content=f"谢谢{bv}{page}第{i}句" + ("家宝男四喜丸子" if i == 2 else ""),
                            speaker_label=labels[i % 4], speaker_name=owner)
                for i in indices
            ],
        )

    add("A", 1, [0, 1, 3, 4, 5, 6, 7])
    add("B", 2, range(4), "沐霂", "group")
    add("A", 2, range(4))
    add("A", 3, range(4))
    add("C", 1, range(4))
    add("A", 1, [2])  # 模拟重分句，id 区间夹有其他 BV 及同 BV 的不同 P
    with db.session() as conn:
        conn.executemany(
            """INSERT INTO live_sessions
               (session_id, up_name, live_date, live_start_time, session_title, scene_type)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [("year", "又一", "2024-12-31", "2024-12-31 21:00:00", "跨年", "group"),
             ("solo", "恬豆", "2025-01-01", "2025-01-01 11:00:00", "新年", "solo")],
        )
        conn.executemany(
            "INSERT INTO session_video_segments(bvid, page, session_id, segment_order) VALUES (?,?,?,?)",
            [("A", 1, "year", 1), ("B", 2, "year", 2), ("A", 2, "solo", 1)],
        )
        conn.execute("UPDATE subtitles SET is_visible = 0 WHERE bvid = 'A' AND page = 3 AND start_sec = 10")
        # 视频已隐藏但字幕仍可见，公开接口必须同时检查两层标记。
        conn.execute("UPDATE subtitles SET is_visible = 1 WHERE bvid = 'C'")
    return db


def test_frontend_asset_versions(public_search_db, tmp_path, monkeypatch):
    from backend import app as backend_app

    frontend = tmp_path / "frontend"
    frontend.mkdir()
    assets = ("styles.css", "config.js", "app.js")
    for name in ("index.html", *assets):
        shutil.copyfile(backend_app.FRONTEND_DIR / name, frontend / name)
    monkeypatch.setattr(backend_app, "FRONTEND_DIR", frontend)
    monkeypatch.setenv("ZJ_SERVE_FRONTEND", "1")
    client = TestClient(create_app(db_path=public_search_db.db_path, enable_admin=False))
    source = (frontend / "index.html").read_text(encoding="utf-8")
    home = client.get("/")
    assert home.status_code == 200
    assert home.headers["cache-control"] == client.head("/").headers["cache-control"] == "no-cache"
    for name in assets:
        content = (frontend / name).read_bytes()
        version = hashlib.sha256(content).hexdigest()[:16]
        url = f"{name}?v={version}"
        assert f'"{name}"' in source and f'"{url}"' in home.text
        plain = client.get("/" + name)
        cached = client.get("/" + url)
        assert plain.content == cached.content == content
        assert plain.headers["cache-control"] == "no-cache"
        assert cached.headers["cache-control"] == "public, max-age=31536000, immutable"
        conditional = {"If-None-Match": plain.headers["etag"]}
        assert client.get("/" + name, headers=conditional).status_code == 304

        changed = content + b"\n/* updated */"
        (frontend / name).write_bytes(changed)
        new_version = hashlib.sha256(changed).hexdigest()[:16]
        assert f'"{name}?v={new_version}"' in client.get("/").text
        stale = client.get("/" + url, headers=conditional)
        assert stale.content == changed and stale.headers["cache-control"] == "no-cache"
    assert (frontend / "index.html").read_text(encoding="utf-8") == source


def test_public_live_day_group_and_csv(public_search_db):
    svc = SearchService(public_search_db)
    for date, n in [("2024-12-31", 12), ("2025-01-01", 0)]:
        req = SearchQuery(date_from=date, date_to=date, up_names=["团播"])
        flat = svc.search(req)
        grouped = svc.search_grouped(req)
        total, truncated, chunks = svc.export_csv_chunks(req)
        rows = list(csv.DictReader(io.StringIO(b"".join(chunks).decode("utf-8-sig"))))
        assert flat["totals"] == grouped["totals"] == {"lines": n, "sessions": int(n > 0)}
        assert not truncated and total == len(rows) == n
        assert [x["字幕内容"] for x in rows] == [x["content"] for x in flat["items"]]
        if n:
            assert grouped["groups"][0]["samples"]
            assert {r["直播时间"] for r in rows} == {"2024-12-31 21:00"}
            assert {r["主播"] for r in rows} == {"又一（团播）"}
            assert {r["直播场次"] for r in rows} == {"跨年"}
            assert {r["scene_type"] for r in flat["items"]} == {"group"}
            assert {r["pub_date"] for r in flat["items"]} == {"2025-01-01"}
            assert {r["live_date"] for r in flat["items"]} == {date}
            assert [r["发言人"] for r in rows].count("未识别") == 3
            assert rows[-1]["B站跳转链接"].endswith("/B/?p=2&t=30")
    assert svc.search(SearchQuery(up_names=["又一"]))["totals"]["lines"] == 15
    assert svc.search(SearchQuery(up_names=["恬豆", "团播"]))["totals"]["lines"] == 16
    assert svc.search(SearchQuery(scene_type="group", up_names=["又一"]))["totals"]["lines"] == 12
    assert svc.search(SearchQuery(scene_type="solo", up_names=["又一"]))["totals"]["lines"] == 3


@pytest.mark.parametrize(("source", "count", "labels"), [
    ("all", 12, {"host", "mixed", "unknown", "external"}),
    ("host", 9, {"host", "mixed", "unknown"}),
    ("host_verified", 6, {"host", "mixed"}),
    ("unknown", 3, {"unknown"}),
    ("external", 3, {"external"}),
])
def test_public_voice_sources(public_search_db, source, count, labels):
    client = TestClient(create_app(db_path=public_search_db.db_path, enable_admin=False))
    params = {"session_id": "year", "speaker_source": source, "q": "谢谢"}
    flat = client.get("/api/v1/search", params=params).json()
    groups = client.get("/api/v1/search/grouped", params=params).json()
    csv_response = client.get("/api/v1/search/export", params=params)
    assert flat["totals"] == groups["totals"] == {"lines": count, "sessions": 1}
    assert {r["speaker_label"] for r in flat["items"]} == labels
    assert {r["speaker_label"] for r in groups["groups"][0]["samples"]} <= labels
    assert csv_response.headers["X-Export-Count"] == str(count)
    assert ("未识别" in csv_response.text) == ("unknown" in labels)
    params.update(bvid="B", part_page=2)
    part = client.get("/api/v1/search/grouped", params=params).json()["groups"][0]
    assert part["hit_count"] == count // 3
    assert all(x["bvid"] == "B" and x["page"] == 2 for x in part["samples"])


def test_public_session_counts_order_and_fallback(public_search_db):
    svc = SearchService(public_search_db)
    for bv, lines, sessions in [(None, 9, 3), ("A", 7, 3), ("B", 2, 1)]:
        req = SearchQuery(bvid=bv, speaker_source="host_verified", sort="date_asc")
        flat, grouped = svc.search(req), svc.search_grouped(req)
        assert flat["totals"] == grouped["totals"] == {"lines": lines, "sessions": sessions}
        assert flat["items"][0]["session_id"] == "year"
    assert svc.search(SearchQuery())["items"][0]["session_id"] == "solo"
    assert svc.search(SearchQuery(session_id="year", bvid="A", part_page=2))["totals"]["lines"] == 0
    fallback = svc.get_session_detail("A")
    assert fallback["total_lines"] == 3 and fallback["page"] == 3
    assert [p["page"] for p in fallback["parts"]] == [3]
    assert svc.get_session_detail("B") is None
    items = svc.search(SearchQuery(session_id="A"))["items"]
    assert [r["page"] for r in items] == [3] * 3
    assert {r["live_date"] for r in items} == {"2025-01-01"}
    assert [p["video_url"].split("/video/")[1] for p in svc.get_session_detail("year")["parts"]] == [
        "A/", "B/?p=2"
    ]


@pytest.mark.parametrize("sample_size", [1, 2, 3, 10])
def test_public_sample_sizes_and_order(public_search_db, sample_size):
    svc = SearchService(public_search_db)
    req = SearchQuery(session_id="year", q="谢谢")
    lines = svc.search(req)["items"]
    samples = svc.search_grouped(req, sample_size=sample_size)["groups"][0]["samples"]
    ids = [r["id"] for r in lines]
    positions = [ids.index(x["id"]) for x in samples]
    assert len(set(positions)) == sample_size
    assert positions == sorted(positions) and positions[0] == 0
    if sample_size > 1:
        assert positions[-1] == 11
    assert [x["start_sec"] for x in lines[:8]] == list(range(0, 80, 10))


def test_public_fts_range_gaps_fuzzy_and_high_frequency(public_search_db, monkeypatch):
    from sixiwanzi_corpus import search

    svc = SearchService(public_search_db)
    for word, fuzzy, n in [("家宝男", False, 1), ("四禧丸子", False, 0),
                           ("四禧丸子", True, 1), ("谢谢", False, 8)]:
        req = SearchQuery(q=word, fuzzy=fuzzy, session_id="year", bvid="A", part_page=1)
        flat, grouped = svc.search(req), svc.search_grouped(req)
        assert flat["totals"] == grouped["totals"] == {"lines": n, "sessions": int(n > 0)}
        assert all(r["bvid"] == "A" and r["page"] == 1 for r in flat["items"])
    # 在小型测试库强制走全库扫描和高频分流，核对复用命中、二次范围读取与分页。
    monkeypatch.setattr(search, "_PART_LIMIT", 1)
    req = SearchQuery(q="谢谢", sort="date_asc")
    reference = svc.search(req)["items"]
    assert len(reference) == 19
    monkeypatch.setattr(search, "_HIT_LIMIT", 2)
    assert svc.search(req)["items"] == reference
    assert svc.search(SearchQuery(q="谢谢", sort="date_asc", offset=7, limit=3))["items"] == reference[7:10]
    groups = svc.search_grouped(SearchQuery(q="谢谢", sort="hits_desc"))["groups"]
    assert [(g["session_id"], g["hit_count"]) for g in groups] == [("year", 12), ("solo", 4), ("A", 3)]
    assert all(len(g["samples"]) == 3 for g in groups)
    assert svc.search(SearchQuery(session_id="year", q="谢谢"))["items"] == reference[:12]
    assert svc.search(SearchQuery())["totals"] == {"lines": 19, "sessions": 3}
    ranked = svc.search(SearchQuery(q="谢谢", sort="relevance"))["items"]
    assert svc.search(SearchQuery(q="谢谢", sort="relevance", limit=3, offset=2))["items"] == ranked[2:5]
    total, truncated, chunks = svc.export_csv_chunks(SearchQuery(q="谢谢", sort="relevance"), max_rows=3)
    assert total == 19 and truncated
    rows = list(csv.DictReader(io.StringIO(b"".join(chunks).decode("utf-8-sig"))))
    assert [x["字幕内容"] for x in rows] == [x["content"] for x in ranked[:3]]


def test_public_visibility_window_and_member_stats(public_search_db):
    svc = SearchService(public_search_db)
    client = TestClient(create_app(db_path=public_search_db.db_path, enable_admin=False))
    assert client.get("/api/v1/videos/C/subtitles").status_code == 404
    assert client.get("/api/v1/videos/missing/subtitles").status_code == 404
    assert svc.get_subtitle_window("C") is None
    assert svc.get_subtitle_window("C", include_hidden=True)["count"] == 4
    assert svc.get_subtitle_window("A")["video"]["scene_type"] == "group"
    assert svc.get_subtitle_window("A", 3)["count"] == 3
    items = svc.search(SearchQuery(session_id="A", context_lines=3))["items"]
    assert [x["start_sec"] for x in items[0]["context_after"]] == [20, 30]
    assert [x["start_sec"] for x in items[1]["context_before"]] == [0]
    stats = client.get("/api/v1/stats").json()
    visible = {x["up_name"]: x["visible_lines"] for x in stats["by_up"]}
    assert visible == {"又一": 15, "恬豆": 4, "沐霂": 0}
    assert sum(visible.values()) == stats["subtitles_visible"] == 19
    assert stats["group_lines"] == 12 and stats["date_min"] == "2024-12-31"


def test_public_csv_truncation_headers(public_search_db):
    with public_search_db.session() as conn:
        conn.execute("""
            WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i < 2005)
            INSERT INTO subtitles(bvid, page, up_name, pub_date, start_sec, end_sec, content, content_fts)
            SELECT 'A', 2, '又一', '2025-01-01', 100+i, 101+i, '谢谢', '谢 谢' FROM n
        """)
        conn.execute("UPDATE videos SET line_count = 2009 WHERE bvid = 'A' AND page = 2")
    client = TestClient(create_app(db_path=public_search_db.db_path, enable_admin=False))
    # 拒绝无关键词且未锁定单场/单 BV 的宽泛全库导出
    r_broad = client.get("/api/v1/search/export", params={"up_name": "又一"})
    assert r_broad.status_code == 400
    assert "关键词" in r_broad.json()["detail"]
    # 锁定单场或输入关键词时允许导出，且单次硬上限 2,000 条
    response = client.get("/api/v1/search/export", params={"session_id": "solo", "q": "谢谢"})
    assert response.status_code == 200
    assert response.headers["X-Export-Total"] == "2009"
    assert response.headers["X-Export-Count"] == "2000"
    assert response.headers["X-Export-Truncated"] == "1"
    assert len(response.content.splitlines()) == 2001


def test_public_frontend_search_contract():
    root = Path(__file__).resolve().parents[1] / "frontend"
    html, js, css = [(root / name).read_text(encoding="utf-8") for name in ("index.html", "app.js", "styles.css")]
    assert "成员按回放归属筛选（含该主播直播间团播）" in html
    assert "含混音，排除待确认与未识别片段" in html
    assert "仅主播原声" not in html + js
    assert "无关音轨" not in html + js
    assert "['all', 'host_verified', 'external']" in js
    assert "['全部', '已识别主播', '待确认']" in js
    assert "if (lab === 'external') return '待确认'" in js
    assert "if (lab === 'unknown') return '未识别'" in js
    assert "lab === 'unknown' || lab === 'external' ? 'transparent'" in js
    assert "normalizeSelection(all(" in js and "normalizeSelection(values.selected" in js
    assert "info.visible_lines ??" in js and "originalLink(partObj)" in js and "从首段播放 ↗" in js
    assert "B 站嵌入播放器无法同步暂停状态" in html
    assert "暂停字幕计时" in js and "继续字幕计时" in js and "启动字幕计时" in js and "c.manualPaused" in js
    assert "isTouchPlayback" in js and "autoplay=${touch ? 0 : 1}" in js
    assert 'id="follow" type="button" aria-pressed="false"' in html
    assert "#follow:enabled[aria-pressed=true]" in css and ".search-error" in css
    assert "data-retry" in js and "改用逐条视图" in js
    assert js.index("resetResults(actualMode)") < js.index("await fetch(apiUrl(endpoint")
    assert "renderControls(mode);" in js and "signal.aborted" in js
    assert "state.sort === 2) state.sort = 0" in js
    # Round 2 contracts: N1/N2 backend matched_ids + matchSource + N3 restoreGroups/restorePosition/batch<=200
    assert 'id="matchSource"' in html and ".match-source" in css
    assert "payload.matched_ids" in js and "lastAppliedQuery" in js
    assert "restoreGroups(" in js and "restorePosition(" in js and "resultPosition(" in js
    assert "Math.min(200," in js and "anchorSessionId" in js and "anchorTop" in js
    # Round 3 contracts: R3-01 error fallback, R3-02 hits_desc export, R3-03 selected part hover contrast
    assert "改用最新排序" in js and "['date_desc', 'date_asc', 'hits_desc']" in js
    assert "buildCommonParams({ actualMode: lastActual, partObj })" in js
    assert ".parts button[aria-pressed=false]:hover" in css
    assert ",.parts button:hover" not in css
    assert all(f'id="{key}"' in html for key in ("shareSearch", "copyLine", "lineNotice", "titleMatches"))
    assert html.count("data-example") == 3 and "#dock .finder-notes{display:none}" in css
    for kw in ("四禧丸子", "羞死了", "宝宝"):
        assert f"<button type=\"button\" data-example>{kw}</button>" in html
    assert "全列表导出" not in html


@pytest.mark.skipif(not shutil.which("node"), reason="前端行为测试需要 Node.js")
def test_public_frontend_behavior():
    subprocess.run(["node", str(Path(__file__).with_name("frontend_behavior.cjs"))], check=True, timeout=30)


def test_public_search_index_two_layers_overlap_hidden_and_invalidation(public_search_db, monkeypatch):
    from sixiwanzi_corpus import search as search_mod
    from sixiwanzi_corpus.search_index import IndexCache, _ranges, read_connection

    monkeypatch.setattr(search_mod, "_PART_LIMIT", 1)
    monkeypatch.setattr(search_mod, "_HIT_LIMIT", 2)

    # 1. 基线（强制无索引回退 SQL）
    svc_sql = SearchService(public_search_db)
    monkeypatch.setattr(svc_sql, "_begin", lambda conn: (conn.execute("BEGIN"), None)[1])

    queries = [
        SearchQuery(q="谢谢", sort="date_desc"),
        SearchQuery(q="谢谢", sort="date_asc"),
        SearchQuery(q="谢谢", sort="relevance"),
        SearchQuery(q="谢谢", sort="relevance", offset=2, limit=3),
        SearchQuery(q="谢谢", sort="relevance", speaker_source="host_verified"),
        SearchQuery(q="谢谢", speaker_source="host_verified"),
        SearchQuery(q="谢谢", speaker_source="external"),
        SearchQuery(q="谢谢", speaker_source="unknown"),
        SearchQuery(q="谢谢", speaker_source="host"),
        SearchQuery(q="谢谢", include_hidden=True),
        SearchQuery(q="谢谢", sort="relevance", include_hidden=True),
        SearchQuery(speaker_source="host_verified"),
        SearchQuery(speaker_source="external"),
        SearchQuery(speaker_source="unknown"),
    ]
    baseline_flat = [svc_sql.search(q)["items"] for q in queries]
    baseline_grp = [
        [(g["session_id"], g["hit_count"], [s["id"] for s in g["samples"]])
         for g in svc_sql.search_grouped(q, sample_size=3)["groups"]]
        for q in queries
    ]
    _, _, sql_chunks = svc_sql.export_csv_chunks(SearchQuery(q="谢谢", speaker_source="host_verified"))
    baseline_csv = b"".join(sql_chunks)

    # 2. 第一层仅分 P 范围索引（含区间重叠拆分、局部隐藏回退与 relevance 零回表排序）
    svc_idx = SearchService(public_search_db)
    cache = IndexCache.for_path(public_search_db.db_path)
    ver = cache.version()
    with read_connection(public_search_db.db_path) as rconn:
        rconn.execute("BEGIN")
        layer1 = _ranges(rconn, ver)
    assert len(layer1.by_part[("A", 1)]) == 2  # A1 因重分句跨越其他分 P，应拆分为 2 个真实归属子区间
    assert ("A", 3) in layer1.hidden
    cache.current = layer1
    assert svc_idx.search(SearchQuery(q="谢谢"))["items"] == baseline_flat[0]
    assert svc_idx.search(SearchQuery(q="谢谢", sort="relevance"))["items"] == baseline_flat[2]
    assert svc_idx.search(SearchQuery(q="谢谢", sort="relevance", offset=2, limit=3))["items"] == baseline_flat[3]
    assert svc_idx.search(SearchQuery(q="谢谢", include_hidden=True))["items"] == baseline_flat[9]
    assert svc_idx.search(SearchQuery(q="谢谢", sort="relevance", include_hidden=True))["items"] == baseline_flat[10]

    # 3. 完整两层预热后（含分块 1-byte 声音与可见性索引），所有查询和 CSV 必须与 SQL 逐项完全一致
    svc_idx.warmup(wait=True)
    assert cache.current is not None and cache.current.blocks is not None and cache.current.counts is not None
    for q, exp_flat, exp_grp in zip(queries, baseline_flat, baseline_grp):
        assert svc_idx.search(q)["items"] == exp_flat
        got_grp = [
            (g["session_id"], g["hit_count"], [s["id"] for s in g["samples"]])
            for g in svc_idx.search_grouped(q, sample_size=3)["groups"]
        ]
        assert got_grp == exp_grp
    _, _, idx_chunks = svc_idx.export_csv_chunks(SearchQuery(q="谢谢", speaker_source="host_verified"))
    assert b"".join(idx_chunks) == baseline_csv

    # 4. 模拟 voiceprint_only 原地更新声纹（ID 不变）后，data_version 自动失效，立即返回新计数
    with public_search_db.session() as conn:
        conn.execute(
            "UPDATE subtitles SET speaker_label = 'external' WHERE bvid = 'A' AND page = 1 AND speaker_label = 'host'"
        )
    assert svc_idx.search(SearchQuery(q="谢谢", speaker_source="host_verified"))["totals"]["lines"] == 7
    svc_idx.warmup(wait=True)
    assert svc_idx.search(SearchQuery(q="谢谢", speaker_source="host_verified"))["totals"]["lines"] == 7

    # 5. 验证内存索引路径同样遵守 deadline 超时熔断（常规路径与 relevance 路径均覆盖）
    for sort_mode in ("date_desc", "relevance"):
        ticks = iter([0.0, 100.0])
        monkeypatch.setattr(search_mod, "_monotonic", lambda t=ticks: next(t, 100.0))
        monkeypatch.setenv("ZJ_SEARCH_TIMEOUT_SEC", "1.0")
        with pytest.raises(search_mod.SearchTimeoutError):
            svc_idx.search(SearchQuery(q="谢谢", sort=sort_mode))


def test_public_export_hits_desc_matches_grouped_order(public_search_db):
    client = TestClient(create_app(db_path=public_search_db.db_path, enable_admin=False))
    # date_desc 顺序：solo (2025-01-01, 4 句) -> A (2025-01-01, 3 句) -> year (2024-12-31, 12 句)
    # hits_desc 顺序：year (12 句) -> solo (4 句) -> A (3 句)，场内按播放顺序排列
    r_date = client.get("/api/v1/search/export", params={"q": "谢谢", "sort": "date_desc"})
    r_hits = client.get("/api/v1/search/export", params={"q": "谢谢", "sort": "hits_desc"})
    assert r_date.status_code == 200 and r_hits.status_code == 200
    rows_date = list(csv.DictReader(io.StringIO(r_date.content.decode("utf-8-sig"))))
    rows_hits = list(csv.DictReader(io.StringIO(r_hits.content.decode("utf-8-sig"))))
    assert len(rows_hits) == 19
    assert rows_date[0]["直播场次"] == "新年"
    assert [r["直播场次"] for r in rows_hits[:12]] == ["跨年"] * 12
    assert [r["直播场次"] for r in rows_hits[12:16]] == ["新年"] * 4
    assert [r["直播场次"] for r in rows_hits[16:]] == ["回放A"] * 3
    # 确认跨年场内按 A1(8句) -> B2(4句) 播放时间升序
    assert rows_hits[0]["时间戳"] == "00:00:00" and rows_hits[7]["时间戳"] == "00:01:10"
    assert rows_hits[8]["B站跳转链接"].endswith("/B/?p=2&t=0")
    assert rows_hits[11]["B站跳转链接"].endswith("/B/?p=2&t=30")


def test_public_context_window_matched_ids_multiword_and_voice_source(public_search_db):
    client = TestClient(create_app(db_path=public_search_db.db_path, enable_admin=False))

    # 无条件：返回完整可见分 P，matched_ids 为空
    r_none = client.get("/api/v1/videos/A/subtitles", params={"page": 1}).json()
    assert r_none["count"] == 8 and r_none["matched_ids"] == []

    # N1：多词 AND（无论词序）仅命中同时含两词的那 1 条，不再变成 OR 命中全部 8 条
    r_and1 = client.get("/api/v1/videos/A/subtitles", params={"page": 1, "q": "家宝男 谢谢"}).json()
    r_and2 = client.get("/api/v1/videos/A/subtitles", params={"page": 1, "q": "谢谢 家宝男"}).json()
    assert len(r_and1["matched_ids"]) == 1 and r_and1["matched_ids"] == r_and2["matched_ids"]
    hit_row = next(x for x in r_and1["items"] if x["id"] == r_and1["matched_ids"][0])
    assert "家宝男" in hit_row["content"] and "谢谢" in hit_row["content"]

    # N1 + 同音开关：开启同音命中「四喜丸子」，关闭同音为 0
    r_f_on = client.get(
        "/api/v1/videos/A/subtitles", params={"page": 1, "q": "四禧丸子 谢谢", "fuzzy": "true"}
    ).json()
    r_f_off = client.get(
        "/api/v1/videos/A/subtitles", params={"page": 1, "q": "四禧丸子 谢谢", "fuzzy": "false"}
    ).json()
    assert len(r_f_on["matched_ids"]) == 1 and r_f_off["matched_ids"] == []

    # N2：声音来源延续到上下文 matched_ids（有关键词 & 无关键词均精确匹配）
    for src, expected_n in [("all", 8), ("host", 6), ("host_verified", 4), ("external", 2), ("unknown", 2)]:
        r_q = client.get(
            "/api/v1/videos/A/subtitles", params={"page": 1, "q": "谢谢", "speaker_source": src}
        ).json()
        assert len(r_q["matched_ids"]) == expected_n, src

    r_noq_hv = client.get(
        "/api/v1/videos/A/subtitles", params={"page": 1, "speaker_source": "host_verified"}
    ).json()
    assert len(r_noq_hv["matched_ids"]) == 4
    by_id = {x["id"]: x["speaker_label"] for x in r_noq_hv["items"]}
    assert {by_id[i] for i in r_noq_hv["matched_ids"]} == {"host", "mixed"}


def test_public_search_timeout_progress_handler_and_http_504(public_search_db, monkeypatch):
    from sixiwanzi_corpus import search as search_mod

    # 1. 验证底层 _query_timeout 能真正通过 SQLite progress handler 中断长查询并清理回调
    with public_search_db.session() as conn:
        with pytest.raises(search_mod.SearchTimeoutError, match="检索超时"):
            with search_mod._query_timeout(conn, 0.001, step=10):
                conn.execute(
                    "WITH RECURSIVE c(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM c WHERE n < 2000000) "
                    "SELECT COUNT(*) FROM c"
                ).fetchone()
        # 退出上下文后必须清除 progress handler，后续查询立即可用
        assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] > 0

    # 2. 验证公开接口在触发 SearchTimeoutError 时统一返回 HTTP 504 JSON，不留僵尸线程
    monkeypatch.setattr(search_mod, "_PROGRESS_HANDLER_STEP", 1)
    monkeypatch.setenv("ZJ_SEARCH_TIMEOUT_SEC", "1.0")
    monkeypatch.setenv("ZJ_EXPORT_TIMEOUT_SEC", "1.0")

    client = TestClient(create_app(db_path=public_search_db.db_path, enable_admin=False))

    for url in ("/api/v1/search", "/api/v1/search/grouped", "/api/v1/search/export"):
        ticks = iter([0.0, 100.0])
        monkeypatch.setattr(search_mod, "_monotonic", lambda t=ticks: next(t, 100.0))
        res = client.get(url, params={"q": "谢谢"})
        assert res.status_code == 504, url
        assert "检索超时" in res.json()["detail"]

    # 3. 验证环境变量设为 0 时关闭熔断限制，查询正常返回 200
    monkeypatch.setenv("ZJ_SEARCH_TIMEOUT_SEC", "0")
    r_ok = client.get("/api/v1/search", params={"q": "谢谢"})
    assert r_ok.status_code == 200
    assert r_ok.json()["totals"]["lines"] == 19


def test_guard_safe_slicing_and_buckets():
    import numpy as np
    from sixiwanzi_corpus import voiceprint as vp

    assert [vp._pick_gpu_bucket(n) for n in [39, 61, 140, 150, 151, 166, 850]] == [60, 90, 140, 150, 155, 180, 850]
    sr = 16000
    rows = [{"start_sec": a, "end_sec": b} for a, b in [(0, 1), (1, 1.5), (1.5, 2)]]
    x = np.ones(sr * 2, np.float32)
    x[sr:sr*3//2] = .2
    _, trimmed, _ = vp._safe_slice(x, sr, rows, 1)
    assert len(trimmed) == sr // 2 and trimmed.max() < .3
    rows[1]["end_sec"] = 1.2
    # V2：邻句之间存在 0.3s 空闲间隙时，<0.4s 短句允许在邻句边界内有界扩展（不越界吞入邻句）
    _, short_gap, _ = vp._safe_slice(x, sr, rows, 1)
    assert len(short_gap) == sr // 2 and short_gap.max() < .3
    # 邻句紧贴无空隙时，仍严格不越界且补零至 0.4s（6400 采样点）
    rows[2]["start_sec"] = 1.2
    _, short_boxed, _ = vp._safe_slice(x, sr, rows, 1)
    assert len(short_boxed) == 6400 and not short_boxed[3200:].any() and short_boxed.max() < .3
    x[:] = 0
    x[8000:16000] = .2
    rows = [{"start_sec": 0., "end_sec": 2.}]
    assert len(vp._safe_slice(x, sr, rows, 0)[1]) == 8000 + 2560
    x[:] = 0
    x[:1280] = .1
    assert not len(vp._safe_slice(x, sr, rows, 0)[1])
    x = np.ones(sr * 18, np.float32)
    pack = vp._prepare_part_fbanks(x, sr, [{"start_sec": 0., "end_sec": 18.}], cpu=True)
    assert [len(y) for y in pack["chunks"]] == [6 * sr] * 3
    assert np.array_equal(np.concatenate(pack["chunks"]), x)


def _guard_features(x):
    import numpy as np
    return {"X_fp16": x.astype(np.float16), "W_fp16": np.empty((0, x.shape[1]), np.float16),
            "wi": np.empty(0, int), "p90": np.full(len(x), .1), "rms": np.zeros(0)}


def test_guard_priors_gate_no_fallback_and_override():
    import numpy as np
    from sixiwanzi_corpus import voiceprint_guard as guard

    t = np.arange(16) // 4 * 300.
    static = np.tile([.1, .7], (16, 1))
    args = (0, ["A", "B"], np.array([.5, .5]), {})
    state, _, solo, group, guest = guard.presence(t, np.full(16, 2), static, *args)
    assert (state == guard.CONFIRMED).all() and group.all() and not guest.any()
    state, *_ = guard.presence(t[:8], np.full(8, 2), static[:8], *args)
    assert (state[:, 1] == guard.LOCAL_ONLY).all()
    # B 胜出，A 虽过阈值也不可顺延。
    x = np.array([[.55, .7, np.sqrt(1 - .55**2 - .7**2)]] * 2)
    p = np.eye(3)[[0, 0, 1, 1]]
    times = np.array([0., 300.])
    args = (_guard_features(x), times, times+2, "A", ["A", "B"], p, [0, 0, 1, 1], {})
    results, info = guard.decide(*args, {})
    assert info["solo_lines"] == 2 and not info["guest_enabled"]
    assert all(not name and sim == pytest.approx(.7, abs=.001) for _, sim, name in results)
    results, info = guard.decide(*args, {"confirmed_members": ["B"], "intervals": [
        {"start_sec": 300, "end_sec": 400, "excluded_members": ["B"]}]})
    assert results[0][2] == "B" and results[1][0] == "external" and not results[1][2]
    assert info["group_lines"] == 1


def test_guard_mixed_requires_energy_and_retains_static_member():
    import numpy as np
    from sixiwanzi_corpus.voiceprint_guard import decide

    p = np.eye(3)[[0, 0, 1, 1]]
    f = _guard_features(np.array([[.4, .6, np.sqrt(.48)]]))
    f.update(W_fp16=np.eye(3)[[0, 0, 2, 2]], wi=np.zeros(4, int), rms=np.array([.1, .1, .01, .01]))
    args = (f, np.array([0]), np.array([3]), "A", ["A", "B"], p, [0, 0, 1, 1], {})
    assert decide(*args, {})[0][0][0] != "mixed"
    f["rms"][:] = .05
    label, sim, name = decide(*args, {})[0][0]
    assert (label, name) == ("mixed", "A") and sim == pytest.approx(.4, abs=.001)
    assert decide(*args, {"force_solo": True})[0][0][0] != "mixed"


def test_guard_held_out_anchors_and_guest():
    import numpy as np
    from sixiwanzi_corpus import voiceprint_guard as guard

    t = np.repeat(np.arange(6) * 300., 3)
    x = np.zeros((len(t), 3))
    x[:, 0] = 1
    x[:3] = [0, 0, 1]
    static = np.tile([.7, .1], (len(t), 1))
    valid = np.ones(len(t), bool)
    state = np.tile([guard.CONFIRMED, guard.UNLIKELY], (len(t), 1))
    fused, count = guard.adapt(x, static, t, t // 300, state, valid)
    assert count == [12, 0] and fused[0, 0] == pytest.approx(.75 * .7)
    assert guard.adapt(x[:-3], static[:-3], t[:-3], t[:-3] // 300, state[:-3], valid[:-3])[0][0, 0] == .7

    # 18 条跨块残余为外部人声，末句静态分够高，但比外部质心低。
    x[:] = [0, 0, 1]
    x[-1] = [.56, 0, np.sqrt(1 - .56**2)]
    args = (_guard_features(x), t, t+2, "A", ["A", "B"], np.eye(3)[[0, 0, 1, 1]], [0, 0, 1, 1], {})
    res, summary = guard.decide(*args, {})
    assert summary["clusters"]["guest_confirmed"] == 1 and summary["guest_veto"] == 1
    assert res[-1][0] == "external"
    for rule in ({"disable_guest": True}, {"confirmed_members": ["B"]}, {"force_solo": True}):
        res, summary = guard.decide(*args, rule)
        assert not summary["guest_enabled"] and not summary["clusters"] and res[-1][0] == "host"


def _guard_db(path):
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord

    db = CorpusDB(path)
    db.init_db()
    attrs = dict(bvid="BVTEST", page=1, up_name="恬豆", pub_date="2026-12-01")
    meta = {"song_intervals": [{"sv_singers": ["恬豆"], "kind": "song", "custom": 1}], "other": 2}
    db.save_video_and_subtitles(VideoRecord(**attrs, subtitle_status="ok", extra_meta=meta), [
        SubtitleRow(**attrs, start_sec=i*3, end_sec=i*3+2, content=f"测试台词{i}") for i in range(3)])
    with db.session() as conn:
        conn.execute("UPDATE subtitles SET speaker_label='external', speaker_locked=1 WHERE start_sec=0")
    return db


def test_guard_cache_admin_and_unknown(tmp_path, monkeypatch):
    import numpy as np
    from sixiwanzi_corpus import voiceprint as vp
    from sixiwanzi_corpus.search import format_speaker_export_label

    db = _guard_db(tmp_path / "guard.db")
    assert format_speaker_export_label("unknown", "", "恬豆") == "未识别"
    svc = SearchService(db)
    assert svc.search(SearchQuery(q="测试台词", speaker_source="unknown"))["pagination"]["total"] == 2
    model = tmp_path / "model"
    model.write_bytes(b"test")
    monkeypatch.setattr(vp, "DEFAULT_MODEL_PATH", model)
    monkeypatch.setenv("ZJ_SV_CACHE_DIR", str(tmp_path))
    names, mat, owners = vp.build_member_prototype_matrix(vp.load_voiceprints()["members"])
    with db.session() as conn:
        rows = vp._part_rows(conn, "BVTEST", 1)
    path = vp._cache_path("BVTEST", 1)
    x = np.tile(mat[owners.index(names.index("恬豆"))], (3, 1))
    vp._write_cache(path, rows, _guard_features(x), vp._file_sha(model))
    with np.load(path) as data:
        assert data["X_fp16"].dtype == np.float16
    assert vp.rescore_part_from_cache(db, "BVTEST", 1)["changed"] == 2
    assert vp.rescore_part_from_cache(db, "BVTEST", 1)["changed"] == 0
    route = "/api/v1/admin/videos/BVTEST/1/voiceprint-override"
    client = TestClient(create_app(db_path=db.db_path, enable_admin=True))
    assert TestClient(create_app(db_path=db.db_path, enable_admin=False)).get(route).status_code == 404
    assert client.get(route).json()["voiceprint_override"] is None
    assert client.post(route, json={"confirmed_members": ["无效"]}).status_code == 422
    result = client.post(route, json={"excluded_members": ["恬豆"], "rescore": True}).json()
    assert result["rescored"] and result["rescore"]["changed"] == 2
    assert client.get(route).json()["voiceprint_override"]["excluded_members"] == ["恬豆"]
    from sixiwanzi_corpus.sync_delta import build_manifest, export_delta
    excluded_manifest = build_manifest(db)
    with monkeypatch.context() as patch:
        def fail_scene(*args, **kwargs):
            raise RuntimeError("scene failed")
        patch.setattr(vp, "refresh_part_group_scene_tag", fail_scene)
        with pytest.raises(RuntimeError, match="scene failed"):
            vp.set_voiceprint_override(db, "BVTEST", 1, clear=True, rescore=True)
    assert vp.get_voiceprint_override(db, "BVTEST", 1)["excluded_members"] == ["恬豆"]
    with db.session() as conn:
        assert conn.execute("SELECT count(*) FROM subtitles WHERE speaker_label='host'").fetchone()[0] == 0
    assert client.post(route, json={"clear": True, "rescore": True}).json()["rescore"]["changed"] == 2
    assert export_delta(db, excluded_manifest, tmp_path / "clear.gz", voiceprint_only=True)["parts_changed"] == 1
    meta = json.loads(db.get_video("BVTEST")["extra_meta"])
    assert "voiceprint_override" not in meta and meta["other"] == 2
    assert meta["song_intervals"] == [{"sv_singers": ["恬豆"], "kind": "song", "custom": 1}]
    with db.session() as conn:
        assert tuple(conn.execute("SELECT speaker_locked,speaker_label,speaker_sim FROM subtitles WHERE start_sec=0").fetchone()) == (1, "external", None)
        conn.execute("UPDATE subtitles SET end_sec=1.9 WHERE start_sec=0")
    with pytest.raises(vp.VoiceprintCacheMiss):
        vp.rescore_part_from_cache(db, "BVTEST", 1)
    assert "cache_miss" in client.post(route, json={"disable_guest": True, "rescore": True}).json()


def test_guard_voiceprint_only_delta(tmp_path):
    import gzip
    from sixiwanzi_corpus.sync_delta import apply_delta, build_manifest, export_delta

    local, cloud = [_guard_db(tmp_path / f"{n}.db") for n in ("local", "cloud")]
    with local.session() as conn:
        conn.execute("UPDATE subtitles SET speaker_label='host',speaker_name='恬豆',speaker_sim=.7")
        conn.execute("UPDATE videos SET voiceprint_status='done'")
    with cloud.session() as conn:
        conn.execute("CREATE TRIGGER forbid_delete BEFORE DELETE ON subtitles BEGIN SELECT RAISE(ABORT,'delete'); END")
        conn.execute("CREATE TRIGGER forbid_fts BEFORE UPDATE OF content_fts ON subtitles BEGIN SELECT RAISE(ABORT,'fts'); END")
        before = conn.execute("SELECT * FROM subtitles_fts_data ORDER BY id").fetchall()
    path = tmp_path / "vp.json.gz"
    export_delta(local, build_manifest(cloud), path, voiceprint_only=True)
    payload = json.loads(gzip.decompress(path.read_bytes()))
    assert payload["mode"] == "voiceprint_only" and "测试台词" not in str(payload)
    assert len(payload["parts"][0]["subtitles"][0]) == 7
    res = apply_delta(cloud, path)
    assert res["parts_applied"] == 1 and res["subtitles_updated"] == 2 and res["subtitles_inserted"] == 0
    with cloud.session() as conn:
        assert before == conn.execute("SELECT * FROM subtitles_fts_data ORDER BY id").fetchall()
        assert [r[0] for r in conn.execute("SELECT speaker_label FROM subtitles ORDER BY id")] == ["external", "host", "host"]
        conn.execute("UPDATE subtitles SET content='已改', speaker_sim=.3 WHERE start_sec=3")
    res = apply_delta(cloud, path)
    assert res["parts_skipped_mismatch"] == 1 and res["mismatched_parts"] == ["BVTEST#1"]
    with cloud.session() as conn:
        assert conn.execute("SELECT speaker_sim FROM subtitles WHERE start_sec=3").fetchone()[0] == .3


def test_guard_solo_smoothing_requires_two_disjoint_direct_neighbors():
    import numpy as np
    from sixiwanzi_corpus.voiceprint_guard import decide

    x = np.array([[1., 0., 0.], [.44, 0., np.sqrt(1 - .44**2)], [1., 0., 0.]])
    t = np.array([0., 2.1, 3.2])
    end = np.array([2., 3.1, 5.2])
    args = (_guard_features(x), t, end, "A", ["A", "B"], np.eye(3)[[0, 0, 1, 1]], [0, 0, 1, 1], {})
    assert decide(*args, {})[0][1][0] == "host"
    assert decide(*args, {"force_solo": False})[0][1][0] == "external"
    t[1] = 1.9
    assert decide(*args, {})[0][1][0] == "external"
    t[1] = 2.1
    t[2] = 3.9
    assert decide(*args, {})[0][1][0] == "external"


def test_guard_strategy_f_short_smoothing_and_legacy_cache_compat(tmp_path, monkeypatch):
    import numpy as np
    from sixiwanzi_corpus import voiceprint as vp
    from sixiwanzi_corpus.voiceprint_guard import decide

    # 7 条纯单播时间轴：索引 3 为 0.32s 短句（score=0.40），双侧强锚点间距 1.2s/1.1s，周边 >=4 条 >=1s 主播句
    x = np.tile([1.0, 0.0, 0.0], (7, 1))
    x[3] = [0.40, 0.0, np.sqrt(1 - 0.40**2)]
    t = np.array([0.0, 3.0, 6.0, 9.2, 10.62, 13.5, 16.5])
    end = np.array([2.0, 5.0, 8.0, 9.52, 12.62, 15.5, 18.5])
    p = np.eye(3)[[0, 0, 1, 1]]
    f = _guard_features(x)
    res, info = decide(f, t, end, "A", ["A", "B"], p, [0, 0, 1, 1], {}, {})
    assert res[3][0] == "host" and res[3][2] == "A" and info["short_smoothed"] == 1

    # 非纯单播时绝不触发方案 F
    res_ns, info_ns = decide(f, t, end, "A", ["A", "B"], p, [0, 0, 1, 1], {}, {"force_solo": False})
    assert res_ns[3][0] == "external" and info_ns["short_smoothed"] == 0

    # 音量 p90 < 0.01 或周边出现 >=1.5s 外部声源时不触发
    f_low = _guard_features(x)
    f_low["p90"][3] = 0.005
    assert decide(f_low, t, end, "A", ["A", "B"], p, [0, 0, 1, 1], {}, {})[0][3][0] == "external"

    x_comp = x.copy()
    x_comp[0] = [0.0, 0.0, 1.0]  # 5 句窗口内存在 2s 长 external
    assert decide(_guard_features(x_comp), t, end, "A", ["A", "B"], p, [0, 0, 1, 1], {}, {})[0][3][0] == "external"

    # 分数低于 0.38 或间隔 >1.5s 不触发
    x_low = x.copy()
    x_low[3] = [0.35, 0.0, np.sqrt(1 - 0.35**2)]
    assert decide(_guard_features(x_low), t, end, "A", ["A", "B"], p, [0, 0, 1, 1], {}, {})[0][3][0] == "external"
    t_far = t.copy()
    t_far[4] = 11.2  # gap_r = 1.68s > 1.5s
    assert decide(f, t_far, end, "A", ["A", "B"], p, [0, 0, 1, 1], {}, {})[0][3][0] == "external"

    # 兼容读取历史 v2_campplus 缓存且不篡改其 feature_version 元数据
    db = _guard_db(tmp_path / "compat.db")
    model = tmp_path / "model"
    model.write_bytes(b"test")
    monkeypatch.setattr(vp, "DEFAULT_MODEL_PATH", model)
    monkeypatch.setenv("ZJ_SV_CACHE_DIR", str(tmp_path))
    names, mat, owners = vp.build_member_prototype_matrix(vp.load_voiceprints()["members"])
    with db.session() as conn:
        rows = vp._part_rows(conn, "BVTEST", 1)
    path = vp._cache_path("BVTEST", 1)
    vec = np.tile(mat[owners.index(names.index("恬豆"))], (3, 1))
    vp._write_cache(path, rows, _guard_features(vec), vp._file_sha(model))
    meta_path = path.with_suffix(".json")
    info_json = json.loads(meta_path.read_text(encoding="utf-8"))
    assert info_json["feature_version"] == "v2_1_campplus"
    info_json["feature_version"] = "v2_campplus"
    meta_path.write_text(json.dumps(info_json), encoding="utf-8")
    r_cache = vp.rescore_part_from_cache(db, "BVTEST", 1)
    assert r_cache["changed"] == 2
    saved_meta = json.loads(db.get_video("BVTEST")["extra_meta"])
    assert saved_meta["voiceprint"]["feature_version"] == "v2_campplus"


def test_list_voiceprint_targets_upgrade_v2_resumable(tmp_path: Path):
    import json
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.voiceprint import list_voiceprint_targets

    db = CorpusDB(tmp_path / "upv2.db")
    db.init_db()
    for bvid, vp_status, meta in [
        ("BV1LEG00001", "done", "{}"),
        ("BV1V2OK0002", "done", json.dumps({"voiceprint": {"version": 2, "strategy": "Guard"}})),
        ("BV1NONE0003", "none", "{}"),
    ]:
        db.save_video_and_subtitles(
            VideoRecord(
                bvid=bvid,
                page=1,
                up_name="恬豆",
                title=bvid,
                pub_date="2026-12-20",
                subtitle_status="ok",
                extra_meta=meta,
            ),
            [SubtitleRow(up_name="恬豆", bvid=bvid, page=1, pub_date="2026-12-20", start_sec=1.0, end_sec=3.0, content="你好")],
        )
        with db.session() as conn:
            conn.execute("UPDATE videos SET voiceprint_status=? WHERE bvid=?", (vp_status, bvid))

    legacy_only = [t["bvid"] for t in list_voiceprint_targets(db, upgrade_v2=True, limit=0)]
    assert set(legacy_only) == {"BV1LEG00001", "BV1NONE0003"}
    assert "BV1V2OK0002" not in legacy_only
    normal_only = [t["bvid"] for t in list_voiceprint_targets(db, limit=0)]
    assert normal_only == ["BV1NONE0003"]


def test_search_and_sessions_escape_like_wildcards_and_guard_broad_symbol_queries(
    tmp_path: Path, monkeypatch
) -> None:
    """验证 LIKE 通配符(%/_)严格转义、/sessions 联想不发生通配符膨胀，以及宽范围纯符号检索快速返回 HTTP 400."""
    from fastapi.testclient import TestClient

    from backend.app import create_app
    from sixiwanzi_corpus import search as search_mod
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord
    from sixiwanzi_corpus.sessions import rebuild_live_sessions

    db_file = tmp_path / "like_guard.db"
    db = CorpusDB(db_file)
    db.init_db()
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1SYMB00001",
            page=1,
            up_name="又一",
            title="【直播回放】普通场次 2026年12月20日21点场",
            part_title="P1",
            pub_date="2026-12-20",
            duration_sec=600,
            subtitle_status="ok",
        ),
        [
            SubtitleRow(up_name="又一", bvid="BV1SYMB00001", page=1, pub_date="2026-12-20", start_sec=1.0, end_sec=2.0, content="嗯。"),
            SubtitleRow(up_name="又一", bvid="BV1SYMB00001", page=1, pub_date="2026-12-20", start_sec=3.0, end_sec=4.0, content="电量100%满格"),
            SubtitleRow(up_name="又一", bvid="BV1SYMB00001", page=1, pub_date="2026-12-20", start_sec=5.0, end_sec=6.0, content="文件名a_b测试"),
            SubtitleRow(up_name="又一", bvid="BV1SYMB00001", page=1, pub_date="2026-12-20", start_sec=7.0, end_sec=8.0, content="真的吗！？"),
        ],
    )
    db.save_video_and_subtitles(
        VideoRecord(
            bvid="BV1SYMB00002",
            page=1,
            up_name="沐霂",
            title="【直播回放】进度100%_测试 2026年12月21日20点场",
            part_title="P1",
            pub_date="2026-12-21",
            duration_sec=600,
            subtitle_status="ok",
        ),
        [
            SubtitleRow(up_name="沐霂", bvid="BV1SYMB00002", page=1, pub_date="2026-12-21", start_sec=1.0, end_sec=2.0, content="普通台词"),
        ],
    )
    rebuild_live_sessions(db)

    client = TestClient(create_app(db_path=db_file, enable_admin=False))

    # 1. /api/v1/sessions 中 % 与 _ 只能按字面匹配，不能通配全部场次
    for sym in ("%", "_"):
        resp = client.get("/api/v1/sessions", params={"q": sym})
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1
        assert body["items"][0]["session_title"] == "进度100%_测试"

    # 2. 单视频/小范围检索下 %、_、！？ 按字面精确命中，不发生通配符膨胀
    r_pct = client.get("/api/v1/search", params={"q": "%", "bvid": "BV1SYMB00001"})
    assert r_pct.status_code == 200
    assert [it["content"] for it in r_pct.json()["items"]] == ["电量100%满格"]

    r_under = client.get("/api/v1/search", params={"q": "_", "bvid": "BV1SYMB00001"})
    assert r_under.status_code == 200
    assert [it["content"] for it in r_under.json()["items"]] == ["文件名a_b测试"]

    r_punct = client.get("/api/v1/search", params={"q": "！？", "bvid": "BV1SYMB00001"})
    assert r_punct.status_code == 200
    assert [it["content"] for it in r_punct.json()["items"]] == ["真的吗！？"]

    # 上下文窗口 matched_ids 同样严格按字面匹配
    r_ctx = client.get("/api/v1/videos/BV1SYMB00001/subtitles", params={"page": 1, "q": "%"})
    assert r_ctx.status_code == 200
    ctx_data = r_ctx.json()
    matched_set = set(ctx_data["matched_ids"])
    assert [it["content"] for it in ctx_data["items"] if it["id"] in matched_set] == ["电量100%满格"]

    # 3. 超过 _PART_LIMIT 的宽范围纯符号查询必须快速拒绝并返回 HTTP 400（避免全表扫 504）
    monkeypatch.setattr(search_mod, "_PART_LIMIT", 1)
    for path, params in (
        ("/api/v1/search", {"q": "%"}),
        ("/api/v1/search/grouped", {"q": "！？"}),
        ("/api/v1/search/export", {"q": "_"}),
    ):
        resp = client.get(path, params=params)
        assert resp.status_code == 400
        assert "中文、英文或数字" in resp.json()["detail"]

    # 即使全局受限，限定单 BV 后依然允许安全字面检索与导出
    r_scoped = client.get("/api/v1/search", params={"q": "%", "bvid": "BV1SYMB00001"})
    assert r_scoped.status_code == 200
    assert r_scoped.json()["totals"]["lines"] == 1
    r_exp = client.get("/api/v1/search/export", params={"q": "%", "bvid": "BV1SYMB00001"})
    assert r_exp.status_code == 200
    assert len(r_exp.content.decode("utf-8-sig").splitlines()) == 2


def test_repair_chopped_tails_scan_apply_fts_guards_and_rollback(tmp_path: Path) -> None:
    """验证存量高精度残尾修复：四分支识别、人工锁/校对历史保护、FTS5 整词恢复与无损回滚."""
    import importlib.util
    from sixiwanzi_corpus.db import SubtitleRow, VideoRecord

    spec = importlib.util.spec_from_file_location(
        "repair_chopped_tails",
        Path(__file__).resolve().parent.parent / "scripts" / "repair_chopped_tails.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    db = CorpusDB(tmp_path / "chop.db")
    db.init_db()
    vid = VideoRecord(
        bvid="BV1CHOP00001",
        page=1,
        up_name="又一",
        pub_date="2026-12-21",
        title="测试截断修复",
        subtitle_status="ok",
        voiceprint_status="done",
        scene_type="solo",
    )
    rows = [
        # P 分支：忘 | 了。 (gap=2.40s, dur=0.25s)
        SubtitleRow("又一", "BV1CHOP00001", 1, "2026-12-21", 10.00, 12.72, "我想着我要发预约，然后就忘",
                    scene_type="solo", speaker_label="host", speaker_name="又一", speaker_sim=0.71),
        SubtitleRow("又一", "BV1CHOP00001", 1, "2026-12-21", 15.12, 15.37, "了。",
                    scene_type="solo", speaker_label="external", speaker_name="", speaker_sim=0.39),
        # D 分支：棒棒 | 糖。 (gap=1.68s, dur=0.25s)
        SubtitleRow("又一", "BV1CHOP00001", 1, "2026-12-21", 30.00, 32.56, "棒棒糖别吃了，小孩不能吃棒棒",
                    scene_type="solo", speaker_label="host", speaker_name="又一", speaker_sim=0.66),
        SubtitleRow("又一", "BV1CHOP00001", 1, "2026-12-21", 34.24, 34.49, "糖。",
                    scene_type="solo", speaker_label="external", speaker_name="", speaker_sim=0.16),
        # 被锁定：必须跳过
        SubtitleRow("又一", "BV1CHOP00001", 1, "2026-12-21", 50.00, 52.00, "这条有人工锁定的句子不能忘",
                    scene_type="solo", speaker_label="host", speaker_name="又一", speaker_sim=0.72, content_locked=1),
        SubtitleRow("又一", "BV1CHOP00001", 1, "2026-12-21", 53.60, 53.85, "了。",
                    scene_type="solo", speaker_label="external", speaker_name="", speaker_sim=0.25),
        # 有 subtitle_edits 校对历史：即使未锁也必须跳过
        SubtitleRow("又一", "BV1CHOP00001", 1, "2026-12-21", 70.00, 72.00, "这条曾经人工编辑过也不能忘",
                    scene_type="solo", speaker_label="host", speaker_name="又一", speaker_sim=0.72),
        SubtitleRow("又一", "BV1CHOP00001", 1, "2026-12-21", 73.60, 73.85, "了。",
                    scene_type="solo", speaker_label="external", speaker_name="", speaker_sim=0.25),
    ]
    db.save_video_and_subtitles(vid, rows)
    with db.session() as conn:
        conn.execute("UPDATE subtitles SET created_at = '2026-12-21T10:00:00Z'")
        conn.execute("UPDATE subtitles SET content_locked = 1 WHERE content = '这条有人工锁定的句子不能忘'")
        edited_id = conn.execute(
            "SELECT id FROM subtitles WHERE content = '这条曾经人工编辑过也不能忘'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO subtitle_edits (subtitle_id, bvid, page, start_sec, end_sec, edit_type) "
            "VALUES (?, 'BV1CHOP00001', 1, 70.0, 72.0, 'text')",
            (edited_id,),
        )

    scan = mod.scan_chopped_tail_candidates(db.db_path, ngram_sample_mod=1)
    assert scan["total_candidates"] == 2
    assert scan["by_bucket"] == {"P_func1": 1, "D_repeat": 1}

    # 合并前 FTS5 搜不到「忘了」和「吃棒棒糖」
    svc = SearchService(db)
    assert svc.search(SearchQuery(q="然后就忘了"))["pagination"]["total"] == 0
    assert svc.search(SearchQuery(q="吃棒棒糖"))["pagination"]["total"] == 0

    backup = tmp_path / "backup.json"
    res = mod.apply_chopped_tail_merges(db, scan["candidates"], backup_path=backup)
    assert res["merged"] == 2 and res["parts_updated"] == 1 and backup.exists()
    assert db.get_video("BV1CHOP00001", 1)["line_count"] == 6

    # 合并后 FTS5 完整命中且保留 host 声纹
    hit1 = svc.search(SearchQuery(q="然后就忘了"))["items"]
    hit2 = svc.search(SearchQuery(q="吃棒棒糖"))["items"]
    assert len(hit1) == 1 and hit1[0]["speaker_label"] == "host" and hit1[0]["end_sec"] == 15.37
    assert len(hit2) == 1 and hit2[0]["speaker_label"] == "host" and hit2[0]["end_sec"] == 34.49

    # 无损回滚恢复全部原行与 FTS5
    rb = mod.rollback_chopped_tail_merges(db, backup)
    assert rb["restored"] == 2 and rb["parts_restored"] == 1
    assert db.get_video("BV1CHOP00001", 1)["line_count"] == 8
    assert svc.search(SearchQuery(q="然后就忘了"))["pagination"]["total"] == 0

