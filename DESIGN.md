# Design System: AgentMesh — “Sage & Stone”

`DESIGN.md` is the single source of truth for the AgentMesh control plane UI. The live app (`app/static/css/app.css`), the Jinja templates and the linked design artifacts follow this system.

**Direction:** a calm, premium, eye-friendly workspace that helps people connect agents and get useful work running quickly. Use a warm gray canvas, soft sage surfaces, restrained green actions and muted blue supporting accents. Keep one obvious primary action per page and show the next step beside the current task. Dark mode remains available as an explicit preference and uses the same muted sage and blue character.

The management information order stays attention-first: **what needs action → health/status with freshness → live work with failure reasons → next-step guidance → shortcuts → reference data**. Every problem card offers its next action where it is seen; no operator transcribes an ID or token between pages.

## 1. Visual Theme & Atmosphere

A **quiet, practical workspace**: warm gray page canvas, light sage gray cards, soft charcoal text, muted blue secondary details and subtle borders. Primary actions use sage green with white text. Depth comes from spacing and fine borders, with restrained shadows only for floating navigation and dialogs. The mood is **clear, calm, dependable**.

Apple's foundations still govern decisions: purpose, agency, responsibility, familiarity, flexibility, simplicity (not minimalism), craft, delight. Delight is a by-product of the other seven, never confetti added on top.

The warm gray theme is the default regardless of device preference. A user can opt into the coordinated dark palette with the theme control; layout, wording and component behavior remain the same.

## 2. Color Palette & Roles

### Warm gray theme (default)

| Role | Token | Value | Use |
|---|---|---|---|
| Canvas | `--bg` | `#F4F5F2` | page background |
| Surface | `--surface` | `#E6EAE6` | cards and dialogs |
| Surface 2 | `--surface-2` | `#EEF0ED` | grouped controls and alternate rows |
| Surface 3 | `--surface-3` | `#DCE1DC` | selected or inset surface |
| Line | `--line` | `#DCE1DC` | structural border |
| Text | `--text` | `#34413D` | primary content |
| Quiet | `--muted` | `#536B61` | supporting text and sage accents |
| Faint | `--faint` | `#5A685F` | secondary labels |
| Accent | `--accent` | `#536B61` | primary actions, links, focus and active states |
| Accent hover | `--accent-strong` | `#43584F` | action hover |
| Accent soft | `--accent-soft` | `#E0E7E2` | selected navigation and quiet emphasis |
| Secondary accent | `--secondary-accent` | `#8A9AAB` | quiet secondary details and model variant badges |
| Success | `--success` | `#4F755C` | healthy states |
| Warning | `--warning` | `#806B3D` | attention states |
| Danger | `--danger` | `#9A5A5C` | error and destructive states |

Primary buttons use white text on sage. The specified blue is a secondary accent; use it for restrained surfaces, borders and decorative details rather than small text. Status colors carry meaning only and always pair with a label. Keep the page composed primarily of warm neutrals with little accent fill.

### Dark theme

The optional dark palette keeps the same sage and muted blue accents over softened charcoal surfaces. It is defined through the same role tokens in `app/static/css/app.css`; components must not introduce a separate page-specific color palette.

## 3. Typography

- **UI Sans**: `Inter, -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", system-ui, sans-serif`. Base `15px/1.5`, antialiased, `font-optical-sizing: auto`.
  - `h1`: `28px/32px` on phones, `32px` on desktop; `700`, `-0.03em` tracking, `1.14` leading.
  - `h2`: `21px/24px` on phones, `24px` on desktop; `700`, `-0.01em`.
  - Card title: `17px/18px`; body `15px/16px`; supporting copy `13px/14px`.
  - Eyebrows, group titles and section labels are **sentence case**, `12.5px`, `700`, mild tracking. No decorative all-caps.
  - Tracking is size-specific: large text tightens, small text opens slightly. Leading is inverse to size.
  - Text inputs are at least `16px` on coarse pointers (no iOS zoom). Numerals are `tabular-nums`.
- **Telemetry Mono**: `ui-monospace, SFMono-Regular, Menlo, Consolas, monospace` for endpoints, keys, hashes and tool names (`12px`).

## 4. Motion & Materials

