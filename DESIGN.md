# Design System: AgentMesh — "Iris & Graphite"

`DESIGN.md` is the single source of truth for the AgentMesh control plane UI. The live app (`app/static/css/app.css`), the Jinja templates and the linked Stitch Canvas project all follow this system.

**Direction:** an Apple-style management surface — the calm precision of iOS Settings applied to operator tooling. Translucent chrome, grouped rows, weight-driven type, and motion that behaves physically. It is a **tool**, not a marketing page: information first, decoration last. Light by default, dark from the OS or the in-app toggle.

The management information order stays attention-first: **what needs action → health/status with freshness → live work with failure reasons → next-step guidance → shortcuts → reference data**. Every problem card offers its next action where it is seen; no operator transcribes an ID or token between pages.

## 1. Visual Theme & Atmosphere

A **layered, translucent workspace**: a cool graphite canvas, white grouped surfaces, one saturated iris accent, and type that carries hierarchy through weight and tracking rather than decoration. Depth comes from material layers — translucency, hairline highlights and soft contact shadows — never from gradients or glows. The mood is **precise, calm, tactile, dependable**.

Apple's eight principles govern decisions: purpose, agency, responsibility, familiarity, flexibility, simplicity (not minimalism), craft, delight. Delight is the by-product of the other seven, never confetti added on top.

Dark mode keeps the same structure: near-black graphite planes, lighter raised surfaces, a lighter iris for AA contrast. Only token values change.

## 2. Color Palette & Roles

Ramps were generated in OKLCH (constant hue per ramp, finer steps at the light end) and converted to hex. Contrast was measured on the rendered pairs, not guessed.

### Light theme (default)

| Role | Token | Value | Measured contrast |
|---|---|---|---|
| Canvas | `--bg` | `#f2f5f9` | text on canvas **15.50:1** |
| Surface | `--surface` | `#ffffff` | text on surface **16.95:1** |
| Surface 2 | `--surface-2` | `#f0f4f9` | muted on surface 2 **5.20:1** |
| Surface 3 | `--surface-3` | `#e3e8f0` | — |
| Line | `--line` | `#cfd7e0` | structural hairline |
| Whisper line | `--line-soft` | `rgba(22,29,39,0.08)` | internal divider |
| Text | `--text` | `#161d27` | — |
| Quiet | `--muted` | `#5c6776` | on surface **5.74:1** |
| Faint | `--faint` | `#6d7784` | on surface **4.54:1** |
| Accent (iris) | `--accent` | `#5153dd` | white on accent **5.78:1** |
| Accent hover | `--accent-strong` | `#4141ba` | — |
| Accent ink | `--accent-ink` | `#ffffff` | — |
| Accent soft | `--accent-soft` | `#edf1ff` | — |
| Accent border | `--accent-border` | `#c6cfff` | — |
| Success | `--success` | `#1a7928` | on soft **5.01:1** |
| Warning | `--warning` | `#9f6000` | on soft **4.62:1** |
| Danger | `--danger` | `#c9292f` | on soft **4.87:1** |

Soft fills/borders: success `#eaf8e9` / `#c1e4c1`, warning `#fff3e1` / `#fad8af`, danger `#ffeeec` / `#ffcbc5`. Focus ring: `rgba(81,83,221,0.22)`.

### Dark theme

Canvas `#0b0f14`, surface `#151a20`, surface 2 `#1e232b`, surface 3 `#293038`, line `#373f49`, whisper line `rgba(255,255,255,0.09)`. Text `#edf0f6` (on surface **15.32:1**), quiet `#a3adba` (**7.70:1**), faint `#8692a1` (**5.53:1**). Accent `#8b9aff` (on surface **6.80:1**), hover `#a2b2ff`, ink `#0b0d12` (on accent **7.56:1**), soft `#1f2343`, border `#434a81`. Success `#74c878`, warning `#efb05c`, danger `#f46f68`, each on matching soft fills at **7.73:1 / 8.24:1 / 5.60:1**.

