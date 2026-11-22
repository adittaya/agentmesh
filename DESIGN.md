# Design System: AgentMesh — "Warm Tidal Ink"

`DESIGN.md` is the single source of truth for the AgentMesh control plane UI. The live app (`app/static/css/app.css`), the Jinja templates and the linked design artifacts follow this system.

**Direction:** a dark-first operator surface that feels like a precision instrument, not a marketing page or a 2018 admin template. Warm near-black ink and paper neutrals, layered surfaces, one muted sea-glass accent, large display metrics, soft radii, tight type, quiet status chips, and an 8px rhythm. Light mode is a warm paper counterpart, not a separate brand. The scale and polish borrow from Nixtio's clean dashboard work; no sample data, photos or copy were copied.

The management information order stays attention-first: **what needs action → health/status with freshness → live work with failure reasons → next-step guidance → shortcuts → reference data**. Every problem card offers its next action where it is seen; no operator transcribes an ID or token between pages.

## 1. Visual Theme & Atmosphere

A **layered ink workspace**: a warm near-black canvas, raised charcoal planes, hairline borders, and a single desaturated sea-glass teal accent. Depth comes from surface layering, soft contact shadows and a very subtle top ambient wash — never from stacked glows, gradients or colorful icon tiles. The mood is **calm, engineered, dependable**.

Apple's foundations still govern decisions: purpose, agency, responsibility, familiarity, flexibility, simplicity (not minimalism), craft, delight. Delight is a by-product of the other seven, never confetti added on top.

Dark mode is the primary identity. Light mode keeps the same geometry, type and component contract; only token values change.

## 2. Color Palette & Roles

Ramps were generated in OKLCH and converted to hex. Contrast below was measured on rendered pairs, not guessed.

### Light theme (default)

| Role | Token | Value | Measured contrast |
|---|---|---|---|
| Canvas | `--bg` | `#f5f3ec` | text on canvas **15.72:1** |
| Surface | `--surface` | `#ffffff` | text on surface **17.45:1** |
| Surface 2 | `--surface-2` | `#eeece4` | muted on surface 2 **5.32:1** |
| Surface 3 | `--surface-3` | `#e2dfd4` | — |
| Line | `--line` | `#d8d5c9` | structural hairline |
| Whisper line | `--line-soft` | `rgba(26,26,22,0.08)` | internal divider |
| Text | `--text` | `#1a1a16` | — |
| Quiet | `--muted` | `#5f6157` | on surface **6.30:1** |
| Faint | `--faint` | `#6b6e62` | on surface **5.21:1** |
| Accent (sea-glass) | `--accent` | `#0e7068` | white on accent **5.94:1** |
| Accent hover | `--accent-strong` | `#0a5d56` | — |
| Accent ink | `--accent-ink` | `#ffffff` | — |
| Accent soft | `--accent-soft` | `#e4f2ee` | — |
| Accent border | `--accent-border` | `#a9d4cb` | — |
| Success | `--success` | `#177a4b` | on soft **4.75:1** |
| Warning | `--warning` | `#9a5b00` | on soft **4.98:1** |
| Danger | `--danger` | `#c43d4c` | on soft **4.61:1** |

Focus ring: `rgba(14,112,104,0.20)`. Soft success/warning/danger fills are `#e6f5ec`, `#fff4df` and `#fff0f1`.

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
| Accent | `--accent` | `#5fc2b5` | on surface **8.44:1** |
| Accent hover | `--accent-strong` | `#4bb0a3` | — |
| Accent ink | `--accent-ink` | `#06221f` | on accent **7.86:1** |
| Accent soft | `--accent-soft` | `rgba(95,194,181,0.10)` | — |
| Accent border | `--accent-border` | `rgba(95,194,181,0.28)` | — |
| Success | `--success` | `#4fb57a` | on surface **7.03:1** |
| Warning | `--warning` | `#e2b45c` | on surface **9.33:1** |
| Danger | `--danger` | `#e8797f` | on surface **6.39:1** |

**Rules:** sea-glass marks the single primary action, active navigation, focus and links. Status colors carry meaning only (green healthy, amber idle/degraded, red error/offline) and always pair with a label and a dot. Status chips use a neutral surface with semantic text, never a loud filled badge. One accent hue only; anything within 15° reads as the same color. Never use a token outside its role. Text on alpha surfaces must be measured on the rendered result.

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

