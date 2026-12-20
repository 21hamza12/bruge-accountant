# 19 – Phase I: the dark « Iris » look and the name LYAM

Phase I gives the whole app a new look, modelled on the MotionSites design « Iris » that the owner
chose on 18 Dec 2026, and shows the product under the name **LYAM**. Slice **I0** (this document)
is a restyle only: no route, permission, behaviour or data changes. The owner dashboard comes in a
later slice.

## 1. Tokens (`app/web/static/app.css`, first `:root` block)

`color-scheme: dark`. Every colour is a solid hex, so its contrast is computed by the tests
(`tests/test_design_system.py`, `tests/test_accessibility.py`).

| Token | Value | Use |
|---|---|---|
| `--bg` | `#0e0e0e` | the page, the rail, the top bar, the bottom bar; also `theme-color` and the manifest |
| `--surface` | `#161616` | cards |
| `--raised` | `#1c1c1f` | buttons, table heads |
| `--field` | `#111113` | inside form controls |
| `--subtle` / `--hover` | `#1a1a1d` / `#232327` | row hover, open rows, group bars |
| `--border` / `--border-soft` | `#2c2c30` / `#232326` | hairlines (white at about 12% and 8%) |
| `--border-input` | `#74747f` | edge of a form control: 3:1 on every dark surface |
| `--text` … `--text-4` | `#ededf0`, `#c2c2cb`, `#9d9da9` | 4.5:1 or more on every dark surface |
| `--accent` | `#8f9bff` | accent as text, focus ring, chart |
| `--accent-1` → `--accent-2` | `#2c66f5` → `#5a4cf5` | `--gradient`: primary button, active nav tick, brand mark, key-card and chat-composer hairlines, the orb |
| `--amber`, `--green`, `--red` and `-soft` | `#f0b357`/`#2b2112`, `#5fd394`/`#11291c`, `#ff8f8f`/`#321717` | status pills and messages: 4.5:1 on their tint and on every surface |

The gradient's blue is `#2c66f5`, a hair darker than the Iris `#2F6BFF`: white on `#2F6BFF` is
4.499:1, just under AA; on `#2c66f5` it is 4.85:1.

Typography: **Inter Tight** (approved by the owner on 19 Dec 2026), self-hosted, latin subset,
400/500/600, is first in the single `--font` token, with Geist as fallback; `--mono` stays Geist
Mono. Printed documents keep naming Geist, so paper looks as before. Sources, hashes and licence:
`app/web/VENDORED.md`. Headings use `--tracking-tight` (-0.02em); money stays tabular.

## 2. The shell (`app/web/templates/base.html`)

- **Rail** (desktop, I2, after the owner's reference of 20 Dec 2026): icons only, 3.75rem wide,
  44px links in three groups (daily work, reports, settings, in the old order), the agency's mark
  at the top and « Compte » at the foot. While the pointer is on it or the keyboard focus is in it
  (`:hover` / `:focus-within`, CSS only) it widens to 15rem **over** the page and shows the
  labels and the agency's name; still under `prefers-reduced-motion`. Each label stays in the DOM,
  clipped (never `display: none`), so it stays the link's name; the label also carries a `title`.
  Badges sit on the icon's corner when collapsed. The active link keeps `aria-current="page"`,
  the accent tint and the gradient tick on the start side (mirrored in Arabic).
- **Top bar**: breadcrumbs `LYAM › agency › page title` (a `nav` named « Fil d'Ariane », the
  separators are drawn chevrons that mirror under `dir="rtl"`), then the page's `h1`; at the end
  the smaller « Envoyer un rapport » pill and the person (initial, name, role, the sign-out POST
  with its CSRF token), moved there from the rail's foot. On phones the person is hidden, as
  before (the « Compte » tab leads to the sign-out).
- **Glow**: a soft blue and violet light from the top centre of the content column, two or three
  radial gradients (tokens `--glow-1`, `--glow-2`), stronger on the home pages, none on paper.
- **Bottom bar** (phones): unchanged tabs, dark, with a gradient bar over the current tab.
- **Home pages** (I2): a centred hero (`_home_hero.html`) like the « Iris » assistant screen: the
  orb as a glowing swirl, « Bonjour, name » (« Bonjour » without a name), the heading « Que
  voulez-vous faire ? » in capitals, a line for the role. For who may chat, a **composer**: a
  plain form posting `text` and the CSRF token to the existing `POST /chat`, which answers and
  redirects to `/chat` (a pasted Amadeus screen opens the hand-off as in the chat); under it two
  or three example questions, each a one-click form, taken from the chat's tool registry
  (`composer_hints`), and the gradient send button. No dead controls. Then three **quick action**
  cards (icon square, bold title, hairline, caption and chevron): manager « Bilan des ventes »,
  accountant « À valider », staff « Saisir une vente »; then « Écarts » and « Journées » for
  all. Then **« Discussions récentes »**: the person's own questions of today (the chat page
  shows today only), at most four, one query scoped to the agency and the user, linking to
  `/chat`; absent when there are none. The page's `h1` is visually hidden on these two pages. All
  that the home showed before follows below, under a quiet label.
- **Signed-out card** (login, errors, offline, forced password change): the LYAM mark and name, a
  gradient hairline, and a glass **orb** drawn with CSS gradients only (`aria-hidden`, no image,
  no video). It turns slowly and stands still under `prefers-reduced-motion: reduce`.
- Tables: hairline rows, a raised head, row hover, money right-aligned and tabular.

The CSP is unchanged (`style-src 'self'`, no inline style, no remote URL, no new script).

## 3. The print rule

Paper stays white with dark text. Two rules in the « Printable documents » section put back the
light tokens (the values from before phase I):

- `.doc-body` — the invoice, credit note, reminder, client statement and unpaid list pages, on
  screen (and `html:has(> .doc-body)` makes the page's canvas light too);
- `@media print { :root { … } }` — anything printed, shell pages included.

A test reads both blocks and checks white backgrounds, the old text and border values, 4.5:1 for
text and pills, and that every token the document rules use is taken back.

## 4. The name

`PRODUCT_NAME` in `app/branding.py` (default `"LYAM"`) is the one place. Templates read it as the
global `product_name` (page title by default, top-bar breadcrumbs, signed-out card and its mark);
the FastAPI title and the CLI description read the constant. Two static files cannot, and follow by
hand, which a test checks: `manifest.webmanifest` (`name`, `short_name`) and the service worker's
cache name (`lyam-static-v1`). Not renamed: database roles (`bruge_app`), environment variables,
module and repo names, the pilot agency's own name, slug and seed data, the « BRUGE » direct-sale
rule and its labels, and the default SQLite file name.

## 5. Next slices

- I1: the owner dashboard (in its own worktree: new files, one nav entry, a block at the end of
  `app.css`).
- I2: the slim rail, the top bar's person and the home hero (above).
- Open: whether printed documents should move to Inter Tight.