**Rules:** iris marks the single primary action, active navigation, focus and links. Status colors carry meaning only (green healthy, amber idle, red error) and always pair with a label or icon. One accent hue only; anything within 15° reads as the same color. Never use a token outside its role. Text on alpha surfaces must be measured on the rendered result.

## 3. Typography

- **UI Sans**: `-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", system-ui, sans-serif`. Base `15px/1.5`, antialiased, `font-optical-sizing: auto`.
  - `h1`: `clamp(1.7rem, 5vw, 2.3rem)`, `700`, `-0.025em` tracking, `1.1` leading.
  - `h2`: `1.05rem`, `700`, `-0.01em`; `h3`: `0.92rem`, `700`, `0`.
  - Body `0.88rem`, measured to `≤64ch`; hints/captions `0.78rem`.
  - Field labels `0.7rem`, `700`, `0.04em`, quiet — **sentence case**, not all-caps.
  - Tracking is size-specific: large text tightens, small text opens slightly. Never one fixed value.
  - Leading is inverse to size: tight on headings, comfortable in body.
  - Text inputs are at least `16px` on coarse pointers (no iOS zoom). Numerals are `tabular-nums`.
- **Telemetry Mono**: `ui-monospace, SFMono-Regular, Menlo, Consolas, monospace` for endpoints, keys, hashes and tool names (`0.74rem`).

## 4. Motion & Materials (Apple foundations)

- **Response on press**: `:active` feedback on pointer-down, not click — `transform: scale(0.97)`, ≤100 ms. Continuous 1:1 tracking during drags.
- **Interruptibility**: every gesture-driven animation starts from the current on-screen value, inherits velocity, and can be reversed mid-flight. Never lock input during a transition.
- **Springs for touch**: critically damped by default (`response ≈ 0.35s`, no overshoot). Under-damped only when the gesture carried momentum. CSS uses `cubic-bezier(0.32, 0.72, 0, 1)` for sheets and `cubic-bezier(0.2, 0.8, 0.2, 1)` for UI; JS sheets use velocity handoff and momentum projection.
- **Spatial consistency**: a sheet enters from the bottom and dismisses to the bottom; menus scale from their trigger with `transform-origin` at the source.
- **Velocity handoff**: release velocity continues into the spring (`project(v) = (v/1000)·0.998/(1−0.998)`) so there is no seam between drag and settle.
- **Rubber-banding** at scroll/drag boundaries; progressively resist rather than hard-stop.
- **Materials**: top bar, tab bar and sheets are translucent (`backdrop-filter: blur(20px) saturate(180%)`) with a bright top hairline; content scrolls beneath. Never stack one light translucent surface on another. Bigger surfaces get stronger blur + deeper shadow. Over material, use heavier, higher-contrast text with slight letter-spacing.
- **Scroll edge effects**, not hard dividers: fades where floating chrome overlaps content.
- **Reduced motion / transparency / contrast**: `@media (prefers-reduced-motion: reduce)` swaps slides for short cross-fades and drops overshoot; `prefers-reduced-transparency: reduce` frost surfaces solid; `prefers-contrast: more` adds defined contrasting borders.

## 5. Components (visual contract)

