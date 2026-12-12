"""Collecting the entries ("Сбор") on a phone, in Chromium: quick taps on "Принять" are all
recorded, one at a time and in order; a second tap on the same spot changes nothing; a mark is
cleared only through the sheet; a stale screen, a poll, a lost answer or a lost connection never
loses a tap nor shows a state the server does not have.

Taps go to coordinates measured beforehand (``page.touchscreen``), as a thumb does: Playwright's
own clicks would wait for the button to be ready and hide the very problem."""

import re
from urllib.parse import parse_qs

import pytest
from django.urls import reverse

from club.models import Game, SeasonKind
from club.tests.factories import make_player
from live import actions
from live.models import ActionKind, LiveAction
from live.tests.conftest import key, lineup_game, seat
from live.tests.test_browser import PHONE, assert_clean, assert_touch_targets, phone  # noqa: F401

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.parametrize("kind", [SeasonKind.CASH, SeasonKind.TOUR]),
]

NAMES = ("Альфа", "Браво", "Чарли")
ENTRY = 50  # the default entry price and the default cash step

# From now on: window.transitions counts the view transitions the page starts.
COUNT_TRANSITIONS = """() => {
  window.transitions = 0;
  const start = document.startViewTransition;
  if (!start) return;
  document.startViewTransition = function (...args) {
    window.transitions += 1;
    return start.apply(document, args);
  };
}"""

# The label of the control a tap at this point reaches, or null when it reaches none.
CONTROL_AT = """([x, y]) => {
  const control = document.elementFromPoint(x, y)?.closest('button, a, input');
  return control ? control.getAttribute('aria-label') || control.textContent.trim() : null;
}"""

# Top, left, width and height of every row, the totals and the bottom bar.
GEOMETRY = """() => [...document.querySelectorAll('.live-row, #collect-totals, #collect-bar')]
  .map(el => {
    const box = el.getBoundingClientRect();
    return [el.id, box.top, box.left, box.width, box.height].map(
      value => typeof value === 'number' ? Math.round(value * 10) / 10 : value);
  })"""

# Tags the board element: the tag is gone once anything swapped the whole board.
TAG_BOARD = "() => { document.getElementById('board').dataset.sameNode = ''; }"

# window.pollAnswered: once the next poll's answer is handled, whether the tagged board is still
# there. Read inside htmx's own event, before a queued next poll can go out.
ARM_POLL_ANSWERED = """() => {
  window.pollAnswered = null;
  document.addEventListener('htmx:afterRequest', function handled(event) {
    if (!event.detail.requestConfig.elt.hasAttribute('data-poll')) return;
    document.removeEventListener('htmx:afterRequest', handled);
    window.pollAnswered = {kept: 'sameNode' in document.getElementById('board').dataset};
  });
}"""


def collecting(kind, *names):
    """A game at step 2 with everybody seated and nobody's entry accepted."""
    game = lineup_game(kind)
    results = seat(game, *(names or NAMES))
    actions.advance_stage(game.pk, key(), None, "lineup")
    return game, results


def open_board(phone, game):  # noqa: F811
    """The collection screen. A native confirm() fails the test (see assert_quiet)."""
    page = phone(reverse("live:board", args=[game.pk]))
    expect(page.locator("#collect-totals")).to_be_visible()
    page.evaluate(COUNT_TRANSITIONS)
    page.dialogs = []

    def refuse(dialog):
        page.dialogs.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", refuse)
    return page


def assert_quiet(page):
    """No native dialog, no CSP violation."""
    assert page.dialogs == []
    assert_clean(page)


def row(page, result):
    return page.locator(f"#entry-{result.pk}")


def accept(page, result):
    return row(page, result).get_by_role("button", name=f"Вход: {result.player.label}")


def expect_paid(page, *results):
    for result in results:
        expect(row(page, result).locator(".entry-mark")).to_be_visible()
        expect(accept(page, result)).to_have_count(0)


def expect_unpaid(page, *results):
    for result in results:
        expect(accept(page, result)).to_be_visible()
        expect(row(page, result).locator(".entry-mark")).to_have_count(0)


def expect_totals(page, paid, players=3):
    totals = page.locator("#collect-totals")
    expect(totals).to_contain_text(f"К сбору{players * ENTRY}")
    expect(totals).to_contain_text(f"Собрано{paid * ENTRY}")
    expect(totals).to_contain_text(f"Не сдали{players - paid or '·'}")


def spots(page, results):
    """The middle of every "Принять", measured before the first tap."""
    boxes = [accept(page, result).bounding_box() for result in results]
    return [(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2) for box in boxes]


def open_unpay_sheet(page, result):
    row(page, result).locator(".live-name-button").click()
    sheet = page.locator(".sheet-panel")
    expect(sheet).to_be_visible()
    return sheet


