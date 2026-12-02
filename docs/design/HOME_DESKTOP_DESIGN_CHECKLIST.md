# HART OS - Home / Desktop Design Checklist

> ## WORK QUEUE = THESE THREE DOCS TOGETHER
> Drive all desktop / OS work from three companion docs, read together:
> - **DESIGN (intent):** `HOME_DESKTOP_DESIGN_CHECKLIST.md` (THIS DOC) - groups
>   a-k, ~55 rules, verbatim steward quotes + message numbers.
> - **MASTER SPEC (workstreams):** `../../HART_OS_FULL_DESKTOP_SPEC.md` - the
>   W1-W11 workstreams + the binding rules.
> - **GAPS / TODO (reality + the queue):** `HARTOS_FUNCTIONAL_GAPS.md` - the
>   EXISTS / PARTIAL / STUB / MISSING audit AND the unified "TO BE DONE" work
>   queue (every unimplemented item, single backlog).
>
> When you CLOSE an item: update the gap-doc row + the W-stream status + this
> checklist's audit. The single unified queue lives in the GAPS doc.

> **Steward's consolidated desktop / home design instructions (recovered from the
> full session history).** Source of truth. Update HERE; never let it scatter again.
>
> Distilled from the steward's own typed words across the week (full extracted
> transcript: 1797 messages, 2026-05-24 to 2026-06-29). Message numbers in
> `[#NNNN]` reference that transcript. Verbatim quotes are kept in the steward's
> exact spelling (typos included) so nothing is paraphrased away.
>
> Companion docs: `../../HART_OS_FULL_DESKTOP_SPEC.md` (the master spec + W1-W11
> tracker), `memory/hartos_liquid_ui_is_agentic_llm_is_heart_2026-06-27.md`,
> `memory/hartos_desktop_polish_program_remaining_2026-06-27.md`,
> `memory/feedback_intuitive_by_default.md`.
>
> Status legend used by the W1 audit at the bottom:
> APPLIED / PARTIAL / MISSING / CONTRADICTED.
>
> Functional reality / explicit gap list: `HARTOS_FUNCTIONAL_GAPS.md`

---

## (a) LAYOUT / CANVAS - the desktop is NOT a webpage (REPEATED, EMPHATIC)

This is the steward's most-repeated structural rule. Capture every nuance.

- **a1. NO vertical PAGE scroll of the desktop.** A desktop that scrolls
  vertically looks bad / browser-y.
  - *"we spoe this looks like a webpage when we have vertocal scrolling and I gave
    tons of instructions along with it earlier don;t tell me they are lost"* `[#1797]`
  - *"but shd we scroll vertically in a desktop that will look bad"* (paraphrased
    in memory from the 06-28 thread; the verbatim concern recurs at `[#1797]`).
  - *"after we implemented the teams kinda window the bottom is clipped after we
    fixed height based scroll"* `[#658]` `[#694]` - height/scroll fixes kept
    clipping content; the fix is a fixed canvas, not a taller scroll page.
  - *"Also with our new teams kinda window frame I see a page level scroller
    instroduced"* `[#658]` - a page-level scroller is a regression to be removed.
- **a2. Fixed-height canvas that fits ONE screen.** Fixed top (omnibox + orb), a
  hero, 2-3 rows, fixed taskbar. Deep content opens in a PANEL/app that scrolls
  INTERNALLY (never the desktop). Real app windows float over the fixed canvas.
  - Netflix rows scroll HORIZONTALLY (sideways = native / console-like), the
    canvas itself never page-scrolls.
- **a3. Responsive to every device dimension** (multi-screen desktop, single big
  monitor with DPI scaling, touch surfaces) while staying a fixed canvas.
  - *"responsive for all device dimensions"* `[#1463 etc, the standing ultracode condition]`
  - *"all the layouts fully responsive for HARTOS installatio in a multi screen
    desktp, for a single screen big monitor with dpi scaling customisable , font
    size customisable"* `[#1751]`
- **a4. Touch surfaces may have multiple desktops/workspaces;** the pager must not
  look naive (see f-cluster on the "1 2 3 4" pager).
  - *"it's fine for touch surcaes where we can have multiple desktops"* `[#1403]`

---

## (b) LOOK / BRAND - cinematic, spectrum, image-rich, no em dashes

- **b1. Full brand SPECTRUM, never monochrome.** A monochrome/green-only design
  was explicitly REJECTED. Palette: teal `#00E6C3`, cyan `#29C5FF`, blue
  `#3B82F6`, violet `#9B5CFF`, magenta `#FF2E9A`, amber `#FFC83D`. Use tastefully,
  not "palette slapped".
  - *"WHY MONOCHROMATIC?"* `[#1720]`
  - *"NOT PALLETE IT SHD BE LIKE A REAL DESKTOP WHICH OUR ORIGINA VERSIO N HAD"* `[#1721]`
- **b1.1 Teal/violet brand ANCHORS over spectrum cards (reconciliation, 2026-06-30). APPLIED.**
  Real-HW regression: the home rendered a single-hue BLUE wash (orb, cards, earnings, CTA, logo all
  blue) - neither the mockup brand NOR the spectrum. Roots: the orb hardcoded `#6C63FF` indigo;
  `hartBrandArt.gradient` crushed every hue toward navy INK `[9,13,22]`; the amount/CTA leaned
  cyan/blue; the wordmark was plain. FIX: orb -> teal `#00E6C3` (render-confirmed); INK neutralised
  to `[14,14,17]` + less crush (0.72->0.60, 0.52->0.34) so each hue reads distinct; earnings -> solid
  teal + glow; CTA -> bright-teal; `"HART"`(teal)+`"OS"`(violet `#9B5CFF`) wordmark split. Does NOT
  regress b1: brand ANCHORS are teal/violet (logo, eyebrow, earnings, CTA, orb); CARDS keep the full
  SPECTRUM (now visible per card, no navy crush) - exactly how the steward mockup is built.
  - *steward 2026-06-30: "HARTOS color in this html is not used?" + "this is how it looks now" (blue-wash screenshots)*
- **b1.2 Teal LEADS, violet ACCENTS with intent - the duotone-weighting rule (2026-07-01). APPLIED in the mockup.**
  The steward re-audited `hartos_home_mockup.html`: the teal->violet brand gradient was used in exactly ONE
  place (the `.brand` wordmark); everything that draws the eye was teal-only, so it "still looks majority teal".
  The fix is NOT "spread violet everywhere" (that clutters); violet must carry a CONSISTENT MEANING.
  - **Weighting: teal ~70% (lead), violet ~30% (accent).** *steward: "need the best of all worlds without
    losing functionality" + "without looking cluttered"* `[2026-07-01]`.
  - **STAYS TEAL (steward-confirmed CORRECT, do NOT recolor to violet):** the earnings headline number
    (`.h1 b` = white->teal, NOT violet), the PRIMARY CTA (`#5cffd9`->teal), the eyebrow, progress bars,
    badges, the orb CORE. These are the "you / local / your earnings / primary action" surfaces + every
    FUNCTIONAL signifier (recoloring them loses readability/function). *steward marked both the teal headline
    and the teal primary CTA "this is correct" against the OS render `hartos_home_software.png`.*
  - **CARRIES VIOLET (the "hive / collective / cosmic aura" meaning):** the wordmark `OS` half, the orb's
    OUTER AURA/halo + the `.ring.b` outer ring, the SECONDARY CTA's identity (subtle violet bg/border, which
    also sharpens primary-vs-secondary hierarchy), and the "from the hive" / Top-10 collective sections
    (subtitle + the big `.num` numerals violet-stroked).
  - Net: teal stays dominant, violet pulls real visual weight on ~4 meaningful surfaces, nothing functional
    changes color. Mirror this exact weighting into the OS shell (held #159, after the design pass clears
    `hartBrandArt`/`hartHome.css`/`voiceOrbViz`). Render-verified in the mockup at `?v=3`.
- **b1.3 "vibrant = all places that don't look colourful enough" (steward, real-HW 2026-07-09).**
  On the flashed OS the shell read blue/monochrome. Roots + fixes:
  - The palette HUES were already correct in the runtime (teal `#00E6C3` orb default, spectrum vars, neutral
    INK `[14,14,17]`); the flatness came from `hartBrandArt.gradient` still blending every card **0.60 toward
    near-black** (dark stop) + 0.34 (light stop) - so each card read as a dark-navy version of its hue. FIX:
    lift the hue out of the crush -> **0.46 / 0.20** so cards read as their actual colour (`hartBrandArt.js`).
    The `.hh-card-scrim` keeps title text legible. *Camera photos also shift teal->blue; tune from a real
    screenshot, not a phone photo.*
  - *"WHY MONOCHROMATIC?"* `[real-HW 2026-07-09]` - do NOT re-crush card hues toward INK past ~0.5.
- **b1.4 Window controls (close/min/max) must be SOLID, never transparent glyphs (steward 2026-07-09).**
  The Explorer / app-listing window close `✕` had no rest background and inherited the low-contrast teal accent
  -> read as a transparent, clumsy floating glyph. RULE: `.panel-titlebar .ctrl span` gets a solid rest
  background (`rgba(255,255,255,.06)`) + a crisp NEUTRAL glyph (`--hart-text`, not `--hart-accent`); close hover
  = red bg + white `✕` (`liquid_ui_service.py`). Applies to every OS window's title-bar controls.
- **b2. Netflix-Home aesthetic, image-RICH ("lots of images").** Image cards,
  text-over-art with gradient scrims, varied formats (landscape / portrait /
  square / wide / live), content sourced/inferred from news + web, dynamic-website
  feel.
  - *"UI shd be like Netflix Home and user experiece while being 100x optimal and
    crazy to see"* `[#1267]` `[#1361 (5361)]`
  - *"show images searching sourcing inferencing from news web with text overlaid...
    Different formats like dynamic websites"* `[#1765 summary]`
- **b3. Best of all worlds.** Take each OS's STRENGTH without its baggage, plus an
  AI-native soul none of them have.
  - *"best of all worlds Netflix, Android HyperOS, Macos, Windows , Linux"* `[#1738]`
  - Netflix (cinematic rows/Continue/text-over-art), Android HyperOS (buttery
    fluidity, widgets, control center, app drawer), macOS (elegance, dock,
    Spotlight=omnibox, vibrancy glass), Windows (taskbar+hover previews, Start,
    snap, tray, explorer), Linux (open + fully customizable + YOUR machine), made
    INTUITIVE.
- **b4. Behance-grade, futuristic, elegant - not "outdated" web styling.**
  - *"the styling looks outdated and not elegant like a behance designer woould
    have designed a futuristic desktop with awesome user experience and UI"* `[#1708]`
  - *"wear clear designers hat like a behance UX designer and overhaul in ultracode
    style with max effort"* `[#1675]`
- **b5. Better than Windows / macOS** at microanimations, usability, buttery-smooth
  snappy feel - the areas where modern OSes do better today.
  - *"make HARTOS UI better than Microsoft desktop and mac OS"* `[#1285]`
  - *"app opening app to app trasitions everything shd be better than windows ,
    explorer, desktop shd be better than windows and mac"* `[#1434]`
  - *"it looks worser than Windows 12 obviously"* `[#238]` (the bar it must clear).
- **b6. NO EM DASHES (U+2014) in any user-visible product text.** Hard, repeated
  rule. Use periods / commas / colons / parentheses / " - " hyphen.
  - *"NO EM DASHES"* `[#1722]`
  - *"rremove em dashes in the visual text anywhere in OS"* `[#1671]`
- **b7. Use the REAL Hevolve brand mark** (the hourglass/heart logo from
  hevolve.ai), heart centered + occluding the plug, retaining the existing
  colors/animation. Brand identity preserved without clipping.
  - *"the heart within logo is not centereds"* `[#1741]`; *"entire plug shd be
    occluded"* `[#1742]`
  - *"DO WE USE ACTUAL hartos ICONS WHERE NEEDED FROM HEVOLVE.AI"* `[#1370]`
