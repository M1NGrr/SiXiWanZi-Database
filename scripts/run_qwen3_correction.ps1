<#
.SYNOPSIS
  四禧丸子语料库 Qwen3-ASR-1.7B 一键转录与收口流水线
  （Qwen3-ASR-1.7B 转录 -> 5-Prototype GPU 声纹打分 -> 专有名词纠错 -> FTS5 索引优化）
.NOTES
  - 支持随时优雅暂停：新建 data\tmp_asr\PAUSE_QWEN3 文件，当前分 P 落库后即安全停止；
    删掉该文件后重跑本脚本自动断点续跑。
  - 实时 UTF-8 日志写入 data\tmp_asr\qwen3_correction.log
#>
param(
    [ValidateSet("pending", "all-non-qwen")]
    [string]$Mode = "pending",
    [int]$BatchSize = 36,
    [double]$MaxBatchSec = 320,
    [int]$MaxAlignTokens = 3400,
    [int]$Prefetch = 4,
    [int]$Limit = 0,
    [string]$Up = "",
    [string]$Year = ""
)

$ErrorActionPreference = "Continue"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTORCH_CUDA_ALLOC_CONF = "garbage_collection_threshold:0.6,max_split_size_mb:64"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$LogDir = Join-Path $Root "data\tmp_asr"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$MainLog = Join-Path $LogDir "qwen3_correction.log"
$PauseFile = Join-Path $LogDir "PAUSE_QWEN3"

function Write-Log([string]$Msg) {
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Msg"
    Write-Output $line
    [System.IO.File]::AppendAllText($MainLog, $line + "`n", [System.Text.UTF8Encoding]::new($false))
}

$QwenPy = Join-Path $Root ".venv-qwen-asr\Scripts\python.exe"
$MainPy = Join-Path $Root ".venv\Scripts\python.exe"

function Invoke-QwenBackfill([string]$RunMode) {
    $extra = @()
    if ($Limit -gt 0) { $extra += @("--limit", "$Limit") }
    if ($Up) { $extra += @("--up", $Up) }
    if ($Year) { $extra += @("--year", $Year) }

    & $QwenPy scripts\qwen3_backfill.py --mode $RunMode --batch-size $BatchSize --max-batch-sec $MaxBatchSec --max-align-tokens $MaxAlignTokens --prefetch $Prefetch --log-file $MainLog @extra
}

Write-Log "=== 阶段 1: Qwen3-ASR-1.7B 本地 GPU 转录 (mode=$Mode，支持 PAUSE_QWEN3 优雅暂停) ==="
Invoke-QwenBackfill $Mode

if (Test-Path $PauseFile) {
    Write-Log "检测到 PAUSE_QWEN3，已优雅暂停，跳过后续声纹与索引优化。"
    exit 0
}

Write-Log "=== 收口 1/3: 为全部新转录分 P 执行 5-Prototype GPU 声纹打分 ==="
$svOut = & $MainPy run.py score-voiceprints --limit 0 2>&1 | Out-String
[System.IO.File]::AppendAllText($MainLog, $svOut + "`n", [System.Text.UTF8Encoding]::new($false))

Write-Log "=== 收口 2/3: 执行全库专有名词纠错 (normalize-corpus，跳过人工锁定行) ==="
$normOut = & $MainPy run.py normalize-corpus 2>&1 | Out-String
[System.IO.File]::AppendAllText($MainLog, $normOut + "`n", [System.Text.UTF8Encoding]::new($false))

Write-Log "=== 收口 3/3: 压缩优化 FTS5 索引与回收 WAL ==="
$optOut = & $MainPy run.py optimize-db 2>&1 | Out-String
[System.IO.File]::AppendAllText($MainLog, $optOut + "`n", [System.Text.UTF8Encoding]::new($false))

Write-Log "=== 全部 Qwen3-ASR 高速校正与收口流水线已完成 ==="
