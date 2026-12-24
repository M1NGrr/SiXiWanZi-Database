# 本地增量、转录与纠错运维速查表（OPS Cheatsheet）

> **维护约定（自动同步更新）**：凡在本仓库新增、修改或删除任何本地运维脚本、增量同步逻辑、转录/声纹/纠错脚本、CLI 子命令或定时任务参数时，**必须同步更新本文件**，确保文档与当前主线代码保持一致。  
> **声纹与分句专项核对基线**：2026-12-23 · Guard v2（含纯单播 `<=0.6s` 方案 F 短句平滑 + `_safe_slice` V2 短句有界扩展 `v2_1_campplus` 兼容读取历史 `v2_campplus` 缓存）、零下载缓存重判 `scripts/rescore_guard_cache.py`、分句器 `qwen_segmenter.py` 句内局部停顿保护与存量残尾修复 `scripts/repair_chopped_tails.py` 见 5.4 与 5.7。
> **后台校对台核对基线**：2026-12-23 · `/admin`（`/debug`）已合并为统一「字幕检索与校对」3 模式（`改字幕 / 分句`、`改声纹`、`已锁定统览`）并支持 `speaker_name` / `speaker_mismatch` / `lock_filter` 组合筛选，见 6.3。
> **公开前端核对基线**：2026-12-24 · 精致画报流 v2 视觉与动效升级已合入公开前端（微纸纹、双层纸卡悬浮阴影、居中画报留白宽度 `<=1440px` / `5.5vw`、112° 斜向主题过渡、抽纸式活页弹窗进出、滑动分段指示块、骨架屏与结果逐项缓进展开、立绘平稳微视差、上下文实时声波指示及四色丸子印章站点图标 `favicon.svg`/`favicon.ico`/`apple-touch-icon.png`）；已核对逐条、聚合、全场时间轴与 CSV（最多 2,000 条，支持 `hits_desc` 按命中最多场次顺序导出）的开播日、场次归属和可见性；FTS5 按检索范围分流，并在 FastAPI `lifespan` 后台分层预热只读内存索引（`sixiwanzi_corpus/search_index.py`：分 P `rowid` 范围 + 64 KiB 分块 1-byte 声音与可见性索引，`PRAGMA data_version` 监视连接热失效），覆盖常规排序与 `relevance`（BM25 有界堆），消除全库高频词随机回表超时；全链路 SQL `LIKE` 通配符（`%`/`_`）已使用 `ESCAPE '!'` 严格转义，宽范围纯标点/纯符号查询快速返回 HTTP `400` 引导缩小范围（单场/单 BV/小范围保留字面检索）；为只读检索挂载 SQLite `set_progress_handler` 超时熔断（默认 `ZJ_SEARCH_TIMEOUT_SEC=15`、`ZJ_EXPORT_TIMEOUT_SEC=45`）；上下文窗口接口由后端同口径返回 `matched_ids`（多词 AND + 声音来源），触屏/移动端默认 `autoplay=0` 且暂停字幕计时防空跑（桌面端保持现状），站内返回完整恢复展开条数与视口锚点。见 6.3 与 `frontend/README.md`。
> **最后核对基线**：`main` @ `2026-12-23`（已完成仓库冗余/退役/测试残留代码清理：移除退役 v1 声纹校准与旧版迁徙脚本 `calibrate_voiceprint.py` / `upgrade_voiceprints.py`、旧版 v1 声纹分类与死代码、生产 CLI 测试子命令 `seed-demo`、`sync_to_cloud.ps1` 旧直写主库分支与 `run_qwen3_correction.ps1` 退役 `-Shards` 多进程分支；涵盖正式域名 HTTPS、云端启停开关 `sixiwanzi-site`、多源增量同步框架、全局直播场次映射索引、单视频补录分 P 级两层查重、AST 歌曲区间持久化与 L1/L2/L2.5 歌单挖掘工具链、Guard v2 声纹与三层画报风公开前端）  
> **运行环境前提**：
> - 所有命令默认在项目根目录 `C:\Users\M1NG\.t3\projects\project` 的 **Windows PowerShell 5.1** 中执行（命令串联用 `;`，**不使用 `&&` / `||`**）。
> - **双虚拟环境严格隔离**：
>   - **主环境 `.venv\Scripts\python.exe`**（Python 3.13 + CUDA 12 `onnxruntime-gpu`）：用于 `run.py` 全部子命令、CAM++ 声纹打分与缓存重判、词表纠错与错词挖掘、隔离缓存库、FastAPI 服务及 `pytest`。
>   - **Qwen3-ASR 隔离环境 `.venv-qwen-asr\Scripts\python.exe`**（Python 3.12 + CUDA 12.8 `torch` + `qwen-asr`）：用于直接运行 `scripts\qwen3_backfill.py` 与 `scripts\clean_corpus_songs.py`（运行前必须设置 `$env:PYTORCH_CUDA_ALLOC_CONF = "garbage_collection_threshold:0.6,max_split_size_mb:64"`；通过 `auto_sync.ps1` / `run_qwen3_correction.ps1` / `backfill-video` 调用时会自动设置）。

---

## 一、核心脚本与模块总览

| 分类 | 模块 / 脚本位置 | 核心作用 | 使用环境 | 是否写主库 | 是否占 GPU |
| :--- | :--- | :--- | :---: | :---: | :---: |
| **定时增量** | `scripts/manage_auto_sync_task.ps1` | 管理 Windows 定时任务 `SiXiWanZi-AutoSync`（安装 / 改时间 / 查状态含云同步配置 / 立即触发 / 暂停 / 卸载） | PowerShell | 否 | 否 |
| **定时增量** | `scripts/auto_sync.ps1` | 四阶段定时自动同步主脚本（单实例锁 + 多源增量交叉校验与冷静期裁决 + 隔离缓存库 + 桌面提醒 + 自动清理暂停标记 + 阶段 4 云端差量热同步；支持 `-OfficialOnly` 退回纯官方模式） | 自动切换双环境 | 仅完工分 P 原子合入 | 有新任务时占 GPU |
| **定时增量** | `scripts/pause_auto_sync.ps1` | 一键临时暂停自动同步（同时写入 `PAUSE_AUTO_SYNC` / `PAUSE_QWEN3` / `PAUSE_SV` / `PAUSE_SONG`，当前分 P 落库即退） | PowerShell | 否 | 释放 GPU |
| **多源裁决与 OSS 桥** | `sixiwanzi_corpus/multi_source.py` + `sixiwanzi_corpus/oss_bridge.py` | 多源增量检测（官方 4 人 + `@小海獭kiku` + `@愉光Omega` + `@丸子弹幕版录播机` + 云主机自录 OSS）、三方完整度交叉验证、冷静期观察池（缓存库 `ms_events`/`ms_candidates`）、OSS `.hold` 加解锁与云主机内网零占盘流式抽音频 | `.venv` | 否（仅写缓存库） | 否 |
| **缓存库** | `sixiwanzi_corpus/incremental_staging.py` | 隔离缓存库引擎（`stage [--mode multi|official]` 多源/官方发现登记 / `events` 查观察池 / `status` 查队列 / `commit` 严格门禁原子合入主库并清理 OSS 本地共享 WAV） | `.venv` | 仅 `commit` 原子写入 | 否 |
| **主动补录** | `sixiwanzi_corpus/manual_backfill.py`（`run.py backfill-video`） | 主动补录单个视频（支持民间录播、**分 P 级两层查重** + 独立暂存库 `data/manual_backfill_staging.db` 隔离转录、仅入库无重复分 P 裁决、声纹、纠错与原子合入） | `.venv`（内调 Qwen） | 通过查重后原子合入 | 是（除非 `--register-only` / `--precheck-only`） |
| **转录流水线** | `scripts/run_qwen3_correction.ps1` | 主库手动一键转录与收口流水线（Qwen3-ASR → 5-Prototype 声纹 → v1.3 纠错 → FTS5 优化） | 自动切换双环境 | 是 | 是 |
| **转录引擎** | `scripts/qwen3_backfill.py` + `sixiwanzi_corpus/qwen_segmenter.py` + `sixiwanzi_corpus/song_filter.py` | Qwen3-ASR-1.7B + 向量化 VAD + AST 纯音乐/歌曲段预过滤 + ForcedAligner-0.6B GPU 转录引擎 | `.venv-qwen-asr` | 是 | 是 |
| **歌曲清洗** | `scripts/clean_corpus_songs.py` | 存量语料库 AST 纯音乐幻觉与歌曲歌词批量物理清洗（支持断点续跑、`PAUSE_SONG` 优雅暂停与 `content_locked=1` 保护） | `.venv-qwen-asr` | 是 | 是 |
| **歌曲挖掘** | `scripts/extract_song_candidates.py` | 双轨只读歌曲区间挖掘（新增量优先直读 `videos.extra_meta.song_intervals`，存量自动回退字幕空洞 + `song_clean.log`），导出前后报幕与空降链接 | `.venv` | 否（纯只读） | 否 |
| **歌曲定名 L1/L2/L2.5** | `scripts/enrich_songs_l1_comments.py` / `scripts/l2_song_batcher.py` / `scripts/l25_zbackup_lyrics.py` | 漏斗 L1（B 站评论时间轴）、L2（紧凑分片子 Agent 报幕推理）与 L2.5（Z 盘清洗前冷备原始歌词 + 声纹真唱/播歌区分）及回写原表格 | `.venv` | 否（纯只读） | 否 |
| **声纹与团播打标** | `sixiwanzi_corpus/voiceprint.py` + `sixiwanzi_corpus/voiceprint_guard.py` + `scripts/rescore_guard_cache.py`（`run.py score-voiceprints` / `set-voiceprint-override` / `enroll-voiceprint` / `tag-group-streams`） | Guard v2 开放集 CAM++ GPU 声纹打分（含 `<0.4s` 有界扩展 `v2_1_campplus`、纯单播 `<=0.6s` 方案 F 短句平滑、25% 块外正锚点、仅单人外部场 Guest 竞争、FP16 缓存重判 `--from-cache` 与零下载批量重判 `rescore_guard_cache.py`）、场次人工覆盖、声纹模板提取与单播/团播分类 | `.venv` | 是 | 打分占 GPU；缓存重判/重算团播零 GPU |
| **存量残尾修复** | `scripts/repair_chopped_tails.py` | 高精度离线修复 2026-11-29 分句器停顿预切 Bug 造成的拦腰截断残尾（四分支规则 + 跳过人工锁/校对历史 + JSON 无损回滚快照） | `.venv` | 仅 `--apply` / `--rollback` | 否 |
| **纠错规则** | `config/correction_rules.json` + `sixiwanzi_corpus/normalizer.py`（`run.py normalize-corpus`） | v1.3 三层专有名词纠错引擎（FTS5 探针秒级扫描全库、跳过人工锁定行 `content_locked=1`） | `.venv` | 是（`--dry-run` 只读） | 否 |
| **错词挖掘/巡检** | `scripts/mine_correction_rules.py` | 全库 SQLite 只读同音错词挖掘 + 人工校对历史（`subtitle_edits`）AI 错词巡检打包（`--ai-audit`） | `.venv` | 否（纯只读） | 否 |
| **场次映射** | `sixiwanzi_corpus/sessions.py`（`run.py rebuild-sessions` / `assign-session`） | 全局直播场次映射索引（`live_sessions` + `session_video_segments` + 扁平只读视图 `v_session_manifest`），支持跨 BV 同场归档、单 BV 拆多场、增量自动归类、人工加锁与差量热同步上云 | `.venv` | 是（`--dry-run` 只读） | 否 |
| **统一 CLI** | `sixiwanzi_corpus/cli.py`（`run.py`） | 全功能 CLI 入口（登录、元信息抓取、声纹、场次映射、纠错、索引优化、检索、可见性、本地 Web/校对台） | `.venv` | 视子命令 | 仅声纹/补录 |
| **公开前端与只读 API** | `frontend/`（含 `images/*.webp`）+ `backend/routers/public.py` + `sixiwanzi_corpus/search.py` + `sixiwanzi_corpus/search_index.py` | 三层日系画报风公开检索站（浅色/深色双模式、按场次聚合 `/search/grouped`、全量场次目录 `/sessions/catalog`、单场分段 `/sessions/{id}`、场次元数据与进程级两层只读内存索引 + 分 P rowid 范围检索、流式导出 `/search/export` CSV 限 2,000 条/禁空搜宽泛导出/云端 Nginx Gzip + `10r/m` 限流、上下文同口径 `matched_ids` 与视频对照弹窗） | `.venv` / 静态托管 | 否（严格只读） | 否 |
| **云端同步** | `scripts/sync_to_cloud.ps1` / `scripts/deploy_code_only.ps1` | 本地主库纯差量热同步上云（已接入 `auto_sync.ps1` 阶段 4，支持 `-ChunkParts 200` / `-NonInteractive`；`-SyncOnly` 保留兼容开关）/ 仅发布代码与公告 | `.venv` / SSH | 本地只读 + 云端热写 | 否 |
| **云端开关** | 云主机 `/usr/local/bin/sixiwanzi-site` | 一键切换云端 Nginx 公网 HTTPS 开放（`open`）、防爬闭站（`close`，80 断连 `444` / 443 拒绝 TLS 握手，不影响 SSH 同步）与状态查询（`status`） | 云端 SSH | 否 | 否 |

