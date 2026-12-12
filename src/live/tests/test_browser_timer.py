"""The blind timer in a real browser: the display counting on its own, offline and back, edits
from the phone reaching it, its controls, its felt colors, the level's progress bar, the last
minute in red, the level change gong, and the phone screens. Every page is checked for CSP
violations."""

import datetime
import json
import re
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from club.models import SeasonKind
from club.tests.factories import make_structure
from conftest import COLLECT_CSP_VIOLATIONS
from live import actions
from live.models import BlindTimer, EventKind, OverlayStyle, Theme, ThemeEvent
from live.tests.conftest import key, live_game, seat
from live.tests.test_browser import assert_clean, assert_touch_targets, phone  # noqa: F401

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

pytestmark = pytest.mark.django_db(transaction=True)

LAPTOP = {"viewport": {"width": 1280, "height": 800}}
PHONE_HEIGHT = 844
CASES = json.loads((Path(__file__).parent / "clock_cases.json").read_text())

# Short levels, so the clock changes level within a test: 1-2 one minute, a break, level 3.
SHORT = [(25, 50, 1), (50, 100, 1, 10), ("Перерыв · аддон", 1, "addon"), (100, 200, 1)]


@pytest.fixture
def fast_sync(settings):
    settings.TIMER_SYNC_SECONDS = 1


@pytest.fixture
def laptop(browser, live_server, admin_user, client):
    """Open a page on a laptop-sized screen, signed in as a superuser or not at all."""
    contexts = []

    def open_page(path, *, signed_in=True):
        context = browser.new_context(**LAPTOP)
        contexts.append(context)
        if signed_in:
            client.force_login(admin_user)
            session = client.cookies["sessionid"].value
            context.add_cookies([{"name": "sessionid", "value": session, "url": live_server.url}])
        context.add_init_script(COLLECT_CSP_VIOLATIONS)
        page = context.new_page()
        page.goto(live_server.url + path)
        page.evaluate("document.fonts.ready")
        return page

    yield open_page
    for context in contexts:
        context.close()


def timed_game(rows=SHORT):
    game = live_game(SeasonKind.TOUR)
    seat(game, "Альфа", "Браво")
    actions.start_timer(game.pk, key(), None, make_structure(rows=rows).pk)
    return game


def running(game, *, left_seconds, position=1):
    """Run the clock at ``position`` with ``left_seconds`` to go (levels are 1 minute)."""
    started = timezone.now() - datetime.timedelta(seconds=60 - left_seconds)
    BlindTimer.objects.filter(game=game).update(
        position=position, started_at=started, paused_at=None
    )


def public_url(game):
    return reverse("tablo_public", args=[BlindTimer.objects.get(game=game).display_token])


def left(game, seconds, *, position=1, minutes=1):
    """Run the clock at ``position`` (a row of ``minutes``) with ``seconds`` to go."""
    started = timezone.now() - datetime.timedelta(seconds=minutes * 60 - seconds)
    BlindTimer.objects.filter(game=game).update(
        position=position, started_at=started, paused_at=None
    )