- **Response on press**: `:active` feedback on pointer-down, not click — `transform: scale(0.97)`, ≤100 ms. Continuous 1:1 tracking during drags.
- **Interruptibility**: every gesture-driven animation starts from the current on-screen value, inherits velocity, and can be reversed mid-flight. Never lock input during a transition.
- **Springs for touch**: critically damped by default (`response ≈ 0.35s`, no overshoot). CSS uses `cubic-bezier(0.32, 0.72, 0, 1)` for sheets and `cubic-bezier(0.2, 0.8, 0.2, 1)` for UI.
- **Spatial consistency**: a sheet enters from the bottom and dismisses to the bottom; menus scale from their trigger with `transform-origin` at the source.
- **Materials**: top bar, tab bar and sheets are translucent with a bright top hairline and soft blur. Content surfaces are solid. One shallow ambient wash sits at the top of the canvas; nothing else glows.
- **Reduced motion / transparency / contrast**: `@media (prefers-reduced-motion: reduce)` swaps slides for short cross-fades and drops overshoot; `prefers-reduced-transparency: reduce` frosts surfaces solid; `prefers-contrast: more` adds defined contrasting borders.

## 5. Components (visual contract)

- **Buttons** (`.btn`, `.btn-sm`, `.icon-btn`): `44px` minimum, `48px` primary/fields, `12px` radius. Primary = sage fill + white text; secondary/ghost = warm neutral surface + visible hairline + primary text; danger = red text/dot on neutral surface. Press scale `0.97`.
- **Cards** (`.card`, `.metric-card`, `.item-card`): grouped-list surfaces, `18px` radius, visible hairline border, one soft contact shadow. Head `16px 18px`; body `18px`; rows separated by inset whisper dividers.
- **Code and output** (`.code-panel`, `.output-body`): soft sage surfaces with charcoal monospace content. Keep sage for small highlights and active controls so logs remain easy to read.
- **Top bar**: sticky `56px` glass bar on phones, `64px` on desktop. Brand mark is a filled accent squircle; project switcher is a full-width neutral pill on phones; theme and account controls are equal square icon buttons.
- **Navigation**: desktop links plus More; phone tab bar is a floating five-segment warm neutral bar — **Overview, Connect, Colab, AI, More** — with one sage-tinted active segment. These destinations follow the agent setup and run workflow. Files stay in More, with quick access from Overview. Tab labels are scoped to the bar so they can never leak into the More page. More opens a full-screen page grouped into Workspace, Agent & API, AI and Settings.
- **Inputs** (`.input`, `.select`, `textarea.input`): `48px`, `12px` radius, surface fill, line border; focus swaps to accent border + `3px` focus ring. Placeholder faint. Checkbox rows `44px`.
- **Badges & status**: `999px` pills, sentence case. Neutral fill and border with a semantic dot + text; success green, idle/degraded amber, error/offline red. No filled amber blocks competing with the primary action.
- **Auth card**: `460px` max, `18px` radius, generous padding, full-width primary button, inline semantic alerts, accessible password toggles.
- **Quick tiles / stats**: `72px` min-height workflow tiles, `16px` radius, icon, action title and one plain-language description. The attention card is the single hero with a `1.125rem` title and a `4px` danger rail; metric cards use a large tabular value, short context and explicit destination.
- **Toasts**: one system. Material card with semantic leading edge, `role="alert"` for errors, `role="status"` otherwise, safe-area offset.
- **Live regions**: polling preserves focus, shows "Updated HH:MM:SS", marks `aria-busy`, backs off on failure; failed tasks show the reason inline.
- **Approval gates**: explicit gate card with a copyable token; irreversible actions use a named dialog with a focus trap and safe-area padding.

## 6. Layout & Responsive

- Desktop content capped at `1160px`, centered with responsive `14–24px` gutters; the page canvas stays warm gray.
- Metrics use two columns on phones, four on wide screens. Workflow shortcuts stack on phones and become three columns at `≥760px`; form grids become two-up at the same breakpoint. Tables become labelled cards below `700px`.
- Spacing: `4px/8px` baseline; `12–24px` between cards, `16–18px` card padding, `20px` page-head margin, `12px` form gap.
- Structural breakpoints: `760px` (nav), `700px` (tables), `359px` (extra-narrow guards) only. Every interactive control ≥`44px`; safe-area insets on every fixed or modal surface.
- Long tool names wrap. **No horizontal page scroll at any width**; the project menu is viewport-anchored. Content has `108px + safe-area` bottom padding so the floating tab bar never permanently covers data.

## 7. Content & Anti-clutter

- No fake telemetry, decoration labels or all-caps eyebrows. One visually dominant action per view; advanced commands in overflow.
- Progressive disclosure without hiding the page's primary job. Meaningful empty states tell the user what to do next; the Overview checklist turns setup into checkable steps with quiet status text, not loud badges.
- Canonical surfaces: one place to create access keys, one to manage tool permissions, one to configure provider credentials.
- Plain language: "Connected accounts", "Access keys", "Sandbox profile", "Project"; sentence case everywhere.
- One job per page: Overview = status and next actions; Connect = MCP links, permissions and readiness; Colab = notebook execution and GPU sessions; AI = providers, credentials, models and AI MCP instances; More = the full directory, including files, projects, integrations and agent tools.

