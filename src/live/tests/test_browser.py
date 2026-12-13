"""The live screens in a real browser on a phone-sized screen: taps, undo, the exit sheet, polling,
a lost connection, touch target sizes and the CSP."""

import pytest
from django.urls import reverse
from django.utils import timezone

from club.models import Game, Result, SeasonKind
from club.tests.factories import make_player
from conftest import COLLECT_CSP_VIOLATIONS, COUNT_POLLS
from live import actions
from live.tests.conftest import key, lineup_game, live_game, seat

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

pytestmark = pytest.mark.django_db(transaction=True)

PHONE = {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True}
MIN_TARGET = 44

CONTROLS = "button, a, input, select"
# A radio hidden the sr-only way (1x1): its label cell is the tap target, checked on its own.
SR_RADIO = ".segmented input.sr-only"

# Size of every visible element matching a selector (CONTROLS by default) and none of the
# exceptions (a selector list, or ""), with its label.
TARGET_SIZES = """([selector, exceptions]) => [...document.querySelectorAll(selector)]
  .filter(el => el.offsetParent !== null && !(exceptions && el.matches(exceptions)))
  .map(el => {
    const box = el.getBoundingClientRect();
    return {label: el.getAttribute('aria-label') || el.textContent.trim() || el.name,
            width: box.width, height: box.height};
  })"""


@pytest.fixture
def phone(browser, live_server, admin_user, client):
    """Open a live page as a signed-in superuser on a phone-sized screen."""
    client.force_login(admin_user)
    session = client.cookies["sessionid"].value
    contexts = []

    def open_page(path):
        context = browser.new_context(**PHONE)
        contexts.append(context)
        context.add_cookies([{"name": "sessionid", "value": session, "url": live_server.url}])
        context.add_init_script(COLLECT_CSP_VIOLATIONS)
        context.add_init_script(COUNT_POLLS)
        page = context.new_page()
        page.goto(live_server.url + path)
        page.evaluate("document.fonts.ready")
        return page

    yield open_page
    for context in contexts:
        context.close()


def buyin(result) -> int:
    result.refresh_from_db()
    return result.buyin


def assert_clean(page):
    assert page.evaluate("window.cspViolations") == []
    # htmx must not inject its indicator styles (they would need 'unsafe-inline').
    assert page.evaluate("document.querySelectorAll('style').length") == 0


def assert_touch_targets(page, selector=CONTROLS, exceptions=()):
    """Every control at least MIN_TARGET square, but those matching one of ``exceptions``
    (selectors; the caller says why each one is left out)."""
    small = [
        target
        for target in page.evaluate(TARGET_SIZES, [selector, ", ".join(exceptions)])
        if target["width"] < MIN_TARGET or target["height"] < MIN_TARGET
    ]
    assert small == []


def test_rebuy_toast_and_undo(phone):
    game = live_game(SeasonKind.TOUR)
    alpha, *_ = seat(game, "Альфа", "Браво", "Чарли")
    page = phone(reverse("live:board", args=[game.pk]))

    page.get_by_label("Ребай: Альфа").click()

    expect(page.locator(".toast")).to_contain_text("Ребай: Альфа +50")
    assert buyin(alpha) == 100
    expect(page.locator(".stat-strip")).to_contain_text("200")

    page.locator(".toast").get_by_text("отменить").click()

    expect(page.locator(".toast")).to_contain_text("Отменено: Ребай: Альфа +50")
    assert buyin(alpha) == 50
    assert_clean(page)


def test_board_touch_targets(phone):
    game = live_game(SeasonKind.TOUR)
    alpha, *_ = seat(game, "Альфа", "Браво", "Чарли")
    actions.eliminate(game.pk, key(), None, alpha.pk)
    page = phone(reverse("live:board", args=[game.pk]))

    assert_touch_targets(page)
    assert page.evaluate("document.documentElement.scrollWidth") <= PHONE["viewport"]["width"]
    assert_clean(page)


def test_addon_toggle(phone):
    game = live_game(SeasonKind.TOUR)
    alpha, *_ = seat(game, "Альфа", "Браво")
    actions.advance_stage(game.pk, key(), None, "rebuys")
    page = phone(reverse("live:board", args=[game.pk]))

    page.get_by_label("Аддон: Альфа").click()

    expect(page.get_by_label("Аддон: Альфа")).to_have_attribute("aria-pressed", "true")
    assert buyin(alpha) == 100
    assert_clean(page)


