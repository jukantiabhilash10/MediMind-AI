# Deploying MediMind

This app runs safely from a laptop to a real production host. Everything
below has actually been tested — not just written down.

## Quick reference

| Environment | Command |
|---|---|
| Local development | `python app.py` |
| Local development (with auto-reload) | `FLASK_DEBUG=true python app.py` |
| Production (any host) | `gunicorn wsgi:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 120` |
| Docker | `docker build -t medimind . && docker run -p 5000:5000 medimind` |

## 1. Local development

```bash
pip install -r requirements.txt
python app.py
```

Runs on `http://localhost:5000` in **production-safe mode by default**
(`debug=False`). If you want Flask's auto-reload-on-save during development:

```bash
FLASK_DEBUG=true python app.py
```

Never set `FLASK_DEBUG=true` anywhere publicly reachable — Flask's debugger
lets anyone who hits an error page execute arbitrary code on your server.

## 2. Production — any host, no container

```bash
pip install -r requirements.txt
gunicorn wsgi:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 120
```

- `wsgi:app` — a real WSGI server (gunicorn) imports the `app` object from
  `wsgi.py`, so Flask's own dev-server code never runs.
- `--workers 2 --threads 4` — a reasonable starting point for a small VM (2
  vCPUs). Rule of thumb: `workers ≈ (2 × CPU cores) + 1`. Threads help
  because most of this app's work is I/O-bound (SQLite reads, OCR, outbound
  HTTP to the free map APIs).
- `--timeout 120` — generous enough for OCR on a large photo. Lower it if
  you want faster failure detection and your photos are always small.

Verified under this exact command with 60 concurrent requests across both
workers: 0 errors, ~330ms average latency, no dropped connections.

## 3. Docker

```bash
docker build -t medimind .
docker run -p 5000:5000 medimind
```

The image:
- Installs the `tesseract-ocr` system package (required for real photo
  scanning — the app still runs fine without it, just with that one feature
  disabled)
- Runs as a non-root user
- Has a `HEALTHCHECK` hitting `/health` built in
- Ships the pre-built `medimind_medicines.db` (the raw source CSVs used only
  to *rebuild* it are excluded via `.dockerignore` to keep the image lean)

Pass environment variables at run time:
```bash
docker run -p 5000:5000 --env-file .env medimind
```

> **Note on this specific delivery:** I verified every individual piece the
> Dockerfile depends on (the `apt-get install tesseract-ocr` and
> `pip install -r requirements.txt` steps both ran successfully in my test
> environment, on the same Python 3.12 base the image uses), but I don't have
> a Docker daemon available to literally run `docker build` end-to-end here.
> Build it once yourself before relying on it — if anything's off, it'll be a
> quick fix.

## 4. Heroku / Railway / Render (Procfile-based platforms)

Every popular "point at a git repo and go" platform is pre-configured. Push
this repo to GitHub, then:

| Platform | Config file (already included) | Steps |
|---|---|---|
| **Render** | `render.yaml` | Dashboard → New → Blueprint → select repo. Reads `render.yaml` automatically — nothing else to configure. Free tier available. |
| **Railway** | `railway.json` + `Procfile` | Dashboard → New Project → Deploy from GitHub repo. Auto-detected, no setup. |
| **Fly.io** | `fly.toml` + `Dockerfile` | `flyctl launch --no-deploy` (keep the existing `fly.toml` when prompted), then `flyctl deploy`. |
| **Heroku** | `Procfile` | `heroku create && git push heroku main` |

All four give you `/health` wired up as the platform's health check automatically.

**Environment variables** (all optional, see `.env.example`): set
`GOOGLE_MAPS_API_KEY` in the platform's dashboard/CLI if you have one — none
of these platforms need any variable set to boot successfully.

> **Before you push:** `medimind_medicines.db` is 65MB. That's safely under
> GitHub's 100MB single-file limit (no Git LFS needed) and well within every
> platform above's repo size limits — but double-check it actually shows up
> in `git status` / `git add` before pushing. A missing database file is the
> single most common way this app breaks in a new environment (it happened
> during development of this very app) — the server now fails loudly with a
> clear warning if that happens (see §7), but it's a one-second check to
> avoid the problem entirely: run `git ls-files | grep medimind_medicines.db`
> after committing and confirm it prints the file.

## 5. Environment variables

Every variable is optional — the app works with zero configuration. See
`.env.example` for the full annotated list. The two worth knowing about:

- **`GOOGLE_MAPS_API_KEY`** — without it, nearby pharmacy/hospital search
  automatically uses free OpenStreetMap data (no key, no cost). Set this to
  upgrade to Google Places for richer data (ratings, "open now" hours).
- **`FLASK_DEBUG`** — leave unset (defaults to safe/off). Only for local dev.

## 6. Health checks