## 8. Implementation Notes

- All visual values are CSS custom properties in `:root`; the warm gray palette is the default regardless of OS preference, and dark values apply only via `:root[data-theme="dark"]`.
- The shared token cascade is the consolidation layer. It deliberately overrides older component rules so one contract wins. Scoped selectors (`.bottom-nav > a > span`) are mandatory for shared chrome; descendant selectors must never reach into the full-screen More page.
- The toggle in `app/static/js/app.js` stores `agentmesh-theme` in `localStorage` and sets `data-theme` on `<html>`; the default stays warm gray until the user explicitly selects dark mode.
- Never introduce raw hex/rgba literals in templates or component CSS — add a role token instead. Keep `DESIGN.md` in sync with the app.

## 9. Mobile-first information architecture

The phone is the primary canvas, not a shrunken desktop. The mobile shell uses five persistent destinations, ordered by operator frequency: **Overview → Connect → Colab → AI → More**. Desktop navigation exposes the same four primary pages and keeps the rest under More.

- **Overview** — project health, attention, live work and next actions.
- **Connect** — MCP links, tool permissions, connection readiness and Sandbox compatibility.
- **Colab** — notebook execution, runtimes and GPU sessions.
- **AI** — providers, credentials, model catalog and MCP endpoints.
- **More** — a **full-screen navigation page**, not a floating sheet. It hides the tab bar while open, has its own title and close control, and groups every remaining destination into four labelled sections: **Workspace**, **Agent & API**, **AI**, **Settings**. Files and packages live in these sections. Each row has an icon, a plain-language description and a chevron; only one column is ever scanned. Exactly one tab is active: primary pages light their own tab, every other page lights More.

The attention-first order is unchanged, but the dashboard opens with a single context header: eyebrow **Project dashboard**, the project name as `h1`, one short description, and a **Live · Workspace health** line with semantic coloring. The primary CTA is the next best action; the secondary CTA is always visible underneath on phones.

Problems use one compact **attention card**: `Action required`, issue count, a specific title, the impact in one sentence, a semantic tag, and a single next-action button. Additional issues appear as small chips, never as a second nested list.

Summary tiles are **metric cards**, not number containers: each is a link with an icon, label, large tabular value, one line of real context and an explicit destination. All four share one height and the same internal rhythm.

Spacing follows an 8px rhythm with 16–18px card padding, 44–48px touch targets, 14px page gutters and `108px + safe-area` bottom padding so the floating tab bar never covers content. Headers collapse to a 56px glass bar on phones. Secondary text uses measured AA contrast. The same components and IA are available on desktop; only the density changes. Anchor offsets include `env(safe-area-inset-top)` so deep links never land under the notched header.

## 10. Dark palette contract

The optional dark theme uses softened charcoal canvas and surfaces with sage controls, muted blue secondary detail and the same semantic status roles. Dark values live only under `:root[data-theme="dark"]`; components consume shared tokens instead of hard-coded colors.

## 11. Colab workspace and compatibility

`/colab` is the compute workspace. It helps the user find or start a runtime, create or resume a session, execute code and inspect files. Show the active Google account and runtime state near the relevant actions; explain Google-side capacity or quota errors inline. The Colab access-token flow lives at `/colab/token` and is separate from routine execution.

CodeSandbox is not an active provider. Do not show CodeSandbox credentials, setup instructions or profile creation in the product UI. `/sandboxes` and `/orchestration` are retired compatibility URLs that redirect to Colab. `/Sandbox/MCP` remains only for existing clients and maps legacy `sandbox_*` names to Colab-backed tools; `/Collab/MCP` is the canonical endpoint for new integrations.

## 12. Prototype alignment across secondary pages

The static HTML prototype was used as a layout reference only. Its real patterns were ported; its sample counts, generated keys and demo data were not. Every existing route, form action, field name, `data-*` hook and JS behavior is preserved.

- **Page head contract** — every secondary page uses an eyebrow, one `h1`, one factual subtitle and an action row containing only actions. Live status chips live in a `.status-summary` under the subtitle rather than mixed into buttons.
- **Navigation completeness** — Projects is a first-class destination in the More directory, so every page is reachable on a phone. Section counts in the More directory are derived from the link lists and cannot drift.
- **Dense records as cards** — wide task, file, endpoint and plan tables become `.item-card` rows on small screens. Each card keeps a strong title, a compact metadata line and full-width error text; long IDs and URLs are copyable and wrap instead of forcing horizontal scrolling.
- **Progressive disclosure** — advanced configuration stays collapsed, search/filter toolbars stay above the records, and empty states carry an icon plus a CTA to a real existing route.
- **Narrow-screen guards** — action rows wrap, growable list content can shrink below 480px, and code values wrap anywhere. The five-tab bar, `108px + safe-area` content padding and aligned dark tokens remain unchanged.
- **Deployment-wide OAuth setup** — one Google OAuth client is stored in Cloudflare Worker secrets and one canonical callback (`/auth/google/callback`) is registered once in Google Cloud. Every project reuses it; the project is carried in the signed OAuth session/state and restored after callback, so new projects never require a Google Cloud change. Connections and project cards show the same shared redirect URI with a copy button; no client secret is ever shown.
- **OAuth failure guidance** — Google `invalid_client`, `redirect_uri_mismatch` and `invalid_grant` responses are translated into actionable messages during the callback. No secret or raw Google error body is echoed back to the browser.

