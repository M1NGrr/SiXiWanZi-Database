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
| `GET` | `/api/v1/search` | 逐条检索、展开场次命中与全场时间轴，支持 `session_id` 与 `bvid`、`part_page` 组合限定分段 |
| `GET` | `/api/v1/search/export` | 按相同筛选条件流式导出 UTF-8 BOM CSV，最多 50,000 条。响应头 `X-Export-Total`、`X-Export-Count`、`X-Export-Truncated` 分别表示总命中、导出条数与是否截断 |
| `GET` | `/api/v1/videos/{bvid}/subtitles` | 读取分 P 的可见字幕。隐藏或不存在的分 P 返回 404 |

> 说明：`/api/v1/admin/*` 与 `/debug` / `/admin` 仅在本地运维模式开启，云端 `public_app` 下完全不存在，保证公网只读安全。

## 检索与交互约定

- **开播日与场次**　逐条、聚合、展开和 CSV 共用分 P 元数据。日期按 `COALESCE(NULLIF(ls.live_date, ''), v.pub_date)`，成员与团播分类优先用场次的 `up_name` 和 `scene_type`。跨 BV 同场只计一次，同 BV 多场分开计数。未映射分 P 按 BV 回退。首页成员数取 `by_up[].visible_lines`。
- **检索范围**　单场、单 BV 或至多 32 个分 P 时，用复合索引查每个分 P 的最小和最大字幕 ID，限定 FTS5 的 `rowid` 范围，再复核 BV 和页码。宽范围检索从 FTS5 命中汇总。按日期或命中数排序时，至多复用 10,000 条命中明细，超出后只重读当前页所需分 P。相关度排序按 BM25 取所需排名。
- **成员**　成员按回放归属筛选（含该主播直播间团播）。单选「团播」只看团播，多选取并集。四位成员与团播五项全选时，提交与历史恢复均归一为 `selected = []`，不发送 `up_name`。
- **声音来源**　「全部 / 已识别主播 / 无关音轨」分别对应 `all / host_verified / external`。已识别主播含 `host` 和 `mixed`，排除无关音轨与未识别片段。兼容参数 `speaker_source=host` 仍保留未识别。标签 `unknown` 统一显示「未识别」和透明圆点。
- **时间轴与上下文**　「全部」的「从首段播放 ↗」指向第一段，切换分段后使用该段的 `video_url`。B 站嵌入播放器无法可靠同步暂停状态。暂停视频时点「暂停字幕计时」，冻结时钟、高亮和外链时间，恢复时点「继续字幕计时」。点击任意台词可重新校准。
- **失败恢复与超时熔断**　检索开始即清除上次结果与导出反馈，保留视图及声音来源切换。聚合失败可重试或改用逐条视图。切换视图时「命中最多」与「相关度」重置为时间倒序。后端为所有只读 SQLite 查询附加 `set_progress_handler` 超时中断（默认普通检索 `ZJ_SEARCH_TIMEOUT_SEC=15` 秒、CSV 导出 `ZJ_EXPORT_TIMEOUT_SEC=45` 秒，设为 `0` 关闭），超时立即终止底层查询并返回 HTTP `504` JSON 提示，防止慢请求在网关断开后持续占用 CPU。
