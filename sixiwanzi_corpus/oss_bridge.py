"""云主机录播与阿里云 OSS 桥接模块（零本地 AK 暴露、零 OSS 公网下行流量、严格录制优先）.

核心机制：
  1. 复用本机 SSH 免密凭证与 `.cloud_sync.env` 中的 `CLOUD_HOST` 连接阿里云同地域录制主机；
  2. 探测阶段（probe）：单次轻量只读 SSH 读取 `/var/lib/bililive-tools-mesio-live/jobs/*/report.json`、
     `baidupan-upload.json`、`run/status.json` 及 OSS `staging/live/` 清单，毫秒级拿到每场自录的精确时长、
     完整性结论、到期时间（completed_at 所在日 +3 天 23:59）与 `.hold` 状态；
  3. 保留标记（set_hold / clear_hold）：在 OSS 对应日期目录创建/移除 `staging/live/<主播名>/<日期>/.hold`，
     与云主机 `oss_cleanup.py` 联动防止到期被提前删除；
  4. 音频提取（extract_oss_segment_to_local_wav）：先核验云主机四房间未在录制/收尾（严格遵守录制优先），
     再经云主机免费内网 OSS Endpoint 管道直连 ffmpeg 抽轻量化 16kHz Opus 音频流回本机解码为 16kHz WAV，
     云主机零落盘、不碰 9 GiB 磁盘红线、省 99.5% 流量；本机暂存目录供 Qwen3-ASR 与 CAM++ 声纹复用。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import PROJECT_ROOT

BEIJING_TZ = timezone(timedelta(hours=8))

CLOUD_SYNC_ENV_PATH = PROJECT_ROOT / ".cloud_sync.env"
OSS_AUDIO_CACHE_DIR = PROJECT_ROOT / "data" / "tmp_asr" / "oss_audio"

REMOTE_LIVE_BASE = "/var/lib/bililive-tools-mesio-live"
REMOTE_OSS_PYTHON = "/opt/bililive-tools-mesio-4.3.0/oss-venv/bin/python"
REMOTE_OSS_CONFIG = "/etc/bililive-tools-mesio/oss.json"
REMOTE_FFMPEG = "/opt/bililive-tools-mesio-4.3.0/bin/ffmpeg"

_SAFE_OSS_KEY_RE = re.compile(r"^staging/live/[^/\r\n]+/\d{4}-\d{2}-\d{2}/[^/\r\n]+$")
_SAFE_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class CloudRecorderBusyError(RuntimeError):
    """云主机当前存在正在录制或收尾的直播间，按「录制优先」原则暂缓抽音频."""


def is_oss_bvid(bvid: str) -> bool:
    """判断给定 bvid 是否为云主机 OSS 自录合成 ID."""
    return str(bvid or "").strip().upper().startswith("OSS_")


def get_oss_cached_wav_path(bvid: str, page: int, cache_dir: Path = OSS_AUDIO_CACHE_DIR) -> Path:
    """返回某 OSS 合成条目分 P 对应的本地共享 16kHz WAV 缓存路径."""
    safe_bvid = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(bvid or "").strip())
    return cache_dir / f"{safe_bvid}_p{int(page)}.wav"


def cleanup_oss_cached_wav(bvid: str, page: int, cache_dir: Path = OSS_AUDIO_CACHE_DIR) -> bool:
    """清理已合入主库的 OSS 分 P 本地共享 WAV 缓存."""
    p = get_oss_cached_wav_path(bvid, page, cache_dir=cache_dir)
    if p.exists():
        try:
            p.unlink()
            return True
        except OSError:
            return False
    return False


def load_cloud_host(env_path: Path = CLOUD_SYNC_ENV_PATH) -> str:
    """从环境变量或 .cloud_sync.env 读取云主机 SSH 目标（如 root@123.56.149.54）."""
    env_val = (os.getenv("ZJ_CLOUD_HOST") or os.getenv("CLOUD_HOST") or "").strip()
    if env_val:
        return env_val
    if not env_path.exists():
        return ""
    for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == "CLOUD_HOST":
            return v.strip()
    return ""


@dataclass
class OssSegmentInfo:
    index: int
    filename: str
    oss_key: str
    duration_sec: float
    bytes_size: int
    opened_at_epoch: Optional[float] = None
    closed_at_epoch: Optional[float] = None
    exists_in_oss: bool = True
    oss_size: int = 0
    size_matches: bool = True


@dataclass
class OssLiveSession:
    job_name: str
    room_id: str
    broadcaster: str
    live_date: str  # YYYY-MM-DD (Asia/Shanghai)
    platform_start: int
    recorded_duration_sec: float
    result: str  # complete_within_60_seconds | incomplete | oss_only
    finalized_at: str = ""
    baidu_completed_at: str = ""
    expires_at: str = ""  # ISO8601 +08:00 (completed_at_date + 3 days 23:59)
    held: bool = False
    oss_prefix: str = ""
    segment_count: int = 0
    all_segments_verified: bool = True
    segments: List[OssSegmentInfo] = field(default_factory=list)


@dataclass
class CloudProbeResult:
    ok: bool
    cloud_host: str
    recorder_busy: bool = False
    busy_rooms: List[str] = field(default_factory=list)
    free_bytes: Optional[int] = None
    in_progress_jobs: List[Dict[str, Any]] = field(default_factory=list)
    sessions: List[OssLiveSession] = field(default_factory=list)
    error: str = ""


def compute_oss_expiry_iso(completed_at: str) -> str:
    """与云主机 oss_cleanup.py 对齐：completed_at 北京日期 +3 天 23:59:00+08:00."""
    if not completed_at:
        return ""
    try:
        dt = datetime.fromisoformat(completed_at)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BEIJING_TZ)
    day = dt.astimezone(BEIJING_TZ).date() + timedelta(days=3)
    due = datetime(day.year, day.month, day.day, 23, 59, 0, tzinfo=BEIJING_TZ)
    return due.isoformat()


def _build_remote_probe_script(since_date: str = "") -> str:
    return f"""