- **Buttons** (`.btn`, `.btn-sm`, `.icon-btn`): `44px` minimum, `48px` primary/fields, `12px` radius. Primary = sea-glass fill + dark ink; secondary/ghost = surface fill + visible hairline + primary text; danger = red text/dot on neutral surface. Press scale `0.97`.
- **Cards** (`.card`, `.metric-card`, `.item-card`): grouped-list surfaces, `18px` radius, visible hairline border, one soft contact shadow. Head `16px 18px`; body `18px`; rows separated by inset whisper dividers.
- **Top bar**: sticky `56px` glass bar on phones, `64px` on desktop. Brand mark is a filled accent squircle; project switcher is a full-width neutral pill on phones; theme and account controls are equal square icon buttons.
- **Navigation**: desktop links plus More; phone tab bar is a floating six-segment glass bar — **Overview, Agents, Tasks, Connect, Files, More** — with one accent-tinted active segment. Tab labels are scoped to the bar so they can never leak into the More page. More opens a full-screen page grouped into Workspace, Agent & API and Settings.
- **Inputs** (`.input`, `.select`, `textarea.input`): `48px`, `12px` radius, surface fill, line border; focus swaps to accent border + `3px` focus ring. Placeholder faint. Checkbox rows `44px`.
- **Badges & status**: `999px` pills, sentence case. Neutral fill and border with a semantic dot + text; success green, idle/degraded amber, error/offline red. No filled amber blocks competing with the primary action.
- **Auth card**: `460px` max, `18px` radius, generous padding, full-width primary button, inline semantic alerts, accessible password toggles.
- **Quick tiles / stats**: `76px` min-height tiles, `18px` radius, icon + two-line label. The attention card is the single hero with a `1.125rem` title and a `4px` danger rail; the four metric cards are equal `142px` links with `40px` icon tiles and a `2.25rem` tabular value, one line of context, explicit destination.
- **Toasts**: one system. Material card with semantic leading edge, `role="alert"` for errors, `role="status"` otherwise, safe-area offset.
- **Live regions**: polling preserves focus, shows "Updated HH:MM:SS", marks `aria-busy`, backs off on failure; failed tasks show the reason inline.
- **Approval gates**: explicit gate card with a copyable token; irreversible actions use a named dialog with a focus trap and safe-area padding.

## 6. Layout & Responsive

- Desktop content capped at `1040px`, centered, `30px 24px 40px`; canvas extends to `1280px`.
- Two-column metric/quick grids at every phone width (including 320px), four on desktop; form grids two-up at `≥760px`. Tables become labelled cards below `700px`.
- Spacing: `4px/8px` baseline; `12–24px` between cards, `16–18px` card padding, `20px` page-head margin, `12px` form gap.
- Structural breakpoints: `760px` (nav), `700px` (tables), `359px` (extra-narrow guards) only. Every interactive control ≥`44px`; safe-area insets on every fixed or modal surface.
- Long tool names wrap. **No horizontal page scroll at any width**; the project menu is viewport-anchored. Content has `108px + safe-area` bottom padding so the floating tab bar never permanently covers data.

## 7. Content & Anti-clutter

- No fake telemetry, decoration labels or all-caps eyebrows. One visually dominant action per view; advanced commands in overflow.
- Progressive disclosure without hiding the page's primary job. Meaningful empty states tell the user what to do next; the Overview checklist turns setup into checkable steps with quiet status text, not loud badges.
- Canonical surfaces: one place to create access keys, one to manage tool permissions, one to configure provider credentials.
- Plain language: "Connected accounts", "Access keys", "Sandbox profile", "Project"; sentence case everywhere.
- One job per page: Overview = status + shortcuts; Agents = profiles and setup; Tasks = orchestration and failure reasons; Connect = integrations and links; Files = workspace files; More = the full directory.

## 8. Implementation Notes

- All visual values are CSS custom properties in `:root`; dark values apply via `:root[data-theme="dark"]` and `@media (prefers-color-scheme: dark)` when no explicit choice is stored.
- The final `Warm Tidal Ink` cascade block is the consolidation layer. It deliberately overrides older component rules so one contract wins. Scoped selectors (`.bottom-nav > a > span`) are mandatory for shared chrome; descendant selectors must never reach into the full-screen More page.
- The toggle in `app/static/js/app.js` stores `agentmesh-theme` in `localStorage` and sets `data-theme` on `<html>`; clearing it returns to OS preference.
- Never introduce raw hex/rgba literals in templates or component CSS — add a role token instead. Keep `DESIGN.md` in sync with the app.

## 9. Mobile-first information architecture

The phone is the primary canvas, not a shrunken desktop. The mobile shell uses six persistent destinations, ordered by operator frequency: **Overview → Agents → Tasks → Connect → Files → More**.

- **Overview** — project health, attention, live work and next actions.
- **Agents** — sandbox profiles and the agent setup guide.
- **Tasks** — orchestration, batches and failure reasons.
- **Connect** — integrations, connected accounts and MCP links.
- **Files** — workspace files and packages.
- **More** — a **full-screen navigation page**, not a floating sheet. It hides the tab bar while open, has its own title and close control, and groups every remaining destination into three labelled sections: **Workspace**, **Agent & API**, **Settings**. Each row has an icon, a plain-language description and a chevron; only one column is ever scanned. Exactly one tab is active: primary pages light their own tab, every other page lights More.