def open_exit(phone):
    """A cash game's board with the exit sheet open on Альфа, the money field in focus."""
    game = live_game(SeasonKind.CASH)
    alpha, _ = seat(game, "Альфа", "Браво")
    page = phone(reverse("live:board", args=[game.pk]))
    page.get_by_label("Выход: Альфа").click()
    # htmx focuses the autofocus field once the sheet is processed; typing before that is lost.
    expect(page.locator("#exit-paid")).to_be_focused()
    return page, alpha


def open_chips(page):
    page.locator("[data-open-chips]").click()
    expect(page.locator("#exit-chips")).to_be_focused()


def exit_figure(page, label):
    return page.locator(".exit-figures div").filter(has_text=label).locator("dd")


def assert_sheet_fits(page):
    assert_touch_targets(page)
    assert page.evaluate("document.documentElement.scrollWidth") <= PHONE["viewport"]["width"]
    assert_clean(page)


def record_exit(page, alpha):
    """Save the sheet; what was stored: chips, money, the order of leaving."""
    page.get_by_role("button", name="Записать выход").click()
    expect(page.locator(".sheet-panel")).to_have_count(0)
    alpha.refresh_from_db()
    expect(page.locator(".toast")).to_contain_text(f"Выход: Альфа, выдано {alpha.payout}")
    return alpha.chips_out, alpha.payout, alpha.out_order


def test_cash_exit_takes_the_money_alone(phone):
    page, alpha = open_exit(phone)
    expect(page.locator("#exit-chips")).to_be_hidden()

    page.locator("#exit-paid").fill("190")

    expect(page.locator(".sheet-panel")).to_contain_text("= 19 000 фишек")
    expect(exit_figure(page, "Итог игрока")).to_have_text("+140")
    expect(exit_figure(page, "На столе")).to_have_count(0)
    assert_sheet_fits(page)
    assert record_exit(page, alpha) == (19000, 190, 1)
    assert_clean(page)


def test_cash_exit_with_more_chips_than_money(phone):
    page, alpha = open_exit(phone)
    paid, chips = page.locator("#exit-paid"), page.locator("#exit-chips")
    paid.fill("150")
    open_chips(page)
    expect(chips).to_have_value("15000")

    paid.fill("140")  # not typed by hand yet: the chips follow the money
    expect(chips).to_have_value("14000")

    chips.fill("16000")
    paid.fill("150")
    expect(exit_figure(page, "На столе")).to_have_text("10")
    expect(chips).to_have_value("16000")
    assert_sheet_fits(page)
    assert record_exit(page, alpha) == (16000, 150, 1)


def test_cash_exit_cleared_chips_follow_the_money_again(phone):
    page, alpha = open_exit(phone)
    page.locator("#exit-paid").fill("150")
    open_chips(page)
    chips = page.locator("#exit-chips")
    chips.fill("160")

    for _ in "160":
        chips.press("Backspace")
    expect(chips).to_have_value("15000")

    chips.press_sequentially("16000")  # retyped, not added to the filled in value
    expect(chips).to_have_value("16000")
    chips.fill("")
    expect(chips).to_have_value("15000")
    expect(exit_figure(page, "На столе")).to_have_text("0")
    assert record_exit(page, alpha) == (15000, 150, 1)


def test_cash_exit_paying_more_than_the_chips_warns_and_saves(phone):
    page, alpha = open_exit(phone)
    page.locator("#exit-paid").fill("150")
    open_chips(page)
    warning = page.locator(".sheet-panel").get_by_text("Выдано больше, чем стоят фишки.")
    expect(warning).to_have_count(0)

    page.locator("#exit-chips").fill("14750")

    expect(warning).to_be_visible()
    assert_sheet_fits(page)
    assert record_exit(page, alpha) == (14750, 150, 1)


def test_cash_exit_from_the_chips_with_a_quick_amount(phone):
    page, alpha = open_exit(phone)
    open_chips(page)
    chips = page.locator("#exit-chips")
    expect(chips).to_have_value("")
    chips.fill("11230")
    expect(page.locator("#exit-calc")).to_contain_text("112,30")

    page.locator("#exit-calc").get_by_role("button", name="110").click()

    expect(page.locator("#exit-paid")).to_have_value("110")
    expect(chips).to_have_value("11230")
    expect(exit_figure(page, "На столе")).to_have_text("2,30")
    assert_sheet_fits(page)
    assert record_exit(page, alpha) == (11230, 110, 1)