Where the prototype had no real backing data (counts, keys, sessions), the app continues to render only values supplied by its routers.

## 13. Google Colab access-token tab

`/colab/token` is the **Access token** tab beside the Colab workspace. It reuses the active, project-owned Google connection; it does not add a second OAuth flow. A CSRF-protected POST to `/dashboard/colab/token` exchanges the encrypted refresh token for a fresh Google OAuth access token and renders it in exactly one `no-store` response.

- The token is a masked, read-only field with a `data-token-toggle` reveal control and a `data-copy-source` copy button — the value lives in one DOM node and is never duplicated into an attribute, local storage, a URL, a flash message or a log.
- The response shows only the access token, the owning account, its expiry and whether the `colaboratory` scope is present. The refresh token, OAuth client secret and stored access token never enter a template context.
- The token is intended for `Authorization: Bearer <token>` against `https://colaboratory.googleapis.com/mcp`. A missing Colab scope shows a reconnect notice instead of a misleading token.
- Without an active connection the POST redirects to `/connections`; on a Google failure it redirects back with a generic error. Neither path carries the token.

## 14. Complete Colab tool coverage

The website and its MCP endpoints expose every current official Colab MCP tool: `create_runtime`, `list_runtimes`, `get_runtime`, `delete_runtime`, `create_session`, `list_sessions`, `delete_session`, `execute_code`, `get_subscription` and `list_runtime_specs`. All 13 legacy `colab_*` names remain valid and map to those canonical tools, so existing routes, saved agents, toggles and permissions keep working.

- `colab_upload_file` and `colab_download_file` perform real file transfer through the runtime's trusted `.colab.dev` connection, not a simulation. Upload accepts text or `content_base64`; download returns text or base64. Runtime proxy tokens stay server-side and are never logged or returned to the browser.
- `colab_install_packages` is implemented as a guarded `execute_code` pip call, and `colab_get_execution` resolves to the live `execute_code` result.
- Native tool names and their legacy aliases share one permission row, so disabling a tool in Connected accounts blocks both spellings.
- MCP responses are decoded from JSON or Server-Sent Events, matching the shapes returned by the live endpoint.

## 15. Project-scoped MCP endpoint readiness

Every project, including the **Default** project, owns its integration toggles and provider connections. The MCP directory now explains and repairs that state in place instead of showing a bare "Not ready" chip:

- A connected Google or GitHub account counts as a configured credential for its MCP endpoint, even when no legacy server-side integration config exists.
- Connecting a Google account enables that project's Colab bridge automatically; connecting a GitHub token enables the GitHub bridge. Explicit disables remain authoritative and can be undone with the new **Enable this bridge** button on `/mcp`.
- Each endpoint card shows either the connected account or a direct link to the exact setup page, so the user never has to guess whether the missing piece is a toggle or an authorization.
- The Default project behaves exactly like any other project; its dedicated paths have no prefix, while other projects use `/{project_id}/…`.

## 16. Google Token Manager

`/token-manager` is the project-level home for Google credential lifecycle actions. It reuses the existing Google OAuth client, callbacks, encrypted project connection and Colab minting service; it does not create a second OAuth app or a global credential store.

- **Generate Google Refresh Token** is a CSRF-protected POST that starts the existing authorization-code flow with `access_type=offline` and `prompt=consent`. The callback stores the encrypted refresh token on the active project's connection and renders it once in a `no-store`, `no-referrer` response with masked reveal and `data-copy-source` copy controls.
- **Generate New Google Access Token** is a separate CSRF-protected POST that calls the same `mint_colab_access_token()` path as the Colab tab. The fresh access token appears in one `no-store` response with the owning account, Google account ID, expiry, scope status and copy control.
- The status panel shows the connected email, stable Google account ID (`sub`, captured from Google's ID token), connection state and access-token expiry. It reports that expired access tokens refresh automatically through the existing `resolve_active_token()` path.
- Secrets survive in only two places: the encrypted database credential and the single DOM node in the response that created them. They are never placed in a URL, session, flash message, log, static asset or browser storage. The OAuth client secret is never sent to the browser.