def wait_until(page, condition):
    """Wait for something on the test's side (a route that ran). Turns are counted, not timed."""
    for _ in range(100):
        if condition():
            return
        page.wait_for_timeout(50)
    pytest.fail("the expected request never came")


def log(game, *kinds):
    """The result pks of the paid marks in the log, in the order they were recorded."""
    kinds = kinds or (ActionKind.PAID_ON, ActionKind.PAID_OFF)
    rows = LiveAction.objects.filter(game=game, kind__in=kinds).order_by("pk")
    return list(rows.values_list("result_id", flat=True))


def paid(*results):
    for result in results:
        result.refresh_from_db()
    return [result.entry_paid for result in results]


class Taps:
    """Every paid tap (POST paid-on / paid-off) of a page goes through here. ``mode``: "pass",
    "abort" (a network error, nothing reaches the server), "hold" (until the test decides) or an
    HTTP status (the server's answer, empty, nothing recorded);
    ``first`` overrides it for a result's first request only."""

    def __init__(self, page, mode="pass", first=None):
        self.page = page
        self.mode = mode
        self.first = {result.pk: how for result, how in (first or {}).items()}
        self.sent = []  # (result pk, key) of every request, in order
        self.held = []
        page.route(re.compile(r"/paid-(on|off)/$"), self._route)

    def _route(self, route):
        values = {name: value[0] for name, value in parse_qs(route.request.post_data).items()}
        pk = int(values["result"])
        self.sent.append((pk, values["key"]))
        mode = self.first.pop(pk, self.mode)
        if mode == "hold":
            self.held.append(route)
        elif mode == "abort":
            route.abort("internetdisconnected")
        elif isinstance(mode, int):
            route.fulfill(status=mode, body="")
        else:
            route.continue_()

    @property
    def results(self):
        return [pk for pk, _ in self.sent]

    def wait_held(self):
        """The request being held now."""
        wait_until(self.page, lambda: self.held)
        return self.held.pop(0)


class Polls:
    """The board polls of a page that went out to the server; ``hold_next`` keeps the next one's
    answer, rendered already, until the test delivers it."""

    def __init__(self, page, game):
        self.page = page
        self.sent = 0
        self.hold_next = False
        self.held = []
        path = reverse("live:board", args=[game.pk])
        page.route(re.compile(re.escape(path) + r"(\?.*)?$"), self._route)

    def _route(self, route):
        self.sent += 1
        if self.hold_next:
            self.hold_next = False
            self.held.append((route, route.fetch()))
        else:
            route.continue_()

    def wait_attempts(self, count=2):
        """Wait until ``count`` more polls came due, also those live.js holds back."""
        self.page.wait_for_function(
            "polls => window.polls >= polls", arg=self.page.evaluate("window.polls") + count
        )

    def wait_swap(self):
        """Wait until a later poll has brought a new board in."""
        self.page.wait_for_function(
            "swaps => window.pollSwaps > swaps", arg=self.page.evaluate("window.pollSwaps")
        )


# Quick taps.


def test_taps_right_after_an_answer_are_all_recorded(phone, kind):  # noqa: F811
    """The next thumb comes down the moment the answer before is on the screen: the board used to
    be covered by its own transition for 180 ms then, and the tap went nowhere."""
    game, results = collecting(kind)
    page = open_board(phone, game)
    for result, spot in zip(results, spots(page, results), strict=True):
        page.touchscreen.tap(*spot)
        page.wait_for_function(
            "id => document.querySelector(`#${id} .entry-mark`)", arg=f"entry-{result.pk}"
        )

    expect_paid(page, *results)
    expect_totals(page, paid=3)
    assert paid(*results) == [True, True, True]
    assert log(game) == [result.pk for result in results]
    assert page.evaluate("window.transitions") == 0
    expect(page.locator("#conn-error")).to_be_hidden()
    assert_quiet(page)


def test_taps_during_a_request_wait_their_turn(phone, kind):  # noqa: F811
    """Three taps before the first answer: sent one at a time, in the order of the taps."""
    game, (alpha, bravo, charlie) = collecting(kind)
    page = open_board(phone, game)
    taps = Taps(page, mode="hold")
    for spot in spots(page, (alpha, bravo, charlie)):
        page.touchscreen.tap(*spot)
    for result in (alpha, bravo, charlie):
        expect(accept(page, result)).to_be_disabled()  # taken, and cannot be taken twice

    order = [alpha, bravo, charlie]
    for done, result in enumerate(order):
        request = taps.wait_held()
        # The others have not gone out; after a swap those still waiting look taken again.
        assert taps.results == [each.pk for each in order[: done + 1]]
        for waiting in order[done:]:
            expect(accept(page, waiting)).to_be_disabled()
        assert paid(*order) == [each in order[:done] for each in order]
        request.continue_()
        expect_paid(page, result)

    expect_totals(page, paid=3)
    assert paid(*order) == [True, True, True]
    assert log(game) == [result.pk for result in order]
    assert len(taps.sent) == 3
    assert page.evaluate("window.transitions") == 0
    assert_quiet(page)


