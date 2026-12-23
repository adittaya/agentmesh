# Design System: AgentMesh — "Lime & Ink"

`DESIGN.md` is the single source of truth for the AgentMesh control plane UI. The live app (`app/static/css/app.css`), the Jinja templates and the linked design artifacts follow this system.

**Direction:** a white-first control panel that helps people connect agents and get useful work running quickly. Pair crisp white surfaces and charcoal work areas with a bright lime action color, compact labels and an 8px spacing rhythm. Keep one obvious primary action per page and show the next step beside the current task. Dark mode remains available as an explicit preference.

The management information order stays attention-first: **what needs action → health/status with freshness → live work with failure reasons → next-step guidance → shortcuts → reference data**. Every problem card offers its next action where it is seen; no operator transcribes an ID or token between pages.

## 1. Visual Theme & Atmosphere

A **bright, practical workspace**: white canvas and cards, cool gray section surfaces, fine borders, charcoal code panels and a vivid lime action color. Lime buttons use dark text; deep olive carries small links and focus details where contrast matters. Depth comes from spacing and light borders, with restrained shadows only for floating navigation and dialogs. The mood is **clear, quick, dependable**.

Apple's foundations still govern decisions: purpose, agency, responsibility, familiarity, flexibility, simplicity (not minimalism), craft, delight. Delight is a by-product of the other seven, never confetti added on top.

The default appearance is white even when the device prefers dark mode. A user can opt into the dark palette with the theme control; layout, wording and component behavior remain the same.

## 2. Color Palette & Roles

Ramps were generated in OKLCH and converted to hex. Contrast below was measured on rendered pairs, not guessed.

### White theme (default)

| Role | Token | Value | Use |
|---|---|---|---|
| Canvas | `--bg` | `#ffffff` | white page canvas |
| Surface | `--surface` | `#ffffff` | cards and dialogs |
| Surface 2 | `--surface-2` | `#f5f7fa` | grouped controls and alternate rows |
| Surface 3 | `--surface-3` | `#edf1f6` | selected or inset surface |
| Line | `--line` | `#e0e6ee` | structural border |
| Whisper line | `--line-soft` | `rgba(23,34,51,0.08)` | internal divider |
| Text | `--text` | `#172235` | primary content |
| Quiet | `--muted` | `#536176` | supporting text |
| Faint | `--faint` | `#68778b` | secondary labels |
| Accent (olive) | `--accent` | `#4b5c00` | links, focus and active states |
| Accent hover | `--accent-strong` | `#344100` | hovered links and focus details |
| Accent ink | `--accent-ink` | `#ffffff` | — |
| Accent soft | `--accent-soft` | `#f1f6d6` | selected navigation and quiet emphasis |
| Accent border | `--accent-border` | `#d8e492` | selected control border |
| Action fill | `--action-accent` | `#c5e51b` | primary buttons and brand mark |
| Action ink | `--action-accent-ink` | `#182000` | text on lime actions |
| Success | `--success` | `#16734c` | healthy states |
| Warning | `--warning` | `#946000` | attention states |
| Danger | `--danger` | `#bf3d4f` | error and destructive states |

Focus ring: `rgba(179,211,16,0.28)`. Use semantic status text and dots on neutral surfaces; do not flood the page with status colors.

### Dark theme

| Role | Token | Value | Measured contrast |
|---|---|---|---|
| Canvas | `--bg` | `#0b0b0a` | text on canvas **16.40:1** |
| Surface | `--surface` | `#171715` | text on surface **14.95:1** |
| Surface 2 | `--surface-2` | `#22221e` | muted on surface 2 **7.63:1** |
| Surface 3 | `--surface-3` | `#2e2e28` | — |
| Line | `--line` | `#33332d` | structural hairline |
| Whisper line | `--line-soft` | `rgba(238,234,225,0.07)` | internal divider |
| Text | `--text` | `#eeeae1` | — |
| Quiet | `--muted` | `#b8b3a7` | on surface **8.59:1** |
| Faint | `--faint` | `#9a978c` | on surface **6.14:1** |
| Accent | `--accent` | `#d2ed56` | lime detail |
| Accent hover | `--accent-strong` | `#e0f580` | — |
| Accent ink | `--accent-ink` | `#132000` | — |
| Accent soft | `--accent-soft` | `rgba(197,229,27,0.12)` | — |
| Accent border | `--accent-border` | `rgba(197,229,27,0.34)` | — |
| Success | `--success` | `#4fb57a` | on surface **7.03:1** |
| Warning | `--warning` | `#e2b45c` | on surface **9.33:1** |
| Danger | `--danger` | `#e8797f` | on surface **6.39:1** |

**Rules:** lime marks primary actions and the brand; olive marks links, active navigation and focus text. Primary action text stays dark for strong contrast. Status colors carry meaning only (green healthy, amber idle/degraded, red error/offline) and always pair with a label and a dot. Status chips use a neutral surface with semantic text, never a loud filled badge. Keep lime concentrated on actions and selection details. Never use a token outside its role.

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

