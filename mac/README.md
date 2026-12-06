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