import datetime as dt
import json
from pathlib import Path
import alibabacloud_oss_v2 as oss

BEIJING = dt.timezone(dt.timedelta(hours=8))
BASE = Path({REMOTE_LIVE_BASE!r})
SINCE = {since_date!r}

out = {{
    "ok": True,
    "recorder_busy": False,
    "busy_rooms": [],
    "free_bytes": None,
    "in_progress_jobs": [],
    "sessions": [],
}}

room_name_map = {{}}
status_path = BASE / "run" / "status.json"
if status_path.is_file():
    st = json.loads(status_path.read_text(encoding="utf-8"))
    out["free_bytes"] = st.get("free_bytes")
    for rid, info in (st.get("rooms") or {{}}).items():
        bname = str(info.get("name") or rid)
        room_name_map[str(rid)] = bname
        if info.get("recording") or info.get("pending"):
            out["recorder_busy"] = True
            out["busy_rooms"].append(bname)

cfg = json.loads(Path({REMOTE_OSS_CONFIG!r}).read_text(encoding="utf-8"))
ak = cfg.get("access_key_id") or cfg.get("accessKeyId")
sk = cfg.get("access_key_secret") or cfg.get("accessKeySecret")
ocfg = oss.config.load_default()
ocfg.credentials_provider = oss.credentials.StaticCredentialsProvider(ak, sk)
ocfg.region = cfg["region"]
ocfg.endpoint = cfg["endpoint"]
client = oss.Client(ocfg)

oss_objects = {{}}
hold_prefixes = set()
token = None
while True:
    req = oss.ListObjectsV2Request(bucket=cfg["bucket"], prefix="staging/live/", max_keys=1000, continuation_token=token)
    res = client.list_objects_v2(req)
    for obj in (res.contents or []):
        k = obj.key
        oss_objects[k] = {{"size": int(obj.size or 0), "last_modified": obj.last_modified.isoformat() if obj.last_modified else ""}}
        if k.endswith("/.hold"):
            hold_prefixes.add(k[:-5])
    if not res.is_truncated:
        break
    token = res.next_continuation_token

