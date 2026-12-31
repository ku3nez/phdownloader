# Phdownloader

A web application for downloading media and creating transcripts. Flask accepts requests, Redis/RQ runs them in isolated workers, and `yt-dlp`, FFmpeg, and Faster Whisper perform media processing.

*Provided for informational purposes only, has no commercial interest, all rights belong to their respective owners. The application was created with the help of AI.*

<img src="https://github.com/user-attachments/assets/a2adf751-3585-4a11-8cb1-fa8bf2a6dcfb" width="700">

## Features

### Media downloads

- **Multi-site extraction:** uses `yt-dlp` and supports YouTube, PornHub, and the other sites supported by that extractor. Threads posts (threads.com / threads.net, including share links), which yt-dlp does not support, are read by a built-in extractor.
- **Original audio track:** YouTube videos with AI-dubbed tracks are downloaded with their original-language audio.
- **Video and audio modes:** downloads MP4 video or extracts MP3 audio. Video quality can be 360p, 480p, 720p, 1080p, or the best available format.
- **Reliable format selection:** prefers separate MP4 video and M4A audio streams, then uses compatible fallbacks when a selected quality is unavailable.
- **Browser impersonation:** installs `curl-cffi` and requests a Chrome impersonation target for hosts that require a browser-like TLS fingerprint.
- **Retry handling:** retries network and fragmented downloads; transient YouTube player-response failures are retried with backoff.
- **Useful failures:** extractor errors are returned as the task error instead of being replaced with a generic missing-output message.

### Transcription

