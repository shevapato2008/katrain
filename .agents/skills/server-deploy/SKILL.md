---
name: server-deploy
description: >
  Use when releasing features through the 4-step integration and deployment workflow,
  rebuilding or restarting Docker services (KataGo GPU engines, KaTrain web/cron, MinIO
  object storage), migrating tutorial media storage, or auditing and cleaning stale
  containers and unused old images on test/dev (home-ubuntu) or prod (ucloud-v100).
  Triggers on: deploy, release, 4-step deploy, 四步部署, 部署, 发布, restart services,
  rebuild docker, 重启服务, 重新部署, server update, 更新服务器, minio, 对象存储,
  媒体存储, storage backend, old images, disk watermark, 清理旧镜像, 清理磁盘.
---

# Server Deploy

Release, rebuild, restart, and clean up the KaTrain Docker services (KataGo, KaTrain web/cron, and MinIO tutorial media storage) across `home-ubuntu` (test/dev) and `ucloud-v100` (production).

## Four-Step Integration & Release Workflow

When integrating and releasing a feature or fix across environments, execute these 4 steps in order:

1. **Sync & verify feature branch**: Fetch the latest `develop`, merge `develop` into the feature branch, resolve conflicts, verify the combined result (tests/build), commit, and push the feature branch.
2. **Merge into `develop`**: Merge the verified feature branch into `develop` and push `develop`.
3. **Update parent submodule pointer**: Advance `smartbox-software/vendor/katrain` to the published `develop` commit, then commit and push the parent repository's submodule pointer while preserving unrelated working-tree changes.
4. **Deploy to both servers, verify, and clean up**: Deploy the integrated release to **both** `home-ubuntu` (test/dev) and `ucloud-v100` (production) following the Execution Steps below, verify service health and representative Galaxy/kiosk pages, and complete **Step 9 (stale container & old image cleanup)** on every updated server.

- For RK3562 hardware (`rk3562-v2-local`), always compile `katrain.so` via `python3 scripts/build_rk3562_katrain_so.py --ref <develop-sha>` so `ccache` and `--jobs=8` are used.
- Report published commits and the deployed version. A deployed feature branch alone is NOT a completed integration into `develop`.

## Service Architecture

```
                 ┌──────────────┐
  :8001          │  katrain-web │──▶ :8000 katago-gpu0 (GPU 0) ← user gameplay
                 └──────┬───────┘──▶ minio:9000 (tutorial media, S3 API)
                 ┌──────┴───────┐
                 │ katrain-cron │──▶ :8002 katago-gpu1 (GPU 1) ← batch analysis
                 └──────────────┘
                 ┌──────────────────┐        ┌─────────────────────────────────┐
  :5432          │ katrain-postgres │        │ katrain-minio  127.0.0.1:9000/9001│ ← tutorial media bytes
                 │  ← never restart │        │ katrain-minio-setup (one-shot)    │   (volume: minio-data)
                 └──────────────────┘        └─────────────────────────────────┘
```

| Container | Image | Port | GPU | Managed by | Source / Notes |
|-----------|-------|------|-----|------------|----------------|
| katago-gpu0 | katago-trt:latest | 8000 | 0 | `docker run` | /home/fan/Repositories/KataGo (develop) |
| katago-gpu1 | katago-trt:latest | 8002 | 1 | `docker run` | /home/fan/Repositories/KataGo (develop) |
| katrain-web | docker compose build | 8001 | — | **compose** | /home/fan/Repositories/katrain (develop); `depends_on: minio healthy` |
| katrain-cron | docker compose build | — | — | **compose** | /home/fan/Repositories/katrain (develop) |
| katrain-minio | minio/minio | 127.0.0.1:9000/9001 | — | **compose** | tutorial media object store (S3 API); volume `minio-data` |
| katrain-minio-setup | minio/mc | — | — | **compose** | one-shot: create bucket + anonymous read, then exits 0 |
| katrain-postgres | postgres | 5432 | — | external | **DO NOT restart** (shows as compose "orphan" — ignore) |

> The `katrain` compose project manages **web + cron + minio + minio-setup**. KataGo runs via
> raw `docker run` (separate repo, GPU pinning). Postgres is external. So `docker compose ...`
> in /home/fan/Repositories/katrain only ever touches web/cron/minio — never the GPU engines or DB.

## Tutorial media storage (MinIO) — read before deploying

