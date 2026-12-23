# Frontend（独立公开前端目录）

本目录为纯静态公开检索前端（日系画报极简风 · 浅色纸白 / 深灰暗黑双模式），可直接由 FastAPI 托管（`ZJ_SERVE_FRONTEND=1`）或独立部署至 Cloudflare Pages / Vercel / Nginx。

## 静态目录结构

- `index.html`：三层交互主页面（首页首屏搜索 + 主播横幅 + 最近直播 / 检索结果页与全场时间轴 / 上下文卡拉OK字幕与 B 站视频对照弹窗 + 筛选、使用说明、关于与致谢弹窗）
- `styles.css`：完整样式与明暗双主题变量
- `app.js`：零依赖原生 JS 交互与后端只读 API 对接
- `config.js`：前后端分离部署配置（`API_BASE`、`FULL_DB_DOWNLOAD_URL`、`FEEDBACK_VIDEO_URL` 及署名链接）
- `images/`：已压缩优化的 WebP 视觉资源（Logo、背景、四位成员立绘与 Q 版头像）

## 对接后端只读 API 契约（`backend/routers/public.py`）

云端部署后端时，使用只读实例启动：

```bash
uvicorn backend.app:public_app --host 0.0.0.0 --port 8000
```

前端仅请求以下 **纯只读 JSON / CSV 接口**（完整 OpenAPI Schema 见后端 `/docs` 与 `/openapi.json`）：

| 方法 | 路径 | 用途 |
| :--- | :--- | :--- |
| `GET` | `/api/v1/health` | 健康检查 |
| `GET` | `/api/v1/members` | 获取 4 位成员元数据与站点配置（含可选全库下载/反馈视频链接） |
| `GET` | `/api/v1/announcements` | 读取实时站点公告与更新动态 |
| `GET` | `/api/v1/stats` | 展示全库语料规模统计与各成员实时回放字幕条数 |
| `GET` | `/api/v1/sessions` | 获取首页「最近直播」卡片列表（支持按主播筛选） |
| `GET` | `/api/v1/sessions/catalog` | 获取全量可见场次轻量目录（供筛选弹窗 0ms 本地联想） |
| `GET` | `/api/v1/sessions/{session_id}` | 获取单场直播元信息与可读分段列表（`P1/P2` 或 `17点场/19点场`） |
| `GET` | `/api/v1/search/grouped` | 默认「按场次聚合」检索（每场返回跨时段代表性命中样例，抽样按 `(bvid, page)` 索引直查） |
| `GET` | `/api/v1/search` | 「逐条」检索、单场展开更多命中与「全场时间轴」分 P 浏览（`session_id` 预解析为 `(bvid, page)` 复合索引直查 + 场内 `EXISTS` FTS5 探查） |
| `GET` | `/api/v1/search/export` | 流式导出当前筛选条件的完整字幕列表（UTF-8 BOM CSV） |
| `GET` | `/api/v1/videos/{bvid}/subtitles` | 读取单个分 P 完整字幕时间轴（供上下文视频对照弹窗使用） |

> 说明：`/api/v1/admin/*` 与 `/debug` / `/admin` 仅在本地运维模式开启，云端 `public_app` 下完全不存在，保证公网只读安全。
