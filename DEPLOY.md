# Deployment Guide

This guide walks through deploying the **Volatility Surface** project to production:

- **Frontend** → GitHub Pages (free, ships under your existing `vikalpthukral.com` domain at `/volatility-surface/`)
- **Backend** → Fly.io (Docker container, scale‑to‑zero, free SSL, custom subdomain)

Total time: ~20 minutes. Total cost: typically **$0–3/month** depending on traffic.

---

## Architecture overview

```
┌──────────────────────────────────────────┐         ┌──────────────────────────────┐
│  https://www.vikalpthukral.com           │         │  https://api.vikalpthukral.com│
│  /volatility-surface/                    │ ──────▶ │  (Fly.io machine)            │
│                                          │  HTTPS  │                              │
│  • Static index.html on GitHub Pages     │         │  • FastAPI + uvicorn         │
│  • Tailwind + Plotly via CDN             │         │  • yfinance + curl_cffi      │
│  • No build step                         │         │  • In-memory cache (10 min)  │
└──────────────────────────────────────────┘         └──────────────────────────────┘
```

The frontend is a single static `index.html` file. The backend is a small FastAPI app that needs a long‑lived process so its in‑memory cache survives between requests (this is what keeps Yahoo Finance from rate‑limiting you).

---

## Prerequisites

