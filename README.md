# Cartridge

Cartridge is a self-hosted web app that browses your MiSTer FPGA game library as a cover-art grid and launches games on the MiSTer you pick, through [Zaparoo Core](https://zaparoo.org). It runs on any small always-on machine on your network (an Alpine container, a Raspberry Pi, a server), indexes each device's library through Zaparoo, and works from a phone or from a TV browser with a D-pad. A Batocera machine running Zaparoo Core works too (see [Batocera](#batocera)).

- Anyone on your home network can browse, launch, return a device to the menu and star favorites, with no login. The device you are launching on is always visible, and launching onto a busy device asks first.
- **Surprise me** picks a random game from whatever you are looking at (a system, a search, Favorites) and opens its sheet without launching; with a device chosen (and "Only games for" on) it only picks games that device can play.
- From outside the house, people you allow through Cloudflare Access get the same catalog read-only. They can never launch or control a device.
- Nothing in the browser ever sees a ROM path or a device address, and no request can choose a device that isn't in your config.

Status: built against a simulator; a first run on one real MiSTer (2026-12-16) verified 3 of the 15 protocol assumptions; Batocera hasn't been tried on hardware yet. [HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md) is the checklist and records what was seen.

## Screenshots

Both are taken from `cartridge simulate` (see the end of this file), so they show generated placeholder tiles, not real artwork.

| Phone | TV (`?tv=1`) |
|---|---|
| ![Phone](docs/screenshots/phone.png) | ![TV mode](docs/screenshots/tv.png) |

## Install Zaparoo Core on a MiSTer

Zaparoo Core isn't installed on a MiSTer by default.

1. Run Update All, press UP during the countdown, turn on **Zaparoo** under **Tools & Scripts**, then SAVE.
2. Open **Scripts → zaparoo** on the MiSTer and accept starting it as a service.
3. Open `http://<mister-ip>:7497/app/` and build the media database.
4. Don't configure a Zaparoo API key.

Cartridge talks to Zaparoo Core over its documented WebSocket API, the way any LAN client does. Cartridge uses only a fixed set of read methods plus `run` and `stop`; it never uses `unsafe` or `media.generate`, so it can't change a device's settings.

## Device config

Devices live in `/etc/cartridge/devices.yaml` (override with `DEVICES_FILE`). Copy [`deploy/alpine/devices.yaml.example`](deploy/alpine/devices.yaml.example):

```yaml
devices:
  - name: family-room        # a-z, 0-9, hyphen; 1-32 characters
    label: Family Room       # shown in the UI
    model: MiSTer
    platform: mister
    transport: zaparoo
    host: 192.0.2.10
    port: 7497
    auth: legacy
  - name: office
    label: Office
    model: MiSTer
    platform: mister
    transport: zaparoo
    host: 192.0.2.11
    port: 7497
    auth: legacy
  - name: game-room
    label: Game Room
    model: Batocera PC
    platform: batocera       # see Batocera, below
    transport: zaparoo
    host: 192.0.2.12
```

Validation: `name` is 1 to 32 characters from `a-z0-9-` and unique; `host` is an IP address or hostname; `port` is 1 to 65535 (default 7497); `platform` is `mister` (the default) or `batocera`, and `transport` is `zaparoo` for both; `auth` is `legacy` (`paired` isn't implemented yet). A bad entry doesn't stop the others: its card shows a sentence saying what to fix, and `cartridge check` prints the same sentences.

**`strip_prefixes`** is optional, a list of absolute path prefixes. Game identity is the system plus the path inside the system folder, so two MiSTers that share one library match up. Normally Zaparoo reports that relative path itself, as `<system id>/<path inside the system folder>`, and Cartridge drops the leading system id. Some arcade subsystems (CPS1, CPS2, and so on) report no relative path because their files are also listed under `Arcade`; Cartridge leaves those second listings out and logs one line with their count. If Zaparoo doesn't report a relative path, or your devices mount the same share at different places, list the prefixes. The longest matching prefix is removed from each absolute path, then the first remaining segment (the system folder) is dropped, so with `strip_prefixes: [/media/fat/games]` the path `/media/fat/games/SNES/a.sfc` gives `a.sfc`, and `/userdata/roms/snes/a.sfc` gives the same with `[/userdata/roms]`. When set, it overrides the relative path Zaparoo reports. A `platform: batocera` device without the key gets `[/userdata/roms]` (see [Batocera](#batocera)).

**`pre_launch`** is optional: a webhook Cartridge calls just before each launch on that device. See [Pre-launch hook](#pre-launch-hook).

**`include_systems`** is optional, a list of Zaparoo system ids. Zaparoo indexes MiSTer shell scripts (under `/media/fat/Scripts/`) as a system with the id `Script`, and a Play button on one would run a script on the device, so Cartridge leaves that system out of the catalog and refuses to launch it. List `Script` here to bring it back for that device: `include_systems: [Script]`. Ids are compared without regard to case, and an id the device doesn't have is ignored. After you change it, restart Cartridge and sync: scripts you excluded show up as no longer present on the next sync, and the games of a system you add appear.

**`LAN_HOSTS`** (a setting, below) is a guard against DNS rebinding: the LAN app answers only requests whose `Host` header is on its allow-list, ignoring case and port. With a wildcard bind (`0.0.0.0`) the default list includes `localhost`, the machine's own addresses and its hostname (also as `<hostname>.local`), so `http://192.0.2.20:8770/` and `http://cartridge.local:8770/` just work. With a specific bind address the list is that address plus the same names. If you reach Cartridge by any other name (a DNS alias, a reverse proxy name on your LAN), set `LAN_HOSTS` to a comma-separated list of every name you use, for example `LAN_HOSTS=cartridge.lan,192.0.2.20`. Setting it replaces the default list.

## Batocera

A Batocera machine with Zaparoo Core installed is driven like a MiSTer, with the same Zaparoo calls (`platform: batocera`). It shares the grid with your MiSTers, and you choose where to play.

1. Install Zaparoo Core on Batocera by following Zaparoo's Batocera guide (`https://zaparoo.org/docs/platforms/batocera/`). The simplest route is **Updates & Downloads → Content Downloader → SYS → Zaparoo Core**. Make sure `zaparoo_service` is enabled under **System Settings → Services**, so Core runs at boot.
2. Open `http://<batocera-ip>:7497/app/` and build the media database. Don't configure a Zaparoo API key.
3. Add the device to `devices.yaml`:

   ```yaml
     - name: game-room
       label: Game Room
       model: Batocera PC
       platform: batocera
       transport: zaparoo
       host: 192.0.2.12
       strip_prefixes: [/userdata/roms]   # the default for platform: batocera, shown here for clarity
   ```

**One game on both machines.** A game's identity is its Zaparoo system id plus its path inside the system folder. Zaparoo uses the same system ids on both platforms, even where Batocera's folder has another name (`megadrive` is `Genesis`; `mame` and `fbneo` are `Arcade`). Batocera keeps games in `/userdata/roms/<folder>/`, so Cartridge removes `/userdata/roms` and then the folder: `/userdata/roms/megadrive/Sonic.md` gives `Sonic.md`, the same as `Genesis/Sonic.md` on a MiSTer. The grid shows one Sonic, available on both. If Zaparoo on Batocera turns out to report a usable relative path itself, `strip_prefixes: []` makes Cartridge use that instead.

**The same game at different sub-paths is two games.** `Shmups/Gunstar Heroes.md` inside the Genesis folder on a MiSTer and `Gunstar Heroes.md` directly in `megadrive` on Batocera are two tiles, each available on one device. So are a file inside a `.zip` on one machine and the `.zip` itself on the other, and arcade games (a MiSTer `.mra` and a Batocera `.zip` set are different files). Lay the folders out the same way on both machines to get one tile per game. If two Batocera folders of one system hold the same file name (`mame/x.zip` and `fbneo/x.zip`), Cartridge treats them as one game on that device.

Return to menu stops the game and goes back to EmulationStation. Everything Batocera-specific is unverified on hardware: see `Z-BATO-LEGACY`, `Z-BATO-SEARCH`, `Z-BATO-SYSTEMS` and `Z-BATO-RUN` below.

## Deploy on Alpine

For an Alpine Linux container (for example on Proxmox) with OpenRC:

```sh
apk add git
git clone https://github.com/SDNick484/cartridge && cd cartridge
sh deploy/alpine/install.sh "$PWD"
```

`install.sh` is idempotent. It installs `python3`, `py3-pip` and `git`, creates the `cartridge` user, builds a virtualenv in `/opt/cartridge/venv`, stamps the installed commit in `/opt/cartridge/COMMIT` (the checkout's `HEAD`; the LAN app's `/healthz` reports it), and installs the OpenRC service. Re-running it upgrades the code and keeps your settings, devices and data; after an upgrade run `rc-service cartridge restart`. It never overwrites an existing `/etc/conf.d/cartridge` or `/etc/cartridge/devices.yaml`.

| Path | What | Owner and mode |
|---|---|---|
| `/etc/conf.d/cartridge` | settings (below) | `root:cartridge` 0640 |
| `/etc/cartridge/devices.yaml` | your devices | `root:cartridge` 0640 |
| `/var/lib/cartridge/` | database, artwork cache (`art/`) and your uploaded covers (`uploads/`) | `cartridge` 0700 |
| `/var/log/cartridge/cartridge.log` | service output | `cartridge` |

Then edit `/etc/cartridge/devices.yaml`, check it, and start the service:

```sh
su -s /bin/sh cartridge -c '/opt/cartridge/run.sh check'
rc-update add cartridge default && rc-service cartridge start
```

The app listens on `LAN_BIND` (default `0.0.0.0:8770`). `/opt/cartridge/run.sh` loads `/etc/conf.d/cartridge` and runs `python -m cartridge serve` from the venv beside it; it is the one place settings are loaded, so they reach the process however OpenRC starts it. `run.sh` with an argument runs that subcommand with the same settings.

To have every green merge to `main` deployed for you instead, see [Continuous deployment](#continuous-deployment). Once a host is adopted the code runs from `/opt/cartridge/current`, so the commands above become `/opt/cartridge/current/run.sh check` and so on; settings, devices and data stay where they are.

The smoke test (`deploy/alpine/smoke-test.sh`) runs the whole install in a stock `python:3.12-alpine` container against simulated devices. CI runs it as the `alpine` job.

## Continuous deployment

[ha-deploy](https://github.com/SDNick484/ha-deploy)'s release mode can build, deploy, verify and roll back every green merge to `main` on the host. This repo meets its contract (`docs/contract.md` there):

- **`deploy/app.toml`**, the manifest: the `cartridge` user and service, the init script `deploy/alpine/cartridge.initd`, the `python3` package, the data directory `/var/lib/cartridge` (snapshotted before each deploy, without the artwork cache in `art/`, which is refetched on a miss; uploaded covers in `uploads/` are in the snapshot), and the build command. The database migrates when the server starts, so there is no `migrate` step. Nothing in it is host specific.
- **`deploy/release/build.sh`**, the build: run unprivileged from a read-only export of the commit, it makes a relocatable venv (`python3 -m venv --copies`) with this commit installed, plus `run.sh`. ha-deploy installs it as `/opt/cartridge/releases/<sha>` with a `COMMIT` file, and points `/opt/cartridge/current` at the running one.
- **One init script and one `run.sh` for both layouts.** The init script runs `/opt/cartridge/current/run.sh` when there is one, and `/opt/cartridge/run.sh` (the `install.sh` layout) otherwise. `run.sh` starts `python -m cartridge` from the venv beside its own resolved path, so the server keeps running, and reporting, the release it started from.
- **`/healthz` on the LAN app reports the commit**: `{"status": "ok", "commit": "<40 hex digits>"}`, read from the `COMMIT` file beside the running venv on every request, also on a 503. The remote app's `/healthz` never does (it is answered before Access and returns no data).
- **CI rehearses it**: the `release` job runs `deploy/release/rehearse.sh`, a real adopt, deploy, and rollback with ha-deploy pinned to a commit, over a plain `install.sh` install, in the Alpine release of the deploy host. The `alpine` job is the smoke test above.

The deployer checks health on loopback, so the LAN app must listen there: keep `LAN_BIND` on a wildcard address (the default `0.0.0.0`) or `127.0.0.1`, and the health URL's port is the host's own `LAN_BIND` port. The default `LAN_HOSTS` already includes `127.0.0.1`; **a custom `LAN_HOSTS` must include `127.0.0.1`**, or `/healthz` answers 403 and every deploy is rolled back. If `DATA_DIR` is not `/var/lib/cartridge`, release mode doesn't fit as is: the manifest's `data_dirs` names that directory.

The registry line on the host (`/etc/ha-deploy/projects.conf`), with `<owner>` the GitHub owner and the port your `LAN_BIND` uses:

```
cartridge name="Cartridge" mode=release repo=<owner>/cartridge src=/srv/apps/cartridge dest=/opt/cartridge service=cartridge user=cartridge health=http://127.0.0.1:8770/healthz data=/var/lib/cartridge checks="release,alpine"
```

Adopting a host that runs a plain `install.sh` install, once:

1. Merge, and wait for CI on `main` (`release` and `alpine` among the checks).
2. On the host as `deploy`, clone the repo if it isn't there, or update it: `su -s /bin/sh deploy -c 'git clone https://github.com/<owner>/cartridge /srv/apps/cartridge'`, or `su -s /bin/sh deploy -c 'git -C /srv/apps/cartridge pull --ff-only'`.
3. As root, add the line above to `/etc/ha-deploy/projects.conf` (`vim /etc/ha-deploy/projects.conf`), with the health URL on the port this host's `LAN_BIND` uses.
4. Check it and reload: `su -s /bin/sh deploy -c 'ha-deploy manifest-check /srv/apps/cartridge/deploy/app.toml --project cartridge'`, then `rc-service ha-deploy reload`.
5. Adopt, watching each step: `su -s /bin/sh deploy -c 'ha-deploy adopt cartridge --sha "$(git -C /srv/apps/cartridge rev-parse HEAD)"'`. An install made before this change reports no commit, so `--sha` is needed, and it must be a commit that has `deploy/app.toml`, since adopt builds release zero from it: `main` as merged in step 1, which is what that command passes. An install made with this change reports its commit, and `--sha` can be left out.
6. `rc-update add cartridge default` if it isn't set already, and confirm the commit: `curl -s http://127.0.0.1:8770/healthz`.
7. Later, once it has run from `current` for a while, remove what the old install left in `/opt/cartridge` beside `releases/` and `current`: `rm -rf /opt/cartridge/venv /opt/cartridge/run.sh /opt/cartridge/COMMIT`.

From then on ha-deploy deploys each green merge (`ha-deploy poll`) and rolls back one that doesn't report its commit within `health_timeout_s`. Re-running `install.sh` on an adopted host changes nothing that runs.

## cloudflared and Access

The remote app is read-only and meant to sit behind Cloudflare Access. Skip this section if you only want LAN access: leave `REMOTE_ENABLED=0`, the default in the shipped `conf.d.example`.

1. In Cloudflare Zero Trust, create a **self-hosted Access application** for the hostname you will use, for example `games.example.com`, with a policy that allows the people you want. Note the team domain (`example.cloudflareaccess.com`) and the application's **AUD tag**.
2. In `/etc/conf.d/cartridge`:

   ```sh
   REMOTE_ENABLED=1
   CF_ACCESS_TEAM_DOMAIN=example.cloudflareaccess.com
   CF_ACCESS_AUD="your-aud-tag"        # the Access application's AUD tag
   REMOTE_ALLOWED_EMAILS=you@example.com    # optional: only these, on top of the policy
   ```

   Cartridge refuses to start (the whole service exits, LAN app included) if `REMOTE_ENABLED=1` and either `CF_ACCESS_*` value is missing. It checks the Access assertion itself (signature, audience, issuer, expiry and the email list), not only at Cloudflare's edge. Only `/healthz` is answered without one, and it returns no data.
3. Point cloudflared at the **remote** port:

   ```yaml
   ingress:
     - hostname: games.example.com
       service: http://<ct>:8771     # <ct> is this machine; 127.0.0.1 if cloudflared runs on it
     - service: http_status:404
   ```

   `REMOTE_BIND` defaults to `127.0.0.1:8771`. If cloudflared runs on another machine, set `REMOTE_BIND` to this machine's LAN address; the Access assertion is then the gate.

**The LAN port (8770) is never a tunnel target.** It has no login. If you point a tunnel at it by mistake it fails closed: it answers 403 to anything that arrives through a proxy.

## Settings

Set these in `/etc/conf.d/cartridge` (or the environment of `cartridge serve`).

| Setting | Default | Meaning |
|---|---|---|
| `LAN_BIND` | `0.0.0.0:8770` | Where the LAN app listens |
| `LAN_HOSTS` | the bind address and this machine's names | Comma-separated `Host` allow-list for the LAN app (see Device config) |
| `REMOTE_ENABLED` | `1` | Run the remote app; needs the two `CF_ACCESS_*` settings. The shipped `conf.d.example` sets it to `0` |
| `REMOTE_BIND` | `127.0.0.1:8771` | Where the remote app listens |
| `CF_ACCESS_TEAM_DOMAIN` | none | Your Access team domain, e.g. `example.cloudflareaccess.com` |
| `CF_ACCESS_AUD` | none | The Access application's AUD tag (comma-separate several) |
| `REMOTE_ALLOWED_EMAILS` | none | Only these emails may use the remote app |
| `DATA_DIR` | `/var/lib/cartridge` | Database, artwork cache and uploaded covers |
| `DEVICES_FILE` | `/etc/cartridge/devices.yaml` | The device list |
| `ART_ONLINE` | `1` | `0` never fetches artwork from the internet |
| `SYNC_INTERVAL_HOURS` | `6` | How often each device's catalog is synced |
| `RIBBON_SYSTEMS` | none (every system) | The default ribbon, in order, until one is chosen in the browser; see Choosing the ribbon |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` |

## Choosing the ribbon

A real MiSTer reports dozens of systems, so the ribbon at the top can run a long way. Choose the ones you play, in the order you want them, from the browser: press **Edit ribbon** at the end of the ribbon (it is also at the top of the **Others** page). The editor lists every system with its picture, name and game count. Check the ones to show, move the checked ones with **Move up** and **Move down**, and press **Save**. The ribbon and the home grid change at once, with no restart and no reload, and any other browser that has Cartridge open follows. **Cancel** throws your changes away, and **Reset to default** (shown once you have saved a ribbon) asks first and then goes back to the default below. With nothing checked, every system is on the ribbon. The editor works with a keyboard and with a TV remote in TV mode (Enter on a checkbox toggles it), and fits a phone.

The ribbon then shows A–Z, Favorites, Recently played, those systems, and an **Others** chip. The home grid lists only games from the ribbon's systems, and **Others** opens a page with a card for every other system (its name, maker and game count); a card opens that system's grid, and Back returns to the list. Search, Favorites and Recently played still cover the whole library, so a game from an Others system is found by name, shows when starred and shows after it was played. With every system on the ribbon there is no Others chip.

The choice is one per install, shared by every browser and device, and it is kept in Cartridge's database, so it survives a restart. Only the LAN address can change it: the remote address shows your ribbon but has no editor. Saves are limited to a burst of 10, then one every 5 seconds.

### The default: `RIBBON_SYSTEMS`

Until you save a ribbon in the browser, the one in effect is the default from `/etc/conf.d/cartridge`:

```sh
RIBBON_SYSTEMS=SNES,Genesis,PSX,Arcade
```

Ids are the system ids Zaparoo reports (`SNES`, `Genesis`, `Arcade`), not the display names. Find them on the Others page (each card shows its id) or with `cartridge check`, which says which ribbon is in effect (the one chosen in the browser, or this default), prints the ids the devices report and, when the ribbon names one no device reports, a line saying which. Case and spaces do not matter, a repeated id is ignored, and an id no device reports is left off rather than stopping the service; an empty item (`SNES,,PSX`) does stop it, with a sentence saying what to fix. Unset or empty means every system. This setting is read at start-up: run `rc-service cartridge restart` after changing it. While a ribbon saved in the browser is in effect the setting is not used; **Reset to default** removes the saved ribbon and brings it back exactly as it was.

## Icons

Each system on the ribbon, and each card on the Others page, has a small picture before its name. Every system Cartridge knows by name (the ones with their own cover colour) and `Arcade` have a bundled outline of the machine; the two Game Boys share one, and any other system gets a generic arcade joystick, so there is never a broken image. The bundled pictures are original drawings made for this repository: no logos, names or traced artwork. They are listed in `src/cartridge/static/icons/README.md`.

To change a system's icon from the browser on the LAN, press **Edit ribbon**, then **Change icon** on the system's row and choose a PNG or WebP image of at most 256 KB. Or copy an image, select the row (click its checkbox, for instance), and press Ctrl+V. **Use default icon** appears once you have changed one and puts back what showed before: a picture from the folder below if there is one, else the bundled drawing. The change shows on every open page at once, on the remote page too (which has no editor), and it is saved in `DATA_DIR/uploads/icons`, where Cartridge keeps it. The picker is not shown in TV mode.

The other way is a folder. Put `<system id>.png` or `<system id>.webp` in an `icons` folder inside `DATA_DIR` (`/var/lib/cartridge/icons/SNES.png`). Ids are the ones the Others page shows, matched exactly, including case. A file is used when it is a real PNG or WebP (checked by its contents, not its name) of at most 256 KB; SVG is not accepted. A file that doesn't qualify is ignored, with one line in the log naming the system. Make the folder yourself: Cartridge never creates or writes it. An icon changed in the browser is used before a file here. Pictures are read when the page loads, so a new one shows after a reload, without a restart. A custom picture is shown as it is, so a light, transparent one reads best on the dark ribbon.

## Narrowing the grid

Under the ribbon, **Favorites only** keeps just the starred games of the system you are looking at (a tile counts when any of its versions is starred). **All**, **Played** and **Not played** keep every game, the ones with at least one recorded session on any of your devices, or the ones with none (a game with several versions counts as played when any version was). The filters combine with each other, with the search and with "Only games for" a device, they stay set while you move between systems, and Surprise me picks from what they leave. On the Favorites view the checkbox is hidden, because everything there is a favorite, and Recently played and the Others page hide both. An empty result says which filter emptied it. They are read-only, so the remote app has them too, and they are plain buttons that the arrow keys reach in TV mode. They reset when the page reloads.

## Browsing

On a system's grid, rows of chips under the other filters narrow it by what Zaparoo Core already knows about each game: **Genre**, **Players** ("2+ players" keeps the games for at least two), **Decade**, and, on Arcade only, **Board** (CPS-1, Neo Geo and the like). Each chip shows how many games it would leave, counted with every other filter you have on. Press one to narrow the grid, press it again to release it; chips of different rows combine, and with Favorites only, Played, the search and the device toggle too, and Surprise me picks from what is left. The chips belong to the system you are looking at, so moving to another system releases them. A game with several versions is matched by the version on its tile.

The values come from the `tags` on each of Core's search rows, stored at every sync with no extra device call: the year, the most players a row names, the developer, each top-level genre (`shmup:v` counts as a shmup) and the arcade board. A device that sends no tags (or fewer, Batocera for example) never erases what another device said. This relies on `Z-TAGS`, unverified.

A game's sheet has an **About** section under Play: the year, players, developer, genres and board, and, when a device that has the game is on, its description and a screenshot and title screen. Opening the sheet asks that device once (`media.meta`), and the description is kept and asked for again after a week; the pictures are fetched on first view and cached under `DATA_DIR/art/shots`, apart from covers, so neither ever replaces a cover. With every device that has the game off, the sheet shows what is stored and no pictures. The description is plain text, cut at 1,200 characters, with any file path removed. This relies on `Z-META-ABOUT` and `Z-IMAGE-TYPES`, both unverified. Nothing here can be edited.

## Versions of a game

A library often holds one game several times: arcade alternates under `_alternatives`, one disc per file, two regions, or the same ROM in two folders. Cartridge shows each game once. Entries of one system whose titles match are one tile, and the tile's sheet has a **Version** picker when there is more than one to choose from, labelled from the file name (`US, set 1`, `Europe`, `Disc 2`). The tile is the version found first in this order: not under `_alternatives`, lowest disc, region USA, then World, Europe and Japan, then the shortest path. Play launches the version you pick, the star stars that version, and the device list shows where that version is. A tile counts as a favorite when any of its versions is one, and as available on a device when any of them is there. The same file in two folders has the same label, so only one copy is offered.

## Stats

**Stats** in the header opens the household's play stats, over the last 7 days, 30 days or all time: the games played most by time and by sessions, how the time splits across systems and devices, and the last sessions. Tapping a game opens its sheet. The same sheet ends with a **Library** section that does not change with the period: how many systems, games (tiles), versions, and favorites there are, how many games have been played and how many never, a bar per system (tap one to open its grid), what each device has and what only it has, and how many covers are found, uploaded, generated, or not yet looked up. A game with several versions or discs counts once, as one tile. The home view also has a **Continue playing** row: the last few distinct games, most recent first. Stats are household-wide (there are no per-person profiles), the remote app shows them read-only, and nothing in them can be edited or deleted. A **Ratings** section beside Library, also the same for every period, shows how many games are rated and the average, how many sit at each half star, the top rated games (ties go to the one played longest, then by title), the average and number rated per system, and the games rated four stars or more that have not been played in the last 90 days, as a short list to go back to.

They come from Zaparoo Core's own session record. After each game ends, and when a device comes back online, Cartridge reads `media.history` and stores every session once, newest first, until it reaches a page it already has (at most 20 pages of 100 per read). A session Cartridge can't match to a game in its catalog (a card tap for a game it never indexed) keeps its name and system and still counts toward the totals. Only sessions Core recorded are counted: Cartridge doesn't time anything itself. This relies on `Z-HISTORY-PAGES` and `Z-HISTORY-RUNNING`, both unverified.

## Ratings

A game's sheet has a **Rating**: five stars that fill by halves. Tap or click the left half of a star for the half, the right half for the whole. With the keyboard or a D-pad the stars are one stop that works as a slider (`aria-valuetext` says "3.5 of 5 stars"): Left and Right move by half a star, Home and End go to the ends, and the rating is sent a moment after you stop pressing. **Clear rating** shows once there is one. A rating belongs to the game, not to a version: rating a second version of a tile moves the rating to it, so a tile never has two, and if a later sync brings two rated versions into one tile the one set last stays. Ratings are household-wide (there are no per-person profiles) and shared like favorites; a rated game shows its stars under its title on the grid. The remote app shows the stars and cannot change them, and nothing here filters or sorts the grid by rating yet. In TV mode the stars sit below Play, so Play keeps the focus and Down reaches them.

## Your history with a game

A game's sheet has a **Your history** section: when it was last played and on which device, the total time and number of sessions, the last five sessions, and the time per device and per version when it was played on more than one device or in more than one version. A game with several versions or discs shows one total across them, as Stats does. While a session runs, "Playing now on" the device replaces the last-played line, and a game never played says "Not played yet". The numbers are read from what Cartridge already stored, so opening a sheet asks no device anything, and both the LAN and the remote app show it read-only.

The numbers are what Zaparoo Core recorded on each device. Play from before Core was installed, or on a device that is not configured in Cartridge, is not counted, and a session that matched no game in the catalog counts in Stats under its own name but not here. A device that is offline has not told Cartridge about its latest sessions: the sheet says the numbers may be behind and as of when, and the missing sessions arrive when the device is next reachable.

## Artwork sources and their terms

Covers are looked up in this order and cached under `DATA_DIR/art`:

1. **Zaparoo** `media.image`, from any online device that has the game. This is free when your scraped media (for example EmulationStation `gamelist.xml` art) sits on the share. Its licensing is whatever you put there.
2. **libretro-thumbnails**: `https://thumbnails.libretro.com/<Playlist Name>/Named_Boxarts/<Name>.png`. Cartridge makes at most one request per second with the generic User-Agent `cartridge/<version>` and honors `429` and `Retry-After`. That repository has no explicit license. Cartridge serves the art only on your LAN and behind Access (never publicly) and doesn't redistribute it, but you are responsible for how you use it.
3. A **generated tile**: the title on a color per system. It is never cached as "found", so real art replaces it later.

A miss is remembered for 7 days so a missing title doesn't cost a request on every page view. Zaparoo's search rows say whether a device holds a cover (`hasCover`, see `Z-HASCOVER` below), and each sync records the answer per device. When a sync reports a cover for a game whose miss is remembered, the game is looked up again at once, on the devices only; libretro art is replaced by the device's the same way; and a game that every device says has no cover isn't asked of `media.image` at all. Set `ART_ONLINE=0` to turn off the online sources (the libretro one) entirely. There is no ScreenScraper support and Cartridge needs no API key.

### Your own covers

When neither source has a cover, or has the wrong box (arcade alternates, homebrew, and hacks are the usual cases), open the game's sheet on the LAN app and press **Change cover** to upload an image of your own for the version selected in the sheet. It takes a PNG, JPEG or WebP image of up to 5 MB, stored exactly as uploaded (no resizing). The cover shows at once, on the tile and on every version of the game that has no uploaded cover of its own, and a second upload on a particular version changes only that version. Nothing automatic replaces it: not a sync, not a device that reports a cover later, and no expiry. **Use automatic cover** (shown only when the selected version has its own upload) deletes it and goes back to the device's or libretro's art. Uploading works only on the LAN app; the remote app shows uploaded covers but has no way to change them, and TV mode hides the controls. Uploaded covers are your data, not cache: they live in `DATA_DIR/uploads` (beside the cache in `DATA_DIR/art`, never inside it), so back up that folder with the database. Cartridge creates it on the first upload. Up to 10 uploads in quick succession are accepted, then one every 5 seconds. You can also paste an image you have copied (a PNG, JPEG or WebP image, not its address) with the keyboard while the sheet is open, or with **Paste cover** where the browser offers it; the same rules apply.

## Pre-launch hook

Launching from a phone is only half the job when the TV is on another input. A device can have one optional webhook that Cartridge calls just before it starts a game there, so your own automation (a home automation hub, a script) can switch the screen and audio to that device first. Cartridge knows nothing about TVs, receivers or hubs; it sends one request and waits for the answer.

```yaml
devices:
  - name: family-room
    # ...
    pre_launch:
      url: https://hub.example.com/api/webhook/abc123   # http or https only
      wait_seconds: 0        # 0 to 30: pause after the hook answers, before the game starts
      on_failure: continue   # continue | abort
```

**When it fires.** Once per launch, after every check of the launch has passed (the device is configured, online, has the game and its core, isn't rate limited or busy, and a running game was confirmed for replacing) and before Cartridge sends the device anything, so before it stops a running game too. A refused launch sends nothing. Return to menu and sync never send it.

**The request.** `POST` with `User-Agent: cartridge/<version>` and this JSON body:

```json
{"event": "pre_launch", "device": "family-room", "label": "Family Room",
 "game": {"title": "Super Metroid", "system_id": "SNES", "system_name": "Super Nintendo"}}
```

No path, ROM file, media id or device address is sent. Any 2xx answer is success; Cartridge doesn't read the response body. The request has a 5 second total timeout, and redirects aren't followed (a 3xx counts as a failure). Cartridge doesn't use a proxy from the environment for it.

**When it fails** (timeout, connection refused, a non-2xx answer or a redirect):

- `on_failure: continue` (the default): the game starts anyway, and the phone shows "Started Super Metroid on Family Room, but the pre-launch hook did not answer."
- `on_failure: abort`: the launch is refused with a message saying so, and the device isn't touched.

`wait_seconds` applies only after a successful answer. There are no retries.

**Keep the URL secret.** A webhook URL usually works as a password. It lives only in `devices.yaml`, which the installer makes `root:cartridge` 0640. Cartridge never logs it (log lines name the device and the outcome, such as `family-room: pre-launch hook answered 200.`), never puts it in an error or a response, and no request from a browser can see or change it. `cartridge check` validates the block but never calls the URL; a bad block marks that device misconfigured with a sentence saying what to fix, without quoting the URL.

**Receiving it.** Anything that accepts an HTTP POST works. For example, a small receiver at `hub.example.com` might switch inputs based on `device`:

```sh
curl -X POST https://hub.example.com/api/webhook/abc123 \
  -H 'Content-Type: application/json' \
  -d '{"event": "pre_launch", "device": "family-room", "label": "Family Room", "game": {"title": "Test", "system_id": "SNES", "system_name": "Super Nintendo"}}'
```

Use that to test your receiver by hand; with `cartridge simulate --pre-launch-hook` you can watch the events Cartridge sends without a hub.

## Home Assistant

Cartridge publishes nothing to MQTT or Home Assistant itself; its only outbound call to your own systems is the optional, off by default [pre-launch hook](#pre-launch-hook), which any webhook receiver (Home Assistant's included) can take. To track what each MiSTer plays in Home Assistant, run `mcp-server-misterfpga track` (the `mcp-server-misterfpga` project), which publishes now-playing and session history over MQTT.

## Troubleshooting

Run `cartridge check` first. It is read-only: it validates `devices.yaml` and the settings, tries each device, and checks the database without creating or changing anything, so it is safe to run as any user. Exit code 0 means all good. `cartridge sync` writes the database, so run both as the service user (`su -s /bin/sh cartridge -c '/opt/cartridge/run.sh check'`, and the same with `sync`; add `--device <name>` to sync one device). Running `sync` as root leaves root-owned files the service then can't write.

The service log (`/var/log/cartridge/cartridge.log`) timestamps every line in UTC, so you can see when a device stopped answering. A device that goes offline logs one line, and its retries log nothing unless `LOG_LEVEL=DEBUG`; a second line appears when it comes back. `httpx` request lines (one per artwork miss) are also hidden unless `LOG_LEVEL=DEBUG`.

| You see | Cause and fix |
|---|---|
| A card says "offline" or "No answer from Office: is it on and on the network?" | The MiSTer is off or unreachable. Its games stay browsable from cache, but Play is disabled. Check the `host` and `port` in `devices.yaml` and that you can open `http://<mister-ip>:7497/app/`. |
| "Connection refused", or a sentence pointing here | Zaparoo Core isn't installed or isn't running on that MiSTer. Follow [Install Zaparoo Core on a MiSTer](#install-zaparoo-core-on-a-mister), or [Batocera](#batocera) for a Batocera machine. |
| The card shows **Needs pairing**, with "Office needs pairing: Zaparoo's encryption is on and Cartridge can't pair yet. Turn encryption off in Zaparoo's config (see the README)." | Core requires encryption, which Cartridge doesn't support yet (`auth: paired` comes later). Turn it off on the MiSTer by setting `encryption = false` in Zaparoo Core's configuration, then restart Core. The exact file and section are unverified: check Zaparoo's documentation (see `Z-ENC-ERROR` below). |
| The grid is empty and says it hasn't been indexed | Build the media database in Zaparoo's web UI (`http://<mister-ip>:7497/app/`), then press **Sync now**. |
| A sync failed (error on the card) | The previous data is kept; nothing is marked missing from a failed run. Fix the cause (usually the device dropped off the network) and press **Sync now**, or run `cartridge sync` as the service user. Sync now is limited to once a minute per device. |
| A cover is a generated tile | No art was found. Check `ART_ONLINE`, or put art on the share for Zaparoo to serve. Misses are retried after 7 days. Art added on the device is picked up by the next sync (**Sync now**) once the device's media database has indexed it: the tile changes without waiting out the 7 days (reload the page if your browser kept the tile). |
| The remote app answers 403 to everything but `/healthz` | The Access assertion is missing or doesn't match: check `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD` and `REMOTE_ALLOWED_EMAILS`. With `REMOTE_ENABLED=1` and no Access settings Cartridge won't start at all. |
| A toast says "...but the pre-launch hook did not answer", or a launch is refused because of it | The device's `pre_launch` URL didn't answer with a 2xx within 5 seconds. The service log has a line such as `family-room: pre-launch hook failed: timed out; launching anyway.` Check the receiver is up and reachable from the Cartridge host. |
| The LAN app answers 403 | Either the request came through a proxy or tunnel (the LAN port must never be a tunnel target), or you used a name that isn't in `LAN_HOSTS`. Add it. |
| `/healthz` reports not ready, or `check` says the database can't be used | `check` names the file. Make sure `DATA_DIR` is writable by the service user. If the database is corrupt, delete it; Cartridge rebuilds it on the next sync (favorites and ratings are lost). |
| The service won't start | `cat /var/log/cartridge/cartridge.log`, or run `su -s /bin/sh cartridge -c /opt/cartridge/run.sh` to see the message in the foreground. Configuration problems are printed as sentences. |

## Assumptions

Some facts about Zaparoo Core and libretro-thumbnails are taken from documentation; those marked `unverified` haven't been confirmed on a real MiSTer (or, for the Batocera ones, on a real Batocera machine). Each is cited in the code as `# ASSUMPTION <id>` and has a checklist in [HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md). When you verify one, change its status here.

| Id | Claim | Status |
|---|---|---|
| `Z-LEGACY` | MiSTer Core admits unauthenticated plaintext LAN clients for every allow-listed method (incl. `media.image`) | verified |
| `Z-ENDPOINT` | `ws://<host>:7497/api/v0.1`, string ids, `ping` answered with `pong` | verified |
| `Z-SEARCH-FIELDS` | `media.search` results carry `mediaId`, `name`, `system.id` and `path`, and `relativePath` except for arcade subsystem rows | unverified |
| `C-RELPATH` | `relativePath` is `<system id>/<path inside the system folder>` and identical across devices on one share | unverified |
| `Z-RUN-WAITS` | `run` returns after the launch, within 30 s | unverified |
| `Z-STOP-MENU` | `stop` returns the MiSTer to the menu and `media.stopped` follows | unverified |
| `Z-HISTORY-PATH` | `media.history.mediaPath` and `media.active.mediaPath` equal the indexed path | unverified |
| `Z-INDEXING` | `media.indexing` signals completion in a detectable way | unverified |
| `Z-IMAGE` | `media.image` inline returns base64 and `contentType`, and an error or empty result when there is no art | verified |
| `Z-ENC-ERROR` | The encryption-required rejection is error code `-32002` | unverified |
| `L-THUMB-URL` | libretro-thumbnails URL and character-replacement rule | unverified |
| `Z-BATO-LEGACY` | Batocera Core admits unauthenticated plaintext LAN clients for every allow-listed method | unverified |
| `Z-BATO-SEARCH` | On Batocera, `media.search` rows carry `mediaId`, `name`, `system.id` and `path`, with `path` under `/userdata/roms/<folder>/` | unverified |
| `Z-BATO-SYSTEMS` | Core on Batocera gives a console the same system id as on MiSTer (`Genesis` for the `megadrive` folder) | unverified |
| `Z-BATO-RUN` | On Batocera, `run` returns after the game starts under EmulationStation, and `stop` returns to EmulationStation with `media.stopped` following | unverified |
| `Z-HASCOVER` | A `media.search` row's `hasCover` is true when `media.image` has art for it, and false when not | unverified |
| `Z-HISTORY-PAGES` | Without `distinctMedia`, `media.history` returns every session newest first, and `pagination.nextCursor`, passed back as `cursor`, returns the next page | unverified |
| `Z-HISTORY-RUNNING` | A session still running has no `endedAt`, and a later `media.history` read gives the same `startedAt` with its `endedAt` and final `playTime` | unverified |
| `Z-TAGS` | `media.search` rows carry `tags` as `{type, tag, label?}`: `year` a four-digit year, `players` a number (or a word), `genre` a value whose top level comes before `:`, `developer` and `arcadeboard` short names | unverified |
| `Z-META-ABOUT` | `media.meta` gives the description of a game as `title.properties["property:description"]` and its picture kinds as `availableImageTypes` (for example `boxart`, `screenshot`, `titleshot`) | unverified |
| `Z-IMAGE-TYPES` | `media.image` with `imageTypes: ["screenshot"]` or `["titleshot"]` returns that kind of picture, never a cover in its place, and an error or empty result when the game has none | unverified |

## Try it without hardware: `cartridge simulate`

```sh
python3.11 -m venv .venv && . .venv/bin/activate && python -m pip install -e ".[dev]"
cartridge simulate        # two simulated MiSTers and a server at http://127.0.0.1:8770/
```

`simulate` starts two fake Zaparoo devices (`family-room` and `office`) with a small generated library (Super Metroid has two versions) and a server pointed at them. Options: `--dir <path>` for where it keeps its files (default `./sim-data`), `--lan-bind HOST:PORT`, `--batocera` to add a third, simulated Batocera device (`game-room`, with Batocera-style paths that share most games with the MiSTers), `--arcade` to add a simulated MiSTer with Arcade games on two boards (`arcade-cabinet`), and `--fakes-only` to start only the fake devices and print the path of their `devices.yaml`. It never touches a real device. Set `ART_ONLINE=0` to keep it off the internet.
`--pre-launch-hook` gives `family-room` a [pre-launch hook](#pre-launch-hook) pointed at a tiny local receiver that prints each event it gets.

For development, see [CLAUDE.md](CLAUDE.md): the verification gate is `python -m pytest && python -m ruff check . && python -m ruff format --check . && python -m mypy && python scripts/check_js.py`, and browser smoke tests run with `python -m pytest -m e2e`.

## License

MIT. Zaparoo Core is GPL-3.0; Cartridge uses only its documented protocol and copies no code from it.