def test_polling_shows_other_phones_but_not_while_typing(phone, settings):
    settings.LIVE_POLL_SECONDS = 1
    game = live_game(SeasonKind.CASH)
    alpha, _ = seat(game, "Альфа", "Браво")
    page = phone(reverse("live:board", args=[game.pk]))

    # Another phone tops up: this board catches up on its own.
    actions.top_up(game.pk, key(), None, alpha.pk)
    expect(page.locator(".stat-strip")).to_contain_text("150", timeout=5000)

    page.get_by_label("Выход: Альфа").click()
    expect(page.locator("#exit-paid")).to_be_focused()
    page.locator("#exit-paid").fill("123")
    actions.top_up(game.pk, key(), None, alpha.pk)
    # A poll comes due while the organizer types (live.js holds it back).
    polls = page.evaluate("window.polls")
    page.wait_for_function("polls => window.polls > polls", arg=polls)

    expect(page.locator("#exit-paid")).to_have_value("123")
    expect(page.locator("#exit-paid")).to_be_focused()
    expect(page.locator(".stat-strip")).to_contain_text("150")  # the refresh waited
    assert_clean(page)


def test_lost_connection_shows_an_error_and_retries_once(phone):
    game = live_game(SeasonKind.TOUR)
    alpha, *_ = seat(game, "Альфа", "Браво")
    page = phone(reverse("live:board", args=[game.pk]))

    page.context.set_offline(True)
    page.get_by_label("Ребай: Альфа").click()

    expect(page.locator("#conn-error")).to_be_visible()
    expect(page.locator("#conn-error")).to_contain_text("Нет связи")
    assert buyin(alpha) == 50

    page.context.set_offline(False)
    page.get_by_role("button", name="Повторить").click()

    expect(page.locator(".toast")).to_contain_text("Ребай: Альфа +50")
    expect(page.locator("#conn-error")).to_be_hidden()
    assert buyin(alpha) == 100
    # A stray retry has nothing to send again: it reloads the page (live.js retry()).
    with page.expect_event("load"):
        page.locator("[data-retry]").evaluate("el => el.click()")
    assert buyin(alpha) == 100
    assert_clean(page)


def test_seating_search_and_new_player(phone):
    game = live_game(SeasonKind.TOUR)
    seat(game, "Альфа")
    page = phone(reverse("live:seating", args=[game.pk]))

    page.locator("#search").fill("нет такого")
    expect(page.locator("#player-list")).to_contain_text("Никого не нашли")
    page.get_by_label("Имя", exact=True).fill("Дельта")
    page.get_by_label("Ник", exact=True).fill("Дед")
    # A late entry: the organizer says whether the entry is paid.
    page.get_by_role("button", name="Посадить · не сдал").click()

    expect(page.locator(".toast")).to_contain_text("За стол: Дед, 50 · не сдал")
    expect(page.get_by_label("Имя", exact=True)).to_have_value("")
    assert Result.objects.filter(game=game, player__name="Дельта").exists()
    assert_touch_targets(page)
    assert_clean(page)


@pytest.mark.parametrize("name", ["live:index", "live:start"])
def test_other_pages_are_clean(phone, name):
    page = phone(reverse(name))
    assert_touch_targets(page, exceptions=[SR_RADIO])
    assert_clean(page)