- A GitHub account with your `vikalpthukral.com` site already set up
- A [Fly.io](https://fly.io) account (sign up is free; payment method required since 2024 but won't be charged for typical hobby usage)
- The `flyctl` CLI installed:
  - **Windows (PowerShell):** `iwr https://fly.io/install.ps1 -useb | iex`
  - **macOS:** `brew install flyctl`
  - **Linux:** `curl -L https://fly.io/install.sh | sh`
- Verify: `fly version`

---

## Repository layout: one repo or two?

I recommend **two separate repos**:

| Repo | Contents | Why |
|---|---|---|
| `vikalpthukral.github.io` (existing) | adds `volatility-surface/index.html` | Frontend ships with the rest of your site, no extra deploy step |
| `vol-surface-api` (new) | `main.py`, `requirements.txt`, `Dockerfile`, `fly.toml`, `.dockerignore`, `.gitignore`, docs | Keeps backend deploys independent of frontend pushes; Fly only rebuilds when you change Python |

You **can** do it in one monorepo, but then every typo fix on `index.html` will retrigger Fly to scan for changes. Two repos is cleaner.

---

## Part 1 — Backend on Fly.io

### Step 1.1 — Create the backend repo

```bash
cd /path/to/your/projects
mkdir vol-surface-api
cd vol-surface-api

# Copy these files from this project into the new repo:
#   main.py
#   requirements.txt
#   Dockerfile
#   fly.toml
#   .dockerignore
#   .gitignore

git init
git add .
git commit -m "Initial commit: volatility surface API"

# Push to GitHub
gh repo create vol-surface-api --public --source=. --remote=origin --push
# (or do it manually via the GitHub UI + git remote add)
```

### Step 1.2 — Pick an app name & region

Open `fly.toml` and change the `app` line if `vol-surface-api` is already taken (Fly app names are globally unique):

```toml
app = "vol-surface-api-vikalp"   # or whatever is available
primary_region = "iad"           # iad = Virginia. Use "lhr" (London), "sin" (Singapore), etc.
```

Find the closest region: `fly platform regions`

### Step 1.3 — Launch the app

```bash
fly auth login
fly launch --no-deploy --copy-config --name vol-surface-api-vikalp
```

When prompted:
- **Use existing fly.toml?** → Yes
- **Set up Postgres / Redis / Tigris?** → No
- **Deploy now?** → No (we'll do it manually next so we can watch the logs)

### Step 1.4 — Set environment variables (CORS allowlist)

This is the critical security step. Lock the API down to **only** your production frontend origins:

```bash
fly secrets set ALLOWED_ORIGINS="https://www.vikalpthukral.com,https://vikalpthukral.com"
```

If you're testing from a local frontend before DNS is set up, temporarily add localhost:
```bash
fly secrets set ALLOWED_ORIGINS="https://www.vikalpthukral.com,https://vikalpthukral.com,http://localhost:5500,http://127.0.0.1:5500"
```

Verify:
```bash
fly secrets list
```

### Step 1.5 — Deploy

```bash
fly deploy
```

This builds the Docker image, pushes it to Fly's registry, boots a machine, and runs the health check. First deploy takes 2–4 minutes.

### Step 1.6 — Verify the API is live

```bash
fly status
fly logs
```

You should see Uvicorn boot lines. Then hit the public URL:

```bash
# Open in browser:
https://vol-surface-api-vikalp.fly.dev/
https://vol-surface-api-vikalp.fly.dev/api/options/SPY
https://vol-surface-api-vikalp.fly.dev/api/risk-free-rate
```

If `/api/options/SPY` returns the JSON payload with thousands of contracts — **the backend is live**.

---

## Part 2 — Custom subdomain (optional but recommended)

Skip this section if you're happy with the `*.fly.dev` URL. Otherwise, point `api.vikalpthukral.com` at Fly.

### Step 2.1 — Get the Fly DNS targets

```bash
fly ips list
fly certs add api.vikalpthukral.com
```

Fly will print the DNS records you need to create. Typically:

| Type | Name | Value |
|---|---|---|
| `A` or `AAAA` | `api` | (Fly IPv4 / IPv6 from `fly ips list`) |
| `CNAME` | `api` | `vol-surface-api-vikalp.fly.dev` |

A single CNAME record is the easiest. Use whichever your DNS provider prefers.

### Step 2.2 — Add the DNS record at your registrar

In your DNS provider for `vikalpthukral.com` (Cloudflare, Namecheap, GoDaddy, etc.) add:

```
Type:  CNAME
Name:  api
Value: vol-surface-api-vikalp.fly.dev
TTL:   Auto / 300
```

### Step 2.3 — Wait for the certificate to provision

```bash
fly certs show api.vikalpthukral.com
```

When `Status` flips to `Ready` (usually within a few minutes once DNS propagates), open `https://api.vikalpthukral.com` in a browser. You should see the JSON health response with a valid SSL certificate.

---

## Part 3 — Frontend on GitHub Pages

### Step 3.1 — Drop the page into your existing repo

In your `vikalpthukral.github.io` (or whichever repo backs `www.vikalpthukral.com`):

```bash
cd /path/to/vikalpthukral.github.io
mkdir -p volatility-surface
cp /path/to/vol-surface-api/index.html volatility-surface/index.html
```

### Step 3.2 — Point the frontend at your live API

Open `volatility-surface/index.html` and find this line near the top of the `<head>`:

```html
<meta name="api-base" content="" />
```

Change it to your production API URL:

```html
<meta name="api-base" content="https://api.vikalpthukral.com" />
```

(Or, if you skipped the custom subdomain, use the `*.fly.dev` URL directly.)

### Step 3.3 — Commit and push

```bash
git add volatility-surface/
git commit -m "Add volatility surface visualizer"
git push
```

GitHub Pages will redeploy within ~60 seconds. Open:

```
https://www.vikalpthukral.com/volatility-surface/
```

Click **FETCH / UPDATE** with `SPY` in the input box. If you see the 3D surface render — **you're live in production**.

---

## Part 4 — Smoke test checklist

Before declaring victory, walk through this list:

- [ ] `https://api.vikalpthukral.com/` returns `{"status": "ok", ...}`
- [ ] `https://api.vikalpthukral.com/api/options/SPY` returns thousands of contracts
- [ ] `https://api.vikalpthukral.com/api/risk-free-rate` returns a `rate` field
- [ ] `https://www.vikalpthukral.com/volatility-surface/` loads with the dark UI
- [ ] Clicking **FETCH / UPDATE** with `SPY` renders a 3D surface
- [ ] Browser DevTools → Network shows `200 OK` on the `/api/options/SPY` call (no CORS errors)
- [ ] Switching **CALLS / PUTS**, dragging **DTE** & **moneyness** sliders updates the surface
- [ ] **Smoothing** slider visibly changes the mesh density
- [ ] **Color palette** swatches re‑theme the entire UI
- [ ] **Theme toggle** in the header flips dark/light
- [ ] **PNG export** downloads a high‑resolution image
- [ ] **CSV export** downloads the contract chain
- [ ] Test 2–3 other tickers: `QQQ`, `NVDA`, `TSLA`

---

## Part 5 — Cost & scaling notes

### Fly.io pricing (as of 2026)
- **shared‑cpu‑1x with 512mb** ≈ **$1.94/month** if always on
- With `auto_stop_machines = "stop"` and `min_machines_running = 0` (already in your `fly.toml`), the machine sleeps when idle and only runs while serving requests. For a personal portfolio page, expect **~$0–3/month**.
- Outbound bandwidth is free up to 160GB/month. You will not hit this.

### Cold starts
With scale‑to‑zero, the first request after an idle period takes ~2–5 seconds to boot the container. After that, requests are instant for 5 minutes (the Fly idle window) and the in‑memory cache stays warm for 10 minutes.

If you want zero cold starts (and don't mind the ~$2/month cost), change `fly.toml`:
```toml
min_machines_running = 1
```
Then `fly deploy`.

### Memory tuning
512mb is comfortable. If you ever get OOM errors, bump it:
```bash
fly scale memory 1024
```

---

## Part 6 — Updates & redeploys

### Backend changes
```bash
cd vol-surface-api
# edit main.py / requirements.txt / Dockerfile
git commit -am "Tweak something"
git push
fly deploy
```

### Frontend changes
```bash
cd vikalpthukral.github.io
# edit volatility-surface/index.html
git commit -am "Frontend tweak"
git push
# GitHub Pages redeploys automatically
```

### Optional: Auto‑deploy backend on git push

Create `.github/workflows/fly-deploy.yml` in `vol-surface-api`:

```yaml
name: Fly Deploy
on:
  push:
    branches: [main]
jobs:
  deploy:
    name: Deploy app
    runs-on: ubuntu-latest
    concurrency: deploy-group
    steps:
      - uses: actions/checkout@v4
      - uses: superfly/flyctl-actions/setup-flyctl@master
      - run: flyctl deploy --remote-only
        env:
          FLY_API_TOKEN: ${{ secrets.FLY_API_TOKEN }}
```

Then add the token:
```bash
fly tokens create deploy -x 999999h
# Copy the token, then add it as a GitHub secret named FLY_API_TOKEN
gh secret set FLY_API_TOKEN
```

Now every push to `main` triggers a Fly deploy.

---

## Troubleshooting

### `NetworkError when attempting to fetch resource`
- The backend is down or unreachable. Check `fly status` and `fly logs`.
- CORS is blocking the call. Open DevTools → Console for the actual error. Make sure `ALLOWED_ORIGINS` includes the exact origin (with `https://` and no trailing slash).

### `Yahoo rate limited` / `502 Bad Gateway`
- yfinance is being rate limited. The backend already uses `curl_cffi` to impersonate Chrome, but Yahoo can still throttle individual IPs. Wait 15 minutes and try again. If persistent, restart the Fly machine: `fly machine restart <machine-id>`.

### Cold start takes >10 seconds
- The first fetch on a brand‑new container also has to download yfinance metadata. Subsequent fetches use the in‑memory cache and are instant.
- Set `min_machines_running = 1` in `fly.toml` if cold starts bother you.

### "Module not found: curl_cffi" in production
- Confirm `curl_cffi>=0.7.0` is in `requirements.txt`.
- Run `fly deploy` again to rebuild the image.

### CORS still failing after setting `ALLOWED_ORIGINS`
- Origins must match **exactly**: protocol, host, and port. `https://vikalpthukral.com` and `https://www.vikalpthukral.com` are *different* origins. Include both.
- After `fly secrets set ...`, Fly automatically restarts the machine. Verify with `fly logs`.

### Custom domain SSL stuck on `Awaiting`
- DNS hasn't propagated yet. Use `dig api.vikalpthukral.com` or `nslookup` to confirm the CNAME is live.
- Cloudflare proxying (orange cloud) sometimes interferes. Switch to "DNS only" (gray cloud) for the `api` record.

---

## Done

You now have a fully self‑hosted, production‑grade volatility surface visualizer running under your own domain, with live options data, a tiny serverless‑ish backend, and ~$0/month operating cost.

Open `https://www.vikalpthukral.com/volatility-surface/` and enjoy.