---

## 二、日常定时自动同步（主力机制 · 隔离缓存库）

默认已注册 Windows 计划任务 **`SiXiWanZi-AutoSync`**：每晚 **`21:00`（UTC+8）** 隐藏黑框触发，若关机错过则下次开机登录后自动补跑（`StartWhenAvailable = True`）。

### 执行内容说明
1. **阶段 1（零 GPU · 多源交叉校验）**：对比主库 `data\sixiwanzi_subtitles.db`（只读）与缓存库 `data\incremental_cache.db`，默认以 `--mode multi` 同时探测 **官方 4 位成员回放列表 > 三位民间 UP（`@小海獭kiku` 无弹幕合集 `priority=20`、`@愉光Omega` 无弹幕录播 `priority=22`、`@丸子弹幕版录播机` `priority=25`）> 云主机自录 OSS（`report.json` + `staging/live/`）**，并在缓存库 `ms_events`/`ms_candidates` 中做三方完整度交叉校验：
   - 官方已上架且相对基准完整（`>=93%` 或差值 `<=10 分钟`）：**当晚零延迟直通入队**（但若尚无 OSS `report.json` 且云主机仍在录制或上传该主播当日任务，自动暂缓一轮避免残缺官方抢跑；同时保留官方同 BV 追加分 P 自动发现）；
   - 官方暂缺或残缺：进入冷静期观察，至 **OSS 到期日（`completed_at + 3 天`）21:00**（无 OSS 场次满 48h）再做最终拍板，按 `官方 > 完整民间无弹幕 > 完整民间弹幕 > OSS` 择优入队（无具体成员归属的民间 `【四禧丸子】` 团播自动归属 `up_name='团播', scene_type='group'`）；
   - 仅当到期仍无完整 B 站源、需启用 OSS 兜底时：先严格核验 `report.json` 全部录制分段均在 OSS 且字节数一致（杜绝拉取半成品），写入 `staging/live/<主播名>/<日期>/.hold` 防 `23:59` 清理，严格遵守云主机「录制优先」（直播中自动保留 `.hold` 避让），空闲后经云主机免费内网流式抽 16kHz 轻量化音频回本机 `data\tmp_asr\oss_audio\` 缓存并立即释放 `.hold`，以合成 ID `OSS_<YYYYMMDD>_<成员代码>_<序号>` 走完整转录声纹链路（前端自动展示「自录纯字幕归档」无跳转链接）。
   - 若无新任务且缓存库无积压，顺手执行秒级零 GPU 云端差量检查（自动补同步当天 `/admin` 人工校对或手动补录）；若云端也已一致则**静默退出（不占 GPU、不弹通知）**。
   - 如需临时退回纯官方模式，可给 `auto_sync.ps1` 加 `-OfficialOnly`。
2. **阶段 2（占 GPU）**：弹出「正在占用 GPU」桌面通知，在缓存库内依次执行 `Qwen3-ASR-1.7B` 转录（内置 AST 歌曲/纯音乐前置过滤）→ `5-Prototype CAM++` 声纹打分 →（仅在异常漏网 `pending_song_parts > 0` 时条件触发 `clean_corpus_songs.py` 补洗，正常零耗时跳过）→ `v1.3` 专有名词纠错。
3. **阶段 3（原子合入 + 分 P 级 FTS5 重叠门禁）**：仅将彻底完工（`ok + asr-qwen3-1.7b + line_count>0 + voiceprint_status='done' + song_filter_status='done'`，以及无语音终态）的分 P 原子合入主库并做 `optimize-db`，同时清理缓存库已合入项与 OSS 本地缓存 WAV；若主库同成员 `±2` 天内已存在其他可见 BV，合入前自动逐 P 执行 FTS5 文本重合比对，**干净分 P 正常合入，高度重叠（`duplicate_hold`）或局部重叠（`partial_overlap_hold`）分 P 暂扣缓存库并自动计算建议裁剪区间与边界预览**，发桌面通知待运行 `run.py resolve-overlap` 一键裁决（`discard` 丢弃 / `commit` 保留两版 / `replace` 替换并软隐藏旧 BV / **`trim-merge` 裁掉重叠段字幕保留原时间戳并自动合并入同场 `live_session`**）。未完成/失败项保留在缓存库不污染主库。
4. **阶段 4（云端差量热同步，零停服）**：当本地存在 `.cloud_sync.env` 且配置了 `CLOUD_HOST`（且未传 `-SkipCloudSync`）时，自动非交互调用 `scripts\sync_to_cloud.ps1 -SyncOnly -NonInteractive`，通过 SSH 免密将本地主库新增或改动的分 P 打包热写入云端只读库（不中断公网访问）。完成后合并汇总结果弹出桌面通知。

### 常用命令（启动 / 状态 / 暂停 / 维护）

```powershell
# 【查看状态】查看定时任务状态（下次运行/上次结果）+ 隔离缓存库待处理队列
powershell -ExecutionPolicy Bypass -File scripts\manage_auto_sync_task.ps1 -Action status

# 【立即启动·后台】通过 Windows 计划任务立刻后台跑一次（隐藏黑框 + 桌面通知）
powershell -ExecutionPolicy Bypass -File scripts\manage_auto_sync_task.ps1 -Action run

# 【立即启动·前台】直接在当前终端执行并实时看输出（默认多源交叉校验模式；可加 -OfficialOnly 仅查官方 / -SkipCloudSync 仅同步本地）
powershell -ExecutionPolicy Bypass -File scripts\auto_sync.ps1 -Limit 10
powershell -ExecutionPolicy Bypass -File scripts\auto_sync.ps1 -Limit 10 -OfficialOnly
powershell -ExecutionPolicy Bypass -File scripts\auto_sync.ps1 -Limit 10 -SkipCloudSync

# 【仅干跑检查】只执行阶段 1 扫描并登记到缓存库，不占 GPU、不合入主库、不同步云端
powershell -ExecutionPolicy Bypass -File scripts\auto_sync.ps1 -DryRun