- **Audio or video transcription:** accepts a remote media URL or an uploaded media file.
- **Language-routed recognition:** Russian is transcribed with GigaAM v4 and English (and Parakeet's other European languages) with NVIDIA Parakeet TDT v3, both on ONNX Runtime and several times faster than Whisper on CPU. Belarusian and all other languages use Faster Whisper; `turbo` is the default because accuracy matters more than CPU time there (`small` remains selectable). The language is chosen in the UI or detected once per task.
- **Speaker separation (optional):** each worker extracts voice fingerprints (WeSpeaker ResNet34) from its chunk; the final step clusters them over the whole recording (spectral clustering into 12 groups, then groups with similar average voices are merged, so the number of speakers is found automatically; with a given number, near-identical groups of one person are still merged) so speaker numbers are consistent across nodes, assigns every word to a speaker and writes `[mm:ss] Speaker N: …` lines. The number of speakers can be given or detected. After completion the UI lets you replace “Speaker N” with names, pre-filled where the conversation reveals them: self-introductions, a guest being introduced, or one speaker addressing another by name. Russian names are recognised with pymorphy3 morphology (an address uses the nominative, so “Анна, скажите…” counts while “деда, Петра Ивановича” does not); every suggestion shows the quote it came from.
- **Stage directions (for fun):** with speaker separation, an optional mode adds remarks like “Speaker 2 (irritably, raising their voice): …”. Each segment's loudness and the emotion of the voice (GigaAM-Emo, exported to int8 ONNX at `${SHARED_STORAGE_ROOT}/models/gigaam-emo.int8.onnx`) are compared with the speaker's usual manner, together with speech rate and text cues (swearing, imperatives, questions).
- **Readable paragraphs:** transcripts are written as paragraphs (new paragraph on a speaker change, a pause over 2 s, or past ~600 characters at a sentence end) with one timestamp each; a speaker never changes mid-phrase, hesitation sounds (“э-э”, “м-м”) are dropped and a short “угу”/“да” inside someone else's monologue does not split it.
- **Common output:** CPU thread configuration, voice-activity detection, timestamps, and structured or continuous-text output for every engine.
- **Distributed mode for long files:** media longer than `TRANSCRIPTION_MIN_DISTRIBUTED_SECONDS` is split into FFmpeg chunks. Each chunk is queued independently and its timestamps are merged into one final transcript.
- **Progress and ETA:** reports per-download and per-transcription progress; distributed jobs aggregate chunk progress and the UI shows a progress bar for every audio chunk with its state and worker node.

### Task execution and storage

- **Redis/RQ queues:** the API puts work into separate default-media and transcription queues. RQ workers can run on multiple nodes.
- **Task isolation:** every task uses its own `${SHARED_STORAGE_ROOT}/tasks/<task-id>` directory, preventing collisions between concurrent requests.
- **Cancellation and cleanup:** cancelling a task also removes its job from the queue, and a running job stops at its next cancellation check. Expired task directories are removed automatically; a running task is protected by an `.active` marker, while a marker left without a task record no longer pins its directory forever.
- **Shared storage:** API and workers use `SHARED_STORAGE_ROOT`; it must point to the same mounted directory on every node that participates in a cluster.
- **Source-link audit log:** each successful remote media download is appended to `${SHARED_STORAGE_ROOT}/download_links.log`, independent of which worker processed it.
- **Playlists and series:** a playlist, channel or series link (anything yt-dlp lists as a playlist) shows a grid of its videos; pick all, some (click, Shift+click, or a range like `1-10, 15`) and download them as video, audio or subtitles. Every video is its own job, so several nodes download in parallel; the page shows one bar per video with a download link, plus a ZIP of everything (streamed, no temporary archive). Files are kept for `BATCH_FILE_EXPIRATION_SECONDS` (3 h).
- **Audio track choice:** when a video has several audio tracks (e.g. YouTube dubs), the page offers them; the chosen language is used for every video of a playlist, falling back to the original track where it is missing.
- **YouTube egress fallback:** a node reaches YouTube through its own address and through SOCKS tunnels to other PHD nodes (`deploy/phdownloader-yt-tunnel.service`, one tunnel per peer). `YT_DLP_YOUTUBE_PROXIES` lists at least two exits on different hosts; a download tries them in order and, on a bot check, HTTP 403/429 or a timeout, moves to the next exit before the job is handed to another worker. Blocks are remembered per exit (`phd:youtube-egress-blocked:<name>`, `YOUTUBE_BLOCK_TTL_SECONDS`), so one blocked exit does not take the node off the queue; a node marks itself blocked (`phd:youtube-blocked:<host>`) only when every exit answered with a policy block. When everything is blocked the task fails with the list of exits and answers instead of hanging.
- **YouTube cookies kept fresh on the server:** a dedicated Google account stays signed in inside a real Chromium profile on vdsina (`deploy/cookies`). Every 4 hours `phdownloader-cookies.timer` opens YouTube in that profile headlessly, exports the cookies to `${SHARED_STORAGE_ROOT}/cookies/youtube.txt` (used by every node via `YT_DLP_COOKIE_FILE`; each job works on a private copy) and checks them with yt-dlp; the result is in `cookies/status.json`. To sign in (once, or after Google ends the session): `deploy/cookies/login.sh start` on vdsina prints a noVNC address and password, sign in there, then `deploy/cookies/login.sh stop`. If Google refuses the sign-in from the server (phone check), sign in on your own computer in a private window, export the cookies with a cookies.txt extension and load them into the server profile: `deploy/cookies/login.sh import cookies.txt`. Build the image with `docker build -t phd-cookies deploy/cookies`.
- **Abuse protection:** links are accepted only if they are http(s) and point to public addresses; every API/worker process also refuses socket connections to private, loopback and link-local addresses (`url_guard.py`), so the servers' metadata service and local services cannot be reached through a download. `/start` and `/inspect` are rate-limited per client (`RATE_LIMIT_START`, `RATE_LIMIT_INSPECT` per 10 min); a client that submits refused links three times is banned for a day (`BAN_AFTER_REJECTED_LINKS`, `BAN_SECONDS`). Behind the reverse proxies the client address is the right-most `X-Forwarded-For` entry that is not one of our proxies (`TRUSTED_PROXY_NETS`).
- **Public task view:** `/progress` returns only what the page uses; log lines are cleaned of file paths, server host names and addresses, job ids and tracebacks (`public_view.py`). The full log stays in Redis and the service logs.
- **Transcription log:** every finished transcription (completed, failed or cancelled) adds one tab-separated line to `${SHARED_STORAGE_ROOT}/transcripts.log`: finish time (UTC), status, task id, nodes, audio length, processing time, engine, language, speakers (count and names found in the text), source link or uploaded file name, result file and error. The line is written once by whichever node ends the task.
- **Optional Telegram publication:** any single video link (or a video uploaded from the browser) can be sent through a Telegram user account after download, e.g. to keep a private archive. The message caption is the title without its extension or quality suffix. If the publishing queue has no worker, the publication is marked failed after `TELEGRAM_PUBLICATION_TIMEOUT_SECONDS` so the retained file can expire.

### Web interface

- Real-time progress, size, speed, ETA, task status, and technical log output.
- Copy-to-clipboard action for the task log.
- English and Russian interface text.
- Normal browser download or server-only retention mode.

## Architecture

```text
Browser -> Flask API -> Redis/RQ queues -> one or more RQ workers
                              |                    |
                              +--------------------+
                                       shared storage
                            ${SHARED_STORAGE_ROOT}/tasks
                            ${SHARED_STORAGE_ROOT}/download_links.log
```

## Quick start (one server)

A fresh Debian 12+, Ubuntu 22.04+ or AlmaLinux 10/RHEL 10 server with root access is
enough: 2 CPU cores and 4 GB RAM run it, 4 cores and 8 GB make transcription
comfortable, and the models plus the download cache need about 20 GB of disk.

```bash
git clone <repository-url> phdownloader
cd phdownloader
sudo ./deploy/setup.sh
```

The script can be re-run safely and does everything a single node needs:

* installs FFmpeg, aria2, Node.js, deno, fail2ban and Redis, and creates a Python 3.11+ virtual environment with all requirements plus the nightly yt-dlp build (a timer keeps yt-dlp fresh, YouTube breaks older versions quickly);
* creates `.env` from `.env.example`, generates a Redis password and runs a private Redis instance on `127.0.0.1:6380` (`deploy/phdownloader-redis.service`, config in `/etc/redis/phdownloader.conf`);
* installs and starts `phdownloader-api` (gunicorn on port 5008) and `phdownloader-worker` (default, transcript, PornHub and YouTube queues);
* finishes with a call to `http://127.0.0.1:5008/health` and prints what is still missing.

Open `http://<server>:5008/`. Models (about 4 GB) are downloaded on first use into the Hugging Face cache; run one short transcription if you want them pre-warmed.

Put nginx or Caddy in front for TLS. The proxy must allow uploads up to `MAX_UPLOAD_BYTES` (1 GiB) and keep `proxy_read_timeout` at 600 s or more.

### Manual run

For development, a checkout plus a reachable Redis is enough:

```bash
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # set REDIS_URL and SHARED_STORAGE_ROOT
python app.py             # http://localhost:5008
rq worker phdownloader-default phdownloader-transcript --url "$REDIS_URL"
```

Every route but `/health` needs Redis, so start it first. Remote jobs also need at least one worker; `python app.py` is not enough on its own.

## Configuration

Configuration lives in `.env`, created from `.env.example` (the file is git-ignored, keep secrets there). Every value below can be overridden; defaults run a single node.

| Variable | Default | Purpose |
| --- | --- | --- |
| `REDIS_URL` | `redis://127.0.0.1:6379/7` | Redis connection used for tasks and queues. The deployment script starts a private instance on `127.0.0.1:6380` with a generated password; a cluster points every node at one central Redis. |
| `SHARED_STORAGE_ROOT` | `downloads` | Shared directory mounted identically on the API and every worker node. |
| `RQ_DEFAULT_QUEUE_NAME` | `phdownloader-default` | Queue for video and audio downloads. |
| `RQ_TRANSCRIPT_QUEUE_NAME` | `phdownloader-transcript` | Queue for transcription and distributed chunks. |
| `RQ_PORNHUB_QUEUE_NAME` | `phdownloader-pornhub` | Dedicated queue for PornHub downloads. Assign it only to workers whose IP is accepted by PornHub. |
| `RQ_YOUTUBE_QUEUE_NAME` | `phdownloader-youtube` | Dedicated queue for YouTube downloads and YouTube transcripts. Every node can take it because every node has its own YouTube exits (see "YouTube egress"); long transcriptions are still split onto the transcript queue. |
| `RQ_TELEGRAM_QUEUE_NAME` | `phdownloader-telegram` | Dedicated queue for Telegram publication. Assign it to exactly one node that holds the Telegram account session. |
| `NODE_DISPLAY_NAME` | hostname | Short node name shown in task logs and in the per-chunk progress bars. |
| `RQ_WORKER_PROCESSES` | `1` | Worker processes started by the systemd worker unit. |
| `RQ_WORKER_QUEUES` | `phdownloader-default phdownloader-transcript phdownloader-pornhub phdownloader-youtube` | Queues consumed by the systemd worker unit. Add `phdownloader-telegram` only on the publishing node; drop queue names on nodes that must not take those jobs. Drop `phdownloader-transcript` on hosts that run the VPN or have less than about 5 GB of RAM: each recognition chunk loads a ~2 GB ASR model per worker process. |
| `ASR_FAST_ENGINES` | `gigaam,parakeet` | Non-Whisper engines in use. Remove one (or set empty) to send its languages back to Whisper. |
| `ASR_GIGAAM_MODEL` | `gigaam-v4-e2e-rnnt` | onnx-asr model used for Russian. `deploy/setup.sh` installs a pinned PyPI release of `onnx-asr` (`0.14.0`) so every node uses the same model registry and adapter API. |
| `ASR_PARAKEET_MODEL` | `nemo-parakeet-tdt-0.6b-v3` | onnx-asr model used for English and other Parakeet languages. |
| `ASR_GIGAAM_QUANTIZATION` | unset | Set to `int8` to load quantized GigaAM weights (less memory, similar speed). |
| `ASR_PARAKEET_QUANTIZATION` | `int8` | Parakeet weights; full precision (empty value) needs about 2.4 GB of RAM per process. |
| `WHISPER_CPU_THREADS` | `2` | CPU threads per recognition process, for every engine. |
| `WHISPER_MODEL` | `turbo` | Default Whisper engine for languages outside GigaAM/Parakeet. `turbo` is the most accurate and takes about 2.7 GB per process; `small` takes about half the memory and is roughly 2.3 times faster. |
| `TRANSCRIPTION_DISTRIBUTED_ENABLED` | `true` | Enables splitting long media into distributed transcription chunks. |
| `TRANSCRIPTION_MIN_DISTRIBUTED_SECONDS` | `900` | Minimum media duration that activates distributed transcription. |
| `TRANSCRIPTION_CHUNK_SECONDS` | `600` | Maximum duration of each FFmpeg audio chunk. The task is split into `duration / live transcription workers` chunks (at least 60 s each), so adding workers shortens the chunks instead of leaving them idle. |
| `TASK_STALL_TIMEOUT_SECONDS` | `300` | Marks a running task as failed when its worker has not updated it (progress or heartbeat) within this period, then removes its active marker. |
| `TASK_QUEUE_TIMEOUT_SECONDS` | `10800` | A task whose job is still waiting in an RQ queue is not considered stalled; it fails only after waiting this long, and its queued jobs are cancelled. |
| `TELEGRAM_PUBLICATION_TIMEOUT_SECONDS` | `21600` (6 h) | A completed task whose Telegram publication was never picked up from the queue is marked failed after this long, so its file can expire instead of keeping an `.active` marker forever. |
| `TASK_HEARTBEAT_SECONDS` | `min(60, TASK_STALL_TIMEOUT_SECONDS/4)` | How often a running job refreshes its task, so silent steps (FFmpeg merge, audio splitting) are not mistaken for a dead worker. |
| `PHD_DOWNLOAD_TMP_DIR` | `/var/tmp/phd-downloads` | Local scratch directory for media downloads. yt-dlp writes there and the finished files are copied to shared storage once; needs free space for the largest downloaded file. |
| `TRANSCRIPTION_CHUNK_RETRIES` | `2` | Extra attempts for a failed distributed transcription chunk before the whole task fails. Retries are requeued immediately, so no RQ scheduler is required. |
| `TRANSCRIPTION_CHUNK_RETRY_DELAY_SECONDS` | `10` | Pause inside the failed chunk job before it is requeued. |
| `DOWNLOAD_LINKS_LOG_PATH` | `${SHARED_STORAGE_ROOT}/download_links.log` | Optional explicit path for the successful-download source-link log. |
| `TRANSCRIPTS_LOG_PATH` | `${SHARED_STORAGE_ROOT}/transcripts.log` | Optional explicit path for the transcription log. |
| `MAX_UPLOAD_BYTES` | `1073741824` | Largest accepted upload (1 GB); bigger files are refused with HTTP 413. |
| `BATCH_FILE_EXPIRATION_SECONDS` | `10800` | How long downloaded playlist videos stay on the server. |
| `PLAYLIST_MAX_ENTRIES` / `PLAYLIST_MAX_ITEMS` | `500` / `300` | Videos listed from one playlist / downloadable in one task. |
| `YT_DLP_CONCURRENT_FRAGMENT_DOWNLOADS` | `4` | Simultaneous HLS fragments, clamped to 1–32. Raise this on capable worker nodes to improve HLS download throughput. |
| `YT_DLP_COOKIE_FILE` | `cookies.txt` | Optional Netscape cookie file for sites that require an authenticated session. Every node that may process a task must have an up-to-date copy at this path. A configured but missing file is reported in the task log. |
| `YT_DLP_COOKIES_BROWSER` | unset | Optional browser name used to read local cookies on the worker. |
| `YT_DLP_PROXY` | unset | Optional HTTP/SOCKS proxy URL for yt-dlp. |
| `YT_DLP_YOUTUBE_PROXIES` | unset | Ordered YouTube exits: `name=socks5://127.0.0.1:1080,name2=socks5://127.0.0.1:1081`. A download tries them in order and falls over on a bot check, 403, 429 or timeout; the node's direct route is always appended last. Each exit name is what the block key records, so keep names equal to host names. |
| `YT_DLP_YOUTUBE_PROXY` | unset | Legacy single YouTube proxy; still accepted and tried before the direct route. Prefer `YT_DLP_YOUTUBE_PROXIES`. |
| `YT_TUNNEL_PEERS` | unset | Peers this node opens SOCKS tunnels to: `name=host ...`, at least two different hosts and never this node. Rendered into `deploy/phdownloader-yt-tunnel.service`; the matching local ports go into `YT_DLP_YOUTUBE_PROXIES`. |
| `YT_TUNNEL_BASE_PORT` | `1080` | First local SOCKS port; peers get consecutive ports (1080, 1081, …). |
| `YT_DLP_JS_RUNTIME` | `deno,node` | Comma-separated JavaScript runtimes for yt-dlp's YouTube challenges; the first available is used. node must be 22 or newer. |
| `TELEGRAM_API_ID` | unset | Telegram application ID; keep only in the publishing node’s `.env`. |
| `TELEGRAM_API_HASH` | unset | Telegram application hash; keep only in the publishing node’s `.env`. |
| `TELEGRAM_PHONE` | unset | Phone number of the Telegram account used for publication. |
| `TELEGRAM_TARGET_CHAT_ID` | unset | Numeric ID of the target group/channel for video publication. |
| `TELEGRAM_NOTIFY_CHAT_ID` | `me` (Saved Messages) | Where `scripts/check_updates.py` posts update reports. A numeric ID or `@username` sends them to that private chat instead; the publication channel is never used. |
| `TELEGRAM_SESSION_PATH` | `/opt/phdownloader/telegram.session` | MTProto session file, never commit or share it. |
| `TELEGRAM_AUTH_STATE_PATH` | `/opt/phdownloader/telegram-auth.json` | Temporary authorization state; it is deleted after successful login. |
| `TELEGRAM_UPLOAD_CONNECTIONS` | `8` | Parallel MTProto connections used when uploading videos to Telegram (clamped to 1–16; lower if a non-Premium account hits `FLOOD_PREMIUM_WAIT`). |

### Telegram publication

This uses a Telegram **user account** through MTProto rather than a bot, so videos above 50 MB can be sent (subject to the account's Telegram upload limit). Add `phdownloader-telegram` only to the selected node’s `RQ_WORKER_QUEUES`; the session and all `TELEGRAM_*` secrets must exist only there.

The control is hidden from normal use. Open the application with `#telegram` in the URL, paste a video link (or upload a video file), then enable **Send to Telegram**. A confirmation is shown before the task is created. This is a UI gate, not access control: the API accepts `publish_to_telegram` for any single video link or uploaded video and rejects it for playlists, audio and transcripts.

Telegram publication always retains the temporary source file on the server while it is uploaded; the browser is not redirected to download that video locally.

Authorize the account once on the publishing node, then discover the target ID:

```bash
/opt/phdownloader/venv/bin/python telegram_auth.py request-code
/opt/phdownloader/venv/bin/python telegram_auth.py complete-code --code <telegram-code>
/opt/phdownloader/venv/bin/python telegram_auth.py list-dialogs
```

## Deployment in detail (systemd)

`deploy/setup.sh` is the supported way to install a node: it renders the unit files
for the checkout directory, so the application does not have to live in
`/opt/phdownloader`. Add `--worker-only` for a cluster node that must not run the
API (the API unit is installed but left disabled). What it sets up:

| Piece | Path |
| --- | --- |
| API (gunicorn, 2 processes × 8 threads) | `phdownloader-api.service`, port `PORT` (5008) |
| RQ worker | `phdownloader-worker.service`, queues from `RQ_WORKER_QUEUES`, process count from `RQ_WORKER_PROCESSES` |
| YouTube exits | `phdownloader-yt-tunnel.service` (one SOCKS tunnel per `YT_TUNNEL_PEERS` entry), `phdownloader-yt-tunnel-health.timer` (probes each exit every 10 min) |
| Cluster allow-list | `phd-firewall.service` — Redis `6380`, API `5008` and GlusterFS `24007/24008/49152-60999` accept only `127.0.0.1`, Docker networks and the nodes in `deploy/phd-cluster-ips`; `phd-firewall-refresh.timer` re-applies it every 15 min so nodes past their retire date drop out |
| Retire date | `phdownloader-retire.timer` (every 15 min) — a temporary node drains and leaves the cluster on its date, see "Temporary nodes" |
| Redis (single node) | `phdownloader-redis.service`, `/etc/redis/phdownloader.conf`, data in `/var/lib/redis-phdownloader` |
| yt-dlp nightly update | `phdownloader-ytdlp-update.timer` (daily) |
| ASR model and package updates | `phdownloader-updates-check.timer` (daily on the API node). `scripts/check_updates.py` compares installed packages and the Hugging Face revisions of the loaded models with upstream and posts the differences to the Telegram chat once. |
| Access and service logs | `/var/log/phdownloader-api.log`, `/var/log/phdownloader-worker.log` (also `journalctl -u …`) |
| Health check | `GET /health` returns `200 {"status":"ok","redis":true,"storage":true}` or `503` |

The script also installs the fail2ban filter and jail (`/etc/fail2ban/jail.d/phdownloader.conf`).
It bans direct connections to the API port only: behind a reverse proxy the client
never reaches that port, so the proxy needs its own limit, and the proxy address
must stay in `ignoreip`.

An existing `.env` is never overwritten, and an existing Redis password is reused.
To move the installation, copy the directory (with `.env`) and run the script again.

### Upgrading a node

`.env` is not tracked by git any more (it holds secrets and hosts differ), so back it
up before pulling:

```bash
sudo cp /opt/phdownloader/.env /root/phdownloader.env.bak
cd /opt/phdownloader && sudo git pull
sudo ./deploy/setup.sh   # picks up new unit files and repairs a missing .env
```

If `git pull` stops because of `.env`, keep your file: it is no longer tracked, so a
fresh clone gets `.env.example` instead, and `setup.sh` reuses whatever `REDIS_URL` your
file already has.

### Cluster (several nodes)

All state lives in Redis and all files live in one shared directory, so nodes are
stateless: run the API and a worker on as many servers as you need. A cluster needs:

1. **One Redis for everybody.** Run one `phdownloader-redis.service` (set `REDIS_BIND=0.0.0.0` before the first run, or edit `/etc/redis/phdownloader.conf`) and put its address into every node's `REDIS_URL` **before** running `setup.sh`: with a non-local `REDIS_URL` the script skips the local Redis and only checks the connection. Redis also carries the app's abuse counters, so firewall it to the cluster nodes (6380 for clients, plus 24007–24008 and 49152–60999 if you replicate a GlusterFS volume).
2. **One shared directory at the same absolute path.** Mount it first (NFS, GlusterFS, or anything POSIX that honours rename and atomic writes), then set `SHARED_STORAGE_ROOT` to the mount point on every node. Tasks store absolute paths, so the path must match exactly.
3. **Per-node queue lists.** `RQ_WORKER_QUEUES` decides what each node takes:
   * normal nodes: `phdownloader-default phdownloader-transcript`;
   * nodes whose IP PornHub accepts: add `phdownloader-pornhub`;
   * every node: `phdownloader-youtube` — each node reaches YouTube through its own exits (see "YouTube egress"), so no IP whitelist is needed;
   * exactly one node with the Telegram session: add `phdownloader-telegram`.
4. **Unique host names**, because the hostname identifies a node in the YouTube block key and in the task log; and NTP, because queue and task timestamps decide expirations.
5. **The same code, yt-dlp build and models on every node.** Pre-warm the models by running one transcription per node, or share `HF_HOME`.

```bash
# each node
git clone <repository-url> phdownloader && cd phdownloader
sudo ./deploy/setup.sh
# then edit .env: one REDIS_URL for all, same SHARED_STORAGE_ROOT, this node's queues
sudo systemctl restart phdownloader-api phdownloader-worker
```

Check every node with `curl -s http://<node>:5008/health`; a node whose storage is not
mounted reports `503` and should be taken out of rotation.

### Temporary nodes (retire date)

A server that is already paid for but will not be renewed can work until its
term ends and then leave by itself. Its date is written once, next to its address
in `deploy/phd-cluster-ips` (or `/etc/phdownloader/cluster-ips` where that copy
exists):

```text
57.131.195.41   retire=2027-01-10   # ovh-pl-01, paid until 2027-01-11
```

A bare date means 00:00 UTC of that day, so put the day before the provider
switches the server off. `PHD_RETIRE_AT` in a node's `.env` overrides its line.
From that moment, without anybody logging in:

* on the node itself `phdownloader-retire.timer` runs `deploy/phd-retire.sh run`:
  the workers get a warm shutdown (running jobs finish, no new ones are taken,
  up to `PHD_RETIRE_DRAIN_TIMEOUT`, 45 min), the phdownloader units and timers are
  disabled, the shared-storage line in `/etc/fstab` is commented out and the
  volume is unmounted; `setup.sh` refuses to reinstall a retired node;
* every other node's `phd-firewall-refresh.timer` drops the address from the
  Redis/API/GlusterFS allow-list and cuts its established connections after a
  1-hour grace window (`PHD_FIREWALL_RETIRE_GRACE_SECONDS=3600`) so the retiring
  node finishes draining cleanly before being cut — and still drops out even if
  it is unreachable or its timer did not run.

`/opt/phdownloader/deploy/phd-retire.sh status` shows the date and the time left;
`PHD_RETIRE_DRY_RUN=1 … run` prints what retirement would do. The date must be
in the checkout of the temporary node and of every other node (`git pull`);
`setup.sh` syncs `deploy/phd-cluster-ips` to `/etc/phdownloader/cluster-ips`
unless `PHD_KEEP_LOCAL_CLUSTER_IPS=1`.

### YouTube egress (tunnels)

YouTube bot-checks or throttles some datacenter ranges. Every node therefore
downloads YouTube through one of several exits: SOCKS tunnels to other PHD nodes,
with the node's own address as the last candidate. One blocked exit is remembered
for `YOUTUBE_BLOCK_TTL_SECONDS` and skipped by later jobs; the node itself is only
taken off the queue when every exit reports a policy block. A job that exhausts all
exits is handed to another worker up to `YOUTUBE_MAX_HANDOFFS` times and then fails
with a message naming the exits and their answers.

Topology rules:

* each node lists **at least two peers on different hosts** in `YT_TUNNEL_PEERS`;
* a node must **never** list itself (the tunnel script refuses that);
* the peers are stable nodes, so a retiring node is not an exit for anybody;
* the exit side accepts only restricted keys: `phdtunnel` has a nologin shell and
  every `authorized_keys` line is
  `restrict,port-forwarding,command="/usr/sbin/nologin" <key>`. The SOCKS listener
  stays on `127.0.0.1` of the consuming node, so nothing is exposed outward.

Install on every node (root):

```bash
# 1. peers this node will go through, and the matching local ports
#    .env
YT_TUNNEL_PEERS="onecom-de-01=81.88.23.239 vdsina-nl-04=195.63.137.231"
YT_DLP_YOUTUBE_PROXIES="onecom-de-01=socks5://127.0.0.1:1080,vdsina-nl-04=socks5://127.0.0.1:1081"
sudo ./deploy/setup.sh            # creates phdtunnel, the key, the units; starts the tunnels
cat /root/.ssh/phd_yt_tunnel.pub  # add this line to every peer below
# 2. on every peer, as root:
sed 's#^#restrict,port-forwarding,command="/usr/sbin/nologin" #' /root/.ssh/phd_yt_tunnel.pub \
  >> /home/phdtunnel/.ssh/authorized_keys
chown phdtunnel: /home/phdtunnel/.ssh/authorized_keys
chmod 600 /home/phdtunnel/.ssh/authorized_keys
# 3. verify from the consuming node
/usr/local/sbin/phd-yt-tunnel.sh check   # OK … egress=<exit IP> per tunnel
sudo python3 -m youtube_egress            # JSON status of YT_DLP_YOUTUBE_PROXIES
```

`phdownloader-yt-tunnel-health.timer` runs `check` every 10 minutes and logs
`OK`/`FAIL` with the egress IP to the journal, so a dead or blocked exit is visible
before a user hits it. The download task log shows the exit used for every attempt
(`YouTube egress: onecom-de-01 (socks5://127.0.0.1:1080)`).