def test_start_kind_switch(phone):
    """The kind switch: "Кэш" hides the blind timer field, "Турнир" shows it again; it is a radio
    group that Tab and the arrow keys reach, with a visible outline on the focused cell."""
    page = phone(reverse("live:start"))
    tour, cash = page.get_by_label("Турнир", exact=True), page.get_by_label("Кэш", exact=True)
    timer_field = page.locator("[data-tour-only]")
    expect(tour).to_be_checked()
    expect(timer_field).to_be_visible()
    assert_touch_targets(page, ".segmented label")
    assert_touch_targets(page, exceptions=[SR_RADIO])

    page.locator(".segmented label", has_text="Кэш").click()
    expect(cash).to_be_checked()
    expect(timer_field).to_be_hidden()
    page.locator(".segmented label", has_text="Турнир").click()
    expect(timer_field).to_be_visible()

    # Keyboard: the radio group is one Tab stop; the arrows move the choice.
    for _ in range(10):
        page.keyboard.press("Tab")
        if page.evaluate("document.activeElement.name") == "kind":
            break
    expect(tour).to_be_focused()
    outline = page.locator(".segmented label", has_text="Турнир").evaluate(
        "el => [getComputedStyle(el).outlineStyle, getComputedStyle(el).outlineWidth]"
    )
    assert outline == ["solid", "2px"]
    page.keyboard.press("ArrowRight")
    expect(cash).to_be_checked()
    expect(cash).to_be_focused()
    expect(timer_field).to_be_hidden()
    page.keyboard.press("ArrowLeft")
    expect(tour).to_be_checked()
    expect(timer_field).to_be_visible()

    # A form restored from the back/forward cache: the choice comes back without a change event.
    page.evaluate("document.querySelector('input[value=cash]').checked = true")
    expect(timer_field).to_be_visible()
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    expect(timer_field).to_be_hidden()

    assert page.evaluate("document.documentElement.scrollWidth") <= PHONE["viewport"]["width"]
    assert_clean(page)


def test_start_in_another_year_asks_first(phone):
    """A date in another year brings a question (htmx swap), focused for the keyboard and screen
    readers; "Изменить дату" goes to the date, "Начать" starts the game."""
    year = timezone.localdate().year + 1
    page = phone(reverse("live:start"))
    page.locator("#start-date").fill(f"{year}-01-08")
    page.get_by_role("button", name="Начать и посадить игроков").click()

    notice = page.locator(".live-confirm")
    expect(notice).to_contain_text(f"Будет создан сезон Турнир {year}. Начать?")
    expect(notice).to_be_focused()
    assert not Game.objects.exists()
    assert_touch_targets(page, ".live-confirm .btn")
    assert_touch_targets(page, exceptions=[SR_RADIO])
    assert page.evaluate("document.documentElement.scrollWidth") <= PHONE["viewport"]["width"]
    assert_clean(page)

    page.get_by_text("Изменить дату").click()
    expect(page.locator("#start-date")).to_be_focused()
    page.get_by_role("button", name="Начать", exact=True).click()
    expect(page.locator("#board")).to_be_visible()
    game = Game.objects.get()
    assert (game.season.year, game.season.kind) == (year, SeasonKind.TOUR)
    assert_clean(page)


def test_results_prefilled_split_redistribute_and_save(phone):
    tour = live_game(SeasonKind.TOUR, entry_price=100)
    alpha, bravo = seat(tour, "Альфа", "Браво")
    actions.advance_stage(tour.pk, key(), None, "rebuys")
    actions.advance_stage(tour.pk, key(), None, "addon")
    actions.eliminate(tour.pk, key(), None, bravo.pk)
    page = phone(reverse("live:results", args=[tour.pk]))

    # Bank 200 split 3:2 between the two places: 120, 80 round to 100, 50, the rest to 1st.
    expect(page.get_by_label("Выплата: Альфа")).to_have_value("150")
    expect(page.get_by_label("Выплата: Браво")).to_have_value("50")
    expect(page.locator("#balance")).to_contain_text("Баланс сверен")
    assert_touch_targets(page)
    assert_clean(page)

    page.get_by_label("Выплата: Альфа").fill("100")
    expect(page.locator("#balance")).to_contain_text("Не сходится")
    page.get_by_role("button", name="Распределить заново").click()
    expect(page.get_by_label("Выплата: Альфа")).to_have_value("150")
    expect(page.locator("#balance")).to_contain_text("Баланс сверен")

    page.get_by_role("button", name="Сохранить итоги").click()
    page.wait_for_url(f"**{reverse('game_detail', args=[tour.pk])}")
    alpha.refresh_from_db()
    assert (alpha.place, alpha.payout) == (1, 150)
    assert_clean(page)


def assert_fits(page):
    assert_touch_targets(page)
    assert page.evaluate("document.documentElement.scrollWidth") <= PHONE["viewport"]["width"]


