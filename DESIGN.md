# Design System: AgentMesh

`DESIGN.md` specification for the AgentMesh control plane. Extracted from `app/static/css/app.css` and the live rendered views captured into the linked Stitch Canvas project. This is the single source of truth for visual rhythm, typographic hierarchy, materiality, and spatial layout.

## 1. Visual Theme & Atmosphere

A dark, instrument-panel aesthetic for an AI-agent operations console: calm deep-navy surfaces lit by a cool blue accent, with monospace telemetry for endpoints, keys, and status. The mental model is a **mission-control dashboard** — dense but breathable, with layered surface planes and a translucent sticky top bar rather than a generic light SaaS template. Backgrounds use layered radial blue glows over a near-black navy vertical gradient; cards sit on that field with a soft, far-cast shadow. Standalone auth screens (`/signup`, `/login`) keep the same material language but strip navigation down to a centered 460px card.

## 2. Color Palette & Roles

### Primary Foundation
- **Void Navy (`#060b14`)**: Base page background; the darkest plane beneath all content.
- **Midnight Slate (`#0b1220`)**: Primary card and panel surface (`--surface`).
- **Raised Slate (`#111827`)**: Secondary surface (`--surface-2`) for hover states, buttons, and nested rows.
- **Edge Slate (`#182235`)**: Tertiary surface (`--surface-3`) for the highest interactive elevation.
- **Structural Line (`#22304a`)**: 1px borders that separate structural surfaces.
- **Whisper Line (`rgba(147,197,253,0.12)`)**: Soft internal dividers (`--line-soft`).

### Accent & Interactive
- **Signal Blue (`#3b82f6`)**: Primary interactive accent, active nav, focus rings, and status glows.
- **Bright Blue (`#60a5fa`)**: Accent hover / strong state; links on auth screens.
- **Accent Ink (`#eff6ff`)**: Near-white text on solid blue fills.
- **Deep Field (`#0b0b0d`)**: Near-black input, code-block, and copy-field wells.

### Typography & Text Hierarchy
- **Paper White (`#f8fafc`)**: Primary headings and body text.
- **Quiet Slate (`#a8b3cf`)**: Secondary labels and supporting copy (`--muted`).
- **Faint Slate (`#7b8aa8`)**: Captions, metadata, placeholders, and uppercase hints (`--faint`).

### Functional States
- **Alert Rose (`#fb7185`)**: Destructive actions, revoked/expired badges, error states.
- **Caution Amber (`#fbbf24`)**: Warning badges, sleeping/idle status dots.
- **Link Blue (`#60a5fa`)**: Inline navigation and secondary emphasis links.

## 3. Typography Rules

- **UI Sans (system stack)**: `ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif`. Base `15px/1.55`, `-webkit-font-smoothing: antialiased`.
  - Display `h1`: `clamp(1.65rem, 6vw, 2.35rem)`, `700`, `-0.045em` tracking, `1.08` line-height.
  - Section `h2`: `1rem`, `700`, `-0.015em` tracking.
  - Subheading `h3`: `0.9rem`, `700`.
  - Eyebrow: `0.62rem`, `700`, `0.2em` tracking, uppercase, Signal Blue, monospace.
  - Body copy: `0.88rem` `sub` with max `64ch` measure; hint/caption `0.72–0.78rem`.
  - Field labels: `0.7rem`, `700`, `0.09em` tracking, uppercase, Quiet Slate.
- **Telemetry Mono (system stack)**: `ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace`. Used for endpoints, API keys, hashes, badges, and the brand kicker (`0.58rem`, `0.18em` tracking). Code blocks `0.74rem/1.6`; copy rows `0.74rem`.

## 4. Component Stylings

- **Buttons (`.btn`)**: `44px` min height, `9px 13px` padding, `11px` radius, `1px` Structural Line border, Raised Slate fill. Primary variant = solid Signal Blue fill with Accent Ink text; danger variant = translucent Alert Rose; ghost = transparent. Small variant `36px`, `9px` radius. Pressed state translates `1px` down.
- **Cards (`.card`)**: Midnight Slate surface, `18px` radius, 1px Structural Line border, far-cast shadow `0 28px 80px -42px rgba(2,6,23,0.98)`. Head row `14px 16px` padding with soft bottom divider; body `14px 16px`; list rows separated by whisper dividers.
- **Top Bar & Navigation**: Sticky, `70px` nav height, `rgba(9,9,11,0.88)` fill with `18px` backdrop blur and soft bottom border. Active nav item = translucent Signal Blue fill with blue text; inactive = Quiet Slate, hover raises to Raised Slate.
- **Inputs (`.input`, `.select`)**: `46px` min height, `10px 12px` padding, `11px` radius, Deep Field background, 1px Structural Line border; focus swaps to Signal Blue border plus `3px` soft blue ring. Placeholder `#52525b`.
- **Badges & Status**: Pill badges (`999px`, `0.62rem`, uppercase mono) for active/expired/never states; `9px` status dots with blue glow (active), amber (sleeping), rose (error).
- **Auth Card (`.auth-card`)**: `460px` max-width centered card with `26px 24px` head and `22px 24px` body, centered `44px` icon tile, `1.45rem` title, full-width submit button, inline flash alerts, and show/hide password toggles. No dashboard navigation.
- **Quick Tiles (`.quick`)**: `76px` min height, `16px` radius, icon + two-line label, hover lifts `1px` with blue border tint.

## 5. Layout Principles

- **Canvas**: `1280px` desktop viewport standard; primary content `.page` capped at `1040px`, centered, `20px 16px 30px` padding.
- **Grid**: 2-column stat and quick-action grids on desktop (`repeat(2, minmax(0,1fr))`, `10px` gap), collapsing to a single stack on narrow screens.
- **Spacing**: `4px` / `8px` baseline; `10–14px` inter-card gaps, `14–16px` card padding, `18px` page-head margin, `12px` form gap.
- **Responsive**: Dedicated desktop nav replaces the mobile menu at wider breakpoints; auth views stay a single centered column. Touch targets never below `36px` (small buttons) / `44px` (standard).
- **Depth**: Two elevation levels — flat surface and raised hover — with a single soft shadow token; no heavy drop shadows or floating pills without structural purpose.

## 6. Design System Notes for Stitch Generation

- **Atmosphere keywords**: dark mission-control console, deep navy layered surfaces, cool blue signal glow, monospace telemetry, instrument-panel density, translucent sticky chrome.
- **Canonical color names**: Void Navy `#060b14`, Midnight Slate `#0b1220`, Raised Slate `#111827`, Structural Line `#22304a`, Signal Blue `#3b82f6`, Paper White `#f8fafc`, Quiet Slate `#a8b3cf`, Alert Rose `#fb7185`, Caution Amber `#fbbf24`.
- **Component prompts**: (1) A `1040px` dashboard with a sticky blurred top bar, 2×2 stat tiles, and bordered cards using Signal Blue accents. (2) A centered `460px` auth card on the navy gradient field with an icon tile, monospace eyebrow, full-width blue submit, and inline alerts. (3) A provider-connections list with pill badges, monospace endpoint rows, and compact action buttons on Midnight Slate panels.
