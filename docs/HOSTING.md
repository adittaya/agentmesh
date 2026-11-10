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

### Persistence (configured)

| Data | Free solution |
| --- | --- |
| Profiles / task history | **Supabase Postgres** free project via the IPv4 session pooler (`aws-1-<region>.pooler.supabase.com:5432`). Set `DATABASE_URL`. |
| Uploaded artifacts | **Supabase Storage** private bucket (`agent-files`), created automatically. Files that exceed the Supabase 50 MB object limit or upload errors automatically fall back to **gofile.io** (unlimited size, no key required, guest links). |
| Backend toggle | `STORAGE_BACKEND=local|supabase|gofile|auto`; default `auto`. |
| Supabase upload cap | `SUPABASE_MAX_UPLOAD_BYTES=52428800` (50 MB). Adjust if you increase your storage tier. |
| Supabase bucket URL | `SUPABASE_URL` (e.g. `https://<ref>.supabase.co`). |
| Storage key per row | The `AgentFile` table now stores `storage_backend`, `storage_key` and `remote_url` so downloads route correctly even after restart. |
| Local development | SQLite plus `STORAGE_DIR`; no Supabase variables needed. |

The app normalises `postgresql://...?sslmode=require` to the asyncpg form and
skips SQLite pragmas automatically. Downloads are redirected to short-lived
signed Storage URLs, so artifact bytes do not pass through the Render container.

## Deploy

1. Create a free Render account with GitHub (no card).
2. **New → Blueprint**, connect `adittaya/sandbox-commander`, apply `render.yaml`.
3. Add a Supabase `DATABASE_URL`, `SUPABASE_URL` and
   `SUPABASE_SERVICE_ROLE_KEY`. Do **not** put CodeSandbox credentials in the
   blueprint: each account is added through the website/API after deploy.
4. Copy `CONTROL_API_TOKEN` and `DASHBOARD_PASSWORD` from the service's
   Environment tab.
5. Open `https://<service>.onrender.com`, sign in, and add one sandbox profile
   per CodeSandbox account from the dashboard.
6. Call the same URL with curl.

There is no Cloudflare, no tunnel, and no process running on your laptop.