- **b8. Communicate VISUALLY + by VOICE, not text walls.** Minimal text. Lead with
  graphical imagery, data-viz, micro-animations, and SPEECH (TTS) when the moment
  needs it - all NATIVELY AGENTIC (the local LLM decides what to show / animate /
  say, composed via agent_ui_update; it is not hardcoded copy). The current
  paragraph-heavy hero (e.g. "Your hive earned ... 3 agents ran 41 tasks overnight,
  fully local, on your own machine. Pick up where you left off...") is a REGRESSION
  of this rule: render the earnings as a number that animates up + a small graphic,
  and let the orb SPEAK the rest, rather than printing a paragraph.
  - *"not lots of text but graphical images microanimations etc and speech when
    needed all natively agentic"* `[#1799, steward 2026-06-29]`
  - Reinforces (c) the orb speaks, (i) agentic Liquid-UI, (b2) image-rich.

---

## (c) THE ORB - varieties, switchable, breathing, voice-viz, NO mic inside

- **c1. NO outer solid ring/circle; transparency control; brand intact (no
  clipping/breaking).**
  - *"ORB WITHOUT A OUTER SOLID CIRCLE TRANSPARENCY CONTROL"* `[#1721]`
  - *"hart VOICE VIZ BRAND IDENTITY PRESERVED WWITHOUT CLIPPING BREAKING IT"* `[#1721]`
- **c2. BREATHING.** A living, breathing iridescent orb (the FEEL-alive pillar).
- **c3. Voice-viz look, and the orb VARIETIES are SWITCHABLE.** The voice
  visualizer regressed; restore the prior look and keep skins switchable
  (visualiser-first default + character toggle).
  - *"voice viz shd look like how it looked before this change 1c4546bd, why do we
    have different orb and are the orb switchable?"* `[#1791]` `[#1790]`
  - *"switchable with sensible defaults"* (orb skins) `[memory / #2802 summary]`
- **c4. Float / compact / minimise / disappear / reappear over windows; merge +
  demerge with background; attach to the HART chat + detach.**
  - *"THE ORB NATURALLY COMPACTING MINIMISING DISAPPEARING REAPPEARIUNG FLOATING
    OVER OTHER WINDOWS APPS, MERGING DEMERGING WITH BACGROUND WHEN NEEDED ATTACHING
    ITSELF TO CHAT OF harT DETACHING WHEN NEEDED"* `[#1723]`
  - Persistent, always-on-top, VUI-style; floats even when Nunba is not the
    foreground window; *"just float like what the VUI does on top of desktop"* `[#632]`
  - Auto-hide like a taskbar when the user is not interacting and the agent is not
    talking: *"this shd also autohide when user not interacting or agent not
    talking like taskbar autohide feature"* `[#640]`
- **c5. The orb must NEVER contain a mic.** A mic inside the orb makes no sense.
    - *"wrong orb shd never have a mic what's the point of mic within orb?"* `[#1672]`
    - *"the orb shd be left alone"* `[#1669]`
- **c6. Realtime voice recognition + realtime responses** wired through the orb /
  agent_engine + local LLM.
  - *"vOICE RECOGNITION REALTIME AND RESPONSES REALTIME"* `[#1723]`
- **c7. Placement.** Home mode: orb floats to the RIGHT of the hero copy. Compacts
  to a SMALL orb (orb-sm) docked in the top bar (always accessible). On the live
  desktop the orb (not a bare mic button) is the center presence.
  - *"it should have been the HART OS Orb"* (not a mic button) `[#1365]`
- **c8. Breathing is TOGGLEABLE (a transparency / quiet control), DEFAULT ON.** The
  user can quiet the orb's breathing to a calm, static presence and restore it; the
  default stays ON so the living look is unchanged. ONE persisted flag
  (`hart_orb_breathing`) gates BOTH the concentric brand rings (buildOrbAura) AND
  the voice-canvas breathe glow (voiceOrbViz) - voice ENERGY still reacts when OFF
  (that is not breathing). Exposed via the orb right-click (reuse the context
  affordance + toast; no second settings panel) until the full orb-varieties picker
  (#140 / c3) lands. A refinement of c1 ("transparency control") + c2 ("breathing").
  - *[steward 2026-06-30]* the orb breathing should be switchable on/off (default
    on); part of the same 2026-06-30 batch as the drag-affordance + pager fixes.

---

## (d) CARDS / ROWS - earnings hero, Continue row, Netflix listings EVERYWHERE

- **d1. Value-first EARNINGS HERO** (the flywheel/earnings story, personal), NOT a
  generic briefing. Lead with the outcome.
  - Mockup line the steward wrote: *"Your hive earned Rs 2,140 while you slept. 3
    agents ran 41 tasks overnight, fully local."* `[#1782 mockup]`
  - Earning is the true measure: *"the goal is to make the user rich (literally
    earn) with every capability the hartos already sports"* `[#1279 summary, #142]`
  - **d1.1 The money must be REAL, earned via the HIVE working together** - not a
    vanity/sample number. The figure is the user's actual share of value their node
    generated by connecting to the hive and doing work alongside other nodes (the
    distributed compute economy: contribute compute -> value created -> the 90/9/1
    flywheel pays the contributor). The hero wires to the REAL earnings ledger, not
    a mock; "Spark" alone is the internal unit - lead with the real money it
    represents. *"real money shd actually be earned via the hive nodes connecting
    togather woriking togather"* `[#1798, steward 2026-06-29]`. Implication: the
    earnings pipeline (nodes co-working -> value -> payout) must be REAL and surfaced
    here; a placeholder hero is a regression of this rule.
- **d2. A "Continue" row** = resumable agent tasks (Netflix "Continue Watching"),
  with progress bars.
- **d3. Image cards with text-over-art + gradient scrim**, varied formats, real
  photos (dynamic, cached) - "lots of images", not flat tiles.
- **d4. Netflix listings EVERYWHERE, every surface** - not just home. App Store,
  agents, recipes, communities, settings, file explorer, AND install / registry /
  uninstall all render as image-card category rows with hover-expand.
  - *"Alll aps shd also look like Netwflixx listingsl"* `[#1731]`
  - Install/registry/uninstall is a DESIGNED Netflix surface (real progress bars,
    minimised views that animate progress), not a plain list `[memory / #1721]`.
- **d5. Hover-expand on cards (Netflix), 60fps staggered reveals** (GPU-gated).
- **d6. Desktop APP ICONS are IMAGE-RICH representations (image cards), paired with
  the app NAME** - not flat minimalist glyphs. Colorful, like macOS/Windows.
  Minimalist glyph only where an image is not warranted.
  - *"How to custoimaise the app icons?"* / *"why are they not colorful?"* /
    *"like macos and windows"* `[#1470]` `[#1471]` `[#1472]`
- **d7. Dynamic image cache + semantic media index feeds the cards.** Idle-time
  captioning agent, vector/semantic search over image+video captions, stored
  compressed locally; no personal data leaves the perimeter without consent.
  - *"all images shd be dynamic cached , files indexed deterministic search with
    semantic search results when possible... an image captioning agent to search
    semabtically... No personal data shd leave the network perimenter without
    explicit consent"* `[#1733]`
- **d8. PER-SOURCE image sourcing, CONTINUOUS (not just first-boot).** Images refresh
  over time, not loaded once at first boot. Source the RIGHT image by card TYPE:
  - **App cards / icons** (Netflix-style app listing): the most appropriate app
    poster/image from the app's OFFICIAL website, OR from the marketplace / app-store
    listing image (per source) - real app artwork, not a generic tile.
  - **Agent cards:** synthetically generated images (image generators), with a
    dark-to-light TRANSPARENT gradient overlay + text on top (the text-over-art scrim).
  - **News / web content:** sourced/inferred from news + web (per b2/d3).
  - All cached locally via the W10 cache (d7); no personal data off-device w/o consent.
  - *"images are not just loaded on first boot, App icons made into netflix style
    listing shd get most appropriate app image poster from official website for each
    app or from marketplace listing etc for each source, Agents we could source from
    image generators and synthetically adding a dark to light transparent overlay with
    text on top"* `[#1801, steward 2026-06-29]`

---

## (e) TOP BAR / OMNIBOX / TASKBAR / START MENU

- **e1. TOP BAR layout** (steward liked the mockup's bar verbatim): brand
  "HART OS" (left) | nav tabs Home / Agents / Apps / Hive / Earn (with active
  state) | spacer | the omnibox PILL "Ask or search anything" | a SMALL orb
  (orb-sm) | the user AVATAR. RESTRUCTURE the existing `.top-bar`, do NOT add a
  second bar.
  - *"Ask or search anything at top is also kinda nice"* `[#1735]`
- **e2. TOP OMNIBOX is the PRIMARY surface** (Cmd/Super+K). One input, agent-ROUTED
  by the local LLM into three outcomes: (1) deterministic -> installed apps / files
  / registry (instant), (2) semantic -> images/videos by caption, (3) ask ->
  natural language -> the agent answers/composes. REUSE the existing hero command
  bar (hart-hero-bar / acSend); do NOT build a new search system. Lead with it,
  do not bury it.
  - *"w e already had ask hart and a central search text input"* `[#1736]`
  - *"there is a seach apps ask the agent where I could not talk type anything"*
    `[#1365]` (it must actually be typeable/talkable - was dead).
  - *"redudnant search ASk HART text input at the bottom right"* `[#1397]` (one
    omnibox, not a redundant second search).
- **e3. Deterministic search lists installed apps + registry items** (e.g. typing
  "terminal" must list the Terminal app).
  - *"when I type it does not list the terminal as a app in the start menu kinda
    search"* `[#1758]`
- **e4. Real TASKBAR** with running-app HOVER PREVIEWS, system tray, minimise-to-
  taskbar-icon with LIVE animated progress, configurable dock direction.
  - *"PREVIEW IN TASKBAR ON HOVER"*, *"MINIMISED VIEWS SHOWING PROIGRESS WITH
    ANIMATIONS"* `[#1721]`
  - *"change the taskbar direction and where to dock"* `[#1403]`
- **e5. Windows-style START MENU** that opens a pane: all apps, searchable,
  categories, pinned, power.
  - *"DO WE HAVE A PANE LIKE START MENU WHEN CLICKED OPENS?"* `[#1370]`
  - *"start menu like windows, settig page , and other context menu insertions"* `[#1752]`
- **e6. Settings page** = the hub for all customization (below). Plus Connect,
  install/uninstall.
- **e7. EVERY Nunba page available as a NAMED microfrontend** to open from the
  Start menu + search (Home, chat, Controls, CreateAgentForm, admin, blogs, the AI
  setup wizard...).
  - *"ALL THE PAGES IN NUNBA AVAILABLE AS MICROFRONTEND WITH A NAME TO OPEN THEM IN
    START MENU AND IN SEARCH"* `[#1723]`

---

## (f) INTERACTION - intuitive, draggable, taps register, correct click semantics

- **f1. Taps must REGISTER.** The dead-husk desktop (non-interactive, taps do
  nothing) is the recurring #1 bug. FEELS-alive: tap registers, snappy.
  - *"th desk top is not responsive to any clicks"* `[#1365]`; *"still no buttn
    works"* `[#1396]`; *"TAP STILL NOT REGISTERING"* `[#1721]`; *"mosuse is not
    movable in this , no way to enter the susyem"* `[#1771]`
- **f2. Correct click semantics per surface.** Touch surface: a single tap on an
  icon (with the hover finger/arrow) OPENS. Non-touch desktop: single click =
  SELECT, double click = OPEN.
  - *"whenever we show the hover finger arrow user expects a single tap to open
    particularly in touch surfaces and in desktop with not touchscreen interface it
    will be always double click on icons"* `[#1466]`
  - *"in desktop single click is selction and double click is opening"* `[#1467]`
- **f3. Right-click CONTEXT MENUS like Windows** (on desktop, icons, app store
  entries), canonical (retire any duplicate `#ctx-menu`).
  - *"context menu like windows?"* `[#1368]`
- **f3a. UNIFIED IN-PLACE NAVIGATION (hartNav): one surface, navigated; not many
  windows stacked.** HARTOS-native surfaces (explorer, Settings, utilities, panels)
  navigate in place with back / forward / up / breadcrumb over the ONE `openPanel`
  single-instance registry; reuse-by-default, explicit `openPanel(id,{newInstance:true})`
  for a deliberate 2nd instance; real EXTERNAL apps stay compositor windows (f5). The
  `#hart-nav` chrome is UNOBTRUSIVE: hidden until a panel opens, its own fixed layer,
  never alters the home/fixed-canvas layout (must not regress group (a)). APPLIED
  2026-07-01 via `static/hartNav.js` (generalises `hartFiles.js` history); absorbs the
  W8/#122 context-menu canonicalization (f3) as a tracked follow-up.
  - *"everything open newly shd NOT be a new window ... sensible way to navigate (go
    back etc) ... ONE unified framework ... simplify the clutter"* `[2026-07-01]`
- **f4. Everything draggable / movable / rearrangeable; snap to grid; sortable.**
  All shell UI elements (sensory icons, widgets) float and drag like Android
  widgets with transparent bg, in a grid style.
  - *"ALL PARTS MOVABLE DRAGGABLE, RIGHT CLICKABLE"* `[#1721]`
  - *"this entire list of things we see can be ade floatbale and floated around via
    drag drop jjust like android widgets with trasnparent bg? in a rid style?"* `[#1397]`
  - *"each icon in the screen rearrangeable sortable and draggable snapping to
    grid"* `[#1675]`
- **f5. Movable, dockable, multi-window with multi-app concurrency + snap-zones;
  multi-tap context switching that does NOT lose focus/state.**
  - *"NOT TIGHLY LOCKING OINTO ONE THING WE DO STILL NOT LOSING FOCUS WITH PROPER
    MULTI TAP CONTEXT SWITCHING"* `[#1721]`
  - *"Are we still having the movable dockable multiwoindow functionality , multi
    app concurrency"* `[#1751]`
- **f6. Full customizability** of every desktop + file explorer: add apps to
  desktop, pin to taskbar, change background (video / image / solid), theme
  selection (transparent/translucent menus + windows), resolution, extended
  displays, system font, taskbar direction/dock, install media players (VLC), etc.
  - *"how to add apps to esktop, pin to taskbar, change background , theme
    selections, resolution selection, Extended displays, VLC media player and other
    tings, change system font, change the taskbar direction and where to dock"* `[#1403]`
  - *"wallpaper could be video image or solids? theme explorer like Windows with
    transparent transculent menus"* `[#249]`
  - Icon gallery (like Rainmeter) + font gallery `[#1293]`.
- **f7. The "1 2 3 4" pager looks naive** - it needs a real design element (or the
  workspace switcher redesigned).
  - *"hy do we show 1, 2m, 3 and 4at the botoom they look naive with no design
    element"* `[#1675]`; *"clicking 2, 3,, 4 just selects it but nothing else
    happens"* `[#1682]`
- **f7.1 Pager click actually switches workspaces (Fix C, 2026-06-30). APPLIED.**
  The segmented glass rail (sliding accent thumb + per-desktop occupancy dots)
  already retired the "looks naive" look; this closes the *"nothing else happens"*
  half `[#1682]`. `window.hartSwitchWorkspace(n)` (hartWorkspaces.js) now fires a
  fire-and-forget `POST /api/shell/workspaces/switch {id,name}` AFTER its
  shell-local panel show/hide, so BOTH the pager segments and the Workspaces-
  settings squares (the SAME one fn -> no parallel path) drive a real compositor
  switch. The backend routes hart-comp through HartWmClient (workspace.switch /
  com.hart.Compositor IPC §4.8) and degrades to a 200 no-op, NEVER 500. The
  client-side panel show/hide stays authoritative for the glass UI on every tier,
  so this does NOT regress the f7 rail redesign or the F4 reveal/discoverability
  fix (data-multiws).
  - *"clicking 2, 3,, 4 just selects it but nothing else happens"* `[#1682,
    steward 2026-06-30]`
  - FOLLOW-UP (open gap, NOT faked): HartWmClient is still a swaymsg shim, so
    native-window switching on the real hart-comp desktop stays a no-op until the
    com.hart.Compositor IPC backend (`compositor/IPC_PROTOCOL.md` §4.8) replaces
    the shim. The route reports `switched:false` under the shim rather than a
    phantom switch.
- **f8. Floating "disable all AI" button** (shut eyes/ears/sensory) with proof it
  has shut its real-world sensory signals, minimalist, AI-native.
  - *"a floating button which disables all AI (shut eyes ears and all things it can
    sense from reality with proof"* `[#1292]`

---

## (g) SENSORY CLUSTER - eye + mic grouped, contextual light-up

- **g1. Group ALL sensory icons** (eye/vision + mic/voice + other sensory signals)
  into ONE clustered panel at the bottom; the orb viz alone is at center.
  - *"eye and mic shd be grouped togatherr at bottom only"* `[#1668]`
  - *"the orb viz alone could be at center and mic can be placed near eye icon
    aligning all perception sensory signals in one place (grouped)"* `[#1400]`
  - *"we were groupig eye vision and mic for voice icon isn't (all sensory icons
    grouped)"* `[#1465]`
