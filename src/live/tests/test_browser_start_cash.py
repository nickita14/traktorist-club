""" "Начать кэш" on a phone, in Chromium: from the finished tournament's sheet to the cash game in
play; a double tap starts one game."""

import pytest
from django.urls import reverse
from django.utils import timezone

from club.models import Game, SeasonKind
from club.tests.factories import make_season
from conftest import RECORD_SETTLED, settle_navigation
from live.tests.conftest import finished_tour
from live.tests.test_browser import (  # noqa: F401 - phone is a fixture
    MIN_TARGET,
    PHONE,
    assert_clean,
    assert_fits,
    phone,
)

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

pytestmark = pytest.mark.django_db(transaction=True)

NAMES = ["Чарли", "Альфа", "Браво"]


@pytest.fixture
def tour(db):
    """Finished today, whatever the date (the server runs on the real clock): no question about
    the year."""
    today = timezone.localdate()
    season = make_season(today.year, SeasonKind.TOUR, entry_price=100)
    return finished_tour(*NAMES, season=season, day=today.day, month=today.month)


def open_sheet(phone, tour):  # noqa: F811
    page = phone(reverse("game_detail", args=[tour.pk]))
    page.context.add_init_script(RECORD_SETTLED)
    page.reload()
    settle_navigation(page)
    return page


def tap_twice(page, button):
    """Two quick taps on the same spot, as a thumb does: no waiting for the page in between.
    (Chromium sends the form once for a dblclick(), so that would test less.)"""
    box = button.bounding_box()
    spot = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.touchscreen.tap(*spot)
    page.touchscreen.tap(*spot)


def test_from_the_sheet_to_play(phone, tour):  # noqa: F811
    page = open_sheet(phone, tour)
    button = page.get_by_role("button", name="Начать кэш")
    button.scroll_into_view_if_needed()
    box = button.bounding_box()
    assert box["width"] >= MIN_TARGET and box["height"] >= MIN_TARGET
    assert box["x"] >= 0 and box["x"] + box["width"] <= PHONE["viewport"]["width"]
    assert page.evaluate("document.documentElement.scrollWidth") <= PHONE["viewport"]["width"]
    assert_clean(page)

    posts = []
    page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else 0)
    tap_twice(page, button)

    page.wait_for_url("**" + reverse("live:index") + "*/")
    settle_navigation(page)
    assert len(posts) == 2  # the form really went out twice
    game = Game.objects.get(season__kind=SeasonKind.CASH)
    assert page.url.endswith(reverse("live:board", args=[game.pk]))
    expect(page.locator("#board")).to_contain_text("За столом · 3")
    for name in NAMES:
        expect(page.get_by_label(f"Убрать: {name}")).to_be_visible()
    assert_fits(page)
    assert_clean(page)

    page.get_by_role("button", name="Состав верен · к сбору").click()
    for name in NAMES:
        page.get_by_role("button", name=f"Вход: {name}").click()
        row = page.locator(".live-row", has_text=name)
        expect(row.locator(".entry-mark")).to_be_visible()
    expect(page.locator(".stat-strip")).to_contain_text("Собрано150")
    page.get_by_role("button", name="Начать игру").click()
    expect(page.locator(".live-bar")).to_contain_text("Идёт игра")
    expect(page.get_by_label("Выход: Альфа")).to_be_visible()

    game = Game.objects.get(season__kind=SeasonKind.CASH)  # still the only one
    assert game.live_stage == Game.Stage.CASH
    seated = game.results.order_by("pk").values_list("player__name", "buyin", "entry_paid")
    assert list(seated) == [(name, 50, True) for name in NAMES]
    assert_clean(page)


def test_open_the_game_in_progress(phone, tour):  # noqa: F811
    page = open_sheet(phone, tour)
    page.get_by_role("button", name="Начать кэш").click()
    expect(page.locator("#board")).to_contain_text("За столом · 3")

    page.goto(page.url.split(reverse("live:index"))[0] + reverse("game_detail", args=[tour.pk]))
    settle_navigation(page)
    expect(page.get_by_role("button", name="Начать кэш")).to_have_count(0)
    link = page.get_by_role("link", name="Открыть кэш")
    box = link.bounding_box()
    assert box["width"] >= MIN_TARGET and box["height"] >= MIN_TARGET
    link.click()
    expect(page.locator("#board")).to_contain_text("За столом · 3")
    assert Game.objects.filter(season__kind=SeasonKind.CASH).count() == 1
    assert_clean(page)


def test_question_about_another_year(phone):  # noqa: F811
    """A tournament of an earlier year: the question fits the phone, "Начать" starts the game."""
    year = timezone.localdate().year - 1
    tour = finished_tour(*NAMES, season=make_season(year, SeasonKind.TOUR), day=31, month=12)
    page = open_sheet(phone, tour)
    page.get_by_role("button", name="Начать кэш").click()

    start = page.get_by_role("button", name="Начать", exact=True)
    expect(start).to_be_visible()
    settle_navigation(page)
    expect(page.locator("body")).to_contain_text(f"Будет создан сезон Кэш {year}. Начать?")
    assert not Game.objects.filter(season__kind=SeasonKind.CASH).exists()
    assert_fits(page)
    assert_clean(page)

    start.click()
    expect(page.locator("#board")).to_contain_text("За столом · 3")
    assert Game.objects.get(season__kind=SeasonKind.CASH).season.year == year
    assert_clean(page)
