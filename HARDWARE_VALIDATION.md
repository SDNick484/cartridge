# Hardware validation

Cartridge is built and tested against a simulated Zaparoo Core (`cartridge simulate`). The claims below came from Zaparoo's documentation, not from a real MiSTer. Run each check against a real device and record the result in the README's assumptions table (change `unverified` to `verified`, or fix the code and this list if the claim is wrong). Each claim is cited in the code as `# ASSUMPTION <id>`; `grep -rn "ASSUMPTION <id>" src` shows where it matters.

Setup: a MiSTer with Zaparoo Core installed and its media database built (README, "Install Zaparoo Core on a MiSTer"), its address in `devices.yaml` (use `192.0.2.10` below as a stand-in), Cartridge running, and a WebSocket client such as `websocat` on the same network. Run `cartridge check` first: it should print `office: online`.

Batocera setup (for the Batocera sections at the end): a Batocera machine with Zaparoo Core installed and its media database built (README, "Batocera"), in `devices.yaml` as `game-room` with `platform: batocera` (use `192.0.2.12` below as a stand-in), and, for the cross-platform checks, a MiSTer whose library holds some of the same games at the same paths inside the system folders. `cartridge check` should print `game-room: online`.

## Runs

- **2026-12-16**: one MiSTer Pi, Zaparoo Core 2.25.0 (`platform: mister`), 7011 indexed media, no API key configured. Cartridge 0.1.0 as the OpenRC service on Alpine, `auth: legacy`. Raw calls were sent from a Python WebSocket client on the same network (not `websocat`). The owner watched the MiSTer's screen for the launch and the return to menu. Not run: `Z-INDEXING`, `Z-ENC-ERROR`, `L-THUMB-URL`. Only one MiSTer was available, so nothing across devices was checked.

## `Z-LEGACY`: unauthenticated LAN access

Claim: MiSTer Core admits unauthenticated plaintext LAN clients for every allow-listed method, including `media.image`.

1. With Zaparoo's API key and encryption unconfigured, run `websocat ws://192.0.2.10:7497/api/v0.1`.
2. Send `{"jsonrpc":"2.0","id":"1","method":"version"}`, then the same with `"method":"media"`, `"systems"`, `"launchers"`, `"media.search"` (params `{"query":"a"}`), `"media.active"`, `"media.history"`.
3. In Cartridge, open the device, run a sync, launch a game, return to menu.

Expected: every call returns a `result`, never an authentication or permission error, and the Cartridge steps work with no credentials configured. If Core refuses, `auth: paired` is needed (out of scope for v1).

Observed 2026-12-16: **verified**. With no credentials, `version`, `media`, `systems`, `launchers`, `media.search`, `media.meta`, `media.image`, `media.active` and `media.history` each returned a `result` to the raw client (`media.image` for a game without art returned a not-found error, not a permission error). `run` and `stop` went through Cartridge: the owner launched an arcade game from the LAN app and saw it start, then used Return to menu and saw the menu. Not covered: a launch onto a busy device with replace.

## `Z-ENDPOINT`: endpoint, ids and ping

Claim: `ws://<host>:7497/api/v0.1`, string ids, and the text `ping` is answered with `pong`.

1. Connect with `websocat ws://192.0.2.10:7497/api/v0.1`.
2. Send the plain text `ping`.
3. Send `{"jsonrpc":"2.0","id":"abc","method":"version"}`.

Expected: `pong` for the first; for the second a response whose `id` is the string `"abc"`. The Cartridge card shows the device online and stays online for several minutes (it pings periodically).

Observed 2026-12-16: **verified**. The text `ping` was answered with `pong`, and `version` sent with a string id came back with the same string id and `{"version": "2.25.0", "platform": "mister"}`. Not covered: nobody watched the card stay online for several minutes.

## `Z-SEARCH-FIELDS`: media.search result shape

Claim: `media.search` results carry `mediaId`, `name`, `system.id` and `path`, and `relativePath` except for arcade subsystem rows.

1. Send `{"jsonrpc":"2.0","id":"1","method":"media.search","params":{"query":"a","maxResults":5}}`.
2. Inspect the objects in the result.

Expected: each carries `mediaId`, `name`, `system.id` and `path`, and `relativePath` unless the row belongs to an arcade subsystem (CPS1, CPS2, and so on). After a sync the Cartridge grid lists the library with correct titles and systems, with nothing missing, the sync log has no "skipped" warning, and it has one line counting the arcade rows left out as a second listing of an `Arcade` file.

Observed 2026-12-16: **the claim needs correcting; still unverified**. Every row carried `mediaId`, `name`, `path` and a nested `system` object with `id`; no row carried `systemId`. Rows also carried `titleId`, `zapScript`, `hasCover` and `tags`. `relativePath` was present on 6062 of 7011 rows and absent on the 949 rows of twelve arcade subsystems (for example `CPS1` and `CPS2`), whose `path` is an `.mra` file that is also listed, with a `relativePath`, under `Arcade`. `media.meta` had no `relativePath` for those rows either. Cartridge's sync logged them as skipped. Nobody compared the grid against the library title by title.

## `C-RELPATH`: relative paths across devices

Claim: `relativePath` is `<system id>/<path inside the system folder>` and identical across devices that use one share.

1. For the same game on two MiSTers that share one library, run `media.search` on each and compare `relativePath` and `path`.
2. In Cartridge, find the game and open its sheet.

Expected: `relativePath` is the system id followed by the path inside the system folder (no `/media/fat/games/` prefix) and the same on both devices, and Cartridge shows one game available on both. If it is missing or differs, set `strip_prefixes` per device (README, "Device config") and check again.

Observed 2026-12-16: **partial; the claim needs correcting; still unverified**. `relativePath` began with the Zaparoo system id, then the path inside the system folder: `SNES/<folder>/<file>.zip/<file>.sfc` for a file under `/media/fat/games/SNES/`, `Arcade/<file>.mra` for a file under `/media/fat/_Arcade/`, and `Script/<file>.sh` for a file under `/media/fat/Scripts/`. So it is not system-folder-relative as the claim says. To finish: compare the same game on two MiSTers that share one library.

## `Z-RUN-WAITS`: run returns after the launch

Claim: `run` returns after the launch has happened, within 30 s.

1. Send `{"jsonrpc":"2.0","id":"1","method":"run","params":{"text":"<a game path from media.search>"}}` and time the reply.
2. Launch a game from Cartridge and time until the UI reports success.

Expected: the reply arrives after the game starts, in under 30 s, and Cartridge reports the launch only once the game is running (the device card shows it as now playing).

Observed 2026-12-16: **partial; still unverified**. The owner launched an arcade game from Cartridge and saw it start; the app reported success after "a few seconds", not timed. `media.history` afterwards showed the session. To finish: time a raw `run` and see whether the reply comes before or after the game is on screen, and confirm the device card shows it as now playing.

## `Z-STOP-MENU`: stop returns to the menu

Claim: `stop` returns the MiSTer to the menu, and `media.stopped` follows (or `media.active` becomes empty).

1. Launch a game, keep a `websocat` session open, and send `{"jsonrpc":"2.0","id":"1","method":"stop"}`.
2. Watch for a `media.stopped` notification, and send `media.active` afterwards.
3. In Cartridge, use **Return to menu**, and launch a game onto a busy device with replace.

Expected: the MiSTer shows its menu, `media.stopped` arrives within about 5 s (or `media.active` is empty), and Cartridge's card returns to idle and a replacing launch starts the new game.

Observed 2026-12-16: **partial; still unverified**. The owner used Return to menu in Cartridge and saw the MiSTer's menu. Some minutes later `media.active` returned `null`, `media` returned an empty `active` list, and the history entry had an `endedAt`. To finish: watch a raw session for the `media.stopped` notification after `stop`, confirm the card returns to idle, and launch onto a busy device with replace.

## `Z-HISTORY-PATH`: history paths match indexed paths

Claim: `media.history.mediaPath` and `media.active.mediaPath` equal the path the index reports.

1. Play a game, then send `media.history` and `media.active`.
2. Compare each `mediaPath` with the `path` of the same game from `media.search`.

Expected: byte-for-byte equal. In Cartridge the game appears under **Recently played** with the right title, and its device card shows it as now playing. If the paths differ, recently played will be empty or wrong.

Observed 2026-12-16: **partial; still unverified**. The three entries `media.history` returned each had a `mediaPath` byte-for-byte equal to the `path` of a row from `media.search` (one arcade `.mra`, two files inside `.zip` archives). History entries carry `systemId` (flat, unlike search rows) and their own `relativePath`. To finish: read `media.active` while a game is running and compare its `mediaPath`, and look at Recently played in Cartridge.

## `Z-INDEXING`: indexing completion

Claim: `media.indexing` signals completion in a detectable way (a notification with `indexing` false).

1. Keep a `websocat` session open and start a re-index from Zaparoo's web UI (`http://192.0.2.10:7497/app/`).
2. Watch the notifications until it finishes.

Expected: `media.indexing` notifications arrive while it runs, and a final one has `indexing: false`. Cartridge then syncs that device by itself, and new games appear without pressing Sync now.

Not run on 2026-12-16.

## `Z-IMAGE`: media.image inline

Claim: `media.image` with inline delivery returns base64 data and a `contentType`, and returns an error or an empty result when the game has no art.

1. For a game with art on the share, send `{"jsonrpc":"2.0","id":"1","method":"media.image","params":{"mediaId":<id>,"imageTypes":["boxart","cover"],"maxSize":512,"delivery":"inline"}}`.
2. Repeat for a game without art.

Expected: the first returns base64 data and a `contentType` such as `image/png`, and Cartridge shows it as the cover. The second returns an error or empty data, and Cartridge falls back to libretro-thumbnails (`ART_ONLINE=1`) or a generated tile.

Observed 2026-12-16: **verified**. For a game with art, `media.image` inline returned base64 `data` with `contentType` `image/jpeg` (also `delivery`, `extension` and `typeTag`). For a game without art it returned an error: code `1`, message `no image found for media: ...`, `data.category` `not_found`. Not covered: nobody checked that Cartridge showed that image as the cover.

## `Z-ENC-ERROR`: encryption-required rejection

Claim: when Core requires encryption, it rejects plaintext requests with error code `-32002`.

1. On the MiSTer, turn encryption on in Zaparoo Core's configuration and restart Core. (Which file and setting does this is itself unverified: check Zaparoo's documentation. Record the real name in the README's troubleshooting row.)
2. Send `{"jsonrpc":"2.0","id":"1","method":"version"}` from `websocat`.
3. Look at the device card in Cartridge.
4. Turn encryption off again and restart Core. Confirm that `encryption = false` is really the setting; if not, fix the README.

Expected: an error response with code `-32002`; the card shows the state **Needs pairing** with the message "Office needs pairing: Zaparoo's encryption is on and Cartridge can't pair yet. Turn encryption off in Zaparoo's config (see the README).", and goes back online after step 4.

Not run on 2026-12-16.

## `L-THUMB-URL`: libretro-thumbnails URL rule

Claim: art lives at `https://thumbnails.libretro.com/<Playlist Name>/Named_Boxarts/<Name>.png`, where `<Name>` is the ROM file name without its extension, with `` & * / : ` < > ? \ | " `` replaced by `_`.

1. Pick games from at least three systems, one whose file name contains a reserved character (for example `:` or `&`).
2. Build the URL by hand from the playlist name (for example `Nintendo - Super Nintendo Entertainment System`) and the ROM file name (without its extension), and request it with `curl -I`.
3. Run Cartridge with `ART_ONLINE=1` and look at those games' covers.

Expected: `200 image/png` for files the repository has, and the same covers appear in Cartridge. A file name whose reserved characters were replaced with `_` resolves; if it doesn't, the replacement rule in `src/cartridge/art.py` is wrong. A miss is a generated tile, not an error.

Not run on 2026-12-16.

## `Z-BATO-LEGACY`: unauthenticated LAN access on Batocera

Claim: Batocera Core admits unauthenticated plaintext LAN clients for every allow-listed method.

1. With Zaparoo's API key and encryption unconfigured on the Batocera machine, run `websocat ws://192.0.2.12:7497/api/v0.1`.
2. Send `{"jsonrpc":"2.0","id":"1","method":"version"}`, then the same with `"method":"media"`, `"systems"`, `"launchers"`, `"media.search"` (params `{"query":"a"}`), `"media.meta"` (params `{"mediaId":<an id from the search>}`), `"media.image"` (params `{"mediaId":<id>,"imageTypes":["boxart","cover"],"maxSize":512,"delivery":"inline"}`), `"media.active"` and `"media.history"`.
3. In Cartridge, open `game-room`, run a sync, launch a game, return to menu.

Expected: every call returns a `result` (or, for `media.image` on a game without art, a not-found error), never an authentication or permission error; `version` reports `"platform": "batocera"`; and the Cartridge steps work with no credentials configured. If Core refuses, `auth: paired` is needed, which Cartridge doesn't have yet.

Not run yet.

## `Z-BATO-SEARCH`: media.search rows on Batocera

Claim: on Batocera, `media.search` rows carry `mediaId`, `name`, `system.id` and `path`, with `path` under `/userdata/roms/<folder>/`.