- **g2. Sensory elements are a floating, draggable WIDGET** (not rigid like cage),
  appearing/disappearing CONTEXTUALLY + deterministically based on use (mic lights
  up when mic used, eye lights up when AI sees).
  - *"ideally eye mic and all sensory inpouts can be shown loike a floating widget
    still in same place but all these UI elements will be draggable etc in Tier 1?
    not this rigid like cage?"* `[#1673]` `[#1674]`
  - *"any and all elemnts shd be appearing diappearing contextually determisnitically
    based on what's needed at the time when it gets used like when mic used mic
    lights up and ewhen Ai sees eye lights up"* `[#1675]`
  - **g2.1 Drag affordances appear ONLY during an active drag** (the corollary of
    contextual-by-use). The sensory-pod GRIP and the orb's minimise control stay
    hidden at rest AND on a passive hover, and reveal only while a drag is in
    progress (the orb minimise control additionally STAYS revealed while the orb is
    compact, so the restore affordance is always reachable). The whole widget body
    remains draggable - the grip is visual only (hidden via opacity, so its width +
    pointer-events stay part of the drag hit-area).
    - *[steward 2026-06-30]* drag affordances should show only when dragging, not at
      rest / on hover.
- **g3. The clustered sensory panel is retained** across HARTOS installs (embodied).
  - *"The clustered grouped sensory panel we had for mic and vision and other
    sensory signals for embodied HARTOS installations?"* `[#1751]`

---

## (h) ONBOARDING - "Light your HART"

- **h1. First-boot "Light Your HART" language + preference wizard** after OS
  installation (REUSE `hartOnboarding.js`, phase-driven via the server). The Nunba
  AI setup wizard is part of it.
  - *"we were suppsosed to do light your hart onoarding"* `[#1365]`
  - *"LIGHT YOUR hart FOR UNDERSTANDING USER'S LANGUAGEG, PREFERENCE ON OINTIAL
    ONBOARDOING"* `[#1721]`
  - *"it shd be part of HART onboarding light your heart we have"* `[#1729]`