@pytest.mark.parametrize("second", ["later", "at once"])
def test_a_second_tap_on_the_same_spot_changes_nothing(phone, kind, second):  # noqa: F811
    """0.6 s later (the mark is there), or while the first request is still out."""
    game, (alpha, bravo, charlie) = collecting(kind)
    page = open_board(phone, game)
    taps = Taps(page, mode="hold" if second == "at once" else "pass")
    spot = spots(page, [bravo])[0]

    page.touchscreen.tap(*spot)
    if second == "at once":
        request = taps.wait_held()
        page.touchscreen.tap(*spot)
        request.continue_()
        expect_paid(page, bravo)
    else:
        page.wait_for_timeout(600)
        page.touchscreen.tap(*spot)
        expect_paid(page, bravo)
    assert page.evaluate(CONTROL_AT, list(spot)) is None  # the mark is not a control
    page.touchscreen.tap(*spot)
    page.evaluate("0")  # a request of that tap would have reached the route by now

    assert taps.results == [bravo.pk]
    expect(page.locator(".sheet-panel")).to_have_count(0)
    expect_paid(page, bravo)
    expect_unpaid(page, alpha, charlie)
    expect_totals(page, paid=1)
    assert paid(alpha, bravo, charlie) == [False, True, False]
    assert log(game, ActionKind.PAID_ON) == [bravo.pk]
    assert log(game, ActionKind.PAID_OFF) == []
    assert_quiet(page)


# Clearing a mark.


def test_clearing_a_mark_asks_first_and_can_be_undone(phone, kind):  # noqa: F811
    game, (alpha, bravo, charlie) = collecting(kind)
    actions.set_paid(game.pk, key(), None, bravo.pk, True)
    page = open_board(phone, game)
    taps = Taps(page)

    sheet = open_unpay_sheet(page, bravo)
    expect(sheet).to_contain_text("Браво")
    expect(sheet).to_contain_text(f"Вход {ENTRY} отмечен как сданный")
    cancel = sheet.get_by_role("button", name="Отмена")
    expect(cancel).to_be_focused()
    cancel.click()
    expect(page.locator(".sheet-panel")).to_have_count(0)
    expect_paid(page, bravo)
    assert taps.sent == []
    assert paid(bravo) == [True]

    open_unpay_sheet(page, bravo).get_by_role("button", name="Снять отметку").click()
    expect(page.locator(".toast")).to_contain_text("Вход не сдан: Браво")
    expect(page.locator(".sheet-panel")).to_have_count(0)
    expect_unpaid(page, alpha, bravo, charlie)
    expect_totals(page, paid=0)
    assert paid(bravo) == [False]
    assert log(game, ActionKind.PAID_OFF) == [bravo.pk]

    page.locator(".toast").get_by_role("button", name="отменить").click()
    expect(page.locator(".toast")).to_contain_text("Отменено: Вход не сдан: Браво")
    expect_paid(page, bravo)
    expect_totals(page, paid=1)
    assert paid(bravo) == [True]
    assert LiveAction.objects.get(game=game, kind=ActionKind.PAID_OFF).undone_at is not None
    assert page.evaluate("window.transitions") == 0  # the undo does not cover the rows either
    assert_quiet(page)


@pytest.mark.parametrize("width", [360, 390])
def test_nothing_moves_when_a_mark_changes(phone, kind, width):  # noqa: F811
    game = lineup_game(kind)
    long_name = make_player("Константин Константинопольский", nickname="Костя-Трактор")
    actions.seat(game.pk, key(), None, long_name.pk, paid=False)
    seat(game, *NAMES)
    actions.advance_stage(game.pk, key(), None, "lineup")
    results = list(game.results.select_related("player").order_by("pk"))
    page = open_board(phone, game)
    page.set_viewport_size({"width": width, "height": PHONE["viewport"]["height"]})
    unpaid = page.evaluate(GEOMETRY)
    assert len(unpaid) == len(results) + 2

    for result, spot in zip(results, spots(page, results), strict=True):
        page.touchscreen.tap(*spot)
        expect_paid(page, result)
        assert page.evaluate(GEOMETRY) == unpaid
    for result in results:
        open_unpay_sheet(page, result).get_by_role("button", name="Снять отметку").click()
        expect_unpaid(page, result)
        assert page.evaluate(GEOMETRY) == unpaid
    assert_quiet(page)


# Screens behind the game.


