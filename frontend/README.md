# Frontend（独立公开前端目录）

本目录为纯静态公开检索前端（日系画报极简风 · 浅色纸白 / 深灰暗黑双模式），可直接由 FastAPI 托管（`ZJ_SERVE_FRONTEND=1`）或独立部署至 Cloudflare Pages / Vercel / Nginx。

## 发布与缓存

FastAPI 托管时，首页 `/` 返回 `Cache-Control: no-cache`。服务只在响应中给 `styles.css`、`config.js` 和 `app.js` 添加 `?v=<文件 SHA-256 前 16 位>`，无需手改版本号。仅当前版本可缓存一年，缺少版本或版本过期时需重新校验。反向代理应保留查询参数和源站缓存头，缓存键应包含查询参数。

直接打开或独立托管本目录时，原始 HTML 仍使用相对路径。独立站点应为 HTML 和上述三个未版本化文件配置 `Cache-Control: no-cache`。

## 静态目录结构

- `index.html`：三层交互主页面（首页首屏搜索 + 主播横幅 + 最近直播 / 检索结果页与全场时间轴 / 上下文卡拉OK字幕与 B 站视频对照弹窗 + 筛选、使用说明、关于与致谢弹窗）
- `styles.css`：完整样式、明暗双主题与精致画报流 v2 视觉动效（微纸纹、双层纸卡阴影与微抬升、112° 斜向翻页主题过渡、抽纸活页弹窗、分段滑块、骨架屏与逐项展开、声波指示器）
- `app.js`：零依赖原生 JS 交互与后端只读 API 对接
- `config.js`：前后端分离部署配置（`API_BASE`、`FEEDBACK_VIDEO_URL` 及署名链接）
- `favicon.svg` / `favicon.ico` / `apple-touch-icon.png`：四禧丸子四色丸子印章站点图标（矢量 SVG、多尺寸 ICO 与 iOS 主屏图标）
- `images/`：已压缩优化的 WebP 视觉资源（Logo、背景、四位成员立绘与 Q 版头像）

## 对接后端只读 API 契约（`backend/routers/public.py`）

云端部署后端时，设置 `ZJ_ENABLE_ADMIN=0` 并用只读实例启动。请先核对 `ZJ_DB_PATH` 指向已有 SQLite 文件。启动时会以 `mode=ro` 和 `PRAGMA query_only=ON` 检查视频、字幕、全文索引与场次映射五张核心表，缺文件或缺表会停止启动。本地可用 `.\.venv\Scripts\python.exe run.py serve --public-only` 验证。

```bash
uvicorn backend.app:public_app --host 0.0.0.0 --port 8000
```

前端仅请求以下 **纯只读 JSON / CSV 接口**（完整 OpenAPI Schema 见后端 `/docs` 与 `/openapi.json`）：

| 方法 | 路径 | 用途 |
| :--- | :--- | :--- |
| `GET` | `/api/v1/health` | 健康检查 |
| `GET` | `/api/v1/members` | 获取 4 位成员元数据与站点配置（含可选反馈视频链接） |
| `GET` | `/api/v1/announcements` | 读取实时站点公告与更新动态 |
| `GET` | `/api/v1/stats` | 展示全库语料规模统计与各成员实时回放字幕条数 |
| `GET` | `/api/v1/sessions` | 获取首页「最近直播」卡片列表（支持按主播筛选） |
| `GET` | `/api/v1/sessions/catalog` | 获取全量可见场次轻量目录，筛选联想与主搜索标题匹配复用同一份浏览器缓存 |
| `GET` | `/api/v1/sessions/{session_id}` | 获取单场直播元信息与可读分段列表（`P1/P2` 或 `17点场/19点场`） |
| `GET` | `/api/v1/search/grouped` | 默认「按场次聚合」检索（每场返回跨时段代表性命中样例，抽样按 `(bvid, page)` 索引直查） |
| `GET` | `/api/v1/search` | 逐条检索、展开场次命中与全场时间轴，支持 `session_id` 与 `bvid`、`part_page` 组合限定分段 |
| `GET` | `/api/v1/search/export` | 按相同筛选条件流式导出 UTF-8 BOM CSV（须含关键词或单场/单 BV，否则 400；单次最多 2,000 条，云端 Nginx 开启 `text/csv` Gzip 并按 IP 限流 `10r/m`）。响应头 `X-Export-Total`、`X-Export-Count`、`X-Export-Truncated` 分别表示总命中、导出条数与是否截断 |
| `GET` | `/api/v1/videos/{bvid}/subtitles` | 读取分 P 的可见字幕；支持可选 `q`、`fuzzy`、`speaker_source` / `host_only` 参数，在同一事务内返回与检索接口完全同口径的 `matched_ids`。隐藏或不存在的分 P 返回 404 |