- **h2. The ceremony SPEAKS its lines by voice (TTS), respecting the kill-switch.
  APPLIED.** Communicate by VOICE, not text walls (b8): the "Light Your HART"
  narration is spoken aloud through the shell's ONE canonical TTS path
  (`window.speakText` -> `POST /api/voice/speak` -> the Model Bus TTS router - no
  second voice path), so a fresh install greets the user out loud. It stays SILENT
  when the human has shut the AI's senses: `speak()` reads the canonical
  `#hart-hero.ai-blind` flag (hartSenses.js is the ONE writer) and does not speak
  while cut - the ceremony still SHOWS and stays Esc/Skip-able. Behavioural test:
  `tests/unit/test_onboarding_speak.mjs` (speaks on show; silent when blind).
  - Reinforces b8 (voice, not text walls) + c (the orb/voice) + k7 (privacy: the
    human's cut is honored). Workstream #159.
- **h3. The onboarding palette is the OS brand (teal LEAD + violet ACCENT), not the
  deprecated indigo. APPLIED.** The onboarding carried the old `#6C63FF` indigo
  (orb halo, name glow, option chips, the companion progress bar). Rebranded to the
  same duotone the rest of the shell uses (b1.2 / GF3): the `.hob-orb` reads a teal
  core with a teal-inner + VIOLET-outer halo; `.hob-name`/`.hob-opt` lead teal; the
  option-hover glow + the companion bar accent carry violet (`.hob-opt` +
  `hartOnboarding.js` fill gradient `#00E6C3 -> #9B5CFF`). Guards:
  `tests/unit/test_onboarding_palette_guard.py` (no indigo, has the brand teal) +
  the behavioural companion-gradient assertion in `test_onboarding_companion.mjs`.
  Workstream #159.

---

## 2026-07-01 - onboarding voice + first-boot audio (#159 / #160)

Voice & polish follow-up (workstream #159/#160): the onboarding should SPEAK, a
fresh OS should be AUDIBLE at first boot, and the onboarding should carry the OS
brand, not the old indigo. None contradict an EMPHATIC rule; each REFINES an
existing item.

| # | Captured intent (#159/#160) | Item | Status | Evidence |
|---|---|---|---|---|
| V1 | The "Light Your HART" onboarding SPEAKS its ceremony lines when shown (TTS), respecting the audio / AI-sensing kill-switch. | h2 (new) + b8 (voice) | **APPLIED** | `hartOnboarding.js` `speak()` -> `window.speakText(text,'onboarding')` (the canonical shell TTS -> `/api/voice/speak` -> Model Bus TTS router; no second path), gated on `#hart-hero.ai-blind` (hartSenses.js the ONE writer). `tests/unit/test_onboarding_speak.mjs`. |
| V2 | A fresh OS is audible: the default sink is set to 100% at FIRST boot; later boots never clobber a chosen level. | k8 (parity/feedback) + degrade-not-die | **APPLIED** | `hart-audio-unmute.sh` first-boot (per-user stamp) sets the full floor once; `hart-audio.nix` `bootVolumePercent` default 60 -> **100**. Also a hotplug-safe default-sink RESELECTION (promote a sink when none is default). Tests: `tests/unit/test_hart_audio_unmute.py` (first-boot/never-clobber/reselect) + the `hart-audio` nixosTest (`nixos/tests/audio.nix`, live PipeWire -> unmuted + 100%). Degrade-not-die preserved (always exit 0; no device -> clean no-op). |
| V3 | The onboarding uses the OS brand duotone (teal LEAD, violet ACCENT), not the deprecated `#6C63FF` indigo. | h3 (new) + b1.2 / GF3 | **APPLIED** | `.hob-orb`/`.hob-name`/`.hob-opt` (liquid_ui_service.py) + the `hartOnboarding.js` companion gradient rebranded to teal `#00E6C3` core + violet `#9B5CFF` accent. `tests/unit/test_onboarding_palette_guard.py` + `test_onboarding_companion.mjs`. |

Audit note: V1-V3 do not regress any APPLIED item. V1 reuses the EXISTING voice
path (k1 no parallel path) and honors the human's kill-switch (k7). V2 keeps the
never-brick audio contract (degrade-not-die; the first-boot set is once-per-user,
so a chosen level is never stomped on later logins). V3 extends the b1.2 duotone
weighting (teal ~70% lead / violet ~30% accent) into the onboarding surface.

## (i) AGENTIC LIQUID UI + LLM-AS-HEART + 100x PERF (the soul)

- **i1. Liquid UI is AGENTIC + FLUID, not a static theme.** The local LLM COMPOSES
  and re-composes the surface live via the EXISTING `agent_ui_update` / A2UI
  transport. Fluid, never rigid.
  - *"Liqquid Ui is a agentic UI feature"* `[#1726 / memory]`
  - *"Not rigid, it shd fulfil its name Liquid UI"* `[memory]`
  - *"we already have liqquid ui"* `[#1726]` - extend it, never reinvent.
- **i2. The local LLM is the HEART - paramount.** On-device intelligence is the
  whole point; a slow LLM = a stuttering UI. The llama scheduler / foreground
  preempt responsiveness IS the foundation of Liquid UI.
  - *"an LLM running and doing its work is paramount since that is the HEART of
    HARTOS running locally with intelligence"* `[memory / #1258]`
- **i3. 100x optimization is first-class + measured.** Buttery, snappy, 60fps no
  jank, fast boot/first-paint, instant launch, lean CPU/GIL/memory, ZERO hangs.
  Budgets: chat 1.5s, draft 300ms, cache <1ms.
  - *"100x optimizationis not in the list? why?"* `[#1753]`
  - *"user experiece while being 100x optimal and crazy to see"* `[#1267]`
- **i4. GPU-accelerated compositor** (the snappy lever; software-render is the safe
  default floor). The steward wants real GPU acceleration.
  - *"why the fuck are we not making GPU accelerated compositor boot?"* `[#1789]`

---

## (j) CUSTOMIZATION-AS-API / SDK + system management

- **j1. Every customization is an API; the API is the SDK** for app building.
  Where Nix gives a zero-customization default, ENHANCE it.
  - *"all customisations shd be exp[osed as an API (API consumed via SKD for app
    building )... since HARTOS is not NIX you will have to enahnce all Nix provided
    Out of the box functionality"* `[#1752]`
- **j2. Context-menu insertions, Start-menu entries, Settings panels** registerable
  by installed apps (freedesktop / Shell-integration bridge).
  - *"other context menu insertions after insttalation when apps targets them"* `[#1752]`
- **j3. System management depth** in Settings: devices, accessories, disk, paging/
  swap, environment variables, DPI scaling, font size - each Linux/Nix primitive
  bridged.
  - *"dpi scaling customisable , font size customisable etc"* `[#1751]`
- **j4. Windows/macOS feature parity baked in**: recycle bin, start menu, taskbar,
  startup manager, event viewer, file explorer (full parity), all open-source
  apps, install/uninstall EVERY OS app (Windows/macOS/Linux/Android) from the UI.
  - *"all macos and windows features like recycle bin , start menu and task bar
    startup manager, events viewer, search file explorer and all opensource apps
    natively baked in"* `[#248]`
  - *"explorer with ful functional parity for every featyre winodws and macos
    offers"* `[standing ultracode condition]`

---

## (k) RECURRING CROSS-CUTTING RULES

- **k1. NEVER reinvent; reuse the canonical path.** No parallel paths, no DRY
  violations. Extend existing helpers/modules. (Stated in nearly every session.)
  - *"continue never reinvent"* `[#1727]`; *"do not reinvent anything reuse
    existing colors from what nunba sports"* `[#629]`
- **k2. Zero regression.** Existing features must keep working; *"no functionality
  should break after installation"* `[#1405]`.
- **k3. Intuitive by default.** Every capability discoverable with no docs.
  - *"all existing functyionalities and functionalities we expose shd be intuitive
    to user"* `[#1737]`
- **k4. Be visual.** Render UI to PNG and show it; verify by render AND on real
  hardware (the flashed stick), not just inline.
  - *"be more visual where possible"* `[#1725]`; *"I cannot see the render"* `[#1796]`
- **k5. HART OS IS the Nunba desktop** (colocated; no separate :6777 port in
  desktop). Nunba UI bundled natively, zero Nunba code changes.
  - *"hart os IN ITSELF IS THE NUNBA DESKTOP IN OUR CASE"* `[#1428]`
- **k6. Real money / earn is the through-line** - every surface is an earning
  surface; lead the home with the earnings outcome (see d1).
- **k7. Privacy-first defaults** - all LOCAL features ON by default; anything that
  leaves the device/network stays explicit opt-in + consent (see d7).
- **k8. PARITY-OR-BETTER on every OS micro-detail.** Every small thing a mature OS
  does, HART OS does too - only better. Concretely: system/feedback SOUNDS (USB
  device connect + disconnect chime, notification sound, error/alert tone, volume
  + battery-low feedback), tasteful haptics where present, subtle motion + status
  feedback for every action. None of these may be missing; "it is a small detail"
  is not an excuse to skip it. The pipewire audio stack (desktop.nix) is the
  foundation; wire device connect/disconnect via udev + notifications via
  hart-notify to a cohesive HART sound set (designed, not borrowed; on-brand).
  - *"disk connected not connected sounds, every friggin detail in an OS shd exist
    as parity but only better in hartos"* `[#1800, steward 2026-06-29]`
  - Reinforces b3 (best of all worlds), b5 (better than Windows/macOS), k2 (zero
    regression on the polish bar).

---

## W1 HOME AUDIT (built `hartHome.js` + `hartHome.css`, renders 2026-06-29)

Audited against the checklist. Files:
`integrations/agent_engine/static/hartHome.js`, `.../hartHome.css`.
Renders: `~/Downloads/hartos_home_GPU.png`, `hartos_home_software.png`,
steward mockup `hartos_your_mockup.png`. Top bar + orb live in sibling files
(`liquid_ui_service.py` top-bar, `hartHero.js`/`voiceOrbViz.js` orb), noted where
the item is out of W1's file scope.

| Item | Status | One-line reason |
|---|---|---|
| a1 No vertical page scroll | **APPLIED** | `.hart-home { position:fixed; inset:0; overflow:hidden }`; no page scroller anywhere. |
| a2 Fixed canvas, horizontal rows, deep=panel | **APPLIED** | `.hh-cards { overflow-x:auto; overflow-y:hidden }`; `appendRowsToFit` MEASURES region height and rolls back any row that would overflow; "See all" calls `openPanel`. |
| a3 Responsive / DPI / multi-screen | **PARTIAL** | Has `@media max-width:1400px` + `max-height:820px` shrink rules + measured row-fit; full multi-monitor / DPI-scaling not in this file. |
| a4 Touch multi-desktop pager | **MISSING** | hartHome has no workspace pager; the "1 2 3 4" pager (f7) lives elsewhere and is still flagged naive. |
| b1 Spectrum not monochrome | **APPLIED** | Full 6-hue spectrum tokens; per-row `hh-accent-*`; amount gradient teal->cyan->blue; explicit "never green-only" comments. |
| b2 Netflix image-rich cards | **APPLIED** | Image cards with lazy `<img>`, gradient-art fallback, scrim, varied formats (wide/portrait/square), badges, live tags. |
| b4/b5 Behance-grade / better than Win+Mac feel | **PARTIAL** | Cinematic + GPU hover-expand + breathing glow present; the "last 20% wow" polish + real-HW buttery proof still pending (GPU lever, render-only so far). |
| b6 No em dashes | **APPLIED** | Hero subtitle built as "tasks overnight" + green "fully local..." + ". Pick up..."; no U+2014 in JS/CSS (the steward's own mockup had the em dash; the build removed it). |
| c (orb) | **OUT OF W1 SCOPE / PARTIAL** | Orb owned by hartHero.js; hartHome only calls `HartOrbHomeMode(true)` to dock it right of the hero. Render shows a breathing sphere with faint concentric rings (not a solid outer ring) and NO mic - good - but c3 "voice-viz look + switchable" is a live open regression `[#1791]` outside this file. |
| d1 Value-first earnings hero | **APPLIED (PARTIAL wording)** | "Your hive earned <amount> while you slept" + "N agents ran M tasks overnight, fully local". Uses "Spark" not "Rs/INR"; steward's mockup led with real-rupees value (k6) - consider showing the money figure. |
| d2 Continue row + progress | **APPLIED** | First row "Continue" with `hh-card-prog` progress bars, fed by running/in-progress agents. |
| d3 Image cards text-over-art | **APPLIED** | `.hh-card-body` over `.hh-card-art` + `.hh-card-scrim`; real photos lazy-load over gradient. |
| d4 Netflix listings everywhere | **PARTIAL → advancing** | Home is fully Netflix. Now the **install/registry/uninstall** surface (`loadAppPermissionsPanel` "Installed Apps") and **This PC drives** (`loadMyComputerPanel`) render as cinematic `.hh-card` rows via the shared `hhCardRow(title,items,opts)` helper in `liquid_ui_service.py`, reusing the SAME hartHome.css `.hh-card`/`.hh-cards`/`.hh-card-prog` vocabulary + `window.HartBrandArt` gradient/glyph (one palette, no parallel renderer). Registry cards keep the shared Uninstall action; drive cards show a real usage progress bar and still hand browsing to the canonical File Explorer (`openFilesAt`). App Store already ships premium `hart-app-card` (hartMarketplace.js). REMAINING: agents/recipes/communities are iframe-served web surfaces (out of the panel layer); the functional File Explorer (hartFiles.js) intentionally KEEPS its Finder-grade list/grid (converting it to cards would regress j4 "full parity"/f6). |
| d5 Hover-expand 60fps | **APPLIED (GPU-gated)** | `body.gpu-hardware .hh-card:hover { transform:scale(1.07) ... }`; flat + calm on software per #137. |
| d6 Image-rich desktop app icons | **APPLIED (hook)** | hartHome.css ships `.di-glyph.di-image` image-plate rules for hartDesktop.js (image + name, glyph fallback); the manifest must supply `image`. |
| d7 Dynamic image cache / semantic index feeds cards | **PARTIAL** | Card `image` field + lazy-load wired; the semantic media index -> card image pipeline (W10) is not yet connected here (cards currently photo-or-gradient from payload). |
| e1 Top-bar restructure (brand/tabs/omnibox/orb-sm/avatar) | **OUT OF W1 SCOPE** | Top bar is liquid_ui_service.py. Render shows brand + tabs + omnibox + avatar present, but the **small orb (orb-sm) between omnibox and avatar is MISSING** in the built top bar (mockup has it). |
| e2 Omnibox 3-way routing, reuse hero bar | **PARTIAL** | hartHome `ask()` reuses `#hart-hero-input` / `toggleAssistantChat` (no fork); the 3-way deterministic/semantic/ask routing itself lives in the omnibox handler, not verified here. |
| d/e earnings + rows fed by real endpoints | **APPLIED** | `fetchEarnings` (wallet), `fetchAgents` (dashboard), `fetchRecipes`; each degrades to sample, instant first paint. |
| f1 Taps register | **APPLIED (in this layer)** | Cards/CTAs are `pointer-events:auto` with click + keydown; empty canvas stays `pointer-events:none` so wallpaper/desktop-icons/context-menu still receive events. (Compositor-level tap bugs are separate.) |
| f4/f5 Drag, snap, multi-window | **MISSING (here)** | hartHome cards are a fixed Netflix grid (not user-draggable); drag/snap/multi-window owned by hartDesktop.js/compositor, retained separately. |
| i1 Agentic Liquid UI via agent_ui_update | **APPLIED** | `window.HartHome.compose(payload)` renders hero+rows from an A2UI payload; sample is only the offline fallback; `refresh()` upgrades from live data. |
| i3 100x perf / instant paint | **APPLIED** | Paints sample instantly, no network on hot path, no continuous timers, lazy images, software-flat default, reduced-motion respected. |
| k1 Reuse, no parallel path | **APPLIED** | Actions route through existing `openPanel` / `acSend` / hero input; data via existing endpoints; comments document the no-fork intent. |
| k3 Intuitive (labels, empty states) | **APPLIED** | Labeled rows, "See all", empty-state card ("Nothing here yet"), aria labels + keyboard activation. |

### Verdict on the "looks like a webpage / vertical scroll" concern

**The built W1 home does NOT read as a webpage - the concern is structurally
resolved in this layer.** Concrete evidence:

1. `.hart-home` is `position: fixed; inset: 0; overflow: hidden` - a pinned
   desktop canvas, not a document that scrolls.
2. There is **no vertical scroll container anywhere**. The only scroll is
   `overflow-x` on the card rows (horizontal, Netflix-style), exactly as asked.
3. `appendRowsToFit()` **measures** the real region height and appends rows ONLY
   while they fit, rolling back the first row that would overflow. At 1080p the
   render shows hero + 2 rows; the 3rd sample row ("Top agents in the hive") is
   correctly dropped rather than pushed below the fold. So content never
   overflows the viewport and never needs a page scroll, and it never clips a
   row's header.
4. OS chrome frames it as a desktop: the render shows a real taskbar (Start +
   tray + clock) and the orb floating over the hero, with `--hh-top-safe` /
   `--hh-bottom-safe` reserving space so the canvas never collides with chrome.

**Why it could still feel slightly webpage-y / fall short, and the focused fixes
(report-only, not yet applied):**

- **F1 - Small orb missing in the top bar (e1).** The mockup's top bar docks a
  compact orb (orb-sm) between the omnibox and the avatar; the built top bar omits
  it, so the always-accessible orb dock the steward specified is absent. Fix:
  add `orb-sm` to the `.top-bar` restructure in `liquid_ui_service.py` and have
  the hero orb compact into it. (Outside hartHome; flag for the top-bar task.)
- **F2 - Earnings hero shows "Spark", not the money figure (d1/k6).** The steward
  led the hero with "Rs 2,140" (real-money outcome). Showing only "2,140 Spark"
  is less value-forward. Fix: surface the rupee/earnings figure (or both) in the
  hero amount, keeping the spectrum accent.
- **F3 - Only 2 rows visible at 1080p; the hive row drops silently.** Correct for
  "no scroll", but a user may not realise more rows exist. Fix (intuitive-by-
  default): the dropped row should still be reachable - e.g. a visible "More in
  Hive / Earn" affordance or nav-tab hint, so depth is discoverable without a
  scroll.
- **F4 - The orb/voice-viz regression (c3) is still open** (`[#1791]`: "voice viz
  shd look like before 1c4546bd... are the orb switchable?"). hartHome only docks
  the orb; the visualiser look + switchable skins must be restored in
  hartHero.js / voiceOrbViz.js. Until then the home's centerpiece is a plain
  sphere, not the branded breathing voice-viz.
- **F5 - "Wow" polish + real-HW proof (b4/b5).** The cinematic layer is render-
  proven on a GPU box only; the buttery-smooth, taps-register, GPU-accelerated
  experience still needs the compositor GPU lever + a real-hardware boot to clear
  the "better than Windows/macOS" bar.

Net: the desktop is now a fixed canvas (the core webpage complaint is
addressed); the remaining gaps are the missing top-bar orb-sm, the money-figure
hero wording, discoverability of dropped rows, the orb voice-viz restoration, and
real-hardware polish proof.

---

## 2026-06-30 refinements - drag affordances + breathing toggle + pager switch

Three steward instructions from 2026-06-30, captured here so they cannot scatter
(consult-first / update-on-new-intent / audit-after). None contradict an EMPHATIC
rule; each REFINES an existing item.

| # | Steward 2026-06-30 (captured intent) | Checklist item | Status | Evidence |
|---|---|---|---|---|
| FIX A | Drag affordances should show only WHILE DRAGGING, not at rest / on hover. | g2.1 (new) + c4 (orb compact) + f4 | **APPLIED** | Sensory-pod grip default `opacity:0`, revealed only under `.hart-senses.dragging` (no `:hover` reveal) in `liquid_ui_service.py`; `hartSenses.js` adds/removes `.dragging` on drag start/end. Orb minimise control (`hartHero.js`) revealed by the drag handlers (onDown -> showMin / onUp -> hideMin), the hover/focus reveal removed, kept visible while compact (restore affordance). Body stays draggable; grip is visual only (hidden via opacity, width + pointer-events preserved). Behavioural `.mjs` + CSS source-guard in `tests/unit/test_orb_drag_affordances_breathing.mjs`. |
| FIX B | The orb's breathing should be switchable on/off (default ON). | c8 (new) - refines c1 transparency control + c2 breathing | **APPLIED** | One persisted flag `hart_orb_breathing` (hartHero is the sole writer) gates BOTH the `buildOrbAura` brand rings AND `voiceOrbViz`'s breathe glow (`setBreathing`); default ON keeps today's look; flipped via the orb right-click (reuses the context affordance + toast, no second settings panel). Behavioural `.mjs` proves rings build/tear + glow damps. |
| FIX C | Clicking the pager should actually SWITCH workspaces, not just select. | f7 | **APPLIED (client + a declared backend no-op)** | `hartWorkspaces.js` `hartSwitchWorkspace` now also fire-and-forgets `POST /api/shell/workspaces/switch {id,name}` (covers BOTH the pager segments and the settings squares - one fn, DRY); the backend degrades hart-comp/Wayland to a 200 no-op (never 500). FOLLOW-UP (not faked): native-window workspace switching on the real hart-comp desktop stays a no-op until the `com.hart.Compositor` IPC backend replaces the `HartWmClient` swaymsg shim. (Implemented under a sibling task; recorded here for the audit trail.) |

Audit note: FIX A + FIX B were implemented on the orb/hero side (`hartHero.js`,
`voiceOrbViz.js`, `liquid_ui_service.py` CSS); they do not regress any APPLIED W1
item (c1/c2 preserved by the default-ON breathing; f4 "everything draggable"
preserved - the affordance is hidden, the drag is not).

---

## 2026-07-01 - software floor must DEGRADE GRACEFULLY + mockup fidelity + packed art

Steward (real HW d8c1567): *"the lightyourhart.js we have in js is lot better than
what I see in the OS, same for voice viz and same for the mock.html I gave many
design are deviating"* + *"bring the mockup and check for yourself on design
deviations for a netflix style, also all the prebundled apps and agents we can
statically pack with awesome icons and images"* + *"look at the html styling"*.

Root cause (audit, NOT a guess): the served shell DOES load the latest JS in the
right order. The home looked cheaper than the `hartos_home_mockup.html` because
the software-render floor (`body.gpu-software` + `is_potato`) OVER-SHED. It
discarded STATIC depth (card drop-shadows, the 3 ambient cinematic glows, the
earnings/CTA glow) along with the per-frame-expensive effects
(backdrop-filter blur, continuous drift animation, hover transforms). A static
box-shadow or a static radial glow rasters ONCE and composites cheaply forever,
so dropping them bought no per-frame saving and gutted the look. On the steward's
Intel-iGPU box the gpu-probe verdict is `software`, so the home was permanently
locked to the flat floor. Compounding: the wallpaper sat lighter/purpler than the
mockup's `#05070d`, and the orb kept a leftover indigo `#6C63FF` drop-shadow
(the same indigo b1.1 flagged) instead of the mockup's teal-inner + violet-outer
halo.

| # | Steward 2026-07-01 (captured intent) | Item | Status | Evidence |
|---|---|---|---|---|
| GF1 | The reduced-effects / software floor must DEGRADE GRACEFULLY, not GUT the look. Keep the richness (gradients, glow, the brand spectrum, the orb depth) on software; only drop the per-frame-expensive live-blur / backdrop-filter / continuous animation / hover-transform. | i3 + i4 + b2/b4 (refines #137) | **APPLIED** | (1) The 3 ambient cinematic glows are now EMITTED on software (`liquid_ui_service.py` `emit_ambient = (not is_potato) or gpu_mode=='software'`) and rendered STATIC + low-blur via `body.gpu-software .hart-ambient` (animation:none, blur reduced, NOT display:none) - depth restored for ~zero per-frame cost. (2) `hartHome.css` moves the STATIC card drop-shadow + the primary-CTA teal glow to the BASE rule (software gets them); only hover-scale + transitions stay gated to `body.gpu-hardware`. The grain overlay (a per-frame blend) stays dropped on software. |
| GF2 | Match the mockup palette: the deep blue-black `#05070d` canvas, not a lighter purple wash. | b1.1 (background half) | **APPLIED** | `hartResponsive.css` `.wallpaper`, `body.gpu-software .wallpaper`, and `--hart-background` deepened toward `#05070d` (was `#0A0A11`/`#07070B`/`#0F0E17`); the brand-hue blooms are unchanged (still spectrum, never flat black). Teal/violet anchor hues stay per b1.1 (intentional, not reverted). |
| GF3 | The big orb should read like the mockup: teal core with a teal + VIOLET layered halo, not a flat indigo bloom. | c (orb) + b1.1 | **APPLIED** | `#hart-voice-orb` drop-shadow: the leftover indigo `rgba(108,99,255,.25)` (the #6C63FF b1.1 flagged) -> a teal-inner + brand-violet-outer pair (`drop-shadow(... rgba(0,230,195,.34)) drop-shadow(... rgba(155,92,255,.26))`), matching the mockup's `0 0 90px teal + 0 0 160px violet`. Core/body stay teal (no blue wash); the hero aura already frames it with a violet ring. |
| GF4 | Statically pack the prebundled apps + agents with awesome on-brand icons + images (bundled, no-network). | d6 + d8 | **APPLIED (offline pack)** | Bundled brand-art SVG posters in `integrations/agent_engine/static/app_art/` (one source generator + emitted files), referenced as the OFFLINE-default `image` on the Flagship agent cards (`hartHome.js`) and on high-recognition app manifest entries (`shell_manifest.py`). The network per-source sourcing (`app_poster.py` -> `card.image_url`, #143/d8) stays the CONTINUOUS enhancement layered ON TOP - the static pack is the no-network floor, the network poster wins only where no static `image` is set. |

Audit note: GF1-GF4 do not contradict any EMPHATIC rule. They REINFORCE i3
(buttery, no jank - static raster is free per frame), i4 (GPU is the snappy lever,
software is the safe floor that now degrades gracefully), b2/b4 (Netflix image-rich,
Behance-grade), d6/d8 (image-rich app/agent art). #137's keystroke-lag kill is
preserved: the per-FRAME costs (backdrop blur, drift animation, grain blend, hover
transforms) are still shed on software; only the FREE static depth is kept.
FOLLOW-UP (not faked): the richer Nunba landing-page "Light your HART" React tree
is a separate W2/onboarding workstream (no `lightyourhart.js` exists in the OS
shell static dir - only `hartOnboarding.js`); this pass did not pull it cross-repo.

---

## 2026-07-01 - the Customization hub (palette + orb varieties + media backgrounds)

The Personalize panel becomes the ONE customization hub (#140 / #161 / #162),
EXTENDING the existing system (`hartPersonalize.js` PRESETS/WALLPAPERS/applyPreset
+ the `/api/shell/wallpaper` + `/api/social/theme/apply` flow) - no second path.
None contradict an EMPHATIC rule; each REFINES an existing item.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| CH1 | A brand PALETTE picker: "Vibrant" (teal + violet duotone, the b1.2 default), "Monotone Teal" (original single-hue), and a CUSTOM colour picker (accent + secondary + bg). Reconciles b1 ("full brand SPECTRUM, never monochrome" / *"WHY MONOCHROMATIC?"* `[#1720]`) with the b1.2 duotone weighting - the user chooses. | b1 / b1.2 (new: user-selectable) | **APPLIED** | `hartPersonalize.js` `PALETTES` (vibrant/monotone-teal) + custom picker -> `applyPalette` sets `--hart-accent` / `--hart-a2` / `--hart-background` (+ rgb) on documentElement INSTANTLY, persists via `HartSession.palette`, and EXTENDS `/api/social/theme/apply` (secondary_accent + custom) - `theme_service.apply_theme` persists via the canonical custom-overrides path (reuse, not fork) and `get_css_variables` emits `--hart-a2`. Vibrant is the brand default via the `--hart-a2` CSS default (hartResponsive.css). Tests: `test_customization_hub.mjs` [P]/[C] + `test_customization_hub.py`. |
| CH2 | Orb VARIETIES are switchable via a picker. *"why do we have different orb and are the orb switchable?"* `[#1791]` (closes the c3 / #140 open regression, previously only right-click breathing). | c3 (orb switchable) / c8 | **APPLIED** | `voiceOrbViz.js` gains a `STYLES` registry (vibrant/ring-orb/nebula/minimal/pulse) + `setStyle()`; the DEFAULT 'vibrant' holds the EXACT legacy teal numbers so the out-of-box canvas is pixel-identical (baseline preserved). `hartPersonalize.js` owns the persisted pref (`HartSession.orb_style`, single writer) + the picker, drives the ONE live orb (`_hartVoiceOrb.setStyle`); `initHartOrb` applies it on boot. Tests: `test_customization_hub.mjs` [O] (persist + live re-tint). |
| CH3 | Backgrounds extend to video / lottie / gif. *"wallpaper could be video image or solids? theme explorer like Windows with transparent transculent menus"* `[#249]`; the customization surface: *"change background , theme selections... change system font"* `[#1403]`. | f6 (customizability) / GF1 (degrade-not-die) | **APPLIED (best-effort)** | `hartPersonalize.js` `hartSetWallpaperMedia(type,url,poster)` renders a `<video>`/lottie element INTO the `.wallpaper` host; BEST-EFFORT: on `body.gpu-software` / potato, video + lottie DEGRADE to a static poster frame or the gradient (NEVER play on a potato - preserves the hang-free cairo baseline); gif is cheap and always renders. Persisted via `HartSession.wallpaper_bg`; the bundled Hevolve lottie makes a live media bg work OFFLINE. Tests: `test_customization_hub.mjs` [B] (degrade on software, live on hardware, gif ok, no stale media). |

Audit note: CH1-CH3 do not regress any APPLIED item. CH1 keeps b1 (spectrum) as a
SELECTABLE palette AND the b1.2 duotone as the default (teal LEADS via `--hart-accent`,
violet ACCENTS via `--hart-a2`); nothing functional is forced to one hue. CH2 preserves
the exact legacy orb look as the default variety (zero regression on c/GF3), only adds
switchable skins (c3). CH3 preserves #137's keystroke-lag kill + GF1's graceful floor:
the per-frame-expensive media (video playback, lottie ticking) is shed on the
software floor to a static frame, so a heavy background can never reintroduce the 500ms
lag. All three EXTEND the one Personalize path (k1 no parallel path).

---

## 2026-07-01 - Offline-art (#143): bundled app logos, central agent art, OS credits

Extends d8 (per-source card image sourcing) + GF4 (statically pack apps/agents)
so real app + agent art shows OFFLINE, and adds the licence-ledger surface the
steward's art-licensing rule requires. None contradicts an EMPHATIC rule; each
REFINES an existing item and reuses an existing path.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| GA1 | Bundle the OFFICIAL app logos for the marketplace/catalog + preinstalled apps so a known app shows real art with the network OFF; the Material glyph stays the fallback. *"App icons made into netflix style listing shd get most appropriate app image poster from official website for each app or from marketplace listing etc for each source"* `[#1801, steward 2026-06-29]` | d8 (app cards) / GF4 | **APPLIED (offline pack + seam)** | `generate_posters.py` now also emits first-party on-brand LOGO tiles into `static/app_art/apps/<flathub_id>.svg` (39 catalog+marketplace apps). `shell_manifest.bundled_app_logo` is the ONE resolver (served `/shell/static/app_art/apps/...`, disk-checked, offline). `_home_app_card` PREFERS the bundled logo on `card.image` (which makeCard prefers over the network `card.image_url`) and skips the network poster when present. `hartMarketplace.appCard` renders the logo `<img>` with the Material glyph as the `onerror` fallback. SEAM: a redistributable official/Flathub logo drops in by `<flathub_id>.svg\|png\|webp` to override, zero code change. |
| GA2 | CENTRAL-instance owned agent images resolved by NAME, consulted BEFORE the generated art, so agents show real owned art offline; a documented drop-by-name seam. *"Agents we could source from image generators and synthetically adding a dark to light transparent overlay with text on top"* `[#1801]` (the owned-art path is the offline floor UNDER the generator) | d8 (agent cards) | **APPLIED (central hook + seam)** | `app_poster.central_agent_art(name)` checks `$HART_AGENT_ART_DIR` (the central drop location) then the bundled `static/app_art/agents/`, matched by a name-slug, served same-origin via the `/shell/agent-art/<slug>` route (traversal-safe: slug is `[a-z0-9-]` only). `_home_agent_card` consults it BEFORE `agent_art_url` and stamps `card.image`; the dark-to-light scrim is preserved (makeCard always lays the scrim over `card.image`). |
| GA3 | Wire `docs/THIRD_PARTY_ART.md` into an OS credits view so every bundled attribution-required asset shows its credit line in the OS. *"every third-party image bundled into the shipped OS is recorded here with its source + license, and where a license requires attribution, the credit line ships in the OS 'About / Credits' surface"* `[THIRD_PARTY_ART.md binding rule, steward 2026-07-01]` | new (About > Credits) | **APPLIED** | `GET /api/shell/credits` (`shell_desktop_apis.get_credits_ledger`) parses the ledger markdown into structured sections offline; the `credits` system panel ("About & Credits (License)") renders it via `hartCredits.js`. The ledger doc now states the table is LIVE in the OS. |

Audit note: GA1-GA3 do not regress any APPLIED item and honour the hang-free
baseline. The bundled logo/central art is same-origin STATIC (an `<img src>`, free
per frame - no backdrop-blur / drift / video), so it can never reintroduce the
500ms software-floor lag (GF1/#137 preserved); a missing asset degrades to the
Material glyph / brand-art scrim (degrade-not-die). Offline-first + decentralised:
every resolver works with the network OFF and central OFF - the bundled tiles ship
in the image, `$HART_AGENT_ART_DIR` is a local drop, and the network poster stays
an OPTIONAL enhancement layered ON TOP only where no bundled art exists (d8). No
parallel path: ONE app-logo resolver (`shell_manifest.bundled_app_logo`) + ONE
agent-art resolver (`app_poster.central_agent_art`), both reused by the producer
and the marketplace via a single URL convention.

## 2026-09-15 - The floating windows are glass (the AI-control ribbon first)

Refines b3 (macOS "vibrancy glass" as one of the looks to take) and f6
("transparent transculent menus + windows") for the two floating surfaces a
person sees over their own desktop: the AI-control ribbon (Nunba
`desktop/indicator_window.py`) and the companion window (Nunba app.py, the
`/voice-orb` page). Contradicts no EMPHATIC rule; the shape, drag and taps
rules of (f) still hold.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| GL1 | The floating windows have a see-through, blurred, tinted backdrop, not a solid slab. *"the floatinf window shd have transparent glass like bg"* [sic: "floatinf" is the steward's keystroke] `[steward 2026-09-15, session 7fc63966]` | b3 / f6 (floating windows) | **PARTIAL (ribbon: translucent, not blurred)** / MISSING (companion) | MEASURED BY SCREEN PIXELS on Windows 11 25H2 (build 26200, transparency effects on), 2026-09-15, a bright striped window placed directly behind each probe (sessions e97be839 + 7fc63966, `glass_probe2.py`): the legacy accent policy (`SetWindowCompositionAttribute` `ACCENT_ENABLE_ACRYLICBLURBEHIND`) paints its tint SOLID on a tk panel (30/30/30, no blur) and an opaque WHITE sheet behind a transparent WebView2 page, and paints the whole window rect through a `SetWindowRgn` orb cut; the documented Win11 backdrop (`DwmExtendFrameIntoClientArea` + `DWMWA_SYSTEMBACKDROP_TYPE`) gives the same white on WebView2 and a flat grey panel with faded text on tk. So blurred glass is NOT reachable with tk's GDI painting nor with pywebview 6.1's WinForms+WebView2 hosting as they stand. What IS reachable and measured: tk `-alpha` (a layered window) blends what is behind (white behind reads 75/75/75 at 0.8), keeps full hit-testing and needs no Win32 call; the ribbon panel ships at `PANEL_ALPHA = 0.8` (Nunba). A first attempt (Nunba eedbb6c9, reverted in c003e069) took the accent API's success return as glass without looking at pixels; RULE: a compositor claim is proven by screen pixels over a bright backdrop, never by an API return code. Also learned there: a colour-keyed pixel is transparent to ALL hit-testing, clicks and hover alike, so a keyed "glass" makes a control click-through. Unbuilt candidates for real blur: WebView2 composition hosting (`CoreWebView2CompositionController` on a DirectComposition visual, a hosting change pywebview does not do), or a tk panel painted with per-pixel alpha via `UpdateLayeredWindow`. The instruction STANDS; the companion window awaits one of those. |

Audit note: GL1 as shipped changes only the panel's alpha. No new window, no new
transport, nothing on the hot path, no Win32 call; a platform without
`-alpha` keeps the solid panel (degrade-not-die).

## 2026-09-21 - The floating glass is GPU-shaded and native on all three desktops

Extends GL1 with the two things it did not say: the glass must be rendered by
the **GPU compositor**, and it must be native on **Windows, macOS AND Linux**,
not a Windows-only affordance. GL1's own measurements stand and are not
reopened; this says what the destination is, so the next attempt does not
re-run the two Win32 policies GL1 already disproved with pixels.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| GL2 | The floating surface is translucent GLASS drawn by the platform's own GPU compositor, using whatever each OS provides natively, on all three desktops. *"what transparent window color bug it shd be natively GOU shaded rendering for transculent glass like display using whatever can render them natively across windows Mac and Linux when floating"* [sic: "GOU" = GPU, "transculent" = translucent, the steward's keystrokes] `[steward 2026-09-21]` | GL1 / b3 / f6 | **WINDOWS REACHED (measured in pixels 2026-09-21); macOS unproven; Linux MISSING** | Said in answer to this session calling the companion's absence a "transparent window colour bug": a background-colour argument is not translucency, and the correction is that the effect belongs to the compositor, not to a hex string. What each platform provides natively: **Windows** - DirectComposition is the GPU compositor, and the route is hosting the page on a DirectComposition visual via `CoreWebView2CompositionController` (already named as the unbuilt candidate in GL1). The DWM backdrops (`DWMWA_SYSTEMBACKDROP_TYPE`, Mica/Acrylic) ARE the OS's GPU glass, but GL1 measured them painting WHITE behind the page, because WebView2's swapchain under pywebview 6.1's WinForms hosting is opaque and never lets the page's alpha reach DWM; composition hosting is exactly what fixes that, so this is one change, not two. **macOS** - `NSVisualEffectView` (`blendingMode = .behindWindow`) behind a borderless `NSWindow` with `isOpaque=NO` and a clear background, with the WKWebView's `drawsBackground` set NO so the page does not paint over it. That is the same "vibrancy glass" b3 already told us to take from macOS. **Linux** - there is NO universal blur-behind protocol, and that must not be hidden: KWin offers `org_kde_kwin_blur` (Wayland) and `_KDE_NET_WM_BLUR_BEHIND_REGION` (X11), wlroots compositors vary, and GNOME/Mutter publishes none. On HART OS itself we OWN the compositor (hart-comp), so there it is ours to render natively and is the one desktop where this is fully in our hands. DEGRADE LADDER, per GF1 (keep the richness, drop only the per-frame cost): native GPU glass -> layered-window alpha blend (what the ribbon ships today at `PANEL_ALPHA = 0.8`) -> solid tinted panel. GL1's proof rule carries unchanged: a compositor claim is proven by screen pixels over a bright backdrop, never by an API return code. Blocked behind a prior fact: the companion window does not exist in the running process at all (measured 2026-09-21 by enumerating every top-level window of the process serving the app; no window titled 'Nanba', and a hidden one would still enumerate), so there is currently no floating surface to shade. |

| GL3 | The glass is ONE code path for every platform, not one per platform. *"okay so why are we not using one code for all platforms design?"* `[steward 2026-09-21]` | GL2 / GF1 | **PARTIAL** | Asked after this session described a three-backend plan, and the steward was right about more than they knew: the LOOK was defined THREE times, and not per platform - three times over for one platform. Measured: HARTOS's canonical `.glass` (liquid_ui_service.py) over tokens whose RUNTIME values theme_service.py:131-132 emits (blur 20px, saturation 180%, radius 16px, panel opacity 0.65, glass rgb 18,19,28); Nunba VoiceOrbPage.jsx:80-82,634 (blur 24px, radius 24, its own gradient); Nunba AgentOverlay.jsx:37-44 (blur 20px, radius 16, rgba(20,20,30,0.92)). Three blur radii for one surface family. THE SPLIT THAT IS REAL: the look is CSS in a webview and renders identically on all three desktops, so it must never fork - what is irreducibly per-platform is ONE question, "can this OS put the desktop behind my window so the page's blur has something to blur", which is an OS capability and not our styling. desktop/glass.py (Nunba 2bcd0d97) answers exactly that and holds no colours, no blur radii and no opacity defaults, enforced by two guards. THE UNIVERSAL OPTION, named so it is a decision and not an oversight: capture the region behind the window and blur it in-page needs no compositor cooperation and would be one code path everywhere - and it turns a decorative effect into continuous screen capture, which this product governs with the `screen_capture` consent type. That trade is the steward's to make, not a session's. DONE since this row was written: the look-vocabularies HAVE collapsed — `landing-page/src/theme/hartGlass.js` (Nunba 4a3129cc) is now the one definition, naming HARTOS `theme_service.py` as the source of every number rather than leaving the agreement to coincidence, and AgentOverlay, VoiceOrbPage, socialTokens and themePresets all read it (two guards). It was FOUR copies, not three: `themePresets.shell` restated the canonical numbers a fourth time. `COMPANION_CARD_RADIUS = 24` stays as a documented exception because it is the native window clip, not a look choice. Remaining is therefore ONLY the steward's call above (capture-and-blur as the universal path, against the `screen_capture` consent it would require) — nothing further is in a session's hands. |

Audit note: GL2 is a DESTINATION; the window-capability half of it landed as
Nunba 2bcd0d97 and the look half is GL3. Scored against GL1 + GF1:

- **The proof rule (GL1) is now enforceable, not just written down.** Nunba
  tests/glass_probe.py classifies a surface from screen pixels as OPAQUE /
  ALPHA / GLASS / UNCERTAIN, and it earns that by measuring transmittance as
  the CHANGE between a black and a white backdrop (blind to the surface's own
  tint) and detail as surviving stripe amplitude, with the verdict from their
  RATIO - a blend passes light and detail in proportion, a blur passes the
  light and keeps none. It was wrong three times before it was right, each
  found by measuring surfaces of KNOWN nature rather than by reading it: DPI
  virtualisation made it read a different region than the one under test; the
  backdrop was destroyed before the reading that needed it; and presence-by-
  brightness called the ribbon's own #1E1E1E panel 23% see-through. Validated
  end to end and physically exact - a window at -alpha 0.8 measures
  transmittance 0.200. tests/glass_probe_selfcheck.py is that validation,
  COMMITTED rather than left in a scratchpad, because GL1's own probe
  (glass_probe2.py) died with its session and had to be rebuilt from nothing.
- **Rungs per platform, today.** macOS NATIVE_GLASS is reachable and
  pywebview already builds it (NSVisualEffectView behindWindow under a
  transparent WKWebView, gated on a `vibrancy` creation kwarg the companion
  never passed) - claimed from creation flags, with the returned note saying
  it is owed a pixel proof on a Mac. **Windows NATIVE_GLASS, reached and
  measured (below).** Linux SOLID with the seam named.
- **GF1 held**: the ladder degrades (native glass -> layered alpha -> solid)
  rather than gutting the look, and no backend returns a rung it did not
  achieve - each declares a ceiling and a test proves none exceeds it with
  every OS call mocked to succeed.
- **Not done**: the macOS pixel proof; the Linux backends; and the companion
  window does not currently exist in the running process at all, so none of
  this is yet visible to the steward.

### 2026-09-21 (later) - Windows NATIVE_GLASS, proven in pixels

MEASURED on Windows 11 25H2 (build 26200, transparency effects on, AC power,
not a remote session) by `Nunba tests/glass_native_demo.py`, which builds a
window, hands it to the one `desktop/glass.py`, and hands the result to
`tests/glass_probe.py` untouched: **GLASS, transmittance 0.831, detail 0.047,
retention 0.057** - the light comes through and the detail does not. Repeated
4/4 across cold starts; 12/12 on a live window. With the product's kind of
translucent card on the page: GLASS, 0.637 / 0.133 / 0.209.

It takes TWO halves, and the second one contradicts what GL2 predicted:

1. **Composition hosting works, exactly as GL2 said it would.** The page on a
   DirectComposition visual via `CoreWebView2CompositionController` (a
   `DCompositionCreateDevice` device, `CreateTargetForHwnd`, `CreateVisual`,
   the visual marshalled to the controller's `RootVisualTarget`,
   `DefaultBackgroundColor = Transparent`, `Commit`) makes the page's alpha a
   PERFECT hole: transmittance 1.000, detail 1.000, measured with no material
   behind it. That is the half GL1 said was missing, and it is fixed.
2. **The DWM system backdrop is NOT the material.** `DWMWA_SYSTEMBACKDROP_TYPE`
   paints a FLAT, fully opaque solid over that composed page - one grey, zero
   variance over a striped backdrop, transmittance 0.000 - for Acrylic(3),
   Mica(2) and Tabbed(4) alike, with and without `DwmExtendFrameIntoClientArea`
   (the frame extension ALONE leaves the window transmitting 1.000, so the
   attribute is the opaque one). GL1's "flat grey" was never about the
   hosting. What does work is the accent policy's acrylic blur-behind
   (`SetWindowCompositionAttribute`, `ACCENT_ENABLE_ACRYLICBLURBEHIND`) asked
   for with **no accent flags** - the flag value that circulates online
   collapses it to 0.032. GL1 measured that policy painting an opaque white
   sheet, under the OLD hosting; composition hosting is what changed its
   outcome, so this does not reopen GL1, it completes it.

Instrument validated before the verdict, per the standing rule: the Win11
taskbar - the OS's own acrylic, which nobody would call a bug - measures the
same shape under the same method (its pixels move 56.6 -> 65.3 between a black
and a white backdrop while a striped one adds it no detail), so the probe
sees real blur-behind when real blur-behind is there.

**Windows joins macOS in deciding the rung at BIRTH.**
`WS_EX_NOREDIRECTIONBITMAP` is a `CreateWindowEx` style with no pywebview
kwarg behind it, and without it the window's own GDI redirection surface sits
opaque behind the page: same window, same calls, one flag - 0.075 and sharp
without it, 0.831 and blurred with it. `desktop/glass.py` now REFUSES the
composition rung on a window that lacks it, and on a window that already
hosts a browser of its own, so a pywebview window still gets LAYERED_ALPHA
rather than a rung the screen would not support.

**Still not done here**: the companion is a pywebview window, so it cannot
take this rung as it is built today; reaching the steward's eyes needs the
companion created as a composition host instead of by `webview.create_window`.

## 2026-09-25 - The Nunba splash lets the desktop through its dark background

Extends GL1/GL2 to the two splash surfaces a person sees before anything else:
the early STATIC splash (`splash.png` on a tk Toplevel, Nunba app.py) and the
ANIMATED splash (`_show_splash` + `desktop/splash_effects.py`). Contradicts no
EMPHATIC rule. GL1's proof rule carries unchanged: screen pixels over a bright
backdrop, never an API return code.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| GL4 | The splash's dark background is see-through; the artwork is not. Static: only the black is translucent. Animated: the background may be translucent alone, or the whole splash may be transparent the way glass.py already makes a tk surface. *"also the nunba flash screen bot static and animated can be made transculent? the black color area alone?"* then *"do both the animated part need not be transcukent only the background, or can be transparent like ourt glass.py"* [sic: "flash screen" = splash screen, "transculent"/"transcukent" = translucent, "ourt" = our; the steward's keystrokes] `[steward 2026-09-25]`. Then the amount, the same for both: *"static see-through is a lot, it should be 10% and same for animated"* `[steward 2026-09-26]` | GL1 / GL2 / b3 | **APPLIED on Windows at 10% see-through (pixel-proven 2026-09-26); macOS + Linux degrade to the flattened splash (seam named)** | **2026-09-26, 10% for both:** ONE value, Nunba app.py `_SPLASH_OPACITY = 0.90` (was `_ANIMATED_SPLASH_OPACITY = 0.88` and a separate SVG 0.62). The animated splash hands it to `apply_glass`; `scripts/gen_splash.py` reads it from app.py, stamps it onto `splash.svg`'s backdrop group and refuses a render whose backdrop alpha is not it (shipped `splash.png` backdrop alpha 230 = 0.902); `tests/test_splash_opacity_one_source.py` fails when the SVG or the PNG drifts from it, and `splash_alpha_probe.py` takes its targets from it instead of typed numbers (Nunba 3d373aaa set the values, afc6500f made them one). Measured on Windows 11: `--static` backdrop ALPHA at transmittance **0.096** (target 1 - 0.90 = 0.100), per-pixel mean error 0.000 over 31,610 samples; `--animated` **0.099** (reviewer run) and 0.098 (2026-09-26 re-run) in both zones (target 0.100); `--selftest` 0.498 / 0.000. The figures below are the 2026-09-25 first build at 0.62 / 0.88, superseded. **2026-09-25 first build:** PROVEN IN PIXELS on Windows 11 25H2 by Nunba `tests/splash_alpha_probe.py`, which reuses glass_probe's backdrops, z-ordering and `classify` and reads patches INSIDE the window: `--selftest` on a known image (half alpha 128, half solid) reads 0.498 and 0.000, so the instrument can fail; `--static` on the SHIPPING builder (`_open_static_splash`, lifted out of app.py by AST) with the shipping `splash.png` reads the background ALPHA at transmittance 0.380 (target 1 - 0.62 = 0.380) and the whole window's per-pixel transmittance matches (1 - alpha) of the art with mean error 0.001 over 31,610 samples, i.e. the artwork is opaque exactly where the art is; `--animated` on the shipping `_show_splash` reads 0.122 in both zones (target 1 - 0.88 = 0.120). Built as: `glass.apply_image_alpha` (UpdateLayeredWindow, premultiplied BGRA, WS_EX_LAYERED via the one writer `set_window_floating_presence`, never SetLayeredWindowAttributes, never a colour key), `splash.svg`'s background group at opacity 0.62 re-rendered to an RGBA `splash.png`, ONE static-splash builder replacing the early splash and the drifted `--setup-ai` copy, and the animated splash through `apply_glass` at `_ANIMATED_SPLASH_OPACITY = 0.88`. The committed splash.png predated its own SVG (it read "CONNECTING TO YOUR HYVE", the SVG says HART since 96661414e); the re-render brings the shipped text in line with its source. Measured before building (2026-09-25): `splash.png` is RGB with no alpha, and its dark area (94.5% of pixels) is a GRADIENT of many near-black shades, the SVG's own full-canvas `url(#bg)` rect (`splash.svg:31`) - so a single colour key cannot select it, and `glass.py` forbids colour keys anyway (GL1: keyed pixels are click-through). The animated splash paints a flat `#0A0914` fill under tk canvas items, which tk on Windows cannot make per-pixel translucent. Route chosen: ANIMATED takes the rung `glass.py` already has for tk (`apply_glass` -> `_apply_tk`, uniform `-alpha`), which the steward named as acceptable; STATIC needs per-pixel alpha, the `UpdateLayeredWindow` rung GL1 names as an unbuilt candidate, added to `glass.py` as an OS capability (the image and its alpha stay the splash's own look). |

## 2026-09-24 - The shell hot-path diet: idle motion pauses, the orb keeps breathing

Stream S6 of `docs/architecture/NATIVE_OS_PROGRAM.md`. Measured on the box
2026-09-22: the idle shell issued about 18 GETs per 5 s from four pollers in
every document, and the WebKit main thread spent its frame clock on pulses
nobody was watching. Read-only on the box 2026-09-24 before this landed:
WebKitWebProcess at 1.5 percent of a core over 10 s, because the served
webkit-flat gate already carries `lg-pulse`; the rows below make that true on
every rung and keep it true.

Rules honoured: c2 / c8 (the orb breathes, default ON) are untouched; only the
chrome's decorative pulses pause. i3 (instant paint, no network on the hot
path, no continuous timers) is extended to the whole shell. GF1 (the software
floor degrades gracefully) keeps its gate unchanged.

| Item | Rule | Refines | Status | Evidence |
|---|---|---|---|---|
| S6-1 | The decorative pulses that are NOT the orb (the senses eye `lg-pulse`, the hero live dot, the send-button glow, the skeleton shimmer) pause under `html[data-idle="1"]`, the visibility engine's own 6 s idle stamp, on every rung. Only the play state changes: colour stays, motion resumes on the first input. | c2/c8, i3, GF1 | **APPLIED** | idle rule in `liquid_ui_service.py`; `tests/unit/test_liquid_ui_idle_motion_gate.py` now enumerates every infinite animation in every served stylesheet (inline, hartHome.css, hartResponsive.css, the JS-injected CSS) and fails on one that neither pauses at idle nor sits in a keep-list with a reason (the orb family, the state-driven cues). |
| S6-2 | The idle shell issues no HTTP: metrics, senses, connectivity and agent status are pushed on the one SSE stream from the readers the server already runs; a 30 s fallback poll runs only while the stream is down; an iframed shell never polls; the two clocks write the DOM only when their text changes. | i3 | **APPLIED** | `tests/unit/test_shell_idle_http_budget.py` (a poller under 30 s, or one not gated on the stream, fails), `test_shell_poll_diet.mjs`, `test_shell_state_push.py`. On-box figure after the next OTA is the N2 line: under 1 GET per 10 s per document. |
| S6-3 | Every floating sheet (context menu, quick settings, senses proof, start menu) closes through one dismissal set, including window blur, so a press on another surface or inside an iframe closes it. | f (interaction: taps register where they land) | **APPLIED** | `hartDismiss.js`, `tests/unit/test_shell_dismiss_sheets.mjs`. |
| S6-4 | The first-run password prompt records a decline, never an offer, and re-checks when onboarding ends (finish or the Esc hatch), so nobody is silently never asked. | h (onboarding) | **APPLIED** | `hartSessionUI.js`, `tests/unit/test_shell_password_prompt.mjs`. |

## 2026-09-26 - Liquid UI on the desktop IS the Demopage agent component

Refines i1 (agentic Liquid UI via `agent_ui_update`) and k5 (HART OS is the
Nunba desktop, co-located). Contradicts no EMPHATIC rule; changes nothing
visual on the HART OS glass shell.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| LU1 | On the desktop there is no separate Liquid UI host: the Nunba Demopage's agent component (AgentOverlay over realtimeService) IS Liquid UI. No shell Flask app mounted on Nunba :5000, no `/api/shell/*` routes on Windows. *"what do u mean hosting seperately all within the demochat page? demopage agent compoennt shd be part and parcel of liqui i\ui"* [sic: the steward's keystrokes] `[owner 2026-09-26]` | i1 / k5 | **APPLIED (transport + render); per-emitter user routing PARTIAL** | HARTOS `core/platform/bootstrap._register_liquid_ui` registers ONE headless, lazy `LiquidUIService` in the backend process (no routes); its `agent_ui_update` emits `agent.ui.update` stamped with the owning `user_id` (an emitter-supplied `user_id` wins over the sole-tenant fallback) and the EventBus routes it to that user's SSE stream. Nunba `realtimeService.unwrapAgentUiEnvelope` hands AgentOverlay the component, not the `{agent_id, component}` envelope. HART OS keeps ONE owner too: the separate `hart-liquid-ui` :6800 unit (os mode), so the backend registers nothing there and `run_home_compose` still POSTs the live shell. Tests: `tests/unit/test_liquid_ui_backend_owner.py` (HARTOS), `landing-page/src/__tests__/services/realtimeService.agentUiEnvelope.test.js` (Nunba, renders the card). PARTIAL: emitters that know the user pass `user_id=` (core/agent_tools, channels/agent_tools, oauth_api, and in hart_intelligence_entry the three pair-code cards, Invite_Friend, the QR-pair card, the Connect_Channel OAuth link and credential form, and Join_External_Room's consent notice); with no signed-in user they pass `None`, never a `'system'` placeholder, so the owner resolves instead. The QR-pair, OAuth-link, credential-form and consent-notice sites called `ServiceRegistry.get` on the CLASS (TypeError, swallowed) and delivered NOTHING until they moved to `get_registry().get_or_none` (test `tests/unit/test_liquid_ui_entry_emitters_reach_service.py`). `model_orchestrator` ('system'), `app_installer`, the voice bridge and the router have no user in hand and still rely on the sole-tenant fallback. A card is NEVER published on the EventBus WAMP bridge (`core.platform.events._topic_bridges_to_wamp`, deciding with the canonical `core.peer_link.message_bus.crossbar_uri_is_per_user`): `com.hartos.event.agent.ui.update` names no user, so it is not the user's, and Nunba points that bridge at central in Hybrid/Hive (review of a0ecafe09; test `tests/unit/test_liquid_ui_wamp_egress.py`). Android's subscription to that topic therefore gets no cards; it got none from the backend before either. |

## 2026-11-27 - The floating window answers an agent's question in place

Refines LU1 (the agent component IS Liquid UI) and design_1125 A (an agent's
question reaches the floating window when the main page is not in front).
Contradicts no EMPHATIC rule.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| FQ1 | An agent's question in the desktop floating window is answered THERE: the same card the main window shows (Approve/Deny with the producer's option labels, a typed answer, a form's fields, a file pick), through the one answer door (POST `/api/agent/approval` {ask_id, answer}, the caller's Bearer). Later puts it off on that window only; "Open in chat" stays as the second way. Only Android, which cannot float a window, falls back to its notification. *"why are we showing open request instead of approve deny or qa which can be directly answered in floating screen in desktop, only in android we cannot directly show floating scren isnt"* [sic: the steward's keystrokes] `[owner 2026-11-27]`. With it, the owner's 11-23 rule that every ask card takes a typed answer besides its options reaches the desktop approval card. | LU1 / design_1125 A | **WRITTEN, tests pending** | Nunba `landing-page/src/components/VoiceOrb/VoiceOrbPage.jsx` (question branch renders `AgentOverlay.OverlayContent`), `landing-page/src/components/AgentOverlay/AgentOverlay.jsx` (`ApprovalOverlay` typed answer `{text}` on an agent's ask; HARTOS `person_ask._answer_problem` keeps any answer that names no secret), test `landing-page/src/__tests__/components/VoiceOrbPageAgentQuestion.test.jsx`. |

## 2026-11-27 - Every message an agent sends is spoken as it is sent

Refines the owner's 2026-11-23 rule "Only the device you used" (a clip of a
turn plays only on the device that started it) and design_1125's asks-in-chat.
Contradicts no EMPHATIC rule.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| PV1 | Each message an agent sends the person during a turn (send_message_to_user) is spoken the moment it is sent, its own clip under the send's own id, on the device that started the turn; the turn's reply speaks only what was not already said; a turn's clips play in order on the desktop and the phone. *"regardless of cause a text reaching the tablet shd also get the audio delivered as and when it was fanned out isnt?"* `[owner 2026-11-24]`; after a demo turn from the phone whose questions were shown and never heard: *"only final reply is ever spoke wtf we have send user to message as a tool , why are they not spoken when did we regress"* [sic: the steward's keystrokes] `[owner 2026-11-27]`. | asks-in-chat / device used | **WRITTEN, tests pending** | HARTOS `core/peer_link/crossbar_publish.py` (`turn_voice` = the one voicing decision, `_speak_send` after each publish, `turn_speech_text` leaves out what was spoken, `voiced` on the pushed message), `hart_intelligence_entry.py` (/chat keeps the turn's voice on the thread; `_chat_reply` decides by `turn_voice`; sends spoken with `llm_rewrite=False`), test `tests/unit/test_every_message_of_a_turn_is_spoken.py`. Nunba `services/ttsClipPlayer.js` (one turn's clips queue, a newer turn replaces), `pages/Demopage.js` (a `voiced` message is left to its clip), tests `ttsClipPlayerPlaysOneTurnInOrder.test.js`, `demopageTextOnlyVoiceOnTheDeviceUsed.test.js`. Android already queues and gates by the exact id (cointinue, AbstractChatActivity.java:7079, ChatBubble.java:121-127/326-337). |

## 2026-11-28 - A smooth conversation: one turn at a time, and say what you will do first

Refines PV1 (each send spoken as it is sent) and the open-mic rule (no wake word,
addressee from context, owner 11-24).  Contradicts no EMPHATIC rule.

| # | Captured intent (verbatim quote) | Item | Status | Evidence |
|---|---|---|---|---|
| SC1 | One turn at a time per agent conversation: a person's message that finds it busy is kept and read with every message kept meanwhile in ONE turn once it is free (no "send it again"); an open-mic final heard while busy is kept only when the agent has a question open to the person and judged when its turn runs, else recorded heard and judged once when free; a judge that cannot answer is no verdict, never "addressed". A turn that is still alive is never pushed aside: past the foreground bound the person is told once, plainly, that the agent is still working on the earlier message, and the wait goes on. A message sent while busy joins the running turn's next round when it can; whatever is left is read when that turn ends, started by the turn as it leaves, with no thread waiting to read it (D4, HARTOS 56aaedd34, owner 2026-12-01: "do not keep a seperate server keep"). The kept words are read by replaying them through /chat exactly as they came in (same headers, same address), so every gate checks them again; if a gate refuses, the person is told why in the gate's own words (sign in again, too long, too many at once, busy), never silence. The agent says what it will do before slow work, in its own words, from its own first round (no second writer of its words). *"TTS English audio is not freindly enough, so it shd talk before doing the actual work on what it gonna do to the user rather than leaving the user at search of what is happening."* / *"and it should be natural enough for a smooth conversation"* / *"for a normal adult to begin with , if it's not smooth enough then it will be imposssible for the ai to respond to a kid and create engagememnt"* / *"100& robust speech therapy is wat I want"* [sic: the steward's keystrokes] `[owner 2026-11-28]`. Measured that night: about 20 open-mic turns of one conversation ran side by side on the one-slot 4B (8K-token re-read per call), 18 of 18 let in by a judge that timed out, mostly TV and decode loops; "Thank you." waited 10 minutes. | PV1 / open mic | **WRITTEN, tests pending (say-first: measure after one-turn lands)** | HARTOS `hart_intelligence_entry.py` (`_admit_chat_turn`, `_read_kept_messages`, `_kept_final_is_for_the_agent`, `_judge_heard_words_again`), `hartos/helper.py` (`admit_turn`, `leave_admitted_turn`), `hartos/lifecycle_hooks.py` (`conversation_open_question`), `integrations/audio/addressee.py` (`open_question`, a failed judge is unknown), `core/agent_tools.py` (`held_for_another_turn_reply(kept=)`, `still_answering_an_earlier_message_reply`, `kept_messages_not_read_reply`); the admission mark is kept per request (`request.environ`), released in `chat()`'s finally with the request teardown as a second net; Nunba `routes/chatbot_routes.py` (`_chat_turn` late copy). Tests `tests/unit/test_a_message_sent_while_the_agent_is_busy_is_read.py`, `tests/unit/test_open_mic_turn_addressee.py`, Nunba `tests/test_a_resent_turn_holds_one_thread.py`. Reviews: hartos-17 (11-26, turn_exclusive v2), hartos-91 (11-28, rv_303 rounds 1-6, READ-APPROVED). |