The attention-first order is unchanged, but the dashboard opens with a single context header: eyebrow **Project dashboard**, the project name as `h1`, one short description, and a **Live · Workspace health** line with semantic coloring. The primary CTA is the next best action; the secondary CTA is always visible underneath on phones.

Problems use one compact **attention card**: `Action required`, issue count, a specific title, the impact in one sentence, a semantic tag, and a single next-action button. Additional issues appear as small chips, never as a second nested list.

Summary tiles are **metric cards**, not number containers: each is a link with an icon, label, large tabular value, one line of real context and an explicit destination. All four share one height and the same internal rhythm.

Spacing follows an 8px rhythm with 16–18px card padding, 44–48px touch targets, 14px page gutters and `108px + safe-area` bottom padding so the floating tab bar never covers content. Headers collapse to a 56px glass bar on phones. Secondary text uses measured AA contrast. The same components and IA are available on desktop; only the density changes. Anchor offsets include `env(safe-area-inset-top)` so deep links never land under the notched header.

## 10. Dark palette contract

The dark theme is the primary developer-dashboard identity. Its role tokens are aligned to the Warm Tidal Ink palette so every surface is predictable:

| Role | Token | Dark value |
|---|---|---|
| Canvas | `--bg` | `#0b0b0a` |
| Card surface | `--surface` | `#171715` |
| Elevated surface | `--surface-2` | `#22221e` |
| Border | `--line` | `#33332d` |
| Primary / hover | `--accent` / `--accent-strong` | `#5fc2b5` / `#4bb0a3` |
| Text primary / secondary | `--text` / `--muted` | `#eeeae1` / `#b8b3a7` |
| Success / warning / danger | `--success` / `--warning` / `--danger` | `#4fb57a` / `#e2b45c` / `#e8797f` |

Soft variants stay as low-chroma tints of those hues so status colour accents content without flooding it. The attention card uses the neutral card surface with danger reserved for the rail, icon, eyebrow, count, tag and action. Status labels are neutral pills with semantic text and dots, never filled warning blocks. Light mode keeps the warm paper palette and its independently measured contrast pairs.

Type uses a single `--font-sans` stack beginning with Inter and falling back to the Apple system stack; no webfont is fetched. `--fs-*` tokens define the mobile-first scale (28/21/17/15/13/13px) with desktop overrides (32/24/18/16/14/14px). `.metric-value` keeps its own large tabular scale.

## 11. Sandbox profile form

The add-profile form is a progressive-enhancement contract built on the existing server-rendered POST to `/dashboard/sandbox`. Its field names, CSRF token, redirect and flash feedback are unchanged; JavaScript only improves the experience:

- **Required** group: profile name, machine size and CodeSandbox API token. A 44px **Show / Hide** toggle reveals the token without persisting it anywhere; the server never re-renders the value.
- **Advanced settings** (`<details>`): existing sandbox ID, optional. Nothing is removed from the backend contract.
- **Validation**: required fields are checked on blur and on submit using the shared `.field-error` / `aria-invalid` pattern. The submit button is disabled until all required fields are filled, and shows a spinner plus `Creating profile…` while the request is in flight.
- **Feedback**: inline `role="status"` text for progress, with the existing flash-toast channel for server success/error results.
- Destructive operations keep the shared confirmation dialog, and tokens are encrypted at rest and never displayed after creation.

The same token toggle is available on the "Replace API key" field in profile settings.

## 12. Prototype alignment across secondary pages

The static HTML prototype was used as a layout reference only. Its real patterns were ported; its sample counts, generated keys and demo data were not. Every existing route, form action, field name, `data-*` hook and JS behavior is preserved.

- **Page head contract** — every secondary page uses an eyebrow, one `h1`, one factual subtitle and an action row containing only actions. Live status chips live in a `.status-summary` under the subtitle rather than mixed into buttons.
- **Navigation completeness** — Projects is a first-class destination in the More directory, so every page is reachable on a phone. Section counts in the More directory are derived from the link lists and cannot drift.
- **Dense records as cards** — wide task, file, endpoint and plan tables become `.item-card` rows on small screens. Each card keeps a strong title, a compact metadata line and full-width error text; long IDs and URLs are copyable and wrap instead of forcing horizontal scrolling.
- **Progressive disclosure** — advanced configuration stays collapsed, search/filter toolbars stay above the records, and empty states carry an icon plus a CTA to a real existing route.
- **Narrow-screen guards** — action rows wrap, growable list content can shrink below 480px, and code values wrap anywhere. The six-tab bar, `108px + safe-area` content padding and aligned dark tokens remain unchanged.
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