Tutorial video/audio/page-image **bytes** live in object storage (MinIO now ≡ Aliyun OSS later),
**never in Postgres** (the DB only stores the relative path as the object key in
`tutorial_figures.video_asset` / `audio_asset`). The app reaches storage through a
`StorageBackend` abstraction chosen by `KATRAIN_STORAGE_BACKEND`:

- **`local`** → FastAPI streams bytes from `data/tutorial_assets/` with HTTP Range (current default behavior).
- **`s3`** → the `/assets` endpoint **302-redirects** clients to `KATRAIN_S3_PUBLIC_BASE_URL/{key}`
  (offloads bandwidth to MinIO/CDN). Requires that public URL to be **reachable from the client browser**.

### `.env` keys (in /home/fan/Repositories/katrain/.env)

```bash
DASHSCOPE_API_KEY=<key>                 # cron translation (existing)
POSTGRES_PASSWORD=<current db password> # pin to the running value; postgres only honors it at first init
# --- tutorial media storage ---
KATRAIN_STORAGE_BACKEND=local           # local (stream via app) | s3 (302 to public MinIO/CDN)
MINIO_ROOT_USER=katrain_minio_admin
MINIO_ROOT_PASSWORD=<strong secret>     # generate: openssl rand -hex 24
S3_BUCKET=tutorial-assets
# MEDIA_PUBLIC_BASE_URL=https://media.<domain>/tutorial-assets   # set only when MinIO is publicly exposed (Stage B)
```

> ⚠️ **The compose default for `KATRAIN_STORAGE_BACKEND` is `s3`.** If you bring services up
> without `KATRAIN_STORAGE_BACKEND=local` in `.env` **and** without a browser-reachable
> `MEDIA_PUBLIC_BASE_URL`, the app will 302 clients to an unreachable URL and **tutorial
> playback breaks**. Keep `local` until MinIO is exposed through the jump host (see Stage B).

### Deployment stages

- **Stage A (current)** — app on `local` backend; MinIO runs internally + holds a migrated copy
  of all assets. Zero user-facing change, no jump-host change. De-risks the cloud move.
- **Stage B (before launch)** — expose MinIO publicly (jump-host reverse tunnel `:9000` + nginx
  route for `media.<domain>` or a `/media/` path), set `MEDIA_PUBLIC_BASE_URL`, flip
  `KATRAIN_STORAGE_BACKEND=s3`. Then bytes are served directly by MinIO/CDN, not the app.
- **Phase 2 (Aliyun OSS)** — same S3 API; change only `.env` (`KATRAIN_S3_ENDPOINT_URL`,
  `KATRAIN_S3_REGION`, OSS keys, `MEDIA_PUBLIC_BASE_URL=https://cdn.<domain>`). No code change.

## Execution Steps

### 0. Preserve the actual service configuration

Before recreating Web or Cron, capture their current Docker Config, mounts,
networks, image and health privately. Determine the complete role-specific
Compose file chain; labels alone are insufficient when a container was replaced
with a configuration-preserving native helper. Compare the effective candidate
configuration with the captured container before applying it.

The TEST hourly collector requires `docker-compose.kifu-ingest.yml` plus its
protected runtime settings: collector/LLM switches and daily token cap, original
stage, restricted SSH key and known_hosts mounts, TEST/PROD API URLs, ES writer
credentials, CA mount and `kifu-search-private` network. Preserve an active
collector's complete configuration; missing variables must not silently become
`false / false / 0`. Keep PROD's collector disabled and its receiver's ES sync
enabled. Reuse protected writer credentials only; do not inject an entire
admin/read/writer secret file into Cron.

If using Compose, define `KATRAIN_COMPOSE_FILES` as a shell array of the **verified
complete file arguments**, including applicable role overlays, then use it for
every recreation below. If actual configuration is maintained by an audited
native Docker replacement helper, use that helper with an explicit private
beforeimage and validated delta instead. Never replace an active collector with
a bare main-file Compose command. A requested pause/restoration must be an
explicit recorded delta; unrelated memberships, budgets, mounts and identities
stay unchanged. Inspect only allowlisted nonsecret settings and presence/hash
checks, never print `.env`, Docker Env, provider keys or database URLs.

### 1. Ensure .env exists & is complete

Check the required keys in memory and report presence only; do not `cat .env`.

If a key is missing, copy it from the running container before recreating (recreate re-substitutes `.env`):