def test_the_bar_of_a_partial_answer_starts_the_game(phone, kind):  # noqa: F811
    """The rows, the totals and the bar come without the board: the bar that came with the last
    tap knows everybody has paid and starts play without asking, with a key of its own."""
    game, results = collecting(kind, "Альфа", "Браво")
    page = open_board(phone, game)
    for spot in spots(page, results):
        page.touchscreen.tap(*spot)
    expect_paid(page, *results)
    expect_totals(page, paid=2, players=2)

    page.locator("#collect-bar").get_by_role("button", name="Начать игру").click()

    expect(page.locator(".live-bar")).to_contain_text("Идёт игра")
    expect(page.locator(".sheet-panel")).to_have_count(0)
    game.refresh_from_db()
    playing = Game.Stage.CASH if kind == SeasonKind.CASH else Game.Stage.REBUYS
    assert game.live_stage == playing
    assert paid(*results) == [True, True]
    assert_quiet(page)


def test_a_tap_on_a_screen_behind_settles_to_the_true_state(phone, kind):  # noqa: F811
    game, (alpha, bravo, charlie) = collecting(kind)
    page = open_board(phone, game)

    # Another phone accepted Альфа: this one still offers it. The tap shows what is recorded.
    actions.set_paid(game.pk, key(), None, alpha.pk, True)
    expect_unpaid(page, alpha)
    page.touchscreen.tap(*spots(page, [alpha])[0])
    expect(page.locator(".toast-warn")).to_contain_text("У Альфа вход уже принят.")
    expect_paid(page, alpha)
    expect_totals(page, paid=1)
    assert log(game) == [alpha.pk]
    expect(page.locator("#conn-error")).to_be_hidden()  # a refusal is an answer

    # Another phone cleared it while the confirmation is open here: not a second clearing.
    sheet = open_unpay_sheet(page, alpha)
    actions.set_paid(game.pk, key(), None, alpha.pk, False)
    sheet.get_by_role("button", name="Снять отметку").click()
    expect(page.locator(".toast-warn")).to_contain_text("У Альфа вход уже не отмечен.")
    expect(page.locator(".sheet-panel")).to_have_count(0)
    expect_unpaid(page, alpha)
    expect_totals(page, paid=0)
    assert log(game, ActionKind.PAID_OFF) == [alpha.pk]

    # Another phone started play: the tap counts, and the answer is the whole board of the game.
    actions.advance_stage(game.pk, key(), None, "collect")
    page.touchscreen.tap(*spots(page, [bravo])[0])
    expect(page.locator(".live-bar")).to_contain_text("Идёт игра")
    expect(page.locator("#collect-bar")).to_have_count(0)
    assert paid(alpha, bravo, charlie) == [False, True, False]
    assert_quiet(page)


def test_the_sheet_of_a_mark_already_cleared_offers_nothing(phone, kind):  # noqa: F811
    game, (alpha, *_) = collecting(kind)
    actions.set_paid(game.pk, key(), None, alpha.pk, True)
    page = open_board(phone, game)
    actions.set_paid(game.pk, key(), None, alpha.pk, False)

    sheet = open_unpay_sheet(page, alpha)
    expect(sheet).to_contain_text("Отметки уже нет.")
    expect(sheet.get_by_role("button", name="Снять отметку")).to_have_count(0)
    sheet.get_by_role("button", name="Закрыть").click()
    expect(page.locator(".sheet-panel")).to_have_count(0)
    assert_quiet(page)


# Polling.


def test_polls_wait_for_a_tap_and_go_on_after_it(phone, settings, kind):  # noqa: F811
    settings.LIVE_POLL_SECONDS = 1
    game, (alpha, bravo, _) = collecting(kind)
    page = open_board(phone, game)
    polls = Polls(page, game)
    taps = Taps(page, mode="hold")

    page.touchscreen.tap(*spots(page, [alpha])[0])
    request = taps.wait_held()
    before = polls.sent
    polls.wait_attempts()
    assert polls.sent == before  # they came due and stayed here

    request.continue_()
    expect_paid(page, alpha)
    polls.wait_swap()
    # The polls bring other phones' marks again.
    actions.set_paid(game.pk, key(), None, bravo.pk, True)
    expect(row(page, bravo).locator(".entry-mark")).to_be_visible(timeout=10000)
    expect_paid(page, alpha)
    assert_quiet(page)


def test_polls_go_on_after_a_failed_tap(phone, settings, kind):  # noqa: F811
    """The tap got no answer and waits for "Повторить": the board keeps refreshing under the
    banner, without losing the tap or the banner."""
    settings.LIVE_POLL_SECONDS = 1
    game, (alpha, bravo, charlie) = collecting(kind)
    page = open_board(phone, game)
    polls = Polls(page, game)
    taps = Taps(page, first={alpha: "abort"})

    page.touchscreen.tap(*spots(page, [alpha])[0])
    expect(page.locator("#conn-error")).to_be_visible()
    before = polls.sent
    actions.set_paid(game.pk, key(), None, bravo.pk, True)  # another phone
    polls.wait_swap()
    expect_paid(page, bravo)
    assert polls.sent > before
    expect(page.locator("#conn-error")).to_be_visible()
    expect(accept(page, alpha)).to_be_disabled()  # still waiting, also on the new board
    assert taps.results == [alpha.pk]
    assert paid(alpha, bravo, charlie) == [False, True, False]

    page.get_by_role("button", name="Повторить").click()
    expect_paid(page, alpha, bravo)
    expect(page.locator("#conn-error")).to_be_hidden()
    assert paid(alpha, bravo, charlie) == [True, True, False]
    assert log(game) == [bravo.pk, alpha.pk]
    polls.wait_swap()
    expect_paid(page, alpha, bravo)
    assert_quiet(page)