def test_lineup_collect_start_and_bust_confirmation(phone):
    game = lineup_game(SeasonKind.TOUR, entry_price=100)
    for name in ("Альфа", "Браво", "Чарли", "Дельта", "Эхо"):
        make_player(name)
    page = phone(reverse("live:board", args=[game.pk]))
    expect(page.locator(".live-bar")).to_contain_text("Посадка")

    # Step 1: seat five with the "+" buttons, remove one added by mistake.
    for name in ("Альфа", "Браво", "Чарли", "Дельта", "Эхо"):
        page.get_by_label(f"Посадить {name}").click()
        expect(page.get_by_label(f"Убрать: {name}")).to_be_visible()
    expect(page.locator("#board")).to_contain_text("За столом · 5")
    assert_fits(page)
    page.get_by_label("Убрать: Эхо").click()
    expect(page.locator(".toast")).to_contain_text("Убран из состава: Эхо")
    expect(page.locator("#board")).to_contain_text("За столом · 4")
    assert not Result.objects.filter(game=game, player__name="Эхо").exists()
    page.get_by_role("button", name="Состав верен · к сбору").click()

    # Step 2: three hand over the entry, Дельта does not.
    expect(page.locator('.step-strip [aria-current="step"]')).to_contain_text("Сбор")
    for name in ("Альфа", "Браво", "Чарли"):
        page.get_by_role("button", name=f"Вход: {name}").click()
        row = page.locator(".live-row", has_text=name)
        expect(row.locator(".entry-mark")).to_be_visible()
        expect(page.get_by_role("button", name=f"Вход: {name}")).to_have_count(0)
    expect(page.locator(".stat-strip")).to_contain_text("Собрано300")
    expect(page.get_by_role("button", name="Вход: Дельта")).to_be_enabled()
    assert_fits(page)

    # The start asks first: one has not paid.
    page.get_by_role("button", name="Начать игру").click()
    sheet = page.locator(".sheet-panel")
    expect(sheet).to_contain_text("1 не сдал")
    expect(sheet).to_contain_text("Дельта")
    assert_fits(page)
    sheet.get_by_role("button", name="Начать всё равно").click()
    expect(page.locator(".live-bar")).to_contain_text("Идёт игра")
    expect(page.locator(".sheet-panel")).to_have_count(0)

    # Later Дельта pays: accepted from the row.
    page.get_by_role("button", name="Дельта не сдал 100 · принять").click()
    page.locator(".sheet-panel").get_by_role("button", name="Принять вход 100").click()
    expect(page.locator(".toast")).to_contain_text("Вход принят: Дельта, 100")
    expect(page.locator("#board")).not_to_contain_text("не сдал")
    assert Result.objects.get(game=game, player__name="Дельта").entry_paid

    # Four in game, three paid places: the next bust is the bubble and asks first.
    page.get_by_label("Выбыл: Альфа").click()
    sheet = page.locator(".sheet-panel")
    expect(sheet).to_contain_text("Подтвердите выбывание")
    expect(sheet.locator(".bust-place-number")).to_have_text("4")
    expect(sheet).to_contain_text("первое без выплаты")
    expect(sheet).to_contain_text("В игре останутся трое, все в призах.")
    assert_fits(page)
    sheet.get_by_role("button", name="Выбыл · 4-е место").click()
    expect(page.locator(".toast")).to_contain_text("Выбыл: Альфа")
    assert Result.objects.get(game=game, player__name="Альфа").out_order == 1
    assert_clean(page)


def test_bust_while_rebuys_are_open(phone):
    game = live_game(SeasonKind.TOUR, entry_price=100, rebuy_price=100)
    alpha, *_ = seat(game, "Альфа", "Браво", "Чарли", "Дельта", "Эхо", "Фокстрот")
    page = phone(reverse("live:board", args=[game.pk]))

    # Six in game, three paid places: far from the money, but rebuys are open, so it asks.
    page.get_by_label("Выбыл: Альфа").click()
    sheet = page.locator(".sheet-panel")
    expect(sheet).to_contain_text("Ребаи ещё открыты. Альфа выбывает без ребая?")
    expect(sheet.locator(".bust-place-number")).to_have_text("6")
    expect(sheet.get_by_role("button", name="Отмена")).to_be_focused()
    assert_fits(page)

    # "Ребай" instead: the sheet closes, the player stays in.
    sheet.get_by_role("button", name="Ребай +100").click()
    expect(page.locator(".toast")).to_contain_text("Ребай: Альфа")
    expect(page.locator(".sheet-panel")).to_have_count(0)
    alpha.refresh_from_db()
    assert (alpha.rebuys, alpha.out_order) == (1, None)

    # "Отмена" closes it without a write.
    page.get_by_label("Выбыл: Альфа").click()
    page.locator(".sheet-panel").get_by_role("button", name="Отмена").click()
    expect(page.locator(".sheet-panel")).to_have_count(0)

    page.get_by_label("Выбыл: Альфа").click()
    page.locator(".sheet-panel").get_by_role("button", name="Выбыл · 6-е место").click()
    expect(page.locator(".toast")).to_contain_text("Выбыл: Альфа")
    alpha.refresh_from_db()
    assert alpha.out_order == 1
    assert_clean(page)


