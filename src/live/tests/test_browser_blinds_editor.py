"""The structure editor typed in on a phone, in Chromium: a row's save never replaces the field in
use, never moves the page, Enter goes on to the next field, the big blind follows the small one,
and a new row takes the focus. The phone keypad itself (it opening and closing, its "Далее" key,
iOS focus rules) is not in desktop Chromium: that part is checked by hand on a phone."""

import re
from contextlib import contextmanager
from urllib.parse import parse_qs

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


# Resolves once htmx has handled the answer to a structure editor row's save and settled it
# (htmx gives a swapped-in row the old one's attributes until it settles). On the forms
# themselves: a row its answer replaced is detached, and an event on it never reaches the
# document. Fails after 5 s instead of hanging (evaluate has no timeout of its own).
ARM_SAVE_DONE = """() => {
  window.saveDone = new Promise((done, fail) => {
    const forms = [...document.querySelectorAll('form[data-level-form]')];
    const handled = event => {
      forms.forEach(form => form.removeEventListener('htmx:afterRequest', handled));
      if (!event.detail.successful) {
        setTimeout(done);  // nothing to settle
        return;
      }
      document.addEventListener('htmx:afterSettle', () => setTimeout(done), {once: true});
    };
    forms.forEach(form => form.addEventListener('htmx:afterRequest', handled));
    setTimeout(() => fail(new Error('no save was answered')), 5000);
  });
}"""


class Saves:
    """Every row save (POST level-edit) of a page goes through here: held until the test
    releases it (``mode="hold"``), let through at once (``"pass"``) or failed as a network error
    (``"abort"``). Held answers arrive exactly when the test says, so no test races its own
    request."""

    def __init__(self, page, game, mode="hold"):
        self.page = page
        self.mode = mode
        self.path = reverse("live:act", args=[game.pk, "level-edit"])
        self.held = []
        self.sent = []  # what each save posted, in order
        page.route(f"**{self.path}", self._route)

    def _route(self, route):
        self.sent.append({k: v[0] for k, v in parse_qs(route.request.post_data).items()})
        if self.mode == "hold":
            self.held.append(route)
        elif self.mode == "abort":
            route.abort("internetdisconnected")
        else:
            route.continue_()

    @contextmanager
    def expect(self):
        """The block sends one save; it has reached the route when the block ends."""
        count = len(self.sent)
        with self.page.expect_request(lambda r: r.method == "POST" and r.url.endswith(self.path)):
            yield
        # The route message follows the request event on the same connection: one more round
        # trip and the route above has run.
        self.page.evaluate("0")
        assert len(self.sent) == count + 1

    def release(self, index=0):
        """Let a held save through; returns once htmx has handled its answer."""
        self.page.evaluate(ARM_SAVE_DONE)
        self.held[index].continue_()
        self.page.evaluate("window.saveDone")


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

    # A row answered while focus is in it: the answer is held back, and the next save of that
    # row goes out with a key of its own (a spent key would be "Уже записано" and lose it).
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


