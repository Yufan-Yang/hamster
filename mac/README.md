# 拾光 on the Mac mini (compute worker)

The Mac mini (M2 Pro) works on the Pi's task board: full subtitles with Whisper large-v3-turbo on the GPU (~25x
realtime, against ~1x for whisper small on the Pi), what covers and video keyframes look like (the Pi's own CLIP
model, ~30 ms a picture against ~3 s on the Pi) and the text on covers (macOS Vision). The board and everything else
stay on the Pi; the Mac claims tasks (`/api/tasks/*` on the Pi, LAN only, token), hands results back, and can publish
tasks itself. When the Mac is off, asleep or a game is in front, its tasks go back on the board and the Pi does them,
slowly. Files put in `~/拾光投递` become 随记 of the account in `config.json` (e-books — EPUB, PDF, MOBI, AZW3 — go onto its 书架). Install: `./install.sh` (needs Homebrew `uv` and `ffmpeg`).

## Everything that was changed on the Mac (2026-10-04)

| What | Where | Size |
|---|---|---|
| Homebrew `ffmpeg` (+ dependencies dav1d, mpg123, lame, libvmaf, libvpx, opus, sdl3, sdl2-compat, svt-av1, x264, x265) | `/usr/local/Homebrew` | ~105 MB with iperf3 |
| Homebrew `iperf3` (only used to measure the Wi-Fi) | `/usr/local/Homebrew` | <1 MB |
| Worker folder: Python venv (mlx-whisper, numpy, requests, opencc, onnxruntime, pillow, pyobjc Vision/Cocoa), `mac_worker.py`, `task` (one-line commands: `~/shiguang-compute/task publish transcribe job:446:0 --force`, `task board`), `token`, `config.json` (drop folder account), `models/clip/vision.onnx` (the Pi's image model, 88 MB), `worker.log`, `outbox.jsonl` (tasks waiting for the Pi, only while it's unreachable), optional `game-apps.txt` (more apps that count as games), `bench/` (two test sound clips) | `~/shiguang-compute` | ~1.3 GB |
| Drop folder: files put here become 随记, then move to `已投递` | `~/拾光投递` | your files |
| AI requests: two Codex claim loops use `codex exec` with the ChatGPT subscription, in an empty `codex-cwd/`. Two extra loops join while 6+ requests wait. The Pi handles fallbacks. | `~/shiguang-compute/codex-cwd`, `config.json` | – |
| Codex CLI: logged in with the ChatGPT subscription. The self-healer also uses Codex read-only to propose a patch; the host validates its destinations and applies it before the existing test/deploy flow. | `/usr/local/Homebrew/bin/codex`, `~/.codex` | – |
| Whisper large-v3-turbo model (MLX) | `~/.cache/huggingface/hub/models--mlx-community--whisper-large-v3-turbo` (+ its files in `blobs/`) | ~1.5 GB |
| Login item that keeps the worker running (`launchd`, Nice 10, restarts if it stops) | `~/Library/LaunchAgents/site.shiguang.compute.plist` | – |

Not changed: no `sudo` on the Mac, no system settings (`pmset`, sleep, firewall), nothing outside the paths above.
Other models already in `~/.cache/huggingface` (e.g. Fun-ASR-Nano) were there before and aren't the worker's.
If macOS asked whether Python may "find devices on the local network", that answer is under System Settings →
Privacy & Security → Local Network.

On the Pi, for the Mac: `COMPUTE_TOKEN=` in `/etc/grabber.env` (same value as `~/shiguang-compute/token`).

## AI network path