Read only the required values into a private deployment process/file with 0600
permissions; never print the source Env or DSN. Use the captured configuration
from step 0 so replacement does not drop unrelated settings.

### 2. Rebuild KataGo image (~2-20 min) — only if /home/fan/Repositories/KataGo changed

```bash
cd /home/fan/Repositories/KataGo
docker build -t katago-trt:latest -f Dockerfile .
```

### 3. Restart KataGo containers — only if KataGo changed

```bash
docker stop katago-gpu0 katago-gpu1 && docker rm katago-gpu0 katago-gpu1
docker run -d --name katago-gpu0 --gpus '"device=0"' --restart unless-stopped -p 8000:8000 katago-trt:latest
docker run -d --name katago-gpu1 --gpus '"device=1"' --restart unless-stopped -p 8002:8000 katago-trt:latest
```

### 4. Verify KataGo health (TensorRT warmup ~30s-2min)

```bash
curl http://localhost:8000/health && curl http://localhost:8002/health
# expect: {"status":"ok",...,"has_human_model":true,...}
```

### 5. Object storage: bring up MinIO + bootstrap bucket (idempotent)

```bash
cd /home/fan/Repositories/katrain
docker compose up -d minio minio-setup
docker logs katrain-minio-setup            # expect: bucket created + anonymous policy = download
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9000/minio/health/live   # 200
```

`minio-setup` exits 0 after creating `tutorial-assets` with anonymous read (public-read bucket,
D7). Safe to re-run. The `minio-data` named volume persists the bytes across recreates.

### 6. Migrate / sync assets into MinIO (one-time, or after new assets generated)

Non-destructive (D8: local stays the authoritative mirror) and idempotent (size-matched objects
skipped). Run with `KATRAIN_STORAGE_BACKEND=s3` overridden (so it targets MinIO even while the
app stays on `local`), and suppress boto3 DEBUG noise:

```bash
cd /home/fan/Repositories/katrain
docker compose run --rm -T -e KATRAIN_STORAGE_BACKEND=s3 katrain-web python3 - <<'PY'
import logging; logging.basicConfig(level=logging.WARNING)
for n in ('botocore','boto3','urllib3','s3transfer'): logging.getLogger(n).setLevel(logging.WARNING)
import runpy; runpy.run_path('scripts/migrate_assets_to_minio.py', run_name='__main__')
PY
# ends with: "✓ all <N> local files present in bucket."  (count parity check)
```

(Equivalent: `mc mirror ./data/tutorial_assets local/tutorial-assets/tutorial_assets`.)

### 7. Rebuild & restart KaTrain web/cron

```bash
cd /home/fan/Repositories/katrain
(( ${#KATRAIN_COMPOSE_FILES[@]} > 0 )) || { echo 'Resolve the complete Compose file chain first' >&2; exit 1; }
docker compose "${KATRAIN_COMPOSE_FILES[@]}" up -d --build katrain-web katrain-cron
```

`--build` rebuilds Dockerfile.web (includes `npm run build`, ~60s) and Dockerfile.cron.
`katrain-web` waits for `minio` healthy (so step 5 must have run). Use the verified
file chain from step 0 and target only the intended services; do not recreate
unrelated MinIO, KataGo or Postgres services for a code-only release.

### 8. Verify all services

```bash
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
curl http://localhost:8001/api/v1/health
docker exec katrain-web sh -c 'echo BACKEND=$KATRAIN_STORAGE_BACKEND'   # confirm intended backend (local/s3)
docker logs katrain-cron --tail 20
```

For TEST hourly collection, verify the effective safe switches/daily cap,
original stage and restricted SSH/CA mounts, writer network, native receiver and
ES ready gate after replacement. A fresh heartbeat alone is not a collector
acceptance: check its recorded run/batch progress, API verification and indexed
visibility. Distinguish whole-round duration from projection/bulk/refresh times.

For `local` backend, also confirm an asset still streams (Range):

```bash
curl -s -o /dev/null -w 'asset %{http_code}\n' -H 'Range: bytes=0-1023' \
  "http://localhost:8001/api/v1/tutorials/assets/<some/known/key>.mp4"   # expect 206
```

### 9. Post-deploy disk, stale container & old image cleanup (REQUIRED on both test/dev and prod)

