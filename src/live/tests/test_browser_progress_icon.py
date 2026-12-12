"""The rider on the display's progress bars (live/_progress_rider.html) in Chromium: its front at
the fill edge at 0, 50 and 100 %, clamped to the bar's ends, its wheels on the bar's top edge; it
bobs only while the clock runs and not under reduced motion; it stays paper in the last minute;
the break screen's bar has one too; a theme's progress icon replaces the tractor, which comes back
when the icon fails to load; the theme preview shows the icon. Every page is checked for CSP
violations."""

import datetime
import os
import re
import struct
import zlib

import pytest
from django.urls import reverse
from django.utils import timezone

from conftest import COLLECT_CSP_VIOLATIONS
from live import themes
from live.models import BlindTimer, EventKind, OverlayStyle, Theme, ThemeEvent, ThemeProgressIcon
from live.tests.test_browser import assert_clean
from live.tests.test_browser_timer import (  # noqa: F401
    LAPTOP,
    PAPER_RGB,
    laptop,
    public_url,
    timed_game,
    until,
)

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

pytestmark = pytest.mark.django_db(transaction=True)

# Screenshots for a look by eye: TABLO_SHOTS=<dir> uv run pytest -n 0 <this file>.
TABLO_SHOTS = os.environ.get("TABLO_SHOTS")

# Two levels of 2 minutes: one second is under 1 % of the bar.
LEVELS = [(25, 50, 2), (50, 100, 2)]
# A level, a break with its own screen, a level.
WITH_BREAK = [(25, 50, 2), ("Перерыв", 2), (50, 100, 2)]
# The look of a real evening: 20-minute levels.
EVENING = [(100, 200, 20), (200, 400, 20), (300, 600, 20)]

BOARD = ".tablo-grid [data-progress-track]"
BREAK_SCREEN = "[data-break-screen] [data-progress-track]"
INK_RGB = "rgb(29, 27, 24)"

# The rider and its bar, as laid out, in one track.
GEOMETRY = """(selector) => {
  const track = document.querySelector(selector);
  const bar = track.querySelector("progress").getBoundingClientRect();
  const rider = track.querySelector("[data-progress-rider]").getBoundingClientRect();
  const progress = track.querySelector("progress");
  return {
    barLeft: bar.left, barRight: bar.right, barTop: bar.top, barWidth: bar.width,
    ratio: progress.max > 0 ? progress.value / progress.max : 0,
    riderLeft: rider.left, riderRight: rider.right, riderBottom: rider.bottom,
    riderHeight: rider.height, barHeight: bar.height,
  };
}"""


def paused(game, elapsed_seconds, *, position=1):
    """Hold the clock at ``position`` with ``elapsed_seconds`` played (paused: it stays there)."""
    now = timezone.now()
    BlindTimer.objects.filter(game=game).update(
        position=position,
        started_at=now - datetime.timedelta(seconds=elapsed_seconds),
        paused_at=now,
    )


def running(game, elapsed_seconds, *, position=1):
    started = timezone.now() - datetime.timedelta(seconds=elapsed_seconds)
    BlindTimer.objects.filter(game=game).update(
        position=position, started_at=started, paused_at=None
    )


