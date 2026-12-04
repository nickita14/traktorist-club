"""The structure editor typed in on a phone, in Chromium: a row's save never replaces the field in
use, never moves the page, Enter goes on to the next field, the big blind follows the small one,
and a new row takes the focus. The phone keypad itself (it opening and closing, its "Далее" key,
iOS focus rules) is not in desktop Chromium: that part is checked by hand on a phone."""

import pytest
from django.urls import reverse

from club.models import SeasonKind
from live.models import BlindTimer
from live.tests.conftest import live_game, seat
from live.tests.test_browser import PHONE, assert_clean, phone  # noqa: F401 - the fixture
from live.tests.test_browser_timer import timed_game

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

pytestmark = pytest.mark.django_db(transaction=True)

# Long enough to scroll on a phone; position 5 is a break.
LONG = [
    (25, 50, 20),
    (50, 100, 20),
    (75, 150, 20),
    (100, 200, 20),
    ("Перерыв", 10),
    (150, 300, 20),
    (200, 400, 20),
    (300, 600, 20),
    (400, 800, 20),
    (500, 1000, 20),
]

# Tags the field in use, so a test can tell it is still the same element after a response.
TAG_ACTIVE = (
    "() => { document.activeElement.dataset.sameNode = ''; return document.activeElement.id; }"
)
SAME_ACTIVE = (
    "() => 'sameNode' in document.activeElement.dataset ? document.activeElement.id : null"
)


def editor(phone, game):  # noqa: F811
    page = phone(reverse("live:blinds", args=[game.pk]))
    expect(page.locator("#small-1")).to_be_visible()
    return page


def levels(game):
    timer = BlindTimer.objects.get(game=game)
    return {level.position: level for level in timer.levels.all()}


def test_typing_keeps_the_field_the_caret_and_the_scroll(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    page.locator("#small-3").scroll_into_view_if_needed()
    page.locator("#small-3").click()
    page.keyboard.press("Control+A")
    page.keyboard.type("80")
    assert page.locator("#big-3").input_value() == "160"  # BB follows at once

    # Enter goes through the row, then on to the next row; the row saves when focus leaves it.
    page.keyboard.press("Enter")
    expect(page.locator("#big-3")).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("#minutes-3")).to_be_focused()
    page.keyboard.press("Control+A")
    page.keyboard.type("25")
    page.keyboard.press("Enter")
    expect(page.locator("#small-4")).to_be_focused()
    assert page.evaluate(TAG_ACTIVE) == "small-4"
    scrolled = page.evaluate("window.scrollY")
    page.keyboard.press("Control+A")
    page.keyboard.type("90")  # typed while row 3 is being saved

    expect(page.locator(".toast")).to_contain_text("Таймер: уровень 3 · 80 / 160, 25 мин")
    assert page.evaluate(SAME_ACTIVE) == "small-4"  # not replaced, still focused
    assert page.locator("#small-4").input_value() == "90"
    assert page.locator("#big-4").input_value() == "180"
    assert page.evaluate("window.scrollY") == scrolled
    level = levels(game)[3]
    assert (level.small_blind, level.big_blind, level.minutes) == (80, 160, 25)

    # A row answered while focus is in it (back in it before the answer came): the answer is
    # held back, but its fresh key is kept, so the next save is recorded (a spent key would be
    # "Уже записано" and lose the change).
    page.evaluate("htmx.trigger(document.getElementById('small-4').form, 'level-save')")
    expect(page.locator(".toast")).to_contain_text("уровень 4 · 90 / 180")
    assert page.evaluate(SAME_ACTIVE) == "small-4"
    page.keyboard.press("Control+A")
    page.keyboard.type("95")
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")  # out of row 4
    expect(page.locator(".toast")).to_contain_text("уровень 4 · 95 / 190")
    assert (levels(game)[4].small_blind, levels(game)[4].big_blind) == (95, 190)
    assert_clean(page)