- **Buttons** (`.btn`, `.btn-sm`, `.icon-btn`): `44px` minimum, `48px` primary/fields, `12px` radius, `9px 14px` padding. Primary = iris fill + white ink; secondary = surface + line; ghost = transparent. Danger = red outline/soft fill. Press scale `0.97`.
- **Cards** (`.card`): grouped-list surface, `18px` radius, hairline border, contact shadow `0 1px 2px rgba(22,29,39,0.06), 0 12px 32px -20px rgba(22,29,39,0.35)`. Head `14px 18px`; body `16px 18px`; rows separated by inset whisper dividers.
- **Top bar**: sticky `64px` glass material, scroll-edge shadow, brand mark in an iris-tinted squircle. Project switcher is a pill with one chevron opening a viewport-anchored menu; each option is a real POST form (works with or without JS).
- **Navigation**: desktop links plus More; phone tab bar is a **floating segmented glass bar** (Overview, Projects, Integrations, Files, More) with an accent-tinted active segment. More opens a material sheet with grabber, sticky close, swipe-to-dismiss and safe-area padding; the tab bar stays reachable.
- **Inputs** (`.input`, `.select`, `textarea.input`): `48px`, `12px` radius, surface fill, line border; focus swaps to iris border + `3px` focus ring. Placeholder faint. Checkbox rows `44px` with `18px` iris box.
- **Badges & status**: `999px` pills, sentence case; active = accent soft, error = danger soft, idle = warning soft. `9px` dots with an accent ring, no glow.
- **Auth card**: `460px` max, `22px` radius, generous padding, full-width primary button, inline semantic alerts, accessible password toggles.
- **Quick tiles / stats**: `76px` min-height, `16px` radius, icon + two-line label; hover tints border and lifts `1px`. Stats use quiet labels + large tabular numerals.
- **Toasts**: one system. Material card with semantic leading edge, `role="alert"` for errors, `role="status"` otherwise, `pointer-events:none`, safe-area offset; flashes are promoted into it.
- **Live regions**: polling preserves focus, shows "Updated HH:MM:SS", marks `aria-busy`, backs off on failure; failed tasks show the reason inline.
- **Approval gates**: explicit gate card with a copyable token; never transcribe tokens from raw JSON. Irreversible actions use a named dialog with a focus trap and safe-area padding.

## 6. Layout & Responsive

- Desktop content capped at `1040px`, centered, `30px 24px 40px`; canvas extends to `1280px`.
- Two-column stat/quick grids at every phone width (including 360px), four on desktop; form grids two-up at `≥760px`. Tables become labelled cards below `700px`.
- Spacing: `4px/8px` baseline; `12–20px` between cards, `16–20px` card padding, `20px` page-head margin, `12px` form gap.
- Structural breakpoints: `760px` (nav), `700px` (tables) only. Every interactive control ≥`44px`; safe-area insets on every fixed or modal surface.
- Long tool names wrap. **No horizontal page scroll at any width**; the project menu is viewport-anchored.

## 7. Content & Anti-clutter

- No fake telemetry, decoration labels or all-caps eyebrows. One visually dominant action per view; advanced commands in overflow.
- Progressive disclosure without hiding the page's primary job. Meaningful empty states tell the user what to do next; the Overview checklist turns setup into five checkable steps.
- Canonical surfaces: one place to create access keys, one to manage tool permissions, one to configure provider credentials.
- Plain language: "Connected accounts", "Access keys", "Sandbox profile", "Project"; sentence case everywhere.
- One job per page: Overview = status + shortcuts; Accounts = sign-ins and tool access; Integrations = settings; Keys = keys; Agent connections = links; Developer = addresses and tools; Security = revoke and review.

## 8. Implementation Notes

- All visual values are CSS custom properties in `:root`; dark values apply via `:root[data-theme="dark"]` and `@media (prefers-color-scheme: dark)` when no explicit choice is stored.
- The toggle in `app/static/js/app.js` stores `agentmesh-theme` in `localStorage` and sets `data-theme` on `<html>`; clearing it returns to OS preference.
- Never introduce raw hex/rgba literals in templates or component CSS — add a role token instead. Palette was generated in OKLCH and emitted as hex for browser compatibility; keep the established hex notation.
- Keep `DESIGN.md` in sync with the app and upload updates to the linked Stitch design system.

## 9. Mobile-first information architecture

The phone is the primary canvas, not a shrunken desktop. The mobile shell uses six persistent destinations, ordered by operator frequency: **Overview → Agents → Tasks → Connect → Files → More**.