Every deployment on **both `home-ubuntu` (test/dev) and `ucloud-v100` (production)** MUST finish with a stale container and unused image check/cleanup after Step 8 health checks pass. Repeated overlay/backup-container deploys lock obsolete layers in `/var/lib/containerd` and push root disk usage past Elasticsearch's 85% / 90% / 95% watermarks.

1. **Inspect current disk and Docker usage** on the target server:
   ```bash
   df -h /
   docker system df
   ```
2. **Clean stale exited backup containers** (`*-membership-backup-*`, `*-backup-*`, `*-before-*`, `*-daily-old-*`, `*-daily-shadow-*`), retaining **at most the single newest rollback backup container** per upgraded service (`web`, `cron`) and never touching any `running` container:
   ```bash
   # List non-running containers newest-first before removing obsolete ones
   docker ps -a --filter "status=exited" --filter "status=created" --format "{{.CreatedAt}}\t{{.Names}}\t{{.Image}}" | sort -r
   # Remove old exited backup containers (keep at most newest 1 rollback container per service)
   docker rm <obsolete_exited_container_names...>
   ```
3. **Prune unreferenced/dangling old images and build cache**:
   ```bash
   docker image prune -a -f
   docker builder prune -f
   ```
   > ⚠️ **NEVER run `docker volume prune`**, and **NEVER** stop or remove running containers (`katrain-*`, `katago-*`, `deploy-es-*`, Postgres, or MinIO).
4. **Clean release staging leftovers and cap systemd journal size** once verification succeeds:
   - Remove completed temporary staging directories in `/tmp` / `/var/tmp` created by the deployment (`cloud-release-*`, `release-*`, etc.).
   - If `journalctl --disk-usage` exceeds `500M`, run `journalctl --vacuum-size=200M`.
5. **Post-cleanup gate**: Verify `df -h /` stays comfortably below **75%** (safely under Elasticsearch's 85% low / 90% high disk watermarks), all running containers remain healthy, and `/api/v1/health` still returns `200`.

## Selective Deployment

- **KataGo changes only**: steps 2-4, then step 9 (cleanup)
- **KaTrain code/frontend changes only**: steps 0-1, 7-9
- **Cron-only changes**: step 0, then `docker compose "${KATRAIN_COMPOSE_FILES[@]}" up -d --build katrain-cron`, followed by the actual collector/receiver checks above and step 9 (cleanup).
- **First MinIO bring-up**: step 5, then step 6 (full migration), then recreate web/cron (step 7), verify (step 8), and step 9 (cleanup)
- **New tutorial assets generated** (write-through already uploads on `s3`; on `local` MinIO isn't touched): re-run step 6 to sync
- **Flip to s3 (Stage B)**: set `MEDIA_PUBLIC_BASE_URL` + `KATRAIN_STORAGE_BACKEND=s3` in `.env`, then step 7-9

## Troubleshooting

- **ES `high disk watermark [90%] exceeded` / `/var/lib/containerd` bloated**: Old `Exited` deploy backup containers are pinning obsolete image layers on disk. Keep at most the newest 1 rollback container per service and run step 9 cleanup.

- **Tutorial videos 404 / won't play after flipping to s3**: `KATRAIN_S3_PUBLIC_BASE_URL` not
  reachable from the browser. Either MinIO isn't exposed (jump-host route missing) or the URL is
  the `http://localhost:9000/...` placeholder. Revert `KATRAIN_STORAGE_BACKEND=local` to restore
  app-streamed playback while you fix the route.
- **`docker compose up` recreates web but it can't start**: `depends_on: minio healthy` — ensure
  `docker compose up -d minio minio-setup` ran and `katrain-minio` is healthy.
- **minio-setup exits non-zero**: check `MINIO_ROOT_USER/PASSWORD` in `.env`; inspect
  `docker logs katrain-minio-setup`.
- **migration "objects missing" / count mismatch**: re-run step 6 (idempotent; uploads only the gaps).
- **boto3 DEBUG flooding the migration log**: use the stdin wrapper in step 6 (pins botocore/boto3
  loggers to WARNING).
- **katrain-web can't reach KataGo**: containers use `host.docker.internal`. Check `docker logs katrain-web`.
- **"orphan containers (katrain-postgres)" warning**: normal — postgres isn't in compose. Ignore.
- **KataGo OOM on startup**: stale TensorRT plan cache → `docker exec katago-gpu0 rm -rf /tmp/*.engine`.