def until(page, expression, timeout=5000):
    """Poll ``expression`` until it is true. Not wait_for_function: under the strict CSP its
    polling evaluates a string, which 'unsafe-eval' would have to allow."""
    for _ in range(timeout // 100):
        if page.evaluate(expression):
            return
        page.wait_for_timeout(100)
    raise AssertionError(f"still false after {timeout} ms: {expression}")


def computed(page, selector, prop):
    return page.locator(selector).first.evaluate(f"el => getComputedStyle(el).{prop}")


# tokens.css: the display's felt and the stamp red of the last minute.
FELT_RGB = "rgb(22, 33, 27)"
FELT_MUTED_RGB = "rgb(168, 176, 162)"
PAPER_RGB = "rgb(242, 237, 227)"
ACCENT_RGB = "rgb(179, 38, 30)"
LAST_MINUTE = re.compile(r"\btablo-last-minute\b")


def test_js_clock_matches_the_python_cases(laptop):
    game = timed_game()
    page = laptop(public_url(game), signed_in=False)

    results = page.evaluate(
        """({rows, cases}) => cases.map(({position, started, paused, expect}) => {
            const now = 1_790_000_000_000;
            const levels = rows.map(([kind, minutes], i) => ({
              position: i + 1, minutes, label: kind === "B" ? "Перерыв" : "",
              small: kind === "L" ? 25 : null, big: kind === "L" ? 50 : null,
              ante: 0, addon: i === 3,
            }));
            const at = (s) => s === null ? null : now + s * 1000;
            const c = BlindClock.clockAt(levels, position, at(started), at(paused), now);
            return {position: c.current.position, remaining: c.remaining / 1000,
                    finished: c.finished,
                    until_break: c.untilBreak === null ? null : c.untilBreak / 1000,
                    last_minute: c.lastMinute};
        })""",
        CASES,
    )

    assert results == [case["expect"] for case in CASES["cases"]]
    assert page.evaluate("BlindClock.format(877000)") == "14:37"
    assert page.evaluate("BlindClock.money(12500)") == "12 500"


def test_keeps_counting_offline_and_resyncs(laptop, fast_sync):
    game = timed_game()
    running(game, left_seconds=3)
    page = laptop(public_url(game), signed_in=False)
    expect(page.locator("[data-level-line]")).to_contain_text("Уровень 1")

    page.context.set_offline(True)

    # The next level comes from the local clock, with the blinds it already had.
    expect(page.locator("[data-level-line]")).to_have_text("Уровень 2 · из 3 · 1 мин", timeout=6000)
    expect(page.locator("[data-blinds-now]")).to_have_text("50 / 100")
    expect(page.locator("[data-offline]")).to_be_visible()
    expect(page.locator("[data-clock]")).not_to_have_text("00:00")

    # Meanwhile the organizer pauses on the phone; the display learns it once back online.
    actions.set_paused(game.pk, key(), None, True)
    page.context.set_offline(False)

    expect(page.locator("[data-offline]")).to_be_hidden(timeout=5000)
    expect(page.locator("[data-paused-stamp]")).to_be_visible()
    frozen = page.locator("[data-clock]").text_content()
    # Not a wait for something to happen but a window in which nothing may: a running clock
    # shows a new second within 1 s plus one render (every 250 ms).
    page.wait_for_timeout(1500)
    assert page.locator("[data-clock]").text_content() == frozen
    assert_clean(page)


def test_phone_edits_reach_the_display(laptop, fast_sync):
    game = timed_game()
    running(game, left_seconds=50)
    page = laptop(public_url(game), signed_in=False)
    expect(page.locator("[data-until-break]")).to_have_text("01:50")
    expect(page.locator("[data-blinds-next]")).to_have_text("50 / 100")

    actions.edit_level(game.pk, key(), None, 2, minutes=5, small=75, big=150, ante=0)
    actions.add_level(game.pk, key(), None, small=200, big=400, ante=0, minutes=1)

    expect(page.locator("[data-until-break]")).to_contain_text("05:", timeout=4000)
    expect(page.locator("[data-blinds-next]")).to_have_text("75 / 150")
    expect(page.locator("[data-level-line]")).to_contain_text("из 4")
    expect(page.locator("[data-until-break-note]")).to_have_text("после 2-го уровня · аддон")
    assert_clean(page)


def test_break_and_no_break_left(laptop, fast_sync):
    game = timed_game()
    running(game, left_seconds=30, position=3)
    page = laptop(public_url(game), signed_in=False)

    expect(page.locator("[data-break]")).to_be_visible()
    expect(page.locator("[data-blinds]")).to_be_hidden()
    expect(page.locator("[data-break-label]")).to_have_text("Перерыв · аддон")
    expect(page.locator("[data-break-next-value]")).to_have_text("100 / 200")

    running(game, left_seconds=30, position=4)
    expect(page.locator("[data-until-break-block]")).to_be_hidden(timeout=4000)
    expect(page.locator("[data-blinds-now]")).to_have_text("100 / 200")

    running(game, left_seconds=1, position=4)
    expect(page.locator("[data-finished]")).to_be_visible(timeout=5000)
    expect(page.locator("[data-clock]")).to_have_text("00:00")
    assert_clean(page)


def test_revoked_link_stops_the_display(laptop, fast_sync):
    game = timed_game()
    page = laptop(public_url(game), signed_in=False)
    assert page.locator("[data-act]").count() == 0

    actions.reset_link(game.pk, key(), None)

    expect(page.locator("[data-level-line]")).to_contain_text("Табло отключено", timeout=4000)


def test_organizer_controls(laptop):
    game = timed_game(rows=[(25, 50, 20), (50, 100, 20), (100, 200, 20)])
    page = laptop(reverse("live:tablo", args=[game.pk]))
    toggle = page.locator('[data-act="toggle"]')
    expect(toggle).to_have_text("Продолжить")
    expect(page.locator("[data-paused-stamp]")).to_be_visible()

    toggle.click()
    expect(toggle).to_have_text("Пауза")
    expect(page.locator("[data-paused-stamp]")).to_be_hidden()
    assert BlindTimer.objects.get(game=game).paused_at is None

    page.keyboard.press("Space")
    expect(toggle).to_have_text("Продолжить")
    assert BlindTimer.objects.get(game=game).paused_at is not None

    page.get_by_role("button", name="+1 мин").click()
    expect(page.locator("[data-clock]")).to_have_text("21:00")
    page.get_by_label("Следующий уровень").click()
    expect(page.locator("[data-level-line]")).to_have_text("Уровень 2 · из 3 · 20 мин")
    page.get_by_label("Предыдущий уровень").click()
    expect(page.locator("[data-level-line]")).to_contain_text("Уровень 1")
    page.get_by_label("Предыдущий уровень").click()
    expect(page.locator("[data-message]")).to_have_text("Это первый уровень.")

    expect(page.locator("[data-sound-prompt]")).to_be_hidden()  # the first click enabled it
    clock_size = page.locator("[data-clock]").evaluate("el => getComputedStyle(el).fontSize")
    assert 200 <= float(clock_size.removesuffix("px")) <= 240
    assert page.evaluate("document.documentElement.scrollWidth") <= LAPTOP["viewport"]["width"]
    assert_clean(page)


def test_phone_strip_ticks_and_opens_the_editor(phone):  # noqa: F811
    game = timed_game(rows=[(25, 50, 20), ("Перерыв · аддон", 15, "addon"), (50, 100, 20)])
    running(game, left_seconds=1190)
    page = phone(reverse("live:board", args=[game.pk]))

    clock = page.locator("[data-timer] [data-clock]")
    first = clock.text_content()
    expect(clock).not_to_have_text(first, timeout=3000)
    assert page.locator("[data-timer]").get_by_role("button", name="Пауза").is_visible()
    assert_touch_targets(page)
    assert_clean(page)

    page.get_by_role("link", name="Структура").click()
    page.wait_for_url(f"**{reverse('live:blinds', args=[game.pk])}")
    page.get_by_label("Минут: уровень 2").fill("25")
    page.get_by_label("Минут: уровень 2").press("Tab")

    expect(page.locator(".toast")).to_contain_text("Таймер: уровень 2 · 50 / 100, 25 мин")
    assert list(BlindTimer.objects.get(game=game).levels.values_list("minutes", flat=True)) == [
        20,
        15,
        25,
    ]
    assert_touch_targets(page)
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    assert_clean(page)


def test_phone_adds_a_break_with_the_addon(phone):  # noqa: F811
    game = timed_game(rows=[(25, 50, 20), (50, 100, 20)])
    page = phone(reverse("live:blinds", args=[game.pk]))
    assert_touch_targets(page)

    page.get_by_label("Название перерыва").fill("Перерыв · аддон")
    page.get_by_label("Минут перерыва").fill("15")
    page.get_by_label("перерыв на аддон").check()
    page.get_by_role("button", name="+ Перерыв").click()

    expect(page.locator(".toast")).to_contain_text("добавлен перерыв «Перерыв · аддон», 15 мин")
    expect(page.get_by_label("перерыв на аддон")).to_have_count(0)
    level = BlindTimer.objects.get(game=game).levels.get(position=3)
    assert (level.label, level.minutes, level.addon_break) == ("Перерыв · аддон", 15, True)
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    assert_clean(page)


SHARE_STUB = """Object.defineProperty(navigator, 'share', {
  configurable: true, value: async data => { window.sharedWith = data; },
});
Object.defineProperty(navigator, 'canShare', {configurable: true, value: () => true});"""
NO_SHARE = """Object.defineProperty(navigator, 'share', {configurable: true, value: undefined});"""


def blinds_page(phone, game, init_script):  # noqa: F811
    page = phone(reverse("live:blinds", args=[game.pk]))
    page.add_init_script(init_script)
    page.reload()
    return page


def test_share_opens_the_share_sheet(phone):  # noqa: F811
    game = timed_game()
    link = public_url(game)
    page = blinds_page(phone, game, SHARE_STUB)

    page.get_by_role("button", name="Поделиться табло").click()

    shared = page.wait_for_function("window.sharedWith").json_value()
    assert shared["url"].endswith(link)
    assert shared["title"] == "Табло · Тестовая структура"
    expect(page.locator(".toast")).to_have_count(0)
    assert_clean(page)


def test_share_falls_back_to_copying(phone):  # noqa: F811
    game = timed_game()
    page = blinds_page(phone, game, NO_SHARE)
    origin = page.url.split("/", 3)[:3]
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin="/".join(origin))

    page.get_by_role("button", name="Поделиться табло").click()

    expect(page.locator(".toast-text")).to_have_text("Ссылка на табло скопирована.")
    assert page.evaluate("navigator.clipboard.readText()").endswith(public_url(game))
    assert_clean(page)