# 【测试桌面通知】发送一条测试 Toast 确认右下角通知正常
powershell -ExecutionPolicy Bypass -File scripts\auto_sync.ps1 -NotifyTest

# 【临时暂停·推荐】优雅暂停：当前正在处理的分 P 落库到缓存库后安全退出并释放 GPU
# 无需手动恢复，暂停标记会自动清理，未完成任务将在下次定时同步自动合并继续
powershell -ExecutionPolicy Bypass -File scripts\pause_auto_sync.ps1
# （等价命令）
powershell -ExecutionPolicy Bypass -File scripts\manage_auto_sync_task.ps1 -Action pause

# 【修改定时时间 / 重新安装任务】（24 小时制 HH:mm，默认 21:00；可选 -SkipCloudSync 关闭自动上云）
powershell -ExecutionPolicy Bypass -File scripts\manage_auto_sync_task.ps1 -Action install -Time 21:00 -Limit 10

# 【卸载定时任务】停用自动定时同步（不影响本地代码和数据库）
powershell -ExecutionPolicy Bypass -File scripts\manage_auto_sync_task.ps1 -Action uninstall
```

### 紧急强制中止（立刻杀进程释放 GPU）

> 优先使用上面的 `pause_auto_sync.ps1`（约 1~2 分钟优雅落库退出）；若急需秒级释放显存，由于所有中间态都在隔离缓存库中，强杀**不会损坏总转录库**（仅当前未落库的那个分 P 下次需重跑）：

```powershell
# 1. 停止计划任务并查看仍在运行的同步/转录/声纹进程 PID
Stop-ScheduledTask -TaskName "SiXiWanZi-AutoSync" -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'auto_sync|qwen3_backfill|run_qwen3_correction|score-voiceprints|backfill-video' } | Select-Object ProcessId, Name, CommandLine | Format-List

# 2. 按查到的 PID 强制结束（把 <PID> 替换为实际数字）
Stop-Process -Id <PID> -Force
```

---

## 三、隔离缓存库手动控制（`sixiwanzi_corpus/incremental_staging.py`）

用于排查积压、手动只跑缓存发现或手动触发原子合入（默认缓存库路径 `data\incremental_cache.db`）：

```powershell
# 查看缓存库队列统计（待转录 / 待声纹 / 待合入数量）
.\.venv\Scripts\python.exe -m sixiwanzi_corpus.incremental_staging status

# 查看多源增量观察池（冷静期事件、三方候选时长、裁决原因与 OSS .hold 状态；加 --all 含已结案）
.\.venv\Scripts\python.exe run.py sync-events
.\.venv\Scripts\python.exe run.py sync-events --all

# 仅执行阶段 1：默认多源扫描（官方>民间>OSS，主库零写入）；可加 --mode official / --no-community / --no-oss
.\.venv\Scripts\python.exe -m sixiwanzi_corpus.incremental_staging stage --mode multi --limit 10
.\.venv\Scripts\python.exe -m sixiwanzi_corpus.incremental_staging stage --mode official --limit 10

# 仅执行阶段 3：将缓存库中已彻底完工的分 P 原子合入主库并清理缓存库与 OSS 本地临时 WAV
.\.venv\Scripts\python.exe -m sixiwanzi_corpus.incremental_staging commit