@pytest.mark.parametrize("arrives", ["during the tap", "after the tap"])
def test_an_old_poll_answer_never_reverts_a_row(phone, settings, kind, arrives):  # noqa: F811
    """A poll rendered before the tap and delivered late says "not paid": dropped."""
    settings.LIVE_POLL_SECONDS = 1
    game, (alpha, *_) = collecting(kind)
    page = open_board(phone, game)
    polls = Polls(page, game)
    taps = Taps(page, mode="hold")

    polls.hold_next = True
    wait_until(page, lambda: polls.held)
    route, answer = polls.held.pop()
    assert f'id="entry-{alpha.pk}"' in answer.text()
    assert "entry-mark" not in answer.text()  # rendered before anybody paid
    page.evaluate(TAG_BOARD)
    page.evaluate(ARM_POLL_ANSWERED)

    page.touchscreen.tap(*spots(page, [alpha])[0])
    request = taps.wait_held()
    if arrives == "after the tap":
        request.continue_()
        expect_paid(page, alpha)
    route.fulfill(response=answer)
    page.wait_for_function("() => window.pollAnswered")
    assert page.evaluate("window.pollAnswered") == {"kept": True}

    if arrives == "during the tap":
        request.continue_()
    expect_paid(page, alpha)
    expect_totals(page, paid=1)
    polls.wait_swap()  # the next polls are fresh, and are shown
    expect_paid(page, alpha)
    assert log(game) == [alpha.pk]
    assert_quiet(page)


# No connection, lost answers, server errors.


def test_taps_without_a_connection_are_all_sent_by_retry(phone, kind):  # noqa: F811
    game, results = collecting(kind)
    page = open_board(phone, game)
    places = spots(page, results)

    page.context.set_offline(True)
    for result, spot in zip(results, places, strict=True):
        page.touchscreen.tap(*spot)
        expect(accept(page, result)).to_be_disabled()
    expect(page.locator("#conn-error")).to_be_visible()
    expect(page.locator("#conn-error")).to_contain_text("Нет связи")
    assert paid(*results) == [False, False, False]
    assert log(game) == []

    page.context.set_offline(False)
    page.get_by_role("button", name="Повторить").click()
    expect_paid(page, *results)
    expect_totals(page, paid=3)
    expect(page.locator("#conn-error")).to_be_hidden()
    assert paid(*results) == [True, True, True]
    assert log(game) == [result.pk for result in results]
    assert_quiet(page)


def test_a_lost_answer_is_not_recorded_twice(phone, kind):  # noqa: F811
    """The server recorded the first tap, its answer never came; two more taps were waiting. All
    three stay for "Повторить", which sends the first again with its own key."""
    game, results = collecting(kind)
    alpha, bravo, charlie = results
    page = open_board(phone, game)
    taps = Taps(page, first={alpha: "hold"})
    for spot in spots(page, results):
        page.touchscreen.tap(*spot)
    request = taps.wait_held()
    request.fetch()  # reaches the server
    request.abort("connectionreset")  # the phone never hears of it

    expect(page.locator("#conn-error")).to_be_visible()
    assert taps.results == [alpha.pk]  # those after it were not sent into the void
    assert paid(*results) == [True, False, False]

    page.get_by_role("button", name="Повторить").click()
    expect_paid(page, *results)
    expect_totals(page, paid=3)
    expect(page.locator("#conn-error")).to_be_hidden()
    assert taps.results == [alpha.pk, alpha.pk, bravo.pk, charlie.pk]
    assert taps.sent[0] == taps.sent[1]  # the same key: "already recorded", not a refusal
    assert paid(*results) == [True, True, True]
    assert log(game) == [result.pk for result in results]
    assert_quiet(page)