jobs_dir = BASE / "jobs"
seen_prefixes = set()
if jobs_dir.is_dir():
    for jdir in sorted(jobs_dir.iterdir()):
        if not jdir.is_dir():
            continue
        rep_path = jdir / "report.json"
        if not rep_path.is_file():
            # 尚未生成 report.json 且未标记 no-media：表示正在往 OSS 上传/收尾中，通知本地暂缓官方直通
            if not (jdir / "run" / "no-media").exists():
                parts = jdir.name.split("-")
                rid = parts[0] if len(parts) >= 2 else ""
                ts_part = parts[1] if len(parts) >= 2 else ""
                ld = f"{{ts_part[0:4]}}-{{ts_part[4:6]}}-{{ts_part[6:8]}}" if len(ts_part) >= 8 and ts_part[:8].isdigit() else ""
                out["in_progress_jobs"].append({{
                    "job_name": jdir.name,
                    "room_id": rid,
                    "broadcaster": room_name_map.get(rid, ""),
                    "live_date": ld,
                }})
            continue
        try:
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        broadcaster = str(rep.get("broadcaster") or "").strip()
        room_id = str(rep.get("room_id") or "").strip()
        obs = rep.get("observations") or {{}}
        pstart = int(obs.get("platform_start") or 0)
        if pstart > 0:
            live_date = dt.datetime.fromtimestamp(pstart, BEIJING).strftime("%Y-%m-%d")
        else:
            live_date = ""
        if SINCE and live_date and live_date < SINCE:
            continue
        prefix = f"staging/live/{{broadcaster}}/{{live_date}}/" if (broadcaster and live_date) else ""
        if prefix:
            seen_prefixes.add(prefix)

        receipt_path = jdir / "baidupan-upload.json"
        completed_at = ""
        expires_at = ""
        if receipt_path.is_file():
            try:
                rec = json.loads(receipt_path.read_text(encoding="utf-8"))
                completed_at = str(rec.get("completed_at") or "")
                if completed_at:
                    cdt = dt.datetime.fromisoformat(completed_at)
                    if cdt.tzinfo is None:
                        cdt = cdt.replace(tzinfo=BEIJING)
                    due_day = cdt.astimezone(BEIJING).date() + dt.timedelta(days=3)
                    expires_at = dt.datetime(due_day.year, due_day.month, due_day.day, 23, 59, 0, tzinfo=BEIJING).isoformat()
            except Exception:
                pass

        expected_seg_count = int(rep.get("segment_count") or len(rep.get("segments") or []))
        segs = []
        for idx, seg in enumerate(rep.get("segments") or [], start=1):
            fname = str(seg.get("file") or "").strip()
            if not fname:
                continue
            oss_key = ""
            for of in (seg.get("oss_files") or []):
                if of.get("name") == fname and of.get("key"):
                    oss_key = str(of["key"])
                    break
            if not oss_key and prefix:
                oss_key = prefix + fname
            bsize = int(seg.get("bytes") or 0)
            oss_info = oss_objects.get(oss_key)
            exists_in_oss = oss_info is not None
            oss_size = int(oss_info.get("size") or 0) if oss_info else 0
            size_matches = bool(exists_in_oss and (bsize <= 0 or oss_size == bsize))
            segs.append({{
                "index": idx,
                "filename": fname,
                "oss_key": oss_key,
                "duration_sec": float(seg.get("duration_s") or 0.0),
                "bytes_size": bsize,
                "opened_at_epoch": seg.get("opened_at_epoch"),
                "closed_at_epoch": seg.get("closed_at_epoch"),
                "exists_in_oss": exists_in_oss,
                "oss_size": oss_size,
                "size_matches": size_matches,
            }})

        all_verified = bool(
            segs
            and expected_seg_count > 0
            and len(segs) == expected_seg_count
            and all(sg["exists_in_oss"] and sg["size_matches"] for sg in segs)
        )

        out["sessions"].append({{
            "job_name": jdir.name,
            "room_id": room_id,
            "broadcaster": broadcaster,
            "live_date": live_date,
            "platform_start": pstart,
            "recorded_duration_sec": float(rep.get("recorded_duration_s") or 0.0),
            "result": str(rep.get("result") or "unknown"),
            "finalized_at": str(rep.get("finalized_at") or ""),
            "baidu_completed_at": completed_at,
            "expires_at": expires_at,
            "held": prefix in hold_prefixes,
            "oss_prefix": prefix,
            "segment_count": expected_seg_count,
            "all_segments_verified": all_verified,
            "segments": segs,
        }})