def test_new_link_asks_first(phone):  # noqa: F811
    game = timed_game()
    page = phone(reverse("live:blinds", args=[game.pk]))
    old = BlindTimer.objects.get(game=game).display_token
    messages, resets = [], []
    reset_url = reverse("live:act", args=[game.pk, "link-reset"])
    page.on("request", lambda request: request.url.endswith(reset_url) and resets.append(request))

    page.once("dialog", lambda dialog: (messages.append(dialog.message), dialog.dismiss()))
    page.get_by_role("button", name="Новая ссылка").click()
    assert BlindTimer.objects.get(game=game).display_token == old
    assert "Старая перестанет работать на всех открытых табло" in messages[0]

    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Новая ссылка").click()
    expect(page.locator(".toast")).to_contain_text("Табло: новая ссылка")
    assert len(resets) == 1  # the dismissed click sent nothing
    new = BlindTimer.objects.get(game=game).display_token
    assert new != old
    assert page.locator("[data-share]").get_attribute("data-share").endswith(f"/tablo/{new}/")


def test_bottom_bar_goes_back_to_the_board(phone):  # noqa: F811
    game = timed_game()
    page = phone(reverse("live:blinds", args=[game.pk]))
    bar = page.locator(".bottom-bar")
    assert bar.evaluate("el => getComputedStyle(el).position") == "sticky"
    # Sticky at the bottom of the screen even before scrolling to the end.
    box = bar.bounding_box()
    assert box["y"] + box["height"] <= PHONE_HEIGHT + 1
    assert_touch_targets(page)
    assert page.evaluate("document.documentElement.scrollWidth") <= 390

    bar.get_by_role("link", name="← К игре").click()
    page.wait_for_url(f"**{reverse('live:board', args=[game.pk])}")


