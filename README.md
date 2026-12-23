# 四禧丸子直播语料库（SiXiWanZi Subtitle Corpus）

面向二创剪辑师与社区粉丝的四禧丸子 B 站直播回放字幕语料库与检索系统，覆盖 **沐霂、又一、恬豆、梨安** 四位成员的直播回放，支持台词/热梗毫秒级全文检索、声音来源筛选与 B 站原视频时间戳空降。

- **开源协议**：[MIT License](LICENSE)
- **维护者**：[M1NG](https://github.com/M1NGrr) · [B站 @番茄鸡蛋煮布丁](https://space.bilibili.com/5304668)
- **延伸文档**：本地日常同步与维护见 [OPS_CHEATSHEET.md](OPS_CHEATSHEET.md)，云端公网部署见 [DEPLOY.md](DEPLOY.md)，公开前端与只读接口契约见 [frontend/README.md](frontend/README.md)

---

## 项目作用

帮助剪辑师、同人创作者与粉丝快速定位四禧丸子历年直播回放中的特定台词、热梗与名场面：输入关键词即可按成员、日期、声音来源筛选，展开前后上下文并一键跳转 B 站原视频对应时间点。

| 成员 | B 站昵称 | UID | 粉丝名 | 应援色 |
| --- | --- | --- | --- | --- |
| **沐霂** | 沐霂是MUMU呀 | `1878154667` | 小沐标 | `#A1D29A` |
| **又一** | 又一充电中 | `1217754423` | 酥酥又 | `#E3BA09` |
| **恬豆** | 恬豆发芽了 | `1660392980` | 恬豆包 | `#A7C9D3` |
| **梨安** | 梨安不迷路 | `1900141897` | 向心梨 | `#E38691` |

> 数据库文件体积较大，且登录 Cookie 属于个人敏感凭证，均不随仓库分发（已在 `.gitignore` 排除），需在本地按文档自行构建。

---

## 项目框架

项目采用**前后端分离 + 本地 GPU 离线生产 / 云端轻量化只读检索**的整体架构：

```text
B 站直播回放元数据 ─▶ 隔离缓存库 (incremental_cache.db)
                         │
                         ├─▶ Qwen3-ASR-1.7B + ForcedAligner-0.6B（独立 CUDA 环境转录对齐）
                         ├─▶ Guard v2 5-Prototype CAM++（开放集 GPU 声纹分离：成员原声 / 混音 / 无关音轨 / 未识别）
                         └─▶ 专有名词纠错与繁转简
                         ▼（仅完工分 P 原子合入）
                 SQLite WAL + FTS5 主库 (sixiwanzi_subtitles.db)
                         │
                         ├──▶ backend.app:public_app（公网纯只读检索 API /api/v1/*）
                         ├──▶ backend.app:local_app（本地运维与人工校对台 /admin）
                         └──▶ frontend/（零构建日系画报风纯静态公开检索站 + images/）
```

**仓库核心目录**：

```text
├── sixiwanzi_corpus/   # 核心数据层：元信息采集、隔离缓存编排、断句、声纹、纠错、FTS5 检索与差量同步
├── backend/            # FastAPI 后端：严格分离公网只读接口 (public.py) 与本地管理接口 (admin.py)
├── frontend/           # 零构建纯静态公开前端与 WebP 素材（支持 FastAPI / Nginx / Cloudflare Pages 托管）
├── config/             # 成员数据源、分级纠错词表、四成员声纹模板与站点公告配置
├── scripts/            # Qwen3-ASR 转录与歌曲清洗、定时自动同步、错词与歌单挖掘、差量上云部署脚本
├── tests/              # 端到端自动化测试套件
└── run.py              # 统一 CLI 入口
```

---

## 核心亮点

- **统一 Qwen3-ASR 高精度口语转录**：全量录播由本地 GPU `Qwen3-ASR-1.7B` 与 `Qwen3-ForcedAligner-0.6B` 统一转录并逐字对齐，结合成员定制热词、能量 VAD 与停顿防拉伸断句，兼顾口语识别准确率与时间轴精度。
- **Guard v2 开放集 5-Prototype CAM++ 声纹分离**：为每位成员构建跨年代多原型声纹模板，结合邻句边界安全切片、5 分钟分块出场软门控、分块留出当日正锚点与单人外部连麦保守 Guest 竞争，精准压制站外连麦/日配女声串声，自动区分主播原声、混音插嘴、外部无关音轨与低置信未识别句，并支持本地 FP16 向量缓存秒级重判与场次级人工覆盖。
- **隔离缓存库定时自动同步**：增量同步的所有中间态（待转录、未声纹、暂停残留、失败项）完全在独立缓存库中执行，仅彻底完工的分 P 原子合入主库；支持自动发现同 BV 追加分 P、一键优雅暂停（零恢复操作，下次自动合并续跑）与桌面提醒。
- **毫秒级中文检索与双向模糊纠错**：基于 SQLite WAL + FTS5 字符级中英混排分词，内置分级专有名词纠错（繁转简 + 上下文边界保护）、同音/别称扩展以及中文↔阿拉伯数词双向模糊检索（如 `39%` ↔ `百分之三十九`）。
- **三层日系画报风公开检索前端（浅色 / 暗黑双模式）**：零构建纯静态设计，支持首页全量 2,500+ 场次 0ms 本地联想筛选、最近直播卡片、结果页默认「按场次聚合」（跨时段 3 条代表性抽样 + 原地展开）与「逐条 / 全场时间轴」切换、左侧卡拉OK式滚动字幕 + 右侧 B 站嵌入原片对照弹窗，以及当前检索结果一键流式导出 UTF-8 BOM CSV。
- **公私彻底隔离与人工精校保护**：云端生产环境仅挂载 `public_app` 只读检索接口，零写操作、零凭证暴露；本地 `/admin` 校对台修订字幕或说话人后自动加锁，防止后续批处理覆盖，并支持零停服差量热同步上云。

---

## 开源许可与致谢

- 本项目基于 **[MIT License](LICENSE)** 开源。
- 本项目基于开源项目 **[RicojrH/zhijiang-database](https://github.com/RicojrH/zhijiang-database)**（枝江数据库）二次开发，特此向原作者 **B 站 [`@没品人类之一`](https://space.bilibili.com/396896138)** 致谢！原项目的核心检索框架、前后端分离设计与差量热同步引擎均源自上游仓库，并完整保留原 MIT 版权声明。
- **民间录播源致谢**：感谢以下为四禧丸子历史缺失与残缺场次提供宝贵录播补档的 B 站录播 UP 主：
  [`@丸子弹幕版录播机`](https://space.bilibili.com/1497560529)、[`@小海獭kiku`](https://space.bilibili.com/3691006457285517)、[`@愉光Omega`](https://space.bilibili.com/3546873990219945)、[`@四禧录播机`](https://space.bilibili.com/136868285)、[`@单推不是唯唯`](https://space.bilibili.com/306301055)、[`@蜘蛛侠_Official`](https://space.bilibili.com/35988650)、[`@鎏绶`](https://space.bilibili.com/526364731)、[`@秩序丶安`](https://space.bilibili.com/1113769832)，以及早期民间录播 UP（`UID 1563329562`，账号已注销）。
- **场次完整性核对参考**：感谢开源项目 **[QianQiuZy/VR_douchong](https://github.com/QianQiuZy/VR_douchong)**（[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)）提供的历史开播场次核对参考数据。
- 所有字幕内容均源自 B 站公开直播回放音频，点击链接直达 B 站原视频，相关内容版权归原主播及对应版权方所有。