print(json.dumps(out, ensure_ascii=False))
"""


def probe_cloud_oss_sessions(
    cloud_host: Optional[str] = None,
    *,
    since_date: str = "",
    timeout_sec: int = 25,
) -> CloudProbeResult:
    """单次轻量只读 SSH 探测云主机录制状态与已完结场次的 OSS 清单."""
    host = (cloud_host or load_cloud_host()).strip()
    if not host:
        return CloudProbeResult(
            ok=False,
            cloud_host="",
            error="未配置 CLOUD_HOST（可在 .cloud_sync.env 或 ZJ_CLOUD_HOST 指定）",
        )

    remote_script = _build_remote_probe_script(since_date=since_date)
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        host,
        f"{REMOTE_OSS_PYTHON} -",
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=remote_script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_sec,
            check=False,
        )
    except Exception as exc:
        return CloudProbeResult(ok=False, cloud_host=host, error=f"SSH 探测失败: {exc}")

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return CloudProbeResult(
            ok=False,
            cloud_host=host,
            error=f"远端 OSS 探测退出码 {proc.returncode}: {err[:300]}",
        )

    try:
        data = json.loads((proc.stdout or "").strip())
    except Exception as exc:
        return CloudProbeResult(
            ok=False,
            cloud_host=host,
            error=f"解析远端 OSS 探测输出失败: {exc}",
        )

    sessions: List[OssLiveSession] = []
    for s in data.get("sessions") or []:
        segs = [
            OssSegmentInfo(
                index=int(sg.get("index") or i),
                filename=str(sg.get("filename") or ""),
                oss_key=str(sg.get("oss_key") or ""),
                duration_sec=float(sg.get("duration_sec") or 0.0),
                bytes_size=int(sg.get("bytes_size") or 0),
                opened_at_epoch=sg.get("opened_at_epoch"),
                closed_at_epoch=sg.get("closed_at_epoch"),
                exists_in_oss=bool(sg.get("exists_in_oss", False)),
                oss_size=int(sg.get("oss_size") or 0),
                size_matches=bool(sg.get("size_matches", sg.get("exists_in_oss", False))),
            )
            for i, sg in enumerate(s.get("segments") or [], start=1)
        ]
        seg_count = int(s.get("segment_count") or len(segs))
        all_ver = bool(
            s.get(
                "all_segments_verified",
                bool(segs and len(segs) == seg_count and all(x.exists_in_oss and x.size_matches for x in segs)),
            )
        )
        sessions.append(
            OssLiveSession(
                job_name=str(s.get("job_name") or ""),
                room_id=str(s.get("room_id") or ""),
                broadcaster=str(s.get("broadcaster") or ""),
                live_date=str(s.get("live_date") or ""),
                platform_start=int(s.get("platform_start") or 0),
                recorded_duration_sec=float(s.get("recorded_duration_sec") or 0.0),
                result=str(s.get("result") or "unknown"),
                finalized_at=str(s.get("finalized_at") or ""),
                baidu_completed_at=str(s.get("baidu_completed_at") or ""),
                expires_at=str(s.get("expires_at") or ""),
                held=bool(s.get("held", False)),
                oss_prefix=str(s.get("oss_prefix") or ""),
                segment_count=seg_count,
                all_segments_verified=all_ver,
                segments=segs,
            )
        )

    return CloudProbeResult(
        ok=True,
        cloud_host=host,
        recorder_busy=bool(data.get("recorder_busy", False)),
        busy_rooms=[str(x) for x in (data.get("busy_rooms") or [])],
        free_bytes=data.get("free_bytes"),
        in_progress_jobs=[dict(x) for x in (data.get("in_progress_jobs") or [])],
        sessions=sessions,
    )


def _validate_hold_target(broadcaster: str, live_date: str) -> str:
    b = (broadcaster or "").strip()
    d = (live_date or "").strip()
    if not b or "/" in b or b in (".", ".."):
        raise ValueError(f"非法 broadcaster 名称: {broadcaster!r}")
    if not _SAFE_DAY_RE.fullmatch(d):
        raise ValueError(f"非法 live_date 格式: {live_date!r}")
    return f"staging/live/{b}/{d}/.hold"


def set_oss_hold(
    broadcaster: str,
    live_date: str,
    *,
    cloud_host: Optional[str] = None,
    reason: str = "sixiwanzi-corpus-auto-sync",
    timeout_sec: int = 20,
) -> bool:
    """在 OSS 暂存目录写入 `.hold` 对象，暂停云主机自动清理程序删除该场录播."""
    host = (cloud_host or load_cloud_host()).strip()
    if not host:
        raise RuntimeError("未配置 CLOUD_HOST，无法设置 OSS .hold")
    hold_key = _validate_hold_target(broadcaster, live_date)
    body = json.dumps(
        {
            "holder": "sixiwanzi-corpus",
            "reason": reason,
            "created_at": datetime.now(BEIJING_TZ).isoformat(),
        },
        ensure_ascii=False,
    )
    remote_py = f"""