`config.json` is read before each model invocation. A missing, null, or blank `proxy` means use the
normal network route (the home's transparent proxy); inherited HTTP/HTTPS/ALL proxy variables are stripped
from the child environment. A nonempty `proxy` sets both uppercase and lowercase HTTP/HTTPS variables,
so a stale lowercase variable cannot override it. Other variables, including `NO_PROXY`, are preserved.
Requests to the Pi already ignore environment proxies (`http.trust_env = False`).

The worker is launched by launchd, so changing `.zshrc` does not reconfigure it. Config changes affect the
next AI invocation without a restart; Python code changes take effect when the worker restarts. Allow current
tasks to finish before restarting. Existing CLI children retain the environment they started with.

## Antigravity fallback

Put the authenticated Google Antigravity CLI at `~/shiguang-compute/bin/agy`, or set
`ANTIGRAVITY_BIN` in the LaunchAgent environment. Restart the worker to register its separate
`llm_antigravity` capability. The Pi tries Codex first, then Hydrogen Medium for subtitle chapter
extraction and timed summaries, or Neon Medium for single-video maps spanning at least 20 minutes
of subtitles and their coverage review. Those requests have server-side output validation.
DeepSeek stays the last fallback. AI activity records the provider, model and fallback reason.

## Qwen4 local fallback

The opt-in local route is Codex → Antigravity → Qwen4 → DeepSeek. Qwen4 only receives short,
timed `summarize` / `chapters` requests with an existing caller validator. It returns extractive
passages, and the Pi verifies every summary passage, point, tag and chapter title against the
subtitle blocks. Chapter and point times are reconstructed from uniquely matching evidence quotes;
ambiguous points remain null, and ambiguous chapter evidence is rejected. Model-supplied arithmetic
and general chat are outside this rollout. Long/context-overflow, invalid, busy, offline and timed-out
requests keep the cloud fallback. This is an extractive fallback, not a factual-verification model.

Use a verified llama.cpp build supporting the `qwen4` tokenizer and lazy PLE reads (tested b13024).
The Atomic-managed b12722 build does not load this model. Keep the model and runtime outside purgeable
caches. Configure `~/shiguang-compute/qwen4.json` with `enabled`, absolute `binary` and `model` paths,
then run `mac/install.sh`. Set `QWEN4_ENABLED=1` in the Pi service environment to enable routing.
The Mac advertises `llm_qwen4` separately; no inbound Mac LAN port is exposed.

Each request uses one CPU slot, a 2048-token context, at most 512 output tokens and a 145-second
deadline. The local server is authenticated, loopback-only, started on demand and reaped in `finally`.
Whisper and Qwen4 share a lock. On macOS, a request is skipped below 60% reported memory availability;
inference aborts below 10%. There is no always-resident 35B model. AI activity and resource usage show
Qwen4 separately. Disable the Pi flag for immediate rollback; disabling the Mac config stops its claim loop.

## Undo

```sh
# 1. stop the worker and remove the login item
launchctl bootout gui/$(id -u)/site.shiguang.compute
rm ~/Library/LaunchAgents/site.shiguang.compute.plist

# 2. the Whisper model (removes its files from blobs/ too; uses the worker's venv, so do this before step 3)
~/shiguang-compute/.venv/bin/python - <<'EOF'
from huggingface_hub import scan_cache_dir
c = scan_cache_dir()
revs = [r.commit_hash for repo in c.repos if repo.repo_id == "mlx-community/whisper-large-v3-turbo" for r in repo.revisions]
c.delete_revisions(*revs).execute()
EOF

# 3. the worker folder (venv, token, log, test clips)
rm -rf ~/shiguang-compute
# the drop folder holds your own files: look before removing it
open ~/拾光投递

# 4. Homebrew packages (only if nothing else of yours uses them)
brew uninstall ffmpeg iperf3
brew uninstall --cask codex && rm -rf ~/.codex  # Codex CLI and its login
brew uninstall dav1d mpg123 lame libvmaf libvpx opus sdl3 sdl2-compat svt-av1 x264 x265  # what ffmpeg pulled in

# 5. on the Pi: remove the COMPUTE_TOKEN line from /etc/grabber.env and restart grabber
ssh pi@192.168.3.200 "sudo sed -i '/COMPUTE_TOKEN/d; /Mac mini compute worker/d' /etc/grabber.env && sudo systemctl restart grabber"
```

Without the token the Pi refuses `/api/tasks/*` and goes back to doing everything itself (speech-to-text in
idle time with whisper small). Subtitles the Mac already made stay (`.srt` next to the videos).

### 中文视频的逐字对齐与说话人

`speech_engine.py` 在单独的 Python 3.12 环境运行，使用 `requirements-speech.txt` 的固定版本。
不要把这些依赖安装到现有 Whisper worker 的 `.venv`。用 `uv venv --python 3.12 ~/shiguang-compute/speech-venv`，
再用 `uv pip install --python ~/shiguang-compute/speech-venv/bin/python -r mac/requirements-speech.txt` 安装。

仅当 worker 目录存在 `speech.json` 且 `enabled: true` 时，中文视频转写启用新流程；
其它语言、直播、随记沿用现有转写。配置包含 `python`（独立环境解释器）和 `settings`：
`asr`、`aligner`、`diarizer`、`vad` 是模型本地目录，`cache` 是私有缓存目录，
`batch_size` 为 1–4，`ffmpeg` 是解码器路径。模型使用固定 Hugging Face revision，放在持久目录中，
不在运行时联网下载：

| 模型 | revision |
| --- | --- |
| mlx-community/Qwen3-ASR-1.7B-8bit | a8379a2e2f9e313c9292cdf1af4055ab56d50d55 |
| mlx-community/Qwen3-ForcedAligner-0.6B-8bit | 0e1a68e91d815300c7c9754b2a7639378b23db15 |
| mlx-community/diar_streaming_sortformer_4spk-v2.1-fp16 | e23e6404bd9859e93edbf94a740eb1c7fc58f12e |
| mlx-community/silero-vad | 7bc17f22d3c0451bd3a6cd71e759b009271ff49a |

转写、对齐和说话人模型顺序加载，和 Whisper／Qwen4 共享 worker 的模型锁。
长视频保留原始音频时钟，音乐和静音不压缩；上下文窗口具有互不重叠的字幕归属区间。
`speech-v2-3` 先检查整段识别文本，再按 16 kHz 音频采样点把字词分配到各自的时间窗，边界点归后一窗。
零时长的字按原顺序就近并到同窗有时间的词，距离上限 481 毫秒，每侧字组跨度上限 321 毫秒。
完全落在独立短语音段内、整段不超过一秒且不覆盖已有对齐词的短语，可以使用语音检测的起止点。
如果第一段语音在窗口起点开始、长一至两秒，首个无时长词位于最后 481 毫秒内，且下一词在另一段语音中、距离超过 481 毫秒，
只取该词时间点至首段语音结束的余段。用量见 `quality.vad_timed_phrases`。
`speech-v2-4` 保留任务音轨相对视频起点的延时和中途的时间戳断点。服务端送来的 MKA 已经以视频为零点，
所以两套 Mac 转写解码都保留其 PTS 并按采样时钟补静音。直接读原片时由 FFmpeg 先归一化容器起点。
语音检测在两端留白后仍有至少 250 毫秒停顿，且前后词的中心分别落在停顿两侧时，在词边界分行并留空停顿；
连续讲话每条字幕最多显示 5 秒。
`speech-v2-5` 在独立的短语音段仅有一个对齐词、且该词同时跨过两端时，使用检测到的完整语音段作为时间范围。
片段最长两秒，不能跨越语音停顿、原始采样范围或另一个词。用 `tests/subtitle_clock.py` 验证开头延时、跨 90 秒窗口的音频断点及毫秒进位。
`speech-v2-6` 先保存同批中正常的识别窗口。对输出未完成、达到 512 个词元上限或长时间重复的窗口，
依次去掉提示词、自动检测语言、只识别该窗口负责的音频。重试仍异常时中止写入。
对齐失败时会改变上下文留白，必要时按独立语音段重新对齐，仅接受与原窗口文字完全一致的结果。
停顿附近的标点可以分行。单字跨越低活动停顿、或末字缺时长时，使用九组局部上下文复核，证据不足则保留原时间。
短窗口先用较小的词元预算检查重复输出，正常语句触及该预算时单独按 512 个词元重试。
对于至少两分钟的视频，至多五个对齐词或语音占比低于 1% 时，引擎会标记 `quality.coverage=sparse`。
播放器会提示字幕可能不完整，系统跳过基于该轨的自动总结和章节。手动请求和后续补录不受此限制。
没有可对齐的字词且未检测到人声，或仅有至多两个语音窗口、总长不超过三秒且占比不超过 1% 时，
引擎单独报告 `unrecognized`。保存任务明确记录跳过原因，不发布空字幕，不替换已有字幕、索引或转写。
CPU 备用路径按 Whisper 返回的词级时间分句，遇到至少半秒的停顿就断开，保留每个音频块的起始偏移量。
新版断点可续跑，旧版只有整句时间，需要从头计算。用 `tests/speech_cpu.py` 验证。
用 `tests/speech_pauses.py` 和 `tests/speech_coverage_browser.py` 检查停顿和切换分 P 时的提示。
推理缓存按解码后的单声道采样、模型配置和提示信息区分，重新封装不会重复消耗推理时间。旧版容器摘要缓存首次升级后需重新生成。
无法可靠定位时会报告 `ALIGN_*` 原因码并保留原字幕。修改引擎后运行 `tests/speech_engine.py` 和 `tests/speech.py` 验证时序和写入。
不足以确认的声音标为 Unknown，重叠发言标为 Overlap，不猜测真人身份。
数据和字幕只在源文件未变化、质量校验通过后一起保存；结构化结果保存在 jobs.speech，
旧字幕备份随同保存，普通列表不会读取完整转写。异常结果保留旧字幕；停用时设 enabled 为 false 并重启 worker。
