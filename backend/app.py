"""FastAPI 后端主入口：严格区分「公网只读部署模式」与「本地运维调试模式」.

启动方式：
  - 本地开发与抓取运维（挂载 /api/v1/* + /api/v1/admin/* + /debug）：
      python run.py serve
      或 uvicorn backend.app:local_app --host 127.0.0.1 --port 8000

  - 云端公网只读部署（仅挂载 /api/v1/*，零写操作、零管理接口、零调试页面）：
      uvicorn backend.app:public_app --host 0.0.0.0 --port 8000
      或设置环境变量 ZJ_ENABLE_ADMIN=0 后启动 uvicorn backend.app:app
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from functools import lru_cache
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from sixiwanzi_corpus import __version__ as CORPUS_VERSION
from sixiwanzi_corpus.config import PROJECT_ROOT, load_config
from sixiwanzi_corpus.db import CorpusDB
from sixiwanzi_corpus.search import SearchQueryError, SearchService, SearchTimeoutError
from sixiwanzi_corpus.search_index import read_connection

from .routers.admin import build_admin_router
from .routers.public import build_public_router

DEBUG_CONSOLE_PATH = Path(__file__).resolve().parent / "debug_console.html"
FRONTEND_DIR = PROJECT_ROOT / "frontend"
CORE_ASSETS = {"styles.css": "text/css", "config.js": "text/javascript", "app.js": "text/javascript"}


@lru_cache(maxsize=12)
def _read_asset(path: Path, mtime_ns: int, size: int) -> tuple[str, bytes]:
    # 版本号和响应体共用同一份内容，避免发布期间把新文件按旧哈希长缓存。
    content = path.read_bytes()
    return hashlib.sha256(content).hexdigest()[:16], content


def _asset_snapshot(path: Path) -> tuple[str, bytes]:
    stat = path.stat()
    return _read_asset(path, stat.st_mtime_ns, stat.st_size)


def _make_asset_handler(path: Path):
    def serve_asset(request: Request) -> Response:
        if path.name not in CORE_ASSETS:
            return FileResponse(path)
        version, content = _asset_snapshot(path)
        policy = "public, max-age=31536000, immutable" if request.query_params.get("v") == version else "no-cache"
        headers = {"Cache-Control": policy, "ETag": f'"{version}"'}
        if request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=304, headers=headers)
        return Response(content, media_type=CORE_ASSETS[path.name], headers=headers)

    return serve_asset


class _PublicDB(CorpusDB):
    """统计接口也复用检索的只读连接，避免普通连接建库或切换 WAL。"""

    def connect(self, *, check_same_thread: bool = True) -> sqlite3.Connection:
        return read_connection(self.db_path)

    def validate(self) -> None:
        required = {"videos", "subtitles", "subtitles_fts", "live_sessions", "session_video_segments"}
        if not self.db_path.is_file():
            raise RuntimeError(f"公网只读数据库不存在，请检查 ZJ_DB_PATH：{self.db_path}")
        try:
            with closing(self.connect()) as conn:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.Error as exc:
            raise RuntimeError(f"无法读取公网数据库 {self.db_path}：{exc}") from exc
        missing = required - tables
        if missing:
            raise RuntimeError(f"公网只读数据库 {self.db_path} 缺少核心表：{', '.join(sorted(missing))}")


def _parse_cors_origins() -> list[str]:
    raw = os.getenv("ZJ_CORS_ORIGINS", "*").strip()
    if not raw or raw == "*":
        return ["*"]
    return [o.strip() for o in raw.split(",") if o.strip()]


def create_app(
    db_path: Optional[str | Path] = None,
    *,
    enable_admin: Optional[bool] = None,
    rules_path: Optional[str | Path] = None,
) -> FastAPI:
    if enable_admin is None:
        enable_admin = os.getenv("ZJ_ENABLE_ADMIN", "1").strip().lower() not in (
            "0",
            "false",
            "no",
        )

    cfg = load_config(db_path=db_path)
    if enable_admin:
        db = CorpusDB(cfg.db_path)
        db.init_db()
    else:
        db = _PublicDB(cfg.db_path)
        db.validate()
    search = SearchService(db)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        search.warmup()
        yield

    app = FastAPI(
        lifespan=lifespan,
        title="四禧丸子直播语料库 - Backend API",
        version=CORPUS_VERSION,
        description=(
            "前后端分离架构后端服务（基于 RicojrH/zhijiang-database 改造）。"
            "公网部署时请使用 public_app（仅暴露 /api/v1/* 只读检索接口）；"
            "本地数据入库运维时启用 admin 路由（/api/v1/admin/*）与 /debug 调试台。"
        ),
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_parse_cors_origins(),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"] if enable_admin else ["GET", "OPTIONS"],
        allow_headers=["*"],
    )

    # 1. 公网只读检索 API（始终挂载）
    @app.exception_handler(SearchQueryError)
    def handle_search_query_error(_request: Request, exc: SearchQueryError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(SearchTimeoutError)
    def handle_search_timeout(_request: Request, exc: SearchTimeoutError) -> JSONResponse:
        return JSONResponse(status_code=504, content={"detail": str(exc)})

    app.include_router(build_public_router(db, cfg, search))

    # 2. 本地私有管理 API 与运维调试台（仅本地模式挂载，云端部署默认彻底关闭）
    if enable_admin:
        app.include_router(
            build_admin_router(db, rules_path=Path(rules_path) if rules_path else None)
        )

        @app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
        @app.get("/debug", response_class=HTMLResponse, include_in_schema=False)
        @app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
        def debug_console() -> str:
            return DEBUG_CONSOLE_PATH.read_text(encoding="utf-8")

    # 3. 公开前端静态站点挂载（单机部署时 / 直接提供面向公众的前端；若前后端分域部署，可设 ZJ_SERVE_FRONTEND=0）
    serve_frontend = os.getenv("ZJ_SERVE_FRONTEND", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    index_html = FRONTEND_DIR / "index.html"
    if serve_frontend and index_html.exists():
        @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
        def public_frontend() -> HTMLResponse:
            html = index_html.read_text(encoding="utf-8")
            for name in CORE_ASSETS:
                version, _ = _asset_snapshot(index_html.parent / name)
                html = html.replace(f'"{name}"', f'"{name}?v={version}"')
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

        for asset_name in (
            *CORE_ASSETS,
            "favicon.svg",
            "favicon.ico",
            "apple-touch-icon.png",
        ):
            asset_file = FRONTEND_DIR / asset_name
            if asset_file.exists():
                app.add_api_route(
                    f"/{asset_name}",
                    _make_asset_handler(asset_file),
                    methods=["GET", "HEAD"],
                    include_in_schema=False,
                )

        images_dir = FRONTEND_DIR / "images"
        if images_dir.exists():
            app.mount("/images", StaticFiles(directory=str(images_dir)), name="frontend_images")

        app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR)), name="frontend_assets")
    else:
        @app.get("/", include_in_schema=False)
        def public_root() -> dict[str, str]:
            return {
                "service": "sixiwanzi-subtitle-backend",
                "mode": "public_read_only" if not enable_admin else "local_admin",
                "docs": "/docs",
                "health": "/api/v1/health",
            }

    return app


def __getattr__(name: str) -> FastAPI:
    """仅构造 Uvicorn 请求的入口，普通导入不触碰数据库。"""
    modes = {"public_app": False, "local_app": True, "app": None}
    if name not in modes:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    instance = create_app(enable_admin=modes[name])
    globals()[name] = instance
    return instance
