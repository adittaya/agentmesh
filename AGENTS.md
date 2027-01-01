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
- Change: Performed real-browser E2E testing of the Dashboard UI feature area
  against `https://agentmesh-v15c.onrender.com` and `https://agentmesh-aoq.pages.dev`
  using Playwright. Signed up + logged in with provided credentials. Tested 60
  test cases across both targets: 53 passed, 7 failed. Found 2 route bugs
  (`/default/` → 404, `/default/connections` → 404), 1 CSP violation
  (inline script in base.html), and 1 Cloudflare Pages network error
  (`/dashboard/partials/tasks` ERR_ABORTED). Test script and report at
  `/tmp/opencode/agentmesh-test/dashboard/`. Screenshots at
  `/tmp/opencode/agentmesh-test/screenshots/`. No source files modified by this
  session. No secrets written to any file. AGENT.md updated with §13.13
  Dashboard UI live testing results.
- Verification: All 13 authenticated dashboard routes return 200 on both
  targets. CSRF protection works (403 without token, 200 with valid token).
  Flash messages render correctly. Navigation elements all present.
- Next: Fix Bug 2 (add connections.dashboard_router to /{project_id} mount
  loop in app/main.py:233-265), Fix Bug 1 (/{project_id}/ trailing-slash
  resolution), Fix Bug 3 (remove redundant inline script from base.html),
  investigate Render logout session-clearing.

Never commit secret files (`Web`, `Supabase`, `Supabase_credential.env`,
`credential.env`, `.env.local.sh`, `tmp/*probe.mjs`, `tmp/*seed*.sh`).