# 裁决被分 P 级 FTS5 重叠门禁暂扣在缓存库的分 P：
#   trim-merge : 裁掉重叠段字幕（保留独有字幕原时间戳、记录 trimmed_overlap_intervals），合入主库并自动并入同场 live_session
#   discard    : 丢弃重复分 P | replace : 合入新版并软隐藏旧主库 BV | commit : 保留两版
.\.venv\Scripts\python.exe run.py resolve-overlap <BV或OSS_ID> trim-merge --pages 1
.\.venv\Scripts\python.exe run.py resolve-overlap <BV或OSS_ID> trim-merge --pages 1 --trim-range 00:00:00-01:00:04
.\.venv\Scripts\python.exe run.py resolve-overlap <BV或OSS_ID> discard --pages 3,4
.\.venv\Scripts\python.exe run.py resolve-overlap <BV或OSS_ID> replace
.\.venv\Scripts\python.exe run.py resolve-overlap <BV或OSS_ID> commit
```

---

## 四、单视频主动补录（民间录播 / 非官方回放列表 · 隔离暂存 + 两层查重）

- **代码位置**：`sixiwanzi_corpus/manual_backfill.py`（CLI：`run.py backfill-video`；本地后台 Web 入口：`http://127.0.0.1:8000/admin` →「抓取与运维」→「3. 单视频主动补录」；私有 API：`POST /api/v1/admin/videos/backfill/precheck`、`/backfill`、`/backfill/status`、`/backfill/resolve`，不在公开前端 `/` 外显）
- **作用与内容**：添加未进入官方「直播回放」列表的视频（含民间录播组投稿），默认**按 B 站投稿时间插入时间轴**，不影响定时增量机制（`data\incremental_cache.db`）与公网云端库完整性：
  1. **第一层（零 GPU 预检 · 含分 P 级跨午夜识别）**：`/admin` 点击「开始主动补录」会自动先调 `precheck`（CLI 可加 `--precheck-only`），基于同成员 + 投稿/标题/**各分 P 标题日期** `±2` 天窗口 + 整部/分 P 聚合时长差 + 标题相似度筛查主库疑似重复场次（可提前识别「跨午夜后半段分 P 与次日官方回放撞车」）；无嫌疑直接起跑，有嫌疑则展开警告卡人工确认。
  2. **第二层（独立暂存库 + 分 P 级 FTS5 查重门禁）**：完整补录在独立暂存库 `data\manual_backfill_staging.db` 中执行 `Qwen3-ASR-1.7B` 转录（`/admin` 带实时阶段进度条 `0%→100%`），在声纹打分前**按分 P 独立抽样**对主库执行 FTS5 文本与时间偏移一致性比对；只要任一分 P 高度重合即挂起拦截（主库零写入），展示「查重拦截报告卡」与重复/无重复分 P 拆分结果，供管理员选择 **仅入库无重复分 P（自动清理重复暂存，推荐）**、**放弃并清理暂存** 或 **免重跑转录全量强行入库**；未重合则自动继续 `5-Prototype` 声纹 → `v1.3` 词表纠错 → 单事务原子合入本地主库 → `FTS5` 优化（晚 21:00 自动差量热同步上云）。
- **暂停 / 中止**：前台执行时可用 `Ctrl+C` 中止，或在转录/声纹阶段分别创建 `data\tmp_asr\PAUSE_QWEN3` / `data\tmp_asr\PAUSE_SV` 优雅停止；未合入的中间结果仅停留在 `data\manual_backfill_staging.db`，绝不污染本地主库与云端。

```powershell
# 【标准一键补录】支持裸 BV 号或完整 B 站链接（民间录播必须用 --up 指定归属成员：沐霂 / 又一 / 恬豆 / 梨安）
.\.venv\Scripts\python.exe run.py backfill-video "https://www.bilibili.com/video/BV1xxxxxxxxx/" --up 沐霂 --note "民间录播补档"

# 【零 GPU 预检】仅检查元信息与主库同成员相近日期/时长场次（不占 GPU、不写库）
.\.venv\Scripts\python.exe run.py backfill-video BV1xxxxxxxxx --up 沐霂 --precheck-only

# 【裁决被 FTS5 查重拦截的暂存任务】放弃并清理暂存 / 仅入库无重复分 P（并清理其余重复暂存）/ 免重跑全量强行入库
.\.venv\Scripts\python.exe run.py backfill-video BV1xxxxxxxxx --resolve-staged discard
.\.venv\Scripts\python.exe run.py backfill-video BV1xxxxxxxxx --pages 1,2 --resolve-staged commit
.\.venv\Scripts\python.exe run.py backfill-video BV1xxxxxxxxx --resolve-staged commit

# 【仅登记不立刻占 GPU】直接登记为 pending，稍后交给 run_qwen3_correction.ps1 统一转录
.\.venv\Scripts\python.exe run.py backfill-video BV1xxxxxxxxx --up 沐霂 --register-only

# 【进阶选项】只补特定分 P / 手动覆写日期 / 跳过 FTS5 查重 / 强制重录已有分 P
.\.venv\Scripts\python.exe run.py backfill-video BV1xxxxxxxxx --up 沐霂 --pages 1,2 --pub-date 2026-11-23
.\.venv\Scripts\python.exe run.py backfill-video BV1xxxxxxxxx --up 沐霂 --skip-dedup
.\.venv\Scripts\python.exe run.py backfill-video BV1xxxxxxxxx --up 沐霂 --force
```

---

## 五、本地转录与声纹流水线（主库手动 / 专项重录）

当需要**直接对主库 `data\sixiwanzi_subtitles.db`** 执行手动追新、指定场次重录、单独补跑声纹或声纹模板校准时使用本节命令。

### 5.1 官方回放元信息登记与失败重试（`sixiwanzi_corpus/ingest.py` → `run.py`）

- **项目位置**：`sixiwanzi_corpus/ingest.py`（通过 `run.py` 调用，使用 `.venv`）
- **作用与内容**：仅抓取 B 站视频与分 P 元信息并在主库登记为 `pending`（**不拉取 B 站 `ai-zh` 字幕**，不占 GPU）；支持按总时长增长自动发现同 BV 追加的新分 P。
- **中止与续跑**：前台按 `Ctrl+C` 即安全退出，已登记场次均已提交 SQLite，重跑自动跳过已入库分 P。

```powershell
# 增量扫描 4 位成员最新回放列表（默认每人 5 场，推荐 --limit 10；传 0 为全量扫描）
.\.venv\Scripts\python.exe run.py ingest-up all --limit 10

# 仅扫描指定成员，或强制复检清单内所有 BV 的远端追加分 P（--check-new-parts）
.\.venv\Scripts\python.exe run.py ingest-up 沐霂 --limit 10 --check-new-parts

# 手动登记指定 BV 号（支持多个 BV；--pages 限制分 P；--force 强制重置为 pending）
.\.venv\Scripts\python.exe run.py ingest-bvid BV1xxxxxxxxx --check-new-parts

# 仅重试此前元信息抓取失败的 BV 号
.\.venv\Scripts\python.exe run.py retry-failed
```

### 5.2 主库一键转录与收口流水线（`scripts/run_qwen3_correction.ps1`）

- **项目位置**：`scripts/run_qwen3_correction.ps1`
- **作用与内容**：按顺序自动串联 4 个阶段，并实时写入 UTF-8 日志 `data\tmp_asr\qwen3_correction.log`：
  1. 用 `.venv-qwen-asr` 调用 `scripts/qwen3_backfill.py` 完成 GPU 转录（自动注入 `PYTORCH_CUDA_ALLOC_CONF`）；
  2. 用 `.venv` 调用 `run.py score-voiceprints --limit 0` 为所有新转录分 P 跑 5-Prototype 声纹打分；
  3. 用 `.venv` 调用 `run.py normalize-corpus` 执行 `v1.3` 专有名词纠错（跳过人工锁定行）；
  4. 用 `.venv` 调用 `run.py optimize-db` 压缩 FTS5 索引并截断 WAL。
- **核心参数**：`-Mode pending`（默认，仅转录新登记/未转录分 P）或 `all-non-qwen`（补齐库内所有非 Qwen3 分 P）；支持 `-Up`、`-Year`、`-Limit`、`-BatchSize 36`、`-MaxBatchSec 320`、`-MaxAlignTokens 3400`、`-Prefetch 4`（24GB Windows 桌面固定单进程稳态执行，已移除退役多进程分片参数）。

```powershell
# 【启动·常规追新收口】转录主库所有 pending 分 P 并自动完成声纹 + 纠错 + 优化
powershell -ExecutionPolicy Bypass -File scripts\run_qwen3_correction.ps1 -Mode pending

# 【启动·条件过滤】按成员 / 年份 / 数量小批试跑
powershell -ExecutionPolicy Bypass -File scripts\run_qwen3_correction.ps1 -Mode pending -Up 沐霂 -Year 2026 -Limit 5

# 【启动·全库查漏】补齐库内所有非 asr-qwen3-1.7b 的分 P
powershell -ExecutionPolicy Bypass -File scripts\run_qwen3_correction.ps1 -Mode all-non-qwen

# 【查看进度日志】实时查看最新 50 行日志
Get-Content data\tmp_asr\qwen3_correction.log -Tail 50 -Encoding UTF8

# 【优雅暂停】创建 PAUSE_QWEN3 哨兵：当前分 P 原子落库后停止，并跳过后续声纹与优化阶段
New-Item -ItemType File -Force data\tmp_asr\PAUSE_QWEN3 | Out-Null

# 【恢复续跑】必须先删除 PAUSE_QWEN3（手动流水线不会自动删除它），再重新运行启动命令，已完成分 P 自动跳过
Remove-Item -Force -ErrorAction SilentlyContinue data\tmp_asr\PAUSE_QWEN3
powershell -ExecutionPolicy Bypass -File scripts\run_qwen3_correction.ps1 -Mode pending

# 【强制中止】前台按 Ctrl+C；后台则查 PID 强杀（当前未完成分 P 不污染库，可顺手清理残余临时 WAV）
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'run_qwen3_correction|qwen3_backfill' } | Select-Object ProcessId, Name, CommandLine | Format-List
Stop-Process -Id <PID> -Force
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue data\tmp_asr\qwen3_wav\*
```

### 5.3 底层 Qwen3-ASR 引擎直调（`scripts/qwen3_backfill.py`）

- **项目位置**：`scripts/qwen3_backfill.py`（分句与对齐位于 `sixiwanzi_corpus/qwen_segmenter.py`，歌曲预过滤位于 `sixiwanzi_corpus/song_filter.py`）
- **作用与内容**：独立执行本地 GPU `Qwen3-ASR-1.7B` + 向量化能量 VAD + **AudioSet AST 纯音乐/歌曲预过滤（`stride=2.5s, edge_trim=4.5s`，检出区间自动持久化到 `videos.extra_meta.song_intervals`，可加 `--no-song-filter` 关闭）** + `Qwen3-ForcedAligner-0.6B` 逐字时间戳对齐 + 停顿切句防拉伸；支持按成员动态裁剪热词、歌回/外语自适应语种，以及默认跳过含人工校对锁定（`content_locked=1`）的分 P。**适合单场测试或指定分 P 强制重录**。
- **必需环境**：必须使用 **`.venv-qwen-asr\Scripts\python.exe`**，并先设置 `PYTORCH_CUDA_ALLOC_CONF` 防止 Windows WDDM 显存膨胀。

```powershell
# 【前置环境变量】（同一终端只需执行一次）
$env:PYTHONIOENCODING = "utf-8"
$env:PYTORCH_CUDA_ALLOC_CONF = "garbage_collection_threshold:0.6,max_split_size_mb:64"

# 【启动·单场/单分 P 强制重录】（--force 覆盖已有 qwen3 结果；若需连人工锁定分 P 一起重录，额外加 --force-locked）
.\.venv-qwen-asr\Scripts\python.exe scripts\qwen3_backfill.py --bvid BV1xxxxxxxxx --page 1 --force

# 【启动·仅转录 pending】（不自动跑声纹与纠错，适合分步调试）
.\.venv-qwen-asr\Scripts\python.exe scripts\qwen3_backfill.py --mode pending --limit 5

# 【优雅暂停 / 恢复】与 5.2 共用同一个哨兵文件 data\tmp_asr\PAUSE_QWEN3
New-Item -ItemType File -Force data\tmp_asr\PAUSE_QWEN3 | Out-Null
# 恢复前删除哨兵：
Remove-Item -Force -ErrorAction SilentlyContinue data\tmp_asr\PAUSE_QWEN3

# 【强制中止】前台按 Ctrl+C；后台按 PID 强杀（详见 5.2）。注意：单场重录完成后建议补跑一次该场的声纹与全库纠错。
```

### 5.4 5-Prototype CAM++ GPU 声纹打分与模板校准

#### Guard v2 本地重判与声纹补丁（2026-12-23 核对）

- `sixiwanzi_corpus/voiceprint.py` 与 `sixiwanzi_corpus/voiceprint_guard.py` 共用邻句限界（含 `<0.4s` 短句在邻句空闲间隙内有界扩展，`v2_1_campplus` 兼容读取历史 `v2_campplus` 缓存）、20ms 能量裁剪、8.5s 连续分段和 4×5 静态原型。五分钟分块计算出场先验、块外正锚点和 75/25 融合分。仅单人外部场启用 Guest 否决；纯单播（Guard `solo`）下额外启用方案 F 短句平滑（`<=0.6s`、`score>=0.38`、`gap>=0.025`、`p90>=0.01`、双侧强锚点 `<=1.5s` 且前后 5 句无竞争声源，统计写入 `extra_meta.voiceprint.short_smoothed`）。落库仍为静态余弦，保护逐句声纹锁及场景锁。仅音频推理会独立更新歌曲 `sv_*`，重判保留歌单。
- **零下载批量重判脚本** `scripts/rescore_guard_cache.py`：仅读取本地缓存目录 `data/cache/voiceprint/v2_campplus/`，绝不触发 B 站音频下载；仅对未锁定字幕有实际变动的分 P 落库并更新 `updated_at`，避免冗余同步。
- 本地默认写入 `data/cache/voiceprint/v2_campplus/<bvid>_p<page>.npz` 与同名 JSON，`ZJ_SV_CACHE_DIR` 可直接指定缓存目录。清单含时间轴摘要、原字幕 ID、模型及向量校验值。缓存随本机保存，禁止提交或上云。`--from-cache` 命中时免下载，未命中将下载并推理；指定 BV 时可重判已完成分 P，批量重判已完成项需 `--force`。不希望触发音频下载时，用覆盖命令的 `--rescore` 或 `scripts/rescore_guard_cache.py`，未命中时跳过不下载。
- 私有管理接口 `backend/routers/admin.py` 仅在本地挂载。对 `/api/v1/admin/videos/{bvid}/{page}/voiceprint-override` 执行 GET 查看，POST 整体替换，例如 `{"confirmed_members":["恬豆"],"excluded_members":["梨安"],"disable_guest":false,"force_solo":false,"intervals":[{"start_sec":300,"end_sec":600,"disable_guest":true}],"note":"连麦","rescore":true}`。区间按句首左闭右开依次覆盖。`force_solo` 省略为自动，true 强制频道主单播，false 禁止推断纯单播。POST `{"clear":true,"rescore":true}` 撤销。规则位于 `videos.extra_meta.voiceprint_override`。
- `sixiwanzi_corpus/sync_delta.py` 的轻量补丁只用于字幕、其他元数据及歌单已同步的两库。**先更新接收端代码**，旧版不识别轻量包。只传声纹、场景、覆盖规则和更新时间，锁定的目标声纹保留。核对 `parts_skipped_mismatch` 和 `mismatched_parts`，缺失或条数、时间、文本 SHA-1 不符时跳过该分 P，改走常规差量。不要对未解决的跳过项反复导出首批。
- 前台状态看逐 P 输出及末尾 JSON，缓存命中标记为 `[CACHE]`。批量打分暂停、中止及恢复沿用下方 `PAUSE_SV`、Ctrl+C 和重跑命令。单次覆盖及补丁无暂停哨兵，Ctrl+C 中断未提交事务。缓存重判使用原筛选条件重新运行。

```powershell
.\.venv\Scripts\python.exe run.py score-voiceprints --upgrade-v2 --limit 0
.\.venv\Scripts\python.exe scripts\rescore_guard_cache.py --dry-run
.\.venv\Scripts\python.exe scripts\rescore_guard_cache.py --apply
.\.venv\Scripts\python.exe run.py score-voiceprints --bvid BV1xxxxxxxxx --page 1 --from-cache
.\.venv\Scripts\python.exe run.py score-voiceprints --bvid BV1xxxxxxxxx --page 1 --force --no-cache
.\.venv\Scripts\python.exe run.py set-voiceprint-override BV1xxxxxxxxx --page 1 --confirmed 恬豆 又一 --excluded 梨安 --disable-guest --rescore
.\.venv\Scripts\python.exe run.py set-voiceprint-override BV1xxxxxxxxx --page 1 --clear --rescore
Get-ChildItem data\cache\voiceprint\v2_campplus -Filter *.json
# 接收端生成清单，拷回本地后导出。只在接收端执行最后一行。
.\.venv\Scripts\python.exe run.py sync-manifest --out data\remote.json
.\.venv\Scripts\python.exe run.py export-delta --voiceprint-only --remote-manifest data\remote.json --out data\sv.json.gz
.\.venv\Scripts\python.exe run.py apply-delta data\sv.json.gz
```


- **项目位置**：
  - 核心引擎与打分：`sixiwanzi_corpus/voiceprint.py` + `sixiwanzi_corpus/voiceprint_guard.py`（通过 `run.py score-voiceprints` / `run.py set-voiceprint-override` / `run.py enroll-voiceprint` 调用，使用 `.venv`）
  - 声纹模板配置：`config/voiceprints.json`（4 位成员 × 5 原型 + 独立阈值）
- **作用与内容**：使用阿里 3D-Speaker CAM++ ONNX 模型（CUDA GPU 优先）区分主播原声（`host`）、混合插嘴（`mixed`）与外部音轨（`external`）；每完成一个分 P 声纹落库时，自动基于高置信声纹（`sim>=0.65`）、5 分钟时间桶覆盖度与话轮交替度更新该分 P 的单播（`solo`）/团播（`group`）标签（跳过 `scene_locked=1` 人工锁定场次）。已实测单机 B 站带宽与 GIL 瓶颈下推荐默认 `--prefetch 3 --batch-size 64`，无需盲目调高。当分 P 的 `videos.extra_meta.song_intervals` 含 `kind="song"` 区间时，复用已在内存的音频与 GPU 模型顺手抽样（每段最多 10 个 4s 窗，`<0.1s`）回填 `sv_windows` / `sv_host_ratio` / `sv_avg_sim` / `sv_max_sim` / `sv_singers`，零额外下载即区分“主播真唱（含合唱歌手）”与“播歌/看片/水友唱”。
- **优雅暂停特性**：创建 `data\tmp_asr\PAUSE_SV` 后，当前分 P 原子落库即退出并**自动删除 `PAUSE_SV`**（启动时也会自动清理残留 `PAUSE_SV`），下次重跑自动跳过 `voiceprint_status='done'`。

```powershell
# 【启动·全量未打分分 P 跑声纹】（--limit 0 表示全部未打分；默认 --device auto --prefetch 3 --batch-size 64）
.\.venv\Scripts\python.exe run.py score-voiceprints --limit 0

# 【启动·指定 BV / 分 P / 成员 / 强制重跑】
.\.venv\Scripts\python.exe run.py score-voiceprints --bvid BV1xxxxxxxxx --page 1 --force
.\.venv\Scripts\python.exe run.py score-voiceprints --up 又一 --re-only --limit 20

# 【优雅暂停】当前分 P 落库后安全退出，并自动清理 PAUSE_SV（无需手动删标记）
New-Item -ItemType File -Force data\tmp_asr\PAUSE_SV | Out-Null

# 【恢复续跑】直接重新执行启动命令即可自动续接剩余分 P
.\.venv\Scripts\python.exe run.py score-voiceprints --limit 0

# 【强制中止】前台按 Ctrl+C（会安全停止预取线程并保留已完成分 P）；后台查 PID 强杀：
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'score-voiceprints' } | Select-Object ProcessId, Name, CommandLine | Format-List
Stop-Process -Id <PID> -Force

# ── 声纹模板与团播标签维护（低频专项）──
# 1. 从单场干净片段更新某位成员主声纹模板
.\.venv\Scripts\python.exe run.py enroll-voiceprint 沐霂 --bvid BV1xxxxxxxxx --page 1 --start 10:00 --end 15:00

# 2. 基于已有高置信声纹批量重算全库单播(solo)/团播(group)标签（纯 SQLite 聚合，零 GPU，跳过 scene_locked=1）
.\.venv\Scripts\python.exe run.py tag-group-streams --dry-run
.\.venv\Scripts\python.exe run.py tag-group-streams
# （单场重算或手工覆写：CLI 加 --bvid BV1xxx --page 1，或调本地私有接口 PATCH /api/v1/admin/videos/{bvid}/scene）
```

### 5.5 存量库纯音乐与歌曲歌词批量清洗（`scripts/clean_corpus_songs.py`）

- **项目位置**：`scripts/clean_corpus_songs.py` + `sixiwanzi_corpus/song_filter.py`（使用 **`.venv-qwen-asr`**，模型缓存在 `data\models\ast-finetuned-audioset`）
- **作用与内容**：使用 AudioSet AST（`MIT/ast-finetuned-audioset-10-10-0.4593`，`win=10s, stride=2.5s, edge_trim=4.5s, min_dur=20s`）识别存量录播中的纯音乐待机幻觉与中/外语歌曲段，单事务物理删除对应字幕并同步刷新 FTS5 与 `videos.line_count`（顺带清理漏网热词串联泄露句）。
- **安全与续跑特性**：
  - 严格跳过人工校对锁定行（`content_locked = 1`），边缘高置信主播句（`host, sim >= 0.55`）需 `>= 85%` 重叠才判定剔除；
  - 已清洗分 P 自动标记 `videos.song_filter_status = 'done'` 并将 AST 检出区间（含 `start_sec / end_sec / kind / avg_singing / avg_music / avg_speech`，0 首写 `[]`）持久化至 `videos.extra_meta.song_intervals`，支持随时中断/断点续跑；
  - 优雅暂停：创建 `data\tmp_asr\PAUSE_SONG`，当前分 P 原子落库后退出并**自动清理哨兵**（无需手动删标记）。

```powershell
# 【前置环境变量】
$env:PYTHONIOENCODING = "utf-8"
$env:PYTORCH_CUDA_ALLOC_CONF = "garbage_collection_threshold:0.6,max_split_size_mb:64"

# 【单场干跑预览】（不写库不删除）
.\.venv-qwen-asr\Scripts\python.exe scripts\clean_corpus_songs.py --bvid BV14R1KzfEmT --dry-run

# 【启动·全库未清洗分 P 断点续跑】（3 路预取 + 2.5s 步长，全库约 8.5~10 小时）
.\.venv-qwen-asr\Scripts\python.exe scripts\clean_corpus_songs.py --limit 0 --prefetch 3 --log-file data\tmp_asr\song_clean.log

# 【优雅暂停】（当前分 P 落库后自动清理 PAUSE_SONG 并退出；恢复只需重跑启动命令）
New-Item -ItemType File -Force data\tmp_asr\PAUSE_SONG | Out-Null

# 【查看日志与强制中止】
Get-Content data\tmp_asr\song_clean.log -Tail 40 -Encoding UTF8
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'clean_corpus_songs' } | Select-Object ProcessId, Name, CommandLine | Format-List
Stop-Process -Id <PID> -Force
# 全部清洗结束后建议执行一次索引压缩与 WAL 回收：
.\.venv\Scripts\python.exe run.py optimize-db
```

### 5.6 潜在歌曲区间双轨只读挖掘与 L1/L2/L2.5 补定名

- **项目位置**：`scripts/extract_song_candidates.py`（双轨提取）、`scripts/enrich_songs_l1_comments.py`（L1 评论时间轴）、`scripts/l2_song_batcher.py`（L2 报幕分片与合并）、`scripts/l25_zbackup_lyrics.py`（L2.5 Z 盘冷备原始歌词与声纹真唱/播歌区分），均运行于 **`.venv`**。
- **双轨读取契约**：
  - 凡 `videos.extra_meta` 含 `"song_intervals"` 键的新增量分 P：直接读取 AST 精确区间（`"song_intervals": []` 零误报跳过，默认仅保留 `kind="song"`，加 `--include-instrumental` 可含纯音乐，空降自动提前 `8s` 补齐 AST 内缩）；
  - 不含 `"song_intervals"` 键的历史存量分 P：自动回退字幕空洞 + `data\tmp_asr\song_clean.log` 交叉过滤，未定名项可借 Z 盘清洗前冷备 `Z:\PC\项目\四禧丸子语料库\backup_pre_song_filter_20261209\sixiwanzi_subtitles.db` 只读抽取原始被删歌词与声纹占比。
- **中止说明**：全部为纯只读 SQLite 访问，可与后台写入安全并发，随时可 `Ctrl+C`，零副作用。

```powershell
# 【全库潜在歌曲双轨挖掘】（默认输出 data\tmp_asr\song_candidates.json 与 .csv）
$env:PYTHONIOENCODING = "utf-8"
.\.venv\Scripts\python.exe scripts\extract_song_candidates.py

# 【仅挖掘标题含歌回/唱/KTV/生日/周年等关键词的场次】
.\.venv\Scripts\python.exe scripts\extract_song_candidates.py --song-session-only --out-prefix data\tmp_asr\song_sessions_candidates

# 【按成员 / 年份 / 置信度 / BV 号精细筛选】
.\.venv\Scripts\python.exe scripts\extract_song_candidates.py --up 梨安 --year 2026 --min-tier high
.\.venv\Scripts\python.exe scripts\extract_song_candidates.py --bvid BV168kyzUELh --min-gap 45

# 【漏斗 L1：抓取 B 站置顶/热评课代表时间轴并自动对齐】（带断点缓存 data\tmp_asr\l1_comments_cache.json）
.\.venv\Scripts\python.exe scripts\enrich_songs_l1_comments.py --delay 0.16
# 仅基于本地缓存重跑对齐（零网络请求）：
.\.venv\Scripts\python.exe scripts\enrich_songs_l1_comments.py --no-fetch

# 【漏斗 L2：报幕紧凑分片打包 / 进度校验 / L1+L2 融合回写原表格】
.\.venv\Scripts\python.exe scripts\l2_song_batcher.py prepare --chunk-size 180
.\.venv\Scripts\python.exe scripts\l2_song_batcher.py status
.\.venv\Scripts\python.exe scripts\l2_song_batcher.py merge

# 【漏斗 L2.5（存量补全）：从 Z 盘清洗前冷备只读提取未定名歌词与声纹占比 → 分片 → 合并回写】
.\.venv\Scripts\python.exe scripts\l25_zbackup_lyrics.py prepare --chunk-size 185
.\.venv\Scripts\python.exe scripts\l25_zbackup_lyrics.py status
.\.venv\Scripts\python.exe scripts\l25_zbackup_lyrics.py merge
```

### 5.7 存量分句截断残尾离线修复（`scripts/repair_chopped_tails.py`）

- **项目位置**：`scripts/repair_chopped_tails.py`（使用 `.venv`），配合增量源头修复 `sixiwanzi_corpus/qwen_segmenter.py`（`_split_text_on_acoustic_pauses` 改为按本句强标点边界统计左右局部字数，避免再切出「然后就忘｜了。」「棒棒｜糖。」）。
- **作用与保护机制**：基于 2026-11-29 停顿预切 Bug 指纹（`1.49~2.55s` 80ms 网格 + 前句强 `host` 无标点汉字结尾 + 后句 1~2 字带终结标点 `external`）叠加四分支验证（功能尾字 / 句内复现双字词 / 全库高频完整词 1~2 字残尾），无缝拼接文本并同步刷新 FTS5、`videos.line_count` 与 `updated_at`。自动跳过所有 `content_locked=1`、`speaker_locked=1` 与 `subtitle_edits` 历史记录行，写库前自动导出 JSON 无损快照至 `data\tmp_asr\chopped_tails_backup_*.json`。
- **中止与回滚**：`--dry-run` 纯只读随时可 `Ctrl+C`；`--apply` 在单一 `BEGIN IMMEDIATE` 事务内原子提交，任何异常自动回滚；已提交后可凭备份 JSON 执行 `--rollback` 一键无损复原。

```powershell
# 【预览试跑】只读扫描四分支命中数、涉及分 P 数与随机抽样（不写库）
.\.venv\Scripts\python.exe scripts\repair_chopped_tails.py --dry-run

# 【正式修复】导出 JSON 快照备份并原子合并高置信残尾（同步更新 FTS5 与 line_count）
.\.venv\Scripts\python.exe scripts\repair_chopped_tails.py --apply

# 【无损回滚】按备份快照恢复全部原字幕行与计数
.\.venv\Scripts\python.exe scripts\repair_chopped_tails.py --rollback data\tmp_asr\chopped_tails_backup_YYYYMMDD_HHMMSS.json
```

---

## 六、专有名词纠错、错词挖掘与人工校对机制

### 6.1 三层纠错规则与全库批处理纠错（`normalizer.py` → `run.py normalize-corpus`）

- **项目位置**：
  - 规则配置：`config/correction_rules.json`（当前 `v1.3`）
  - 纠错引擎：`sixiwanzi_corpus/normalizer.py`（通过 `run.py normalize-corpus` 调用，使用 `.venv`）
  - 索引维护：`sixiwanzi_corpus/db.py`（通过 `run.py optimize-db` 调用，使用 `.venv`）
- **作用与内容**：
  - **Tier 1 / Tier 2（自动替换）**：基于 FTS5 探针秒级定位候选字幕，按带上下文边界保护的正则批量修正四禧丸子人名、粉丝名、B 站黑话（严格跳过人工校对锁定行 `content_locked=1`）。
  - **Tier 3（检索模糊扩展）**：高歧义同音词不直接改库，而是在检索阶段动态做同音扩展召回。
  - **自动热重载**：`normalizer.py` 按 `config/correction_rules.json` 文件 `mtime/size` 自动缓存，无论在 `/admin` 面板编辑还是直接手改 JSON 均即时生效，无需重启 `run.py serve`。
- **暂停 / 中止说明**：
  - `normalize-corpus` 默认每 `500` 条提交一次事务，通常几秒内完成；无须哨兵文件，前台按 `Ctrl+C` 可随时安全中止，再次执行即幂等续跑。
  - `optimize-db` 耗时约 5~15 秒，执行 FTS5 合并与 WAL checkpoint，**切勿在执行中途强行 kill**，等待其自然返回即可。

```powershell
# 【预览试跑·推荐先跑】仅统计命中与修改样例，不写数据库
.\.venv\Scripts\python.exe run.py normalize-corpus --dry-run

# 【正式执行】按 config/correction_rules.json 对全库执行专有名词纠错（跳过 content_locked=1）
.\.venv\Scripts\python.exe run.py normalize-corpus

# 【大批量纠错后收口】压缩优化 FTS5 索引并截断 WAL（勿中途强杀）
.\.venv\Scripts\python.exe run.py optimize-db
```

### 6.2 全库只读同音错词挖掘 & AI 错词巡检打包（`scripts/mine_correction_rules.py`）

- **项目位置**：`scripts/mine_correction_rules.py`（使用 `.venv`）
- **作用与内容**：
  - **常规探针模式**：以 SQLite 只读模式遍历内置同音/近音探针词表，统计全库 FTS5 命中次数与样例，标出 `NEW_CANDIDATE`。
  - **AI 错词巡检模式（`--ai-audit` / `--include-edits`）**：整合「内置探针候选」+「`subtitle_edits` 人工改字未入表候选」，为每条候选自动从全库抽样 15 条分散场次的真实语境句子，并附加拼音与规则摘要输出至 `data\tmp_asr\ai_rule_audit.json`，供 AI 一次性完成 **Tier 1 / Tier 2 防误杀正则 / Tier 3 模糊词组 / Qwen3-ASR 源头热词** 升级提案。
- **中止说明**：纯只读扫描，可与后台写入安全并发，随时可 `Ctrl+C` 或强杀，零副作用。

```powershell
# 【AI 错词巡检一键打包·推荐】汇总人工改字候选 + 内置同音探针 + 每条抽样 15 句全库语境
# 默认输出到 data\tmp_asr\ai_rule_audit.json（供对话中让 AI 直接读取并起草分级规则提案）
.\.venv\Scripts\python.exe scripts\mine_correction_rules.py --ai-audit

# 【仅看人工改字提炼结果】（跳过内置探针表，可选 --include-single-char 查看单字改动）
.\.venv\Scripts\python.exe scripts\mine_correction_rules.py --no-probes --include-edits --sample-size 15

# 【常规探针扫描】仅扫描内置同音探针命中 >= 15 次的候选
.\.venv\Scripts\python.exe scripts\mine_correction_rules.py --min-hits 15
.\.venv\Scripts\python.exe scripts\mine_correction_rules.py --min-hits 15 --out data\tmp_asr\qwen3_mined_rules.json
```

#### AI 错词巡检与规则升级标准闭环
1. 运行 `mine_correction_rules.py --ai-audit` 生成 `data\tmp_asr\ai_rule_audit.json`（汇总人工改字候选与全库新冒头同音错词）；
2. AI 读取报告中的 15 句真实语境样例，输出分级提案：**Tier 1 全局替换** / **Tier 2 带边界正则**（排除如 `男友神仙`、`甜豆宝宝` 等误杀例外）/ **Tier 3 模糊搜索词组** / **Qwen3-ASR 源头热词补充**；
3. 人工拍板确认后写入 `config/correction_rules.json`（支持热重载，无需重启 `run.py serve`）；
4. 依次执行 `run.py normalize-corpus --dry-run` → `run.py normalize-corpus` → `run.py optimize-db` → `.\.venv\Scripts\python.exe -m pytest -q`。

### 6.3 本地人工校对台与规则沉淀（`run.py serve`）

**2026-12-24 · 主线核对基线**　`backend/app.py` 按需创建并缓存 Uvicorn 入口。仅导入 `create_app` 不访问数据库。`local_app` 保留初始化与迁移，`app` 读取 `ZJ_ENABLE_ADMIN`。公网固定用 `backend.app:public_app` 且设 `ZJ_ENABLE_ADMIN=0`。只读模式启动时使用 `mode=ro` 和 `PRAGMA query_only=ON` 校验 `ZJ_DB_PATH` 指向的已有文件及 `videos`、`subtitles`、`subtitles_fts`、`live_sessions`、`session_video_segments` 五张核心表。路径错误、空文件、缺表或无法打开会抛出 `RuntimeError`，不会自动建库。出现该错误时先核对路径、服务账号读取权限和同步产物。已建表的零行测试库允许启动，核对实际数据量请查 `/api/v1/stats`。

- **公开前端验收**　首页搜索框下方固定提供「四禧丸子」「羞死了」「宝宝」三个一键试搜示例；主框搜索标题（如「一起看迪迦奥特曼剧场版」）可联动显示「标题匹配」卡片并清空关键词直达时间轴。点「分享搜索」在新标签页恢复筛选和页码，点「复制这句」固定复制所选台词、时间、站内深链与 B 站链接。CSV 按钮动态显示「导出全部 N 条 (CSV)」或「导出前 2,000 条 (CSV)」。前端与 CSV 中 `external` 统一展示为「待确认」。站内返回须保留展开条数与滚动位置。详细参数见 `frontend/README.md`。
- **回归检查**　项目根目录执行 `node tests\frontend_behavior.cjs` 和 `.\.venv\Scripts\python.exe -m pytest -v`。前者使用模拟接口，后者的启动校验使用临时 SQLite 库。

- **项目位置**：`backend/app.py` + `backend/routers/admin.py` + `backend/debug_console.html`（通过 `run.py serve` 启动，使用 `.venv`）
- **作用与内容**：启动本地 FastAPI 后端与前端界面：
  - 公开检索页：`http://127.0.0.1:8000/`（三层日系画报风纯静态站点，FastAPI 自动挂载 `/images`、`/styles.css`、`/app.js`、`/config.js`；使用说明中「B站视频评论区」直链可在 `frontend/config.js` 的 `FEEDBACK_VIDEO_URL` 或环境变量 `ZJ_FEEDBACK_VIDEO_URL` 中按需配置；原公开「全库下载」入口已移除，改为引导 B 站私信联系维护者获取）
  - 逐条、聚合、展开与 CSV 先按场次的开播日、成员及 `scene_type` 筛分 P，空开播日回退至投稿日，未映射分 P 回退至视频归属与 BV。按 `session_id` 计场，场内依播放顺序排列。单场、单 BV 或不超过 32 个分 P 时，FTS5 限定各分 P 的 `MIN(id)..MAX(id)`，再核对 `(bvid,page)`。宽范围按命中汇总，低频复用明细，高频仅重读当前页分 P。
  - 成员按回放归属筛选（含该主播直播间团播），团播单选只看团播，多选取并集，五项全选归一为「全部」（不传 `up_name`）。「已识别主播」使用 `speaker_source=host_verified`，含混音，排除待确认（`external`）与未识别片段；旧 `host` 保留未识别。前端与 CSV 将 `external` 展示为「待确认」。首页成员看 `visible_lines`，隐藏分 P 上下文返回 404。
  - 只读验收使用 SQLite URI `mode=ro` 和 `PRAGMA query_only=ON`。2026-12-23 本地快照共 6,596,682 句可见字幕。开播日 `2026-12-20` 为 3 场 9,577 句，`2024-12-31` 团播为 4 场 25,893 句，次日团播为 0。三组逐条、聚合与 CSV 计数一致。
  - 本地后台人工校对与运维台：`http://127.0.0.1:8000/admin`（等价路由 `/debug`、`/ui`；云端公网模式已彻底禁用）
  - 「字幕检索与校对」分为「改字幕 / 分句」「改声纹」「已锁定统览」。例如在恬豆场次点「时间轴校对」后，点「当前标注成员」中的「又一」查找该成员的全部标注，或点「串声排查」找出所有已标注为其他成员的字幕。核对上下文后可批量改来源。
  - 本地核对接口 `GET /api/v1/admin/review/candidates` 支持 `mode=all&bvid=…&speaker_name=又一&include_locked=true`（成员可用逗号分隔），改用 `speaker_mismatch=true` 可排除空标注和本场 UP。组合筛选默认排除声纹锁，相似度留空不限；灰色边界预设为 0.40～0.56 或混音。锁定统览用 `mode=locked&lock_filter=any|content|speaker|both`，两种单锁筛选均排除双锁。
  - 在 `/admin` 修改字幕后自动标记 `content_locked=1`（防止后续转录与批量纠错覆盖）；修正说话人后自动标记 `speaker_locked=1`（可供人工复核，现役 v2 禁用旧版单标量自动写回）。
  - 在 `/admin` 字幕卡片与上下文抽屉中支持「**选区重分句 / 合并拆分 / 删除废句**」（接口：`POST /api/v1/admin/subtitles/resegment`）：可将连续相邻的 1~N 条字幕在统一弹窗内按行合并、拆分、移字改界、微调时间戳并同步校正每句声纹；完整前后快照记录于 `subtitle_resegment_snapshots`，可在「校对历史与回滚」中一键无损恢复。
  - 在 `/admin`「错词表管理」页可直接**查看、筛选、预览命中、新建、编辑、删除** `config/correction_rules.json` 中的全部自动替换规则（Tier 1 / Tier 2 正则边界、成员/日期约束）与 Tier 3 同音模糊搜索词组，并支持单规则/全库清洗（接口：`/api/v1/admin/rules`、`/rules/replace/*`、`/rules/fuzzy/*`、`/rules/normalize`）。
  - 同页内置「**从人工校对提炼的候选错词**」候选池：自动 diff 扫描 `subtitle_edits` 有效改字记录（默认改过 ≥ 1 次即可进候选、默认折叠单字改动并带一键扩词建议），支持预览全库待修命中、一键转入规则编辑器/模糊搜索词组或忽略（接口：`/api/v1/admin/rules/candidates`、`/rules/candidates/ignore`、`/rules/candidates/unignore`）。

```powershell
# 【启动】本地完整模式（含公开检索页 + /admin 校对台，默认 127.0.0.1:8000）
.\.venv\Scripts\python.exe run.py serve

# 【启动·模拟云端只读模式】关闭所有 admin 接口与 /admin 页面
.\.venv\Scripts\python.exe run.py serve --public-only

# 【状态】另开终端检查服务与可见字幕量，前台服务无需暂停，停止后可重新启动
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/v1/health'
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/v1/stats' | Select-Object subtitles_visible

# 【中止】前台终端直接按 Ctrl+C；若在后台运行，按监听端口/进程查杀：
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'run\.py\s+serve|uvicorn' } | Select-Object ProcessId, Name, CommandLine | Format-List
Stop-Process -Id <PID> -Force
```

---

## 七、登录态、状态诊断、可见性与测试

```powershell
# 1. 检查 / 扫码续期 B 站 Cookie（拉取音频流建议保持有效登录态）
.\.venv\Scripts\python.exe run.py check-auth
.\.venv\Scripts\python.exe run.py login

# 2. 查看主库统计（体积 / 分 P 数 / 字幕数 / 最新收录录播）
.\.venv\Scripts\python.exe run.py stats

# 3. 详细核对主库各转录源与声纹覆盖分布（只读 SQLite 快查）
@'
import sqlite3
conn = sqlite3.connect("file:data/sixiwanzi_subtitles.db?mode=ro", uri=True)
print("subtitle_status/lan:", conn.execute("SELECT subtitle_status, subtitle_lan, COUNT(*) FROM videos GROUP BY 1,2 ORDER BY 3 DESC").fetchall())
print("voiceprint_status:  ", conn.execute("SELECT voiceprint_status, COUNT(*) FROM videos WHERE subtitle_status='ok' GROUP BY 1").fetchall())
print("song_filter_status: ", conn.execute("SELECT song_filter_status, COUNT(*) FROM videos WHERE subtitle_status='ok' GROUP BY 1").fetchall())
print("locked rows:        ", conn.execute("SELECT SUM(content_locked), SUM(speaker_locked) FROM subtitles").fetchone())
'@ | .\.venv\Scripts\python.exe -

# 4. 查看最近日志（自动同步 / 手动 Qwen3 收口）
Get-Content data\tmp_asr\auto_sync.log -Tail 60 -Encoding UTF8
Get-Content data\tmp_asr\qwen3_correction.log -Tail 60 -Encoding UTF8

# 5. 查看当前暂停哨兵与 GPU 显存占用
Get-ChildItem data\tmp_asr\PAUSE_* -ErrorAction SilentlyContinue | Select-Object Name, LastWriteTime
nvidia-smi

# 6. 软隐藏已失效或不需要展示的视频/分 P（1=恢复可见，0=隐藏；可加 --page 1 仅操作单分 P）
.\.venv\Scripts\python.exe run.py set-visibility BV1xxxxxxxxx 0

# 7. 运行全量自动化单元测试（务必用 .venv Python 的 -m pytest）
.\.venv\Scripts\python.exe -m pytest -q
```

---

## 八、云端热同步与线上代码发布（已启用）

云端运行只读服务 `backend.app:public_app`（`ZJ_ENABLE_ADMIN=0`），连接目标保存在本地未入库的 `.cloud_sync.env`，已通过本地 `ed25519` SSH 密钥免密打通。

- **自动触发**：每晚 `21:00` 的 `scripts\auto_sync.ps1` 在阶段 3 合入本地主库后（以及无新录播时的零 GPU 轻检查中），会自动非交互调用 `scripts\sync_to_cloud.ps1 -SyncOnly -NonInteractive`，将新增转录、手动补录及 `/admin` 人工校对改动差量热同步到云端。
- **手动触发**：

| 脚本位置 | 用途 | 常用命令 |
| :--- | :--- | :--- |
| `scripts/sync_to_cloud.ps1` | 将本地主库新增/改动分 P 纯差量热同步至云端只读库（零停服、绝不直写本地主库；默认按 `-ChunkParts 200` 分批导出与热合入防低配云主机大包 OOM，对应 `run.py export-delta --max-parts`；`-NonInteractive` 强制 SSH `BatchMode` 防挂起；`-SyncOnly` 保留兼容开关） | `powershell -ExecutionPolicy Bypass -File scripts\sync_to_cloud.ps1` |
| `scripts/deploy_code_only.ps1` | 仅拉取 GitHub `origin/main` 最新代码、覆盖同步公告 `config/announcements.json` 并平滑重启云端服务（不动云端数据库；修改前后端代码需先 `git push`） | `powershell -ExecutionPolicy Bypass -File scripts\deploy_code_only.ps1` |
| `scripts/auto_sync.ps1`（阶段 4） | 每晚定时同步合入本地主库后自动执行云端热同步；如需仅同步本地可加 `-SkipCloudSync` | `powershell -ExecutionPolicy Bypass -File scripts\auto_sync.ps1 -Limit 10 -SkipCloudSync` |
| `scripts/deploy_cloud.sh` | 云主机首次初始化部署脚本（配置 2G Swap、Nginx、`sixiwanzi-api` 只读 systemd 服务与 Python 环境，在云主机 root 下执行） | `sudo bash /opt/sixiwanzi/scripts/deploy_cloud.sh` |
| 云主机 `/usr/local/bin/sixiwanzi-site` | 一键切换公网 HTTPS 访问开放/临时防爬闭站（`close` 时 80 断连 `444`、443 拒绝 TLS 握手，不影响 SSH 同步与 `127.0.0.1:8000`；`<CLOUD_HOST>` 见 `.cloud_sync.env`） | 开放：`ssh <CLOUD_HOST> "sixiwanzi-site open"`<br>闭站：`ssh <CLOUD_HOST> "sixiwanzi-site close"`<br>状态：`ssh <CLOUD_HOST> "sixiwanzi-site status"` |

---

**代码发布后核对前端缓存（2026-12-24 本地测试基线）**

用 `curl.exe -sS -D - https://sixiwanzi.fans/` 检查首页的 `Cache-Control: no-cache` 和三个带 `?v=` 的资源引用。用 `curl.exe -sI https://sixiwanzi.fans/styles.css` 核对无版本请求为 `no-cache`，再对首页中带当前版本号的完整 URL 执行同一命令，应返回 `public, max-age=31536000, immutable`。`config.js` 和 `app.js` 同理。`scripts/deploy_cloud.sh` 内的 Nginx 模板直接反代到 FastAPI，后续若启用代理缓存，须保留查询参数并遵循源站缓存头。

## 九、常用口头指令 → 对应脚本速查

后续可直接按左侧场景提出要求，按右侧对应规范命令执行：

| 你想执行的操作 | 对应脚本 / 命令 |
| :--- | :--- |
| **查定时同步状态、云同步配置与缓存库积压** | `scripts\manage_auto_sync_task.ps1 -Action status` |
| **查多源增量观察池、候选完整度、OSS `.hold` 与重叠暂扣项** | `.\.venv\Scripts\python.exe run.py sync-events`（加 `--all` 含已结案） |
| **裁决缓存库重叠暂扣分 P（切重叠并同场 / 丢弃 / 替换 / 保留）** | `.\.venv\Scripts\python.exe run.py resolve-overlap <BV或OSS_ID> <trim-merge\|discard\|replace\|commit> [--pages 1] [--trim-range 0-3604]` |
| **立刻后台/前台追新同步一次（多源模式，含自动上云）** | 后台：`manage_auto_sync_task.ps1 -Action run` / 前台：`scripts\auto_sync.ps1 -Limit 10`（加 `-OfficialOnly` 仅官方 / `-SkipCloudSync` 跳过上云） |
| **暂停当前自动同步并释放显卡** | `scripts\pause_auto_sync.ps1`（优雅落库即退，无需手动恢复） |
| **紧急强杀全部本地转录/声纹进程** | `Stop-ScheduledTask "SiXiWanZi-AutoSync"` + 查 PID `Stop-Process -Id <PID> -Force`（见第二节） |
| **补录单个民间录播 / 非列表视频（带两层查重 + 隔离暂存）** | `.\.venv\Scripts\python.exe run.py backfill-video <BV或链接> --up <成员> --note "..."`（仅零 GPU 预检加 `--precheck-only`） |
| **裁决被 FTS5 查重拦截在暂存库的补录任务** | 放弃：`run.py backfill-video <BV> --resolve-staged discard` / 仅入库无重复分 P：`--pages 1,2 --resolve-staged commit` / 全量强行入库：`--resolve-staged commit` |
| **手动把主库 pending 跑完转录+声纹+纠错** | `powershell -ExecutionPolicy Bypass -File scripts\run_qwen3_correction.ps1 -Mode pending` |
| **暂停 / 恢复手动 Qwen3 流水线** | 暂停：创建 `data\tmp_asr\PAUSE_QWEN3`；恢复：删除该文件后重跑 |
| **单独强制重录某个 BV 的某一 P** | `.venv-qwen-asr` 跑 `scripts\qwen3_backfill.py --bvid <BV> --page <P> --force`（先设 `PYTORCH_CUDA_ALLOC_CONF`） |
| **只补跑未打分分 P 的 GPU 声纹** | `.\.venv\Scripts\python.exe run.py score-voiceprints --limit 0`（优雅暂停：创建 `data\tmp_asr\PAUSE_SV`） |
| **存量全库断点续跑升级至 Guard v2 声纹（并生成 FP16 缓存）** | `.\.venv\Scripts\python.exe run.py score-voiceprints --upgrade-v2 --limit 0`（优雅暂停：创建 `data\tmp_asr\PAUSE_SV`，重跑自动跳过已升级分 P） |
| **利用本地 FP16 缓存秒级重判单分 P 声纹 / 设置场次覆盖** | 重判：`run.py score-voiceprints --bvid <BV> --page <P> --from-cache`<br>覆盖：`run.py set-voiceprint-override <BV> --page <P> --confirmed <成员> --rescore`（或 `POST /api/v1/admin/videos/{bvid}/{page}/voiceprint-override`） |
| **导出并热应用声纹专用轻量上云补丁（零 FTS5 重建）** | 先部署接收端新版代码，再 `run.py export-delta --voiceprint-only --remote-manifest <remote.json> --out <sv.json.gz>` → 云端 `run.py apply-delta <sv.json.gz>` |
| **按高置信声纹重算全库单播/团播标签** | 预览：`run.py tag-group-streams --dry-run` / 落库：`run.py tag-group-streams`（人工锁场次走 `PATCH /api/v1/admin/videos/{bvid}/scene`） |
| **试算 / 重建全局直播场次映射索引** | 预览：`run.py rebuild-sessions --dry-run` / 落库：`run.py rebuild-sessions`（供下载服务只读 `v_session_manifest` 视图；人工合/拆场用 `run.py assign-session <BV> --pages ... --session-id ...`） |
| **跑存量纯音乐与歌曲歌词物理清洗** | `.venv-qwen-asr` 跑 `scripts\clean_corpus_songs.py --limit 0 --log-file data\tmp_asr\song_clean.log`（优雅暂停：创建 `data\tmp_asr\PAUSE_SONG`） |
| **双轨只读挖掘潜在歌曲区间与报幕上下文** | `.\.venv\Scripts\python.exe scripts\extract_song_candidates.py`（加 `--song-session-only` 仅扫歌回；自动优先读 `extra_meta.song_intervals`） |
| **跑 L1 评论时间轴 / L2 分片 / L2.5 Z 盘冷备歌词补定名** | `scripts\enrich_songs_l1_comments.py` → `scripts\l2_song_batcher.py {prepare,status,merge}` → `scripts\l25_zbackup_lyrics.py {prepare,status,merge}` |
| **跑一次 AI 错词巡检 / 根据我的改字更新错词表** | `.\.venv\Scripts\python.exe scripts\mine_correction_rules.py --ai-audit`（生成 `data\tmp_asr\ai_rule_audit.json` 后由 AI 分级评估 Tier 1/2/3 与 ASR 热词并提议更新） |
| **扫描全库内置探针挖掘同音错词** | `.\.venv\Scripts\python.exe scripts\mine_correction_rules.py --min-hits 15` |
| **预览并执行全库专有名词纠错** | 先 `run.py normalize-corpus --dry-run`，再 `run.py normalize-corpus` + `run.py optimize-db` |
| **启动本地网页和 `/admin` 人工校对台** | `.\.venv\Scripts\python.exe run.py serve`（`Ctrl+C` 中止） |
| **手动将本地字幕增量/校对改动热同步到云端** | `powershell -ExecutionPolicy Bypass -File scripts\sync_to_cloud.ps1`（每晚 21:00 `auto_sync.ps1` 亦会自动执行） |
| **将已 push 到 GitHub 的前后端代码/公告发布上云** | `powershell -ExecutionPolicy Bypass -File scripts\deploy_code_only.ps1` |
| **仅更新线上公告（`config/announcements.json`）** | `powershell -ExecutionPolicy Bypass -File scripts\deploy_code_only.ps1` |
| **一键恢复 / 临时关闭云端公网 HTTPS 访问** | 开放：`ssh <CLOUD_HOST> "sixiwanzi-site open"` / 防爬闭站：`ssh <CLOUD_HOST> "sixiwanzi-site close"` / 查状态：`ssh <CLOUD_HOST> "sixiwanzi-site status"`（`<CLOUD_HOST>` 见 `.cloud_sync.env`） |
