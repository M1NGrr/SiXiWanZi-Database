# 云端部署与 GitHub 开源指南

本指南帮助你完成两件事：
1. **将本项目源码开源到 GitHub**（不含大体积 SQLite 数据库文件与私人 Cookie）；
2. **将全量字幕库 + 前后端安全部署到云端**，供所有人通过手机、平板、电脑直接访问。

---

## 一、开源到 GitHub（不含数据库与 Cookie）

> `sixiwanzi_subtitles.db` 体积超过 GitHub 单文件 100 MB 硬限制，**不放进 Git 仓库**（`.gitignore` 已自动排除 `.env`、`data/*.db*`、`data/cache/`、`data/tmp_asr/`、`data/models/`、`.venv/`）。GitHub 只开源代码、建库 Schema、纠错词表与前后端。

1. 在浏览器打开 https://github.com/new ，新建一个公开仓库（例如命名为 `SiXiWanZi-Database-Test`），**不要**勾选初始化 README / LICENSE（本地已准备好）。
2. 在项目根目录运行：

```powershell
git remote add origin https://github.com/M1NGrr/SiXiWanZi-Database-Test.git
git branch -M main
git push -u origin main
```

3. 推完后，按需填写站点配置，前端「使用说明」与「关于与致谢」会自动生效：
   - 前端：[frontend/config.js](frontend/config.js) 中的 `GITHUB_REPO_URL`、`AUTHOR_NAME`、`AUTHOR_HOME_URL`，以及可选的 `FULL_DB_DOWNLOAD_URL`（全库下载直链）、`FEEDBACK_VIDEO_URL`（B 站介绍视频评论区链接）
   - 或云端环境变量：`ZJ_GITHUB_URL`、`ZJ_AUTHOR_NAME`、`ZJ_AUTHOR_BILI_URL`、`ZJ_FULL_DB_DOWNLOAD_URL`、`ZJ_FEEDBACK_VIDEO_URL`

---

## 二、云端服务器选型建议（性价比最高）

针对当前 **约 3.6 GB SQLite + FTS5 索引（630 万+ 行，只读检索）**：

- **推荐配置**：**2 核 CPU / 4 GB 内存 / 40 GB SSD 硬盘**（系统 + SQLite 索引常驻页面缓存后，检索可稳定在 50~180ms）
- **参考价格**：
  - 国内云（腾讯云 / 阿里云轻量应用服务器）：约 ¥35~60/月（需域名备案才能绑定 80/443 端口；若走境外如香港/新加坡轻量，无需备案，国内直连延迟低）
  - 海外 VPS（RackNerd / Hetzner / Vultr 等）：约 $3~6/月
- **不需要 GPU！** 云端只跑纯只读检索后端（`backend.app:public_app`），平时追新与 GPU 转录继续在你本地独显电脑跑，定期增量同步 `.db` 补丁上云即可。

---

## 三、推荐部署架构（两种方式任选）

### 方案 A（最省心 · 单台云主机一体部署，推荐入门）

一台 2C4G Linux（Ubuntu 22.04/24.04）主机，用 **Caddy**（自动申请免费 HTTPS 证书）反代 **FastAPI 只读后端**（`/` 自动托管 `frontend/` 公开前端与 `/images` 静态素材，`/api/v1/*` 提供只读 API，**不暴露任何 `/api/v1/admin/*` 与 `/debug`**）：

#### 1. 上传代码与数据库到服务器

```bash
# 服务器上拉取你刚推送的 GitHub 仓库
git clone https://github.com/M1NGrr/SiXiWanZi-Database-Test.git /opt/sixiwanzi
cd /opt/sixiwanzi
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

在本地 Windows PowerShell 把 `sixiwanzi_subtitles.db` 压缩上传（压成 `.gz` 后体积大幅缩小，上传更快）：

```powershell
# 本地打包上传（需先将服务器 IP 替换为你的真实 IP）
tar -czf data/sixiwanzi_subtitles.db.tar.gz -C data sixiwanzi_subtitles.db
scp data/sixiwanzi_subtitles.db.tar.gz root@<服务器IP>:/opt/sixiwanzi/data/
```

服务器端解压：

```bash
cd /opt/sixiwanzi/data
tar -xzf sixiwanzi_subtitles.db.tar.gz
rm -f sixiwanzi_subtitles.db.tar.gz
```

#### 2. 配置 systemd 常驻只读后端服务

创建 `/etc/systemd/system/sixiwanzi-api.service`：

```ini
[Unit]
Description=SiXiWanZi Subtitle Corpus Public Read-Only API
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/sixiwanzi
Environment="ZJ_ENABLE_ADMIN=0"
Environment="ZJ_SERVE_FRONTEND=1"
Environment="ZJ_DB_PATH=/opt/sixiwanzi/data/sixiwanzi_subtitles.db"
Environment="ZJ_CORS_ORIGINS=https://你的域名.com"
Environment="ZJ_GITHUB_URL=https://github.com/M1NGrr/SiXiWanZi-Database-Test"
ExecStart=/opt/sixiwanzi/.venv/bin/uvicorn backend.app:public_app --host 127.0.0.1 --port 8000 --workers 2
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

启动并设为开机自启：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now sixiwanzi-api
sudo systemctl status sixiwanzi-api
```

#### 3. 用 Caddy 一键配置域名与自动 HTTPS

安装 Caddy 后编辑 `/etc/caddy/Caddyfile`：

```caddy
你的域名.com {
    encode zstd gzip
    reverse_proxy 127.0.0.1:8000
}
```

重载即可获得自动 HTTPS：

```bash
sudo systemctl reload caddy
```

---

### 方案 B（高并发进阶 · 前端托管 Cloudflare Pages + 后端独立云主机）

如果你希望全球访问更快、前端零带宽费用：
1. 把 `frontend/config.js` 里的 `API_BASE` 改为你的后端域名，例如 `"https://api.你的域名.com"`；
2. 登录 [Cloudflare Pages](https://pages.cloudflare.com/) 连接你的 GitHub 仓库，将 **Build output directory** 设为 `frontend`（无需构建命令，纯静态零成本部署！）；
3. 云主机只负责 `api.你的域名.com`（设 `ZJ_SERVE_FRONTEND=0`、`ZJ_CORS_ORIGINS=https://你的前端域名.com`），并可在 Cloudflare 开启基础限流防刷。

---

## 四、后续定期更新云端数据（隔离增量 + 零停服差量热同步）

日常增量追新推荐直接使用隔离缓存库四阶段自动同步脚本（已支持注册为 Windows 定时任务，详见 [OPS_CHEATSHEET.md](OPS_CHEATSHEET.md)）：

```powershell
# 自动完成：多源增量发现 → 隔离缓存库 Qwen3 转录 / Guard v2 声纹 / 词表纠错 → 原子合入主库 → 差量热同步上云
powershell -ExecutionPolicy Bypass -File scripts\auto_sync.ps1 -Limit 10
```

若只需手动将本地主库的新增转录、手动补录或 `/admin` 人工校对改动同步到云端，直接运行差量热同步脚本（按批导出 `.json.gz` 增量补丁经 SSH 在云端 WAL 热写入，**不中断公网访问、无需整库覆盖或重启服务**）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\sync_to_cloud.ps1
```

若更新了前后端代码或站点公告（`config/announcements.json`），先 `git push` 到 GitHub，再运行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\deploy_code_only.ps1
```