- **Buttons** (`.btn`, `.btn-sm`, `.icon-btn`): `44px` minimum, `48px` primary/fields, `12px` radius. Primary = lime fill + dark text; secondary/ghost = white surface + visible hairline + primary text; danger = red text/dot on neutral surface. Press scale `0.97`.
- **Cards** (`.card`, `.metric-card`, `.item-card`): grouped-list surfaces, `18px` radius, visible hairline border, one soft contact shadow. Head `16px 18px`; body `18px`; rows separated by inset whisper dividers.
- **Code and output** (`.code-panel`, `.output-body`): charcoal work surfaces with off-white monospace content. Keep lime for small highlights and active controls so logs remain easy to read.
- **Top bar**: sticky `56px` glass bar on phones, `64px` on desktop. Brand mark is a filled accent squircle; project switcher is a full-width neutral pill on phones; theme and account controls are equal square icon buttons.
- **Navigation**: desktop links plus More; phone tab bar is a floating five-segment white bar — **Overview, Connect, Colab, AI, More** — with one blue-tinted active segment. These destinations follow the agent setup and run workflow. Files stay in More, with quick access from Overview. Tab labels are scoped to the bar so they can never leak into the More page. More opens a full-screen page grouped into Workspace, Agent & API, AI and Settings.
- **Inputs** (`.input`, `.select`, `textarea.input`): `48px`, `12px` radius, surface fill, line border; focus swaps to accent border + `3px` focus ring. Placeholder faint. Checkbox rows `44px`.
- **Badges & status**: `999px` pills, sentence case. Neutral fill and border with a semantic dot + text; success green, idle/degraded amber, error/offline red. No filled amber blocks competing with the primary action.
- **Auth card**: `460px` max, `18px` radius, generous padding, full-width primary button, inline semantic alerts, accessible password toggles.
- **Quick tiles / stats**: `72px` min-height workflow tiles, `16px` radius, icon, action title and one plain-language description. The attention card is the single hero with a `1.125rem` title and a `4px` danger rail; metric cards use a large tabular value, short context and explicit destination.
- **Toasts**: one system. Material card with semantic leading edge, `role="alert"` for errors, `role="status"` otherwise, safe-area offset.
- **Live regions**: polling preserves focus, shows "Updated HH:MM:SS", marks `aria-busy`, backs off on failure; failed tasks show the reason inline.
- **Approval gates**: explicit gate card with a copyable token; irreversible actions use a named dialog with a focus trap and safe-area padding.

## 6. Layout & Responsive

- Desktop content capped at `1160px`, centered with responsive `14–24px` gutters; the page canvas stays white.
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

- All visual values are CSS custom properties in `:root`; the white palette is the default regardless of OS preference, and dark values apply only via `:root[data-theme="dark"]`.
- The final `Lime & Ink` cascade block is the consolidation layer. It deliberately overrides older component rules so one contract wins. Scoped selectors (`.bottom-nav > a > span`) are mandatory for shared chrome; descendant selectors must never reach into the full-screen More page.
- The toggle in `app/static/js/app.js` stores `agentmesh-theme` in `localStorage` and sets `data-theme` on `<html>`; the default stays white until the user explicitly selects dark mode.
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

The dark theme is optional. Its role tokens retain the earlier ink palette so the same page structure remains readable when a user chooses dark mode:

| Role | Token | Dark value |
|---|---|---|
| Canvas | `--bg` | `#0b0b0a` |
| Card surface | `--surface` | `#171715` |
| Elevated surface | `--surface-2` | `#22221e` |
| Border | `--line` | `#33332d` |
| Primary / hover | `--accent` / `--accent-strong` | `#5fc2b5` / `#4bb0a3` |
| Text primary / secondary | `--text` / `--muted` | `#eeeae1` / `#b8b3a7` |
| Success / warning / danger | `--success` / `--warning` / `--danger` | `#4fb57a` / `#e2b45c` / `#e8797f` |

Soft variants stay as low-chroma tints of those hues so status color accents content without flooding it. The attention card uses the neutral card surface with danger reserved for the rail, icon, eyebrow, count, tag and action. Status labels are neutral pills with semantic text and dots, never filled warning blocks. White mode stays the default across device preferences.

Type uses a single `--font-sans` stack beginning with Inter and falling back to the Apple system stack; no webfont is fetched. `--fs-*` tokens define the mobile-first scale (28/21/17/15/13/13px) with desktop overrides (32/24/18/16/14/14px). `.metric-value` keeps its own large tabular scale.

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
- **Project-scoped OAuth setup** — every project card prints its own Google callback URL with a copy button. The value comes from that project's saved config or the default `/{project_id}/auth/google/callback` path; no client secret is ever shown. The Connections form reminds the owner that credentials are per project and that a rotated client secret must be saved again.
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
