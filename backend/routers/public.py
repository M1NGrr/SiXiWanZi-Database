"""公网只读检索 API（部署至云端对外开放时仅挂载本路由，无任何写操作或 Cookie 暴露）."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import StreamingResponse

from sixiwanzi_corpus.config import AppConfig, PROJECT_ROOT
from sixiwanzi_corpus.db import CorpusDB
from sixiwanzi_corpus.search import SearchQuery, SearchService


_SPEAKER_DESCRIPTION = (
    "all=全部，host=排除无关音轨（含未识别），host_verified=已识别主播（含混音，"
    "排除无关音轨与未识别片段），external=无关音轨，unknown=未识别"
)
_MEMBER_DESCRIPTION = "成员按回放归属筛选（含该主播直播间团播），团播单选仅团播，逗号分隔多选取并集"


def _load_announcements() -> List[Dict[str, Any]]:
    """实时读取 config/announcements.json 中的有效公告，改文件即刻生效无需重启服务."""
    env_path = os.getenv("ZJ_ANNOUNCEMENTS_PATH", "").strip()
    path = Path(env_path) if env_path else (PROJECT_ROOT / "config" / "announcements.json")
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = raw.get("items", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    active_items: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("active", True) is False:
            continue
        content = str(item.get("content", "")).strip()
        if not content:
            continue
        level = str(item.get("level", "info")).strip().lower()
        if level not in ("info", "change", "warn"):
            level = "info"
        active_items.append(
            {
                "id": str(item.get("id", "")).strip(),
                "tag": str(item.get("tag", "公告")).strip() or "公告",
                "level": level,
                "date": str(item.get("date", "")).strip(),
                "pinned": bool(item.get("pinned", False)),
                "content": content,
            }
        )
    # 置顶优先，同级按日期倒序
    pinned = sorted([x for x in active_items if x["pinned"]], key=lambda x: x["date"], reverse=True)
    normal = sorted([x for x in active_items if not x["pinned"]], key=lambda x: x["date"], reverse=True)
    return pinned + normal


def build_public_router(db: CorpusDB, cfg: AppConfig, search_svc: SearchService) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["Public Read-Only API"])

    @router.get("/health", summary="服务健康检查")
    def health() -> Dict[str, Any]:
        return {"status": "ok", "mode": "read_only_api"}

    @router.get("/members", summary="获取成员应援色、粉丝名与站点元数据（供前端渲染）")
    def list_members() -> Dict[str, Any]:
        return {
            "members": [
                {
                    "up_name": m.up_name,
                    "uid": m.uid,
                    "official_name": m.official_name,
                    "group": m.group,
                    "fan_name": m.fan_name,
                    "color": m.color,
                }
                for m in cfg.members
            ],
            "site": {
                "author_name": os.getenv("ZJ_AUTHOR_NAME", "番茄鸡蛋煮布丁"),
                "author_bilibili_url": os.getenv(
                    "ZJ_AUTHOR_BILI_URL", "https://space.bilibili.com/5304668"
                ),
                "github_url": os.getenv(
                    "ZJ_GITHUB_URL", "https://github.com/M1NGrr/SiXiWanZi-Database-Test"
                ),
                "feedback_video_url": os.getenv("ZJ_FEEDBACK_VIDEO_URL", ""),
                "upstream_author_name": "没品人类之一",
                "upstream_author_url": "https://space.bilibili.com/396896138",
                "upstream_repo_url": "https://github.com/RicojrH/zhijiang-database",
            },
        }

    @router.get("/announcements", summary="站点公告与更新动态（实时读取 config/announcements.json）")
    def announcements(response: Response) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return {"items": _load_announcements()}

    @router.get("/stats", summary="语料库公开统计信息（实时读取数据库，禁止缓存）")
    def stats(response: Response) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        raw = db.get_stats()
        # 公网统计不暴露服务器本地磁盘绝对路径
        return {
            "db_size_mb": raw["db_size_mb"],
            "video_parts_total": raw["video_parts_total"],
            "video_parts_ok": raw["video_parts_ok"],
            "subtitles_total": raw["subtitles_total"],
            "subtitles_visible": raw["subtitles_visible"],
            "date_min": raw["date_min"],
            "date_max": raw["date_max"],
            "latest_updated_at": raw.get("latest_updated_at"),
            "latest_video": raw.get("latest_video"),
            "announcements": _load_announcements(),
            "by_up": raw["by_up"],
            "group_parts": raw.get("group_parts", 0),
            "group_lines": raw.get("group_lines", 0),
        }

    @router.get("/search", summary="关键词检索 AI 字幕语料")
    def search(
        q: str = Query(default="", description="检索关键词（空格分隔多词 AND）"),
        up_name: Optional[str] = Query(
            default=None, description=_MEMBER_DESCRIPTION
        ),
        scene_type: Optional[str] = Query(
            default=None,
            pattern="^(all|solo|group)$",
            description="直播形式筛选：all=全部，solo=仅单播（不含团播），group=仅团播（≥2位成员同场）",
        ),
        date_from: Optional[str] = Query(default=None, description="起始开播日 YYYY-MM-DD"),
        date_to: Optional[str] = Query(default=None, description="截止开播日 YYYY-MM-DD"),
        bvid: Optional[str] = Query(default=None, description="限定单个 BV 号"),
        session_id: Optional[str] = Query(default=None, description="限定单个直播场次 session_id"),
        part_page: Optional[int] = Query(default=None, ge=1, description="限定分 P 编号（配合 bvid 使用）"),
        context_lines: int = Query(default=0, ge=0, le=10, description="附带前后上下文字幕条数"),
        fuzzy: bool = Query(
            default=True,
            description="开启同音/别称/Tier 3 歧义词模糊扩展（如搜 四禧丸子 同时命中 四喜丸子，搜 小沐标 同时命中 小目标）",
        ),
        host_only: bool = Query(
            default=False,
            description="兼容参数，等价于 speaker_source=host，保留未识别",
        ),
        speaker_source: Optional[str] = Query(
            default=None,
            pattern="^(all|host|host_verified|external|unknown)$",
            description=_SPEAKER_DESCRIPTION,
        ),
        sort: str = Query(default="date_desc", pattern="^(date_desc|date_asc|relevance|hits_desc)$"),
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> Dict[str, Any]:
        up_list = [x.strip() for x in up_name.split(",") if x.strip()] if up_name else None
        req = SearchQuery(
            q=q,
            up_names=up_list,
            scene_type=scene_type,
            date_from=date_from,
            date_to=date_to,
            bvid=bvid,
            session_id=session_id,
            part_page=part_page,
            include_hidden=False,  # 公网接口始终只返回 is_visible=1
            host_only=host_only,
            speaker_source=speaker_source,
            fuzzy=fuzzy,
            context_lines=context_lines,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        return search_svc.search(req)

    @router.get("/search/grouped", summary="按直播场次聚合检索字幕（每场返回代表性命中样例）")
    def search_grouped(
        q: str = Query(default="", description="检索关键词（空格分隔多词 AND）"),
        up_name: Optional[str] = Query(
            default=None, description=_MEMBER_DESCRIPTION
        ),
        scene_type: Optional[str] = Query(
            default=None, pattern="^(all|solo|group)$"
        ),
        date_from: Optional[str] = Query(default=None, description="起始开播日 YYYY-MM-DD"),
        date_to: Optional[str] = Query(default=None, description="截止开播日 YYYY-MM-DD"),
        bvid: Optional[str] = Query(default=None, description="限定单个 BV 号"),
        session_id: Optional[str] = Query(default=None, description="限定单个直播场次 session_id"),
        part_page: Optional[int] = Query(default=None, ge=1),
        fuzzy: bool = Query(default=True),
        host_only: bool = Query(default=False),
        speaker_source: Optional[str] = Query(
            default=None, pattern="^(all|host|host_verified|external|unknown)$", description=_SPEAKER_DESCRIPTION
        ),
        sort: str = Query(default="date_desc", pattern="^(date_desc|date_asc|hits_desc)$"),
        sample_size: int = Query(default=3, ge=1, le=10),
        limit: int = Query(default=10, ge=1, le=50),
        offset: int = Query(default=0, ge=0),
    ) -> Dict[str, Any]:
        up_list = [x.strip() for x in up_name.split(",") if x.strip()] if up_name else None
        req = SearchQuery(
            q=q,
            up_names=up_list,
            scene_type=scene_type,
            date_from=date_from,
            date_to=date_to,
            bvid=bvid,
            session_id=session_id,
            part_page=part_page,
            include_hidden=False,
            host_only=host_only,
            speaker_source=speaker_source,
            fuzzy=fuzzy,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        return search_svc.search_grouped(req, sample_size=sample_size)

    @router.get("/search/export", summary="流式导出当前检索条件的完整字幕列表（UTF-8 BOM CSV）")
    def export_search_csv(
        q: str = Query(default=""),
        up_name: Optional[str] = Query(default=None, description=_MEMBER_DESCRIPTION),
        scene_type: Optional[str] = Query(default=None, pattern="^(all|solo|group)$"),
        date_from: Optional[str] = Query(default=None, description="起始开播日 YYYY-MM-DD"),
        date_to: Optional[str] = Query(default=None, description="截止开播日 YYYY-MM-DD"),
        bvid: Optional[str] = Query(default=None),
        session_id: Optional[str] = Query(default=None),
        part_page: Optional[int] = Query(default=None, ge=1),
        fuzzy: bool = Query(default=True),
        host_only: bool = Query(default=False),
        speaker_source: Optional[str] = Query(
            default=None, pattern="^(all|host|host_verified|external|unknown)$", description=_SPEAKER_DESCRIPTION
        ),
        sort: str = Query(default="date_desc", pattern="^(date_desc|date_asc|relevance|hits_desc)$"),
        label: Optional[str] = Query(default=None, max_length=64),
    ) -> StreamingResponse:
        if not (q and q.strip()) and not (session_id and session_id.strip()) and not (bvid and bvid.strip()):
            raise HTTPException(
                status_code=400,
                detail="为避免全库宽泛导出，请先输入关键词或选定单场直播后再导出 CSV。",
            )
        up_list = [x.strip() for x in up_name.split(",") if x.strip()] if up_name else None
        req = SearchQuery(
            q=q,
            up_names=up_list,
            scene_type=scene_type,
            date_from=date_from,
            date_to=date_to,
            bvid=bvid,
            session_id=session_id,
            part_page=part_page,
            include_hidden=False,
            host_only=host_only,
            speaker_source=speaker_source,
            fuzzy=fuzzy,
            sort=sort,
        )
        max_rows = 2000
        total, truncated, gen = search_svc.export_csv_chunks(req, max_rows=max_rows)
        raw_label = (label or q or session_id or (up_name or "") or "全部").strip()
        safe_label = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw_label)[:48] or "全部"
        exported_n = min(total, max_rows)
        filename = f"四禧丸子字幕_{safe_label}_{exported_n}条.csv"
        ascii_fallback = f"sixiwanzi_subtitles_{exported_n}.csv"
        headers = {
            "Content-Disposition": (
                f'attachment; filename="{ascii_fallback}"; '
                f"filename*=UTF-8''{quote(filename)}"
            ),
            "X-Export-Total": str(total),
            "X-Export-Count": str(exported_n),
            "X-Export-Truncated": "1" if truncated else "0",
            "Access-Control-Expose-Headers": "X-Export-Total, X-Export-Count, X-Export-Truncated, Content-Disposition",
            "Cache-Control": "no-store",
        }
        return StreamingResponse(gen, media_type="text/csv; charset=utf-8", headers=headers)

    @router.get("/sessions", summary="按开播时间浏览已收录直播场次（供首页「最近直播」与场次搜索）")
    def list_sessions(
        up_name: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        scene_type: Optional[str] = Query(default=None, pattern="^(solo|group)$"),
        limit: int = Query(default=32, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> Dict[str, Any]:
        return search_svc.list_sessions(
            up_name=up_name,
            q=q,
            scene_type=scene_type,
            limit=limit,
            offset=offset,
        )

    @router.get("/sessions/catalog", summary="全量可见直播场次的轻量目录（供前端筛选弹窗 0ms 联想）")
    def session_catalog(response: Response) -> Dict[str, Any]:
        response.headers["Cache-Control"] = "public, max-age=120"
        return search_svc.get_session_catalog()

    @router.get("/sessions/{session_id}", summary="获取单场直播元信息与全部分段列表")
    def session_detail(session_id: str) -> Dict[str, Any]:
        detail = search_svc.get_session_detail(session_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"未找到直播场次: {session_id}")
        return detail

    @router.get("/videos", summary="浏览已收录直播回放分 P 列表")
    def list_videos(
        up_name: Optional[str] = None,
        status: Optional[str] = Query(default="ok", description="默认仅展示已入库字幕的分 P"),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> Dict[str, Any]:
        return search_svc.list_videos(
            up_name=up_name,
            status=status or None,
            include_hidden=False,
            limit=limit,
            offset=offset,
        )

    @router.get("/videos/{bvid}/subtitles", summary="按时间窗口读取某场直播的连续上下文字幕")
    def video_subtitles(
        bvid: str,
        page: int = Query(default=1, ge=1),
        start_sec: Optional[float] = Query(default=None, ge=0.0),
        end_sec: Optional[float] = Query(default=None, ge=0.0),
        limit: int = Query(default=200, ge=1, le=15000),
        q: str = "",
        fuzzy: bool = True,
        host_only: bool = False,
        speaker_source: Optional[str] = Query(
            default=None, pattern="^(all|host|host_verified|external|unknown)$",
            description=_SPEAKER_DESCRIPTION,
        ),
    ) -> Dict[str, Any]:
        window = search_svc.get_subtitle_window(
            bvid=bvid,
            page=page,
            start_sec=start_sec,
            end_sec=end_sec,
            limit=limit,
            q=q,
            fuzzy=fuzzy,
            host_only=host_only,
            speaker_source=speaker_source,
        )

        if window is None:
            raise HTTPException(status_code=404, detail="未找到该视频分 P")
        return window

    return router