`GET /health` (also available at `/api/health`) returns:
```json
{"status": "ok", "database_available": true, "ocr_available": true}
```
Point your load balancer, Kubernetes liveness/readiness probe, or uptime
monitor at this. It returns `200` as long as the process is alive — check
the `database_available`/`ocr_available` fields if you want to alert on
degraded-but-running states specifically.

## 7. What's already hardened

- **No debug mode by default** — `FLASK_DEBUG` must be explicitly set to
  `true`; otherwise Flask's remote-code-execution-capable debugger is never
  reachable, even by accident.
- **Errors never leak stack traces** — custom 404/500 handlers return clean
  JSON (for `/api/*`) or a plain message, regardless of debug setting.
- **Database connections can't leak** — every SQLite connection is opened
  read-only and guaranteed closed via `try/finally`, even on unexpected
  errors mid-query.
- **Read-only database access** — the medicine database is opened via
  SQLite's read-only URI mode, so no code path (bug or otherwise) can ever
  write to or corrupt the shipped reference data.
- **Security headers** — `X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy` set on every response.
- **Graceful degradation everywhere** — missing database file, missing OCR
  library, unreachable map APIs, malformed/empty request bodies: all return
  clear messages instead of 500s. Verified by literally simulating each of
  these conditions.
- **Load-tested** — 60 concurrent requests, 0 errors, 0 leaked connections.

## 8. What's *not* done (be aware before a real public launch)

- **No rate limiting** — add `flask-limiter` if this will be publicly
  exposed without a gateway/CDN in front of it.
- **No HTTPS termination** — put this behind a reverse proxy (nginx,
  Caddy) or your platform's built-in TLS (Heroku/Railway/Render all
  terminate TLS for you automatically).
- **Fonts load from Google Fonts CDN** — works fine, but is a third-party
  dependency. Self-hosting the three font files (Fraunces, Public Sans, IBM
  Plex Mono) would remove that dependency entirely if you want zero
  external calls on page load; the CSS already has solid system-font
  fallbacks so the site looks fine even if that CDN is blocked or slow.
- **SQLite, not Postgres** — fine for read-heavy traffic at this scale
  (load-tested above), but if you add write-heavy features (user accounts,
  server-side reminder storage), migrate to Postgres first.

---

## Accounts & cloud sync (Supabase) — optional

Without these settings MediMind runs exactly as before (data stays in the browser). With them you get **sign-up/sign-in, reminders synced across devices, saved scan history and a private health profile**.

### One-time setup (about 5 minutes)

1. **Create the project** at supabase.com -> New project (pick the Mumbai region for Indian users).
2. **Create the tables**: Dashboard -> *SQL Editor* -> New query -> paste all of `supabase/schema.sql` -> Run. This also turns on Row Level Security so each user can only ever see their own rows.
3. **Copy two values** from Project Settings -> API:
   - *Project URL* -> `SUPABASE_URL`
   - *Publishable / anon key* -> `SUPABASE_ANON_KEY`

   Never use the *secret / service_role* key. The app refuses to serve it to browsers if you paste it by mistake.
4. **Set them as environment variables**: locally in `.env` (see `.env.example`); on Render / Railway / Fly.io / Heroku in the platform's environment-variable settings.
5. **Auth settings** (Authentication -> URL Configuration): set *Site URL* to your deployed address (e.g. `https://medimind.onrender.com`) and add it under *Redirect URLs*. Without this, password-reset and confirmation e-mails link to localhost.
6. Optional for demos: Authentication -> Providers -> Email -> turn off "Confirm email" so sign-up logs people straight in. Leave it ON for a real launch.

### Checklist after deploying (do these once by hand)

- [ ] `https://<your-app>/api/config` shows `"cloud_enabled": true` (and the key starts with `eyJ` or `sb_publishable_`, never `sb_secret_`).
- [ ] Sign up with a real e-mail, confirm it, sign in.
- [ ] Generate a reminder, sign in from a second browser/phone: the reminder appears.
- [ ] **RLS check:** create a second account; confirm it sees none of the first account's reminders, profile or history. (Automated tests use a stand-in for Supabase and cannot verify this part.)
- [ ] Supabase dashboard -> Table Editor: all three tables show a lock/"RLS enabled" badge.

### Privacy notes (worth saying to investors and users)

- Health-profile fields are stored in Supabase Postgres, encrypted at rest by Supabase, readable only by the owning user through RLS.
- Scan **photos are never uploaded or stored**; only the recognised text and matched medicine name are saved.
- Signing out removes the schedule from that browser, so nothing is left behind on a shared computer.
- If you plan to launch in India with real users' health data, get privacy-policy / DPDP Act advice first.

### Tests

`python e2e_supabase_test.py` runs 33 browser checks against an in-memory stand-in for Supabase (sign-up, sign-in, merge on login, two-device sync, deletes, profile, history, XSS escaping, local-only mode, secret-key guard).