# Two-minute levels: outside the last minute.
LONGER = [(25, 50, 2), (50, 100, 2, 10), ("Перерыв · аддон", 1, "addon"), (100, 200, 2)]


def test_board_is_felt_with_paper_text(laptop):
    game = timed_game(rows=LONGER)
    left(game, 100, minutes=2)
    page = laptop(public_url(game), signed_in=False)
    expect(page.locator("[data-clock]")).not_to_have_text("--:--")

    assert computed(page, "body", "backgroundColor") == FELT_RGB
    assert computed(page, "[data-clock]", "color") == PAPER_RGB
    assert computed(page, "[data-blinds-now]", "color") == PAPER_RGB
    assert computed(page, ".tablo-label", "color") == FELT_MUTED_RGB
    assert computed(page, "[data-level-line]", "color") == FELT_MUTED_RGB
    assert_clean(page)


def progress_and_clock(page, name="progress", clock="clock"):
    return page.evaluate(
        f"""() => {{
            const bar = document.querySelector("[data-{name}]");
            const [m, s] = document.querySelector("[data-{clock}]").textContent.split(":");
            return {{value: bar.value, max: bar.max, remaining: Number(m) * 60 + Number(s),
                     height: bar.getBoundingClientRect().height}};
        }}"""
    )


def assert_matches_the_clock(bar):
    # The clock rounds up whole seconds; the bar is fractional: within one second.
    assert bar["max"] - bar["remaining"] - 0.05 <= bar["value"] <= bar["max"] - bar["remaining"] + 1


