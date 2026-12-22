"""基于阿里 3D-Speaker CAM++（ONNX）的成员声纹注册与 Re/观影场次主播人声打分模块.

架构设计：
  - 仅在真正执行声纹提取/打分时按需导入 numpy 与 sherpa_onnx，云端公网只读服务器零 ML 依赖；
  - 4 位成员声纹模板以轻量 JSON 保存在 config/voiceprints.json（约 12 KB）；
  - 27 MB CAM++ ONNX 模型默认缓存在 data/models/ 下，缺失时支持自动下载；
  - 生产打分使用 Guard v2，兼容保留旧的单标量分类 API。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zipfile import BadZipFile

import httpx

from .bilibili_client import BilibiliClient, DEFAULT_UA
from .config import AppConfig, PROJECT_ROOT
from .db import CorpusDB
from .oss_bridge import (
    extract_oss_segment_to_local_wav,
    get_oss_cached_wav_path,
    is_oss_bvid,
    parse_oss_meta_from_video,
)

_CUDA_DLLS_REGISTERED = False
_CUDA_REG_LOCK = threading.Lock()


def register_windows_cuda_dlls() -> List[str]:
    """在 Windows 下自动将 pip 安装的 nvidia-cublas-cu12 / nvidia-cudnn-cu12 DLL 目录加入加载路径."""
    global _CUDA_DLLS_REGISTERED
    added: List[str] = []
    with _CUDA_REG_LOCK:
        if _CUDA_DLLS_REGISTERED or sys.platform != "win32":
            return added

        candidate_roots = [
            Path(sys.prefix) / "Lib" / "site-packages" / "nvidia",
            PROJECT_ROOT / ".venv" / "Lib" / "site-packages" / "nvidia",
        ]
        seen: set[str] = set()
        for root in candidate_roots:
            if not root.exists():
                continue
            for bin_dir in root.glob("*/bin"):
                p_str = str(bin_dir.resolve())
                if p_str in seen or not bin_dir.is_dir():
                    continue
                seen.add(p_str)
                try:
                    os.add_dll_directory(p_str)
                except (AttributeError, OSError):
                    pass
                if p_str not in os.environ.get("PATH", ""):
                    os.environ["PATH"] = p_str + os.pathsep + os.environ.get("PATH", "")
                added.append(p_str)

        _CUDA_DLLS_REGISTERED = True
    return added

ProgressCallback = Callable[[str], None]

VALID_SPEAKER_LABELS = ("unknown", "host", "mixed", "external")

DEFAULT_VOICEPRINTS_PATH = PROJECT_ROOT / "config" / "voiceprints.json"
DEFAULT_MODEL_FILENAME = "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
DEFAULT_MODEL_PATH = PROJECT_ROOT / "data" / "models" / DEFAULT_MODEL_FILENAME

DEFAULT_MODEL_URLS = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
    "https://ghfast.top/https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
)

DEFAULT_THRESHOLDS: Dict[str, float] = {
    "host_thr": 0.50,
    "peak_thr": 0.52,
    "smooth_floor": 0.45,
    "strong_neighbor": 0.54,
    "neighbor_gap": 1.0,
}

_RE_WATCH_PATTERNS = (
    re.compile(r"(?<![a-zA-Z])re\s*[:：]", re.IGNORECASE),
    re.compile(r"观影|一起看|看电影|电影回|看番|看剧|追剧|看综艺|鉴赏|反应回|拉片|陪看"),
)


def parse_time_to_sec(val: str | int | float) -> float:
    """将 'HH:MM:SS'、'MM:SS' 或秒数字符串解析为浮点秒."""
    if isinstance(val, (int, float)):
        return max(0.0, float(val))
    s = str(val).strip()
    if ":" not in s:
        return max(0.0, float(s))
    parts = [float(p) for p in s.split(":")]
    if len(parts) == 2:
        return max(0.0, parts[0] * 60.0 + parts[1])
    if len(parts) == 3:
        return max(0.0, parts[0] * 3600.0 + parts[1] * 60.0 + parts[2])
    raise ValueError(f"无法解析时间格式: {val!r}（支持秒数、MM:SS 或 HH:MM:SS）")


def is_re_watch_title(title: str) -> bool:
    """启发式判断视频标题是否属于 Re/观影/一起看/电影/剧集类混合人声场次."""
    text = (title or "").strip()
    if not text:
        return False
    return any(p.search(text) for p in _RE_WATCH_PATTERNS)


def load_voiceprints(path: Path = DEFAULT_VOICEPRINTS_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {
            "model": DEFAULT_MODEL_FILENAME,
            "dim": 192,
            "thresholds": dict(DEFAULT_THRESHOLDS),
            "members": {},
        }
    data = json.loads(path.read_text(encoding="utf-8"))
    if "thresholds" not in data or not isinstance(data["thresholds"], dict):
        data["thresholds"] = dict(DEFAULT_THRESHOLDS)
    else:
        raw_thrs = data["thresholds"]
        merged: Dict[str, Any] = dict(DEFAULT_THRESHOLDS)
        merged.update({k: float(v) for k, v in raw_thrs.items() if k in DEFAULT_THRESHOLDS})
        if isinstance(raw_thrs.get("per_member"), dict):
            per_m: Dict[str, Dict[str, float]] = {}
            for m_name, m_cfg in raw_thrs["per_member"].items():
                if isinstance(m_cfg, dict):
                    per_m[str(m_name)] = {
                        k: float(v) for k, v in m_cfg.items() if k in DEFAULT_THRESHOLDS
                    }
            if per_m:
                merged["per_member"] = per_m
        data["thresholds"] = merged
    data.setdefault("members", {})
    return data


def build_member_prototype_matrix(members_vp: Dict[str, Any]) -> Tuple[List[str], Any, List[int]]:
    """构造支持多原型子模板（主模板 + sub_embeddings）的归一化声纹矩阵.

    返回 (member_names, proto_mat[P, D], proto_member_idx[P])；
    向后兼容单向量旧格式（每人仅 1 条 embedding 时 P == M）。
    """
    np = _require_numpy()
    member_names = list(members_vp.keys())
    vecs: List[Any] = []
    owners: List[int] = []
    for m_idx, m in enumerate(member_names):
        entry = members_vp[m] or {}
        if entry.get("embedding"):
            vecs.append(np.array(entry["embedding"], dtype=np.float32))
            owners.append(m_idx)
        for sub in entry.get("sub_embeddings") or []:
            raw_v = sub.get("embedding") if isinstance(sub, dict) else sub
            if raw_v:
                vecs.append(np.array(raw_v, dtype=np.float32))
                owners.append(m_idx)
    if not vecs:
        raise ValueError("声纹模板矩阵为空")
    mat = np.stack(vecs, axis=0)
    mat /= np.linalg.norm(mat, axis=1, keepdims=True) + 1e-8
    return member_names, mat, owners


def reduce_prototype_sims(raw_sims: Any, proto_member_idx: Sequence[int], n_members: int) -> Any:
    """将 (..., P) 的原型余弦相似度按成员取最大值归约到 (..., M)."""
    np = _require_numpy()
    if len(proto_member_idx) == n_members and list(proto_member_idx) == list(range(n_members)):
        return raw_sims
    is_1d = raw_sims.ndim == 1
    mat = raw_sims[None, :] if is_1d else raw_sims
    out = np.full((mat.shape[0], n_members), -1.0, dtype=np.float32)
    for p_idx, m_idx in enumerate(proto_member_idx):
        out[:, m_idx] = np.maximum(out[:, m_idx], mat[:, p_idx])
    return out[0] if is_1d else out


def save_voiceprints(data: Dict[str, Any], path: Path = DEFAULT_VOICEPRINTS_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def classify_utterance_scores(
    items: List[Dict[str, Any]],
    *,
    host_thr: float = DEFAULT_THRESHOLDS["host_thr"],
    peak_thr: float = DEFAULT_THRESHOLDS["peak_thr"],
    smooth_floor: float = DEFAULT_THRESHOLDS["smooth_floor"],
    strong_neighbor: float = DEFAULT_THRESHOLDS["strong_neighbor"],
    neighbor_gap: float = DEFAULT_THRESHOLDS["neighbor_gap"],
    per_member_thresholds: Optional[Dict[str, Dict[str, float]]] = None,
) -> List[Dict[str, Any]]:
    """纯 Python 四成员三段式声纹判定（支持按成员独立阈值，不依赖 numpy/onnx）."""
    pm = per_member_thresholds or {}

    def _m_thr(member: str, key: str, default_val: float) -> float:
        cfg = pm.get(member)
        if cfg and key in cfg:
            return float(cfg[key])
        return default_val

    for it in items:
        sim_mean = float(it.get("sim_mean", 0.0))
        sim_peak = float(it.get("sim_peak", sim_mean))
        best_member = str(it.get("best_member") or "")
        peak_member = str(it.get("peak_member") or best_member)
        eff_host_thr = _m_thr(best_member, "host_thr", host_thr)
        eff_peak_thr = _m_thr(peak_member, "peak_thr", peak_thr)
        if sim_mean >= eff_host_thr:
            it["speaker_label"] = "host"
            it["speaker_name"] = best_member
            it["reason"] = "direct"
        elif sim_peak >= eff_peak_thr:
            it["speaker_label"] = "mixed"
            it["speaker_name"] = peak_member
            it["reason"] = "peak"
        else:
            it["speaker_label"] = "external"
            it["speaker_name"] = ""
            it["reason"] = "low"

    n = len(items)
    for i, it in enumerate(items):
        if it["speaker_label"] != "external":
            continue
        start_i = float(it["start_sec"])
        end_i = float(it["end_sec"])
        member_sims = it.get("member_sims")

        def _neighbor_match(nb: Dict[str, Any], gap: float) -> Optional[Tuple[float, str]]:
            if gap > neighbor_gap:
                return None
            nb_sim = float(nb.get("sim_mean", 0.0))
            nb_name = str(nb.get("speaker_name") or nb.get("best_member") or "")
            eff_strong = _m_thr(nb_name, "strong_neighbor", strong_neighbor)
            if nb_sim < eff_strong:
                return None
            if isinstance(member_sims, dict) and nb_name:
                cur_sim_for_nb = float(member_sims.get(nb_name, 0.0))
            else:
                cur_best = str(it.get("best_member") or "")
                if cur_best and nb_name and cur_best != nb_name:
                    return None
                cur_sim_for_nb = float(it.get("sim_mean", 0.0))
            eff_floor = _m_thr(nb_name, "smooth_floor", smooth_floor)
            if cur_sim_for_nb >= eff_floor:
                return (nb_sim, nb_name)
            return None

        cand_prev = _neighbor_match(items[i - 1], start_i - float(items[i - 1]["end_sec"])) if i > 0 else None
        cand_next = _neighbor_match(items[i + 1], float(items[i + 1]["start_sec"]) - end_i) if i + 1 < n else None
        chosen = None
        if cand_prev and cand_next:
            chosen = cand_prev if cand_prev[0] >= cand_next[0] else cand_next
        else:
            chosen = cand_prev or cand_next
        if chosen is not None:
            it["speaker_label"] = "host"
            it["speaker_name"] = chosen[1]
            it["reason"] = "smooth"

    return items


def _parse_song_intervals_from_meta(raw_extra_meta: Any) -> Optional[List[Dict[str, Any]]]:
    """从 videos.extra_meta 解析 AST 持久化的 song_intervals 列表（旧存量无该键时返回 None）."""
    if raw_extra_meta is None:
        return None
    if isinstance(raw_extra_meta, dict):
        meta = raw_extra_meta
    elif isinstance(raw_extra_meta, str) and raw_extra_meta.strip():
        try:
            parsed = json.loads(raw_extra_meta)
            meta = parsed if isinstance(parsed, dict) else {}
        except Exception:
            return None
    else:
        return None
    if "song_intervals" not in meta:
        return None
    val = meta.get("song_intervals")
    if not isinstance(val, list):
        return None
    return [dict(x) for x in val if isinstance(x, dict) and "start_sec" in x and "end_sec" in x]


def sample_song_interval_windows(
    start_sec: float,
    end_sec: float,
    *,
    win_sec: float = 4.0,
    max_windows: int = 10,
    edge_pad_sec: float = 12.0,
) -> List[Tuple[float, float]]:
    """在单段歌曲区间内避开前奏/尾奏均匀采样若干短窗，用于 CAM++ 声纹识别."""
    st = float(start_sec)
    ed = float(end_sec)
    dur = ed - st
    if dur < 1.5:
        return []
    eff_win = min(float(win_sec), dur)
    # 歌曲较短时按比例收缩首尾避让区，保证至少采到核心人声段
    pad = min(float(edge_pad_sec), max(0.0, (dur - eff_win) * 0.18))
    core_st = st + pad
    core_ed = ed - pad
    span = core_ed - core_st
    if span <= eff_win + 0.5:
        mid = 0.5 * (st + ed)
        w0 = max(st, mid - 0.5 * eff_win)
        w1 = min(ed, w0 + eff_win)
        return [(round(w0, 2), round(w1, 2))]

    n_win = max(1, min(int(max_windows), int(span // (eff_win * 1.5)) + 1))
    if n_win == 1:
        mid = 0.5 * (core_st + core_ed)
        return [(round(mid - 0.5 * eff_win, 2), round(mid + 0.5 * eff_win, 2))]

    step = (span - eff_win) / (n_win - 1)
    windows: List[Tuple[float, float]] = []
    for i in range(n_win):
        w0 = core_st + i * step
        w1 = min(core_ed, w0 + eff_win)
        if w1 - w0 >= 1.2:
            windows.append((round(w0, 2), round(w1, 2)))
    return windows


def summarize_song_interval_voiceprint(
    window_sims: Sequence[Sequence[float]],
    member_names: Sequence[str],
    thrs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """汇总某段歌曲全部采样窗的 CAM++ 成员相似度，判定是否为主播演唱及歌手列表."""
    n = len(window_sims)
    if n == 0 or not member_names:
        return {
            "sv_windows": 0,
            "sv_host_ratio": 0.0,
            "sv_avg_sim": 0.0,
            "sv_max_sim": 0.0,
            "sv_singers": [],
        }

    eff_thrs = thrs or DEFAULT_THRESHOLDS
    default_host_thr = float(eff_thrs.get("host_thr", DEFAULT_THRESHOLDS["host_thr"]))
    pm = eff_thrs.get("per_member") if isinstance(eff_thrs.get("per_member"), dict) else {}

    def _host_thr(m_name: str) -> float:
        cfg = pm.get(m_name)
        if isinstance(cfg, dict) and "host_thr" in cfg:
            return float(cfg["host_thr"])
        return default_host_thr

    best_sims: List[float] = []
    host_hits = 0
    singer_counts: Dict[str, int] = {}

    for row in window_sims:
        if not row:
            continue
        best_idx = 0
        best_val = float(row[0])
        for j in range(1, min(len(row), len(member_names))):
            v = float(row[j])
            if v > best_val:
                best_val = v
                best_idx = j
        best_member = str(member_names[best_idx])
        best_sims.append(best_val)
        if best_val >= _host_thr(best_member):
            host_hits += 1
            singer_counts[best_member] = singer_counts.get(best_member, 0) + 1

    valid_n = len(best_sims)
    if valid_n == 0:
        return {
            "sv_windows": 0,
            "sv_host_ratio": 0.0,
            "sv_avg_sim": 0.0,
            "sv_max_sim": 0.0,
            "sv_singers": [],
        }

    # 至少命中 2 个窗，或当总窗数 <= 4 时命中 >= 1 窗，避免单窗偶然噪音污染歌手名单
    min_singer_hits = 2 if valid_n >= 5 else 1
    singers = [
        name
        for name, cnt in sorted(singer_counts.items(), key=lambda kv: kv[1], reverse=True)
        if cnt >= min_singer_hits
    ]
    return {
        "sv_windows": valid_n,
        "sv_host_ratio": round(host_hits / valid_n, 3),
        "sv_avg_sim": round(sum(best_sims) / valid_n, 4),
        "sv_max_sim": round(max(best_sims), 4),
        "sv_singers": singers,
    }


def _require_numpy():
    try:
        import numpy as np  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "声纹识别需要安装本地可选依赖：pip install -r requirements-sv.txt"
        ) from exc
    return np


def _require_sv_deps():
    np = _require_numpy()
    try:
        import sherpa_onnx  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "声纹识别需要安装本地可选依赖：pip install -r requirements-sv.txt"
        ) from exc
    return np, sherpa_onnx


def _extract_kaldi_fbank(mono: Any, sr: int = 16000) -> Any:
    """用与 sherpa-onnx 完全一致的 Kaldi 80 维 Fbank 参数提取整段特征并做全局均值归一化."""
    np = _require_numpy()
    import kaldi_native_fbank as knf  # type: ignore

    if len(mono) < int(0.4 * sr):
        return None
    opts = knf.FbankOptions()
    opts.frame_opts.dither = 0.0
    opts.frame_opts.snip_edges = False
    opts.frame_opts.samp_freq = float(sr)
    opts.mel_opts.num_bins = 80
    opts.mel_opts.low_freq = 20.0
    opts.mel_opts.high_freq = -400.0
    fb = knf.OnlineFbank(opts)
    fb.accept_waveform(sr, mono)
    fb.input_finished()
    n_frames = fb.num_frames_ready
    if n_frames <= 0:
        return None
    feats = np.asarray([fb.get_frame(i) for i in range(n_frames)], dtype=np.float32)
    feats -= feats.mean(axis=0, keepdims=True)
    return feats


_FIXED_GPU_BUCKETS = (60, 90, 120, 140, 150, 155, 165, 180, 220, 260, 320, 400, 500, 650, 850)


def _pick_gpu_bucket(n_frames: int) -> int:
    for b in _FIXED_GPU_BUCKETS:
        if n_frames <= b:
            return b
    # 注册等旧调用者可能传入长录音，生产字幕已在切片时分段。
    return _FIXED_GPU_BUCKETS[-1]


def _fit_fbank_to_bucket(feat: Any, target_t: int) -> Any:
    np = _require_numpy()
    cur_t = int(feat.shape[0])
    if cur_t == target_t:
        return feat
    if cur_t > target_t:
        off = (cur_t - target_t) // 2
        out = feat[off : off + target_t].copy()
    else:
        reps = (target_t + cur_t - 1) // cur_t
        out = np.tile(feat, (reps, 1))[:target_t].copy()
    out -= out.mean(axis=0, keepdims=True)
    return out


class _OnnxBatchExtractor:
    """基于 onnxruntime-gpu + kaldi-native-fbank 的高精度 GPU 批量声纹提取器（与 sherpa-onnx 同分布）."""

    def __init__(self, model_path: Path, *, device: str = "auto", num_threads: int = 4) -> None:
        register_windows_cuda_dlls()
        import kaldi_native_fbank  # noqa: F401
        import onnxruntime as ort  # type: ignore

        if hasattr(ort, "preload_dlls") and device != "cpu":
            try:
                ort.preload_dlls(cuda=True, cudnn=True)
            except Exception:
                pass

        sess_opts = ort.SessionOptions()
        sess_opts.log_severity_level = 3
        sess_opts.intra_op_num_threads = max(1, int(num_threads))
        providers: List[Any] = (
            ["CPUExecutionProvider"]
            if device == "cpu"
            else [
                ("CUDAExecutionProvider", {"cudnn_conv_algo_search": "HEURISTIC"}),
                "CPUExecutionProvider",
            ]
        )
        self.session = ort.InferenceSession(str(model_path), sess_options=sess_opts, providers=providers)
        self.active_providers = list(self.session.get_providers())
        self.using_cuda = "CUDAExecutionProvider" in self.active_providers
        self.input_name = self.session.get_inputs()[0].name

    def compute_batch_from_fbanks(self, fbanks: Sequence[Any], *, batch_size: int = 64) -> Any:
        """按固定长度桶 + 固定 batch 尺寸批量送入 GPU（避免 cuDNN 动态 shape 反复重编译，速度提升 30x）."""
        np = _require_numpy()
        n = len(fbanks)
        if n == 0:
            return np.zeros((0, 192), dtype=np.float32)

        buckets: Dict[int, List[int]] = defaultdict(list)
        for idx, feat in enumerate(fbanks):
            buckets[_pick_gpu_bucket(int(feat.shape[0]))].append(idx)

        out = np.zeros((n, 192), dtype=np.float32)
        bs = max(1, int(batch_size))
        for t_len, idxs in buckets.items():
            for off in range(0, len(idxs), bs):
                chunk_idx = idxs[off : off + bs]
                fitted = [_fit_fbank_to_bucket(fbanks[i], t_len) for i in chunk_idx]
                real_k = len(fitted)
                if self.using_cuda and real_k < bs:
                    # 补齐固定 batch_size 避免尾批触发 cuDNN 新 shape 重建
                    fitted.extend([fitted[-1]] * (bs - real_k))
                x = np.stack(fitted, axis=0)
                emb = self.session.run(None, {self.input_name: x})[0][:real_k].astype(np.float32)
                norms = np.linalg.norm(emb, axis=1, keepdims=True)
                emb = emb / np.maximum(norms, 1e-8)
                out[chunk_idx] = emb
        return out

    def compute_single(self, mono: Any, sr: int = 16000) -> Any:
        feat = _extract_kaldi_fbank(mono, sr=sr)
        if feat is None:
            return None
        return self.compute_batch_from_fbanks([feat], batch_size=1)[0]


def _create_sv_engine(
    model_path: Path,
    *,
    device: str = "auto",
    num_threads: int = 4,
    progress_cb: Optional[ProgressCallback] = None,
) -> Tuple[str, Any]:
    """优先创建 GPU 批量提取器；若无 CUDA 或缺少可选包则自动回退 sherpa-onnx CPU."""
    if device in ("auto", "cuda"):
        try:
            eng = _OnnxBatchExtractor(model_path, device=device, num_threads=num_threads)
            if eng.using_cuda:
                if progress_cb:
                    progress_cb("声纹引擎已就绪: onnxruntime-gpu (CUDAExecutionProvider, 批量 GPU 推理)")
                return "onnx_gpu", eng
            if device == "cuda":
                raise RuntimeError("指定了 --device cuda，但 onnxruntime 未能启用 CUDAExecutionProvider")
        except Exception as exc:
            if device == "cuda":
                raise
            if progress_cb:
                progress_cb(f"未启用 CUDA 批量加速（{exc}），自动回退 CPU 模式...")

    _, sherpa_onnx = _require_sv_deps()
    cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(model_path),
        num_threads=max(1, int(num_threads)),
        debug=False,
        provider="cpu",
    )
    if progress_cb:
        progress_cb(f"声纹引擎已就绪: sherpa-onnx (CPU, threads={num_threads})")
    return "sherpa_cpu", sherpa_onnx.SpeakerEmbeddingExtractor(cfg)


def _find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("未找到 ffmpeg 可执行文件，请确认 ffmpeg 已加入系统 PATH。")
    return found


def ensure_campplus_model(
    model_path: Path = DEFAULT_MODEL_PATH,
    *,
    progress_cb: Optional[ProgressCallback] = None,
) -> Path:
    """确认本地存在 CAM++ ONNX 模型，缺失时自动从官方 Release（含镜像兜底）下载."""
    env_override = os.getenv("ZJ_SV_MODEL_PATH", "").strip()
    if env_override:
        p = Path(env_override)
        if p.exists():
            return p
    if model_path.exists() and model_path.stat().st_size > 10_000_000:
        return model_path

    model_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = model_path.with_suffix(".onnx.part")
    last_err: Optional[Exception] = None
    for url in DEFAULT_MODEL_URLS:
        try:
            if progress_cb:
                progress_cb(f"正在下载 CAM++ 声纹模型: {url}")
            with httpx.stream("GET", url, timeout=120.0, follow_redirects=True) as resp:
                resp.raise_for_status()
                with tmp_path.open("wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=131072):
                        if chunk:
                            f.write(chunk)
            if tmp_path.exists() and tmp_path.stat().st_size > 10_000_000:
                tmp_path.replace(model_path)
                return model_path
        except Exception as exc:
            last_err = exc
            tmp_path.unlink(missing_ok=True)
    raise RuntimeError(f"无法下载 CAM++ 声纹模型到 {model_path}: {last_err}")


def _create_extractor(model_path: Path, num_threads: int = 4):
    _, sherpa_onnx = _require_sv_deps()
    cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(model_path),
        num_threads=max(1, int(num_threads)),
        debug=False,
        provider="cpu",
    )
    return sherpa_onnx.SpeakerEmbeddingExtractor(cfg)


def _compute_embedding(extractor: Any, mono: Any, sr: int):
    np, _ = _require_sv_deps()
    if len(mono) < int(0.4 * sr):
        return None
    stream = extractor.create_stream()
    stream.accept_waveform(sample_rate=sr, waveform=mono.tolist())
    stream.input_finished()
    if not extractor.is_ready(stream):
        return None
    emb = np.array(extractor.compute(stream), dtype=np.float32)
    norm = float(np.linalg.norm(emb))
    if norm < 1e-8:
        return None
    return emb / norm


def _slice_mono(mono: Any, sr: int, rel_s: float, rel_e: float, min_dur: float = 1.4):
    total_dur = len(mono) / sr
    s = max(0.0, rel_s)
    e = min(total_dur, rel_e)
    raw_seg = mono[int(s * sr) : int(e * sr)]
    dur = e - s
    if dur < min_dur:
        pad = 0.5 * (min_dur - dur)
        s_p = max(0.0, s - pad)
        e_p = min(total_dur, e + pad)
        emb_seg = mono[int(s_p * sr) : int(e_p * sr)]
    else:
        emb_seg = raw_seg
    return raw_seg, emb_seg


def _load_mono_wav(wav_path: Path):
    np, _ = _require_sv_deps()
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        if sr != 16000 or ch != 1:
            raise RuntimeError(f"WAV 格式不符，期望 16kHz 单声道，实际 sr={sr}, ch={ch}")
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    return arr, sr


def _extract_bili_audio_wav(
    bili: BilibiliClient,
    bvid: str,
    cid: int,
    out_wav: Path,
    *,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
) -> Path:
    """下载 B 站纯音频 DASH 流并转为 16kHz 单声道 WAV（指定时间段时优先远端快速 seek）."""
    ffmpeg = _find_ffmpeg()
    urls = bili.get_audio_stream_urls(bvid, cid)
    if not urls:
        raise RuntimeError(f"未获取到音频流 URL: {bvid} (cid={cid})")

    if start_sec is not None and end_sec is not None and end_sec > start_sec:
        dur = end_sec - start_sec
        headers = (
            f"User-Agent: {DEFAULT_UA}\r\n"
            f"Referer: https://www.bilibili.com/video/{bvid}/\r\n"
            "Origin: https://www.bilibili.com\r\n"
        )
        for url in urls:
            cmd = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-headers",
                headers,
                "-ss",
                f"{start_sec:.2f}",
                "-t",
                f"{dur:.2f}",
                "-i",
                url,
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(out_wav),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode == 0 and out_wav.exists() and out_wav.stat().st_size > 16000:
                return out_wav

    tmp_raw = out_wav.with_suffix(".m4a")
    try:
        bili.download_stream_file(urls, tmp_raw, bvid=bvid)
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
        if start_sec is not None and end_sec is not None and end_sec > start_sec:
            cmd.extend(["-ss", f"{start_sec:.2f}", "-t", f"{end_sec - start_sec:.2f}"])
        cmd.extend(
            [
                "-i",
                str(tmp_raw),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(out_wav),
            ]
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not out_wav.exists() or out_wav.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg 音频转码失败: {proc.stderr.strip()}")
        return out_wav
    finally:
        tmp_raw.unlink(missing_ok=True)


def enroll_member_voiceprint(
    db: CorpusDB,
    cfg: AppConfig,
    up_name: str,
    bvid: str,
    page: int,
    start_sec: float,
    end_sec: float,
    *,
    voiceprints_path: Path = DEFAULT_VOICEPRINTS_PATH,
    model_path: Path = DEFAULT_MODEL_PATH,
    num_threads: int = 4,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """用指定成员的一段干净单播片段提取并更新其 CAM++ 声纹模板."""
    np, _ = _require_sv_deps()
    resolved_up = cfg.resolve_up_name(raw_name=up_name)
    model_file = ensure_campplus_model(model_path, progress_cb=progress_cb)
    extractor = _create_extractor(model_file, num_threads=num_threads)

    with BilibiliClient(
        cookie=cfg.bilibili_cookie,
        delay=cfg.request_delay,
        jitter=cfg.request_jitter,
        max_retries=cfg.max_retries,
    ) as bili:
        vinfo = bili.get_video_info(bvid)
        pinfo = next((p for p in vinfo.pages if p.page == page), None)
        if pinfo is None:
            raise ValueError(f"{bvid} 不存在分 P {page}")

        # 读取本地库已有字幕时间轴（需先通过 Qwen3-ASR 完成该分 P 转录）
        subs: List[Tuple[float, float]] = []
        if db.db_path.exists():
            db.init_db()
            with db.session() as conn:
                rows = conn.execute(
                    """
                    SELECT start_sec, end_sec FROM subtitles
                     WHERE bvid = ? AND page = ? AND start_sec >= ? AND end_sec <= ?
                     ORDER BY start_sec ASC
                    """,
                    (bvid, page, start_sec, end_sec),
                ).fetchall()
                subs = [(float(r["start_sec"]), float(r["end_sec"])) for r in rows]

        if len(subs) < 5:
            raise RuntimeError(
                f"{bvid} P{page} [{start_sec:.0f}s~{end_sec:.0f}s] 本地字幕不足 5 条，"
                "请先用 Qwen3-ASR 完成该分 P 转录"
            )

        with tempfile.TemporaryDirectory(prefix="sv_enroll_") as td:
            wav_path = Path(td) / "clean.wav"
            if progress_cb:
                progress_cb(
                    f"提取参考音频: {resolved_up} {bvid} P{page} ({start_sec:.0f}s~{end_sec:.0f}s)..."
                )
            _extract_bili_audio_wav(
                bili, bvid, pinfo.cid, wav_path, start_sec=start_sec, end_sec=end_sec
            )
            mono, sr = _load_mono_wav(wav_path)

    embs: List[Any] = []
    durs: List[float] = []
    rmss: List[float] = []
    for s, e in subs:
        raw_seg, emb_seg = _slice_mono(mono, sr, s - start_sec, e - start_sec)
        if len(raw_seg) == 0:
            continue
        rms = float(np.sqrt(np.mean(raw_seg * raw_seg) + 1e-12))
        emb = _compute_embedding(extractor, emb_seg, sr)
        if emb is not None:
            embs.append(emb)
            durs.append(e - s)
            rmss.append(rms)

    if len(embs) < 5:
        raise RuntimeError(f"可提取声纹的有效片段不足 5 条（实际 {len(embs)} 条）")

    mat = np.stack(embs, axis=0)
    durs_arr = np.array(durs)
    rmss_arr = np.array(rmss)
    mask = (durs_arr >= 1.8) & (rmss_arr >= 0.015)
    ref_mat = mat[mask] if int(mask.sum()) >= 20 else mat
    mean_v = ref_mat.mean(axis=0)
    mean_v /= np.linalg.norm(mean_v) + 1e-8
    sims = ref_mat @ mean_v
    cutoff = float(np.percentile(sims, 20))
    core = ref_mat[sims >= cutoff]
    centroid = core.mean(axis=0)
    centroid /= np.linalg.norm(centroid) + 1e-8

    self_sims = mat @ centroid
    p50 = round(float(np.percentile(self_sims, 50)), 4)
    p10 = round(float(np.percentile(self_sims, 10)), 4)

    vp_data = load_voiceprints(voiceprints_path)
    vp_data["model"] = model_file.name
    vp_data["dim"] = int(centroid.shape[0])
    existing_entry = vp_data["members"].get(resolved_up) or {}
    existing_subs = list(existing_entry.get("sub_embeddings") or [])
    new_entry = {
        "bvid": bvid,
        "page": int(page),
        "start_sec": round(float(start_sec), 2),
        "end_sec": round(float(end_sec), 2),
        "ref_count": int(len(core)),
        "clean_p50": p50,
        "clean_p10": p10,
        "embedding": [round(float(x), 6) for x in centroid.tolist()],
    }
    if existing_subs:
        new_entry["sub_embeddings"] = existing_subs
    vp_data["members"][resolved_up] = new_entry
    save_voiceprints(vp_data, voiceprints_path)

    return {
        "status": "ok",
        "up_name": resolved_up,
        "bvid": bvid,
        "page": page,
        "lines_used": len(embs),
        "core_count": int(len(core)),
        "clean_p50": p50,
        "clean_p10": p10,
        "voiceprints_path": str(voiceprints_path),
    }


@dataclass
class VoiceprintScoreSummary:
    parts_selected: int = 0
    parts_scored: int = 0
    parts_skipped: int = 0
    parts_failed: int = 0
    lines_total: int = 0
    lines_host: int = 0
    lines_mixed: int = 0
    lines_external: int = 0
    lines_unknown: int = 0
    elapsed_sec: float = 0.0
    errors: List[str] = field(default_factory=list)


def list_voiceprint_targets(
    db: CorpusDB,
    *,
    bvid: Optional[str] = None,
    page: Optional[int] = None,
    up_name: Optional[str] = None,
    re_only: bool = False,
    force: bool = False,
    upgrade_v2: bool = False,
    limit: Optional[int] = 10,
) -> List[Dict[str, Any]]:
    """查询待执行声纹打分的已入库视频分 P."""
    db.init_db()
    clauses = ["subtitle_status = 'ok'", "line_count > 0"]
    params: List[Any] = []
    if bvid:
        clauses.append("bvid = ?")
        params.append(bvid.strip())
    if page is not None:
        clauses.append("page = ?")
        params.append(int(page))
    if up_name:
        clauses.append("up_name = ?")
        params.append(up_name.strip())
    if not force and not upgrade_v2:
        clauses.append("(voiceprint_status IS NULL OR voiceprint_status = '' OR voiceprint_status = 'none')")

    with db.session() as conn:
        rows = conn.execute(
            f"""
            SELECT bvid, page, cid, up_name, title, part_title, pub_date,
                   duration_sec, line_count, voiceprint_status, extra_meta
              FROM videos
             WHERE {' AND '.join(clauses)}
             ORDER BY pub_date DESC, bvid DESC, page ASC
            """,
            params,
        ).fetchall()

    targets = [dict(r) for r in rows]
    if upgrade_v2 and not force:
        filtered: List[Dict[str, Any]] = []
        for t in targets:
            try:
                meta = _metadata(t.get("extra_meta"))
            except ValueError:
                meta = {}
            vp_meta = meta.get("voiceprint") if isinstance(meta.get("voiceprint"), dict) else {}
            if vp_meta.get("version") != 2 or str(t.get("voiceprint_status") or "") != "done":
                filtered.append(t)
        targets = filtered
    if re_only and not bvid:
        targets = [t for t in targets if is_re_watch_title(str(t.get("title") or ""))]
    if limit is not None and limit > 0:
        targets = targets[:limit]
    return targets


FEATURE_VERSION = "v2_campplus"


def _safe_slice(mono, sr, rows, i):
    """限制补帧边界，按 20ms RMS 裁剪并保留 80ms 上下文。"""
    np = _require_numpy()
    s, e = (round(rows[i][k] * sr) for k in ("start_sec", "end_sec"))
    pad = max(0, (round(1.4 * sr) - (e - s)) // 2) if e - s >= .4 * sr else 0
    lo = max(0, s - pad, round(rows[i-1]["end_sec"] * sr) if i else 0)
    hi = min(len(mono), e + pad, round(rows[i+1]["start_sec"] * sr) if i+1 < len(rows) else len(mono))
    raw = mono[max(lo, s):max(0, min(hi, e))]
    x = mono[lo:max(lo, hi)]
    frame = round(.02 * sr)
    n = len(x) // frame
    if n < 5:
        return raw, x[:0], 0.
    power = np.mean(x[:frame*n].reshape(n, frame)**2, axis=1)
    p90 = float(np.percentile(power, 90))
    active = np.flatnonzero(power > max(1e-6, p90 * .003))
    if len(active) < 5:
        return raw, x[:0], math.sqrt(p90)
    left = max(0, (active[0] - 4) * frame)
    right = min(len(x), (active[-1] + 5) * frame)
    trimmed = x[left:right]
    if len(trimmed) < .4 * sr:
        trimmed = np.pad(trimmed, (0, round(.4 * sr) - len(trimmed)))
    return raw, trimmed, math.sqrt(p90)


def _prepare_part_fbanks(mono, sr, sub_rows, *, song_intervals=None, cpu=False):
    """预取 GPU 特征，或为 sherpa 保留完全相同的波形切片。"""
    np = _require_numpy()
    pack = {k: [] for k in ("chunks", "index", "windows", "wi", "rms", "p90", "songs", "si")}

    def prepare(x):
        return x if cpu else _extract_kaldi_fbank(x, sr)

    win = round(sr * 1.5)
    for i in range(len(sub_rows)):
        raw, x, p90 = _safe_slice(mono, sr, sub_rows, i)
        pack["p90"].append(p90)
        if not len(x):
            continue
        for piece in np.array_split(x, math.ceil(len(x) / (sr * 8.5))):
            pack["chunks"].append(prepare(piece))
            pack["index"].append(i)
        if len(raw) >= 3 * sr:
            for off in range(0, len(raw) - win + 1, sr // 2):
                w = raw[off:off+win]
                pack["windows"].append(prepare(w))
                pack["wi"].append(i)
                pack["rms"].append(np.sqrt(np.mean(w*w)))
    for i, iv in enumerate(song_intervals or []):
        if iv.get("kind") == "instrumental":
            continue
        for a, b in sample_song_interval_windows(float(iv["start_sec"]), float(iv["end_sec"])):
            _, seg = _slice_mono(mono, sr, a, b, min_dur=1.4)
            if len(seg) >= .4 * sr:
                pack["songs"].append(prepare(seg))
                pack["si"].append(i)
    return pack


def _extract_features(pack, engine_kind, engine, batch_size, sr, dim):
    np = _require_numpy()
    from .voiceprint_guard import normalize

    def embed(chunks):
        if not chunks:
            return np.zeros((0, dim), np.float32)
        if engine_kind == "onnx_gpu":
            return engine.compute_batch_from_fbanks(chunks, batch_size=batch_size)
        output = np.zeros((len(chunks), dim), np.float32)
        for i, piece in enumerate(chunks):
            emb = _compute_embedding(engine, piece, sr)
            if emb is not None:
                output[i] = emb
        return output

    x = np.zeros((len(pack["p90"]), dim), np.float32)
    np.add.at(x, np.asarray(pack["index"], dtype=int), embed(pack["chunks"]))
    # 首判和重判从完全相同的 FP16 输入恢复。保留滑窗向量，允许更换静态模板。
    features = {
        "X_fp16": normalize(x).astype(np.float16),
        "W_fp16": embed(pack["windows"]).astype(np.float16),
        "wi": np.asarray(pack["wi"], dtype=np.int32),
        "rms": np.asarray(pack["rms"], dtype=np.float32),
        "p90": np.asarray(pack["p90"], dtype=np.float32),
    }
    return features, embed(pack["songs"])


def _file_sha(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _cache_path(bvid, page):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", bvid):
        raise ValueError("无效的声纹缓存标识")
    root = Path(os.getenv("ZJ_SV_CACHE_DIR") or PROJECT_ROOT / "data/cache/voiceprint" / FEATURE_VERSION)
    return root / f"{bvid}_p{int(page)}.npz"


def _timeline(rows):
    # 文本纠错及缓存库合入导致的 id 重排不改变音频。始终按时间顺序映射到当前库 id。
    times = [(r["start_sec"], r["end_sec"]) for r in rows]
    return hashlib.sha1(json.dumps(times, separators=(",", ":")).encode()).hexdigest()


def _write_cache(path, rows, features, model_sha):
    np = _require_numpy()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        data = Path(tmp) / path.name
        np.savez(data, **features)
        info = {
            "feature_version": FEATURE_VERSION, "model_sha": model_sha, "npz_sha": _file_sha(data),
            "subtitle_digest": _timeline(rows), "sub_ids": [r["id"] for r in rows],
            "arrays": {k: list(arr.shape) for k, arr in features.items()},
        }
        data.with_suffix(".json").write_text(json.dumps(info), encoding="utf8")
        data.replace(path)
        data.with_suffix(".json").replace(path.with_suffix(".json"))


class VoiceprintCacheMiss(ValueError):
    """缓存缺失、过期或损坏，不能直接重判。"""


def _read_cache(path, rows, model_sha, dim):
    np = _require_numpy()
    try:
        info = json.loads(path.with_suffix(".json").read_text(encoding="utf8"))
        if (info["feature_version"] != FEATURE_VERSION or info["subtitle_digest"] != _timeline(rows)
                or len(info["sub_ids"]) != len(rows) or info["model_sha"] != model_sha):
            raise ValueError("版本、模型或字幕时间轴不匹配")
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != info["npz_sha"]:
                raise ValueError("向量文件校验失败")
            f.seek(0)
            with np.load(f, allow_pickle=False) as archive:
                data = {k: archive[k] for k in ("X_fp16", "W_fp16", "wi", "rms", "p90")}
        n, w = len(rows), len(data["wi"])
        if (data["X_fp16"].shape != (n, dim) or data["W_fp16"].shape != (w, dim)
                or data["p90"].shape != (n,) or data["rms"].shape != (w,) or data["wi"].shape != (w,)
                or (data["wi"] < 0).any() or (data["wi"] >= n).any()
                or not all(np.isfinite(a).all() for a in data.values())):
            raise ValueError("缓存数组无效")
        return data
    except (OSError, ValueError, KeyError, TypeError, EOFError, BadZipFile) as exc:
        raise VoiceprintCacheMiss(f"声纹缓存不可用: {exc}") from exc


def _revision_time():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _metadata(raw):
    meta = json.loads(raw or "{}") if isinstance(raw, str) else dict(raw or {})
    if not isinstance(meta, dict):
        raise ValueError("分 P extra_meta 格式错误")
    return meta


def _part_rows(conn, bvid, page):
    return conn.execute(
        """SELECT id, start_sec, end_sec, speaker_locked, speaker_label, speaker_sim, speaker_name
             FROM subtitles WHERE bvid=? AND page=? ORDER BY start_sec, id""", (bvid, page)
    ).fetchall()


def _save_decisions(db, conn, bvid, page, rows, features, names, mat, owners, thrs, song_updates=None):
    from .voiceprint_guard import decide
    np = _require_numpy()
    vid = db.get_video(bvid, page, connection=conn)
    meta = _metadata(vid["extra_meta"])
    t = np.asarray([r["start_sec"] for r in rows])
    end = np.asarray([r["end_sec"] for r in rows])
    results, summary = decide(features, t, end, vid["up_name"], names, mat, owners, thrs,
                              meta.get("voiceprint_override") or {})
    meta["voiceprint"] = {**(meta.get("voiceprint") or {}), **summary, "feature_version": FEATURE_VERSION}
    song_count = 0
    for iv in meta.get("song_intervals") or []:
        if isinstance(iv, dict) and song_updates:
            key = (iv.get("start_sec"), iv.get("end_sec"), iv.get("kind", "song"))
            if key in song_updates:
                iv.update(song_updates[key])
                song_count += 1
    changes = []
    counts, by_member = Counter(), Counter()
    for row, result in zip(rows, results, strict=True):
        old = (row["speaker_label"], row["speaker_sim"], row["speaker_name"])
        if row["speaker_locked"]:
            result = old
        elif old != result:
            changes.append((row["id"], *result))
        counts[result[0]] += 1
        if result[2]:
            by_member[result[2]] += 1
    db.update_part_voiceprint_scores(bvid, page, changes, connection=conn,
                                     extra_meta_json=json.dumps(meta, ensure_ascii=False, separators=(",", ":")))
    scene = refresh_part_group_scene_tag(db, bvid, page, connection=conn)
    # 场景刷新使用秒级时间戳。快速覆盖/撤销需在同一秒内仍能触发差量。
    conn.execute("UPDATE videos SET updated_at=? WHERE bvid=? AND page=?", (_revision_time(), bvid, page))
    return {
        "bvid": bvid, "page": page, "up_name": vid["up_name"], "total": len(rows), "changed": len(changes),
        **{k: counts[k] for k in VALID_SPEAKER_LABELS}, "by_member": dict(by_member),
        "scene_type": scene["scene_type"], "song_intervals_scored": song_count, "voiceprint": summary,
    }


def _resolve_model_path(model_path: Optional[Path] = None) -> Path:
    env_override = os.getenv("ZJ_SV_MODEL_PATH", "").strip()
    if env_override:
        p = Path(env_override)
        if p.exists():
            return p
    return Path(model_path) if model_path is not None else DEFAULT_MODEL_PATH


def rescore_part_from_cache(db, bvid, page, *, voiceprints_path=DEFAULT_VOICEPRINTS_PATH,
                            model_path=None, connection=None):
    model_path = _resolve_model_path(model_path)
    start = time.perf_counter()
    vp = load_voiceprints(voiceprints_path)
    names, mat, owners = build_member_prototype_matrix(vp["members"])
    if not Path(model_path).is_file():
        raise VoiceprintCacheMiss("缺少本地 CAM++ 模型，无法校验缓存")
    with (nullcontext(connection) if connection is not None else db.session()) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        rows = _part_rows(conn, bvid, page)
        data = _read_cache(_cache_path(bvid, page), rows, _file_sha(model_path), mat.shape[1])
        result = _save_decisions(db, conn, bvid, page, rows, data, names, mat, owners, vp["thresholds"])
    result["elapsed_sec"] = round(time.perf_counter() - start, 4)
    return result


def _validate_override(rule, owner, *, interval=False):
    names = load_voiceprints()["members"]
    allowed = {"confirmed_members", "excluded_members", "disable_guest", "force_solo", "note"}
    allowed.update({"start_sec", "end_sec"} if interval else {"intervals", "updated_at"})
    if not isinstance(rule, dict) or set(rule) - allowed:
        raise ValueError("声纹覆盖字段无效")
    for key in ("confirmed_members", "excluded_members"):
        values = rule.get(key, [])
        if not isinstance(values, list) or any(not isinstance(m, str) or m not in names for m in values):
            raise ValueError(f"{key} 必须是已注册成员列表")
    confirmed = set(rule.get("confirmed_members", []))
    excluded = set(rule.get("excluded_members", []))
    if confirmed & excluded:
        raise ValueError("确认和排除名单不能重叠")
    if not isinstance(rule.get("note", ""), str):
        raise ValueError("note 必须为文本")
    for key in ("disable_guest", "force_solo"):
        if key in rule and not isinstance(rule[key], bool):
            raise ValueError(f"{key} 必须为布尔值")
    if rule.get("force_solo") and (owner not in names or owner in excluded or confirmed - {owner}):
        raise ValueError("强制单播与成员设置冲突")
    if interval:
        start, end = rule.get("start_sec"), rule.get("end_sec")
        if (not all(type(x) in (float, int) and math.isfinite(x) for x in (start, end))
                or not 0 <= start < end):
            raise ValueError("覆盖区间须满足 0 <= start_sec < end_sec")
    else:
        if not isinstance(rule.get("intervals", []), list):
            raise ValueError("intervals 必须为区间列表")
        for item in rule.get("intervals", []):
            _validate_override(item, owner, interval=True)


def get_voiceprint_override(db, bvid, page):
    vid = db.get_video(bvid, page)
    if not vid:
        raise LookupError("分 P 不存在")
    return _metadata(vid["extra_meta"]).get("voiceprint_override")


def set_voiceprint_override(db, bvid, page, rule=None, *, clear=False, rescore=False):
    """整体替换/撤销人工规则。缓存缺失仍保存规则，重判异常则整笔回滚。"""
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        vid = db.get_video(bvid, page, connection=conn)
        if not vid:
            raise LookupError("分 P 不存在")
        meta = _metadata(vid["extra_meta"])
        now = _revision_time()
        if clear:
            meta.pop("voiceprint_override", None)
        else:
            _validate_override(rule, vid["up_name"])
            meta["voiceprint_override"] = {**rule, "updated_at": now}
        conn.execute("UPDATE videos SET extra_meta=?, updated_at=? WHERE bvid=? AND page=?",
                     (json.dumps(meta, ensure_ascii=False), now, bvid, page))
        result = {"bvid": bvid, "page": page, "voiceprint_override": meta.get("voiceprint_override"),
                  "rescored": False}
        if rescore:
            try:
                result["rescore"] = rescore_part_from_cache(db, bvid, page, connection=conn)
                result["rescored"] = True
            except VoiceprintCacheMiss as exc:
                result["cache_miss"] = str(exc)
        return result


def _score_prefetched_part(
    db: CorpusDB,
    bvid: str,
    page: int,
    up_name: str,
    sub_rows: Sequence[Any],
    *,
    engine_kind: str,
    engine: Any,
    vp_mat: Any,
    member_names: Sequence[str],
    thrs: Dict[str, Any],
    proto_member_idx: Optional[Sequence[int]] = None,
    batch_size: int = 64,
    precomputed_pack: Optional[Dict[str, Any]] = None,
    mono: Any = None,
    sr: int = 16000,
    elapsed_dl: float = 0.0,
    raw_extra_meta: Optional[Any] = None,
    progress_cb: Optional[ProgressCallback] = None,
    write_cache: bool = True,
    model_path: Path = DEFAULT_MODEL_PATH,
) -> Dict[str, Any]:
    start = time.perf_counter()
    intervals = _parse_song_intervals_from_meta(raw_extra_meta) or []
    pack = precomputed_pack or _prepare_part_fbanks(
        mono, sr, sub_rows, song_intervals=intervals, cpu=engine_kind != "onnx_gpu"
    )
    if "whole_fbanks" in pack:
        # 兼容旧预取调用者。旧包无 RMS，不把低分窗当外部语音，也不复用为 v2 缓存。
        positions = {r["id"]: i for i, r in enumerate(sub_rows)}
        index = [positions[item[0]] for item in pack["whole_meta"]]
        pack = {
            "chunks": pack["whole_fbanks"], "index": index, "windows": pack["win_fbanks"],
            "wi": [index[i] for i in pack["win_owners"]], "rms": [0.] * len(pack["win_owners"]),
            "p90": [0.] * len(sub_rows), "songs": pack.get("song_win_fbanks", []),
            "si": pack.get("song_win_owners", []),
        }
        write_cache = False
    features, songs = _extract_features(pack, engine_kind, engine, batch_size, sr, vp_mat.shape[1])
    owners = proto_member_idx if proto_member_idx is not None else list(range(len(member_names)))
    song_updates = {}
    if len(songs):
        by_interval = defaultdict(list)
        scores = reduce_prototype_sims(songs @ vp_mat.T, owners, len(member_names))
        for idx, vec, score in zip(pack["si"], songs, scores):
            if vec.any():
                by_interval[idx].append(score.tolist())
        for idx, values in by_interval.items():
            iv = intervals[idx]
            key = (iv["start_sec"], iv["end_sec"], iv.get("kind", "song"))
            song_updates[key] = summarize_song_interval_voiceprint(values, member_names, thrs)
    if write_cache:
        _write_cache(_cache_path(bvid, page), sub_rows, features, _file_sha(model_path))
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = _part_rows(conn, bvid, page)
        if _timeline(rows) != _timeline(sub_rows):
            raise ValueError("推理期间字幕时间轴变化，请重新打分")
        result = _save_decisions(db, conn, bvid, page, rows, features, member_names, vp_mat, owners,
                                 thrs, song_updates)
    result["elapsed_sec"] = round(elapsed_dl + time.perf_counter() - start, 2)
    if progress_cb:
        progress_cb(f"[OK] {up_name} {bvid} P{page}: " + json.dumps(result, ensure_ascii=False))
    return result


def _load_part_mono_audio(
    bili: BilibiliClient,
    bvid: str,
    page: int,
    cid: Any,
    raw_extra_meta: Any,
    *,
    keep_audio: bool = False,
) -> Tuple[Any, int]:
    """统一加载单分 P 16kHz 单声道音频（支持 OSS 共享缓存 WAV 与 B 站 DASH 流）."""
    oss_meta = parse_oss_meta_from_video(raw_extra_meta)
    if is_oss_bvid(bvid) or oss_meta is not None:
        cached = None
        if oss_meta and oss_meta.get("local_wav_path"):
            cand = Path(str(oss_meta["local_wav_path"]))
            if cand.exists() and cand.stat().st_size >= 3200:
                cached = cand
        if cached is None:
            std = get_oss_cached_wav_path(bvid, page)
            if std.exists() and std.stat().st_size >= 3200:
                cached = std
            elif oss_meta and oss_meta.get("oss_key"):
                cached = extract_oss_segment_to_local_wav(str(oss_meta["oss_key"]), std)
        if cached is None:
            raise RuntimeError(f"OSS 分 P 缺少本地缓存音频且无法回源: {bvid} P{page}")
        return _load_mono_wav(cached)

    if not cid:
        vinfo = bili.get_video_info(bvid)
        pinfo = next((p for p in vinfo.pages if p.page == page), None)
        if not pinfo:
            raise ValueError(f"B 站未找到 {bvid} P{page}")
        cid = pinfo.cid

    with tempfile.TemporaryDirectory(prefix="sv_score_") as td:
        wav_path = Path(td) / f"{bvid}_p{page}.wav"
        _extract_bili_audio_wav(bili, bvid, int(cid), wav_path)
        mono, sr = _load_mono_wav(wav_path)
        if keep_audio:
            save_copy = PROJECT_ROOT / "data" / "tmp_asr" / wav_path.name
            save_copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(wav_path, save_copy)
        return mono, sr


def score_video_part(
    db: CorpusDB,
    cfg: AppConfig,
    bvid: str,
    page: int,
    *,
    extractor: Any,
    voiceprints_data: Dict[str, Any],
    bili: BilibiliClient,
    engine_kind: str = "sherpa_cpu",
    batch_size: int = 64,
    keep_audio: bool = False,
    progress_cb: Optional[ProgressCallback] = None,
    model_path: Path = DEFAULT_MODEL_PATH,
    write_cache: bool = True,
) -> Dict[str, Any]:
    """对单个分 P 的所有字幕执行四成员 CAM++ 声纹打分并写回 SQLite."""
    vid = db.get_video(bvid, page)
    if not vid:
        raise ValueError(f"数据库中未找到视频记录: {bvid} P{page}")

    up_name = str(vid["up_name"])
    members_vp = voiceprints_data.get("members") or {}
    if not members_vp:
        raise ValueError("声纹库为空，请先执行 enroll-voiceprint")

    member_names, vp_mat, proto_member_idx = build_member_prototype_matrix(members_vp)
    thrs = voiceprints_data.get("thresholds") or DEFAULT_THRESHOLDS

    with db.session() as conn:
        sub_rows = conn.execute(
            """
            SELECT id, start_sec, end_sec, content
              FROM subtitles
             WHERE bvid = ? AND page = ?
             ORDER BY start_sec ASC, id ASC
            """,
            (bvid, page),
        ).fetchall()

    if not sub_rows:
        db.update_part_voiceprint_scores(bvid, page, [], status="done")
        return {"bvid": bvid, "page": page, "total": 0, "host": 0, "mixed": 0, "external": 0}

    t0 = time.perf_counter()
    if progress_cb:
        progress_cb(
            f"下载音频并声纹打分: {up_name} {bvid} P{page} ({len(sub_rows)} 条字幕) | {str(vid.get('title') or '')[:28]}"
        )
    mono, sr = _load_part_mono_audio(
        bili,
        bvid,
        page,
        vid.get("cid"),
        vid.get("extra_meta"),
        keep_audio=keep_audio,
    )
    elapsed_dl = time.perf_counter() - t0

    return _score_prefetched_part(
        db,
        bvid,
        page,
        up_name,
        sub_rows,
        engine_kind=engine_kind,
        engine=extractor,
        vp_mat=vp_mat,
        member_names=member_names,
        proto_member_idx=proto_member_idx,
        thrs=thrs,
        batch_size=batch_size,
        mono=mono,
        sr=sr,
        elapsed_dl=elapsed_dl,
        raw_extra_meta=vid.get("extra_meta"),
        model_path=model_path,
        write_cache=write_cache,
        progress_cb=progress_cb,
    )


def run_voiceprint_scoring(
    db: CorpusDB,
    cfg: AppConfig,
    *,
    bvid: Optional[str] = None,
    page: Optional[int] = None,
    up_name: Optional[str] = None,
    re_only: bool = False,
    force: bool = False,
    upgrade_v2: bool = False,
    limit: Optional[int] = 10,
    voiceprints_path: Path = DEFAULT_VOICEPRINTS_PATH,
    model_path: Path = DEFAULT_MODEL_PATH,
    device: str = "auto",
    batch_size: int = 64,
    prefetch: int = 3,
    shard_index: int = 0,
    shard_total: int = 1,
    num_threads: int = 4,
    keep_audio: bool = False,
    use_cache: bool = False,
    write_cache: bool = True,
    progress_cb: Optional[ProgressCallback] = None,
) -> VoiceprintScoreSummary:
    """批量对指定视频分 P 执行离线四成员声纹打分（支持 GPU 批量推理、多路预取与随时 Ctrl+C 断点续跑）."""
    t_all = time.perf_counter()
    summary = VoiceprintScoreSummary()
    resolved_up = cfg.resolve_up_name(raw_name=up_name) if up_name else None
    targets = list_voiceprint_targets(
        db,
        bvid=bvid,
        page=page,
        up_name=resolved_up,
        re_only=re_only,
        force=force or (use_cache and bool(bvid)),
        upgrade_v2=upgrade_v2,
        limit=limit,
    )
    if shard_total > 1:
        targets = [t for idx, t in enumerate(targets) if idx % shard_total == shard_index]
    summary.parts_selected = len(targets)
    if not targets:
        if progress_cb:
            progress_cb("没有待声纹打分的目标分 P。")
        summary.elapsed_sec = round(time.perf_counter() - t_all, 2)
        return summary

    vp_data = load_voiceprints(voiceprints_path)
    members_vp = vp_data.get("members") or {}
    if not members_vp:
        raise RuntimeError(f"声纹模板为空: {voiceprints_path}，请先运行 enroll-voiceprint")

    member_names, vp_mat, proto_member_idx = build_member_prototype_matrix(members_vp)
    thrs = vp_data.get("thresholds") or DEFAULT_THRESHOLDS

    def record(res):
        summary.parts_scored += 1
        summary.lines_total += res["total"]
        summary.lines_host += res["host"]
        summary.lines_mixed += res["mixed"]
        summary.lines_external += res["external"]
        summary.lines_unknown += res["unknown"]

    pause_flag = PROJECT_ROOT / "data" / "tmp_asr" / "PAUSE_SV"
    pause_flag.unlink(missing_ok=True)
    if use_cache:
        pending = []
        for target in targets:
            if pause_flag.exists():
                pause_flag.unlink(missing_ok=True)
                summary.elapsed_sec = round(time.perf_counter() - t_all, 2)
                if progress_cb:
                    progress_cb(f"[PAUSED] 已完成 {summary.parts_scored} 个分 P 缓存重判")
                return summary
            try:
                res = rescore_part_from_cache(db, target["bvid"], target["page"],
                                              voiceprints_path=voiceprints_path, model_path=model_path)
            except VoiceprintCacheMiss as exc:
                pending.append(target)
                if progress_cb:
                    progress_cb(f"{exc}，改用音频")
            else:
                record(res)
                if progress_cb:
                    progress_cb("[CACHE] " + json.dumps(res, ensure_ascii=False))
        targets = pending
        if not targets:
            summary.elapsed_sec = round(time.perf_counter() - t_all, 2)
            return summary

    model_file = ensure_campplus_model(model_path, progress_cb=progress_cb)
    engine_kind, engine = _create_sv_engine(
        model_file, device=device, num_threads=num_threads, progress_cb=progress_cb
    )

    n_prefetch = max(1, min(int(prefetch), len(targets), 8))
    if progress_cb:
        progress_cb(
            f"共选中 {len(targets)} 个待打分分 P | 引擎={engine_kind}, batch={batch_size}, prefetch={n_prefetch}"
        )

    # 生产者-消费者流水线：预取线程负责下载+转码+提 Fbank 并立刻删临时音频；主线程独占 GPU 批推理与 SQLite 原子落库
    work_q: queue.Queue[Optional[Tuple[int, Dict[str, Any]]]] = queue.Queue()
    for idx, t in enumerate(targets, start=1):
        work_q.put((idx, t))
    for _ in range(n_prefetch):
        work_q.put(None)

    ready_q: queue.Queue[Dict[str, Any]] = queue.Queue(maxsize=max(2, n_prefetch + 1))
    stop_event = threading.Event()
    active_workers = [n_prefetch]
    workers_lock = threading.Lock()

    def _prefetch_worker() -> None:
        bili = BilibiliClient(
            cookie=cfg.bilibili_cookie,
            delay=cfg.request_delay,
            jitter=cfg.request_jitter,
            max_retries=cfg.max_retries,
        )
        try:
            while not stop_event.is_set():
                try:
                    item = work_q.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    break
                idx, t = item
                t_bvid = str(t["bvid"])
                t_page = int(t["page"])
                t_up = str(t["up_name"])
                try:
                    t0 = time.perf_counter()
                    with db.session() as conn:
                        sub_rows = conn.execute(
                            """
                            SELECT id, start_sec, end_sec, content
                              FROM subtitles
                             WHERE bvid = ? AND page = ?
                             ORDER BY start_sec ASC, id ASC
                            """,
                            (t_bvid, t_page),
                        ).fetchall()
                    if not sub_rows:
                        ready_q.put(
                            {
                                "kind": "empty",
                                "idx": idx,
                                "bvid": t_bvid,
                                "page": t_page,
                                "up_name": t_up,
                            }
                        )
                        continue

                    t_extra_meta = t.get("extra_meta")
                    mono, sr = _load_part_mono_audio(
                        bili,
                        t_bvid,
                        t_page,
                        t.get("cid"),
                        t_extra_meta,
                        keep_audio=keep_audio,
                    )

                    t_song_intervals = _parse_song_intervals_from_meta(t_extra_meta)
                    pack = (
                        _prepare_part_fbanks(mono, sr, sub_rows, song_intervals=t_song_intervals)
                        if engine_kind == "onnx_gpu"
                        else None
                    )
                    payload: Dict[str, Any] = {
                        "kind": "ready",
                        "idx": idx,
                        "bvid": t_bvid,
                        "page": t_page,
                        "up_name": t_up,
                        "title": str(t.get("title") or ""),
                        "sub_rows": sub_rows,
                        "pack": pack,
                        "mono": None if engine_kind == "onnx_gpu" else mono,
                        "sr": sr,
                        "elapsed_dl": time.perf_counter() - t0,
                        "extra_meta": t_extra_meta,
                    }
                    while not stop_event.is_set():
                        try:
                            ready_q.put(payload, timeout=0.5)
                            break
                        except queue.Full:
                            continue
                except Exception as exc:
                    if not stop_event.is_set():
                        ready_q.put(
                            {
                                "kind": "error",
                                "idx": idx,
                                "bvid": t_bvid,
                                "page": t_page,
                                "error": f"{t_bvid} P{t_page}: {exc}",
                            }
                        )
        finally:
            bili.close()
            with workers_lock:
                active_workers[0] -= 1
                if active_workers[0] == 0:
                    ready_q.put({"kind": "done"})

    threads = [
        threading.Thread(target=_prefetch_worker, name=f"sv-prefetch-{i}", daemon=True)
        for i in range(n_prefetch)
    ]
    for th in threads:
        th.start()

    try:
        while True:
            if pause_flag.exists():
                stop_event.set()
                pause_flag.unlink(missing_ok=True)
                if progress_cb:
                    progress_cb(
                        f"\n[PAUSED] 收到暂停标记，已安全落库 {summary.parts_scored}/{len(targets)} 个分 P，下次重跑自动续接。"
                    )
                break
            msg = ready_q.get()
            kind = msg["kind"]
            if kind == "done":
                break
            if kind == "error":
                summary.parts_failed += 1
                summary.errors.append(msg["error"])
                if progress_cb:
                    progress_cb(f"[ERROR {msg['idx']}/{len(targets)}] {msg['error']}")
                continue
            if kind == "empty":
                db.update_part_voiceprint_scores(msg["bvid"], msg["page"], [], status="done")
                summary.parts_scored += 1
                continue

            res = _score_prefetched_part(
                db,
                msg["bvid"],
                msg["page"],
                msg["up_name"],
                msg["sub_rows"],
                engine_kind=engine_kind,
                engine=engine,
                vp_mat=vp_mat,
                member_names=member_names,
                proto_member_idx=proto_member_idx,
                thrs=thrs,
                batch_size=batch_size,
                precomputed_pack=msg["pack"],
                write_cache=write_cache,
                model_path=model_file,
                mono=msg["mono"],
                sr=msg["sr"],
                elapsed_dl=msg["elapsed_dl"],
                raw_extra_meta=msg.get("extra_meta"),
                progress_cb=lambda line, i=msg["idx"]: progress_cb(f"[{i}/{len(targets)}] {line}") if progress_cb else None,
            )
            record(res)
    except KeyboardInterrupt:
        stop_event.set()
        if progress_cb:
            progress_cb(
                f"\n[PAUSED] 收到中断信号，已安全落库 {summary.parts_scored}/{len(targets)} 个分 P，下次重跑将自动断点续接。"
            )
        raise
    finally:
        stop_event.set()
        for th in threads:
            th.join(timeout=3.0)

    summary.elapsed_sec = round(time.perf_counter() - t_all, 2)
    return summary


# ---------------------------------------------------------------------------
# 基于已入库四成员高置信声纹的单播 (solo) / 团播 (group) 自动识别
# ---------------------------------------------------------------------------

GROUP_TAG_LABEL = "团播"
_EXPLICIT_GROUP_TITLE_RE = re.compile(r"团播|双播|三播|四播|四连坐|联动|连麦", re.IGNORECASE)


def classify_part_stream_scene(
    rows: Sequence[Tuple[float, str, str, Optional[float]]],
    *,
    up_name: str,
    title: str = "",
    duration_sec: int = 0,
) -> Dict[str, Any]:
    """基于单个分 P 已打分的字幕声纹结果，判定该分 P 属于单播 (solo) 还是队内 ≥2 人团播 (group).

    输入 rows 元素为 (start_sec, speaker_label, speaker_name, speaker_sim)，建议按 start_sec 升序。
    采用四条高准度规则（避免单播跨成员低分混淆与看队友切片误判）：
      1) vp_strong        : 高置信(>=0.65)第二说话人 >=25 句、>=0.70 >=3 句、占比 >=14%、跨多个 5 分钟桶且 60s 话轮交替 >=4；
      2) vp_banter        : 第二说话人 >=35 句、>=0.70 >=10 句、占比 >=10.5%、跨 >=5 桶且 30s 密集话轮交替 >=20；
      3) vp_non_owner_dom : 非频道归属成员成为 #1 高置信说话人（>=40 句且跨多桶），同时另一成员/归属成员持续发声且存在交替；
      4) title_vp_confirm : 标题明确含 团播/双播/三播/四播/四连坐/联动/连麦（不含 3D）且声纹二次确认。
    """
    hi65: Dict[str, int] = defaultdict(int)
    hi70: Dict[str, int] = defaultdict(int)
    buckets_5m: Dict[str, Dict[int, int]] = defaultdict(lambda: defaultdict(int))
    sw30: Dict[Tuple[str, str], int] = defaultdict(int)
    sw60: Dict[Tuple[str, str], int] = defaultdict(int)
    prev: Optional[Tuple[float, str]] = None

    ordered_rows = sorted(rows, key=lambda r: float(r[0] or 0.0))
    for start_sec, lbl, sp, sim in ordered_rows:
        if lbl != "host" or not sp or sim is None:
            continue
        sim_f = float(sim)
        if sim_f < 0.65:
            continue
        t_sec = float(start_sec or 0.0)
        hi65[sp] += 1
        if sim_f >= 0.70:
            hi70[sp] += 1
        buckets_5m[sp][int(max(0.0, t_sec) // 300)] += 1
        if prev is not None and prev[1] != sp:
            dt = t_sec - prev[0]
            if 0.0 <= dt <= 60.0:
                pair = (prev[1], sp) if prev[1] < sp else (sp, prev[1])
                sw60[pair] += 1
                if dt <= 30.0:
                    sw30[pair] += 1
        prev = (t_sec, sp)

    tot65 = sum(hi65.values())
    ranked = sorted(hi65.items(), key=lambda kv: (-kv[1], kv[0]))
    if (up_name or "").strip() == GROUP_TAG_LABEL:
        return {
            "scene_type": "group",
            "confidence": 0.95,
            "rule": "group_up_name",
            "participants": [sp for sp, _ in ranked[:4]] or [GROUP_TAG_LABEL],
            "stats": {"tot65": tot65, "hi65": dict(hi65)},
        }
    if len(ranked) < 2 or tot65 < 20:
        return {
            "scene_type": "solo",
            "confidence": 0.9 if tot65 >= 20 else 0.5,
            "rule": "single_or_short",
            "participants": [ranked[0][0]] if ranked else ([up_name] if up_name else []),
            "stats": {"tot65": tot65, "top": ranked[:3]},
        }

    sp1, n1 = ranked[0]
    sp2, n2 = ranked[1]
    h70_2 = int(hi70.get(sp2, 0))
    r2 = n2 / float(tot65)
    dur_min = max(1.0, float(duration_sec or 0) / 60.0)
    eff_bkt = 4 if dur_min >= 35.0 else (3 if dur_min >= 20.0 else 2)

    def _active_bkts(member: str) -> int:
        return sum(1 for cnt in buckets_5m.get(member, {}).values() if cnt >= 2)

    b1 = _active_bkts(sp1)
    b2 = _active_bkts(sp2)
    b_up = _active_bkts(up_name)
    sw30_2 = sum(cnt for pair, cnt in sw30.items() if sp2 in pair)
    sw60_2 = sum(cnt for pair, cnt in sw60.items() if sp2 in pair)

    participants = [
        sp
        for sp, cnt in ranked
        if cnt >= 15 and (cnt / float(tot65)) >= 0.08 and _active_bkts(sp) >= max(2, eff_bkt - 1)
    ]
    if not participants:
        participants = [sp1]

    stats = {
        "tot65": tot65,
        "r2": round(r2, 4),
        "n1": n1,
        "n2": n2,
        "h70_2": h70_2,
        "b1": b1,
        "b2": b2,
        "sw30": sw30_2,
        "sw60": sw60_2,
        "top": [[sp, cnt] for sp, cnt in ranked[:4]],
    }

    if n2 >= 25 and h70_2 >= 3 and r2 >= 0.14 and b2 >= eff_bkt and sw60_2 >= 4:
        return {
            "scene_type": "group",
            "confidence": round(min(0.99, 0.70 + r2), 4),
            "rule": "vp_strong",
            "participants": participants if len(participants) >= 2 else [sp1, sp2],
            "stats": stats,
        }
    if n2 >= 35 and h70_2 >= 10 and r2 >= 0.105 and b2 >= max(eff_bkt, 5) and sw30_2 >= 20:
        return {
            "scene_type": "group",
            "confidence": round(min(0.95, 0.65 + r2), 4),
            "rule": "vp_banter",
            "participants": participants if len(participants) >= 2 else [sp1, sp2],
            "stats": stats,
        }
    if (
        up_name
        and sp1 != up_name
        and n1 >= 40
        and b1 >= eff_bkt
        and ((hi65.get(up_name, 0) >= 15 and b_up >= 3) or (n2 >= 20 and b2 >= 3))
        and sw60_2 >= 5
    ):
        part_list = list(dict.fromkeys([sp1, up_name, *participants]))
        return {
            "scene_type": "group",
            "confidence": 0.92,
            "rule": "vp_non_owner_dom",
            "participants": part_list[:4],
            "stats": stats,
        }
    if _EXPLICIT_GROUP_TITLE_RE.search(title or "") and n2 >= 15 and r2 >= 0.08 and b2 >= 3 and sw60_2 >= 5:
        return {
            "scene_type": "group",
            "confidence": 0.85,
            "rule": "title_vp_confirm",
            "participants": participants if len(participants) >= 2 else [sp1, sp2],
            "stats": stats,
        }

    return {
        "scene_type": "solo",
        "confidence": round(max(0.55, 1.0 - r2), 4),
        "rule": "solo",
        "participants": [up_name or sp1],
        "stats": stats,
    }


def refresh_part_group_scene_tag(
    db: CorpusDB,
    bvid: str,
    page: int,
    *,
    force_locked: bool = False,
    connection: Any = None,
) -> Optional[Dict[str, Any]]:
    """对单个已完成声纹打分的分 P 即时重算单播/团播标签并落库（自动跳过 scene_locked=1）."""
    vid = db.get_video(bvid, page, connection=connection)
    if not vid:
        return None
    if int(vid.get("scene_locked") or 0) == 1 and not force_locked:
        return {
            "bvid": bvid,
            "page": int(page),
            "scene_type": str(vid.get("scene_type") or "unknown"),
            "skipped_locked": True,
        }
    with (nullcontext(connection) if connection is not None else db.session()) as conn:
        rows = conn.execute(
            """
            SELECT start_sec, speaker_label, speaker_name, speaker_sim
              FROM subtitles
             WHERE bvid = ? AND page = ?
               AND speaker_label = 'host'
               AND speaker_name != ''
               AND speaker_sim >= 0.65
             ORDER BY start_sec ASC, id ASC
            """,
            (bvid, int(page)),
        ).fetchall()
    res = classify_part_stream_scene(
        [(float(r["start_sec"]), str(r["speaker_label"]), str(r["speaker_name"]), float(r["speaker_sim"])) for r in rows],
        up_name=str(vid.get("up_name") or ""),
        title=str(vid.get("title") or ""),
        duration_sec=int(vid.get("duration_sec") or 0),
    )
    reason_payload = json.dumps(
        {
            "rule": res["rule"],
            "participants": res["participants"],
            "stats": res["stats"],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    db.update_part_scene_type(
        bvid,
        int(page),
        res["scene_type"],
        confidence=float(res["confidence"]),
        reason=reason_payload,
        force_locked=force_locked,
        connection=connection,
    )
    return {"bvid": bvid, "page": int(page), **res}


def recompute_group_scene_tags(
    db: CorpusDB,
    *,
    bvid: Optional[str] = None,
    page: Optional[int] = None,
    dry_run: bool = False,
    force_locked: bool = False,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """一次扫描全库（或指定 BV/分P）已完成声纹的分 P，批量计算并写回 solo/group 标签."""
    t0 = time.perf_counter()
    where_v = ["subtitle_status = 'ok'", "voiceprint_status = 'done'"]
    params_v: List[Any] = []
    if bvid:
        where_v.append("bvid = ?")
        params_v.append(bvid.strip())
    if page is not None:
        where_v.append("page = ?")
        params_v.append(int(page))

    with db.session() as conn:
        vrows = conn.execute(
            f"""
            SELECT bvid, page, up_name, title, duration_sec, scene_type, scene_locked
              FROM videos
             WHERE {' AND '.join(where_v)}
             ORDER BY pub_date DESC, bvid ASC, page ASC
            """,
            params_v,
        ).fetchall()
        vmeta: Dict[Tuple[str, int], Dict[str, Any]] = {
            (str(r["bvid"]), int(r["page"])): dict(r) for r in vrows
        }
        if not vmeta:
            return {
                "total_parts": 0,
                "group_parts": 0,
                "solo_parts": 0,
                "skipped_locked": 0,
                "updated_parts": 0,
                "dry_run": dry_run,
                "elapsed_sec": round(time.perf_counter() - t0, 2),
            }

        sub_where = ["speaker_label = 'host'", "speaker_name != ''", "speaker_sim >= 0.65"]
        sub_params: List[Any] = []
        if bvid:
            sub_where.append("bvid = ?")
            sub_params.append(bvid.strip())
        if page is not None:
            sub_where.append("page = ?")
            sub_params.append(int(page))

        by_part_rows: Dict[Tuple[str, int], List[Tuple[float, str, str, float]]] = defaultdict(list)
        cur = conn.execute(
            f"""
            SELECT bvid, page, start_sec, speaker_label, speaker_name, speaker_sim
              FROM subtitles
             WHERE {' AND '.join(sub_where)}
             ORDER BY bvid ASC, page ASC, start_sec ASC, id ASC
            """,
            sub_params,
        )
        for r in cur:
            k = (str(r["bvid"]), int(r["page"]))
            if k in vmeta:
                by_part_rows[k].append(
                    (float(r["start_sec"]), str(r["speaker_label"]), str(r["speaker_name"]), float(r["speaker_sim"]))
                )

    group_parts = 0
    solo_parts = 0
    skipped_locked = 0
    updated_parts = 0
    reasons: Dict[str, int] = defaultdict(int)
    group_by_up: Dict[str, int] = defaultdict(int)
    transitions: Dict[str, int] = defaultdict(int)
    group_bvids: set[str] = set()
    sample_groups: List[Dict[str, Any]] = []
    pending_updates: List[Tuple[str, int, str, float, str]] = []

    for k, meta in vmeta.items():
        if int(meta.get("scene_locked") or 0) == 1 and not force_locked:
            skipped_locked += 1
            cur_st = str(meta.get("scene_type") or "unknown")
            if cur_st == "group":
                group_parts += 1
                group_bvids.add(k[0])
                group_by_up[str(meta["up_name"])] += 1
            else:
                solo_parts += 1
            continue

        res = classify_part_stream_scene(
            by_part_rows.get(k, ()),
            up_name=str(meta["up_name"]),
            title=str(meta["title"] or ""),
            duration_sec=int(meta["duration_sec"] or 0),
        )
        new_st = str(res["scene_type"])
        old_st = str(meta.get("scene_type") or "unknown")
        transitions[f"{old_st}->{new_st}"] += 1
        reasons[str(res["rule"])] += 1
        if new_st == "group":
            group_parts += 1
            group_bvids.add(k[0])
            group_by_up[str(meta["up_name"])] += 1
            if len(sample_groups) < 12:
                sample_groups.append(
                    {
                        "bvid": k[0],
                        "page": k[1],
                        "up_name": str(meta["up_name"]),
                        "rule": res["rule"],
                        "participants": res["participants"],
                        "title": str(meta["title"] or "")[:50],
                    }
                )
        else:
            solo_parts += 1

        reason_json = json.dumps(
            {
                "rule": res["rule"],
                "participants": res["participants"],
                "stats": res["stats"],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        pending_updates.append((k[0], k[1], new_st, float(res["confidence"]), reason_json))

    if not dry_run and pending_updates:
        batch_size = 200
        for off in range(0, len(pending_updates), batch_size):
            chunk = pending_updates[off : off + batch_size]
            with db.session() as conn:
                for cur_bvid, cur_page, new_st, conf_val, reason_json in chunk:
                    conn.execute(
                        """
                        UPDATE videos
                           SET scene_type = ?,
                               scene_confidence = ?,
                               scene_reason = ?,
                               updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                         WHERE bvid = ? AND page = ?
                        """,
                        (new_st, round(conf_val, 4), reason_json, cur_bvid, cur_page),
                    )
                    conn.execute(
                        "UPDATE subtitles SET scene_type = ? WHERE bvid = ? AND page = ?",
                        (new_st, cur_bvid, cur_page),
                    )
                    updated_parts += 1
            if progress_cb:
                progress_cb(f"已更新单播/团播标签: {min(off + batch_size, len(pending_updates))}/{len(pending_updates)} 分 P")

    return {
        "total_parts": len(vmeta),
        "group_parts": group_parts,
        "group_bvids": len(group_bvids),
        "solo_parts": solo_parts,
        "skipped_locked": skipped_locked,
        "updated_parts": updated_parts,
        "dry_run": dry_run,
        "reasons": dict(reasons),
        "group_by_up": dict(group_by_up),
        "transitions": dict(transitions),
        "sample_groups": sample_groups,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }
