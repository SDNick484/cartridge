"""Browser smoke tests against `cartridge simulate` (spec 10, 1). Run with `pytest -m e2e`."""

from __future__ import annotations

import json
import re
import time
import urllib.request
import uuid
from collections.abc import Callable

import pytest
from playwright.sync_api import Locator, Page, Request, Route, expect

from cartridge.sim.fake_zaparoo import tiny_png

pytestmark = pytest.mark.e2e

OpenPage = Callable[..., Page]


def no_console_problems(page: Page, allowed: tuple[str, ...] = ()) -> None:
    """Includes CSP violations, which Chromium reports as console errors."""
    problems = [p for p in page.problems if p not in allowed]  # type: ignore[attr-defined]
    assert problems == []


def tiles(page: Page) -> Locator:
    return page.locator(".tile")


def pick_device(page: Page, label: str) -> None:
    page.locator("#device-pill").click()
    page.locator("#device-sheet").get_by_role("button", name=f"Use {label}").click()
    expect(page.locator("#device-pill")).to_contain_text(label)


def open_game(page: Page, title: str) -> None:
    page.locator(".tile", has_text=title).first.click()
    expect(page.locator("#game-sheet")).to_be_visible()


def test_phone_grid(server: str, open_page: OpenPage) -> None:
    page = open_page(server)
    expect(tiles(page).first).to_be_visible()
    ys = [round(t.bounding_box()["y"]) for t in tiles(page).all()[:6]]  # type: ignore[index]
    assert ys.count(ys[0]) >= 3
    assert page.evaluate("document.documentElement.scrollWidth") <= 412
    no_console_problems(page)


def test_pick_device_then_launch(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    open_game(page, "Super Metroid")
    play = page.locator("#play")
    expect(play).to_be_disabled()
    expect(page.locator("#game-sheet")).to_contain_text("Choose a device")
    page.keyboard.press("Escape")
    pick_device(page, "Family Room")
    open_game(page, "Super Metroid")
    expect(play).to_be_enabled()
    play.click()
    expect(page.locator("#toast")).to_contain_text("Super Metroid")
    page.locator("#device-pill").click()
    expect(page.locator("#device-sheet")).to_contain_text("Now playing: Super Metroid")
    no_console_problems(page)


def metroid_versions(page: Page, base: str) -> list[dict[str, object]]:
    games = page.request.get(f"{base}/api/games?q=metroid").json()["games"]
    assert len(games) == 1
    return games[0]["variants"]  # type: ignore[no-any-return]


def now_playing_game(page: Page, base: str, device: str) -> object:
    devices = page.request.get(f"{base}/api/devices").json()
    playing = next(d for d in devices if d["name"] == device)["now_playing"]
    return playing and playing["game"]


def test_one_tile_per_game_pick_a_version_and_launch(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    usa, europe = metroid_versions(page, fresh_server)
    pick_device(page, "Office")
    page.get_by_label("Only games for Office").uncheck()
    page.locator("#search").fill("metroid")
    expect(tiles(page)).to_have_count(1)  # two files, one game
    expect(tiles(page).first).to_contain_text("2 versions")
    open_game(page, "Super Metroid")
    picker = page.locator("#sheet-versions")
    expect(picker.get_by_role("button")).to_have_text(["USA", "Europe"])
    expect(picker.get_by_role("button", name="USA")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#play")).to_be_enabled()
    picker.get_by_role("button", name="Europe").click()
    expect(picker.get_by_role("button", name="Europe")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#play")).to_be_disabled()  # that version isn't on Office
    expect(page.locator("#play-reason")).to_have_text("Super Metroid (Europe) isn't on Office.")
    expect(page.locator("#sheet-devices")).to_contain_text("Office: not on this device")
    page.keyboard.press("Escape")
    pick_device(page, "Family Room")
    open_game(page, "Super Metroid")
    picker.get_by_role("button", name="Europe").click()
    page.locator("#play").click()
    expect(page.locator("#toast")).to_contain_text("Started Super Metroid (Europe) on Family Room.")
    page.wait_for_function(
        "id => fetch('/api/devices').then(r => r.json())"
        ".then(ds => ds.some(d => d.now_playing && d.now_playing.game === id))",
        arg=europe["id"],
    )
    assert now_playing_game(page, fresh_server, "family-room") == europe["id"] != usa["id"]
    no_console_problems(page)


def test_version_picker_with_a_d_pad(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server + "/?tv=1", 1920, 1080)
    _usa, europe = metroid_versions(page, fresh_server)
    pick_device(page, "Family Room")
    page.locator("#search").fill("metroid")
    expect(tiles(page)).to_have_count(1)
    tiles(page).first.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#game-sheet")).to_be_visible()
    expect(page.locator("#play")).to_be_focused()
    for _ in range(6):  # up from Play until a version has focus
        if page.evaluate("document.activeElement.classList.contains('version')"):
            break
        page.keyboard.press("ArrowUp")
    for _ in range(3):
        if page.evaluate("document.activeElement.dataset.id") == europe["id"]:
            break
        page.keyboard.press("ArrowRight")
    assert page.evaluate("document.activeElement.dataset.id") == europe["id"]
    page.keyboard.press("Enter")
    focused = page.locator("#sheet-versions button:focus")
    expect(focused).to_have_attribute("aria-pressed", "true")  # still focused after the re-render
    for _ in range(6):
        if page.evaluate("document.activeElement.id") == "play":
            break
        page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    expect(page.locator("#toast")).to_contain_text("Started Super Metroid (Europe) on Family Room.")
    no_console_problems(page)


def test_unanswered_pre_launch_hook_still_launches_with_a_note(
    unanswered_hook_server: str, open_page: OpenPage
) -> None:
    page = open_page(unanswered_hook_server)
    pick_device(page, "Family Room")
    open_game(page, "Super Metroid")
    page.locator("#play").click()
    expect(page.locator("#toast")).to_contain_text(
        "Started Super Metroid on Family Room, but the pre-launch hook did not answer."
    )
    page.locator("#device-pill").click()
    expect(page.locator("#device-sheet")).to_contain_text("Now playing: Super Metroid")
    no_console_problems(page)


def test_replace_confirm(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    pick_device(page, "Family Room")
    open_game(page, "Super Metroid")
    page.locator("#play").click()
    expect(page.locator("#toast")).to_contain_text("Super Metroid")
    open_game(page, "Gunstar Heroes")
    page.locator("#play").click()
    confirm = page.locator("#confirm-sheet")
    expect(confirm).to_contain_text("is running on Family Room. Replace it? Unsaved progress will be lost.")
    confirm.get_by_role("button", name="Replace").click()
    expect(page.locator("#toast")).to_contain_text("Gunstar Heroes")
    page.locator("#device-pill").click()
    expect(page.locator("#device-sheet")).to_contain_text("Now playing: Gunstar Heroes")
    # The 409 that asks for confirmation is the one expected failed request.
    no_console_problems(
        page, allowed=("Failed to load resource: the server responded with a status of 409 (Conflict)",)
    )


def test_filter_and_search(server: str, open_page: OpenPage) -> None:
    page = open_page(server)
    expect(tiles(page).first).to_be_visible()
    all_count = tiles(page).count()
    page.locator('.chip[data-key="system:SNES"]').click()
    # Wait for the filtered grid itself: the tile count also drops while the grid is being redrawn.
    page.wait_for_function(
        "n => { const t = [...document.querySelectorAll('.tile .tile-sub')];"
        " return t.length > 0 && t.length < n && t.every(e => e.innerText === 'Super Nintendo'); }",
        arg=all_count,
    )
    systems = {t.locator(".tile-sub").inner_text() for t in tiles(page).all()}
    assert systems == {"Super Nintendo"}
    page.locator('.chip[data-key="all"]').click()
    page.locator("#search").fill("facade")
    expect(tiles(page)).to_have_count(1)
    expect(tiles(page).first).to_contain_text("Façade & Friends: Part II")
    no_console_problems(page)


def test_unavailable_reason(server: str, open_page: OpenPage) -> None:
    page = open_page(server)
    pick_device(page, "Office")
    toggle = page.get_by_label("Only games for Office")
    expect(toggle).to_be_checked()
    toggle.uncheck()
    gunstar = page.locator(".tile", has_text="Gunstar Heroes")
    expect(gunstar).to_contain_text("core not installed")
    expect(gunstar).to_have_class(re.compile("unavailable"))
    no_console_problems(page)


def test_tv_keyboard_only(server: str, open_page: OpenPage) -> None:
    page = open_page(server + "/?tv=1", 1920, 1080)
    expect(page.locator("body")).to_have_class(re.compile(r"\btv\b"))
    expect(tiles(page).first).to_be_visible()
    for _ in range(30):  # reach the first tile with Tab alone
        page.keyboard.press("Tab")
        if page.evaluate("document.activeElement.classList.contains('tile')"):
            break
    first = page.evaluate("document.activeElement.dataset.id")
    assert first
    page.keyboard.press("ArrowRight")
    second = page.evaluate("document.activeElement.dataset.id")
    assert second and second != first
    page.keyboard.press("ArrowDown")
    third = page.evaluate("document.activeElement.dataset.id")
    assert third and third != second
    page.keyboard.press("Enter")
    expect(page.locator("#game-sheet")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#game-sheet")).not_to_be_visible()
    assert page.evaluate("document.activeElement.dataset.id") == third
    assert page.evaluate("document.documentElement.scrollWidth") <= 1920
    no_console_problems(page)


def test_storage_blocked(server: str, open_page: OpenPage) -> None:
    blocked = """
      Object.defineProperty(window, 'localStorage', {
        get() { throw new DOMException('blocked', 'SecurityError'); },
      });
    """
    page = open_page(server, init_script=blocked)
    expect(tiles(page).first).to_be_visible()
    pick_device(page, "Family Room")
    no_console_problems(page)


WATCH_SYNC = """
  window.__finished = [];
  window.__ready = false;
  const es = new EventSource('/api/events');
  es.addEventListener('hello', () => { window.__ready = true; });
  es.addEventListener('sync.finished', (e) => window.__finished.push(e.data));
"""


def watch_sync(page: Page) -> None:
    """Records sync.finished frames; waits for the stream so a fast sync can't finish before it listens."""
    page.evaluate(WATCH_SYNC)
    page.wait_for_function("() => window.__ready")


def request_sync(page: Page, base: str, device: str) -> None:
    r = page.request.post(
        f"{base}/api/devices/{device}/sync",
        headers={"Content-Type": "application/json", "X-Cartridge": "1"},
        data="{}",
    )
    assert r.status == 202


def test_sync_finished_keeps_tv_focus(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server + "/?tv=1", 1920, 1080)
    expect(tiles(page).first).to_be_visible()
    for _ in range(30):
        page.keyboard.press("Tab")
        if page.evaluate("document.activeElement.classList.contains('tile')"):
            break
    page.keyboard.press("ArrowRight")
    focused = page.evaluate("document.activeElement.dataset.id")
    assert focused
    watch_sync(page)
    request_sync(page, fresh_server, "family-room")
    page.wait_for_function("() => window.__finished.length > 0")
    assert '"added":0' in page.evaluate("window.__finished[0]")
    page.wait_for_timeout(500)  # let the app's own handler run
    assert page.evaluate("document.activeElement.dataset.id") == focused
    no_console_problems(page)


def test_sync_now_keeps_focus_in_device_sheet(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    expect(tiles(page).first).to_be_visible()
    watch_sync(page)
    page.locator("#device-pill").click()
    sync = page.locator('.device-card[data-device="family-room"] [data-role="sync"]')
    sync.click()
    page.wait_for_function("() => window.__finished.length > 0")
    page.wait_for_timeout(500)
    assert page.evaluate("document.activeElement.closest('#device-sheet') !== null")
    assert page.evaluate("document.activeElement.tagName") == "BUTTON"
    expect(sync).to_be_focused()
    no_console_problems(page)


def test_sheet_reason_for_a_game_not_on_the_device(server: str, open_page: OpenPage) -> None:
    page = open_page(server)
    pick_device(page, "Office")
    page.get_by_label("Only games for Office").uncheck()
    open_game(page, "Family Only Quest")
    reason = page.locator("#play-reason")
    expect(reason).to_have_text("Family Only Quest isn't on Office.")
    expect(reason).not_to_contain_text("core")
    no_console_problems(page)


def test_misconfigured_device_is_never_offered(misconfigured_server: str, open_page: OpenPage) -> None:
    stale = "window.localStorage.setItem('cartridge.device', 'cabinet');"
    page = open_page(misconfigured_server, init_script=stale)
    expect(tiles(page).first).to_be_visible()  # the grid loads; the stale choice was ignored
    expect(page.locator("#device-pill")).to_contain_text("Choose a device")
    page.locator("#device-pill").click()
    sheet = page.locator("#device-sheet")
    expect(sheet.locator(".device-card", has_text="Cabinet")).to_contain_text("Misconfigured")
    expect(sheet.get_by_role("button", name="Use Cabinet")).to_have_count(0)
    expect(sheet.get_by_role("button", name="Use Office")).to_have_count(1)
    no_console_problems(page)


CABINET_PROBLEM = "Cabinet: platform 'retropie' isn't known; use mister or batocera."


def never_synced(page: Page, url: str, only: tuple[str, ...] | None = None) -> Locator:
    """Stand in for a catalog that has never synced (no games, /api/config saying so), optionally over fewer devices."""
    expect(tiles(page).first).to_be_visible()
    config = page.request.get(f"{url}/api/config").json()
    devices = [d for d in page.request.get(f"{url}/api/devices").json() if only is None or d["name"] in only]
    page.route("**/api/config", lambda r: r.fulfill(json={**config, "synced": False}))
    page.route("**/api/devices", lambda r: r.fulfill(json=devices))
    hello = f"event: hello\ndata: {json.dumps(devices)}\n\n"  # the live stream's snapshot must agree
    page.route("**/api/events", lambda r: r.fulfill(body=hello, content_type="text/event-stream"))
    page.route(re.compile(r".*/api/games\?.*"), lambda r: r.fulfill(json={"games": [], "total": 0}))
    page.reload()
    empty = page.locator("#empty")
    expect(empty).to_contain_text("Nothing has been indexed yet")
    return empty


def test_never_synced_shows_the_misconfiguration_not_sync(misconfigured_server: str, open_page: OpenPage) -> None:
    page = open_page(misconfigured_server)
    empty = never_synced(page, misconfigured_server)
    expect(empty.get_by_role("button", name="Sync Office")).to_have_count(1)
    expect(empty.get_by_role("button", name="Sync Cabinet")).to_have_count(0)
    expect(empty).to_contain_text(CABINET_PROBLEM)
    no_console_problems(page)


def test_never_synced_with_one_usable_device_says_sync_now(misconfigured_server: str, open_page: OpenPage) -> None:
    page = open_page(misconfigured_server)
    empty = never_synced(page, misconfigured_server, only=("office", "cabinet"))
    expect(empty.get_by_role("button")).to_have_count(1)
    expect(empty.get_by_role("button", name="Sync now")).to_have_count(1)  # a misconfigured device isn't counted
    no_console_problems(page)


def test_never_synced_with_only_misconfigured_devices_offers_no_sync(
    misconfigured_server: str, open_page: OpenPage
) -> None:
    page = open_page(misconfigured_server)
    empty = never_synced(page, misconfigured_server, only=("cabinet",))
    expect(empty.get_by_role("button")).to_have_count(0)
    expect(empty).to_contain_text(CABINET_PROBLEM)
    expect(empty).not_to_contain_text("Sync now")  # nothing to press
    no_console_problems(page)


def test_recent_shows_the_device_and_refreshes_live(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    expect(tiles(page).first).to_be_visible()
    page.locator('.chip[data-key="recent"]').click()
    expect(page.locator(".tile", has_text="Super Metroid")).to_contain_text("Family Room")
    expect(page.locator(".tile", has_text="Contra")).to_contain_text("Office")
    before = tiles(page).count()
    tiles(page).first.focus()
    headers = {"Content-Type": "application/json", "X-Cartridge": "1"}
    found = page.request.get(f"{fresh_server}/api/games?q=gunstar").json()["games"]
    body = {"device": "family-room", "game": found[0]["id"], "replace": False, "request_id": str(uuid.uuid4())}
    launched = page.request.post(f"{fresh_server}/api/launch", headers=headers, data=json.dumps(body))
    assert launched.status == 200
    assert page.request.post(f"{fresh_server}/api/devices/family-room/menu", headers=headers, data="{}").status == 200
    expect(tiles(page)).to_have_count(before + 1)  # history was ingested; the open view refreshed itself
    expect(page.locator(".tile", has_text="Gunstar Heroes")).to_contain_text("Family Room")
    assert page.evaluate("document.activeElement.classList.contains('tile')")
    no_console_problems(page)


def chip(page: Page, key: str) -> Locator:
    return page.locator(f'.chip[data-key="{key}"]')


def test_pressing_the_active_chip_again_returns_to_all_games(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    expect(tiles(page).first).to_be_visible()
    all_count = tiles(page).count()
    headers = {"Content-Type": "application/json", "X-Cartridge": "1"}
    found = page.request.get(f"{fresh_server}/api/games?q=gunstar").json()["games"]
    assert page.request.post(f"{fresh_server}/api/favorites/{found[0]['id']}", headers=headers).status == 200

    # A system chip: the first press narrows the grid, the second releases it.
    chip(page, "system:SNES").click()
    page.wait_for_function(
        "n => { const t = [...document.querySelectorAll('.tile .tile-sub')];"
        " return t.length > 0 && t.length < n && t.every(e => e.innerText === 'Super Nintendo'); }",
        arg=all_count,
    )
    chip(page, "system:SNES").click()
    expect(chip(page, "all")).to_have_attribute("aria-pressed", "true")
    expect(chip(page, "system:SNES")).to_have_attribute("aria-pressed", "false")
    page.wait_for_function(
        "() => [...document.querySelectorAll('.tile .tile-sub')].some(e => e.innerText !== 'Super Nintendo')"
    )
    assert {t.locator(".tile-sub").inner_text() for t in tiles(page).all()} - {"Super Nintendo"}
    expect(chip(page, "system:SNES")).to_be_focused()

    # Favorites behaves the same way.
    chip(page, "favorites").click()
    expect(tiles(page)).to_have_count(1)
    expect(tiles(page).first).to_contain_text("Gunstar Heroes")
    chip(page, "favorites").click()
    expect(chip(page, "all")).to_have_attribute("aria-pressed", "true")
    expect(chip(page, "favorites")).to_have_attribute("aria-pressed", "false")
    expect(tiles(page)).to_have_count(all_count)
    no_console_problems(page)


def test_pressing_all_games_twice_leaves_the_grid_alone(server: str, open_page: OpenPage) -> None:
    page = open_page(server)
    expect(tiles(page).first).to_be_visible()
    page.wait_for_load_state("networkidle")  # no startup request may land in the window the test watches
    before = tiles(page).count()
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url) if "/api/games" in r.url else None)
    chip(page, "all").click()
    chip(page, "all").click()
    expect(chip(page, "all")).to_have_attribute("aria-pressed", "true")
    expect(tiles(page)).to_have_count(before)
    assert requests == []
    no_console_problems(page)


def test_surprise_me_opens_a_game_of_the_chosen_system_and_never_launches(
    fresh_server: str, open_page: OpenPage
) -> None:
    page = open_page(fresh_server + "/?tv=1", 1920, 1080)
    expect(tiles(page).first).to_be_visible()
    pick_device(page, "Family Room")
    chip(page, "system:SNES").click()
    expect(chip(page, "system:SNES")).to_have_attribute("aria-pressed", "true")
    expect(tiles(page).first).to_be_visible()
    sheet = page.locator("#game-sheet")
    # The button is a plain control in the header, so a D-pad (focus then Enter) reaches it.
    page.locator("#surprise").focus()
    with page.expect_response(lambda r: "/api/games/random" in r.url and r.status == 200):
        page.keyboard.press("Enter")
    expect(sheet).to_be_visible()
    expect(page.locator("#sheet-system")).to_have_text("Super Nintendo")
    # From the sheet, its own button picks another, still inside the system.
    for _ in range(3):
        with page.expect_response(lambda r: "/api/games/random" in r.url and r.status == 200):
            page.locator("#surprise-again").click()
        expect(page.locator("#sheet-system")).to_have_text("Super Nintendo")
    assert now_playing_game(page, fresh_server, "family-room") is None  # opening a sheet launches nothing
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    # An ordinary open has no pick button.
    open_game(page, "Super Metroid")
    expect(page.locator("#surprise-again")).to_be_hidden()
    no_console_problems(page)


def test_stats_switch_the_period_and_open_a_game(server: str, open_page: OpenPage) -> None:
    page = open_page(server)
    expect(tiles(page).first).to_be_visible()
    # Continue playing: the last distinct games, newest first, above a grid that is all there still.
    row = page.locator("#continue .card")
    expect(row.first).to_contain_text("Contra")
    expect(row.nth(1)).to_contain_text("Super Metroid")
    expect(page.locator("#continue")).to_be_visible()

    page.locator("#stats-open").click()
    sheet = page.locator("#stats-sheet")
    expect(sheet).to_be_visible()
    # The simulated sessions are from November 2026: a week of them is none, all time is all of them.
    page.locator('#stats-period [data-period="7d"]').click()
    expect(page.locator('#stats-period [data-period="7d"]')).to_have_attribute("aria-pressed", "true")
    expect(sheet).to_contain_text("Nothing has been played in this period.")
    page.locator('#stats-period [data-period="all"]').click()
    expect(sheet.get_by_role("heading", name="Most played by time")).to_be_visible()
    expect(sheet.locator(".stat-row").first).to_contain_text("Super Metroid")
    expect(sheet).to_contain_text("Time by device")
    expect(sheet).to_contain_text("Family Room")

    sheet.locator(".stat-row", has_text="Contra").first.click()
    expect(page.locator("#game-sheet")).to_be_visible()
    expect(page.locator("#sheet-title")).to_have_text("Contra")
    no_console_problems(page)  # the bars are sized through the style object: no CSP violation


def test_stats_library_section_counts_and_opens_a_system(server: str, open_page: OpenPage) -> None:
    page = open_page(server)
    expect(tiles(page).first).to_be_visible()
    page.locator("#stats-open").click()
    sheet = page.locator("#stats-sheet")
    # The Library section does not depend on the period: there is no play in a week, and it still shows.
    page.locator('#stats-period [data-period="7d"]').click()
    expect(sheet).to_contain_text("Nothing has been played in this period.")
    library = sheet.locator(".stats-block", has=page.get_by_role("heading", name="Library", exact=True))
    expect(library).to_be_visible()
    figures = {
        label: library.locator(".figure", has_text=label).locator(".figure-value")
        for label in ("systems", "games", "versions", "favorites", "never played")
    }
    # The simulated devices: 3 systems, 7 games in 8 files; Super Metroid has two versions on one device.
    expect(figures["systems"]).to_have_text("3")
    expect(figures["games"]).to_have_text("7")
    expect(figures["versions"]).to_have_text("8")
    expect(figures["never played"]).to_have_text("4")
    expect(library.locator("[data-system]")).to_have_count(3)
    expect(library.locator('[data-system="SNES"]')).to_contain_text("3 games")
    expect(library.locator('[data-system="Genesis"]')).to_contain_text("2 games")
    expect(library).to_contain_text("Family Room")
    expect(library).to_contain_text("1 only here")
    expect(library).to_contain_text("Covers:")
    # The period switch leaves it as it was.
    page.locator('#stats-period [data-period="all"]').click()
    expect(library.locator(".figure", has_text="games").locator(".figure-value")).to_have_text("7")

    library.locator('[data-system="Genesis"]').click()
    expect(sheet).not_to_be_visible()
    expect(page.locator('#chips [data-key="system:Genesis"]')).to_have_attribute("aria-pressed", "true")
    expect(tiles(page)).to_have_count(2)
    no_console_problems(page)


def test_stats_library_row_opens_a_system_that_is_not_on_the_ribbon(ribbon_server: str, open_page: OpenPage) -> None:
    page = open_page(ribbon_server)
    expect(tiles(page).first).to_be_visible()
    page.locator("#search").fill("family only")  # a search is cleared when a system is opened
    expect(tiles(page)).to_have_count(1)
    page.locator("#stats-open").click()
    page.locator('#stats-sheet [data-system="NES"]').click()
    expect(page.locator("#stats-sheet")).not_to_be_visible()
    expect(page.locator("#view-title")).to_have_text("NES")
    expect(page.locator("#search")).to_have_value("")
    expect(tiles(page)).to_have_count(2)  # Contra and Family Only Quest: the whole system, as the row counted
    expect(page.locator("#view-back")).to_be_focused()
    no_console_problems(page)


def test_stats_and_continue_playing_by_keyboard_in_tv_mode(server: str, open_page: OpenPage) -> None:
    page = open_page(f"{server}/?tv=1", width=1280, height=720)
    expect(page.locator("#continue .card").first).to_be_visible()
    page.locator("#stats-open").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#stats-sheet")).to_be_visible()
    page.locator('#stats-period [data-period="all"]').focus()
    page.keyboard.press("Enter")
    # A game row, not a Library system row: those are there in every period, so they say nothing about the answer.
    expect(page.locator("#stats-sheet button.stat-row:not([data-system])").first).to_be_visible()
    on_game_row = "document.activeElement.matches('button.stat-row:not([data-system])')"
    for _ in range(8):  # arrows walk from the period switch down to the first game
        page.keyboard.press("ArrowDown")
        if page.evaluate(on_game_row):
            break
    assert page.evaluate(on_game_row)
    page.keyboard.press("Enter")
    expect(page.locator("#game-sheet")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#game-sheet")).not_to_be_visible()
    expect(page.locator("#stats-sheet")).to_be_visible()  # back on the list, not out of it
    no_console_problems(page)


def test_ribbon_pins_systems_and_others_lists_the_rest(ribbon_server: str, open_page: OpenPage) -> None:
    page = open_page(ribbon_server + "/?tv=1", 1920, 1080)
    expect(tiles(page).first).to_be_visible()
    keys = [c.get_attribute("data-key") for c in page.locator("#chips .chip").all()]  # the ribbon only
    assert keys == ["all", "favorites", "recent", "system:Genesis", "system:SNES", "others"]  # ribbon order, not A-Z
    expect(chip(page, "others")).to_have_text("Others")
    page.wait_for_load_state("networkidle")

    def systems_shown() -> set[str]:
        return {t.locator(".tile-sub").first.inner_text() for t in tiles(page).all()}

    # The home grid has no game from the third system; Surprise me there is limited the same way.
    assert systems_shown() == {"Genesis", "Super Nintendo"}
    for _ in range(4):
        with page.expect_response(lambda r: "/api/games/random" in r.url and "pinned=1" in r.url and r.status == 200):
            page.locator("#surprise").click()
        expect(page.locator("#game-sheet")).to_be_visible()
        assert page.locator("#sheet-system").inner_text() in {"Genesis", "Super Nintendo"}
        page.keyboard.press("Escape")
        expect(page.locator("#game-sheet")).to_be_hidden()

    # Search covers the whole library.
    page.locator("#search").fill("family only")
    expect(tiles(page)).to_have_count(1)
    expect(tiles(page).first).to_contain_text("Family Only Quest")
    page.locator("#search").fill("")
    expect(tiles(page)).not_to_have_count(1)  # the search is debounced; wait for the home grid to come back
    assert systems_shown() == {"Genesis", "Super Nintendo"}

    # Others lists the third system as a card with its id, and a card opens its grid.
    chip(page, "others").click()
    expect(chip(page, "others")).to_have_attribute("aria-pressed", "true")
    cards = page.locator(".system-card")
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("NES")
    expect(cards.first).to_contain_text("id NES")
    expect(cards.first).to_contain_text("games")
    expect(page.locator("#grid")).to_be_hidden()
    cards.first.click()
    expect(page.locator("#view-title")).to_have_text("NES")
    expect(chip(page, "others")).to_have_attribute("aria-pressed", "true")
    expect(tiles(page).first).to_be_visible()
    assert systems_shown() == {"NES"}
    expect(page.locator("#view-back")).to_be_focused()

    # Back returns to the list; a system opened from Others releases on a second press of Others.
    page.locator("#view-back").click()
    expect(cards).to_have_count(1)
    expect(cards.first).to_be_focused()
    cards.first.click()
    expect(tiles(page).first).to_be_visible()
    chip(page, "others").click()
    expect(chip(page, "all")).to_have_attribute("aria-pressed", "true")
    expect(chip(page, "others")).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#view-head")).to_be_hidden()
    expect(tiles(page).first).to_be_visible()
    assert systems_shown() == {"Genesis", "Super Nintendo"}

    # A D-pad reaches the chip, the card and Back with arrows and Enter alone.
    chip(page, "others").focus()
    page.keyboard.press("Enter")
    expect(cards).to_have_count(1)
    page.keyboard.press("ArrowDown")
    expect(cards.first).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("#view-title")).to_have_text("NES")
    expect(page.locator("#view-back")).to_be_focused()
    page.keyboard.press("Enter")
    expect(cards.first).to_be_focused()

    # Favorites cover the library: star the third system's game and it shows there.
    cards.first.click()
    open_game(page, "Family Only Quest")
    page.locator("#star").click()
    expect(page.locator("#star")).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    chip(page, "favorites").click()
    expect(tiles(page)).to_have_count(1)
    expect(tiles(page).first).to_contain_text("Family Only Quest")
    no_console_problems(page)


def test_the_sheet_shows_the_games_play_history(server: str, open_page: OpenPage) -> None:
    page = open_page(f"{server}/?tv=1", width=1280, height=720)
    expect(tiles(page).first).to_be_visible()
    history = page.locator("#sheet-history")

    open_game(page, "Super Metroid")
    expect(history).to_be_visible()
    expect(history.get_by_role("heading", name="Your history")).to_be_visible()
    expect(history).to_contain_text("Last played")
    expect(history).to_contain_text("on Family Room")
    expect(history).to_contain_text("45 min played in 1 session")
    expect(history.locator("time").first).to_have_attribute("title", re.compile(r"2026|11"))  # the full local date
    assert history.locator("button, a, input, [tabindex]").count() == 0  # nothing for the D-pad to land on
    page.keyboard.press("Escape")
    expect(page.locator("#game-sheet")).to_be_hidden()

    open_game(page, "Donkey Kong Country")
    expect(history).to_have_text(re.compile(r"Your history\s*Not played yet"))
    expect(history).not_to_contain_text("Last played")
    no_console_problems(page)


def test_upload_a_cover_then_use_the_automatic_one(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    tile_img = page.locator(".tile", has_text="Sonic the Hedgehog").first.locator("img")
    expect(tile_img).to_have_attribute("src", re.compile(r"^/art/[a-z2-7]{16}$"))
    automatic = tile_img.get_attribute("src")
    open_game(page, "Sonic the Hedgehog")
    sheet_art = page.locator("#sheet-art")
    expect(page.locator("#cover-change")).to_be_visible()
    expect(page.locator("#cover-auto")).to_be_hidden()
    expect(page.locator("#cover-file")).to_have_attribute("accept", "image/png,image/jpeg,image/webp")

    with page.expect_file_chooser() as chooser:  # the wrong kind of file is refused in the sheet
        page.locator("#cover-change").click()
    chooser.value.set_files({"name": "cover.gif", "mimeType": "image/gif", "buffer": b"GIF89a"})
    expect(page.locator("#sheet-error")).to_contain_text("PNG, JPEG or WebP")

    with page.expect_file_chooser() as chooser:
        page.locator("#cover-change").click()
    chooser.value.set_files({"name": "cover.png", "mimeType": "image/png", "buffer": tiny_png(8, 8)})
    uploaded = re.compile(r"^/art/[a-z2-7]{16}\?v=[0-9a-f]{8}$")
    expect(sheet_art).to_have_attribute("src", uploaded)
    expect(tile_img).to_have_attribute("src", sheet_art.get_attribute("src") or "")  # the tile, without a reload
    page.wait_for_function("() => document.getElementById('sheet-art').naturalWidth === 8")
    expect(page.locator("#sheet-error")).to_be_hidden()
    expect(page.locator("#cover-auto")).to_be_visible()

    page.locator("#cover-auto").click()
    expect(page.locator("#cover-auto")).to_be_hidden()
    expect(sheet_art).to_have_attribute("src", automatic or "")
    expect(tile_img).to_have_attribute("src", automatic or "")
    page.wait_for_function("() => document.getElementById('sheet-art').naturalWidth !== 8")

    # TV mode: the controls are out of the way, and Play keeps the focus.
    page.keyboard.press("Escape")
    pick_device(page, "Family Room")
    page.locator("#tv-toggle").click()
    open_game(page, "Sonic the Hedgehog")
    expect(page.locator("#sheet-cover")).to_be_hidden()
    expect(page.locator("#play")).to_be_focused()
    no_console_problems(page)


def test_a_late_answer_to_opening_the_sheet_does_not_undo_an_upload(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    expect(page.locator(".tile", has_text="Sonic the Hedgehog").first).to_be_visible()
    held: list[Route] = []
    page.route(re.compile(r"/api/games/[a-z2-7]{16}$"), lambda route: held.append(route))  # the sheet's own read
    open_game(page, "Sonic the Hedgehog")
    with page.expect_file_chooser() as chooser:
        page.locator("#cover-change").click()
    chooser.value.set_files({"name": "cover.png", "mimeType": "image/png", "buffer": tiny_png(8, 8)})
    uploaded = re.compile(r"^/art/[a-z2-7]{16}\?v=[0-9a-f]{8}$")
    expect(page.locator("#sheet-art")).to_have_attribute("src", uploaded)
    assert len(held) == 1
    body = held[0].fetch().json()  # answered only now, with what it would have said before the upload
    body["art_url"] = body["art_url"].split("?")[0]
    for version in body["variants"]:
        version.update(art_url=version["art_url"].split("?")[0], uploaded_cover=False)
    held[0].fulfill(json=body)
    page.wait_for_timeout(300)
    expect(page.locator("#sheet-art")).to_have_attribute("src", uploaded)
    expect(page.locator("#cover-auto")).to_be_visible()
    no_console_problems(page)


def test_system_icons_load_beside_the_names(ribbon_server: str, open_page: OpenPage) -> None:
    page = open_page(ribbon_server)
    expect(tiles(page).first).to_be_visible()
    ribbon = page.locator("#chips .chip")

    def icon_state(img: Locator) -> dict:
        img.evaluate("i => i.decode().catch(() => {})")  # settled, loaded or not
        return img.evaluate(
            "i => ({w: i.naturalWidth, h: i.naturalHeight, ok: i.complete, alt: i.getAttribute('alt'),"
            " box: i.getBoundingClientRect().width, filter: getComputedStyle(i).filter})"
        )

    # Each system chip has a decorative image that loaded, and its name is still text.
    for key, name in (("system:Genesis", "Genesis"), ("system:SNES", "Super Nintendo")):
        state = icon_state(chip(page, key).locator("img"))
        assert state["ok"] and state["w"] > 0 and state["h"] > 0 and state["alt"] == "", key
        assert state["box"] == 24  # a fixed box, so the ribbon doesn't shift as pictures load
        expect(chip(page, key)).to_have_text(name)
        expect(chip(page, key).locator("img")).to_have_attribute("src", re.compile(r"^/static/icons/\w+\.svg$"))
        assert icon_state(chip(page, key).locator("img"))["filter"] == "none"  # unpressed: the white outline
    # The fixed chips keep text only.
    for key in ("all", "favorites", "recent", "others"):
        expect(chip(page, key).locator("img")).to_have_count(0)
    assert ribbon.locator("img").count() == 2

    # Pressed, the outline is darkened to read on the light fill.
    chip(page, "system:SNES").click()
    expect(chip(page, "system:SNES")).to_have_attribute("aria-pressed", "true")
    assert "brightness(0)" in icon_state(chip(page, "system:SNES").locator("img"))["filter"]

    # The Others card has one too, before the name.
    chip(page, "others").click()
    card = page.locator(".system-card").first
    expect(card).to_be_visible()
    state = icon_state(card.locator("img"))
    assert state["ok"] and state["w"] > 0 and state["alt"] == ""
    expect(card.locator(".card-name")).to_have_text("NES")
    no_console_problems(page)


def narrowing(page: Page, played: str | None = None) -> Locator:
    """The Favorites only checkbox, or (with `played`: "", "yes" or "no") one button of the played control."""
    if played is None:
        return page.locator("#filters #fav-only")
    return page.locator(f'#filters #played-wrap [data-played="{played}"]')


def test_favorites_only_and_played_filters_narrow_a_system_and_stay_set(
    ribbon_server: str, open_page: OpenPage
) -> None:
    page = open_page(ribbon_server + "/?tv=1", 1920, 1080)
    expect(tiles(page).first).to_be_visible()
    page.wait_for_load_state("networkidle")
    chip(page, "system:SNES").click()
    expect(tiles(page)).to_have_count(3)  # Super Metroid (two versions, one tile), Donkey Kong Country, Facade
    for title in ("Super Metroid", "Donkey Kong Country"):
        open_game(page, title)
        page.locator("#star").click()
        expect(page.locator("#star")).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Escape")
    expect(page.locator("#game-sheet")).to_be_hidden()

    # Favorites only: just the starred games. Not played: the played one (Super Metroid) is gone.
    narrowing(page).check()
    expect(tiles(page)).to_have_count(2)
    narrowing(page, "no").click()
    expect(narrowing(page, "no")).to_have_attribute("aria-pressed", "true")
    expect(narrowing(page, "")).to_have_attribute("aria-pressed", "false")
    expect(tiles(page)).to_have_count(1)
    expect(tiles(page).first).to_contain_text("Donkey Kong Country")
    narrowing(page, "yes").click()
    expect(tiles(page)).to_have_count(1)
    expect(tiles(page).first).to_contain_text("Super Metroid")
    narrowing(page, "no").click()
    expect(tiles(page).first).to_contain_text("Donkey Kong Country")

    # Surprise me sends what the grid sends, so the pick is the one game left.
    for _ in range(2):
        with page.expect_response(
            lambda r: (
                "/api/games/random" in r.url and "played=no" in r.url and "favorites=1" in r.url and r.status == 200
            )
        ):
            page.locator("#surprise").click()
        expect(page.locator("#sheet-title")).to_have_text("Donkey Kong Country")
        page.keyboard.press("Escape")

    # Both filters stay set when the system changes; an empty result says why.
    chip(page, "system:Genesis").click()
    expect(narrowing(page)).to_be_checked()
    expect(narrowing(page, "no")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#empty")).to_contain_text("No unplayed favorites on this system.")
    expect(tiles(page)).to_have_count(0)
    narrowing(page, "").click()
    expect(page.locator("#empty")).to_contain_text("No favorites on this system yet. Star a game from its sheet.")
    narrowing(page, "no").click()
    narrowing(page).uncheck()
    expect(tiles(page)).to_have_count(1)
    expect(tiles(page).first).to_contain_text("Gunstar Heroes")  # Sonic was played
    narrowing(page, "yes").click()
    expect(tiles(page)).to_have_count(1)
    expect(tiles(page).first).to_contain_text("Sonic the Hedgehog")
    chip(page, "others").click()
    expect(narrowing(page)).to_be_hidden()  # a list of systems: nothing to narrow
    expect(narrowing(page, "yes")).to_be_hidden()
    page.locator(".system-card").first.click()  # NES: Contra was played, but it is on Office only
    expect(narrowing(page, "yes")).to_have_attribute("aria-pressed", "true")
    expect(tiles(page)).to_have_count(1)
    pick_device(page, "Family Room")  # narrows to what Family Room has: Family Only Quest, never played
    expect(page.locator("#empty")).to_have_text(re.compile("Nothing played here yet."))
    expect(tiles(page)).to_have_count(0)
    narrowing(page, "no").click()
    expect(tiles(page)).to_have_count(1)  # Family Only Quest

    # Favorites hides its own checkbox, Recently played hides both, and the others keep their state.
    chip(page, "favorites").click()
    expect(narrowing(page)).to_be_hidden()
    expect(narrowing(page, "no")).to_be_visible()
    chip(page, "recent").click()
    expect(narrowing(page)).to_be_hidden()
    expect(narrowing(page, "no")).to_be_hidden()
    expect(tiles(page).first).to_be_visible()  # not narrowed there
    chip(page, "recent").click()  # released: back to the home grid, filters as they were
    expect(narrowing(page, "no")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#continue")).to_be_hidden()  # a filter is on

    # A D-pad reaches the controls: arrows down from the ribbon, then along the row; Enter picks.
    chip(page, "all").focus()
    for _ in range(3):
        if page.evaluate("document.activeElement.closest('#filters') !== null"):
            break
        page.keyboard.press("ArrowDown")
    assert page.evaluate("document.activeElement.closest('#filters') !== null")
    narrowing(page, "").focus()
    page.keyboard.press("ArrowRight")
    expect(narrowing(page, "yes")).to_be_focused()
    page.keyboard.press("Enter")
    expect(narrowing(page, "yes")).to_have_attribute("aria-pressed", "true")
    narrowing(page, "").click()
    expect(page.locator("#continue")).to_be_visible()  # no filter, no search: the home grid again
    no_console_problems(page)


def wait_for_system(url: str, system_id: str) -> None:
    """The simulator is ready once one device synced; wait for the one that has this system too."""
    for _ in range(200):
        with urllib.request.urlopen(f"{url}/api/systems", timeout=2) as r:
            if any(s["id"] == system_id for s in json.load(r)):
                return
        time.sleep(0.1)
    raise AssertionError(f"{system_id} never appeared")


def facet(page: Page, param: str, value: str) -> Locator:
    return page.locator(f'#facets .facet-chip[data-param="{param}"][data-value="{value}"]')


def test_filter_arcade_by_board_and_read_a_description(arcade_server: str, open_page: OpenPage) -> None:
    wait_for_system(arcade_server, "Arcade")
    page = open_page(arcade_server)
    expect(tiles(page).first).to_be_visible()
    expect(page.locator("#facets")).to_be_hidden()  # the home grid has no metadata chips
    chip(page, "system:Arcade").click()
    expect(tiles(page)).to_have_count(3)  # Street Fighter II, Ghouls'n Ghosts, Pac-Man
    board = facet(page, "board", "cps1")
    expect(board).to_have_text(re.compile(r"CPS-1\s*2"))
    expect(facet(page, "decade", "1980")).to_have_text(re.compile(r"1980s\s*2"))
    board.click()
    expect(board).to_have_attribute("aria-pressed", "true")
    expect(tiles(page)).to_have_count(2)
    expect(page.locator(".tile", has_text="Pac-Man")).to_have_count(0)
    fighting = facet(page, "genre", "fighting")
    fighting.click()  # every chip combines with every other
    expect(tiles(page)).to_have_count(1)
    expect(fighting).to_have_attribute("aria-pressed", "true")
    expect(board).to_have_attribute("aria-pressed", "true")
    assert page.evaluate("document.documentElement.scrollWidth") <= 412  # the toolbar wraps on a phone

    # Surprise me sends the chips too
    with page.expect_response(
        lambda r: "/api/games/random" in r.url and "board=cps1" in r.url and "genre=fighting" in r.url
    ):
        page.locator("#surprise").click()
    expect(page.locator("#sheet-title")).to_have_text("Street Fighter II")
    about = page.locator("#sheet-about")
    expect(about).to_contain_text("Eight world warriors fight one on one.")
    expect(about).to_contain_text("1991 · up to 2 players · Capcom")
    expect(about).to_contain_text("Genre: Fighting")
    expect(about).to_contain_text("Board: CPS-1")
    expect(about.locator("img")).to_have_count(2)
    page.wait_for_function(
        "() => [...document.querySelectorAll('#sheet-about img')].every(i => i.complete && i.naturalWidth > 0)"
    )
    assert about.locator("button, a, input, [tabindex]").count() == 0  # nothing for the D-pad to land on
    page.keyboard.press("Escape")

    # pressing a chip again releases it; another system releases them all, and only Arcade has boards
    fighting.click()
    expect(tiles(page)).to_have_count(2)
    chip(page, "system:SNES").click()
    expect(page.locator('#facets [data-facet="genre"]')).to_be_visible()
    expect(page.locator('#facets [data-facet="board"]')).to_have_count(0)
    expect(page.locator("#facets .facet-chip[aria-pressed='true']")).to_have_count(0)
    expect(tiles(page)).to_have_count(4)  # Super Metroid, Donkey Kong Country, Facade, ActRaiser
    no_console_problems(page)


def test_metadata_chips_with_a_d_pad(arcade_server: str, open_page: OpenPage) -> None:
    wait_for_system(arcade_server, "Arcade")
    page = open_page(arcade_server + "/?tv=1", 1920, 1080)
    expect(tiles(page).first).to_be_visible()
    chip(page, "system:Arcade").click()
    expect(tiles(page)).to_have_count(3)
    expect(facet(page, "board", "cps1")).to_be_visible()
    chip(page, "all").focus()
    for _ in range(8):  # down the left edge from the ribbon, past the other controls and rows, to the Board row
        if page.evaluate("document.activeElement.closest('[data-facet=\"board\"]') !== null"):
            break
        page.keyboard.press("ArrowDown")
    assert page.evaluate("document.activeElement.closest('[data-facet=\"board\"]') !== null")
    facet(page, "board", "cps1").focus()
    page.keyboard.press("Enter")
    expect(facet(page, "board", "cps1")).to_have_attribute("aria-pressed", "true")
    expect(tiles(page)).to_have_count(2)
    expect(facet(page, "board", "cps1")).to_be_focused()  # the redrawn row keeps focus on the same chip
    no_console_problems(page)


def paste(page: Page, image: bytes | None = None, text: str | None = None) -> None:
    """A paste event at the focused element, carrying a PNG file, plain text, or both."""
    page.evaluate(
        """([png, text]) => {
          const data = new DataTransfer();
          if (png) data.items.add(new File([new Uint8Array(png)], "pasted.png", {type: "image/png"}));
          if (text) data.setData("text/plain", text);
          (document.activeElement || document.body).dispatchEvent(
            new ClipboardEvent("paste", {clipboardData: data, bubbles: true, cancelable: true}));
        }""",
        [list(image) if image else None, text],
    )


def record_requests(page: Page) -> tuple[list[str], list[str]]:
    """The URLs of every PUT (cover uploads) and every request, as the page makes them."""
    puts: list[str] = []
    urls: list[str] = []

    def note(request: Request) -> None:
        urls.append(request.url)
        if request.method == "PUT":
            puts.append(request.url)

    page.on("request", note)
    return puts, urls


def test_paste_an_image_as_the_cover(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    tile_img = page.locator(".tile", has_text="Sonic the Hedgehog").first.locator("img")
    expect(tile_img).to_have_attribute("src", re.compile(r"^/art/[a-z2-7]{16}$"))
    open_game(page, "Sonic the Hedgehog")
    expect(page.locator("#cover-paste")).to_be_visible()  # 127.0.0.1 is a secure context, so the button is offered
    expect(page.locator("#cover-paste-hint")).to_be_hidden()
    puts, _ = record_requests(page)

    paste(page, image=tiny_png(8, 8))
    sheet_art = page.locator("#sheet-art")
    uploaded = re.compile(r"^/art/[a-z2-7]{16}\?v=[0-9a-f]{8}$")
    expect(sheet_art).to_have_attribute("src", uploaded)
    expect(tile_img).to_have_attribute("src", sheet_art.get_attribute("src") or "")
    page.wait_for_function("() => document.getElementById('sheet-art').naturalWidth === 8")
    expect(page.locator("#sheet-error")).to_be_hidden()
    assert len(puts) == 1
    no_console_problems(page)


def test_paste_text_only_says_so_and_uploads_nothing(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    open_game(page, "Sonic the Hedgehog")
    sheet_art = page.locator("#sheet-art")
    before = sheet_art.get_attribute("src")
    puts, urls = record_requests(page)

    paste(page, text="https://example.com/cover.png")
    expect(page.locator("#sheet-error")).to_have_text("Copy the image itself, not its address, then paste.")
    expect(sheet_art).to_have_attribute("src", before or "")
    page.wait_for_timeout(300)
    assert puts == []
    assert not any("example.com" in url for url in urls)  # the address on the clipboard is never fetched
    no_console_problems(page)


def test_paste_does_nothing_with_the_sheet_closed_or_in_tv_mode(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    open_game(page, "Sonic the Hedgehog")
    puts, _ = record_requests(page)
    page.keyboard.press("Escape")
    expect(page.locator("#game-sheet")).to_be_hidden()
    paste(page, image=tiny_png(8, 8))
    page.wait_for_timeout(300)
    assert puts == []

    pick_device(page, "Family Room")
    page.locator("#tv-toggle").click()
    open_game(page, "Sonic the Hedgehog")
    expect(page.locator("#sheet-cover")).to_be_hidden()
    paste(page, image=tiny_png(8, 8))
    page.wait_for_timeout(300)
    assert puts == []
    no_console_problems(page)


def test_a_second_paste_while_one_uploads_is_refused(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    open_game(page, "Sonic the Hedgehog")
    held: list[Route] = []

    def hold_puts(route: Route) -> None:
        if route.request.method == "PUT":
            held.append(route)
        else:
            route.continue_()

    page.route(re.compile(r"/api/games/[a-z2-7]{16}/art$"), hold_puts)
    paste(page, image=tiny_png(8, 8))
    page.wait_for_function("() => !document.getElementById('cover-status').hidden")
    paste(page, image=tiny_png(8, 8))
    expect(page.locator("#sheet-error")).to_have_text("A cover is already uploading; wait for it to finish.")
    assert len(held) == 1
    held[0].continue_()
    expect(page.locator("#sheet-art")).to_have_attribute("src", re.compile(r"\?v=[0-9a-f]{8}$"))
    no_console_problems(page)


def test_paste_cover_is_absent_without_clipboard_read(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(
        fresh_server,
        init_script="Object.defineProperty(navigator.clipboard, 'read', {value: undefined});",
    )
    open_game(page, "Sonic the Hedgehog")
    expect(page.locator("#cover-paste")).to_be_hidden()
    expect(page.locator("#cover-paste-hint")).to_be_visible()
    expect(page.locator("#cover-paste-hint")).to_contain_text("pasted with the keyboard")
    no_console_problems(page)


# -- choosing the ribbon from the browser (spec 10) ----------------------------------------------------------------


def ribbon_keys(page: Page) -> list[str | None]:
    return [c.get_attribute("data-key") for c in page.locator("#chips .chip").all()]


def home_systems(page: Page) -> set[str]:
    return {t.locator(".tile-sub").first.inner_text() for t in tiles(page).all()}


def shown_eventually(page: Page, systems: set[str]) -> None:
    """The home grid's systems, once the reload that follows a change has drawn them."""
    deadline = time.monotonic() + 10
    while home_systems(page) != systems:
        assert time.monotonic() < deadline, f"the grid still shows {home_systems(page)}"
        page.wait_for_timeout(100)


def test_edit_the_ribbon_save_and_reset_without_a_reload(ribbon_server: str, open_page: OpenPage) -> None:
    page = open_page(ribbon_server, 1280, 900)
    expect(tiles(page).first).to_be_visible()
    page.wait_for_load_state("networkidle")
    page.evaluate("window.__stillHere = true")  # a reload would clear it
    assert ribbon_keys(page) == ["all", "favorites", "recent", "system:Genesis", "system:SNES", "others"]
    assert home_systems(page) == {"Genesis", "Super Nintendo"}

    page.get_by_role("button", name="Edit ribbon").first.click()
    sheet = page.locator("#ribbon-sheet")
    expect(sheet).to_be_visible()
    rows = sheet.locator(".ribbon-row")
    expect(rows).to_have_count(3)
    assert [r.locator(".ribbon-name").inner_text() for r in rows.all()] == ["Genesis", "Super Nintendo", "NES"]
    expect(rows.first.locator("img")).to_have_attribute("src", re.compile(r"^/static/icons/\w+\.svg$"))
    expect(rows.nth(2)).to_contain_text("games")
    expect(page.locator("#ribbon-reset")).to_be_hidden()  # nothing chosen yet: nothing to reset

    # Put NES on, take Genesis off, and move NES above Super Nintendo.
    rows.nth(2).get_by_role("checkbox").check()
    sheet.locator('.ribbon-row[data-system="Genesis"]').get_by_role("checkbox").uncheck()
    sheet.locator('.ribbon-row[data-system="NES"]').get_by_role("button", name="Move NES up").click()
    assert [r.get_attribute("data-system") for r in rows.all()] == ["NES", "SNES", "Genesis"]
    expect(sheet.locator('.ribbon-row[data-system="NES"]').get_by_role("button", name="Move NES up")).to_be_disabled()
    off_row = sheet.locator('.ribbon-row[data-system="Genesis"]')
    expect(off_row.get_by_role("button", name=re.compile("^Move "))).to_have_count(0)  # off: no moves

    # Cancel discards.
    sheet.get_by_role("button", name="Cancel").click()
    expect(sheet).to_be_hidden()
    assert ribbon_keys(page)[3:] == ["system:Genesis", "system:SNES", "others"]

    page.get_by_role("button", name="Edit ribbon").first.click()
    expect(sheet).to_be_visible()  # it reads the ribbon again each time it opens
    assert [r.get_attribute("data-system") for r in rows.all()] == ["Genesis", "SNES", "NES"]  # nothing was kept
    rows.nth(2).get_by_role("checkbox").check()
    sheet.locator('.ribbon-row[data-system="Genesis"]').get_by_role("checkbox").uncheck()
    sheet.locator('.ribbon-row[data-system="NES"]').get_by_role("button", name="Move NES up").click()
    with page.expect_response(lambda r: r.url.endswith("/api/ribbon") and r.request.method == "PUT" and r.ok):
        sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_be_hidden()
    expect(chip(page, "system:NES")).to_be_visible()
    assert ribbon_keys(page) == ["all", "favorites", "recent", "system:NES", "system:SNES", "others"]
    shown_eventually(page, {"NES", "Super Nintendo"})  # the home grid follows the ribbon, with no reload
    assert page.evaluate("window.__stillHere") is True  # the page did not reload
    no_console_problems(page)

    # The Others page lists the system that came off, and has the control too.
    chip(page, "others").click()
    expect(page.locator(".system-card")).to_have_count(1)
    expect(page.locator(".system-card")).to_contain_text("id Genesis")
    expect(page.locator("#others").get_by_role("button", name="Edit ribbon")).to_be_visible()

    # Reset asks first; Cancel keeps the choice, OK returns the configured ribbon.
    page.locator("#others").get_by_role("button", name="Edit ribbon").click()
    expect(page.locator("#ribbon-reset")).to_be_visible()
    page.locator("#ribbon-reset").click()
    expect(page.locator("#confirm-sheet")).to_be_visible()
    page.locator("#confirm-no").click()
    expect(page.locator("#confirm-sheet")).to_be_hidden()
    expect(sheet).to_be_visible()
    assert ribbon_keys(page) == ["all", "favorites", "recent", "system:NES", "system:SNES", "others"]  # kept
    page.locator("#ribbon-reset").click()
    with page.expect_response(lambda r: r.url.endswith("/api/ribbon") and r.request.method == "DELETE" and r.ok):
        page.locator("#confirm-yes").click()
    expect(sheet).to_be_hidden()
    expect(chip(page, "system:Genesis")).to_be_visible()
    assert ribbon_keys(page) == ["all", "favorites", "recent", "system:Genesis", "system:SNES", "others"]
    expect(page.locator(".system-card")).to_have_count(
        1
    )  # still on the Others page, now listing the one off the ribbon
    expect(page.locator(".system-card")).to_contain_text("id NES")
    chip(page, "others").click()
    shown_eventually(page, {"Genesis", "Super Nintendo"})
    assert page.evaluate("window.__stillHere") is True
    no_console_problems(page)


def test_a_second_browser_reloads_its_ribbon_when_one_saves(ribbon_server: str, open_page: OpenPage) -> None:
    first = open_page(ribbon_server, 1280, 900)
    second = open_page(ribbon_server, 1280, 900)
    for page in (first, second):
        expect(chip(page, "system:Genesis")).to_be_visible()
        page.wait_for_load_state("networkidle")
    first.get_by_role("button", name="Edit ribbon").first.click()
    first.locator('#ribbon-sheet .ribbon-row[data-system="Genesis"]').get_by_role("checkbox").uncheck()
    first.get_by_role("button", name="Save").click()
    expect(chip(first, "system:Genesis")).to_have_count(0)
    expect(chip(second, "system:Genesis")).to_have_count(0)  # told by the event, with no reload of its own
    assert ribbon_keys(second) == ["all", "favorites", "recent", "system:SNES", "others"]


def test_the_ribbon_editor_works_with_a_d_pad(ribbon_server: str, open_page: OpenPage) -> None:
    page = open_page(ribbon_server + "/?tv=1", 1920, 1080)
    expect(chip(page, "others")).to_be_visible()
    page.get_by_role("button", name="Edit ribbon").first.focus()
    page.keyboard.press("Enter")
    sheet = page.locator("#ribbon-sheet")
    expect(sheet).to_be_visible()
    row = lambda system: sheet.locator(f'.ribbon-row[data-system="{system}"]')  # noqa: E731
    expect(row("Genesis").get_by_role("checkbox")).to_be_focused()
    page.keyboard.press("ArrowDown")  # the next row's checkbox
    expect(row("SNES").get_by_role("checkbox")).to_be_focused()
    page.keyboard.press("ArrowRight")  # then its move buttons
    up = row("SNES").get_by_role("button", name="Move Super Nintendo up")
    expect(up).to_be_focused()
    page.keyboard.press("Enter")
    assert [r.get_attribute("data-system") for r in sheet.locator(".ribbon-row").all()] == ["SNES", "Genesis", "NES"]
    expect(row("SNES").get_by_role("button", name="Move Super Nintendo down")).to_be_focused()  # up ended: down is next
    row("NES").get_by_role("checkbox").focus()  # the off row; the arrows' choice of a neighbour is spatial
    page.keyboard.press("Enter")  # OK toggles a checkbox, which a bare Enter does not do by itself
    expect(row("NES").get_by_role("checkbox")).to_be_checked()
    expect(row("NES").get_by_role("checkbox")).to_be_focused()  # focus stays with the row it moved
    page.keyboard.press("Backspace")  # Back closes the editor without saving
    expect(sheet).to_be_hidden()
    assert ribbon_keys(page)[3:] == ["system:Genesis", "system:SNES", "others"]
    no_console_problems(page)


def test_the_ribbon_editor_fits_a_phone_and_shows_errors(ribbon_server: str, open_page: OpenPage) -> None:
    page = open_page(ribbon_server, 390, 780)
    expect(chip(page, "others")).to_be_visible()
    page.get_by_role("button", name="Edit ribbon").first.click()
    sheet = page.locator("#ribbon-sheet")
    expect(sheet).to_be_visible()
    assert page.evaluate(
        "(() => { const d = document.getElementById('ribbon-sheet'); return d.scrollWidth <= d.clientWidth; })()"
    )
    for row in sheet.locator(".ribbon-row").all():
        box = row.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390
    # A refusal from the server shows in the view and keeps it open.
    page.route(
        "**/api/ribbon",
        lambda route: route.fulfill(
            status=400,
            content_type="application/json",
            body=json.dumps({"code": "unknown_system", "message": "'Saturn' isn't a system Cartridge has games for."}),
        ),
    )
    sheet.get_by_role("button", name="Save").click()
    expect(page.locator("#ribbon-error")).to_contain_text("isn't a system Cartridge has games for")
    expect(sheet).to_be_visible()
    expect(sheet.get_by_role("button", name="Save")).to_be_enabled()
    no_console_problems(
        page, allowed=("Failed to load resource: the server responded with a status of 400 (Bad Request)",)
    )


def test_change_a_system_icon_and_go_back_to_the_default(ribbon_server: str, open_page: OpenPage) -> None:
    page = open_page(ribbon_server, 1280, 900)
    expect(chip(page, "system:SNES")).to_be_visible()
    page.wait_for_load_state("networkidle")
    chip_icon = chip(page, "system:SNES").locator("img")
    expect(chip_icon).to_have_attribute("src", "/static/icons/snes.svg")

    page.get_by_role("button", name="Edit ribbon").first.click()
    sheet = page.locator("#ribbon-sheet")
    expect(sheet).to_be_visible()
    row = sheet.locator('.ribbon-row[data-system="SNES"]')
    default_button = row.get_by_role("button", name="Use default icon for Super Nintendo")
    expect(default_button).to_have_count(0)  # shown only while the icon is an upload

    # A file the picker offers is refused here when it is the wrong type, and nothing is sent.
    sent: list[str] = []
    page.on("request", lambda r: sent.append(r.url) if r.method == "PUT" else None)
    row.locator("input[type=file]").set_input_files(
        files=[{"name": "icon.gif", "mimeType": "image/gif", "buffer": b"GIF89a"}]
    )
    expect(row.locator(".icon-status")).to_contain_text("PNG or WebP")
    assert sent == []

    with page.expect_response(
        lambda r: r.url.endswith("/api/systems/SNES/icon") and r.request.method == "PUT" and r.ok
    ):
        row.locator("input[type=file]").set_input_files(
            files=[{"name": "../../picture.png", "mimeType": "image/png", "buffer": tiny_png()}]
        )
    expect(row.locator(".icon-status")).to_have_text("Icon changed.")
    expect(row.locator("img.sys-icon")).to_have_attribute("src", re.compile(r"^/icons/SNES\?v="))
    expect(chip_icon).to_have_attribute("src", re.compile(r"^/icons/SNES\?v="))  # the ribbon followed, with no reload
    chip_icon.evaluate("i => i.decode().catch(() => {})")
    assert chip_icon.evaluate("i => i.complete && i.naturalWidth > 0")
    expect(row.get_by_role("button", name="Change icon for Super Nintendo")).to_be_focused()
    expect(default_button).to_be_visible()

    with page.expect_response(
        lambda r: r.url.endswith("/api/systems/SNES/icon") and r.request.method == "DELETE" and r.ok
    ):
        default_button.click()
    expect(chip_icon).to_have_attribute("src", "/static/icons/snes.svg")
    expect(row.locator("img.sys-icon")).to_have_attribute("src", "/static/icons/snes.svg")
    expect(default_button).to_have_count(0)


# -- ratings (spec 10) ----------------------------------------------------------------------------


def ratings_section(page: Page) -> Locator:
    return page.locator("#stats-sheet .stats-block", has=page.get_by_role("heading", name="Ratings", exact=True))


def stats_after(page: Page, check: Callable[[Locator], None]) -> None:
    """Opens Stats over the open game sheet, runs ``check`` on its Ratings section, and closes it again."""
    page.locator("#game-sheet [data-close]").click()
    page.locator("#stats-open").click()
    check(ratings_section(page))
    page.keyboard.press("Escape")
    expect(page.locator("#stats-sheet")).not_to_be_visible()


def one_game_rated_three_and_a_half(section: Locator) -> None:
    expect(section.locator(".figure", has_text="rated").locator(".figure-value")).to_have_text("1")
    expect(section.locator(".figure", has_text="average").locator(".figure-value")).to_have_text("3.5")
    expect(section.locator("ol .stat-row", has_text="Sonic the Hedgehog")).to_contain_text("3.5 stars")


def test_rate_a_game_with_the_pointer_then_the_keyboard_then_clear_it(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    sonic = page.locator(".tile", has_text="Sonic the Hedgehog").first
    expect(sonic.locator(".tile-rating")).to_have_count(0)  # an unrated game shows nothing extra
    puts: list[str] = []
    page.on("request", lambda r: puts.append(r.post_data or "") if r.method == "PUT" and "/rating" in r.url else None)

    open_game(page, "Sonic the Hedgehog")
    slider = page.locator("#rating-stars")
    expect(slider).to_have_attribute("role", "slider")
    expect(slider).to_have_attribute("aria-valuetext", "Not rated")
    expect(page.locator("#rating-clear")).to_be_hidden()

    # The left half of the fourth star is three and a half stars; the right half would be four.
    box = slider.locator(".stars").bounding_box()
    assert box is not None
    slider.locator(".stars").click(position={"x": box["width"] * 0.65, "y": box["height"] / 2})
    expect(slider).to_have_attribute("aria-valuetext", "3.5 of 5 stars")
    expect(sonic.locator(".tile-rating")).to_have_attribute("aria-label", "Rated 3.5 of 5 stars")  # no reload
    expect(page.locator("#rating-clear")).to_be_visible()
    assert [json.loads(p) for p in puts] == [{"stars": 3.5}]
    stats_after(page, one_game_rated_three_and_a_half)

    # The keyboard: one stop, half a star a press, sent once the person stops.
    open_game(page, "Sonic the Hedgehog")
    expect(slider).to_have_attribute("aria-valuetext", "3.5 of 5 stars")  # the stored rating, after a reopen
    slider.focus()
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")
    expect(slider).to_have_attribute("aria-valuetext", "4.5 of 5 stars")
    expect(sonic.locator(".tile-rating")).to_have_attribute("aria-label", "Rated 4.5 of 5 stars")
    assert [json.loads(p) for p in puts] == [{"stars": 3.5}, {"stars": 4.5}]  # two presses, one request
    page.keyboard.press("Home")
    expect(slider).to_have_attribute("aria-valuetext", "0.5 of 5 stars")
    page.keyboard.press("End")
    expect(sonic.locator(".tile-rating")).to_have_attribute("aria-label", "Rated 5 of 5 stars")
    assert [json.loads(p) for p in puts][-1] == {"stars": 5}
    stats_after(
        page, lambda s: expect(s.locator("ol .stat-row", has_text="Sonic the Hedgehog")).to_contain_text("5 stars")
    )

    # Clear it.
    open_game(page, "Sonic the Hedgehog")
    page.locator("#rating-clear").click()
    expect(page.locator("#rating-clear")).to_be_hidden()
    expect(slider).to_have_attribute("aria-valuetext", "Not rated")
    expect(sonic.locator(".tile-rating")).to_have_count(0)
    stats_after(page, lambda s: expect(s).to_contain_text("Nothing is rated yet"))
    no_console_problems(page)


def test_a_refused_rating_shows_in_the_sheet_and_the_stars_return(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server)
    page.route(
        "**/rating",
        lambda route: route.fulfill(
            status=400,
            content_type="application/json",
            body=json.dumps({"code": "bad_request", "message": "stars must be a number from 0.5 to 5."}),
        ),
    )
    open_game(page, "Sonic the Hedgehog")
    slider = page.locator("#rating-stars")
    box = slider.locator(".stars").bounding_box()
    assert box is not None
    slider.locator(".stars").click(position={"x": box["width"] * 0.9, "y": box["height"] / 2})
    expect(page.locator("#sheet-error")).to_contain_text("0.5 to 5")
    expect(slider).to_have_attribute("aria-valuetext", "Not rated")
    expect(page.locator(".tile", has_text="Sonic the Hedgehog").locator(".tile-rating")).to_have_count(0)
    no_console_problems(
        page, allowed=("Failed to load resource: the server responded with a status of 400 (Bad Request)",)
    )


def test_the_rating_control_is_a_d_pad_stop_below_play(fresh_server: str, open_page: OpenPage) -> None:
    page = open_page(fresh_server + "/?tv=1", 1920, 1080)
    expect(tiles(page).first).to_be_visible()
    pick_device(page, "Family Room")
    open_game(page, "Sonic the Hedgehog")
    expect(page.locator("#play")).to_be_focused()  # the control does not sit between the D-pad and Play
    page.keyboard.press("ArrowDown")
    expect(page.locator("#rating-stars")).to_be_focused()
    page.keyboard.press("ArrowRight")  # the slider takes Left and Right: focus stays
    expect(page.locator("#rating-stars")).to_be_focused()
    expect(page.locator("#rating-stars")).to_have_attribute("aria-valuetext", "0.5 of 5 stars")
    page.keyboard.press("ArrowUp")  # and Up leaves it
    expect(page.locator("#play")).to_be_focused()
    expect(page.locator(".tile", has_text="Sonic the Hedgehog").locator(".tile-rating")).to_have_attribute(
        "aria-label", "Rated 0.5 of 5 stars"
    )  # the pending change was sent when focus left
    no_console_problems(page)


# -- the home page's first load: nothing that has been drawn moves ----------------------------

# Every layout shift, those right after input included, as the live measurement counts them.
COUNT_SHIFTS = """
window.shifted = 0;
new PerformanceObserver((list) => {
  for (const entry of list.getEntries()) window.shifted += entry.value;
}).observe({ type: "layout-shift", buffered: true });
"""
# Takes away the page's time limit on the Continue playing row, so only an answer can bring the grid out.
NO_TIME_LIMIT = """
const realTimeout = window.setTimeout.bind(window);
window.setTimeout = (fn, ms, ...args) => (ms === 1000 ? 0 : realTimeout(fn, ms, ...args));
"""
GAMES_LIST = re.compile(r"/api/games\?")


def painted(page: Page) -> None:
    page.evaluate("new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")


def hold(page: Page, path: str) -> list[Route]:
    held: list[Route] = []
    page.route(f"**{path}", lambda route: held.append(route))
    return held


def release(page: Page, held: list[Route], path: str) -> None:
    """Draw what is on screen first, then let the held request through."""
    while not held:
        page.wait_for_timeout(20)
    painted(page)
    while held:
        held.pop(0).continue_()


@pytest.mark.parametrize(("width", "height"), [(390, 844), (1280, 900)], ids=["phone", "desktop"])
def test_the_home_page_does_not_jump_while_it_loads(server: str, open_page: OpenPage, width: int, height: int) -> None:
    page = open_page("about:blank", width=width, height=height, init_script=COUNT_SHIFTS)
    paths = ("/api/devices", "/api/systems", "/api/continue")
    held = {path: hold(page, path) for path in paths}

    def load() -> None:
        for path in paths:
            release(page, held[path], path)
            if path == "/api/systems":
                expect(tiles(page).first).to_be_attached()  # the grid has its games before the row does
        expect(page.locator("#continue .card").first).to_be_visible()
        expect(tiles(page).first).to_be_visible()
        painted(page)

    page.goto(server)
    load()
    assert page.evaluate("window.shifted") < 0.1  # a first visit

    pick_device(page, "Family Room")
    page.reload()
    load()
    expect(page.locator("#device-pill .pill-model")).to_be_visible()
    assert page.evaluate("window.shifted") < 0.1  # a repeat visit: the pill has its second line
    no_console_problems(page)


def test_the_grid_waits_out_of_the_layout_and_loads_nothing_more(server: str, open_page: OpenPage) -> None:
    page = open_page("about:blank", init_script=NO_TIME_LIMIT)
    held = hold(page, "/api/continue")
    lists: list[str] = []
    art: list[str] = []
    page.on("request", lambda r: art.append(r.url) if "/art/" in r.url else None)

    def more_to_come(route: Route) -> None:
        lists.append(route.request.url)
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "total": 500})

    page.route(GAMES_LIST, more_to_come)
    page.goto(server)
    expect(tiles(page).first).to_be_attached()
    painted(page)
    page.wait_for_timeout(300)  # long enough for the sentinel to ask for more, if it could be seen
    expect(page.locator("#grid")).to_be_hidden()
    assert len(lists) == 1
    assert art == []
    page.unroute(GAMES_LIST)

    # Back in the layout, the sentinel is seen again and the next page is asked for.
    with page.expect_request(lambda r: "offset=0" not in r.url and GAMES_LIST.search(r.url) is not None):
        release(page, held, "/api/continue")
    expect(tiles(page).first).to_be_visible()

    # A later reload of the home grid keeps it on screen while the row is asked for again.
    page.locator("#fav-only").check()
    page.locator("#fav-only").uncheck()
    expect(tiles(page).first).to_be_visible()
    no_console_problems(page)


def test_an_empty_grid_waits_for_the_continue_row_too(server: str, open_page: OpenPage) -> None:
    page = open_page("about:blank", init_script=NO_TIME_LIMIT)
    held = hold(page, "/api/continue")
    page.route(GAMES_LIST, lambda r: r.fulfill(json={"games": [], "total": 0}))
    page.goto(server)
    expect(page.locator("#empty h2")).to_be_attached()
    expect(page.locator("#empty")).to_be_hidden()
    release(page, held, "/api/continue")
    expect(page.locator("#empty")).to_be_visible()
    no_console_problems(page)


def test_the_grid_appears_when_the_continue_row_fails(server: str, open_page: OpenPage) -> None:
    page = open_page("about:blank", init_script=NO_TIME_LIMIT)
    page.route("**/api/continue", lambda r: r.fulfill(status=500, json={"code": "x", "message": "no"}))
    page.goto(server)
    expect(tiles(page).first).to_be_visible()
    expect(page.locator("#continue")).to_be_hidden()
    refused = "Failed to load resource: the server responded with a status of 500 (Internal Server Error)"
    no_console_problems(page, (refused,))


def test_the_grid_appears_when_the_continue_row_never_answers(server: str, open_page: OpenPage) -> None:
    page = open_page("about:blank")
    held = hold(page, "/api/continue")
    page.goto(server)
    expect(tiles(page).first).to_be_visible()
    assert len(held) == 1  # still unanswered
    no_console_problems(page)


def test_the_row_is_asked_for_first_and_only_once(server: str, open_page: OpenPage) -> None:
    page = open_page("about:blank")
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url.removeprefix(server)) if "/api/" in r.url else None)
    held = hold(page, "/api/config")
    # The row's games are looked up while the config is still on its way.
    with page.expect_request(re.compile(r"/api/games/[a-z2-7]{16}$")):
        page.goto(server)
    assert len(held) == 1
    held.pop().continue_()
    expect(page.locator("#continue .card").first).to_be_visible()
    expect(tiles(page).first).to_be_visible()
    first_list = next(i for i, path in enumerate(asked) if GAMES_LIST.match(path))
    assert asked.index("/api/continue") < first_list
    assert asked.count("/api/continue") == 1
    no_console_problems(page)


# A slow phone: every answer takes a while, and the row's game lookups longest, so that asked for only when the grid
# is, the row would miss the time limit.
SLOW_ROW = """
const realFetch = window.fetch.bind(window);
window.fetch = async (path, init) => {
  const ms = /^\\/api\\/games\\/[^?/]+$/.test(path) ? 900 : path === "/api/continue" ? 300 : 200;
  await new Promise((done) => setTimeout(done, ms));
  return realFetch(path, init);
};
"""


def test_the_home_page_does_not_jump_when_the_row_is_slow(server: str, open_page: OpenPage) -> None:
    page = open_page(server, width=390, height=844, init_script=COUNT_SHIFTS + SLOW_ROW)
    expect(page.locator("#continue .card").first).to_be_visible()
    expect(tiles(page).first).to_be_visible()
    painted(page)
    assert page.evaluate("window.shifted") < 0.1
    no_console_problems(page)


# -- the device filter has its own line on a phone --------------------------------------------

FONT = "**/InterVariable.woff2"
SAVED_DEVICE = 'window.localStorage.setItem("cartridge.device", "family-room");'


def relabel_device(page: Page, url: str, label: str) -> None:
    """family-room goes by `label`, in the device list and in the event stream's hello that replaces it."""
    with urllib.request.urlopen(f"{url}/api/devices", timeout=5) as r:
        devices = [{**d, "label": label} if d["name"] == "family-room" else d for d in json.load(r)]
    page.route("**/api/devices", lambda route: route.fulfill(json=devices))
    hello = f"event: hello\ndata: {json.dumps(devices)}\n\n"
    page.route("**/api/events", lambda route: route.fulfill(body=hello, content_type="text/event-stream"))


@pytest.mark.parametrize("web_font", [True, False], ids=["web-font", "fallback-font"])
@pytest.mark.parametrize("label", ["TV", "Downstairs Living Room Cabinet"], ids=["short", "long"])
def test_the_device_filter_has_its_own_line_on_a_phone_only(
    server: str, open_page: OpenPage, label: str, web_font: bool
) -> None:
    """Sharing a line only until the wider web font arrives would move everything under it down."""
    page = open_page("about:blank", width=390, height=844, init_script=SAVED_DEVICE)
    relabel_device(page, server, label)
    if not web_font:
        page.route(FONT, lambda route: route.abort())
    page.goto(server)
    only, favorites = page.locator("#only-wrap"), page.locator("#fav-wrap")
    expect(only).to_contain_text(f"Only games for {label}")
    expect(tiles(page).first).to_be_visible()
    assert page.evaluate("document.fonts.ready.then(() => document.fonts.check('16px Inter'))") is web_font

    def boxes() -> tuple[dict[str, float], dict[str, float]]:
        first, second = only.bounding_box(), favorites.bounding_box()
        assert first is not None and second is not None
        return first, second  # type: ignore[return-value]

    first, second = boxes()
    assert second["y"] - (first["y"] + first["height"]) == 8  # the row gap and a filter's own margin, as a wrap has
    # The line is the filter's own, but the empty part of it is not: a stray tap there changes nothing.
    page.mouse.click(360, first["y"] + first["height"] / 2)  # inside the filters' right edge
    if label == "TV":
        expect(page.locator("#only-device")).to_be_checked()

    page.set_viewport_size({"width": 1280, "height": 900})
    first, second = boxes()
    assert second["y"] == first["y"]


# -- a cover is asked for only when its tile is about to be seen (issue #63) ------------------

# The ids of the tiles and Continue cards whose cover box is within `margin` px of the screen.
NEAR = """margin => [...document.querySelectorAll('.tile, .card')].filter(t => {
  const r = t.querySelector('.frame').getBoundingClientRect();
  return r.width > 0 && r.bottom > -margin - scrollY && r.top < innerHeight + margin && r.left < innerWidth;
}).map(t => t.dataset.id)"""


def many_games(page: Page, count: int = 120) -> tuple[list[str], list[str]]:
    """The first list is `count` made-up games. Returns the ids whose covers, and the lists, that were asked for."""
    art: list[str] = []
    lists: list[str] = []

    def listed(route: Route) -> None:
        lists.append(route.request.url)
        response = route.fetch()
        first = response.json()["games"][0]
        ids = [f"{'a' * 13}{n:03d}".translate(str.maketrans("0189", "wxyz")) for n in range(count)]
        games = [{**first, "id": i, "title": f"Game {n}", "art_url": f"/art/{i}"} for n, i in enumerate(ids)]
        route.fulfill(response=response, json={**response.json(), "games": games, "total": count})

    def cover(route: Route) -> None:
        art.append(route.request.url.split("/art/")[1])
        route.fulfill(body=tiny_png(), content_type="image/png")

    page.route(GAMES_LIST, listed)
    page.route("**/art/**", cover)
    return art, lists


def settled(page: Page) -> None:
    expect(page.locator("#continue .card").first).to_be_visible()
    expect(tiles(page)).to_have_count(120)
    painted(page)
    page.wait_for_timeout(300)  # long enough for anything else to be asked for


def asked_for(page: Page, art: list[str]) -> set[str]:
    return {name.split("?")[0] for name in art}


@pytest.mark.parametrize(("width", "height"), [(390, 844), (1280, 900)], ids=["phone", "desktop"])
def test_only_the_covers_on_screen_load_until_the_first_scroll(
    server: str, open_page: OpenPage, width: int, height: int
) -> None:
    page = open_page("about:blank", width=width, height=height)
    art, lists = many_games(page)
    page.goto(server)
    settled(page)
    on_screen = set(page.evaluate(NEAR, 0))
    assert asked_for(page, art) == on_screen
    assert len(on_screen) < 40
    assert len(lists) == 1

    page.mouse.wheel(0, height)
    page.wait_for_function("h => scrollY >= h", arg=height)
    painted(page)
    page.wait_for_timeout(300)
    near = set(page.evaluate(NEAR, 600))
    assert near - on_screen
    assert asked_for(page, art) == on_screen | near
    assert len(asked_for(page, art)) < 120
    no_console_problems(page)


def test_a_key_press_loads_the_covers_just_below_and_focus_loads_a_far_one(server: str, open_page: OpenPage) -> None:
    page = open_page("about:blank", width=1280, height=900)
    art, _lists = many_games(page)
    page.goto(server + "/?tv=1")
    settled(page)
    on_screen = set(page.evaluate(NEAR, 0))
    assert asked_for(page, art) == on_screen

    page.keyboard.press("Shift")
    near = set(page.evaluate(NEAR, 600))
    assert near - on_screen
    page.wait_for_timeout(300)
    assert asked_for(page, art) == near

    last = tiles(page).last
    last.focus()  # as the D-pad does, far past anything loaded
    expect(last.locator("img")).to_have_js_property("naturalWidth", 4)
    no_console_problems(page)


def test_a_redrawn_grid_keeps_its_loaded_covers(server: str, open_page: OpenPage) -> None:
    page = open_page("about:blank", width=1280, height=900)
    art, lists = many_games(page)
    stream = hold(page, "/api/events")
    page.goto(server)
    settled(page)
    on_screen = set(page.evaluate(NEAR, 0))
    page.evaluate("document.querySelector('.tile').dataset.old = '1'")
    # A sync that added a game: the grid is read again and swapped in place.
    event = 'retry: 600000\nevent: sync.finished\ndata: {"added": 1, "missing": 0}\n\n'
    stream.pop().fulfill(body=event, content_type="text/event-stream")
    expect(page.locator(".tile[data-old]")).to_have_count(0)
    assert len(lists) == 2
    with_covers = page.eval_on_selector_all(".tile img[src]", "all => all.map(i => i.closest('.tile').dataset.id)")
    assert set(with_covers) == {i for i in on_screen if page.locator(f'.tile[data-id="{i}"]').count()}
    painted(page)
    page.wait_for_timeout(300)
    assert asked_for(page, art) == on_screen
