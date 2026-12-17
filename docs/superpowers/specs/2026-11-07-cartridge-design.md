# Cartridge: design

Status: approved in brainstorming on 2026-11-07; §8 (artwork) amended 2026-11-08. This is
the source of truth for the implementation plan. A decision here changes only by editing
this file in a reviewed PR.

Cartridge is a self-hosted web app. It shows a game library as a box-art grid that you can
filter by system and search. Picking a game launches it on a device you choose explicitly.
v1 drives MiSTer FPGA devices through Zaparoo Core. The launch backend is a pluggable
`LaunchTarget`; a Batocera machine running Zaparoo Core is driven by the same `ZaparooTarget`
(`platform: batocera`, §11) without reshaping the app.

---

## 1. Intent and success criteria

**Who uses it**
- Anyone on the home LAN, with no login: they browse, launch, return to menu, and star
  favorites.
- People the owner allows through Cloudflare Access, from outside the house: they browse
  only. They can never launch or control a device.

**Success looks like**
1. From a phone on the LAN, you can find a game by system or search and launch it on a
   chosen MiSTer in about three taps. The device you are launching on is always visible.
2. The same UI works on a TV browser with a D-pad or arrow keys alone.
3. Each device card shows whether it is online and what it is playing. A launch onto a busy
   device asks before replacing the running game.
4. From outside the house, behind Access, you see the same catalog read-only.
5. Nothing in the browser ever sees a ROM filesystem path, and no request can choose a device
   that isn't in config.
6. Strict typing, linting and tests run in CI. Everything is built and tested against
   fixtures and a simulated Zaparoo, with no hardware.

**Generic by design.** No personal names, hostnames or domains appear in code, docs, examples
or tests. Examples use `example.com` and device names like `family-room` and `office`.

---

## 2. Decisions (brainstorming, 2026-11-06 → 07)