def test_big_blind_typed_by_hand_stays(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    page.locator("#big-6").fill("350")
    page.locator("#small-6").fill("200")
    assert page.locator("#big-6").input_value() == "350"
    page.locator("#big-6").fill("")  # cleared: it follows the small blind again
    page.locator("#small-6").fill("250")
    assert page.locator("#big-6").input_value() == "500"

    # The add block too.
    page.locator("#add-small").fill("700")
    assert page.locator("#add-big").input_value() == "1400"
    assert_clean(page)


def test_a_poll_answer_never_replaces_the_field_in_use(phone):  # noqa: F811
    """The poll asked while nobody typed and answered after a field got focus: dropped."""
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    poll = """([focus]) => new Promise(done => {
      document.activeElement.blur();
      document.addEventListener('htmx:afterRequest', () => setTimeout(done), {once: true});
      htmx.ajax('GET', location.pathname,
        {source: '#blinds', target: '#blinds', swap: 'outerHTML'});
      const field = document.getElementById('minutes-2');
      field.dataset.sameNode = '';
      if (focus) field.focus();
    })"""

    page.evaluate(poll, [True])
    assert page.evaluate(SAME_ACTIVE) == "minutes-2"

    page.evaluate(poll, [False])  # nobody typing: the poll swaps as before
    assert page.locator("#minutes-2").get_attribute("data-same-node") is None


# A poll of ``selector`` sent now; resolves once it is answered (swapped in or dropped). The
# element tagged beforehand loses its tag only if the poll swapped it.
POLL = """([selector, tagged]) => new Promise(done => {
  document.querySelector(tagged).dataset.sameNode = '';
  document.addEventListener('htmx:afterRequest', () => setTimeout(done), {once: true});
  htmx.ajax('GET', location.pathname,
    {source: selector, target: selector, swap: 'outerHTML'});
})"""

# A structure editor row typed in and left unsaved, with nothing focused (as after the phone
# locked before the row was sent).
FORGOTTEN_ROW = """() => {
  const form = document.createElement('form');
  form.dataset.levelForm = '';
  form.dataset.dirty = '';
  form.innerHTML = '<input type="number" name="small" value="5">';
  document.body.append(form);
  document.activeElement.blur();
}"""


def test_a_forgotten_unsaved_row_never_freezes_the_board(phone):  # noqa: F811
    game = live_game(SeasonKind.TOUR)
    seat(game, "Альфа", "Браво")
    page = phone(reverse("live:board", args=[game.pk]))
    page.evaluate(FORGOTTEN_ROW)

    page.evaluate(POLL, ["#board", "#board"])
    assert page.locator("#board").get_attribute("data-same-node") is None  # refreshed


def test_an_unsaved_row_without_focus_does_not_hold_the_editor(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    page.locator("#minutes-2").fill("33")
    page.evaluate("document.activeElement.blur()")  # leaving the row sends it
    expect(page.locator(".toast")).to_contain_text("уровень 2 · 50 / 100, 33 мин")
    # A row still marked unsaved with nothing focused does not hold the poll back.
    page.evaluate("document.getElementById('minutes-4').form.dataset.dirty = ''")

    page.evaluate(POLL, ["#blinds", "#minutes-3"])
    assert page.locator("#minutes-3").get_attribute("data-same-node") is None  # refreshed


def test_hidden_page_sends_the_row(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    page.locator("#minutes-2").fill("34")
    page.evaluate(
        "() => { Object.defineProperty(document, 'visibilityState', {value: 'hidden'});"
        " document.dispatchEvent(new Event('visibilitychange')); }"
    )
    expect(page.locator(".toast")).to_contain_text("уровень 2 · 50 / 100, 34 мин")
    assert levels(game)[2].minutes == 34


def test_a_refused_row_stays_marked_until_saved(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    row = page.locator("#level-3")
    page.locator("#minutes-3").fill("999")  # above the 240 limit: refused
    page.evaluate("htmx.trigger(document.getElementById('minutes-3').form, 'level-save')")

    expect(page.locator(".toast")).to_contain_text("Минуты: от 1 до 240.")
    expect(row).to_have_class("blinds-row blinds-row-unsaved")
    note = row.locator(".blinds-unsaved-note")
    expect(note).to_have_text("Не сохранено: Минуты: от 1 до 240.")
    assert row.evaluate("el => getComputedStyle(el).outlineColor") == "rgb(179, 38, 30)"
    assert page.locator("#minutes-3").input_value() == "999"  # kept as typed, focus kept
    expect(page.locator("#minutes-3")).to_be_focused()

    page.locator(".toast").get_by_role("button", name="Закрыть").click()  # gone: the mark stays
    expect(note).to_be_visible()

    # A save that succeeds while focus is still in the row clears the mark.
    page.locator("#minutes-3").fill("30")
    page.evaluate("htmx.trigger(document.getElementById('minutes-3').form, 'level-save')")
    expect(page.locator(".toast")).to_contain_text("уровень 3 · 75 / 150, 30 мин")
    expect(row).to_have_class("blinds-row")
    expect(note).to_have_count(0)

    # Refused again, then left: the row is answered once more and comes back as stored.
    page.locator("#minutes-3").fill("999")
    page.locator("#minutes-3").press("Tab")
    expect(page.locator(".toast")).to_contain_text("Минуты: от 1 до 240.")
    expect(page.locator("#minutes-3")).to_have_value("30")
    expect(row.locator(".blinds-unsaved-note")).to_have_count(0)
    assert levels(game)[3].minutes == 30
    assert_clean(page)


def test_enter_in_a_break_row_does_not_submit_the_page(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    url = page.url
    page.locator("#minutes-5").fill("12")
    page.locator("#minutes-5").press("Enter")
    expect(page.locator("#small-6")).to_be_focused()
    expect(page.locator(".toast")).to_contain_text("Перерыв, 12 мин")
    assert page.url == url
    assert levels(game)[5].minutes == 12


def test_a_new_row_takes_the_focus(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    page.get_by_role("button", name="+ Уровень").scroll_into_view_if_needed()
    page.locator("#add-small").fill("600")
    page.get_by_role("button", name="+ Уровень").click()

    new = page.locator("#small-11")
    expect(new).to_be_focused()
    assert new.input_value() == "600"
    assert page.locator("#big-11").input_value() == "1200"
    # In view, above the sticky bottom bar.
    box = new.bounding_box()
    bar = page.locator(".bottom-bar").bounding_box()
    assert box["y"] >= 0
    assert box["y"] + box["height"] <= bar["y"]
    assert levels(game)[11].ante == 0
    assert page.evaluate("document.documentElement.scrollWidth") <= PHONE["viewport"]["width"]
    assert_clean(page)