import json
from pathlib import Path
import alibabacloud_oss_v2 as oss

cfg = json.loads(Path({REMOTE_OSS_CONFIG!r}).read_text(encoding="utf-8"))
ak = cfg.get("access_key_id") or cfg.get("accessKeyId")
sk = cfg.get("access_key_secret") or cfg.get("accessKeySecret")
ocfg = oss.config.load_default()
ocfg.credentials_provider = oss.credentials.StaticCredentialsProvider(ak, sk)
ocfg.region = cfg["region"]
ocfg.endpoint = cfg["endpoint"]
client = oss.Client(ocfg)
client.put_object(oss.PutObjectRequest(bucket=cfg["bucket"], key={hold_key!r}, body={body!r}.encode("utf-8")))
print("OK")
"""
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, f"{REMOTE_OSS_PYTHON} -"],
        input=remote_py,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"设置 OSS .hold 失败 ({hold_key}): {(proc.stderr or proc.stdout).strip()[:300]}")
    return True


def clear_oss_hold(
    broadcaster: str,
    live_date: str,
    *,
    cloud_host: Optional[str] = None,
    timeout_sec: int = 20,
) -> bool:
    """移除 OSS 暂存目录的 `.hold` 对象，交还云主机清理程序按原到期时间复核."""
    host = (cloud_host or load_cloud_host()).strip()
    if not host:
        raise RuntimeError("未配置 CLOUD_HOST，无法移除 OSS .hold")
    hold_key = _validate_hold_target(broadcaster, live_date)
    remote_py = f"""
import json
from pathlib import Path
import alibabacloud_oss_v2 as oss

cfg = json.loads(Path({REMOTE_OSS_CONFIG!r}).read_text(encoding="utf-8"))
ak = cfg.get("access_key_id") or cfg.get("accessKeyId")
sk = cfg.get("access_key_secret") or cfg.get("accessKeySecret")
ocfg = oss.config.load_default()
ocfg.credentials_provider = oss.credentials.StaticCredentialsProvider(ak, sk)
ocfg.region = cfg["region"]
ocfg.endpoint = cfg["endpoint"]
client = oss.Client(ocfg)
client.delete_object(oss.DeleteObjectRequest(bucket=cfg["bucket"], key={hold_key!r}))
print("OK")
"""
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, f"{REMOTE_OSS_PYTHON} -"],
        input=remote_py,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"移除 OSS .hold 失败 ({hold_key}): {(proc.stderr or proc.stdout).strip()[:300]}")
    return True


def _find_local_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("本机未找到 ffmpeg，请确认已加入系统 PATH")
    return found


def extract_oss_segment_to_local_wav(
    oss_key: str,
    out_wav: Path,
    *,
    cloud_host: Optional[str] = None,
    check_live_priority: bool = True,
    timeout_sec: int = 1800,
) -> Path:
    """经云主机免费内网流式抽取 OSS 录播分段音频并解码为本机 16kHz 单声道 WAV.

    特点：
      - 云主机端不写任何临时媒体文件（OSS 内网流 -> pipe -> ffmpeg Opus 32k -> SSH stdout）；
      - 若 check_live_priority=True 且云主机存在正在录制/收尾的直播间，立即抛出 CloudRecorderBusyError；
      - 本机侧采用 `.tmp.wav` 原子替换，避免中断留下残缺音频。
    """
    key = (oss_key or "").strip()
    if not _SAFE_OSS_KEY_RE.fullmatch(key):
        raise ValueError(f"非法 OSS 对象路径: {oss_key!r}")

    host = (cloud_host or load_cloud_host()).strip()
    if not host:
        raise RuntimeError("未配置 CLOUD_HOST，无法从云主机拉取 OSS 音频")

    local_ffmpeg = _find_local_ffmpeg()
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    if out_wav.exists() and out_wav.stat().st_size >= 3200:
        return out_wav

    remote_stream_py = f"""
import json, subprocess, sys
from pathlib import Path
import alibabacloud_oss_v2 as oss