| # | Question | Decision |
|---|---|---|
| D1 | Who launches | Anyone on the LAN, no login. Remote access is read-only |
| D2 | Remote view audience | Behind Cloudflare Access (allowed emails), and the app verifies the Access JWT itself |
| D3 | Launch onto a busy device | Confirm first: the sheet names the running game and warns that unsaved progress will be lost. A separate **Return to menu** also confirms |
| D4 | Favorites / recent / last launched | All three. Favorites are household-wide, in SQLite. Recently played comes from each device's own Zaparoo `media.history`. Each device card shows its last launch |
| D5 | MQTT / Home Assistant | None from Cartridge. Play tracking is `mcp-server-misterfpga track` (and Batocera's playtracker later). The README says so. Amended 2026-12-17: the one outbound call is an optional per-device pre-launch webhook (§7.3, §9.9), off by default, so the owner's own automation can switch the TV first; Cartridge still knows nothing about TVs, receivers or hubs |
| D6 | Name / host | **Cartridge**. Repo `SDNick484/cartridge`; deployed at `games.<owner domain>` |
| D7 | Catalog source | Each device's Zaparoo index, read through the API. The app does not scan the share |
| D8 | Artwork (amended 2026-11-08) | **The scraped share is the source of truth.** The owner scrapes the ROM share once, outside Cartridge, with a hash-matching scraper. Cartridge reads that art through its optional read-only share reader and through Zaparoo `media.image`, then falls back to libretro-thumbnails, then to a generated tile. Fallback art is upgraded when share art appears. Everything is cached locally. Cartridge holds no scraper credentials |
| D9 | Stack | Async Python (Starlette + uvicorn), SQLite, plain-JS SPA, SSE. Two listeners in one process |
| D10 | Shared code | Promote the Zaparoo client (and Access verification) into `mcp-server-shared`. Cartridge starts with local copies until those PRs merge |
| D11 | Batocera later | `LaunchTarget` Protocol now. The cabinet most likely uses the same `ZaparooTarget` with `platform: batocera`; an `EmulationStationTarget` is the fallback. Done (issue #15): `platform: batocera` through `ZaparooTarget`, identity per §6.2; the fallback is not built |

---

## 3. Zaparoo facts this design depends on

These come from the Zaparoo Core API docs, read 2026-11-06, and from
`mcp-server-misterfpga`, which verified them against Core's source. Anything not yet
confirmed on hardware is an `Assumption` (§13).

- **Transport.** JSON-RPC 2.0 over WebSocket at `ws://<host>:7497/api/v0.1`. String ids;
  the text `ping` gets the reply `pong`. There is also an unauthenticated HTTP `/health`
  that returns `starting|ready|failed`.
- **Launch is `run`.** `launch` is a deprecated alias with identical params; Cartridge only
  ever sends `run`.
  - `run` takes ZapScript `text` (≤ 8192 bytes) and never sets `unsafe`.
  - It waits for the launch to finish (a 30 s server timeout) and returns `null`, or an
    error whose `data.category` is one of `media_not_found`, `blocked`, `timeout`,
    `launch_repair` (with `data.reason`) or `busy`.
- **No path or mediaId launch.** The ZapScript for a game comes from
  `media.meta {mediaId}` → `media.zapScript`, which Core builds itself. Cartridge never
  builds ZapScript from a path.
- **`mediaId` is local.** It is a row id in one device's database and changes after a
  reindex. It is never a Cartridge game id.
- **Catalog and availability.**
  - `media.search`: cursor-paginated (`maxResults` ≤ 1000, `pagination.nextCursor`),
    filterable by `systems`. A result row carries `mediaId`, `name`, `path`, a nested
    `system` object (`system.id`, never a flat `systemId`), and `relativePath` except on
    arcade subsystem rows (§7.1); it also carries `titleId`, `zapScript`, `hasCover` and
    `tags`. Core 2.25.0 on a MiSTer, seen on hardware, 2026-12-16.
  - `tags` is a list of `{"type", "tag", "label"?}`. Types seen over 7011 rows: `genre` 14819,
    `players` 14626, `input` 10139, `year` 6839, `developer` 6836, `region` 6800, `arcadeboard`
    4369, `publisher` 4328 (same device and date). Shapes seen: `{"type": "players", "tag": "2"}`,
    `{"type": "players", "tag": "simultaneous"}`, `{"type": "genre", "tag": "shmup:v"}`,
    `{"type": "developer", "tag": "capcom", "label": "Capcom"}`. The form of `year` and
    `arcadeboard` values was not recorded (ASSUMPTION Z-TAGS).
  - `media.meta` adds `title.properties["property:description"]` and `availableImageTypes`
    (`boxart`, `screenshot`, `titleshot`), which `media.image` serves by `imageTypes`
    (ASSUMPTION Z-META-ABOUT, Z-IMAGE-TYPES).
  - `systems {all: true}`: includes systems whose launcher (core) is unavailable, with
    `mediaCount`.
  - `launchers`.
- **`media.image`** takes `mediaId` (or `system` + `path`), `imageTypes`, `maxSize`, and
  `delivery: inline`. It returns base64 `data` and a `contentType` (usually WebP).
- **Built-in scrapers** are only `gamelist.xml`, `media-folder` and `mister-docs`. Core has
  no online artwork source, so on a fresh share `media.image` often has nothing to give.
  A share scraped into ES-style `gamelist.xml` plus image folders is exactly what those
  scrapers read, which is why §8 makes the scraped share the primary art source.
- **History, active media and stop.**
  - `media.history {limit ≤ 100, distinctMedia, cursor}` returns entries with `systemId`,
    `mediaPath`, `mediaName`, `startedAt`, `endedAt`, `playTime` and an optional `mediaId`,
    and a `pagination` object (`hasNextPage`, `pageSize`, and `nextCursor` to pass back as
    `cursor`: `Z-HISTORY-PAGES`). Without `distinctMedia` every session is listed, so a game
    played twice appears twice. A session still running has no `endedAt`
    (`Z-HISTORY-RUNNING`).
  - `media.active` returns the active media or `null`.
  - `stop` returns a MiSTer to its menu.
  - The notifications `media.started`, `media.stopped` and `media.indexing` are pushed.
- **Access tiers.**
  - Localhost has full access.
  - Remote clients need pairing (PAKE, P-256, a 6-digit PIN on the device, then
    AES-256-GCM sessions) when `encryption = true`.
  - Unpaired "legacy" plaintext clients are still admitted on MiSTer and Batocera (also
    MiSTeX, LibreELEC and ReplayOS), and MiSTer sets no encryption default. v1 uses legacy
    access.
  - A configured static API key makes Core refuse every key-less client, the Zaparoo phone
    app included, so Cartridge never uses one.
  - An "encryption required" rejection is the JSON-RPC error `-32002`.
- **Batocera.** From Zaparoo's Batocera platform pages, read 2026-12-17; nothing here has been
  seen on a Batocera machine yet (§13, the `Z-BATO-*` assumptions).
  - Core installs from Batocera's Content Downloader (or `zaparoo -install` over SSH) and runs as
    `zaparoo_service`.
  - Games live in `/userdata/roms/<folder>/`. Batocera's folders map onto Zaparoo's system ids,
    which are the MiSTer ones: `snes` is `SNES`, `megadrive` is `Genesis`, `nes` is `NES`, and
    `arcade`, `mame`, `fbneo` and a few more are all `Arcade`.
  - EmulationStation is the launcher Core drives. `run` and `stop` are the same calls as on a
    MiSTer; `stop` should close the emulator and return to EmulationStation.

---

## 4. Architecture

```
                 LAN (phones, TV browsers)                    Internet
                          │                                       │
                          ▼                                       ▼
   ┌───────────── cartridge (one process, CT on Proxmox) ────────────────────┐
   │  LAN app  :8770 (bind configurable)      Remote app :8771 (cloudflared)  │
   │  ├ browse + favorites + launch/menu      ├ browse only (no write routes) │
   │  └ Host/Origin/CSRF guards, refuses      └ Access JWT required on every  │
   │    proxied requests                        request (fails closed)        │
   │                    \                      /                              │
   │                     ▼                    ▼                               │
   │   core: Catalog (SQLite) · ArtCache · DeviceRegistry · EventHub (SSE)    │
   │                             │                                            │
   │                 LaunchTarget (Protocol)                                  │
   │                 └ ZaparooTarget × N  (one WebSocket each)                │
   └─────────────────────────────┼────────────────────────────────────────────┘
                                 ▼
                 Zaparoo Core on each MiSTer or Batocera machine (ws :7497)
                 ROMs on a shared SMB/CIFS mount, indexed by each Core
```

**One process, two ASGI apps.** Both apps share one core: database, targets, art cache
and event hub. uvicorn serves them on two sockets from a single event loop.
- The **remote app is built from a route table that has no write routes at all**.
  Read-only remotely is a structural fact, not a header check.
- A test asserts that every write path returns 404 on the remote app.

**Why async, not Matinee's Flask.**
- Each device needs a long-lived WebSocket with push notifications: now-playing, online
  status, indexing.
- Every browser needs a live SSE stream.
- Bridging a background asyncio loop into sync Flask workers is the fragile part. A single
  async process avoids it.
- Matinee's conventions still apply: SQLite, a plain-JS SPA with no build step, a phone-first
  grid with at least 3 columns at 412 px, OpenRC on Alpine, and settings in
  `/etc/conf.d/cartridge`.

---

## 5. Components (`src/cartridge/`)

Each unit has one job and is testable alone.

| Module | Responsibility | Depends on |
|---|---|---|
| `config.py` | Load `/etc/conf.d/cartridge` env + `devices.yaml`; validate; problems as sentences. Frozen dataclasses | PyYAML |
| `ids.py` | Game id derivation and validation (§6.2) | stdlib |
| `variants.py` | Versions of a game: group key, primary-member order, variant labels (§6.2). Pure | stdlib |
| `db.py` | SQLite schema, migrations (`PRAGMA user_version`), typed query functions; WAL; FTS5 | sqlite3 |
| `targets/base.py` | `LaunchTarget` Protocol, `DeviceStatus`, `CatalogEntry`, `HistoryEntry`, `TargetRef`, `LaunchError` hierarchy | — |
| `targets/zaparoo.py` | `ZaparooTarget`: implements the Protocol over `zaparoo_client` | `zaparoo_client` |
| `zaparoo_client.py` | WebSocket JSON-RPC client: ids, reconnect/backoff, ping, notifications, **`ALLOWED_METHODS`**, transport seam (`legacy` now, `paired` later). Local copy pending the shared promotion (§11) | aiohttp |
| `registry.py` | `DeviceRegistry`: config → targets; lookup by name only; status snapshot; per-device locks and rate limits | targets, `ratelimit` |
| `catalog.py` | Sync each device's index into SQLite, with each row's tag metadata; regroup versions (§6.2); availability; history ingest; queries for the API, facets, and a game's About (§10) | db, registry, variants |
| `art.py` | Artwork chain and ranks, local cache, upgrades after sync, versioned art URLs, placeholder tiles, fetch rate limit (§8); screenshots and title shots under their own kind (§8.5) | db, registry, gamelist, httpx |
| `gamelist.py` | Read-only share reader: parses ES-style `gamelist.xml` under `ART_SHARE_DIR` and returns contained, size-capped, sniffed image bytes (§8.2) | defusedxml |
| `launch.py` | The launch/return-to-menu flow and its validation order (§7) | catalog, registry |
| `hook.py` | `HookSender`: the optional pre-launch webhook POST, its outcome, and keeping its URL out of logs (§7.3, §9.9) | httpx, `logsafe` |
| `icons.py` | System icons: the id-to-file table for the bundled drawings, the generic fallback, and the optional custom-icon folder (§10) | stdlib |
| `events.py` | `EventHub`: fan-out of device/now-playing/sync events to SSE clients | — |
| `web/lan.py`, `web/remote.py`, `web/common.py` | Starlette apps, route tables, DTOs, guards (§9) | everything above |
| `access.py` | Cloudflare Access JWT verification (ASGI middleware). Local copy pending the shared promotion | pyjwt[crypto] |
| `logsafe.py`, `tasks.py`, `ratelimit.py` | From `mcp-server-shared` via `scripts/sync_shared.py` + `shared.lock`; **never edited here** | — |
| `cli.py` | `serve` (default), `check` (config + reach each device + share mount), `sync`, `art-refresh`, `simulate` | — |
| `__main__.py` | `python -m cartridge`, the way the service starts (§14): never the console script | cli |
| `release.py` | The running commit: `COMMIT` beside the venv (`sys.prefix`), for the LAN `/healthz` (§9.5) | stdlib |
| `sim/` | `FakeZaparoo` (aiohttp server speaking real JSON-RPC), fixtures, `Simulation` harness; used by tests **and** `cartridge simulate` | aiohttp |
| `sim/hook_receiver.py` | `HookReceiver`: a local pre-launch hook receiver for `cartridge simulate --pre-launch-hook`, printing each event | aiohttp |
| `static/` | `index.html`, ES-module JS (`app.js`, `api.js`, `grid.js`, `devices.js`, `focus.js`), `style.css`, bundled font | — |

### 5.1 `LaunchTarget` Protocol

```python
class LaunchTarget(Protocol):
    name: str                      # config key, e.g. "family-room"
    model: str                     # free text from config, e.g. "MiSTer Pi"
    platform: Literal["mister", "batocera"]

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    def status(self) -> DeviceStatus: ...                 # online, error sentence, version, now_playing
    def subscribe(self, listener: Callable[[TargetEvent], None]) -> None: ...

    async def systems(self) -> list[SystemAvailability]: ...
    def catalog(self) -> AsyncIterator[CatalogEntry]: ...  # system_id, title, rel_path, abs_path, ref, meta
    async def artwork(self, ref: TargetRef, max_size: int) -> Image | None: ...
    async def about(self, ref: TargetRef) -> MediaAbout | None: ...  # description, picture kinds (§10)
    async def image(self, ref: TargetRef, kind: str, max_size: int) -> Image | None: ...  # §8.5
    async def history(self, limit: int) -> list[HistoryEntry]: ...

    async def launch(self, ref: TargetRef) -> None: ...   # raises LaunchError subclasses
    async def return_to_menu(self) -> None: ...
```

- `TargetRef` is opaque to everything except the target that issued it. For Zaparoo it
  wraps a `mediaId`; an ES target would wrap its own game id.
- `ZaparooTarget` serves both platforms with the same calls. `platform` changes only wording
  (the setup hint names the README's MiSTer or Batocera section, and a `launch_repair` asks
  for the missing "core" or "emulator") and, through config, the default `strip_prefixes`
  (§6.1). Nothing in the target assumes MiSTer paths.
- `abs_path` and `TargetRef` live only in `device_media` and never leave the server.

---

## 6. Data

### 6.1 Device config (`/etc/cartridge/devices.yaml`, user-editable)

```yaml
devices:
  - name: family-room          # [a-z0-9-]{1,32}; the id used in URLs and the selector
    label: Family Room          # shown in the UI
    model: SuperStation One     # free text, shown in the UI
    platform: mister            # mister (default) | batocera
    transport: zaparoo
    host: 192.0.2.10
    port: 7497                  # default 7497
    auth: legacy                # legacy (v1) | paired (later; key file under state dir)
    pre_launch:                 # optional (§7.3, §9.9)
      url: https://hub.example.com/api/webhook/abc123   # http or https only
      wait_seconds: 0           # 0 to 30: pause after the hook answers, before the game starts
      on_failure: continue      # continue | abort
    include_systems: []         # optional; system ids to re-admit (see 7.1), e.g. [Script]
  - name: office
    label: Office
    model: MiSTer Pi
    platform: mister
    transport: zaparoo
    host: 192.0.2.11
  - name: game-room
    label: Game Room
    model: Batocera PC
    platform: batocera
    transport: zaparoo
    host: 192.0.2.12
    strip_prefixes: [/userdata/roms]   # the default for batocera when the key is absent
```

- Validation runs at startup: names must be unique and match the pattern, the host must be
  an IP or hostname, and the port 1–65535. `platform` is `mister` or `batocera`; both need
  `transport: zaparoo`.
- `pre_launch` is optional. When present, `url` is required and is an `http` or `https` URL
  with a valid host, `wait_seconds` is a number from 0 to 30 (default 0), `on_failure` is
  `continue` (default) or `abort`, and no other keys are allowed. A bad block makes the
  device misconfigured like any other bad field, so a hook meant to abort can never be
  skipped silently. No sentence quotes the URL or any value of the block (§9.9).
- `strip_prefixes` defaults to `[/userdata/roms]` for `platform: batocera` and to none for
  `mister`. An explicit list, empty included, is used as given.
- A bad device entry is reported by `check` and on the device card ("misconfigured: …").
  It doesn't stop the other devices from working.
- `include_systems` is optional: a list of non-blank strings, anything else is an error
  sentence on the device's card. Ids that the device doesn't have are fine.
- The device list comes only from this file, never from a request.

### 6.2 Game identity

- `game_id = base32(sha256(system_id + "\0" + rel_path)[:10])`. That's 16 lowercase
  characters, validated with `^[a-z2-7]{16}$`.
- `system_id` is Zaparoo's system id, the same on every platform.
- `rel_path` is the path relative to that system's games folder, normalized: forward
  slashes, NFC Unicode, no leading slash.
- **ASSUMPTION C-RELPATH:** Core's `relativePath` (from `media.meta`, or from search
  results if they carry it) is `<system id>/<path inside the system folder>`, and
  identical on two devices that mount the same share. The first segment is the Zaparoo
  system id even when the folder on disk is named differently (`Arcade/x.mra` for a file
  under `_Arcade`).
  - Cartridge drops that leading segment when it equals the row's own system id, so
    `rel_path` is system-relative as above. A `relativePath` without the prefix, or with
    another system's id first, is kept as it is.
  - The per-device config key `strip_prefixes` (a list of absolute prefixes) derives
    `rel_path` from the absolute path instead, and gives the same result.
  - Dropping the prefix changed every game id once, when this rule was introduced: a
    library synced before it gets new ids on its next sync, which orphans favorites. v1
    had one install, so there is no migration.
  - Either way, the same ROM must hash to the same id on both MiSTers. A fixture test pins
    this.
- **Across platforms (MiSTer and Batocera).** A game on both machines is one game when it has
  the same system id and the same path inside its system folder.
  - `system_id` is the row's Zaparoo system id on both platforms (ASSUMPTION Z-BATO-SYSTEMS).
    Batocera's folder names (`megadrive`) never enter identity.
  - On a MiSTer, `rel_path` comes from `relativePath` as above. On Batocera it comes from the
    absolute path with `strip_prefixes: [/userdata/roms]` (the default for the platform):
    the prefix and then the system folder are dropped, so `/userdata/roms/megadrive/Sonic.md`
    and a MiSTer's `Genesis/Sonic.md` both give `(Genesis, Sonic.md)`. Cartridge doesn't
    rely on what Batocera's `relativePath` holds (ASSUMPTION Z-BATO-SEARCH).
  - The same game at different sub-paths is two games: `Genesis/Shmups/x.md` on one machine
    and `megadrive/x.md` on the other, a file inside a `.zip` on one and the `.zip` on the
    other, and arcade sets (a MiSTer `.mra` against a Batocera `.zip`). Each is available only
    where it is. The README says to lay the folders out alike.
  - Two folders of one Batocera system holding the same file name (`mame/x.zip`,
    `fbneo/x.zip`) are one game on that device; the row listed last is the one launched.
  - A fixture test with one simulated MiSTer and one simulated Batocera device pins this.

**Versions of a game.** A game id still names one file: launch, favorites, history,
artwork and `device_media` all work per id. Grouping is a layer above it, because one game
often has several files (measured on one MiSTer: about 2,480 of 6,060 entries repeat a
title, mostly arcade alternates under `_alternatives`, then the same ROM in two folders,
multi-disc games and regional variants). `variants.py` holds the rules; they read only the
title and the system-relative `rel_path`, so a re-sync of the same files places them the
same way.

- **Group.** `group_key = base32(sha256(system_id + "\0" + group_title)[:10])`, where
  `group_title` is the title with any `(...)` or `[...]` part removed, case folded,
  accents dropped and spaces collapsed. Zaparoo's `name` already drops the file name's tags,
  so "Raiden II (US, set 1).mra" and its 40 alternates share one group. Leading articles
  are kept ("The Same" and "Same" are two games). A group never spans systems.
- **Variant label.** What the file name says beside the title: each comma-separated part of
  every `(...)` and `[...]` in the last path segment (minus its extension), joined with
  ", ". `Chrono Cross (USA) (Disc 2).chd` gives `USA, Disc 2`. A name with no brackets gives
  what follows the title, if the name starts with it. Only the file name is read, so a label
  never carries a folder or a path. Within a group, the parts every offered member shares are
  dropped (`Disc 1`, `Disc 2`), unless that would leave one member's label empty; a member
  whose name says nothing is labelled with its title. The row's `tags` are not used: the
  file name carried every distinction measured, and the tag values are unverified.
- **Order and primary member.** Members are ordered by: not under an `_alternatives` path
  segment; lowest disc number (`Disc N`, none counts as 0); preferred region (USA, then
  World, then Europe, then Japan, then anything; read from the first word of each label
  part, so `US, set 1` and `Europe 000620` count); shortest `rel_path`; then `rel_path`
  order. The first offered member is the **primary member**: the group's tile.
- **Offered members.** The members present on some device (all of them when none is), minus
  any whose own label equals a better-placed member's label: the same file reachable in two
  folders collapses to the first. Members not offered are still games (their ids launch and
  star like any other) but no tile or picker shows them.

### 6.3 SQLite schema (`/var/lib/cartridge/cartridge.db`)

```
systems(id PK, name, manufacturer, release_date)
games(id PK, system_id → systems, title, sort_title, first_seen, updated_at,
      group_key, variant_label, variant_rank NULL, is_primary,   -- §6.2; set by regroup
      year NULL, players NULL, developer NULL)                   -- from tags, §7.1
game_tags(game_id → games, kind, value, label, PK(game_id, kind, value))   -- kind: genre | board
game_about(game_id PK → games, description NULL, image_types, fetched_at)  -- what media.meta said, §10
games_fts  -- FTS5(title) content=games
device_systems(device, system_id, available INT, media_count INT, synced_at, PK(device, system_id))
device_media(device, game_id → games, media_ref TEXT, abs_path TEXT, present INT,
             synced_at, has_cover INT NULL, PK(device, game_id))   -- server-only columns; has_cover: §8.1
favorites(game_id PK → games, added_at)
ratings(game_id PK → games, half_stars INT 1..10, rated_at)   -- §10: a tile's rating, stored on one version
history(device, started_at, game_id NULL, system_id, media_name, play_time,
        ingested_at, ended_at NULL, PK(device, started_at))  -- one row per session, from media.history
launches(id PK, device, game_id, requested_at, outcome, detail)   -- Cartridge's own log
art(game_id PK, source, rank, file, content_type, etag, status, fetched_at, retry_after)
                                                -- source: share|zaparoo|libretro|none (§8.1)
                                                -- or upload (§8.4): file relative to uploads/
sync_runs(id PK, device, started_at, finished_at, status, seen, added, missing, error)
settings(key PK, value, changed_at)             -- what a person chose in the browser; value is JSON
```

- **Games are never deleted.** A game not seen on a device in the latest sync gets
  `present = 0` there. A game present nowhere is hidden unless "show unavailable" is on.
- "Last launched" on a device card is the newest `launches` row with outcome `ok`.
- `history` holds every session of every device (migration 4 added `ended_at` and an index on
  `game_id`). `ended_at` is NULL while a session runs, and for a row cached before the
  migration until its next ingest. `game_id` is NULL for a session no catalog game matched; it
  keeps its `system_id` and `media_name`. Stats group sessions per tile: the game's
  `group_key`, or `x:<system>|<lowercased name>` for an unmatched one.
- Migration 5 added `year`, `players` and `developer` to `games`, and `game_tags` and
  `game_about`, all empty until the next sync (and the next sheet opened). `players` is the most
  players a row names; `game_tags` holds each top-level genre and each arcade board with its label.
  A field a row is silent on keeps what another device's row said, so a device that sends no tags
  never erases them; a kind of tag a row has (its genres, its boards) replaces that kind.
- Migration 6 added `settings`: one row per setting a person changes from the browser, `value`
  as JSON and `changed_at` as the time of the write. Today the one key is `ribbon`, a JSON list
  of system ids in ribbon order (§10). A row that is not there means the setting was never
  chosen, and the default applies; the table is empty on a new or upgraded install. A value
  that does not decode, or is not a list of text, counts as not chosen.
- Migration 7 added `ratings`: the household's rating of a game as a whole number of half stars,
  1 to 10 (a `CHECK` refuses anything else), and the time it was set; the table is empty on a new
  or upgraded install. **A rating belongs to the tile (§6.2), not to a version.** It is stored
  against the version it was set from, keyed by game id because ids are stable across syncs and
  group keys are not guaranteed to be. Setting a rating removes any rating on the tile's other
  versions in the same transaction, so a tile never has two, and clearing one by any version
  clears the tile's. If a regroup later brings two rated versions into one tile, the one set last
  keeps its rating and the older row is removed (ties go to the later id; `set_grouping` does it
  in the regroup's own transaction). A game missing from every device keeps its rating, so it is
  there again when the game is: games are never deleted. Ratings are household-wide, like
  favorites.
- `variant_rank` is a member's place among its group's offered members (0 is the primary,
  and `is_primary` mirrors it); NULL means not offered. Migration 2 added the four columns
  and made every existing game a group of its own (`group_key = id`), and so does inserting
  a new game; the regroup in the same sync, or at startup, places it. The grid, search,
  favorites filter, paging and system counts all count groups: one row per group, its
  primary, when any offered member passes every filter.

---

## 7. Flows

### 7.1 Catalog sync (per device)

- **When it runs:** at startup (after the first connection), every 6 h, when Core's
  `media.indexing` notification reports completion (ASSUMPTION Z-INDEXING), and on
  **Sync now** (LAN only).
- **One run per device at a time.** A request while one is running joins the running one.
- Steps:
  1. `systems {all: true}` → upsert `systems` and `device_systems.available`. A system is
     available if its launcher exists, even when its media count is 0.
  2. Page `media.search {systems: [s], maxResults: 500, cursor}` per system until done.
     - Not every indexed system is a game system. A system in the exclusion list
       (`EXCLUDED_SYSTEMS` in `targets/zaparoo.py`, default `Script`: MiSTer shell scripts under
       `/media/fat/Scripts/`) is skipped before any `media.search` for it, unless the device's
       `include_systems` names it. Ids compare without regard to case. Rows already synced from a
       system that has since become excluded are not seen in the run, so step 3 marks them
       `present = 0` (nothing is deleted by hand). `launch` applies the same rule (7.3): a stored
       ref for an excluded system is refused. Reason: section 9.
     - If results don't carry `relativePath`, batch `media.meta {items: [...≤100]}`
       (ASSUMPTION Z-SEARCH-FIELDS).
     - A row's system is `system.id`, else `systemId`.
     - Twelve arcade subsystems (CPS1, CPS2, ...) return rows with no `relativePath`, in
       `media.search` and in `media.meta`. Each has a `path` under the arcade folder that is
       also indexed under `Arcade`, where it has a `relativePath`: a second listing of the
       same file, not a missing game. A row with no usable relative path whose `path` was
       yielded under another system in the same run is an alias. It is not synced, not
       counted as skipped, and one INFO line gives the alias count. The decision is made
       after every system has been read, because systems come in Core's order. Their
       games stay under `Arcade`; the subsystems are not separate systems in the UI.
     - Any other row with no usable relative path is skipped with one warning, and a run
       where nothing was usable fails.
     - Each row's `tags` become the game's metadata (`parse_tags` in `targets/zaparoo.py`,
       ASSUMPTION Z-TAGS), with no device call beyond the search: `year` (the first four-digit
       year from 1940 to 2100), `players` (the largest numeric `players` tag; words such as
       `simultaneous` are ignored), `developer` (the first, by its label), each top-level `genre`
       (`shmup:v` counts as `shmup`, labelled by a top-level tag's own label, else the value made
       readable) and each `arcadeboard` (its value, labelled by its label). A value or label longer
       than 64 characters, or with a control character, `/` or `\`, is dropped, so none can carry a
       path. Unknown types and rows with no `tags` (Batocera may send none) are harmless.
     - Upsert `games` (and its metadata, §6.3) and `device_media`.
  3. Mark everything on this device not seen in this run `present = 0`.
  4. **Regroup** (§6.2) in the same transaction: place every game in the catalog, not just
     this device's, because a group can span devices and presence anywhere decides which
     members are offered. Only rows whose placement changed are written. The catalog also
     regroups once when it starts, so a database migrated from before grouping is grouped
     while every device is offline.
  5. Write `sync_runs`. Push `sync.finished` on the EventHub.
- Cartridge never calls `media.generate`; reindexing is done on the device.
- If no device has synced yet, the UI explains how to index (README link). If the latest
  run failed, the device card shows the error sentence and the last good time.

### 7.2 History and now-playing

- **Now playing.**
  - `media.active` on connect, then `media.started` / `media.stopped` notifications.
  - It's resolved to a `game_id` through `device_media.abs_path` (Zaparoo's
    `mediaPath` matches the indexed path, ASSUMPTION Z-HISTORY-PATH).
  - If it can't be resolved, the device card shows `mediaName` without a link.
- **History.**
  - `media.history {limit: 100}`, without `distinctMedia`, on connect and after each
    `media.stopped`: every session is upserted into `history` (key: device and start time),
    so a repeat session of a game is its own row. Reading goes newest first, page by page
    (`cursor`), and stops at the first page whose sessions are all stored as they stand, or
    after 20 pages. A session that was still running when read is stored with no `ended_at`
    and updated on a later ingest (the same start time), so it is never counted twice.
  - A session is matched to a game as a now-playing one is: its `mediaPath` through
    `device_media.abs_path`, which is the same for MiSTer and Batocera. One that doesn't
    match keeps its name and system and still counts in the stats.
  - **Recently played** merges every device's history newest first, tagged by device, one
    entry per game per device (its newest session). It includes games started from the
    MiSTer menu or an NFC card.
  - An offline device's history is served from the cache with its "as of" time.

### 7.3 Launch

Request: `POST /api/launch {device, game, replace: bool, request_id: uuid}`. LAN app only.
`game` is the id of one file: the version picked on the sheet (§10), which need not be its
group's primary member. There is no separate route for versions, and the checks below are
the same for every member (check 4 and 5 look at that member, not the group).

Validation happens in this order, and nothing reaches a device until every check passes. A
test asserts that the fake recorded zero calls for each rejection.

| # | Check | Failure → HTTP, `code` |
|---|---|---|
| 1 | Guards (§9): Host, Origin, `X-Cartridge: 1`, JSON body schema | 400/403 `bad_request` |
| 2 | `device` is a configured name | 404 `unknown_device` |
| 3 | `game` matches the id pattern and exists | 404 `unknown_game` |
| 4 | Game present on that device (`device_media.present`) | 409 `not_on_device` |
| 5 | Its system is available on that device | 409 `core_missing` |
| 6 | Device online | 503 `offline` |
| 7 | Rate limit (per device: burst 4, 1 per 15 s, shared bucket with return-to-menu) | 429 `rate_limited` (+ `Retry-After`) |
| 8 | `request_id` seen in the last 60 s → return the first result (double tap) | — |
| 9 | Per-device launch lock (one launch/stop in flight) | 409 `busy_launching` |
| 10 | Device playing something and `replace` is false | 409 `playing` + `{now_playing}` |

Then:
0. **Pre-launch hook**, if the device has `pre_launch` (§6.1, §9.9). It fires here, once:
   after every check above passed and the rate-limit token is taken, under the launch lock,
   and before the first device call (so before `media.meta` and before the stop of a
   replacing launch). A rejected launch sends nothing: "zero device calls on rejection"
   extends to "and no hook". A double tap (check 8) returns the first result and sends
   nothing more. Return to menu and sync never send it.
   - `POST url` with `{"event": "pre_launch", "device": <name>, "label": <label>, "game":
     {"title", "system_id", "system_name"}}`: no path, ref, media id or host. A fixed
     `User-Agent: cartridge/<version>`, a 5 s total timeout, redirects not followed, no proxy
     from the environment, and the response body not read. Any 2xx is success.
   - On success, wait `wait_seconds`, then go on.
   - On failure (timeout, connection error, non-2xx including a redirect), with `continue`
     the launch goes ahead without the wait and the result carries `note`: "Started {title}
     on {label}, but the pre-launch hook did not answer.", which the UI shows as the toast.
     With `abort` the launch ends with 502 `hook_failed` ("{label}'s pre-launch hook did not
     answer, so {title} wasn't started; check what receives the hook, or set on_failure:
     continue.") and no device call. The token is not refunded (a request did go out), and a
     `launches` row records `hook_failed`.
1. Re-read `media.meta {mediaId}` and take `zapScript`.
   - If `isMissing` is true, return 410 `gone`: "the file is gone from this device; sync
     again".
   - If the media's system is excluded (§7.1) and the device doesn't list it in
     `include_systems`, return 409 `blocked` with a sentence that names `include_systems`,
     before `run` is sent. This covers a ref stored before the upgrade.
   - The stored `media_ref` goes stale when the device reindexes. If `media.meta` reports
     the id unknown, or returns a different `rel_path` than the one stored, Cartridge
     resyncs that device once and retries the lookup by `rel_path`. If the game is still
     missing after that, the result is 410 `gone`.
2. If replacing, call `stop` and wait for `media.stopped`, or for `media.active == null`
   within 5 s (ASSUMPTION Z-STOP-MENU).
3. Call `run {text: zapScript}` with a 35 s client timeout.
4. Map the outcome:

   | Outcome | Response |
   |---|---|
   | `media_not_found` | 410 `gone` |
   | `busy` | 409 `device_busy` |
   | `blocked` | 409 `blocked` (playtime limits etc.) |
   | `launch_repair` | 502 `launch_failed` + `reason` |
   | timeout | 504 `timeout` |
   | success | 200 `{device, game, started: true}`, plus `note` when the hook failed under `continue` |
5. Write a `launches` row for every outcome.

**UI side of 10.** The confirm sheet says "*{title}* is running on {label}. Replace it?
Unsaved progress will be lost." On confirm, the client resends with `replace: true`.

**Return to menu** (`POST /api/devices/{name}/menu`) follows checks 1, 2, 6, 7 and 9, then
calls `stop`. The UI always confirms first.

### 7.4 Surprise me

`GET /api/games/random` picks one game for the person to look at; it never launches.

- It takes the list's parameters (`system`, `q`, `favorites`, `played`, `device`, `only_device`,
  `show_unavailable`, `pinned`, `genre`, `players`, `decade`, `board`), parsed by the code `GET /api/games` uses, so a filter added to the
  list narrows the pick too. It returns one game in the list's shape (§10, with `variants`),
  or 404 `no_match` ("Nothing matches to pick from. Try another search or filter.") when
  nothing passes. An unconfigured `device` is 404 `unknown_device`, as in the list.
- The pick is uniform over the tiles the filter matches (one per group, §6.2), so a game
  with forty versions is no likelier than one with one. It is not weighted by play history
  or favorites. SQL counts the tiles and reads the one at a random index, so the catalog is
  never loaded.
- With a device named (and `only_device` not turned off), a tile is eligible only when an
  offered version is on that device **and** the device has the core for its system, so the
  pick can be played there. This is stricter than the list, which shows the other tiles dimmed.
- Read-only: both apps serve it, there are no device calls and no new write route, and the
  response carries nothing the list does not.

---

## 8. Artwork

**Principle: the share is the source of truth for artwork, and Cartridge does not scrape.**
- The owner scrapes the ROM share once, with a scraper that matches by file hash, using
  their own account (README "Artwork: scrape your share", §14). That puts ES-style
  `gamelist.xml` files and image folders next to the ROMs.
- Every consumer then reads the same files: Zaparoo Core's built-in `gamelist.xml` scraper
  (§3), a Batocera install that uses the share, and Cartridge.
- Each game is scraped once against the owner's quota, not once per app. Online sources in
  Cartridge only fill gaps.

**Cache and serving.**
- Cache directory: `/var/lib/cartridge/art/<aa>/<game_id>.<ext>`.
- Serve path: `/art/<game_id>`, keyed only by the validated id.
- API DTOs carry `art_url` on each game (its primary's) and each variant: `/art/<game_id>`,
  plus `?v=<version>` while the art is an uploaded cover (§8.4). The server uses `v` only as a
  cache key and always serves the current bytes, with an `ETag`. Automatic art is served with
  `Cache-Control: public, max-age=604800` (a recorded miss for an hour, a transient
  placeholder `no-cache`). An uploaded cover gets the long cache only at the URL whose `v`
  names it; at any other URL, plain `/art/<game_id>` above all, it is `no-cache`, so removing
  it never leaves it stuck in a browser. A new upload is a new URL, so the grid shows it at
  once instead of waiting out a browser cache.

**Fetching is lazy.** Art is fetched on first request, plus a background prefetch after a
sync, at concurrency 2.

### 8.1 Sources, ranks and upgrades

| Order | Source (`art.source`) | Rank | Notes |
|---|---|---|---|
| 1 | **Share reader** (`share`), only when `ART_SHARE_DIR` is set | 1 | Reads the scraped share directly from a read-only mount (§8.2). It is a cheap local read, it works while every device is offline, and it covers the case where `media.image` doesn't surface `gamelist.xml` art (ASSUMPTION Z-IMAGE-GAMELIST fails) |
| 2 | **Zaparoo** (`zaparoo`): `media.image {mediaId, imageTypes: ["boxart","cover"], maxSize: 512, delivery: "inline"}` from any online device that has the game | 1 | The primary path when no share mount is configured. Core picks up `gamelist.xml` and media folders when it builds its media database (ASSUMPTION Z-IMAGE-GAMELIST). Art scraped later appears only after the owner rebuilds that database in Core's UI, because Cartridge never sends `media.generate` (§9.3) |
| 3 | **libretro-thumbnails** (`libretro`): `https://thumbnails.libretro.com/<Playlist Name>/Named_Boxarts/<Name>.png` | 2 | `<Name>` is the ROM file stem with ``&*/:`<>?\|"`` replaced by `_` (ASSUMPTION L-THUMB-URL). The system → playlist-name map is a static table in `art.py`, covering only the systems in fixtures and the common MiSTer cores; unknown systems skip this source. One request per second, generic User-Agent `cartridge/<version>`, honor 429/`Retry-After`. Skipped when `ART_ONLINE=0` |
| 4 | **Generated tile** (`none`) | 3 | SVG rendered server-side: the title on the system's color. Never cached as "found" |

- **Rank-2 and rank-3 results are provisional.** When a device sync succeeds, games whose art
  has rank 2 or 3 get one more try at the rank-1 sources, at concurrency 2. The same retry
  runs when the periodic sync sees a `gamelist.xml` under `ART_SHARE_DIR` with a newer
  mtime; Cartridge polls during sync and never watches the files. A hit replaces the file,
  the `etag` and therefore the `art_url`.
- **Device-reported covers.** A `media.search` row's `hasCover` (ASSUMPTION Z-HASCOVER) is
  stored per device and game by every sync as `device_media.has_cover` (true, false, or NULL
  when the row lacks the field; migration 3).
  - **Skipping.** The Zaparoo source is skipped for a game when every device that has it says
    `has_cover` is false (a skipped source counts as "no art", so the miss is recorded as usual);
    NULL means ask, as before.
  - **Retrying a miss.** A recorded miss is retried before `retry_after` when an online device that
    has the game reported `has_cover` true in a sync that started after the miss was recorded.
    The retry asks the devices only, since libretro answered no a moment ago.
  - **Replacing libretro art.** The same condition replaces art whose source is `libretro` by the
    device's (a different file extension removes the old file). Art from any other source is
    never replaced this way. The rule lives in one function, `_libretro_art_upgrade_due`.
  - **Once per sync.** A retry that finds nothing is stamped (`fetched_at`), so a device that
    reports a cover it can't serve is asked once per sync, not once per request. A device that
    couldn't answer is left alone for its cool-off and asked again.
- **Rank-1 results are final.** They are never refetched automatically.
  `cartridge art-refresh [--system <id>]` clears them when the owner rescrapes.
- **Misses don't cost requests on every page view.** A miss is recorded (`status = none`).
  `retry_after` (now + 7 days) gates only the libretro request; rank-1 retries follow the
  sync trigger above.
- **Example.** *Super Metroid* is added to the share before the owner scrapes. The first
  request gets the libretro box art (rank 2). The owner scrapes that night. Then either:
  - the next sync sees the newer `SNES/gamelist.xml`, the share reader finds
    `./images/Super Metroid (Japan, USA)-thumb.png`, and the game moves to `share`
    (rank 1); or
  - with no share mount, the move happens on the first sync after the owner rebuilds Core's
    media database.

  Either way, `art_url` changes from `?v=3f9a…` to `?v=c21e…`.

### 8.2 Share reader (`gamelist.py`)

- **Off by default.** It is enabled by `ART_SHARE_DIR`, the directory that holds the system
  folders as mounted **read-only** in Cartridge's container, for example `/mnt/games` for
  the share the MiSTers mount at `/media/fat/games`.
  - The container never gets a writable mount.
  - Scraping runs elsewhere, with the scraper's credentials (§14).
- **Locating a game.**
  - The system folder is the path segment immediately before the game's `rel_path` in
    the device's `abs_path`. Both are server-only (§6.3, ASSUMPTION C-RELPATH). For
    example, `/media/fat/games/SNES/Super Metroid (Japan, USA).sfc` with `rel_path`
    `Super Metroid (Japan, USA).sfc` (Core's `relativePath` is `SNES/Super Metroid (Japan, USA).sfc`)
    gives the folder `SNES`.
  - The reader opens `<ART_SHARE_DIR>/SNES/gamelist.xml` and matches the `<game>` whose
    `<path>`, with any leading `./` removed and normalized to NFC, equals that
    `rel_path`.
- **Picking an image.** It takes `<thumbnail>` first, then `<image>` (ASSUMPTION
  G-LAYOUT: `gamelist.xml` sits in each system folder, its paths are relative to that
  folder, and box art is in one of those two elements, as Batocera and ES-style scrapers
  write them).
- **Containment and parsing.**
  - Every image path is resolved with `os.path.realpath` and must stay inside the system
    folder's own realpath. This rejects `../`, absolute paths and symlink escapes.
  - Only regular files are read.
  - `gamelist.xml` is parsed with `defusedxml`, after a 32 MB size cap.
  - Images are capped at 5 MB.
  - The content type comes from magic bytes (PNG, JPEG, WebP or GIF), never from the
    extension. Anything else is a miss.
- **Caching.** Parsed gamelists are cached in memory, keyed by `(path, mtime)`.
- **What leaves the server.** Bytes are copied into the art cache. No share path ever
  reaches a DTO, a log line or the `art` table, which stores cache-relative names only. The
  §9.1 leak test covers this.
- **A missing or unreadable mount** disables the reader with a sentence in `check` and in the
  `/healthz` detail (§12). The other sources keep working.

### 8.3 Terms and tests

- **Licensing.** Art the owner scraped carries that service's terms; ScreenScraper media,
  for example, is for personal use. Art from libretro-thumbnails comes from a repo with no
  explicit license. Cartridge serves all of it only on the LAN and to Access-allowed users.
  The remote view is never public.
- **Tests never fetch the internet.**
  - httpx goes through a `MockTransport`.
  - The share reader runs against a fixture share built in `tmp_path`, with generated
    images.
  - No downloaded or scraped artwork is committed.

### 8.4 Uploaded covers

- **What.** On the LAN app, a person can replace a game's cover with an image of their own
  from the launch sheet (§10), and go back to the automatic cover later. There is no
  fetching a cover from a URL (that would be a request to an address the browser chose),
  no cropping or resizing, no bulk upload, and nothing is written back to a device or the
  share.
- **Routes** (LAN only, in `WRITE_SPECS`, §9.5): `PUT /api/games/{id}/art` stores a cover for
  that game id (the version selected in the sheet), and `DELETE /api/games/{id}/art` removes
  it. Both answer with the group's game DTO, so the sheet and the tile take the new
  `art_url` without a reload.
- **The body is the image itself**, `Content-Type` `image/png`, `image/jpeg` or `image/webp`;
  no multipart form. Checks, in this order, each with its own error:

  | # | Check | Failure → HTTP, `code` |
  |---|---|---|
  | 1 | Guards (§9.5), with an `image/*` type on this route | 403 `bad_request` |
  | 2 | `id` matches the id pattern and is a known game | 404 `unknown_game` |
  | 3 | The declared type is PNG, JPEG or WebP (so never SVG or GIF) | 415 `unsupported_type` |
  | 4 | `Content-Length`, when present, is at most `MAX_BYTES` (5 MB) | 413 `too_large` |
  | 5 | Upload rate limit (§9.6), taken before any of the body is read | 429 `rate_limited` (+ `Retry-After`) |
  | 6 | The body, read in chunks, is dropped as soon as it passes `MAX_BYTES` | 413 `too_large` |
  | 7 | The first bytes are the declared type's signature (`\x89PNG\r\n\x1a\n`, `\xff\xd8\xff`, or `RIFF....WEBP`) | 415 `unsupported_type` |

  The bytes are stored as received: no decoding. A storage failure is 507 `not_stored`, logged
  with the exception's class only. No file name from the browser is used anywhere: the
  stored name is `<aa>/<game_id>.<ext>`, from the id and the checked type.
- **Uploads are user data, not cache.** They live in `DATA_DIR/uploads/`, beside `art/` and
  never inside it, so clearing the cache or leaving it out of a backup (the release
  snapshot, §14) never loses one. The folder is created on the first upload, like the
  cache. The `art` row has `source = upload` and a path relative to `uploads/` that never
  leaves `art.py`; the row replaces the game's automatic one, whose cache file is deleted.
- **An uploaded cover wins and stays.** Resolution returns it before asking any source, and
  before joining a resolution already in flight. Nothing automatic replaces or expires it:
  `Database.set_art` (every automatic write) never overwrites an `upload` row, so a sync, a
  fetch that was running when the cover arrived, `_libretro_art_upgrade_due` (it matches
  `libretro` only) and the miss retry (it matches `status = none` only) all leave it, and
  prefetch skips it. If its file is missing, the row is dropped with one warning that names
  the game id and no path, and the automatic chain takes over. A file that is there but
  unreadable keeps its row and the automatic cover is served meanwhile.
- **Groups (§6.2).** A member with no uploaded cover of its own shows the uploaded cover of
  another member of its group, the primary's first, then in the sheet's order. So one
  upload fixes the tile and every version, and a second upload on a particular version
  overrides only that version.
- **Removing it** deletes the file and the row; the next request resolves automatically
  again (or shows another member's upload). Removing when the version has none of its own is
  404 `no_upload`.
- **DTOs.** Each variant carries `uploaded_cover: bool` (it has an uploaded cover of its own),
  and its `art_url` gains `?v=<version>` while it shows an upload; the game's `art_url` is the
  primary's. `<version>` is 8 hex characters from the stored file name and upload time, so a
  new upload is always a new URL. Nothing else about the file reaches the browser.
- **Serving.** `/art/{id}` serves an upload with its stored type, an `ETag`, the cache rule
  in §8, and `X-Content-Type-Options: nosniff` (every response carries it, §9.8). The
  remote app shows uploaded covers like any other and has neither route.

### 8.5 Screenshots and title shots

- **What.** The launch sheet's About section (§10) shows a game's screenshot and title shot, when
  `media.meta` listed them in `availableImageTypes`. They are their own kind, never a cover.
- **Fetching.** `GET /art/{id}/{kind}` (`kind` is `screenshot` or `titleshot`; anything else is a
  404) serves the cached picture, else asks each online device that has the game for
  `media.image {mediaId, imageTypes: [kind], maxSize: 640, delivery: "inline"}` (ASSUMPTION
  Z-IMAGE-TYPES), one request per game and kind at a time. The type comes from the bytes (PNG,
  JPEG or WebP), never from the device's word. A device that couldn't answer gets the usual
  cool-off; a kind no device had is not asked for again for 10 minutes. Nothing found is 404
  `no_image`.
- **Cache.** `art/shots/<kind>/<aa>/<game_id>.<ext>`, inside the art cache (left out of
  snapshots, refetchable) and with no database row. So `has_cover`, recorded misses, the libretro
  upgrade and uploads never apply to them, and a shot can never replace or be replaced
  by a cover. Served with an `ETag` and the found-art cache rule.

---

## 9. Security model

1. **No paths to the browser.**
   - API DTOs are explicit `TypedDict`s with no path, ref or host fields.
   - A test walks every JSON response, both apps and all fixtures, and fails if it finds any
     fixture `abs_path` or `rel_path` substring, `/media/`, `ART_SHARE_DIR`, or a
     configured host. It also checks that no variant label contains a folder name of any
     synced path.
   - Tag values and labels are dropped at sync when they hold `/`, `\` or a control character
     (§7.1). A description drops the game's own paths (absolute, relative and file name, on every
     device) and anything shaped like an absolute path before it is stored; the leak test plants
     a path in a fixture description and walks every About answer.
2. **No client-chosen targets.** Devices come only from config, and only by name. Every
   launch is validated in the §7.3 order.
3. **The Zaparoo allow-list.**
   - Allowed: `version`, `media`, `media.search`, `media.meta`, `media.image`,
     `media.active`, `media.history`, `systems`, `launchers`, `run`, `stop`.
   - Never `unsafe`. Nothing under `settings.*`, `device.*`, `update.*`, `clients.*`,
     `profiles.*`, `input.*`, `readers.*`, `mappings.*`, and no `media.generate`.
   - `test_safety.py` pins the set.
4. **The remote app** (the tunnel target):
   - Read routes only.
   - Every request needs a valid `Cf-Access-Jwt-Assertion`. The signature is checked
     against the team's JWKS, along with AUD, issuer and expiry, plus
     `REMOTE_ALLOWED_EMAILS` if set.
   - The app **refuses to start** when `REMOTE_ENABLED=1` and the Access settings are
     missing.
   - `/healthz` is answered before auth, with no data.
   - It never reports the running commit. That answer is reachable from the internet with no
     login, and the commit would tell anyone which code, and so which known bugs, a host runs.
     The commit is on the LAN `/healthz` only (§9.5), where the deployer reads it.
   - Bind defaults to `127.0.0.1`. If cloudflared runs elsewhere on the LAN, the bind is set
     to the CT's address, and the JWT is the gate.
5. **The LAN app** (unauthenticated by design):
   - **Refuses proxied requests** (any of `cf-connecting-ip`, `cf-ray`, `x-forwarded-for`,
     `forwarded`, `via`, …) with 403. If someone points the tunnel at the LAN port by
     mistake, it fails closed. This is the same rule as shared `remote.py`.
   - **Host allow-list** (`LAN_HOSTS`, default: the bind address, `localhost`, and the
     machine's hostname) against DNS rebinding.
   - **Writes** require `Content-Type: application/json`, the custom header
     `X-Cartridge: 1`, and an `Origin` that is absent or matches an allowed host. Together
     these block cross-site POSTs from other pages on a phone.
   - The one exception to "JSON" is `PUT /api/games/{id}/art` (§8.4): there the type must be
     `image/*` instead, and the route narrows it to PNG, JPEG or WebP with a 415. Every
     other guard applies unchanged, and no other route accepts a non-JSON body. The form
     and text types a page can send without a preflight are refused on every route.
   - The ribbon routes (`PUT` and `DELETE /api/ribbon`, §10) are ordinary JSON writes: every
     guard applies unchanged, and the remote app has neither route.
   - The second route whose `PUT` body is an image is `PUT /api/systems/{id}/icon` (§10): the type
     must be `image/*` at the guard, and the route narrows it to PNG or WebP with a 415. Its
     `DELETE` is an ordinary JSON write, and the remote app has neither.
   - The rating routes (`PUT` and `DELETE /api/games/{id}/rating`, §10) are ordinary JSON writes
     in the same way: every guard applies unchanged, the remote app has neither route (it answers
     404 `not_found`), and it shows ratings read-only.
   - No CORS headers are ever sent.
   - **`/healthz`** answers `{"status": "ok"}` (200) or `{"status": "not_ready"}` (503), plus
     `"commit"` on both: the full 40-character SHA on the first line of the `COMMIT` file beside
     the running venv (found from `sys.prefix`, resolved once at start, so a process keeps naming
     the release it started from; the file itself is read on every request). The key is left out
     when the file is missing or isn't exactly 40 lowercase hex digits. ha-deploy's release mode
     compares it with the commit it deployed, over `http://127.0.0.1:<LAN port>/healthz`, so the
     default Host allow-list includes `127.0.0.1` and a custom `LAN_HOSTS` must too (§14). The LAN
     app is reachable only on the LAN and already serves everything without a login, so the commit
     tells nobody there more than they could see.
6. **Rate limits.**
   - Launch and menu share a bucket per device (§7.3).
   - Sync now: one in flight per device, and at most once a minute.
   - SSE: at most 50 concurrent clients per app.
   - Cover uploads (§8.4): one shared bucket, burst 10, then 1 every 5 s, answering 429
     `rate_limited` with `Retry-After` and a message that says how long to wait. Removing a
     cover is not limited.
   - Ratings (§10) have no bucket of their own: a rating is one row, like a favorite, and a
     slider sends only when the person stops.
   - Settings written from the browser (§10, today the ribbon): one shared bucket, burst 10,
     then 1 every 5 s, answering 429 `rate_limited` with `Retry-After` and a message that says
     how long to wait. It is taken first, before the body is read, so a refused body costs a
     token too; `PUT` and `DELETE` share it, and a later setting's write route takes from the
     same bucket (`take_settings_write`).
   - System icons chosen in the browser (§10) take from that same settings bucket, after the
     checks that need no body (the system, the declared type and length) and before the body is
     read, as a cover upload does for its own bucket; `DELETE` takes one too.
7. **Logging.** Logs go to stderr through `logsafe` (IPs and MACs redacted), with no
   request bodies (an uploaded cover's or icon's bytes included). Systemd/OpenRC captures them. Every line starts with a UTC timestamp (ISO 8601, to the
   second). `httpx` and `httpcore` log at WARNING unless `LOG_LEVEL=DEBUG`. A device that stays unreachable
   logs once at INFO when it goes offline and once when it is back; the retries in between log at DEBUG.
8. **Static files.**
   - A strict CSP: `default-src 'self'; img-src 'self' data:; connect-src 'self'`.
   - No inline script, no third-party fonts or CDNs.
9. **The pre-launch hook URL is a credential** (§7.3).
   - It lives only in `devices.yaml` (`root:cartridge` 0640). The browser can't supply,
     read or change it: there is no route for it, and no DTO, result or error carries it.
     `test_leaks` configures hook URLs and fails if one appears in any response.
   - It is never logged: Cartridge's log lines name the device and the outcome only, an
     exception is reduced to its class name, httpx's and httpcore's loggers are muted for
     the request's task (httpx logs every URL at INFO), and each URL is registered with the
     `logsafe` redactor as a backstop. A YAML syntax error is reported by line and column
     without quoting the line. `PreLaunchHook` keeps the URL out of its `repr`.
   - `cartridge check` validates the block and never calls the URL. The remote app has no
     launch route, so it never sends a hook.
10. **Not everything Zaparoo indexes is a game.** The LAN app has no login by design, so a
    Play button is a command anyone on the LAN can run on the device. Zaparoo indexes MiSTer
    shell scripts as the system `Script`, and running one (an updater, say) is outside
    "browse and launch games" and outside what a household member expects a tile to do.
    Those systems are excluded by default, in the catalog and again at launch (§7.1, §7.3),
    and a device opts back in with `include_systems`. The remote app can't launch, so it
    needs no change.

---

## 10. UI

- **Shell.**
  - A sticky header holds the search field and the **target selector**: a pill showing the
    selected device's label, model and status dot. Tapping it opens a sheet listing every
    device with status, now playing, last launched, Return to menu, and Sync now.
  - With one configured device, it's selected automatically. With two or more, nothing is
    selected until the user picks one.
  - The choice is remembered per browser in `localStorage`, wrapped in `try/catch`. If
    storage isn't available, the choice holds for the session only.
  - The server **always** requires `device`; the browser's choice is a convenience, never an
    implicit target.
- **Grid.**
  - One tile per game (a group, §6.2): the primary member's box art in a fixed 3:4 frame
    (`object-fit: contain`), title below it, lazy-loaded images, and "N versions" when the
    group offers more than one.
  - A tile is a favorite when any member is, and available on a device when any member is
    (the union of the members' availability).
  - A rated tile shows its rating as five small stars (filled by halves, with the rating as text
    for a screen reader) under the title; an unrated one shows nothing extra. The Continue playing
    cards do not show it.
  - Recently played shows a group once, at its newest entry; its sheet opens on the version
    that was played.
  - At least 3 columns at 412 px with no horizontal scroll; more columns as the width grows.
  - A **Continue playing** row above the grid on the home view (no chip, no search): the last
    few distinct games played on any device, most recent first, one per tile, only games that
    are in the catalog and on some device. It hides when a filter or a search is on, and a
    tile opens its sheet on the version played last.
  - Filter chips: A–Z, Favorites, Recently played, then the ribbon's systems (only those with
    present games), then **Others** when a system is not on the ribbon (the ribbon, below).
    Pressing the active chip again releases it and returns to the all-games view.
  - **Narrowing controls** (one container, `#filters`, beside the device toggle below): a
    **Favorites only** checkbox and an **All / Played / Not played** control. They show on the home
    grid, a system view and a system opened from Others; the checkbox is hidden on Favorites (all of it
    is starred) and both are hidden on Recently played and on the Others page, where they would say
    nothing. Their state is kept in the page while the view changes, like the device toggle (not
    across a reload), and every grid load and every Surprise me sends it. The home view's Continue
    playing row hides while either is set. They combine with every other filter. An empty result says
    which filter emptied it and what to do ("No favorites on this system yet. Star a game from its
    sheet.", "Nothing played here yet."). Buttons and a checkbox only: no new route, no stored state, and
    the TV navigation reaches them.
  - **Metadata chips** (in `#filters`, under the other controls; a system view only, the Others
    page's systems included): one row each for **Genre**, **Players**, **Decade** and, on
    `Arcade` only, **Board**, each chip a value from `GET /api/facets` with its tile count. A row
    with no values is left out. Pressing a chip narrows the grid, pressing it again releases it,
    one value per row; rows combine with each other and with every filter above, and Surprise me
    sends them. They belong to the system on screen, so changing the view releases them. Each row
    scrolls sideways on its own, like the ribbon, so the toolbar wraps on a phone with no sideways
    page scroll; the chips are buttons the TV navigation reaches, and a redrawn row keeps focus on
    the same chip. An empty result says to release a chip.
  - `GET /api/games` and `GET /api/games/random` take `genre=<value>`, `players=<n>` (1 to 99: at
    least that many), `decade=<year ending in 0>` (that year to nine after it) and
    `board=<value>`; a value from `/api/facets` (at most 64 printable characters), anything else
    a 400 `bad_request`. They match a group by its **primary member** (§6.2), not by any member,
    so a tile and its count agree. Totals and paging count tiles.
  - `GET /api/facets` takes the same parameters and answers `FacetsDTO`:
    `{genres, players, decades, boards}`, each a list of `{value, label, count}` (`count` is
    tiles). Each kind is counted under every filter but its own, so a pressed value keeps its
    count. `players` lists `N+ players` for each stored N from 2 (a one-player chip would keep
    every game with the field); `decades` reads `1990s`. Read-only, no device call, both apps.
  - `GET /api/games` and `GET /api/games/random` take `played=yes|no`. `yes` keeps the tiles with at
    least one stored session on any device, `no` the tiles with none, and leaving it out means no
    filter; anything else is a 400 `bad_request`. A tile is played when any of its versions has a
    session, a session that matched no game counts for nothing, and the total and paging count
    tiles under it. It combines with every other filter (`played_group` in `db.py`).
  - "Only games for {device}" is on by default. Unavailable games are dimmed with a reason
    ("not on this device", "core not installed").
- **Ribbon and Others.**
  - `RIBBON_SYSTEMS` (§14) is a comma-separated list of system ids in the order they should
    appear on the ribbon, for example `SNES,Genesis,PSX,Arcade`. One setting per install, for
    both apps. Unset or empty means every system is on the ribbon, as before, and there is no
    Others chip. **It is the default:** a ribbon chosen in the browser (below) is stored in
    `settings` and wins while it exists; removing it brings `RIBBON_SYSTEMS` back exactly as it
    was, and changing the file has no effect while a stored ribbon is in use. Ids match without regard to case or surrounding spaces, and duplicates are
    dropped. An id no device reports is not a start-up error (a device may not have synced yet):
    it is left off, and `cartridge check` prints one line naming it and the ids that exist (it also
    lists the ids the devices report). Each card on the Others page shows its id. An
    empty item or an id with a space or control character is a start-up problem, reported as a
    sentence like the other settings.
  - `GET /api/systems` adds `pinned: bool` to each system and lists the pinned ones first, in
    the configured order, then the rest in the usual order (by name). With nothing configured
    every system is pinned and the order is unchanged.
  - **System icons.** `GET /api/systems` adds `icon_url: str` to each system, always set. A small
    picture shows before the name on a system's ribbon chip and on its Others card, at a fixed
    size (so the ribbon does not shift as pictures load); the name stays as text and the image is
    decorative (`alt=""`). The three fixed chips and the Others chip keep text only. Icons are not
    on game tiles or the sheet.
    - *Bundled icons* are original single-colour SVG outlines drawn for this repository, in
      `static/icons/` (its README says so): a machine's shape, never a logo, wordmark, photograph
      or anything copied from another project or icon set. `icons.py` holds one table from system
      id to file, for every id in `SYSTEM_COLORS` plus `Arcade` (several ids may share a drawing);
      any other id gets `generic.svg`, so there is never a broken image or an empty gap. The
      `icon_url` is `/static/icons/<file>`. They are drawn white; the pressed chip (a light fill)
      darkens a bundled icon with a CSS filter, so it reads in both states.
    - *Custom icons.* `<DATA_DIR>/icons/<system id>.png` or `.webp` replaces the bundled icon for
      that system. It is matched by exact system id (an id is letters, digits, `_` and `-`, so no
      id names a path), is at most 256 KB, and is checked by its file signature, not its
      extension. SVG is never accepted. A file that fails a check is ignored, with one log line
      that names the system and not the path. The folder is optional and Cartridge never creates
      or writes it. When a custom icon exists, `icon_url` is `/icons/<system id>?v=<version>`
      (the version comes from the file's modification time and size, so a replaced picture is not
      served stale); `GET /icons/<system id>` serves only such files, with its real type,
      `X-Content-Type-Options: nosniff`, an `ETag` and `Cache-Control: no-cache`, and is a 404
      `unknown_icon` for any other id. A custom picture is shown as it is (not recoloured).
    - *Icons chosen in the browser.* The ribbon editor (below) can replace a system's icon on the
      LAN app. The order of sources is: an icon uploaded in the browser, then a file dropped in
      `<DATA_DIR>/icons`, then the bundled drawing, then the generic one. An upload is stored
      under `<DATA_DIR>/uploads/icons/<system id>.png` or `.webp`, by temporary file and rename,
      named by system id alone (and only when the id matches the id pattern above) and never from
      anything the browser sent: no file name, no URL. A new upload of the other type removes the
      old file. `<DATA_DIR>/icons` stays a folder Cartridge never creates or writes. The same
      limits apply as to a dropped-in file (256 KB, PNG or WebP, checked by signature), so the
      two ways never disagree; an uploaded file that is later found bad is ignored with the same
      one log line, and the next source shows.
      - `PUT /api/systems/{id}/icon` takes the image as the body, with its type as the
        `Content-Type`. The id is matched without regard to case and stored as the catalog spells
        it. Checks run in this order, each with its own error: the system is one the catalog knows
        (404 `unknown_system`); its id can name a file (400 `bad_request`); the declared type is
        `image/png` or `image/webp` (415 `unsupported_type`, the message names the two types, so
        SVG and JPEG are refused with it); the declared `Content-Length`, when sent, is at most
        256 KB (413 `too_large`, before a byte is read); the settings-write bucket (§9.6, 429);
        the body, read in chunks and dropped once it passes 256 KB (413); and the first bytes
        match the declared type (415). A disk failure is a 507 `not_stored` whose message names
        no path. The answer is that system's `SystemDTO` as `GET /api/systems` gives it.
      - `DELETE /api/systems/{id}/icon` removes only the uploaded icon, so a dropped-in file or
        the bundled drawing shows again; with no upload it is a 404 `no_upload` ("This system has
        no icon of your own to remove."). It takes the settings-write bucket and answers with the
        `SystemDTO`.
      - `SystemDTO` gains `icon_uploaded: bool`, true while the icon in use is an upload. Its
        `icon_url` changes with each upload (the version suffix), so no browser shows the old
        picture. No path reaches the browser, and `test_leaks` walks the answers with an upload
        present.
      - A change or removal publishes the `ribbon` event (below), so every open browser reads
        `/api/systems` again and draws the new picture.
    - Both apps serve the same icons, the route is read-only, and the CSP is unchanged: no inline
      SVG from a response, no icon font, no CDN. The remote app has neither write route and shows
      the result.
  - `GET /api/games` and `GET /api/games/random` take `pinned=1` (`1` or `0`, default `0`), which
    limits the result to pinned systems; with nothing configured it changes nothing. The set of
    ids is the install's, never the request's.
  - The home grid (the A–Z chip with no search text) sends `pinned=1`, and so does Surprise me
    there. **Search, Favorites and Recently played do not:** they cover the whole library, so a
    game on a system that is off the ribbon is still found by name, still shows when starred
    and still shows after it was played.
  - **Others** opens a page in the same document (no new route) of cards, one per system that
    is not pinned, each with its name, manufacturer, game count and id, in the order
    `/api/systems` returns them. A card opens that system's grid exactly as a system chip
    does, with Others as the pressed chip, the system's name as the heading and a Back button
    to the list. Pressing Others again releases to the all-games view, as for any chip. Typing
    a search from the Others page returns to the whole-library search. Surprise me on the list
    picks from the whole library. The view is not kept over a reload, like the other views.
  - The cards are plain buttons, so the TV navigation reaches them.
  - **Choosing the ribbon from the browser (LAN app only).**
    - *Storage.* One `settings` row, key `ribbon` (§6.3), its value the list of system ids in
      order, stored as the catalog spells them (`SNES`, not `snes`). A stored empty list is a
      choice, and it means every system is on the ribbon. `Catalog` keeps the ribbon in effect in
      one place, written by a store, a reset and start-up, so the next `/api/systems`,
      `/api/games?pinned=1`, `/api/games/random?pinned=1` and `/api/facets` follow it without a
      restart. An id whose system has since gone (no device has its games) stays stored and is
      skipped, never an error. `cartridge check` prints one line saying which ribbon is in
      effect (chosen in the browser, or the default from the config file) and checks the ids of
      that one against what the devices report.
    - *Routes* (LAN only, in `WRITE_SPECS`, §9.5). `PUT /api/ribbon` with
      `{"systems": ["SNES", "Genesis"]}` stores the list in that order and answers
      `{"systems": [...], "stored": true}` (the ids as the catalog spells them).
      `DELETE /api/ribbon` takes no body, removes the stored ribbon and answers
      `{"stored": false}`. Both answer 429 first when the settings bucket (§9.6) is empty. The
      body is read with a limit of 16 KB, not the 4 KB of the other JSON writes.
    - *Checks of `PUT`, in this order, each with its own error:*

      | # | Check | Failure: HTTP, `code` |
      |---|---|---|
      | 1 | Guards (§9.5) | 403 `bad_request` |
      | 2 | Settings rate limit (§9.6), before the body is read | 429 `rate_limited` (+ `Retry-After`) |
      | 3 | The body is JSON, an object, with exactly the key `systems`, a list of text | 400 `bad_request` |
      | 4 | At most 200 ids | 400 `too_many_systems` |
      | 5 | Every id is a system with games, compared without case | 400 `unknown_system` |
      | 6 | No id twice (compared without case) | 400 `duplicate_system` |

      An empty list passes every check. `DELETE` answers 404 `no_ribbon` when nothing is stored
      (another browser reset it first), and 400 `bad_request` for a body.
    - *Live update.* A store or a reset publishes one event on the SSE stream (§10 Live
      updates), `ribbon`, whose data is `{}`. Every open browser, on either app, reads
      `/api/systems` again and redraws the ribbon and the grid; the event carries no ids.
    - *Read side.* `GET /api/config` adds `ribbon_stored: bool`: true while a stored ribbon is in
      effect, so the editor offers Reset only then. Nothing else from the config file reaches
      the browser: the ids are the ones `/api/systems` already returns.
    - *Editor.* An **Edit ribbon** button ends the ribbon and heads the Others page (a plain
      button, not a chip: it is not a view). It opens a sheet that reads `/api/systems` and
      `/api/config` when it opens and lists every system with games: a checkbox (on the
      ribbon), the system's icon, its name and its game count. The systems on the ribbon come
      first in ribbon order, each with **Move up** and **Move down** (disabled at the ends);
      the rest follow in the default order. Checking a system puts it last on the ribbon;
      unchecking removes it. Nothing is sent until **Save**, which sends the checked ids in
      order and closes the sheet; **Cancel** (and Escape and Backspace) discards.
      With none checked the sheet says so: every system is on the ribbon. **Reset to default**
      shows only when `ribbon_stored` is true, asks first, then deletes the stored ribbon.
      A refusal shows its message in the sheet and keeps it open with Save enabled.
    - *Keyboard and D-pad.* Every control is a real checkbox or button, so Tab and the
      arrows reach them; Enter on a checkbox toggles it (a D-pad's OK is Enter), focus stays
      on the row that was acted on, and when a Move button reaches an end, focus goes to
      the row's other button. The rows wrap on a phone (the name takes the line, the buttons
      sit under it) and the sheet never scrolls sideways.
    - *Rows are built apart.* One function draws a row from a system and its state, so a
      control that belongs to one system is one more child of the row.
    - *Icon controls.* Each row has **Change icon** (a button that opens a file picker limited to
      PNG and WebP) and, only while `icon_uploaded` is true, **Use default icon**. A paste while
      the row has focus (`imageFromPaste`, as for covers) sets the icon from the clipboard's
      image; a paste with no image says to copy the image itself, not its address. The browser
      refuses a wrong type or an image over 256 KB before sending, and the file name is never
      sent. Progress and errors show on the row, the row's controls are disabled while it
      works, and focus returns to **Change icon** afterwards. Icons are sent at once, not with
      **Save**: they are not part of the ribbon's choice, and the editor keeps what has not been
      saved. In TV mode (`?tv=1`) these controls and their hint are hidden, like the cover
      controls; the remote app has no editor.
    - Not in scope: a ribbon per browser or per person, hiding a system from the whole app,
      renaming systems. The remote app shows the stored ribbon and has no editor.
- **Game sheet.**
  - Art, title, system, which devices have it, and a star.
  - A game with one offered version looks as above. With several, a **Version** picker (one
    button per version, primary first, preselected, discs in order) sits under the system.
    The art, the device list, the reason Play is disabled, the star and Play all follow the
    selected version: Play launches its id through `POST /api/launch`, and the star stars
    it. The API gives each game `variants: [{id, label, favorite, devices}]`, and
    `GET /api/games/{id}` answers for any member's id with its group.
  - **Your history**, under the device list, from `GET /api/games/{id}` only (the list and the
    random pick carry no `play` block, so a grid page costs what it did). It is a read of what
    ingest stored, with no device call, and it is per tile (§6.2): every version and device
    summed, so it agrees with Stats. The `play` block has `last_played_at` and `last_device`
    (name and label), `first_played_at`, `total_seconds`, `sessions`, `recent` (the last five
    sessions: start, seconds, device), `by_device` (seconds and last played per device) and
    `by_version` (variant label and seconds), each of the two only when more than one device
    or version has sessions, `playing_on` (a device name while one of the tile's versions runs
    there, from the same state as the device cards) and `as_of` (the oldest history ingest
    among offline devices that have the game, else null: the numbers may be behind).
  - The section reads "Not played yet" for a game with no sessions, else "Last played 3 days
    ago on Family Room" (relative, in the browser's locale, the full local date and time on
    hover), the total time and session count, the per-device and per-version lines when
    present, and the recent sessions. "Playing now on Office" replaces the last-played line
    while a session runs. All text is set as text, and the section holds no control, so in TV
    mode nothing sits between the D-pad and Play.
  - A large **Play on {label}** button, disabled with a reason when the device is offline,
    the game isn't on it, or no device is selected.
  - **About**, under Play (so Play stays where it was), for the selected version, from
    `GET /api/games/{id}/about` (`AboutDTO`: `id`, `year`, `players`, `developer`, `genres`,
    `boards`, `description`, `images` as `[{kind, url}]`, `online`), asked once per version while
    the sheet is open. Nothing of it is on the list DTO or the random pick. Read-only: both apps
    serve it and `/art/{id}/{kind}`; an unknown id is 404 `unknown_game`.
    - The stored fields (§6.3) need no device. The description and picture kinds come from
      `media.meta {mediaId}` (ASSUMPTION Z-META-ABOUT) on the first online device that has the
      game and still knows the ref (one whose `media.meta` names another path is skipped), at
      most once a week per game, one read at a time per game; the answer is kept in
      `game_about`.
    - With no device that has the game online, the section shows what is stored (the fields, and
      a description kept from an earlier answer) and no images: `images` is empty unless such a
      device is online. Images are `/art/{id}/{kind}` (§8.5).
    - The description is plain text: control characters and paths dropped (§9.1), blank runs
      folded, cut at a word to at most 1,200 characters with "…", and set as text, never HTML
      (line breaks between paragraphs show). The section holds no control, so the D-pad path to
      Play is unchanged in TV mode, and it is hidden when there is nothing to say.
  - In the remote app the sheet has no Play button. It shows "Browse only: launch from
    home".
  - Under the art, **Change cover** opens the file picker (`accept` set to the three image
    types) and uploads the chosen file for the selected version (§8.4), showing progress and
    any error in the sheet; **Use automatic cover** shows only when the selected version has
    an uploaded cover of its own. The sheet and the tile take the returned `art_url` at once.
    Both controls are absent in the remote app (`/api/config` says `mode: remote`) and hidden
    in TV mode, so the D-pad path to Play is unchanged (a file picker isn't a D-pad task).
- **Ratings** (a rating belongs to the tile, §6.3).
  - *DTO.* `GameDTO` gains `rating`: the tile's rating as a number of stars (0.5 to 5, in
    halves), or null when unrated. It is on the list, the random pick and the single-game answer,
    on both apps, whichever version it was set from.
  - *Routes* (LAN only, in `WRITE_SPECS`, §9.5). `PUT /api/games/{id}/rating` with
    `{"stars": 3.5}` rates the tile `{id}` belongs to, from that version. `stars` is a JSON number,
    0.5 to 5 in steps of 0.5, and the body is exactly that one key; anything else (0, 5.5, 3.25, a
    string, a boolean, a missing key, another key, a body that is not an object) is a 400
    `bad_request` whose message names the range. `DELETE /api/games/{id}/rating` takes no body and
    clears the tile's rating, by any of its versions. An unknown game is a 404 `unknown_game`;
    clearing when there is none is a 404 `no_rating` ("This game has no rating to clear."). Both
    answer with the whole single-game shape (`GameDetailDTO`, as the cover routes do), so the sheet
    and the tile take the new rating at once.
  - *The sheet's control* sits below Play (so Play keeps the focus and the D-pad path to it is
    unchanged) and above About: five stars that fill by halves.
    - By pointer or touch the left half of a star sets the half and the right half the whole; the
      change is sent at once.
    - By keyboard and D-pad it is one focus stop with `role="slider"` and `aria-valuetext` such as
      "3.5 of 5 stars" ("Not rated" with none). Left and Right move by half a star, Home goes to 0.5
      and End to 5, and the change is sent when the person stops (after 700 ms without a key, or
      when focus leaves, or the sheet closes), not on every step; Left on an unrated game does
      nothing. It takes Left and Right only, so Up and Down leave it in TV mode, where it is
      reachable and larger.
    - **Clear rating** shows only when the tile has one.
    - An error shows in the sheet's error line and the stars return to the stored rating. The
      sheet and the tile take the server's answer; the rating is shown for the tile whichever
      version is selected, and setting it from another version moves it there.
    - In the remote app the stars are shown (nothing when unrated) and cannot be changed: no
      slider, no Clear rating.
    - The stars are drawn with the page's own CSS (a glyph filled by halves): no icon font, no
      image, no CDN, and the CSP is unchanged.
  - *Not changed here:* Surprise me and every filter. Filtering or sorting the grid by rating,
    per-person ratings, written reviews and importing ratings are out of scope.
  - *Stats.* `/api/stats` carries a `ratings` block (`RatingsDTO`), like `library` the same for 7d,
    30d and all and read-only on both apps; it counts tiles by the grid's own definition (a game
    on no device is not in it):
    `rated` (tiles with a rating), `average` (in stars to two decimals, null with none), `counts`
    (always ten `{stars, count}` entries, 0.5 to 5), `top` (up to ten `{game, title, system_id,
    system_name, stars, seconds, last_played}`, best first, ties broken by time played then title;
    `game` is the tile's primary member, which opens its sheet), `systems` (per system with a
    rated tile, most rated first: `id`, `name`, `icon_url`, `rated`, `average`) and `revisit` (up
    to ten tiles rated four stars or more with no session in the last 90 days, the never played
    among them, in the same shape, best first, then never played, then longest ago). The sheet's
    **Ratings** section shows the two figures, the counts as plain bars, and the lists; a game row
    opens its sheet; with nothing rated it says so.
- **Surprise me.**
  - A header button picks a random game from the view on screen (system chip, search,
    Favorites, and the "only games for {device}" choice; §7.4) and opens its sheet. It never
    launches. In Recently played, which has no filter route, it picks from the tiles shown.
  - A sheet opened this way has a **Surprise me** button of its own that picks another, because
    a modal sheet covers the header. With no match, the grid's "No games match" message shows.
  - The sheet opens on the version available on the selected device, when the tile's primary is not.
- **Stats.**
  - A **Stats** button in the header opens a sheet over a period: 7 days, 30 days (the
    default) or all time. It lists the most played games by time and by sessions, time per
    system, time per device, and the last sessions; plain lists with bars, no chart library.
    A game row opens its launch sheet (the version played last).
  - Stats count per tile (§6.2), so the versions and discs of a game are one entry. They are
    household-wide and read-only, on both apps. `GET /api/stats?period=7d|30d|all` and
    `GET /api/continue` carry them; devices appear by name and label only.
  - **Library.** Stats ends with a **Library** section: how big the library is, where it is and
    how much of it has been played. It is the whole library and does not depend on the period:
    `/api/stats` carries it as a `library` block (`LibraryDTO`) that is the same for 7d, 30d and
    all, built only from what is stored (no device call, nothing fetched). It is read-only on
    both apps. Everything counts tiles (§6.2), by the grid's own definition: a group with an
    offered member that some device has.
    - `totals` (`LibraryTotalsDTO`): `systems` (with at least one game), `games` (tiles),
      `versions` (every offered file of those tiles that some device has), `favorites` (a tile
      with a favorite version, as the Favorites filter counts), `played` and `never_played`
      (the played filter's definition, a stored session on any version, so `played +
      never_played = games` and both agree with the grid's Played and Not played).
    - `systems` (`LibrarySystemDTO`): per system with games, largest first: `id`, `name`,
      `icon_url`, `games`, `versions`, `played`, `favorites`. A row opens that system's grid,
      with the search, Favorites only and Played narrowing cleared so the grid shows what the
      row counted.
    - `devices` (`LibraryDeviceDTO`): one entry per configured device, in configuration order:
      `name`, `label`, `games` (tiles it has), `only_here` (tiles no other device has) and
      `last_good_sync_at` (null before a good sync). Name and label only, never a host.
    - `covers` (`LibraryCoversDTO`): tiles by the cover they show, from the `art` table as it
      stands: `uploaded` (any version has an upload), `found` (the primary's row is found),
      `generated` (the primary's row is a recorded miss, so the tile is drawn) and
      `not_looked_up` (no row yet). They add up to `games`.
    - Disk sizes, genre and decade breakdowns (the filter facets show those), history of how
      the library grew, and export are not part of it.
  - **Ratings.** Stats ends with a **Ratings** section after Library, from the `ratings` block of
    the same response (the **Ratings** item above): the whole library, whatever the period.
- **TV.**
  - A "TV mode" toggle, also turned on by `?tv=1`, adds larger tiles, a visible focus ring,
    and spatial arrow-key navigation (`focus.js`).
  - Enter selects; Escape and Backspace close a sheet. The version picker is plain buttons,
    so arrows reach it and Enter picks; focus stays on the picked button.
  - Every control is reachable without a pointer.
- **Live updates.** One SSE stream (`/api/events`) carries device status, now-playing and
  sync events, and the client reconnects with backoff. The `ribbon` event (data `{}`) says the
  ribbon changed; the page reads it again.
- **Look.**
  - A dark "arcade" palette of its own, set in the implementation with the frontend-design
    skill.
  - WCAG AA contrast, a bundled variable font, and system colors used for chips and
    placeholder tiles.
  - Never color alone: every chip carries text.

---

## 11. Shared code

- **Synced from `mcp-server-shared`**, never edited here, with the `shared-drift` CI job as
  in the siblings:
  - `logsafe.py`, `tasks.py` and `ratelimit.py`, plus their tests.
  - `scripts/sync_shared.py` and `shared.lock`, with `exclude = ["remote"]`, because
    `remote.py` imports `mcp` and is MCP-specific.
- **Separate PRs to `mcp-server-shared`**, not part of this build:
  1. A generic `zaparoo.py` client lifted from `mcp-server-misterfpga`:
     - It takes `allowed_methods`, a setup hint and an error factory from the caller, so the
       shared code carries no policy.
     - The fake Core server comes with it.
  2. An `access.py` split out of `remote.py`, holding `AccessPolicy`, `AccessVerifier` and
     the ASGI middleware. `remote.py` then imports it.
  
  Until each lands, Cartridge carries local copies (`zaparoo_client.py`, `access.py`)
  derived from the sibling, which is the same author and MIT-licensed. A header comment
  names the pending promotion. Switching later is a file replacement plus a `shared.lock`
  bump.
- **Batocera.**
  - Zaparoo Core on Batocera has legacy access (ASSUMPTION Z-BATO-LEGACY), so Batocera is
    `ZaparooTarget` with `platform: batocera`. Batocera's ROM folder names differ, so
    `rel_path` uses `strip_prefixes`, defaulting to `[/userdata/roms]` (§6.1, §6.2).
  - `cartridge simulate --batocera` adds a simulated Batocera device (`game-room`) whose
    fixture has Batocera paths and whose `version` reports `"platform": "batocera"`.
  - If Core on Batocera can't launch reliably (ASSUMPTION Z-BATO-RUN), `EmulationStationTarget` wraps
    `mcp-server-batocera`'s `EmulationStationClient`, either copied or promoted the same
    way.
  - Neither target changes the web layer.

---

## 12. Errors and degraded states

| Situation | Behavior |
|---|---|
| Device off / unreachable | Card shows "offline" + the target's sentence ("No answer from Office: is it on and on the network?"); its games stay browsable from cache; Play disabled |
| Core not installed / not running (connection refused) | Sentence points at README "Install Zaparoo Core" |
| Core demands encryption (`-32002`) | Card shows "needs pairing (Zaparoo encryption is on)"; `auth: paired` is the fix once implemented; until then the README says how to set `encryption = false` |
| Never synced | Empty state explaining indexing in Zaparoo's UI and **Sync now** |
| Sync failed midway | Previous data kept (no `present` changes from a failed run); error on the card |
| Art unavailable | Generated tile (rank 3), upgraded later per §8.1 |
| `ART_SHARE_DIR` missing or unreadable | Share reader off; `check` and the `/healthz` detail say "Artwork share not readable at ART_SHARE_DIR: is it mounted read-only in this container?"; other art sources continue |
| Remote app, Access misconfigured | 403 for everything but `/healthz`; startup refuses if settings missing |
| Database locked/corrupt | `/healthz` reports not-ready; `check` says what to do |
| Pre-launch hook fails | `on_failure: continue`: the game starts and the toast says the hook did not answer. `abort`: 502 `hook_failed`, nothing sent to the device. Either way the log names the device and the outcome, never the URL |

Errors reach the UI as `{code, message}`. `message` is a sentence a person can act on, and
`code` is stable for tests.

---

## 13. Testing (all hardware-free)

- **Runner:** pytest with the anyio plugin (asyncio), plus httpx `ASGITransport` against
  both apps.
- **Simulator:** `FakeZaparoo` is an aiohttp WebSocket server speaking real JSON-RPC:
  ping/pong, cursor pagination, `media.meta` batches, `media.image` and notifications. Its
  failure switches are offline, refuse connection, `-32002`, slow `run`, the `run` error
  categories, and reindex (new media ids).
  - Fixtures: `family-room` and `office` share most games. `office` lacks one core, one ROM
    is on `family-room` only, and one fixture game has awkward characters (`&`, `:`, a
    non-ASCII letter). `family-room` also has a second region of one game (Super
    Metroid, Europe), so the default simulator and the browser test show a game with two
    versions. `versions_shelf` (loaded with `sim.add`) has an arcade game with alternates
    under `_alternatives` (one the same set again), a two-disc game and the same ROM in two
    folders.
  - The `family-room` and `office` rows carry `genre`, `players`, `year` and `developer` tags in the
    shapes seen on hardware (one game has none), and Super Metroid (USA) a description, a
    screenshot and a title shot. `arcade_cabinet` (`cartridge simulate --arcade`) adds three
    Arcade games on two boards (`arcadeboard`), one with a description and both shots.
  - `game-room` is a Batocera device (`/userdata/roms/<folder>/` paths, `megadrive` for
    `Genesis`, `mame` for `Arcade`). It shares three games with `family-room` (and one with
    `office`) at the same path inside the system folder, holds Gunstar Heroes at another
    sub-path, and has two games no MiSTer has.
- **Must-have tests:**
  - **Identity:** the same ROM on two fixture devices gets one `game_id`, and the id is
    stable across a reindex.
  - **Versions (§6.2):** the group key, the primary-member order and label extraction over
    the measured file names; counts, paging and search by group; a re-sync keeps the same
    primary; launching a version that isn't the primary.
  - **Surprise me (§7.4):** the pick always satisfies the filter and the device, every
    eligible tile can come up (a seeded random source), an empty result is a 404 `no_match` on
    both apps, and the route is walked by the leak test. A browser test filters to one system and
    presses the button.
  - **Ribbon (§10):** `RIBBON_SYSTEMS` parsing (unset, empty, order, case and spaces, duplicates, a
    malformed value), `pinned` on the list, its total and the pick (with `device` and
    `show_unavailable`, counted by group), `/api/systems` order and `pinned` on both apps,
    unchanged answers with no ribbon, and the `cartridge check` line for an unknown id. A browser
    test pins two simulator systems and walks the ribbon, the home grid, search and Others.
  - **Choosing the ribbon (§10):** the migration (an upgraded database gains `settings`); store,
    read, replace, delete and a value that does not decode; the catalog (stored beats configured,
    a delete falls back, an empty stored list means every system, a gone system is skipped, the
    answer survives a restart); each refusal of `PUT` with its status and `code`; every guard on
    both routes (the tests that iterate `LAN_WRITE_ROUTES`); the remote app answering 404 for both
    and showing the stored ribbon; the rate limit (shared by both routes, separate from the cover
    bucket); the SSE event on both apps and no event for a refusal; no body in the log; `/api/config`
    and the leak test over every answer; the `cartridge check` line. Browser tests open the editor,
    take one system off, move another, save, and see the ribbon and the home grid change with no
    reload; cancel, and reset with its confirmation; a second browser follows; a D-pad walk; and a
    phone-width layout with an error shown.
  - **System icons (§10):** every id in `SYSTEM_COLORS` and `Arcade` maps to an existing file, an
    unknown id to the generic one; every bundled SVG parses, has only drawing elements, no script,
    external reference or embedded raster, and is small; the icons match the package data of
    `pyproject.toml` (and the Alpine smoke test runs that check against the installed copy);
    `icon_url` for a known and an unknown system on both apps; a custom PNG or WebP is served with
    its type and replaces the bundled URL; an oversized, mistyped or SVG one is ignored with one
    log line that names the system and not the path; ids that could name another file are refused.
    A browser test checks each ribbon chip's image loaded, the name is still text, and the pressed
    state.
  - **Icons chosen in the browser (§10):** the order of the four sources; an upload survives a
    restart and changes the version; a store never writes an unsafe id or creates the dropped-in
    folder; delete falls back to a dropped-in file when there is one. Each refusal with its status
    and code, in the order above; a declared and a streamed length past the limit (the body is not
    read in the first case, and is cut off in the second); the signature mismatch; the settings
    bucket taken before the body and shared with the ribbon (not the cover bucket); the write
    guards on both routes through `LAN_WRITE_ROUTES`; the remote app answering 404 or 405; the
    `ribbon` event; no body or browser file name logged or used; a clean 507; `test_leaks` with an
    upload present. A browser test changes a system's icon in the editor to a small PNG, sees the
    ribbon chip show it with no reload, and uses the default again.
  - **Ratings (§6.3, §10):** the migration (an upgraded database gains an empty `ratings`, and the
    table refuses a value outside 1 to 10); set, change and clear; a second version rated replaces the
    first on the tile, and clearing by any version clears it; a regroup that joins two rated versions
    keeps the newer (and a tie keeps one); a game missing from every device and seen again keeps its
    rating; the stats figures (counts, average, the ten counts, the top list's tie-break, the per-system
    figures, the revisit list around 90 days and four stars, a game on no device left out, nothing
    rated); every accepted value and every refusal of `PUT` (0, 5.5, 3.25, a string, a boolean, a missing
    or extra key, a body that is not an object), an unknown game and clearing nothing; every guard on both
    routes (the tests that iterate `LAN_WRITE_ROUTES`); `rating` on the list and the single-game answer
    on both apps, the remote app answering 404 for both writes, and `ratings` the same for every period;
    and the leak test over every answer. A browser test rates a game three and a half stars with the
    pointer and sees the tile show it, changes it with the keyboard (two presses, one request), clears
    it, and sees the Ratings section follow each step; another shows an error and the stars returning;
    another reaches the control with a D-pad and leaves it.
  - **Played filter (§10):** `played=yes` and `played=no` partition a system's tiles, each combines with
    `favorites`, `q`, a device, `show_unavailable` and `pinned`, a two-version tile with one played
    version is played, totals and paging count tiles, the pick honors it, a bad value is a 400 on
    both apps, and the route is walked by the leak test. A browser test stars two games, narrows a
    system, switches systems and walks the empty messages and the hidden controls.
  - **Metadata (§7.1, §10):** tag parsing over the shapes seen on hardware, unknown and unsafe
    tags, and rows without tags; each filter, combined filters, the pick, and facet counts by
    group under every other filter; a row without tags never erases another device's; migration 5;
    the description's cleaning and cut; About online (one device call, then stored), for a
    version without a description, offline (stored fields, no images) and with a stale ref; shots
    cached under their own kind, never touching a cover or an upload, and a remembered miss;
    the routes on both apps, their refusals, and the leak walk. A browser test filters Arcade by
    a board and a genre, opens a sheet from Surprise me and sees the description and both shots,
    and another reaches the chips with a D-pad.
  - **Leak test (§9.1):** no paths or hosts in any API response.
  - **Remote app:** every write route returns 404. No JWT → 403, bad AUD → 403, expired →
    403, valid → 200. Startup refusal without settings.
  - **LAN guards:** forwarded headers → 403; foreign Host → 403; POST without
    `X-Cartridge`, with a wrong `Origin`, or with a form content type → 403.
  - **Launch:** each row of §7.3 is rejected with zero device calls; replace flow;
    double-tap idempotency; rate limit; `media_not_found` after reindex triggers one resync.
  - **Pre-launch hook (§7.3, §9.9):** against a local receiver, the hook arrives before any
    device call (and before the stop of a replace); no hook on any §7.3 rejection, on a
    double tap, on return to menu or on sync; timeout, connection refused, non-2xx and a
    redirect under both `continue` and `abort`; `wait_seconds` honored; no URL in any log
    line or response.
  - **Allow-list:** pinned; sending anything else raises before the socket.
  - **Sync:** pagination, `present` flips, a failed run changes nothing, availability from
    `systems {all: true}`.
  - **History and now-playing:** resolution to game ids, and offline cache.
  - **Art chain:** source order and ranks, miss caching, `Retry-After` honored, no network
    in tests.
  - **Upgrades:** a libretro-backed game moves to `share` after a sync once its
    `gamelist.xml` mtime is newer, and to `zaparoo` after the fake device starts returning
    an image. `art_url` changes on upgrade. Rank-1 art is not refetched until
    `art-refresh`.
  - **Uploaded covers (§8.4):** served for its id, from `uploads/`; survives a sync, the
    libretro upgrade, the miss timer and a fetch already in flight; removal returns the
    automatic cover; a missing file falls back with one warning; a group member inherits
    another member's upload and its own overrides it; each refusal with its status and code,
    the check order, the stream cut-off, the rate limit, the guards on both routes, no body
    in the log, no browser file name used; and a browser test that uploads, sees the tile
    change and goes back.
  - **Share reader:** matches by `relativePath`, including the `&`, `:` and non-ASCII
    fixture names. Rejects `../`, absolute paths, symlink escapes, non-regular files,
    oversize files and non-image bytes. Is off with `ART_SHARE_DIR` unset. Reports a
    missing mount through `check`.
  - **Config:** validation sentences; a bad device doesn't block the others.
  - **Assumptions registry:** every id is cited in code with `# ASSUMPTION <id>` and listed
    in README and HARDWARE_VALIDATION.md (sibling pattern).
- **UI smoke:** Playwright (Chromium) against `cartridge simulate`, at 412×915 (phone) and
  1920×1080 with `?tv=1`, in a separate CI job. It loads the grid, filters, selects a
  device, launches, confirms replace, and checks for no horizontal scroll.
- **Static checks:** `node --check` on every `static/*.js`.

### Assumptions to verify on hardware (`HARDWARE_VALIDATION.md`)

| Id | Claim |
|---|---|
| Z-LEGACY | MiSTer Core admits unauthenticated plaintext LAN clients for every allow-listed method (incl. `media.image`) |
| Z-ENDPOINT | `ws://<host>:7497/api/v0.1`, string ids, `ping`→`pong` |
| Z-SEARCH-FIELDS | `media.search` results carry `mediaId`, `name`, `system.id` and `path`, and `relativePath` except for arcade subsystem rows |
| C-RELPATH | `relativePath` is `<system id>/<path inside the system folder>` and identical across devices on one share |
| Z-RUN-WAITS | `run` returns after the launch, ≤ 30 s |
| Z-STOP-MENU | `stop` returns MiSTer to the menu and `media.stopped` follows |
| Z-HISTORY-PATH | `media.history.mediaPath` / `media.active.mediaPath` equal the indexed path |
| Z-INDEXING | `media.indexing` signals completion in a detectable way |
| Z-IMAGE | `media.image` inline returns base64 + `contentType`, and an error/empty result when no art |
| Z-ENC-ERROR | Encryption-required rejection is `-32002` |
| L-THUMB-URL | libretro-thumbnails URL and character-replacement rule |
| Z-IMAGE-GAMELIST | After Core rebuilds its media database on a share that holds ES-style `gamelist.xml` and images, `media.image` returns that box art for `imageTypes: ["boxart","cover"]` |
| G-LAYOUT | The scraper writes `gamelist.xml` into each system folder, with `./`-relative `<path>`s that equal Core's `relativePath`, and box art in `<thumbnail>` or `<image>` |
| Z-BATO-LEGACY | Batocera Core admits unauthenticated plaintext LAN clients for every allow-listed method |
| Z-BATO-SEARCH | On Batocera, `media.search` rows carry `mediaId`, `name`, `system.id` and `path`, with `path` under `/userdata/roms/<folder>/` |
| Z-BATO-SYSTEMS | Core on Batocera gives a console the same system id as on MiSTer (`Genesis` for the `megadrive` folder) |
| Z-BATO-RUN | On Batocera, `run` returns after the game starts under EmulationStation, and `stop` returns to EmulationStation with `media.stopped` following |
| Z-HASCOVER | A `media.search` row's `hasCover` is true when `media.image` has art for it, and false when not |
| Z-HISTORY-PAGES | Without `distinctMedia`, `media.history` returns every session newest first, and `pagination.nextCursor`, passed back as `cursor`, returns the next page |
| Z-HISTORY-RUNNING | A session still running has no `endedAt`, and a later `media.history` read gives the same `startedAt` with its `endedAt` and final `playTime` |
| Z-TAGS | `media.search` rows carry `tags` as `{type, tag, label?}`: `year` a four-digit year, `players` a number (or a word), `genre` a value whose top level comes before `:`, `developer` and `arcadeboard` short names |
| Z-META-ABOUT | `media.meta` gives the description of a game as `title.properties["property:description"]` and its picture kinds as `availableImageTypes` |
| Z-IMAGE-TYPES | `media.image` with `imageTypes: ["screenshot"]` or `["titleshot"]` returns that kind of picture, never a cover in its place, and an error or empty result when the game has none |

---

## 14. Deployment and repo conventions

- **Target:** an Alpine LXC on Proxmox with OpenRC.
  - `deploy/alpine/`: `install.sh` (idempotent; creates the `cartridge` user and a venv in
    `/opt/cartridge`; keeps `/var/lib/cartridge` and existing config), `cartridge.initd`
    (`supervise-daemon`, `run.sh`), `conf.d.example`, `devices.yaml.example`, and
    `smoke-test.sh`, which starts the app against `simulate` and curls both apps.
  - Paths: config in `/etc/conf.d/cartridge` (0640) and `/etc/cartridge/devices.yaml`;
    state in `/var/lib/cartridge` (0700).
  - `install.sh` stamps the installed commit in `/opt/cartridge/COMMIT` through the shared
    `deploy/alpine/commit.sh` (never edited here). `run.sh` loads `/etc/conf.d/cartridge` and
    execs `python -m cartridge` from the venv beside its own resolved path.
- **Release mode (ha-deploy, `docs/contract.md` in that repo):** `deploy/app.toml` (schema 1:
  user and service `cartridge`, `python3`, data `/var/lib/cartridge` with `art/` left out of
  snapshots, no `migrate` because the database migrates at start), `deploy/release/build.sh`
  (unprivileged, from a read-only export; a `venv --copies` plus `run.sh`, nothing that links
  outside the tree, no `COMMIT`), and releases in `/opt/cartridge/releases/<sha>` behind
  `/opt/cartridge/current`. One `cartridge.initd` serves both layouts: it runs
  `/opt/cartridge/current/run.sh` when that exists, else `/opt/cartridge/run.sh`. The CI job
  `release` runs `deploy/release/rehearse.sh`: a plain install with markers in the settings,
  devices and data, then an adopt, a deploy, and a deploy that cannot start and is rolled back,
  with ha-deploy pinned to a commit. Its config is `install.sh`'s examples: devices at
  documentation addresses that never answer, which `/healthz` doesn't depend on.
- **Tunnel:** cloudflared ingress `games.example.com → http://<ct>:8771`, behind an Access
  application. The README covers the cloudflared and Access steps generically. **The LAN
  port is never a tunnel target.**
- **Settings (env):**

  | Setting | Default |
  |---|---|
  | `LAN_BIND` | `0.0.0.0:8770` |
  | `LAN_HOSTS` | — |
  | `REMOTE_ENABLED` | `1` |
  | `REMOTE_BIND` | `127.0.0.1:8771` |
  | `CF_ACCESS_TEAM_DOMAIN` | — |
  | `CF_ACCESS_AUD` | — |
  | `REMOTE_ALLOWED_EMAILS` | — |
  | `DATA_DIR` | `/var/lib/cartridge` |
  | `DEVICES_FILE` | — |
  | `ART_ONLINE` | `1` |
  | `ART_SHARE_DIR` | — (share reader off) |
  | `SYNC_INTERVAL_HOURS` | `6` |
  | `RIBBON_SYSTEMS` | unset, meaning every system; it is the default, used while no ribbon is chosen in the browser (§10) |
  | `LOG_LEVEL` | — |
- **Project tooling:**
  - Python ≥ 3.11, `pyproject.toml` (setuptools), package `cartridge` with console script
    `cartridge`.
  - Dependencies: `starlette`, `uvicorn`, `aiohttp`, `httpx`, `pyjwt[crypto]`, `pyyaml`,
    `defusedxml`.
  - Dev: `pytest`, `anyio`, `ruff`, `mypy`, `playwright`, `types-PyYAML`.
  - ruff (E, W, F, I, UP, B, SIM; line 120) plus `ruff format`; mypy `strict = true`.
- **CI** (`.github/workflows/ci.yml`):
  - Tests, lint and typecheck on Python 3.11–3.14.
  - A `python:3.12-alpine` smoke job running `deploy/alpine/smoke-test.sh`.
  - A Playwright job.
  - The `shared-drift` job.
  - A weekly schedule and `workflow_dispatch`.
- **Verification gate** (written into CLAUDE.md; run before every completion claim):

  ```sh
  python -m pytest && python -m ruff check . && python -m ruff format --check . && python -m mypy && python scripts/check_js.py
  ```
  `check_js.py` runs `node --check` on each static JS file. The Playwright job runs in CI;
  locally it runs with `python -m pytest -m e2e`.
- **CLAUDE.md** (first plan task) captures:
  - this file's guardrails: §9, the allow-list, the never-guess-a-device rule, the
    shared-file rule, and the assumption tagging;
  - the module map and the gate.
- **README:** what it is; screenshots from the simulator; **Install Zaparoo Core on a
  MiSTer**; device config; **Batocera** (Core install pointer, the `strip_prefixes` example,
  and what makes a game on both machines one game); deploy on Alpine; cloudflared and Access; **Artwork: scrape your share**
  (below) and each art source's terms; Home Assistant tracking via `mcp-server-misterfpga track`; the assumptions
  table; and `cartridge simulate` for trying it without hardware.
  - **Install Zaparoo Core on a MiSTer** (it isn't installed by default):
    1. Run Update All, press UP during the countdown, turn on **Zaparoo** under **Tools &
       Scripts**, then SAVE.
    2. Open **Scripts → zaparoo** on the MiSTer and accept starting it as a service.
    3. Open `http://<mister-ip>:7497/app/` and build the media database.
    4. Don't configure a Zaparoo API key.
  - **Artwork: scrape your share.** This is setup documentation; Cartridge runs none of it.
    1. Why: one scrape, matched by file hash, serves Zaparoo, Batocera and Cartridge, and
       spends the scraper quota once.
    2. Worked example with Skyscraper (the maintained Gemba fork), run on a separate host
       or container that mounts the share **read-write**, using the owner's ScreenScraper
       account. It runs per system with `-s screenscraper` into Skyscraper's cache, then
       without `-s` to write a Batocera-style gamelist (`-f batocera`) and media into that
       system folder (`-i`, `-g`, `-o`).
    3. A short checklist to confirm G-LAYOUT on the first system before scraping the rest.
    4. Rebuild Core's media database on each MiSTer (`http://<mister-ip>:7497/app/`) so
       `media.image` sees the new art (Z-IMAGE-GAMELIST).
    5. Optionally mount the share read-only into Cartridge's container and set
       `ART_SHARE_DIR`.
    6. Cartridge's container never holds scraper credentials or a writable mount.
- **Git:**
  - Commits are authored with `SDNick484@users.noreply.github.com`.
  - Work happens on branches with PRs into `main`.
  - Licensed MIT. Zaparoo Core is GPL-3.0: Cartridge uses only its documented protocol and
    copies no code.

---

## 15. Out of scope for v1

- The `EmulationStationTarget` fallback for Batocera (§11), and play tracking on Batocera.
- `auth: paired`. The transport seam and the `-32002` handling exist, and a `cartridge pair`
  CLI comes later.
- ScreenScraper or any other credentialed scraper **inside Cartridge**. Scraping is the
  owner's step on the share (§8, §14 README); Cartridge only reads the result.
- Writing to the share.
- Per-person profiles; favorites, ratings and history are household-wide.
- MQTT and Home Assistant publishing (D5). The optional pre-launch hook (§7.3) is the one
  outbound call; more than one hook per device, custom headers or templates, post-launch or
  on-stop hooks, and retries are out of scope.
- Triggering a Core reindex (`media.generate`), NFC, editing metadata, managing ROMs.
- Remote launching, in any form.
