/**
 * 前端站点配置（前后端分离部署时，仅需修改此处，无需改动其他代码）
 *
 * 1. 同域单机部署（Nginx / Caddy 反代或 FastAPI 直接托管 frontend/）：保持 API_BASE 为空字符串 ""
 * 2. 前后端分域部署（如前端放 Cloudflare Pages / Vercel，后端在云主机）：
 *    将 API_BASE 改为你的后端域名，例如 "https://api.example.com"（末尾不要加斜杠）
 */
window.SIXIWANZI_CONFIG = {
  API_BASE: "",
  AUTHOR_NAME: "番茄鸡蛋煮布丁",
  AUTHOR_HOME_URL: "https://space.bilibili.com/5304668",
  GITHUB_REPO_URL: "https://github.com/M1NGrr/SiXiWanZi-Database-Test",
  // 可选：全库 SQLite 文件直链（留空时点击「全库下载」给出友好提示；也可通过后端 ZJ_FULL_DB_DOWNLOAD_URL 配置）
  FULL_DB_DOWNLOAD_URL: "",
  // 可选：B 站介绍视频评论区链接（留空时点击给出待上线提示；也可通过后端 ZJ_FEEDBACK_VIDEO_URL 配置）
  FEEDBACK_VIDEO_URL: "",
  // 上游开源项目与原作者署名（MIT License，请勿删除或篡改）
  UPSTREAM_AUTHOR_NAME: "没品人类之一",
  UPSTREAM_AUTHOR_URL: "https://space.bilibili.com/396896138",
  UPSTREAM_REPO_URL: "https://github.com/RicojrH/zhijiang-database"
};
