# Free HTTPS hosting research (November 2026)

The application needs **two long-running processes**:

1. FastAPI control plane (Python).
2. Node bridge built on `@codesandbox/sdk`, which keeps a WebSocket open to
   CodeSandbox while commands run.

That requirement eliminates static hosts and most serverless platforms. The
table below reflects the providers checked for this project.

| Provider | Free? | Card required? | Runs Docker? | Long-lived WebSockets? | Verdict |
| --- | --- | --- | --- | --- | --- |
| **Render** | Yes, 750 instance-hours/month | **No** | Yes | Yes | **Chosen.** One Docker service can run both processes. |
| Firebase Hosting | Yes (Spark) | No | No | No | Static UI only. Cannot run Python. |
| Firebase Cloud Run / Functions | Requires Blaze | Yes | Yes | Yes | Billing account required. |
| Hugging Face Spaces | Docker/Gradio now need PRO | Yes (paid plan) | Yes | Yes | No longer free for Docker. |
| Koyeb | One 512 MB service | **Yes**, $29 hold | Yes | Yes | Card required since Feb 2026. |
| Fly.io | No free tier for new users | Yes | Yes | Yes | Card required. |
| Railway | Trial credit only | No | Yes | Yes | Not a lasting free tier. |
| Vercel / Netlify | Yes | No | Functions only | No | Serverless time limits; no persistent bridge. |
| Cloudflare Workers | Yes | No | No | Limited | Would require rewriting both services; CPU/time limits. |
| Cloudflare Quick Tunnel | Yes | No | N/A | Yes | Only while your machine is running. |
| GitHub Codespaces | 60–120 core-hours/month | No | Yes | Yes | Stops when idle; not permanent. |
| PythonAnywhere | Yes | No | No | No | No Node/WebSocket bridge. |
| Oracle Cloud Always Free | Yes | **Yes** | Yes | Yes | Card required for signup. |

## Recommended architecture: Render

```
https://<service>.onrender.com
            │
            ▼
   ┌──────────────────────────┐
   │  one Docker container    │
   │  ┌────────────┐          │
   │  │  FastAPI   │ :$PORT   │
   │  └─────┬──────┘          │
   │        │ localhost:8787  │
   │  ┌─────▼──────┐          │
   │  │ Node bridge│          │
   │  └─────┬──────┘          │
   └────────┼─────────────────┘
            ▼
      CodeSandbox API (WSS)
```

Why one container: Render grants **750 free instance-hours per workspace per
month**. Two always-on services would need roughly 1,460 hours. Combining both
processes into one container keeps usage at ~730 hours/month.

### Free-tier limits to expect

- The service sleeps after **15 minutes without traffic**; the next request takes
  about a minute to wake.
- **750 instance-hours/month**; a single always-awake service uses ~730.
- The filesystem is **ephemeral**: SQLite profiles and uploaded artifacts are
  lost on restart or deploy.
- 0.1 CPU / 512 MB RAM. Enough for a control plane, not for heavy builds.

### Persistence options

| Data | Free solution |
| --- | --- |
| Profiles / task history | Optional **Neon** Postgres (free, no card, 0.5 GB). Set `DATABASE_URL`. |
| Profiles on SQLite | Auto-seed one profile from `SEED_CSB_*` at startup. Fine for curl use. |
| Uploaded artifacts | Ephemeral. Add S3/R2/Supabase Storage if artifacts must survive. |

The app normalises `postgresql://...?sslmode=require` to the asyncpg form and
skips SQLite pragmas automatically, so a Neon URL works without code changes.

## Deploy

1. Create a free Render account with GitHub (no card).
2. **New → Blueprint**, connect `adittaya/sandbox-commander`, apply `render.yaml`.
3. Set `SEED_CSB_SANDBOX_ID` and `SEED_CSB_API_KEY` when prompted.
4. Copy `CONTROL_API_TOKEN` and `DASHBOARD_PASSWORD` from the service's
   Environment tab.
5. Call `https://<service>.onrender.com` with curl.

There is no Cloudflare, no tunnel, and no process running on your laptop.
