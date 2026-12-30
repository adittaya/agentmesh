# AgentMesh

AgentMesh is an MCP bridge and control plane for AI agents. Gemini-class clients
orchestrate small JSON over public MCP endpoints; Google Colab performs execution
and moves file bytes directly to/from Tigris S3-compatible storage.

**Live app:** https://agentmesh-aoq.pages.dev

> **AGENT.md is the single source of truth** for architecture, MCP endpoints,
> Colab rules, artifact transfer, deployment, environment variables, security,
> and troubleshooting. Read it before making changes or wiring an agent:
> [`AGENT.md`](AGENT.md). `/agent.md?token=<key>` serves the same guide with a
> generated token embedded; `/agent-guide` shows the copy-paste onboarding flow.

## Architecture in brief

```
Agent / Gemini ──POST JSON-RPC──► Cloudflare Pages + Workers (edge)
                                    ├── Dashboard Worker (website + auth)
                                    ├── Gateway Worker (/v1, /p/*/v1, /models)
                                    ├── feature Workers + Supabase
                                    └── artifacts + presign + MCP dispatch
Colab ─────────direct PUT/GET────► Tigris S3 (bytes never cross the backend)
D1 agentmesh-db ─────────────────► edge auth + artifact metadata
```

- Cloudflare Pages is the public front door. The live website and API are
  Cloudflare-native with no Render fallback or runtime dependency.
- Public MCP endpoints need no bearer token: `/Collab/MCP`, `/Sandbox/MCP`,
  `/Package/MCP`, `/GitHub/MCP`, `/Drive/MCP`, `/UniversalAPI/MCP`, `/MCP`,
  and project-prefixed variants such as `/{project_id}/Collab/MCP`.
- Each project has its own connections, tool permissions, keys, and files.
- The legacy CodeSandbox bridge is retired; `sandbox_*` tools are Colab-backed
  aliases. `system_fix_guide` is an edge-hosted repair tool that works even
  when the backend is degraded.

## Quickstart (local)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
# Set SECRET_KEY, and CONTROL_API_TOKEN for the agent API.
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Open http://127.0.0.1:8000/, sign in, connect Google for Colab, then use the
`colab_*` tools. `make dev` starts the same setup in one command.

## Deploy

```bash
npx wrangler@4 pages deploy cloudflare/pages \
  --project-name agentmesh --branch main
```

Deploy the Dashboard and Gateway Workers with their `wrangler.toml` configs.
Secrets are set with `wrangler secret put`; never commit secret values. The
Python FastAPI app in `app/` and `render.yaml`/`Dockerfile` are legacy/local
only and are not part of the live website path. D1 migrations live in
`worker/migrations/` and are applied with `make d1-migrations`. See `AGENT.md`
§8–9 for the full sequence.

## Database & migrations

Supabase/Postgres schema changes live in `supabase/migrations/` and are owned
by migrations (runtime `ALTER`s are SQLite/local only). See
[`supabase/README.md`](supabase/README.md) for the migration order, apply
commands, and retention rules.

```bash
make db-parity          # verify Postgres schema matches SQLAlchemy models
make db-cleanup         # preview expired telemetry rows (dry run)
make db-cleanup-apply   # delete expired rows in bounded batches
```

Both scripts accept `--dsn` or `$DATABASE_URL`; `--json` is available for
scheduled jobs.

## Tests

```bash
node --test cloudflare/pages/test/   # edge MCP, storage, auth tests
python -m pytest tests/ -q           # full Python suite
make lint                            # Ruff
make mcp-e2e                         # live artifact direct-transfer E2E
```

CI runs Ruff, pytest, and a Node syntax check on pushes and pull requests.

## Repository map

| Path | Purpose |
| --- | --- |
| `AGENT.md` | Unified agent/operations guide (single doc) |
| `app/` | Legacy/local FastAPI backend, routers, services, templates |
| `cloudflare/pages/` | Deployed edge worker, console, and frontend assets |
| `worker/` | D1 schema/migrations and migration tooling |
| `supabase/` | Postgres/Supabase migrations and schema operations guide |
| `scripts/` | Dev/export/cleanup/E2E/MCP, D1 and database maintenance scripts |
| `tests/` | Python test suite |
| `render.yaml`, `Dockerfile` | Legacy Python backend container (not used by the live website) |
| `DESIGN.md`, `.agents/skills/stitch/` | UI design source of truth and design workflow |

## License

Private project. Add a license before distributing.