# A poll of ``selector`` sent now; resolves once it is answered (swapped in or dropped), fails
# after 5 s if it never went out. The element tagged beforehand loses its tag only if the poll
# swapped it.
POLL = """([selector, tagged]) => new Promise((done, fail) => {
  document.querySelector(tagged).dataset.sameNode = '';
  document.addEventListener('htmx:afterRequest', () => setTimeout(done), {once: true});
  setTimeout(() => fail(new Error('the poll did not go out')), 5000);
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
    """Refused while focus is back in the row: it keeps what was typed, marked unsaved, until a
    save of that row succeeds. The answer is held until focus is back, so this is the order
    every time."""
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    saves = Saves(page, game)
    row = page.locator("#level-3")
    page.locator("#minutes-3").fill("999")  # above the 240 limit: refused
    with saves.expect():
        page.locator("#minutes-3").press("Tab")
    page.locator("#minutes-3").focus()  # back in the row before the answer
    saves.release()

    expect(page.locator(".toast")).to_contain_text("Минуты: от 1 до 240.")
    assert "blinds-row-unsaved" in row.get_attribute("class").split()
    note = row.locator(".blinds-unsaved-note")
    assert note.text_content() == "Не сохранено: Минуты: от 1 до 240."
    assert row.evaluate("el => getComputedStyle(el).outlineColor") == "rgb(179, 38, 30)"
    assert page.locator("#minutes-3").input_value() == "999"  # kept as typed
    expect(page.locator("#minutes-3")).to_be_focused()

    # The toast fades out (its own animation's end removes it): the mark stays.
    page.evaluate(
        "document.querySelector('.toast').dispatchEvent("
        "new AnimationEvent('animationend', {animationName: 'toast-life', bubbles: true}))"
    )
    assert page.locator(".toast").count() == 0
    assert note.is_visible()

    # A save of that row that succeeds clears it, focus back in the row as well.
    page.locator("#minutes-3").fill("30")
    with saves.expect():
        page.locator("#minutes-3").press("Tab")
    page.locator("#minutes-3").focus()
    saves.release(1)
    expect(page.locator(".toast")).to_contain_text("уровень 3 · 75 / 150, 30 мин")
    assert "blinds-row-unsaved" not in row.get_attribute("class").split()
    assert note.count() == 0
    assert levels(game)[3].minutes == 30
    assert_clean(page)


def test_a_refused_row_answered_after_leaving_comes_back_saved(phone):  # noqa: F811
    """Focus is elsewhere when the refusal arrives: the row shows what is saved, the toast why."""
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    saves = Saves(page, game)
    page.locator("#minutes-3").fill("999")
    with saves.expect():
        page.locator("#minutes-3").press("Tab")
    expect(page.locator("#small-4")).to_be_focused()
    saves.release()

    expect(page.locator(".toast")).to_contain_text("Минуты: от 1 до 240.")
    assert page.locator("#minutes-3").input_value() == "20"
    assert "blinds-row-unsaved" not in page.locator("#level-3").get_attribute("class").split()
    assert page.locator(".blinds-unsaved-note").count() == 0
    expect(page.locator("#small-4")).to_be_focused()
    assert levels(game)[3].minutes == 20


def test_a_newer_edit_survives_an_older_answer(phone):  # noqa: F811
    """Edit, leave (save 1 out), come back, edit, leave (save 2 waits for save 1): the answer to
    save 1 does not put the older value back, save 2 goes out with its own key, and the newest
    value is what the server keeps."""
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    saves = Saves(page, game)
    page.locator("#minutes-3").fill("31")
    with saves.expect():
        page.locator("#minutes-3").press("Tab")
    page.locator("#minutes-3").fill("32")
    page.locator("#minutes-3").press("Tab")  # save 2: queued behind save 1
    assert len(saves.sent) == 1

    with saves.expect():  # answering save 1 lets save 2 go
        saves.release(0)
    assert page.locator("#minutes-3").input_value() == "32"
    assert levels(game)[3].minutes == 31

    saves.release(1)
    expect(page.locator(".toast")).to_contain_text("уровень 3 · 75 / 150, 32 мин")
    assert page.locator("#minutes-3").input_value() == "32"
    assert levels(game)[3].minutes == 32
    first, second = saves.sent
    assert (first["minutes"], second["minutes"]) == ("31", "32")
    assert first["key"] != second["key"]
    assert_clean(page)


def test_a_stalled_save_times_out_and_can_be_retried(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    assert page.evaluate("htmx.config.timeout") == 10000  # the htmx-config meta
    page.evaluate("htmx.config.timeout = 300")  # shortened for the test
    saves = Saves(page, game)  # held and never answered
    form = page.locator("#level-3 form")
    page.locator("#minutes-3").fill("33")
    with saves.expect():
        page.locator("#minutes-3").press("Tab")

    expect(page.locator("#conn-error")).to_be_visible()
    expect(page.locator("#level-3 .blinds-unsaved-note")).to_have_text("Не сохранено: нет связи")
    expect(form).not_to_have_class(re.compile("htmx-request"))  # the row is released
    assert page.locator("#minutes-3").input_value() == "33"

    saves.mode = "pass"
    page.evaluate(ARM_SAVE_DONE)
    page.get_by_role("button", name="Повторить").click()
    page.evaluate("window.saveDone")
    expect(page.locator("#conn-error")).to_be_hidden()
    assert page.locator(".blinds-unsaved-note").count() == 0
    assert saves.sent[1] == saves.sent[0]  # the same payload with its own key
    assert levels(game)[3].minutes == 33

    page.evaluate(POLL, ["#blinds", "#minutes-3"])  # polling goes on
    assert page.locator("#minutes-3").get_attribute("data-same-node") is None


def test_a_failed_save_stays_marked_until_that_row_saves(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    saves = Saves(page, game, mode="abort")
    page.locator("#minutes-3").fill("35")
    with saves.expect():
        page.locator("#minutes-3").press("Tab")
    note = page.locator("#level-3 .blinds-unsaved-note")
    expect(note).to_have_text("Не сохранено: нет связи")

    # Another row saves: the shared banner goes, row 3 stays marked.
    saves.mode = "pass"
    page.evaluate(ARM_SAVE_DONE)
    page.locator("#minutes-4").fill("22")
    page.locator("#minutes-4").press("Tab")
    page.evaluate("window.saveDone")
    expect(page.locator(".toast")).to_contain_text("уровень 4 · 100 / 200, 22 мин")
    expect(page.locator("#conn-error")).to_be_hidden()
    assert note.text_content() == "Не сохранено: нет связи"
    assert page.locator("#minutes-3").input_value() == "35"

    # Row 3 saves: its mark goes.
    page.evaluate(ARM_SAVE_DONE)
    page.locator("#minutes-3").fill("36")
    page.locator("#minutes-3").press("Tab")
    page.evaluate("window.saveDone")
    expect(page.locator(".toast")).to_contain_text("уровень 3 · 75 / 150, 36 мин")
    assert note.count() == 0
    assert levels(game)[3].minutes == 36


def test_a_big_blind_saved_by_hand_survives_the_new_row(phone):  # noqa: F811
    game = timed_game(rows=LONG)
    page = editor(phone, game)
    saves = Saves(page, game, mode="pass")
    page.locator("#small-6").fill("100")
    page.locator("#big-6").fill("250")
    page.evaluate("document.getElementById('big-6').dataset.sameNode = ''")
    page.evaluate(ARM_SAVE_DONE)
    page.locator("#minutes-6").press("Tab")
    page.evaluate("window.saveDone")
    expect(page.locator(".toast")).to_contain_text("уровень 5 · 100 / 250")
    assert saves.sent[0]["big"] == "250"
    assert page.locator("#big-6").get_attribute("data-same-node") is None  # re-rendered

    page.locator("#small-6").fill("120")
    assert page.locator("#big-6").input_value() == "250"  # still by hand
    page.locator("#big-6").fill("")
    page.locator("#small-6").fill("130")
    assert page.locator("#big-6").input_value() == "260"  # cleared: it follows again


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