def test_progress_bar_is_thick_and_follows_the_clock(laptop, fast_sync):
    game = timed_game(rows=LONGER)
    left(game, 100, minutes=2)
    page = laptop(public_url(game), signed_in=False)
    expect(page.locator("[data-clock]")).not_to_have_text("--:--")

    first = progress_and_clock(page)
    assert first["height"] >= 12
    assert first["max"] == 120
    assert_matches_the_clock(first)
    page.wait_for_timeout(1500)
    later = progress_and_clock(page)
    assert later["value"] > first["value"] + 1
    assert_matches_the_clock(later)
    assert computed(page, "[data-progress]", "backgroundColor") == "rgb(52, 68, 58)"  # felt-rule

    # On a break of the board (no theme): the same bar, counting the break.
    running(game, left_seconds=30, position=3)
    expect(page.locator("[data-break]")).to_be_visible(timeout=4000)
    page.wait_for_timeout(300)
    on_break = progress_and_clock(page)
    assert on_break["max"] == 60
    assert 29 <= on_break["value"] <= 32
    assert_matches_the_clock(on_break)
    assert_clean(page)


def test_break_screen_has_its_progress_bar(laptop, fast_sync):
    created = Theme.objects.create(name="Проверочная", is_active=True, tips="первый")
    ThemeEvent.objects.create(
        theme=created,
        kind=EventKind.BREAK,
        title="Перекур",
        style=OverlayStyle.FULLSCREEN,
        seconds=0,
    )
    game = timed_game()
    running(game, left_seconds=45, position=3)
    page = laptop(public_url(game), signed_in=False)

    expect(page.locator("[data-break-screen]")).to_be_visible(timeout=4000)
    page.wait_for_timeout(300)
    bar = progress_and_clock(page, "break-screen-progress", "break-screen-clock")
    assert bar["height"] >= 12
    assert bar["max"] == 60
    assert_matches_the_clock(bar)
    assert_clean(page)