def icon_png(width: int = 48, height: int = 32) -> bytes:
    """An RGBA PNG (colour type 6): an opaque block on a transparent field."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    def pixel(x, y):
        inside = width // 4 <= x < width * 3 // 4 and height // 4 <= y < height
        return bytes([200, 60, 40, 255]) if inside else bytes([0, 0, 0, 0])

    rows = b"".join(b"\x00" + b"".join(pixel(x, y) for x in range(width)) for y in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def icon_theme(**fields):
    created = Theme.objects.create(name="Значковая", **fields)
    return created, themes.store_progress_icon(
        created, themes.check_progress_icon(icon_png(), "icon.png")
    )


@pytest.fixture
def still(browser, live_server):
    """Open a page on a laptop screen with reduced motion (anonymous): frames that hold still."""
    contexts = []

    def open_page(path):
        context = browser.new_context(reduced_motion="reduce", **LAPTOP)
        contexts.append(context)
        context.add_init_script(COLLECT_CSP_VIOLATIONS)
        page = context.new_page()
        page.goto(live_server.url + path)
        page.evaluate("document.fonts.ready")
        return page

    yield open_page
    for context in contexts:
        context.close()


def synced(page):
    """Wait for the first sync's frame (the server's state drawn by tablo.js)."""
    until(page, "document.querySelector('[data-progress]').max > 0")
    page.wait_for_timeout(300)


def assert_front_at_the_fill(geometry):
    fill = geometry["barLeft"] + geometry["barWidth"] * geometry["ratio"]
    assert geometry["riderRight"] == pytest.approx(fill, abs=1)


def assert_on_the_bar(geometry):
    assert geometry["riderBottom"] == pytest.approx(geometry["barTop"], abs=1)
    assert geometry["riderHeight"] == pytest.approx(geometry["barHeight"] * 1.6, abs=1)


def test_rider_front_follows_the_fill(still):
    game = timed_game(rows=LEVELS)
    path = public_url(game)

    paused(game, 60)  # half of the level
    page = still(path)
    synced(page)
    half = page.evaluate(GEOMETRY, BOARD)
    assert half["ratio"] == pytest.approx(0.5)
    assert_front_at_the_fill(half)
    assert_on_the_bar(half)

    paused(game, 0)
    page.reload()
    synced(page)
    start = page.evaluate(GEOMETRY, BOARD)
    assert start["ratio"] == 0
    assert start["riderLeft"] == pytest.approx(start["barLeft"], abs=1)
    assert_on_the_bar(start)

    paused(game, 1)  # under 1 %: shorter than the rider, which stays on the bar
    page.reload()
    synced(page)
    early = page.evaluate(GEOMETRY, BOARD)
    assert 0 < early["ratio"] < 0.01
    assert early["riderLeft"] == pytest.approx(early["barLeft"], abs=1)

    paused(game, 120, position=2)  # the last level run out: the clock stays at 0:00
    page.reload()
    synced(page)
    expect(page.locator("[data-finished]")).to_be_visible()
    end = page.evaluate(GEOMETRY, BOARD)
    assert end["ratio"] == 1
    assert end["riderRight"] == pytest.approx(end["barRight"], abs=1)
    assert_on_the_bar(end)
    assert_clean(page)


def test_rider_is_set_on_the_first_frame(browser, live_server):
    """Before any sync answers, the rider stands where the server rendered the bar."""
    game = timed_game(rows=LEVELS)
    paused(game, 60)
    context = browser.new_context(reduced_motion="reduce", **LAPTOP)
    try:
        context.add_init_script(COLLECT_CSP_VIOLATIONS)
        page = context.new_page()
        page.route("**/state/**", lambda route: route.abort())
        page.goto(live_server.url + public_url(game))
        geometry = page.evaluate(GEOMETRY, BOARD)
        assert geometry["ratio"] == pytest.approx(0.5)
        assert_front_at_the_fill(geometry)
        assert_clean(page)
    finally:
        context.close()


def has_class(name):
    return re.compile(rf"\b{name}\b")


def animation(page):
    return page.locator(f"{BOARD} [data-progress-tractor]").evaluate(
        "el => getComputedStyle(el).animationName"
    )


def test_rider_bobs_only_while_the_clock_runs(laptop, still):  # noqa: F811
    game = timed_game(rows=EVENING)
    running(game, 30)
    page = laptop(public_url(game), signed_in=False)
    expect(page.locator("body")).to_have_class(has_class("tablo-is-running"))
    assert animation(page) == "tablo-rider-bob"
    assert_clean(page)

    paused(game, 30)
    page.reload()
    synced(page)
    expect(page.locator("body")).not_to_have_class(has_class("tablo-is-running"))
    assert animation(page) == "none"
    assert_clean(page)

    running(game, 30)
    calm = still(public_url(game))
    synced(calm)
    expect(calm.locator("body")).to_have_class(has_class("tablo-is-running"))
    assert animation(calm) == "none"
    assert_clean(calm)


def test_rider_stays_paper_in_the_last_minute(still):
    game = timed_game(rows=EVENING)
    paused(game, 20 * 60 - 42)
    page = still(public_url(game))
    synced(page)
    expect(page.locator("body")).to_have_class(has_class("tablo-last-minute"))
    rider = page.locator(f"{BOARD} [data-progress-tractor]")
    expect(rider).to_be_visible()
    body = page.locator(f"{BOARD} .tablo-tractor-body").first
    assert body.evaluate("el => getComputedStyle(el).fill") == PAPER_RGB
    assert_front_at_the_fill(page.evaluate(GEOMETRY, BOARD))
    assert_clean(page)


def test_break_screen_bar_has_its_rider(still):
    created = Theme.objects.create(name="Перерывная", is_active=True, tips="первый")
    ThemeEvent.objects.create(
        theme=created,
        kind=EventKind.BREAK,
        title="Перекур",
        style=OverlayStyle.FULLSCREEN,
        seconds=0,
    )
    game = timed_game(rows=WITH_BREAK)
    paused(game, 30, position=2)  # a quarter of the break
    page = still(public_url(game))

    expect(page.locator("[data-break-screen]")).to_be_visible(timeout=4000)
    until(page, "document.querySelector('[data-break-screen-progress]').max > 1")
    page.wait_for_timeout(300)
    geometry = page.evaluate(GEOMETRY, BREAK_SCREEN)
    assert geometry["ratio"] == pytest.approx(0.25)
    assert_front_at_the_fill(geometry)
    assert_on_the_bar(geometry)
    # The cut-outs take the break screen's ink, not the board's felt.
    hole = page.locator(f"{BREAK_SCREEN} .tablo-tractor-hole").first
    assert hole.evaluate("el => getComputedStyle(el).fill") == INK_RGB
    assert_clean(page)


def test_theme_icon_replaces_the_tractor(still):
    _, icon = icon_theme(is_active=True)
    game = timed_game(rows=LEVELS)
    paused(game, 60)
    page = still(public_url(game))

    image = page.locator(f"{BOARD} [data-progress-icon]")
    expect(image).to_be_visible(timeout=4000)
    until(page, f"document.querySelector('{BOARD} [data-progress-icon]').naturalWidth > 0")
    url = reverse("tablo_progress_icon", args=[icon.sha256])
    assert image.evaluate("el => el.getAttribute('src')") == url
    assert url.endswith(f"/tablo/icon/{icon.sha256}/")
    expect(page.locator(f"{BOARD} [data-progress-tractor]")).to_be_hidden()
    # The icon fills the rider's box, its picture at the box's front and bottom.
    assert image.evaluate("el => getComputedStyle(el).objectPosition") == "100% 100%"
    assert_front_at_the_fill(page.evaluate(GEOMETRY, BOARD))
    assert_clean(page)


def test_icon_that_fails_to_load_brings_the_tractor_back(still):
    _, icon = icon_theme(is_active=True)
    ThemeProgressIcon.objects.filter(pk=icon.pk).update(data=b"broken")  # same hash, bad bytes
    game = timed_game(rows=LEVELS)
    paused(game, 60)
    page = still(public_url(game))
    synced(page)
    page.wait_for_timeout(500)

    expect(page.locator(f"{BOARD} [data-progress-tractor]")).to_be_visible()
    expect(page.locator(f"{BOARD} [data-progress-icon]")).to_be_hidden()
    # The next syncs name the same icon: it stays failed, the tractor stays.
    page.wait_for_timeout(1500)
    expect(page.locator(f"{BOARD} [data-progress-tractor]")).to_be_visible()
    assert_clean(page)


ICON_REQUESTS = re.compile(r"/tablo/icon/[0-9a-f]{64}/$")
STATE_REQUESTS = re.compile(r"/tablo/[^/]+/state/")

# Every change of the riders' hidden attributes from now on, counted in window.riderFlips.
COUNT_RIDER_FLIPS = """() => {
  window.riderFlips = 0;
  const observer = new MutationObserver((changes) => { window.riderFlips += changes.length; });
  for (const rider of document.querySelectorAll("[data-progress-rider]")) {
    observer.observe(rider, { subtree: true, attributeFilter: ["hidden", "src"] });
  }
}"""


def test_tractor_stays_until_the_icon_has_loaded(browser, live_server):
    _, icon = icon_theme(is_active=True)
    game = timed_game(rows=LEVELS)
    paused(game, 60)
    context = browser.new_context(reduced_motion="reduce", **LAPTOP)
    context.add_init_script(COLLECT_CSP_VIOLATIONS)
    page = context.new_page()
    held = []

    def hold(route):
        held.append(route)

    page.route(ICON_REQUESTS, hold)
    # Not the load event: the held icon may be part of it.
    page.goto(live_server.url + public_url(game), wait_until="domcontentloaded")
    synced(page)
    image = page.locator(f"{BOARD} [data-progress-icon]")
    tractor = page.locator(f"{BOARD} [data-progress-tractor]")
    url = reverse("tablo_progress_icon", args=[icon.sha256])

    # The theme names the icon, its answer is held: the tractor rides meanwhile.
    until(page, f"document.querySelector('{BOARD} [data-progress-icon]').getAttribute('src')")
    assert image.get_attribute("src") == url
    page.wait_for_timeout(1500)  # syncs come and go while the icon loads
    expect(tractor).to_be_visible()
    expect(image).to_be_hidden()
    assert len(held) == 1  # both bars share the one request

    held[0].continue_()
    expect(image).to_be_visible(timeout=4000)
    expect(tractor).to_be_hidden()
    expect(page.locator(f"{BREAK_SCREEN} [data-progress-tractor]")).to_be_hidden()

    # Several syncs later: the icon was fetched once, nothing was rewritten, nothing flickered.
    page.evaluate(COUNT_RIDER_FLIPS)
    page.wait_for_timeout(3500)
    assert len(held) == 1
    assert page.evaluate("window.riderFlips") == 0
    expect(image).to_be_visible()
    assert_clean(page)
    context.close()


def test_rider_follows_the_fill_while_the_clock_runs(browser, live_server):
    """One page, a running clock: the display counts on its own between syncs, so with the state
    requests after the first held (a sync would measure the real server time again) and the
    page's clock moved forward, the rider's front stays on the moving fill edge, no reload."""
    game = timed_game(rows=LEVELS)
    running(game, 10)  # a 2-minute level, 10 s in
    context = browser.new_context(reduced_motion="reduce", **LAPTOP)
    context.add_init_script(COLLECT_CSP_VIOLATIONS)
    page = context.new_page()
    page.clock.install()
    answered = []
    held = []

    def state(route):
        if answered:
            held.append(route)
        else:
            answered.append(route.request.url)
            route.continue_()

    page.route(STATE_REQUESTS, state)
    page.goto(live_server.url + public_url(game))
    synced(page)
    page.evaluate("window.samePage = true")
    expect(page.locator("body")).to_have_class(re.compile(r"\btablo-is-running\b"))

    positions = [page.evaluate(GEOMETRY, BOARD)]
    for _ in range(2):
        page.clock.fast_forward(30_000)
        page.wait_for_timeout(300)  # a render tick of the (still flowing) page clock
        positions.append(page.evaluate(GEOMETRY, BOARD))

    assert page.evaluate("window.samePage") is True
    for geometry in positions:
        assert_front_at_the_fill(geometry)
        assert_on_the_bar(geometry)
    ratios = [geometry["ratio"] for geometry in positions]
    fronts = [geometry["riderRight"] for geometry in positions]
    assert ratios[0] == pytest.approx(10 / 120, abs=0.03)
    # 30 s of a 120 s level each step: a quarter of the bar.
    assert ratios[1] - ratios[0] == pytest.approx(0.25, abs=0.03)
    assert ratios[2] - ratios[1] == pytest.approx(0.25, abs=0.03)
    assert fronts[0] < fronts[1] < fronts[2]
    assert answered and held  # one sync answered, the later ones never reached the server
    assert_clean(page)
    context.close()


def test_preview_shows_the_theme_icon(laptop):  # noqa: F811
    created, icon = icon_theme()  # not active: the preview takes any theme
    page = laptop(reverse("live:theme_preview", args=[created.pk]))

    image = page.locator(f"{BOARD} [data-progress-icon]")
    expect(image).to_be_visible(timeout=4000)
    until(page, f"document.querySelector('{BOARD} [data-progress-icon]').naturalWidth > 0")
    assert image.evaluate("el => el.getAttribute('src')").endswith(f"/tablo/icon/{icon.sha256}/")
    expect(page.locator(f"{BOARD} [data-progress-tractor]")).to_be_hidden()
    assert_clean(page)


@pytest.mark.skipif(not TABLO_SHOTS, reason="TABLO_SHOTS not set")
def test_screenshots(still):
    game = timed_game(rows=EVENING)
    path = public_url(game)
    for name, elapsed in (("30", 6 * 60), ("0", 0), ("100", None), ("last-minute", 1158)):
        if elapsed is None:
            paused(game, 20 * 60, position=3)  # the last level run out
        else:
            paused(game, elapsed)
        page = still(path)
        synced(page)
        page.screenshot(path=f"{TABLO_SHOTS}/tablo-{name}.png", full_page=True)
        assert_clean(page)