def test_a_server_error_on_one_tap_does_not_stop_the_others(phone, kind):  # noqa: F811
    game, results = collecting(kind)
    alpha, bravo, charlie = results
    page = open_board(phone, game)
    taps = Taps(page, first={alpha: "hold"})
    for spot in spots(page, results):
        page.touchscreen.tap(*spot)
    taps.wait_held().fulfill(status=500, body="")

    expect_paid(page, bravo, charlie)
    expect_totals(page, paid=2)
    expect(page.locator("#conn-error")).to_be_visible()
    expect(accept(page, alpha)).to_be_disabled()
    assert paid(*results) == [False, True, True]

    # Another request that succeeds does not hide that one tap is not recorded.
    open_unpay_sheet(page, bravo).get_by_role("button", name="Отмена").click()
    expect(page.locator(".sheet-panel")).to_have_count(0)
    expect(page.locator("#conn-error")).to_be_visible()

    page.get_by_role("button", name="Повторить").click()
    expect_paid(page, *results)
    expect_totals(page, paid=3)
    expect(page.locator("#conn-error")).to_be_hidden()
    assert taps.results == [alpha.pk, bravo.pk, charlie.pk, alpha.pk]
    assert taps.sent[0] == taps.sent[3]
    assert log(game) == [bravo.pk, charlie.pk, alpha.pk]
    assert_quiet(page)


HINT = "Отметка этого игрока ещё не отправлена. Сначала нажмите «Повторить»."


def test_clearing_waits_for_a_kept_tap(phone, settings, kind):  # noqa: F811
    """Another phone took the money while this one's tap waits for "Повторить". A clear sent now
    would be overridden by that older tap: it is stopped with a hint, and works after the retry."""
    settings.LIVE_POLL_SECONDS = 1
    game, (alpha, bravo, charlie) = collecting(kind)
    page = open_board(phone, game)
    taps = Taps(page, first={alpha: "abort"})
    page.touchscreen.tap(*spots(page, [alpha])[0])
    expect(page.locator("#conn-error")).to_be_visible()
    actions.set_paid(game.pk, key(), None, alpha.pk, True)  # another phone
    expect_paid(page, alpha)  # a poll brought it

    open_unpay_sheet(page, alpha).get_by_role("button", name="Снять отметку").click()
    expect(page.locator(".toast-warn")).to_contain_text(HINT)
    expect(page.locator(".sheet-panel")).to_have_count(0)
    expect(page.locator("#conn-error")).to_be_visible()
    assert taps.results == [alpha.pk]  # the clear was not sent
    assert paid(alpha) == [True]

    # Only that player waits.
    accept(page, bravo).click()
    expect_paid(page, bravo)

    page.get_by_role("button", name="Повторить").click()
    expect(page.locator(".toast-warn")).to_contain_text("У Альфа вход уже принят.")
    expect(page.locator("#conn-error")).to_be_hidden()
    expect_paid(page, alpha, bravo)
    open_unpay_sheet(page, alpha).get_by_role("button", name="Снять отметку").click()
    expect_unpaid(page, alpha)
    expect_totals(page, paid=1)
    polls = Polls(page, game)
    wait_until(page, lambda: polls.sent)
    expect_unpaid(page, alpha)  # and it stays cleared
    assert paid(alpha, bravo, charlie) == [False, True, False]
    assert log(game, ActionKind.PAID_OFF) == [alpha.pk]
    assert_quiet(page)


def test_undo_waits_for_a_kept_tap(phone, kind):  # noqa: F811
    """The toast's "отменить" names no player in a field: it is stopped all the same."""
    game, (alpha, *_) = collecting(kind)
    page = open_board(phone, game)
    accept(page, alpha).click()
    undo = page.locator(".toast").get_by_role("button", name="отменить")
    expect(undo).to_be_visible()
    taps = Taps(page, mode="abort")
    open_unpay_sheet(page, alpha).get_by_role("button", name="Снять отметку").click()
    expect(page.locator("#conn-error")).to_be_visible()
    page.keyboard.press("Escape")  # the sheet stays open when its request gets no answer
    expect(page.locator(".sheet-panel")).to_have_count(0)

    undo.click()
    expect(page.locator(".toast-warn")).to_contain_text(HINT)
    assert LiveAction.objects.filter(game=game, undone_at__isnull=False).count() == 0
    assert paid(alpha) == [True]

    taps.mode = "pass"
    page.get_by_role("button", name="Повторить").click()
    expect_unpaid(page, alpha)
    expect(page.locator("#conn-error")).to_be_hidden()
    assert log(game) == [alpha.pk, alpha.pk]
    assert paid(alpha) == [False]
    assert_quiet(page)


