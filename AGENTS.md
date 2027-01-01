# AgentMesh — Standing System Instructions

These instructions load automatically in OpenCode (global + project `AGENTS.md`).
They supplement, never replace, `AGENT.md`, which remains the **single source of
truth** for architecture, live URLs, security rules, deployment, and session
continuity.

## Non-negotiable: always update AGENT.md

Every session that reads, analyzes, or changes this project MUST keep `AGENT.md`
current:

1. **Session start** — read `AGENT.md` first, especially its `Session continuity`
   section, then check `git status --short` and `git diff --stat` to confirm the
   recorded checkpoint matches the working tree.
2. **During work** — update `AGENT.md` whenever live URLs, routes, schemas,
   environment variables, security rules, deployment steps, verified behavior,
   or known blockers change. Do not rely on chat history or agent memory.
3. **Before ending any turn or finishing work** — update the `Session continuity`
   section of `AGENT.md` with the exact state:
   - branch, HEAD commit, modified/deleted/untracked files,
   - what was analyzed or implemented,
   - known breakages / blockers with exact file paths and line numbers,
   - verification commands run and their outcomes,
   - the single pending next instruction or decision.
4. **No secrets** — never write tokens, passwords, API keys, or credential file
   contents into `AGENT.md`, `AGENTS.md`, or any committed file.

If a session is lost or a new session opens, resume from `AGENT.md`'s
`Session continuity` section plus `git status`; never guess from lost chat
history.

## Standing architectural rule: public MCP

MCP endpoints are **public and intentionally unauthenticated** — no AgentMesh
bearer token, session, or API key. A project owner connects a Google account
and publishes the public MCP URL; calls execute with that project's connected
account and server-side encrypted credentials. MCP may expose **any**
capability (Colab, Drive, future integrations). Never add authentication to MCP
or restrict it to one provider. Fix only real defects within this model:
explicit disable toggles must fail closed, never trust caller-supplied origins
or URLs for server-side fetches/byte uploads, lock down SQL RPCs against the
public Supabase anon key, bound memory/time, and keep async jobs reliable.

## Standing workspace layout

- **Home / code directory (`/home/adityahalder829/agentmesh`) is for source code
  and committed config only.** Do not create probes, downloads, screenshots,
  logs, test artifacts, or build output here.
- **All other work goes under the temporary directory (`/tmp/opencode`)** —
  scratch scripts, live probes, captures, downloaded data, temporary reports,
  and extracted archives. Scratch currently lives at
  `/tmp/opencode/agentmesh-tmp/`.
- **All build/test caches go to temp too**: run builds and tests with
  `TMPDIR=/tmp/opencode` and `XDG_CACHE_HOME=/tmp/opencode/cache`, and pytest
  with `-o cache_dir=/tmp/opencode/pytest_cache`, so `.pytest_cache`,
  `.ruff_cache`, `.wrangler/cache`, `node_modules`, and build output never
  accumulate in the home code directory.
- Never commit secret files (`Web`, `Supabase`, `Supabase_credential.env`,
  `credential.env`, `.env.local.sh`, probe scripts).

## Verification contract

Before declaring a change complete, run what applies:

```bash
find cloudflare -name '*.js' -not -path '*/node_modules/*' -print0 | xargs -0 -n1 node --check
node --test cloudflare/pages/test/*.test.mjs cloudflare/workers/dashboard/test/*.test.mjs
python -m pytest tests/ -q
```

## Session continuity (this session)

- Branch/HEAD: 2c50006 "Update AGENT.md — code cleanup completed" (no commit made).
- Change: added `POST /v1/completions` and profile-scoped
  `POST /p/{project_id}/{profile_slug}/v1/completions` to
  `app/routers/ai_gateway.py` (mirrors `chat/completions`; `text_completion`
  envelope `{"id": "cmpl-...", "object": "text_completion", ...}`), plus
  `_completion_payload`, `_text_completion_response`, `_completion_sse_frames`
  helpers, streaming support (`text_completion.chunk`), and a
  `/v1/completions` entry in `/v1/capabilities`. No secrets or config touched;
  no other file modified by this session. Other modified files in `git status`
  (main.py, cloudflare/pages/_worker.js, etc.) are pre-existing environment
  changes, not from this session.
- Verification: `py_compile` clean; `from app.main import app` imports OK;
  route introspection confirms `/v1/completions` and the profile variant
  registered. Not exercised against a live server.
- Next: none pending.

Never commit secret files (`Web`, `Supabase`, `Supabase_credential.env`,
`credential.env`, `.env.local.sh`, `tmp/*probe.mjs`, `tmp/*seed*.sh`).