> 说明：`/api/v1/admin/*` 与 `/debug` / `/admin` 仅在本地运维模式开启，云端 `public_app` 下完全不存在，保证公网只读安全。

## 检索与交互约定

- **首页与标题匹配**　首页搜索框下方的「四禧丸子」「羞死了」「宝宝」可一键试搜。未锁定单场时，关键词按空白分词，在本地场次目录中同时匹配标题、日期、主播名和团播标记，沿用成员与开播日期筛选。字幕零命中也可看到匹配场次，默认展示前 5 场，其余可展开。点标题卡片会清空关键词并进入整场时间轴。
- **分享搜索**　结果页链接以 `#results` 结尾，省略默认值。关键词 `q`、逗号分隔成员 `up`、开播日期 `from` / `to`、场次 `session`、从 0 开始的场次分段索引 `part`、逐条视图 `view=flat`、声音来源 `source=host_verified|external`、排序 `sort=date_asc|hits_desc|relevance`、关闭扩展 `fuzzy=0`、页码 `page>1` 可从地址栏还原。站内返回额外保留历史快照中的展开状态与视口位置，回首页清除检索参数。
- **复制这句**　复制 `?session=<sid>&bvid=<bv>&p=<page>&t=<sec>&line=<id>#results`、标题、分 P、时间戳、发言人、台词和可用的 B 站原片链接。`p` 是从 1 开始的原视频分 P 号。`pinIndex` 只随打开、点选和上一条 / 下一条改变，自动计时仅更新高亮。新窗口按 ID 打开上下文，重分句后按秒数就近定位并提示。隐藏或已失效分 P 会显示不可用提示。浏览器禁止自动复制时可手动复制选中的文本。
- **CSV 范围**　输入关键词或锁定单场且有命中时，按钮显示「导出全部 N 条 (CSV)」或「导出前 2,000 条 (CSV)」。按当前排序从第一条开始，悬停可查总数。可在项目根目录执行 `node tests/frontend_behavior.cjs` 验证上述交互。
- **开播日与场次**　逐条、聚合、展开和 CSV 共用分 P 元数据。日期按 `COALESCE(NULLIF(ls.live_date, ''), v.pub_date)`，成员与团播分类优先用场次的 `up_name` 和 `scene_type`。跨 BV 同场只计一次，同 BV 多场分开计数。未映射分 P 按 BV 回退。首页成员数取 `by_up[].visible_lines`。
- **检索范围与只读内存索引**　单场、单 BV 或至多 32 个分 P 时，按分 P 的字幕 ID 范围检索并复核归属。宽范围低频词（≤ 10,000 条）直接复用命中明细；高频词利用 FastAPI `lifespan` 后台分层预热的进程级只读索引（`search_index.py`：第一层分 P 范围 + 第二层 64 KiB 分块 1-byte 声音与可见性索引，长存活只读监视连接按 `PRAGMA data_version` 自动热失效与回退），仅扫描 `subtitles_fts`（含 `bm25` 相关度有界堆排序）做双指针归并，彻底消除全库高频词随机回表；只读回表仅针对当前页所需分 P。CSV 导出支持 `date_desc / date_asc / relevance / hits_desc`（按「命中最多」导出严格按页面场次顺序、场内按时间顺序截取前 2,000 条）。
- **成员**　成员按回放归属筛选（含该主播直播间团播）。单选「团播」只看团播，多选取并集。四位成员与团播五项全选时，提交与历史恢复均归一为 `selected = []`，不发送 `up_name`。
- **声音来源**　「全部 / 已识别主播 / 待确认」分别对应 `all / host_verified / external`。已识别主播含 `host` 和 `mixed`，排除待确认与未识别片段。兼容参数 `speaker_source=host` 仍保留未识别。前端展示与 CSV 导出中，`external` 显示「待确认」，`unknown` 显示「未识别」，均配透明圆点。
- **时间轴、上下文与返回定位**　「全部」的「从首段播放 ↗」指向第一段，切换分段后使用该段的 `video_url`。上下文弹窗「仅匹配」直接消费后端 `matched_ids`（同时满足多词 AND、各自同音 OR 与当前声音来源，无关键词指定声音来源时同样可用），「全部」始终保留完整上下文。B 站嵌入播放器无法可靠同步暂停状态：桌面端默认自动播放并计时，暂停视频时点「暂停字幕计时」冻结时钟、高亮与外链时间，恢复时点「继续字幕计时」；手机/触屏端（`hover: none` + `pointer: coarse` 或移动 UA）因系统禁止跨域有声自动播放，默认以 `autoplay=0` 载入且字幕计时保持暂停，待点播视频后点「启动字幕计时」同步滚动，点击任意台词可重新校准。从按场次列表展开后进入单场再返回时，通过 `history.state.restore` 并发分批（每批 `<= 200`）恢复已展开条数并按锚点对齐视口位置。
- **失败恢复、纯符号防护与超时熔断**　检索开始即清除上次结果与导出反馈，保留视图及声音来源切换。聚合失败可重试或改用逐条视图；切换视图时「命中最多」与「相关度」重置为时间倒序。`/api/v1/sessions` 与字幕回退 `LIKE` 均按 `ESCAPE '!'` 严格转义 `%` / `_` 通配符；超出小范围（`> 32` 分 P）的纯标点/纯符号查询（无中文、英文或数字词元）直接返回 HTTP `400` 引导缩小范围（前端展示「清空关键词」提示），避免无索引全表扫描超时。后端为所有只读 SQLite 查询附加 `set_progress_handler` 超时中断（默认普通检索 `ZJ_SEARCH_TIMEOUT_SEC=15` 秒、CSV 导出 `ZJ_EXPORT_TIMEOUT_SEC=45` 秒，设为 `0` 关闭），超时立即终止底层查询并返回 HTTP `504` JSON 提示，防止慢请求在网关断开后持续占用 CPU。