def test_lineup_search_survives_polling(phone, settings):
    settings.LIVE_POLL_SECONDS = 1
    game = lineup_game(SeasonKind.CASH)
    make_player("Дельта")
    make_player("Эхо")
    page = phone(reverse("live:board", args=[game.pk]))

    page.locator("#search").fill("дел")
    expect(page.get_by_label("Посадить Эхо")).to_have_count(0)
    page.locator("#search").blur()
    seat(game, "Фокстрот")  # another phone: the poll brings it in, the search stays
    expect(page.locator("#board")).to_contain_text("Фокстрот", timeout=5000)

    expect(page.locator("#search")).to_have_value("дел")
    expect(page.get_by_label("Посадить Эхо")).to_have_count(0)
    page.get_by_label("Посадить Дельта").click()
    expect(page.locator("#board")).to_contain_text("За столом · 2")
    assert_clean(page)


@pytest.mark.parametrize("width", [360, 390])
def test_lineup_list_and_search_in_any_alphabet(phone, settings, width):
    settings.LIVE_POLL_SECONDS = 1
    game = lineup_game(SeasonKind.TOUR)
    seat(game, "Альфа")
    make_player("Константин Константинопольский", nickname="Костя-Трактор")
    make_player("Ion Ceban")
    make_player("Ștefan Ţurcanu", nickname="Fane")
    page = phone(reverse("live:board", args=[game.pk]))
    page.set_viewport_size({"width": width, "height": 844})

    rows = page.locator(".live-row-seat")
    expect(rows).to_have_count(3)  # Альфа is at the table
    expect(rows.filter(has_text="Константин")).to_contain_text("Костя-Трактор")
    for button in page.locator(".live-seat").all():
        box = button.bounding_box()
        assert box["width"] >= MIN_TARGET and box["height"] >= MIN_TARGET
        assert box["x"] + box["width"] <= width
    assert_touch_targets(page)
    assert page.evaluate("document.documentElement.scrollWidth") <= width

    # The wrong keyboard layout: Cyrillic finds the Latin name, without its diacritics.
    page.locator("#search").fill("цуркану")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("Ștefan Ţurcanu")
    page.locator("#search").fill("ио")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("Ion Ceban")
    page.locator("#search").blur()
    seat(game, "Браво")  # another phone: the poll brings it in, the search stays
    expect(page.locator("#board")).to_contain_text("За столом · 2", timeout=5000)
    expect(page.locator("#search")).to_have_value("ио")
    expect(rows).to_have_count(1)

    page.locator("#search").fill("Зорро")
    expect(page.locator("#board")).to_contain_text("Никого не нашли.")
    page.get_by_role("button", name="+ Новый игрок").click()
    expect(page.get_by_label("Имя", exact=True)).to_have_value("Зорро")
    assert page.evaluate("document.documentElement.scrollWidth") <= width

    page.locator(".sheet-panel").get_by_role("button", name="Создать и посадить").click()
    expect(page.locator("#board")).to_contain_text("За столом · 3")
    assert_clean(page)


def test_never_seated_after_the_start(phone):
    game = live_game(SeasonKind.TOUR)
    alpha, *_ = seat(game, "Альфа", "Браво", "Чарли")
    actions.set_paid(game.pk, key(), None, alpha.pk, True)
    page = phone(reverse("live:board", args=[game.pk]))

    page.get_by_role("button", name="Альфа", exact=True).click()
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator(".sheet-panel").get_by_role("button", name="Не садился · убрать").click()

    expect(page.locator(".toast")).to_contain_text("Убран из состава: Альфа")
    assert not Result.objects.filter(pk=alpha.pk).exists()
    assert_clean(page)