if {bool(check_live_priority)!r}:
    st_path = Path({REMOTE_LIVE_BASE!r}) / "run" / "status.json"
    if st_path.is_file():
        st = json.loads(st_path.read_text(encoding="utf-8"))
        busy = [str(v.get("name") or k) for k, v in (st.get("rooms") or {{}}).items() if v.get("recording") or v.get("pending")]
        if busy:
            sys.stderr.write("CLOUD_RECORDER_BUSY:" + ",".join(busy) + "\\n")
            sys.exit(42)

cfg = json.loads(Path({REMOTE_OSS_CONFIG!r}).read_text(encoding="utf-8"))
ak = cfg.get("access_key_id") or cfg.get("accessKeyId")
sk = cfg.get("access_key_secret") or cfg.get("accessKeySecret")
ocfg = oss.config.load_default()
ocfg.credentials_provider = oss.credentials.StaticCredentialsProvider(ak, sk)
ocfg.region = cfg["region"]
ocfg.endpoint = cfg["endpoint"]
client = oss.Client(ocfg)

res = client.get_object(oss.GetObjectRequest(bucket=cfg["bucket"], key={key!r}))
ff = subprocess.Popen(
    [{REMOTE_FFMPEG!r}, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
     "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "32k", "-f", "ogg", "pipe:1"],
    stdin=subprocess.PIPE,
    stdout=sys.stdout.buffer,
    stderr=subprocess.PIPE,
)
try:
    for chunk in res.body.iter_bytes(block_size=262144):
        if chunk:
            ff.stdin.write(chunk)
    ff.stdin.close()
except BrokenPipeError:
    pass
finally:
    res.body.close()

err_bytes = ff.stderr.read()
rc = ff.wait()
if rc != 0:
    sys.stderr.write((err_bytes or b"").decode("utf-8", errors="ignore"))
    sys.exit(rc)
"""

    tmp_wav = out_wav.with_suffix(".tmp.wav")
    tmp_wav.unlink(missing_ok=True)

    ssh_proc = subprocess.Popen(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            host,
            f"{REMOTE_OSS_PYTHON} -",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    ff_local = subprocess.Popen(
        [
            local_ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "ogg",
            "-i",
            "pipe:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(tmp_wav),
        ],
        stdin=ssh_proc.stdout,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    assert ssh_proc.stdin is not None
    assert ssh_proc.stdout is not None
    ssh_proc.stdout.close()  # 让本机 ffmpeg 直接接收 EOF

    try:
        ssh_proc.stdin.write(remote_stream_py.encode("utf-8"))
        ssh_proc.stdin.close()
        _, local_err = ff_local.communicate(timeout=timeout_sec)
        ssh_err = ssh_proc.stderr.read() if ssh_proc.stderr else b""
        ssh_rc = ssh_proc.wait(timeout=30)
    except Exception:
        ssh_proc.kill()
        ff_local.kill()
        tmp_wav.unlink(missing_ok=True)
        raise

    ssh_err_txt = (ssh_err or b"").decode("utf-8", errors="ignore").strip()
    local_err_txt = (local_err or b"").decode("utf-8", errors="ignore").strip()

    if ssh_rc == 42 or "CLOUD_RECORDER_BUSY:" in ssh_err_txt:
        tmp_wav.unlink(missing_ok=True)
        raise CloudRecorderBusyError(f"云主机正在直播录制，暂缓抽取 OSS 音频: {ssh_err_txt}")

    if ssh_rc != 0 or ff_local.returncode != 0 or not tmp_wav.exists() or tmp_wav.stat().st_size < 3200:
        tmp_wav.unlink(missing_ok=True)
        raise RuntimeError(
            f"OSS 音频流式抽取失败 (ssh_rc={ssh_rc}, ff_rc={ff_local.returncode}): "
            f"{ssh_err_txt or local_err_txt}"
        )

    tmp_wav.replace(out_wav)
    return out_wav


def parse_oss_meta_from_video(raw_extra_meta: Any) -> Optional[Dict[str, Any]]:
    """从 videos.extra_meta 解析 OSS 自录元数据（若不是 OSS 条目返回 None）."""
    if not raw_extra_meta:
        return None
    if isinstance(raw_extra_meta, dict):
        meta = raw_extra_meta
    else:
        try:
            meta = json.loads(str(raw_extra_meta))
        except Exception:
            return None
    if not isinstance(meta, dict):
        return None
    if meta.get("source_type") != "oss_live":
        return None
    return meta
