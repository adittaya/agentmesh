# Design System: AgentMesh

`DESIGN.md` specification for the AgentMesh control plane. This is the single source of truth for visual rhythm, hierarchy, and layout. The live app CSS (`app/static/css/app.css`) and the linked Stitch Canvas project both follow this system.

Grounded in published expert guidance: "black and white first — design in grayscale, add color last and only with purpose" and "double your whitespace" (Erik Kennedy, Learn UI Design); "use one color with different levels of opacity", "slight color differentiation to distinguish a card from the background", "avoid highly saturated colors" and "thin gray dividers are swallowed up on very dark backgrounds" (Nielsen Norman Group); "surface variants instead of a single flat background" and "desaturated colors for accessibility" (LogRocket / Material Design dark theme).

## 1. Visual Theme & Atmosphere

A strict **monochrome** operations console: pure black canvas, layered near-black surfaces, and off-white text. No hue accents, no colored glows, no gradients. Depth comes from surface lightness (the darkest plane at the bottom, lighter planes closer to the user), thin white-opacity dividers, and a single restrained shadow. The result is calm, fast to scan, and free of visual noise. The mood is **quiet precision** — a tool, not a marketing page.

Standalone auth screens (`/signup`, `/login`) keep the same material language but strip navigation down to a centered card.

## 2. Color Palette & Roles

Entirely grayscale. Any value below is achromatic (R = G = B).

### Surface Layers (depth by lightness)
- **Canvas Black (`#000000`)**: page background; darkest plane, flat fill, no gradient.
- **Surface (`#0a0a0a`)**: primary card and panel plane (`--surface`).
- **Raised (`#141414`)**: secondary plane (`--surface-2`) for hover and nested rows.
- **Edge (`#1f1f1f`)**: highest interactive plane (`--surface-3`).
- **Input Well (`#0a0a0a`)**: inputs, code blocks, and copy fields.
- **Structural Line (`#2a2a2a`)**: 1px borders separating structural surfaces.
- **Whisper Line (`rgba(255,255,255,0.10)`)**: soft internal dividers (`--line-soft`). Deliberately visible on black.

### Text (one color at different levels)
- **Paper (`#fafafa`)**: primary text (`--text`) and all headings.
- **Quiet (`#a3a3a3`)**: secondary labels and supporting copy (`--muted`).
- **Faint (`#737373`)**: captions, metadata, placeholders, hints (`--faint`). Never go dimmer than this.
- **Ink (`#000000`)**: text on solid white fills (`--accent-ink`).

### Interactive & State
- **Signal White (`#ffffff`)**: the only accent (`--accent` / `--accent-strong`). Solid white fill with Ink text for primary buttons, active navigation, focus rings, and status dots.
- **Soft White (`#b8b8b8`)**: warning / idle state (`--warning`).
- **White outline**: destructive and error states (`--danger` is achromatic white) — distinguish by icon and copy, not hue.

**Retired colors**: navy/blue (`#060b14`, `#3b82f6`, `#60a5fa`), rose (`#fb7185`), amber (`#fbbf24`), teal/green status hues, and all radial gradient glows. None appear in the app or screens.

## 3. Typography Rules

- **UI Sans (system stack)**: `ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif`. Base `15px/1.55`, `-webkit-font-smoothing: antialiased`.
  - Display `h1`: `clamp(1.65rem, 6vw, 2.35rem)`, `700`, `-0.045em` tracking, `1.08` line-height.
  - Section `h2`: `1rem`, `700`, `-0.015em` tracking.
  - Subheading `h3`: `0.9rem`, `700`.
  - Body copy: `0.88rem` with `max 64ch` measure. Hint/caption `0.72–0.78rem`.
  - Field labels: `0.7rem`, `700`, `0.09em` tracking, uppercase, Quiet.
  - **No decorative eyebrow/kicker labels above headings.** The heading alone carries the label.
- **Telemetry Mono (system stack)**: `ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace`. Used for endpoints, keys, hashes, and tool names. Code blocks `0.74rem/1.6`; copy rows `0.74rem`.

## 4. Component Stylings

