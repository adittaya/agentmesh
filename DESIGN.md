# Design System: AgentMesh

`DESIGN.md` is the single source of truth for the AgentMesh control plane UI. The live app (`app/static/css/app.css`), the Jinja templates, the static demo shell and the linked Stitch Canvas project all follow this system.

Inspiration: **Material 3** (Google) and **Fluent 2** (Microsoft) — familiar, calm, adaptive product surfaces. The interface is a **tool**, not a marketing page: information first, decoration last. It supports a light theme by default and a dark theme from the OS preference or the in-app toggle.

## 1. Visual Theme & Atmosphere

A **light-first, elevation-based workspace**: a soft neutral canvas, white content surfaces, one restrained blue accent, and clear typographic hierarchy. Depth comes from one hairline border plus a soft layered shadow — never from heavy shadows, glows or gradients. The mood is **precise, friendly, dependable**: the same feeling as a modern Google Workspace or Microsoft 365 app.

Dark mode keeps the same structure and hierarchy: near-black neutral surfaces, lighter raised planes, and a lighter blue for AA contrast. Both themes use identical tokens and components; only token values change.

Auth screens (`/signup`, `/login`) keep the material language but drop dashboard navigation for a centered card.

## 2. Color Palette & Roles

### Light theme (default)
- **Canvas (`--bg`) `#f4f6fa`**: page background, quiet neutral blue-gray.
- **Surface (`--surface`) `#ffffff`**: cards, panels, top bar, inputs.
- **Surface 2 (`--surface-2`) `#f2f5f9`**: hover, nested rows, raised controls.
- **Surface 3 (`--surface-3`) `#e8edf5`**: highest interactive plane.
- **Line (`--line`) `#d8e0ea`**: structural 1px borders.
- **Whisper line (`--line-soft`) `rgba(17,34,61,0.08)`**: internal dividers.
- **Text (`--text`) `#101828`**, **Quiet (`--muted`) `#4e5d72`**, **Faint (`--faint`) `#627186`**.
- **Accent (`--accent`) `#2563eb`**, hover `#1d4ed8`, text on accent `#ffffff`, soft fill `#eaf1ff`, accent border `#bfd3ff`.
- **Focus ring (`--focus-ring`) `rgba(37,99,235,0.18)`**.
- Semantic (used only for state): success `#137333`, warning `#91620a`, danger `#c5221f`, with matching soft fills and borders.

### Dark theme
- **Canvas `#0d1117`**, Surface `#171b23`, Surface 2 `#202632`, Surface 3 `#2b3341`, Line `#343d4b`.
- **Text `#f2f5fa`**, Quiet `#b3bdcc`, Faint `#8e9aad`.
- **Accent `#8ab4ff`** (hover `#a8c7ff`), ink `#0b1220`, soft `rgba(138,180,255,0.14)`.
- Semantic states are lightened for contrast: success `#7bd6a1`, warning `#f0c674`, danger `#ff9b95`.

**Rules:** accent blue marks the single primary action per view, active navigation, focus and links. Status colors carry meaning only (green = healthy, amber = idle, red = error). No gradients, no colored glows, no decorative hues.

## 3. Typography

- **UI Sans**: `ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif`. Base `15px/1.55`, antialiased.
  - `h1`: `clamp(1.65rem, 6vw, 2.35rem)`, `700`, `-0.04em` tracking, `1.1` line-height.
  - `h2`: `1rem`, `700`; `h3`: `0.9rem`, `700`.
  - Body copy `0.88rem`, max `64ch`; hints/captions `0.72–0.78rem`.
  - Field labels `0.7rem`, `700`, `0.09em` tracking, uppercase, Quiet.
  - No decorative eyebrow labels above headings.
  - Numerals in stat cards use `tabular-nums`.
- **Telemetry Mono**: `ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace` for endpoints, keys, hashes and tool names (`0.72–0.74rem`).

## 4. Components