def test_last_minute_turns_the_board_red(laptop, fast_sync, client):
    rows = [(25, 50, 2), (50, 100, 5), ("Перерыв", 2), (100, 200, 5)]
    game = timed_game(rows=rows)
    left(game, 65, minutes=2)
    assert "tablo-last-minute" not in client.get(public_url(game)).content.decode()
    page = laptop(public_url(game), signed_in=False)
    body = page.locator("body")
    expect(page.locator("[data-clock]")).not_to_have_text("--:--")
    expect(body).not_to_have_class(LAST_MINUTE)
    assert computed(page, "body", "backgroundColor") == FELT_RGB

    left(game, 59, minutes=2)
    # The server renders it on the first frame too.
    assert "tablo-last-minute" in client.get(public_url(game)).content.decode()
    expect(body).to_have_class(LAST_MINUTE, timeout=2500)
    assert computed(page, "body", "backgroundColor") == ACCENT_RGB
    assert computed(page, "[data-clock]", "color") == PAPER_RGB
    assert computed(page, ".tablo-label", "color") == PAPER_RGB

    # Paused inside the last minute: still red, the stamp a paper plaque.
    actions.set_paused(game.pk, key(), None, True)
    expect(page.locator("[data-paused-stamp]")).to_be_visible(timeout=3000)
    expect(body).to_have_class(LAST_MINUTE)
    assert computed(page, "[data-paused-stamp]", "backgroundColor") == PAPER_RGB
    assert computed(page, "[data-paused-stamp]", "color") == ACCENT_RGB

    # The level changes: back to felt.
    left(game, 1, minutes=2)
    expect(page.locator("[data-level-line]")).to_contain_text("Уровень 2", timeout=4000)
    expect(body).not_to_have_class(LAST_MINUTE)
    assert computed(page, "body", "backgroundColor") == FELT_RGB

    # A break's last minute is not red.
    left(game, 30, position=3, minutes=2)
    expect(page.locator("[data-break]")).to_be_visible(timeout=4000)
    page.wait_for_timeout(500)
    expect(body).not_to_have_class(LAST_MINUTE)
    assert computed(page, "body", "backgroundColor") == FELT_RGB
    assert_clean(page)


def test_no_ante_on_the_display(laptop):
    game = timed_game(rows=[(25, 50, 20, 5), (50, 100, 20, 10)])
    page = laptop(public_url(game), signed_in=False)
    expect(page.locator("[data-blinds-now]")).to_have_text("25 / 50")

    assert "анте" not in page.content().lower()
    assert page.get_by_text(re.compile("анте", re.IGNORECASE)).count() == 0
    assert_clean(page)


# Records every Web Audio oscillator started: its frequency and when it starts and stops (the
# context's seconds).
RECORD_OSCILLATORS = """
window.oscillators = [];
const start = OscillatorNode.prototype.start;
OscillatorNode.prototype.start = function (when = 0) {
  const entry = { frequency: this.frequency.value, start: when, stop: null };
  this.recorded = entry;
  window.oscillators.push(entry);
  return start.call(this, when);
};
const stop = OscillatorNode.prototype.stop;
OscillatorNode.prototype.stop = function (when = 0) {
  if (this.recorded) {
    this.recorded.stop = when;
  }
  return stop.call(this, when);
};
"""


def test_level_change_plays_the_gong(browser, live_server, fast_sync):
    game = timed_game(rows=[(25, 50, 1), (50, 100, 1), (100, 200, 1)])
    running(game, left_seconds=2)
    context = browser.new_context(**LAPTOP)
    context.add_init_script(COLLECT_CSP_VIOLATIONS)
    context.add_init_script(RECORD_OSCILLATORS)
    page = context.new_page()
    try:
        page.goto(live_server.url + public_url(game))
        line = page.locator("[data-level-line]")
        expect(line).to_contain_text("Уровень 2", timeout=5000)
        page.wait_for_timeout(300)
        assert page.evaluate("window.oscillators.length") == 0  # no sound before the tap

        page.locator("[data-sound-prompt]").click()
        running(game, left_seconds=2, position=2)
        expect(line).to_contain_text("Уровень 3", timeout=5000)
        until(page, "window.oscillators.length >= 7", timeout=3000)
        played = page.evaluate("window.oscillators")
        assert len({round(entry["frequency"]) for entry in played}) >= 7
        assert max(entry["stop"] - entry["start"] for entry in played) >= 2
        # Not the old double beep: no short 880 Hz tone.
        assert not [
            entry
            for entry in played
            if entry["frequency"] == 880 and entry["stop"] - entry["start"] < 0.3
        ]
        assert_clean(page)
    finally:
        context.close()