- **Overview** — project health, attention, live work and next actions.
- **Agents** — sandbox profiles and the agent setup guide.
- **Tasks** — orchestration, batches and failure reasons.
- **Connect** — integrations, connected accounts and MCP links.
- **Files** — workspace files and packages.
- **More** — a **full-screen navigation page**, not a floating sheet. It hides the tab bar while open, has its own title and close control, and groups every remaining destination into three labelled sections: **Workspace**, **Agent & API**, **Settings**. Each row has an icon, a plain-language description and a chevron; only one column is ever scanned.

The attention-first order is unchanged, but the dashboard now opens with a single context header: eyebrow **Project dashboard**, the project name as `h1`, one short description, and a **Live · Workspace health** line. The project name is the title — no repeated "Overview" breadcrumb. The primary CTA is the next best action ("Set up an agent" for a new project, "Open agents" once one exists); the secondary CTA is always visible underneath on phones.

Problems use one compact **attention card**: `Action required`, issue count, a specific title, the impact in one sentence, a semantic tag, and a single next-action button. Additional issues appear as small chips, never as a second nested list.

Summary tiles are **metric cards**, not number containers: each is a link with an icon, label, large tabular value, one line of real context and an explicit destination. All four share one height and the same internal rhythm.

Spacing follows an 8px rhythm with 14–16px card padding, 44–48px touch targets, 14px page gutters and `108px + safe-area` bottom padding so the floating tab bar never covers content. Headers collapse to a 56px glass bar on phones (brand wordmark hidden, project chip retained). Secondary text uses measured AA contrast. The same components and IA are available on desktop; only the density changes. Anchor offsets include `env(safe-area-inset-top)` so deep links never land under the notched header.

## 10. Dark palette contract

The dark theme is the primary developer-dashboard identity. Its role tokens are aligned to the product palette so every surface is predictable:

| Role | Token | Dark value |
|---|---|---|
| Canvas | `--bg` | `#0b0f16` |
| Card surface | `--surface` | `#141a23` |
| Elevated surface | `--surface-2` | `#1c2430` |
| Border | `--line` | `#303a48` |
| Primary / hover | `--accent` / `--accent-strong` | `#8998ff` / `#7184f5` |
| Text primary / secondary | `--text` / `--muted` | `#f1f3fa` / `#a0aaba` |
| Success / warning / danger | `--success` / `--warning` / `--danger` | `#43b581` / `#e6b45d` / `#ef7373` |

Soft variants stay as low-chroma tints of those hues so status colour accents content without flooding it. In dark mode the attention card uses the neutral `--surface`, with danger reserved for the icon, eyebrow, count, tag and action. Light mode keeps the Iris & Graphite palette and its independently measured contrast pairs.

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

- **Page head contract** — every secondary page now uses an eyebrow, one `h1`, one factual subtitle and an action row containing only actions. Live status chips live in a `.status-summary` under the subtitle rather than mixed into buttons.
- **Navigation completeness** — Projects is a first-class destination in the More directory, so every page is reachable on a phone. Section counts in the More directory are derived from the link lists and cannot drift.
- **Dense records as cards** — wide task, file, endpoint and plan tables become `.item-card` rows on small screens. Each card keeps a strong title, a compact metadata line and full-width error text; long IDs and URLs are copyable and wrap instead of forcing horizontal scrolling.
- **Progressive disclosure** — advanced configuration stays collapsed, search/filter toolbars stay above the records, and empty states carry an icon plus a CTA to a real existing route.
- **Narrow-screen guards** — action rows wrap, growable list content can shrink below 480px, and code values wrap anywhere. The six-tab bar, `108px + safe-area` content padding and aligned dark tokens remain unchanged.

Where the prototype had no real backing data (counts, keys, sessions), the app continues to render only values supplied by its routers.