## 视觉与动效设计约定（精致画报流 v2）

后续调整前端样式或动效时请保持以下已敲定的视觉基准：

- **版心与留白**：桌面端统一使用 `--edge: clamp(24px, 5.5vw, 110px)` 与 `--content-max: 1440px`（`#landing`、`footer` 与 `.sheet` 同宽居中，1440/1512 屏约占 89%，1920 宽屏居中 75%）；移动端 `<760px` / `<540px` 保持 `16px` / `12px` 紧凑边距。
- **材质与层次**：底层叠极轻 SVG 细纸纹（`body::before`），首屏框、主播横幅、最近直播卡、结果场次卡、工具栏与弹窗统一采用双层偏置纸卡阴影（`--sheet-back` + `--elev-shadow`）与轻量悬停抬升；结果页吸顶栏 `#dock` 使用半透明磨砂毛玻璃；关键词 `<mark>` 使用杂志荧光笔质感。
- **页面、主题与弹窗过渡**：明暗切换采用 `112deg` 斜向杂志翻页 View Transition（与成员横幅斜切角一致）；四个 `<dialog>` 统一带顶部四色书签彩条与抽纸打开 / 上收关闭动效（关闭 `#contextModal` 立即执行 `stopPlayback()`）；所有动效在 `prefers-reduced-motion: reduce` 下自动退化为无动画即时切换。
- **加载、滑块与声波反馈**：首页「最近直播」与结果页分段控件内置 `.seg-ink` 滑动墨色指示块；检索加载使用双层纸卡骨架屏，结果返回与「展开更多」按错峰节奏逐项展开（`history.state.restore` 返航恢复时跳过展开动画以保零锚点偏移）；上下文 `#cueList` 带上下柔边渐隐与当前句 3 柱动态声波（随字幕计时运行/暂停即时律动或静止）；首屏底部宽屏展示实时语料计数（`<860px` 隐藏避让 `SCROLL`）。
- **成员横幅抗频闪边界**：`#roster .member` 悬停**不加**全宽反扫光条与跨间隙兄弟卡压暗，仅保留平稳微抬升、阴影加深、左侧色条伸展与轻度立绘微视差，防止在四张横幅间快速划过时产生闪动。
- **站点图标**：`favicon.svg`、`favicon.ico`（16/32/48px）与 `apple-touch-icon.png`（180×180）统一采用四色丸子 + 中央四角星暖纸墨框印章设计，并由 `backend/app.py` 挂载在根路径。