- **Buttons (`.btn`, `.btn-sm`, `.icon-btn`)**: one shared `44px` control height (`--control-h`), `9px 13px` padding, `10–11px` radius, `1px` Structural Line border, Raised fill. Primary = solid Signal White fill with Ink text; ghost = transparent. There is no smaller button variant — size changes only by label length and padding. Pressed state translates `1px` down. No shadows beyond the single card shadow.
- **Cards (`.card`)**: Surface fill, `12px` radius, 1px Structural Line border, restrained shadow `0 20px 60px -40px rgba(0,0,0,0.9)`. Head row `14px 16px` with whisper bottom divider; body `14px 16px`; list rows separated by whisper dividers.
- **Top Bar**: Sticky, `64px` height, near-black translucent fill with blur and a soft bottom border. Active nav item = translucent white fill with Paper text; inactive = Quiet, hover raises to Raised. **Five primary links** (Overview, Accounts, Integrations, Colab, Files) plus a **More** dropdown holding the advanced pages. No environment badge or tagline.
- **More Menu / Sheet**: Dropdown on desktop (`250px`, grouped into "Workspace" and "Advanced"), bottom sheet on mobile (`2` columns, above the tab bar). Both list all 11 pages so nothing is unreachable; they close on outside tap or Escape.
- **Inputs (`.input`, `.select`)**: the same shared `44px` control height, `9px 12px` padding, `11px` radius, Input Well background, 1px Structural Line border; focus swaps to a white border plus a soft white ring. Placeholder `#737373`. Selects use a custom achromatic chevron so their hit area and height match buttons exactly. Checkbox rows (`label.check-row`) are also `44px` tall with an `18px` box, so every option is a full-size touch target.
- **Badges & Status**: Pill badges (`999px`, `0.62rem`, uppercase mono) in grayscale only. `9px` status dots — white glow for active, soft white for idle. **No decorative "copy now" or redundant status badges** where the adjacent control already says it.
- **Auth Card (`.auth-card`)**: `460px` max-width centered card with generous padding, `1.45rem` title, full-width primary button, inline flash alerts, and show/hide password toggles. No dashboard navigation.
- **Quick Tiles (`.quick`)**: `76px` min height, `14px` radius, icon + two-line label, hover lifts `1px` with a white border tint.

## 5. Layout Principles

- **Canvas**: `1280px` desktop standard; primary content capped at `1040px`, centered, `20px 16px 30px` padding.
- **Grid**: 2-column stat and quick-action grids on desktop, single stack on narrow screens.
- **Spacing — generous by default**: `4px/8px` baseline; prefer `12–20px` between cards, `16–20px` card padding, `20px` page-head margin, `12px` form gap. Whitespace is the default; elements take space from it.
- **Responsive**: Desktop nav (5 links + More) replaces the mobile bottom tab bar (4 tabs + More sheet) at `760px`; auth views stay a single centered column. Grids stack to one column on narrow screens. All nav items, buttons, inputs, selects, details summaries and checkbox rows share a `44px` touch target; footer and inline help links keep a `36px` minimum. Long tool names wrap instead of widening the page. No horizontal page scroll at any width.
- **Depth**: Surface lightness only — Canvas → Surface → Raised → Edge. No colored shadows, no glows, no gradients.

## 6. Anti-clutter rules (UI/UX)

- **No useless metadata or decorative labels**: remove environment badges, redundant eyebrows above headings, "N-day retention" footers, and instruction badges that duplicate the adjacent button.
- **No fake telemetry**: no "LIVE SCAN", "NODE ID", "PROTOCOL vX", or invented counters. Show only data the app actually has.
- **One accent, used sparingly**: white fill for the single primary action per view; everything else is grayscale.
- **Progressive disclosure**: keep long docs/tools in collapsible sections rather than stacking them all at once.
- **Meaningful empties**: empty states say what to do next, not "nothing here".
- **Plain language**: say "Connected accounts" not "Provider connections", "Access keys" not "capability tokens", "In use / Saved" not "active / standby", "Turn off" not "disable", "Expires after" not "token lifetime". One short sentence explains each page; no architecture essays.
- **One job per page**: Overview = status and shortcuts; Accounts = sign-ins and per-tool access; Integrations = on/off and advanced settings; Keys = keys; Agent connections = links; Developer = addresses and tool list; Security = revoke and review. Cross-link instead of duplicating panels.
- **No placeholder sections**: never render a card whose only content is "data will appear here later".

## 7. Design System Notes for Stitch Generation

- **Atmosphere keywords**: strict monochrome, pure black canvas, layered near-black surfaces, off-white text, generous whitespace, quiet precision, instrument-panel density, no gradients, no color accents.
- **Canonical color names**: Canvas Black `#000000`, Surface `#0a0a0a`, Raised `#141414`, Edge `#1f1f1f`, Structural Line `#2a2a2a`, Paper `#fafafa`, Quiet `#a3a3a3`, Faint `#737373`, Signal White `#ffffff`.
- **Prompt guardrails**: never introduce blue, navy, rose, amber, teal, green, gradients, glows, "NODE/DETECTED/LIVE SCAN" telemetry, or decorative metadata labels. Use white only for the primary action. Keep navigation to five primary links plus a More menu, and use plain everyday labels (no "capability", "mint", "bearer", "backend authorization model").