1. Send `{"jsonrpc":"2.0","id":"1","method":"media.search","params":{"systems":["Genesis"],"maxResults":5}}`, and the same for `SNES` and `Arcade`.
2. Inspect the rows, and compare a few `path` values with the files on the machine (`ls /userdata/roms/megadrive` over SSH, or Batocera's file manager).
3. Record what `relativePath` looks like, if present: does it start with the folder (`megadrive/...`), the system id (`Genesis/...`), or neither?
4. In Cartridge, press **Sync now** on `game-room` and read the service log.

Expected: every row carries `mediaId`, `name`, a nested `system` object with `id`, and a `path` starting `/userdata/roms/<folder>/`. The sync succeeds with no "skipped" warning, and the grid lists the Batocera library with correct titles. If paths live under another root, set `strip_prefixes` on the device to that root and fix the README and this claim. If `relativePath` is `<system id>/<path inside the system folder>`, note it: `strip_prefixes: []` would then work too.

Not run yet.

## `Z-BATO-SYSTEMS`: system ids agree across platforms

Claim: Core on Batocera gives a console the same system id as on MiSTer (`Genesis` for the `megadrive` folder).

1. Send `{"jsonrpc":"2.0","id":"1","method":"systems"}` to the Batocera machine and to a MiSTer, and compare the ids of the systems both have.
2. Pick a game that is on both machines at the same path inside the system folder, for example `megadrive/<file>.md` on Batocera and `Genesis/<file>.md` on the MiSTer, and send `media.search` with its name to each. Compare `system.id`.
3. In Cartridge, sync both devices, find the game and open its sheet.

Expected: the ids are equal (`Genesis` on both, not `megadrive`), and the sheet shows one game available on both devices. A game at a different sub-path on each machine shows as two games, as the README says. If the ids differ, games on both machines show twice: record the mapping here, and the identity rule in spec 6.2 needs a change.

Not run yet.

## `Z-BATO-RUN`: launch and stop under EmulationStation

Claim: on Batocera, `run` returns after the game starts under EmulationStation, and `stop` returns to EmulationStation with `media.stopped` following.

1. Keep a `websocat` session open. Get a game's `zapScript` with `{"jsonrpc":"2.0","id":"1","method":"media.meta","params":{"mediaId":<id>}}`, then send `{"jsonrpc":"2.0","id":"2","method":"run","params":{"text":"<that zapScript>"}}` and time the reply against the screen.
2. Send `{"jsonrpc":"2.0","id":"3","method":"media.active"}` while the game runs, and compare its `mediaPath` with the game's `path` from `media.search` (`Z-HISTORY-PATH` on Batocera).
3. Send `{"jsonrpc":"2.0","id":"4","method":"stop"}`, watch for a `media.stopped` notification, and send `media.active` again.
4. In Cartridge: **Play on Game Room**, check the card shows the game as now playing, launch another game onto it with replace, then **Return to menu**. Check **Recently played** afterwards.

Expected: the `run` reply arrives after the game is on screen, within 30 s; `media.active` names the game with the indexed path; after `stop` the emulator closes, EmulationStation is back, `media.stopped` arrives within about 5 s (or `media.active` is `null`); and in Cartridge the card follows each step and the game appears under Recently played. If `stop` doesn't close the emulator, Batocera needs the `EmulationStationTarget` fallback (spec 11).

Not run yet.

## `Z-HASCOVER`: hasCover on search rows

Claim: a `media.search` row's `hasCover` is true when `media.image` has art for that row, and false when it has none. Cartridge uses it to retry a remembered miss after a sync and to skip `media.image` for a game the device says has no cover.

1. Pick one game whose `hasCover` is true and one whose `hasCover` is false from `{"jsonrpc":"2.0","id":"1","method":"media.search","params":{"query":"<title>","maxResults":5}}`, and send `media.image` for each as in `Z-IMAGE`.
2. Repeat for a handful of games across systems, and look for a game whose `hasCover` is false but whose `media.image` returns art.
3. Add art for a game on the device (for example by running the device's art updater), run Core's media update so it indexes the new file, then press **Sync now** in Cartridge and open the game's tile.

Expected: `hasCover` true always comes with art from `media.image`, and `hasCover` false with an error. After step 3 the sync flips that game's `hasCover` to true and the tile shows the device's cover without waiting 7 days; a tile that showed libretro art changes to the device's. If any false row has art, remove the skip in `ArtCache._from_device` and record what the device does here.

Observed on a real MiSTer before this check was written: `hasCover` was true on 5,269 of 6,062 rows, and `media.image` returned a JPEG for all 96 true rows sampled across eight systems. Not covered: no false row was checked, and nobody added art and synced.

## `Z-HISTORY-PAGES`: every session, in pages

Claim: without `distinctMedia`, `media.history` returns every session newest first, and `pagination.nextCursor`, passed back as `cursor`, returns the next page. Stats read history this way, stopping at the first page they already have.

1. Play the same game twice, then send `{"jsonrpc":"2.0","id":"1","method":"media.history","params":{"limit":2}}`.
2. Read the `pagination` object. If `hasNextPage` is true, send the same call with `"cursor": "<nextCursor>"`.
3. Repeat until `hasNextPage` is false, and compare the sessions with the device's own record (the Zaparoo web UI).

Expected: both sessions of the game are listed (not just the newest), newest first, and following the cursor reaches every session once, without repeats. Each entry has `startedAt`, `endedAt` and `playTime`. In Cartridge, **Stats** over all time counts both sessions. If the cursor is named differently or ignored, Cartridge reads one page only (or the same page again until the page cap): record the real parameter here and in `src/cartridge/targets/zaparoo.py`.

Seen 2026-12-17 (a real MiSTer, Core 2.25.0): entries carry `startedAt`, `endedAt` and `playTime`, and the reply has a `pagination` object with `hasNextPage` and `pageSize`. Not run: the cursor name, and following it. Still unverified.

## `Z-HISTORY-RUNNING`: a session that is still running

Claim: a session still running has no `endedAt`, and a later `media.history` read gives the same `startedAt` with its `endedAt` and final `playTime`. Cartridge stores the running session as it is and updates it on a later read, so it is never counted twice.

1. Start a game and, while it runs, send `{"jsonrpc":"2.0","id":"1","method":"media.history","params":{"limit":5}}`. Note whether the running session is listed, and its `endedAt` and `playTime`.
2. Return to the menu and send the same call. Compare the entry with the same `startedAt`.

Expected: either the running session is absent until it ends, or it is listed without `endedAt`; after it ends the entry with that `startedAt` has `endedAt` and the final `playTime`. A different `startedAt` after the end would make the session count twice: record it here, and key sessions on something else.

Not run yet.

## `Z-TAGS`: tags on search rows

Claim: a `media.search` row's `tags` is a list of `{"type", "tag", "label"?}`. A `year` tag starts with a four-digit year, a `players` tag is a number (or a word such as `simultaneous`, which Cartridge ignores), a `genre` tag's top level is what comes before `:` (`shmup:v` is a `shmup`), and `developer` and `arcadeboard` tags are short names, with a `label` when there is a nicer one. Cartridge keeps these at each sync and builds the genre, players, decade and board filters from them.

Seen on the 2026-12-16 run, before this check was written: every row carried `tags`; the types counted over 7011 rows were `genre` 14819, `players` 14626, `input` 10139, `year` 6839, `developer` 6836, `region` 6800, `arcadeboard` 4369 and `publisher` 4328. The shapes `{"type": "players", "tag": "2"}`, `{"type": "players", "tag": "simultaneous"}`, `{"type": "genre", "tag": "shmup:v"}` and `{"type": "developer", "tag": "capcom", "label": "Capcom"}` were seen. Not seen: the form of a `year` value, or of an `arcadeboard` value.

1. Send `{"jsonrpc":"2.0","id":"1","method":"media.search","params":{"systems":["Arcade"],"maxResults":20}}` and note every `year`, `players` and `arcadeboard` tag.
2. Repeat for `SNES` and `Genesis`.
3. Sync in Cartridge, open the Arcade system and compare the Genre, Players, Decade and Board chips with what you noted.

Expected: years read `1991` (or start with it), players are whole numbers, and each game has one board, or a board and a more specific one. If a board comes as a family and a member (`capcom` and `capcom:cps1`), both show as chips: record it here and decide whether the board filter should keep only one. If a year comes in another form, fix `parse_tags`.

Not run yet.

## `Z-META-ABOUT`: description and picture kinds in media.meta

Claim: `media.meta {mediaId}` gives the game's description as `media.title.properties["property:description"]` (a string) and the kinds of picture Core can serve as `availableImageTypes`, on the media or on its title. The launch sheet's About section shows the description and offers the screenshot and title shot only when they are listed.

1. Pick a game whose description shows in Zaparoo's own app, and send `{"jsonrpc":"2.0","id":"1","method":"media.meta","params":{"mediaId":<id>}}`.
2. Note where the description and `availableImageTypes` are, and their exact shape (a string, or an object with a value).
3. Open the game's sheet in Cartridge while the device is on.

Expected: the sheet shows the same description, as plain text, and a screenshot and title shot when `availableImageTypes` lists them. If the description sits elsewhere, or `properties` is a list of another shape, change `_property` in `targets/zaparoo.py` and record the shape here.

Not run yet.

## `Z-IMAGE-TYPES`: media.image by picture kind

Claim: `media.image {mediaId, imageTypes: ["screenshot"], maxSize, delivery: "inline"}` returns a screenshot (and `["titleshot"]` a title shot), never the box art in its place, and an error or empty result when the game has none of that kind. Cartridge keeps these pictures apart from covers and asks only for kinds `media.meta` listed.

1. For the game from `Z-META-ABOUT`, send `media.image` with `imageTypes` `["screenshot"]`, then `["titleshot"]`, then `["boxart"]`, and save each picture.
2. Send `["screenshot"]` for a game whose `availableImageTypes` lacks `screenshot`.

Expected: three different pictures in step 1, and an error or empty data in step 2. If Core falls back to box art for a missing kind, the sheet would show the cover twice: record it here and compare the bytes with the cover before keeping a shot.

Not run yet.
