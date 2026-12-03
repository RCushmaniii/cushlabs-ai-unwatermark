# Session Log — cushlabs-ai-unwatermark

Entries are newest-first. Each entry documents one Claude Code working session.

---

## Open Items

> Standing register. Not a dated entry — it is the CURRENT state of what is unfinished.
> **An item leaves this list only when it has been verified end to end.**

### Every re-scan pass in production makes another paid Claude Vision call

**Medium** · opened 2026-12-02 · blocks: nothing; costs money per job

Without EasyOCR (the production image), multipass passes 2–3 re-run the full detection stack,
Claude Vision included (`core/multipass.py`, the `else` branch of the re-scan). A 2026-12-02 test
job on a one-watermark image reported 3 removals, so the extra passes happen. Old docs claimed
re-scans skipped Vision; that was only true with EasyOCR installed.

**Next:** Robert decides: keep it (catches leftovers), cap production at 2 passes, or skip Vision
on pass 2+ and accept missed leftovers.

### Disabled Florence-2 detector is still in the tree

**Low** · opened 2026-12-02 · blocks: nothing

`core/florence_detector.py` (434 lines) and `detect_watermark_sam` in `core/sam_detector.py` are
not called anywhere since detection was narrowed to Claude Vision + SAM refinement.

**Next:** delete both if Florence-2 is not coming back; otherwise leave as is.

### The unwatermark container has no memory limit on the shared box

**Low** · opened 2026-12-02 · blocks: nothing today; one runaway job could starve other services

`docker inspect` shows `HostConfig.Memory=0` on a 3.7 GB host shared with other services. The
one-job semaphore and the 50 MP decode cap bound normal use. The fix lives in the prod-server repo.

**Next:** in a cushlabs-prod-server session, add `mem_limit` to the `unwatermark` compose service.

### Resolved

- 2026-12-02 — #33 download path + upload validation, #30 pptx linked picture: PR #34, verified live.
- 2026-12-02 — in-app rate limit shared one bucket for all users: PR #35, real client IP seen in prod logs.

---

<!-- New entries go above this line -->

## Session: 2026-12-02 (scanner-campaign hardening, per-user rate limits, debt cleanup)

**Outcome:** PRs #34 and #35 merged and deployed. Issues #33 and #30 closed with fix comments.

### Accomplished

- **#34 security:** download links validated against the issued shape (now 128-bit) before any
  path is built; new `core/upload_validation.py` rejects bad uploads with 400 before any decoder
  runs (50 MP cap, truncation, PDF/PPTX structure, zip bomb); bogus strategy is 422; scanner noise
  kept out of Sentry. 55 regression cases replay the scanner's payloads. CI now actually runs tests.
- **#35 cleanup:** slowapi keyed on real client IP (was the Docker gateway 172.18.0.1 = one bucket
  for all) + hourly caps; SAM circuit breaker now resets per upload (one failure used to disable
  pixel masks until restart); README/PORTFOLIO/AGENTS describe the pipeline that actually runs;
  ffmpeg, render.yaml, on_event, `import fitz` removed; lint clean and blocking.
- **Verified live:** scanner payloads → 404/400/422; real job ran end to end and downloaded;
  prod log shows real client IP; post-deploy healthcheck ALL CHECKS PASSED.

### Decisions Made

- Kept slowapi in-memory as the second layer instead of Upstash: one container, one worker, Caddy
  is the persistent primary limiter. Hourly caps live only in the app.
- Trust `X-Forwarded-For` only from loopback/private peers, right-most entry: port is bound to
  127.0.0.1 and Caddy (no `trusted_proxies`) overwrites client-sent values.

### Debugging conclusions

- PyMuPDF keeps a file handle open while its exception (and its traceback) is alive. On Windows,
  `raise ... from e` and passing `e` to a logger (pytest keeps log records) blocked deleting the
  temp file. Fix: log `str(e)`, raise unchained, unlink outside the `except` block.
- Python's `ipaddress` treats documentation ranges (203.0.113.0/24) as private; use a real public
  IP in tests of "public peer" behaviour.

### Immediate Next Steps

- [ ] Decide the re-scan Vision cost question (Open Items) — top because it is ongoing spend
      (expense discipline); nothing here touches what pays or risks loss.

---

## Session: 2026-10-26 (container runs as non-root; the site finally has an uptime monitor)

**Outcome:** PR #31 merged and deployed. The container runs as uid 1000 instead of root, the root
route answers HEAD, and unwatermark.cushlabs.ai is now watched by UptimeRobot.

### Accomplished

- **Non-root container.** `Dockerfile` creates an `app` user (uid 1000) and switches to it. Every
  runtime write already goes to `tempfile.gettempdir()` (/tmp): upload spool, previews, the download
  token store. The application tree stays root-owned and read-only to the process. Proved before
  editing by running the production image on the box with `--user 1000:1000` against the real env
  file: `/healthz` 200, landing page 200, Sentry initialized, output sweeper started.
- **Root route is GET+HEAD.** UptimeRobot's free tier probes with HEAD and the GET-only route
  returned 405, which is why this site had no monitor. Same fix cushlabs-vitals got in prod-server
  PR #17. Monitor `CushLabs — Unwatermark` (id 804434082) created via the API after deploy, e-mail
  alert contact attached.
- **`.dockerignore`** keeps tests, docs, scripts, public and env files out of the image.
- **Deployed** via `cushlabs-prod-server/scripts/deploy-service.sh unwatermark` (auto-rollback on
  failed healthcheck). Live: `uid=1000`, healthy, GET and HEAD on https://unwatermark.cushlabs.ai/
  both 200. The compose service also carries `no-new-privileges` and `cap_drop: ALL` since
  prod-server PR #30.

### Immediate Next Steps

- [x] `CLAUDE.md` showed the retired `docker compose up -d --build` deploy line — replaced with the
      real flow (merge → CI image → `deploy-service.sh unwatermark`) the same evening.
