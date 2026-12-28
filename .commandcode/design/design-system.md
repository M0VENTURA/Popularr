# Popularr Design System

Register: **Product** — dense, dark music-library operations UI. Components are Bootstrap 5.3 dark surfaces restyled through `test_site/static/css/popularr.css`.

## Color system

All roles are live CSS custom properties in `:root` (`test_site/static/css/popularr.css`). Dark strategy: layered neutral surfaces with one Spotify-derived green accent and semantic status colors.

| Token | Hex | OKLCH | Role |
|---|---|---|---|
| `--primary-bg` | `#121212` | `oklch(18.2% 0.000 90)` | Page canvas |
| `--secondary-bg` | `#1e1e1e` | `oklch(23.5% 0.000 90)` | Cards, panels |
| `--tertiary-bg` | `#282828` | `oklch(27.7% 0.000 90)` | Raised rows, selection bar |
| `--border-color` | `#282828` | `oklch(27.7% 0.000 90)` | Dividers, card borders |
| `--accent-color` | `#1db954` | `oklch(68.9% 0.187 149)` | Primary actions, focus, selected |
| `--accent-hover` | `#1ed760` | `oklch(77.0% 0.212 149)` | Accent hover |
| `--text-primary` | `#ffffff` | `oklch(100.0% 0.000 90)` | Primary text |
| `--text-secondary` | `#d0d0d0` | `oklch(85.8% 0.000 90)` | Secondary text |
| `--text-tertiary` | `#a0a0a0` | `oklch(70.6% 0.000 90)` | Muted text |
| `--brand-lastfm` | `#d51007` | `oklch(55.2% 0.221 29)` | Brand identity |
| `--brand-listenbrainz` | `#0066ff` | `oklch(56.3% 0.241 261)` | Brand identity |
| `--brand-discogs` | `#6c757d` | `oklch(55.8% 0.016 245)` | Brand identity |
| `--brand-essentia` | `#6f42c1` | `oklch(50.2% 0.188 295)` | Brand identity |
| `--brand-navidrome` | `#17a589` | `oklch(64.6% 0.118 174)` | Brand identity |
| `--brand-musicbrainz` | `#eb743b` | `oklch(68.9% 0.163 44)` | Brand identity |
| `--brand-wikipedia` | `#7887a0` | `oklch(62.0% 0.042 261)` | Brand identity |
| `--brand-mood` | `#f59c00` | `oklch(76.5% 0.166 69)` | Brand identity |
| `--status-failed` | `#f87171` | `oklch(71.1% 0.166 22)` | Failure |
| `--status-downloading` | `#60a5fa` | `oklch(71.4% 0.143 255)` | In-progress transfer |
| `--status-queued` | `#facc15` | `oklch(86.1% 0.173 92)` | Queued work |
| `--status-complete` | `#4ade80` | `oklch(80.0% 0.182 152)` | Completed |
| `--status-pending` | `#94a3b8` | `oklch(71.1% 0.035 257)` | Pending |
| `--status-info` | `#3498db` | `oklch(65.3% 0.135 243)` | Informational |
| `--status-warning` | `#ff6b00` | `oklch(70.2% 0.200 45)` | Warning |
| `--status-danger` | `#e74c3c` | `oklch(63.1% 0.194 29)` | Destructive action |
| `--accent-info` | `#22d3ee` | `oklch(79.7% 0.134 212)` | Interactive cyan |

## Typography

Bootstrapped from Bootstrap 5.3.2 and the system UI stack. Typography tokens are **not yet tokenized**; headings, body, tables, and mono code use Bootstrap scale classes. Do not invent a new type scale for the playlist page.

## Spacing and layout tokens

Live custom properties consumed by the shell and playlist page:

- `--navbar-height` — measured header height
- `--player-bar-height`
- `--status-bar-height`
- `--bottom-nav-height`
- `--footer-stack-height`
- Playlist page (`.playlists-page`): `--playlist-list-pane-offset`, `--playlist-tracks-pane-offset`, `--playlist-list-min-height`, `--playlist-scroll-gutter`, `--playlist-select-hit`, `--playlist-select-size`, `--playlist-select-offset`, `--playlist-selection-pad-y`, `--playlist-selection-pad-x`, `--playlist-header-gap`, `--playlist-card-transition`, `--playlist-focus-width`, `--playlist-focus-offset`, `--playlist-mobile-target`

**Not yet tokenized:** general spacing scale (Bootstrap utilities `g-*`, `p-*`, `mb-*`), elevation/shadow levels, and general motion durations outside the playlist card transition.

## Component tokens

- `--radius-card`: cards, modals, panels, mobile rows
- `--radius-control`: inputs, small buttons, badges, panels
- `--radius-sm`: inline chips and tags
- `--radius-pill`: progress bars, pills, avatars
- Focus: `--playlist-focus-width` / `--playlist-focus-offset` with `--accent-color`
- Selected playlist: accent border + `color-mix(in srgb, var(--accent-color) 8%, var(--secondary-bg))`

## Button system

Bootstrap button classes mapped to project roles:

- Primary: `.btn-success` → `--accent-color` (e.g. Build Similar Playlist, Download ZIP)
- Secondary outline: `.btn-outline-secondary`
- Success outline: `.btn-outline-success`
- Warning outline: `.btn-outline-warning`
- Danger outline / danger: `.btn-outline-danger`, `.btn-danger` using `--status-danger`
- Information outline: `.btn-outline-primary` and `.btn-outline-info` with `--accent-info`

**Not yet tokenized:** button padding and shadow variables come from Bootstrap defaults.

## Motion

- Playlist selection/card hover transition: `var(--playlist-card-transition)` (`0.12s ease`)
- Honours `prefers-reduced-motion: reduce`
- Other page motion is **not yet tokenized** at the design-system level.

## Anti-references

- No glassmorphism, purple-blue gradients, neon glow, or floating stat cards.
- No replacing semantic statuses with brand colors.
- No hiding Export/Download or Manage behind hover-only controls; touch targets stay reachable on mobile.