def test_play_actions_wait_for_a_kept_tap(phone, settings, kind):  # noqa: F811
    """Another phone started play: the row's other actions (a plain button in a tournament, the
    exit sheet in a cash game) wait for the tap too."""
    settings.LIVE_POLL_SECONDS = 1
    game, (alpha, *_) = collecting(kind)
    page = open_board(phone, game)
    Taps(page, first={alpha: "abort"})
    page.touchscreen.tap(*spots(page, [alpha])[0])
    expect(page.locator("#conn-error")).to_be_visible()
    actions.advance_stage(game.pk, key(), None, "collect")
    expect(page.locator(".live-bar")).to_contain_text("Идёт игра")
    logged = game.live_actions.count()
    cash = kind == SeasonKind.CASH

    def act():
        if cash:
            page.locator(f'[hx-get="{reverse("live:exit", args=[game.pk, alpha.pk])}"]').click()
            form = page.locator(".sheet-panel form")
            form.locator("input[name=chips]").fill("0")
            form.locator("input[name=paid]").fill("0")
            form.get_by_role("button", name="Записать выход").click()
        else:
            rebuy = reverse("live:act", args=[game.pk, "rebuy"])
            page.locator(
                f'form[hx-post="{rebuy}"]:has(input[name=result][value="{alpha.pk}"]) button'
            ).click()

    act()
    expect(page.locator(".toast-warn")).to_contain_text(HINT)
    expect(page.locator(".sheet-panel")).to_have_count(0)
    assert game.live_actions.count() == logged

    page.get_by_role("button", name="Повторить").click()
    expect(page.locator(".toast")).to_contain_text("Вход принят: Альфа")  # the answer is here
    expect(page.locator("#conn-error")).to_be_hidden()
    assert paid(alpha) == [True]
    act()
    expect(page.locator(".toast")).to_contain_text(f"{'Выход' if cash else 'Ребай'}: Альфа")
    assert game.live_actions.count() == logged + 2  # the mark, then this action
    assert_quiet(page)


# Refused outright.


def press_rebuy(page, game, result):
    """ "+50" of a row in play: a rebuy, or a top-up in a cash game."""
    name = "topup" if game.season.kind == SeasonKind.CASH else "rebuy"
    url = reverse("live:act", args=[game.pk, name])
    page.locator(
        f'form[hx-post="{url}"]:has(input[name=result][value="{result.pk}"]) button'
    ).click()


def take_out(page, game, result):
    """ "Выбыл" with its confirmation, or the exit sheet of a cash game."""
    if game.season.kind == SeasonKind.CASH:
        page.get_by_role("button", name=f"Выход: {result.player.label}").click()
        sheet = page.locator(".sheet-panel")
        sheet.locator("input[name=chips]").fill("0")
        sheet.locator("input[name=paid]").fill("0")
        sheet.get_by_role("button", name="Записать выход").click()
    else:
        page.get_by_role("button", name=f"Выбыл: {result.player.label}").click()
        out = reverse("live:act", args=[game.pk, "eliminate"])
        page.locator(f'.sheet-panel form[hx-post="{out}"] button').click()


def assert_player_is_free(page, game, result):
    """The row's actions are recorded on the same page, without a reload."""
    press_rebuy(page, game, result)
    expect(page.locator(".toast")).to_contain_text(re.compile(f"(Ребай|Докупка): {result.player}"))
    take_out(page, game, result)
    expect(page.locator(".toast")).to_contain_text(re.compile(f"(Выбыл|Выход): {result.player}"))
    result.refresh_from_db()
    assert result.buyin == 2 * ENTRY
    assert page.evaluate("window.samePage")


@pytest.mark.parametrize("status", [400, 403])
def test_a_refused_retry_frees_the_player(phone, kind, status):  # noqa: F811
    """The tap waits for "Повторить", another phone starts play, the server refuses the resend:
    sending it once more would never help, so the tap is dropped and the board is fetched."""
    game, (alpha, bravo, charlie) = collecting(kind)
    page = open_board(phone, game)
    page.evaluate("window.samePage = true")
    taps = Taps(page, first={bravo: "abort"})
    page.touchscreen.tap(*spots(page, [bravo])[0])
    expect(page.locator("#conn-error")).to_contain_text("Нет связи")
    expect(accept(page, bravo)).to_be_disabled()  # a network failure keeps the tap
    actions.advance_stage(game.pk, key(), None, "collect")  # another phone

    taps.first[bravo.pk] = status
    page.get_by_role("button", name="Повторить").click()

    toast = page.locator(".toast-warn")
    expect(toast).to_contain_text("Отметка Браво не принята: ")
    expect(toast).to_contain_text("Доска обновлена.")
    expect(page.locator(".live-bar")).to_contain_text("Идёт игра")
    expect(page.locator("#conn-error")).to_be_hidden()
    assert taps.sent[0] == taps.sent[1] and len(taps.sent) == 2
    assert paid(alpha, bravo, charlie) == [False, False, False]
    assert log(game) == []
    assert_player_is_free(page, game, bravo)
    assert len(taps.sent) == 2  # never sent again
    assert_quiet(page)