- **Buttons** (`.btn`, `.btn-sm`, `.icon-btn`): shared `44px` control height, `9px 13px` padding, `10–11px` radius, hairline border. Primary = accent fill with white ink; secondary = surface fill; ghost = transparent. Pressed translates `1px` down. Danger uses a red outline and soft red fill.
- **Cards** (`.card`): white surface, `14px` radius, 1px Line border, shadow `0 1px 2px rgba(...), 0 8px 24px -14px rgba(...)`. Head `14px 16px` with whisper divider; body `14px 16px`; soft dividers between list rows.
- **Top bar**: sticky `64px`, translucent surface with `blur(18px)`, soft bottom border. Brand mark uses accent soft fill and accent border. Project chip is a pill with a chevron. Active desktop link is an accent-soft pill with accent text.
- **Navigation**: five primary links on desktop plus a **More** dropdown; mobile uses a five-slot bottom navigation bar (Home, Accounts, Colab, Projects, More). The active mobile tab is an accent-soft pill. More opens a two-column bottom sheet above the tab bar with every page reachable; it closes on outside tap or Escape. A theme toggle sits in the top bar on all viewports.
- **Inputs** (`.input`, `.select`): `44px` height, `11px` radius, Surface background, Line border; focus swaps to accent border plus a `3px` focus ring. Placeholder uses Faint. Selects use an achromatic chevron. Checkbox rows are `44px` full-width touch targets with a `18px` accent-colored box.
- **Badges & status**: `999px` pills, uppercase mono `0.62rem`; active = accent soft, error = danger soft, idle = warning soft. `9px` status dots (green active, amber idle, red error) with a soft accent ring, no glow.
- **Auth card**: `460px` max width, `18px` radius, generous padding, full-width primary button, inline alerts with semantic colors and accessible show/hide password toggles.
- **Quick tiles / stats**: `76px` min-height tiles, `16px` radius, icon + two-line label; hover lifts `1px` and tints the border accent. Stats use quiet uppercase labels and large tabular numerals.
- **Toasts**: Surface card with semantic left border and shadow; `role="alert"` for errors.

## 5. Layout & Responsive

- Desktop content capped at `1040px`, centered, `30px 24px 40px` padding; `1280px` outer canvas.
- Two-column stat/quick grids on mobile, four on desktop; form grids two-up only at `>=760px`.
- Spacing: `4px/8px` baseline; `12–20px` between cards, `16–20px` card padding, `20px` page-head margin, `12px` form gap. Whitespace is the default.
- Navigation switches at `760px`. Every nav item, button, input, select, details summary, project chip and checkbox row is at least `44px` tall; footer and inline help links at least `36px`. Safe-area insets are respected on mobile.
- Long tool names wrap. **No horizontal page scroll at any width.**
- Depth = border + surface + shadow, identical in both themes.

## 6. Content & Anti-clutter

- No useless metadata, fake telemetry, environment badges or decorative instruction labels.
- One accent used sparingly: a single primary action per view.
- Progressive disclosure: advanced settings, JSON config, long tool lists and access levels live in `<details>` panels.
- Meaningful empty states tell the user what to do next.
- Plain language: "Connected accounts" not "Provider connections"; "Access keys" not "capability tokens"; "Turn off" not "disable".
- One job per page: Overview = status + shortcuts; Accounts = sign-ins and tool access; Integrations = on/off and settings; Keys = keys; Agent connections = links; Developer = addresses and tools; Security = revoke and review.
- No placeholder sections that only say data will appear later.

## 7. Implementation Notes

- All visual values are CSS custom properties in `:root`; dark values are applied via `:root[data-theme="dark"]` or `@media (prefers-color-scheme: dark)` when no explicit choice is stored.
- The toggle in `app/static/js/app.js` stores `agentmesh-theme` in `localStorage` (`light` / `dark`) and sets `data-theme` on `<html>`; clearing the preference returns to the OS setting.
- Never introduce raw hex/rgba color literals in templates or component CSS — add a token instead.
- Keep `DESIGN.md` in sync with the app and upload updates to the linked Stitch design system.