def test_play_started_and_the_money_taken_elsewhere(phone, kind):  # noqa: F811
    """The server's own refusal of the resend, with its reason."""
    game, (alpha, bravo, _) = collecting(kind)
    page = open_board(phone, game)
    page.evaluate("window.samePage = true")
    taps = Taps(page, mode="abort")
    for spot in spots(page, (bravo, alpha)):
        page.touchscreen.tap(*spot)
    expect(page.locator("#conn-error")).to_be_visible()
    actions.set_paid(game.pk, key(), None, bravo.pk, True)
    actions.advance_stage(game.pk, key(), None, "collect")

    # Альфа is not refused: play has started, but the money was handed over.
    taps.mode = "pass"
    page.get_by_role("button", name="Повторить").click()

    expect(page.locator(".toast-warn")).to_contain_text("У Браво вход уже принят.")
    expect(page.locator("#conn-error")).to_be_hidden()
    expect(page.locator(".live-bar")).to_contain_text("Идёт игра")
    assert paid(alpha, bravo) == [True, True]
    assert_player_is_free(page, game, bravo)
    assert_quiet(page)


@pytest.mark.parametrize("status", [500, 503])
def test_a_server_error_still_keeps_the_tap(phone, kind, status):  # noqa: F811
    game, (alpha, *_) = collecting(kind)
    page = open_board(phone, game)
    taps = Taps(page, mode=status)
    page.touchscreen.tap(*spots(page, [alpha])[0])
    expect(page.locator("#conn-error")).to_contain_text(f"Ошибка сервера ({status})")
    page.get_by_role("button", name="Повторить").click()
    wait_until(page, lambda: len(taps.sent) == 2)
    expect(page.locator("#conn-error")).to_be_visible()
    expect(accept(page, alpha)).to_be_disabled()

    taps.mode = "pass"
    page.get_by_role("button", name="Повторить").click()
    expect_paid(page, alpha)
    assert taps.sent == [taps.sent[0]] * 3
    assert log(game) == [alpha.pk]
    assert_quiet(page)


def test_a_refusal_stays_readable_among_other_taps(phone, kind):  # noqa: F811
    """Refused first, then two recorded: their toasts must not cover it."""
    game, results = collecting(kind)
    page = open_board(phone, game)
    taps = Taps(page, first={results[0]: "hold"})
    for spot in spots(page, results):
        page.touchscreen.tap(*spot)
    taps.wait_held().fulfill(status=400, body="")

    expect(page.locator(".toast-warn")).to_contain_text("Отметка Альфа не принята: ")
    expect(page.locator(".toast-warn")).to_contain_text("Доска обновлена.")
    expect_paid(page, *results[1:])
    expect_unpaid(page, results[0])
    expect(accept(page, results[0])).to_be_enabled()
    expect(page.locator("#conn-error")).to_be_hidden()
    accept(page, results[0]).click()  # and it can be tapped again
    expect_paid(page, *results)
    assert log(game) == [results[1].pk, results[2].pk, results[0].pk]
    assert_quiet(page)


def test_a_refused_clear_closes_its_sheet(phone, kind):  # noqa: F811
    game, (alpha, *_) = collecting(kind)
    actions.set_paid(game.pk, key(), None, alpha.pk, True)
    page = open_board(phone, game)
    Taps(page, mode=400)
    open_unpay_sheet(page, alpha).get_by_role("button", name="Снять отметку").click()
    expect(page.locator(".toast-warn")).to_contain_text("Доска обновлена.")
    expect(page.locator(".sheet-panel")).to_have_count(0)
    expect_paid(page, alpha)
    assert paid(alpha) == [True]
    assert_quiet(page)


def test_a_player_taken_off_elsewhere_leaves_the_board(phone, kind):  # noqa: F811
    game, (alpha, bravo, charlie) = collecting(kind)
    page = open_board(phone, game)
    actions.advance_stage(game.pk, key(), None, "collect", "lineup")
    actions.unseat(game.pk, key(), None, alpha.pk)
    actions.advance_stage(game.pk, key(), None, "lineup")
    page.touchscreen.tap(*spots(page, [alpha])[0])
    expect(page.locator(".toast-warn")).to_contain_text("Этого игрока нет в игре.")
    expect(row(page, alpha)).to_have_count(0)
    expect_unpaid(page, bravo, charlie)
    expect_totals(page, paid=0, players=2)
    assert_quiet(page)


# Layout.


@pytest.mark.parametrize("width", [360, 390])
def test_targets_and_width(phone, kind, width):  # noqa: F811
    game, (alpha, bravo, charlie) = collecting(kind)
    actions.set_paid(game.pk, key(), None, alpha.pk, True)
    page = open_board(phone, game)
    page.set_viewport_size({"width": width, "height": PHONE["viewport"]["height"]})

    def assert_fits():
        assert_touch_targets(page)
        assert page.evaluate("document.documentElement.scrollWidth") <= width

    expect_paid(page, alpha)
    expect_unpaid(page, bravo, charlie)
    assert_fits()
    accept(page, bravo).click()  # rows that came with a partial answer, under a toast
    expect_paid(page, alpha, bravo)
    expect(page.locator(".toast")).to_be_visible()
    assert_fits()
    open_unpay_sheet(page, alpha)
    assert_fits()
    assert_quiet(page)
