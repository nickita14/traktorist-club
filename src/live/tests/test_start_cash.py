""" "Начать кэш" on a finished tournament's sheet: a cash game on the tournament's date with its
players already in the lineup, or the cash game there already is."""

import datetime
import re
import uuid

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from club.models import Game, Result, Season, SeasonKind
from club.seasons import INHERITED
from club.tests.factories import (
    make_game,
    make_player,
    make_result,
    make_season,
    make_structure,
)
from live import actions
from live.models import ActionKind, LiveAction
from live.tests.conftest import finished_tour, key, live_game, seat

pytestmark = pytest.mark.django_db

HTMX = {"HTTP_HX_REQUEST": "true", "HTTP_HX_TARGET": "board"}
ADMIN_PATH = f"/{django_settings.ADMIN_URL}"
START, OPEN = "Начать кэш", "Открыть кэш"
NOT_FINISHED = "Кэш с тем же составом начинают после завершения турнира."
# Seating order, not alphabetical: Чарли wins, Альфа busts first.
NAMES = ["Чарли", "Альфа", "Браво"]
TOUR_DATE = datetime.date(2026, 9, 28)  # the date of every tournament finished_tour() makes


@pytest.fixture
def on(monkeypatch, client, organizer):
    """Freeze today's local date, then sign in: a session made before the freeze would already
    have expired."""

    def freeze(day):
        morning = datetime.datetime.combine(day, datetime.time(9), tzinfo=datetime.UTC)
        monkeypatch.setattr(timezone, "now", lambda: morning)
        client.force_login(organizer)
        return client

    return freeze


@pytest.fixture
def org(on):
    """Signed in on the tournament's date: no question about the year."""
    return on(TOUR_DATE)


def sheet_url(game) -> str:
    return reverse("game_detail", args=[game.pk])


def board_url(game) -> str:
    return reverse("live:board", args=[game.pk])


def start_url(game) -> str:
    return reverse("live:start_cash", args=[game.pk])


def start(client, tour, same_key=None, **fields):
    return client.post(start_url(tour), {"key": str(same_key or uuid.uuid4())} | fields)


def act(client, game, name, *, result=None, **extra):
    data = {"key": str(uuid.uuid4())} | extra
    if result is not None:
        data["result"] = result.pk
    response = client.post(reverse("live:act", args=[game.pk, name]), data, **HTMX)
    assert response.status_code in (200, 204), name
    return response


def cash_games():
    return Game.objects.filter(season__kind=SeasonKind.CASH)


def lineup(game) -> list[str]:
    return list(game.results.order_by("pk").values_list("player__name", flat=True))


def plain(response) -> str:
    """The page's words without the markup (a figure in a sentence has its own span)."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", response.text))


def form_field(text: str, url: str, name: str) -> str:
    """The value of a hidden field in the form that posts to ``url``."""
    form = text.split(f'action="{url}"')[1].split("</form>")[0]
    assert "csrfmiddlewaretoken" in form
    return re.search(rf'name="{name}" value="([^"]+)"', form).group(1)


def assert_no_button(text: str, tour):
    assert START not in text and OPEN not in text
    assert start_url(tour) not in text


class TestButton:
    @pytest.mark.parametrize("who", ["organizer", "superuser"])
    def test_on_the_finished_sheet(self, client, organizer, admin_user, who):
        tour = finished_tour(*NAMES)
        client.force_login(organizer if who == "organizer" else admin_user)
        text = client.get(sheet_url(tour)).text
        assert START in text and OPEN not in text
        assert uuid.UUID(form_field(text, start_url(tour), "key"))

    @pytest.mark.parametrize("who", ["anonymous", "guest", "staff"])
    @pytest.mark.parametrize("cash_is_on", [False, True])
    def test_nobody_else_sees_it(self, client, who, cash_is_on):
        tour = finished_tour(*NAMES)
        if cash_is_on:
            actions.start_cash_after(tour.pk, key(), None)
        if who != "anonymous":
            user = User.objects.create_user("test-guest", is_staff=who == "staff")
            client.force_login(user)
        text = client.get(sheet_url(tour)).text
        assert_no_button(text, tour)
        assert ADMIN_PATH not in text

    def test_not_for_an_unverified_session_with_2fa_on(self, client, organizer, settings):
        tour = finished_tour(*NAMES)
        client.force_login(organizer)
        settings.ADMIN_REQUIRE_2FA = True
        assert_no_button(client.get(sheet_url(tour)).text, tour)
        response = start(client, tour)
        assert response.status_code == 302
        assert response["Location"].startswith(reverse("admin:login"))
        assert not cash_games().exists()

    def test_not_while_the_tournament_is_played(self, org, tour):
        game, (alpha, bravo, _) = tour
        assert_no_button(org.get(board_url(game)).text, game)
        actions.advance_stage(game.pk, key(), None, "rebuys")
        actions.advance_stage(game.pk, key(), None, "addon")
        actions.eliminate(game.pk, key(), None, alpha.pk)
        actions.eliminate(game.pk, key(), None, bravo.pk)
        assert_no_button(org.get(board_url(game)).text, game)
        response = org.get(reverse("live:results", args=[game.pk]))
        assert response.status_code == 200
        assert_no_button(response.text, game)
        assert org.get(sheet_url(game)).status_code == 404

    def test_not_on_a_cash_sheet(self, org):
        game = make_game(make_season(2026, SeasonKind.CASH), started_at=timezone.now())
        make_result(game, make_player("Альфа"))
        assert_no_button(org.get(sheet_url(game)).text, game)

    def test_not_on_a_tournament_that_was_not_played_live(self, org):
        game = make_game(make_season(2026, SeasonKind.TOUR))
        make_result(game, make_player("Альфа"), payout=50, place=1)
        assert_no_button(org.get(sheet_url(game)).text, game)

    def test_saving_the_results_lands_on_the_sheet_with_the_button(self, org, tour):
        game, (alpha, bravo, charlie) = tour
        actions.advance_stage(game.pk, key(), None, "rebuys")
        actions.advance_stage(game.pk, key(), None, "addon")
        actions.eliminate(game.pk, key(), None, alpha.pk)
        actions.eliminate(game.pk, key(), None, bravo.pk)
        rows = org.get(reverse("live:results", args=[game.pk])).context["rows"]
        data = {"key": str(uuid.uuid4())}
        for row in rows:
            data |= {f"place-{row.result.pk}": row.place, f"payout-{row.result.pk}": row.payout}

        saved = org.post(reverse("live:results", args=[game.pk]), data, **HTMX)

        assert saved["HX-Redirect"] == sheet_url(game)
        page = org.get(saved["HX-Redirect"])
        assert page.status_code == 200
        started = start(org, game, form_field(page.text, start_url(game), "key"))
        cash = cash_games().get()
        assert started["Location"] == board_url(cash)
        assert lineup(cash) == ["Альфа", "Браво", "Чарли"]


class TestAccess:
    def test_anonymous_goes_to_the_admin_login(self, client):
        tour = finished_tour(*NAMES)
        for response in (client.get(start_url(tour)), start(client, tour)):
            assert response.status_code == 302
            assert response["Location"].startswith(reverse("admin:login"))
        assert not cash_games().exists()

    def test_non_organizer_is_forbidden(self, client):
        tour = finished_tour(*NAMES)
        client.force_login(User.objects.create_user("test-guest", is_staff=True))
        assert client.get(start_url(tour)).status_code == 403
        assert start(client, tour).status_code == 403
        assert not cash_games().exists()


class TestPrefill:
    def test_everyone_who_played_in_their_seating_order(self, org):
        make_season(2026, SeasonKind.CASH, cash_step=20)
        tour = finished_tour(*NAMES, location="Гараж № 5")

        response = start(org, tour)

        game = cash_games().get()
        assert response.status_code == 302 and response["Location"] == board_url(game)
        assert (game.season.kind, game.season.year) == (SeasonKind.CASH, 2026)
        assert (game.date, game.location) == (tour.date, "Гараж № 5")
        assert game.live_stage == Game.Stage.LINEUP
        assert lineup(game) == NAMES
        for result in game.results.all():
            # The tournament's entries (100) were all paid: the cash ones are collected anew.
            assert (result.buyin, result.entry_paid) == (20, False)
            assert (result.rebuys, result.addon) == (None, None)
            assert (result.payout, result.place, result.chips_out) == (0, None, None)
            assert result.out_order is None

    def test_board_lists_them_in_the_lineup(self, org):
        tour = finished_tour(*NAMES)
        response = org.get(start(org, tour)["Location"])
        assert response.status_code == 200
        assert [result.player.name for result in response.context["seated"]] == NAMES
        assert "Состав верен" in response.text

    def test_the_tournament_is_left_alone(self, org):
        tour = finished_tour(*NAMES)
        rows = list(tour.results.order_by("pk").values())
        log = list(tour.live_actions.order_by("pk").values())
        game = Game.objects.filter(pk=tour.pk).values().get()
        assert all(row["entry_paid"] for row in rows)

        start(org, tour)

        assert list(tour.results.order_by("pk").values()) == rows
        assert list(tour.live_actions.order_by("pk").values()) == log
        assert Game.objects.filter(pk=tour.pk).values().get() == game

    def test_log(self, org, organizer):
        tour = finished_tour(*NAMES)
        same = uuid.uuid4()
        start(org, tour, same)

        log = list(cash_games().get().live_actions.order_by("pk"))

        assert [action.kind for action in log] == [ActionKind.START] + [ActionKind.SEAT] * 3
        assert {action.user for action in log} == {organizer}
        assert log[0].key == same
        assert "28.09.2026" in log[0].summary and "состав турнира" in log[0].summary
        assert [action.summary for action in log[1:]] == [f"За стол: {n}, 50" for n in NAMES]
        assert [action.result.player.name for action in log[1:]] == NAMES

    def test_no_blind_timer(self, org):
        make_season(2026, SeasonKind.CASH, default_blinds=make_structure())
        start(org, finished_tour(*NAMES))
        assert not hasattr(cash_games().get(), "timer")


class TestOneGame:
    @pytest.mark.parametrize("same", [True, False])
    def test_twice(self, org, same):
        tour = finished_tour(*NAMES)
        first_key = uuid.uuid4()
        first = start(org, tour, first_key)
        again = start(org, tour, first_key if same else uuid.uuid4())

        game = cash_games().get()
        assert first["Location"] == again["Location"] == board_url(game)
        assert lineup(game) == NAMES
        assert game.live_actions.count() == 1 + len(NAMES)

    def test_get_starts_nothing(self, org):
        tour = finished_tour(*NAMES)
        assert org.get(start_url(tour))["Location"] == sheet_url(tour)
        assert not cash_games().exists()
        start(org, tour)
        assert org.get(start_url(tour))["Location"] == sheet_url(tour)
        assert cash_games().count() == 1

    def test_sheet_opens_the_game_in_progress(self, org):
        tour = finished_tour(*NAMES)
        start(org, tour)
        text = org.get(sheet_url(tour)).text
        assert START not in text and start_url(tour) not in text
        assert re.search(rf'href="{board_url(cash_games().get())}"[^>]*>\s*{OPEN}', text)

    def test_cash_in_progress_on_another_date(self, org):
        cash = make_season(2026, SeasonKind.CASH)
        other = make_game(
            cash, day=27, month=9, live_stage=Game.Stage.CASH, started_at=timezone.now()
        )
        seat(other, "Дельта")
        tour = finished_tour(*NAMES)

        text = org.get(sheet_url(tour)).text
        assert START not in text
        assert re.search(rf'href="{board_url(other)}"[^>]*>\s*{OPEN}', text)
        assert start(org, tour)["Location"] == board_url(other)
        assert cash_games().get() == other and lineup(other) == ["Дельта"]

    def test_finished_cash_on_another_date_does_not_count(self, org):
        other = make_game(make_season(2026, SeasonKind.CASH), day=27, month=9)
        make_result(other, make_player("Дельта"))
        tour = finished_tour(*NAMES)
        assert START in org.get(sheet_url(tour)).text
        start(org, tour)
        assert cash_games().count() == 2

    @pytest.mark.parametrize("another_is_on", [False, True])
    def test_finished_cash_of_the_evening(self, org, another_is_on):
        """It wins over a cash game in progress on another date."""
        season = make_season(2026, SeasonKind.CASH)
        cash = make_game(season, day=28, month=9)
        make_result(cash, make_player("Дельта"))
        if another_is_on:
            make_game(
                season, day=29, month=9, live_stage=Game.Stage.LINEUP, started_at=timezone.now()
            )
        tour = finished_tour(*NAMES)

        text = org.get(sheet_url(tour)).text
        assert_no_button(text, tour)
        assert f'href="{sheet_url(cash)}"' in text  # the link box
        assert start(org, tour)["Location"] == sheet_url(cash)
        assert lineup(cash) == ["Дельта"] and not LiveAction.objects.filter(game=cash).exists()

    def test_again_after_a_cancelled_one(self, org):
        tour = finished_tour(*NAMES)
        same = uuid.uuid4()
        start(org, tour, same)
        first = cash_games().get()
        act(org, first, "cancel")
        assert not cash_games().exists()
        assert START in org.get(sheet_url(tour)).text

        assert start(org, tour, same)["Location"] == board_url(cash_games().get())
        assert cash_games().get().pk != first.pk
        assert lineup(cash_games().get()) == NAMES

    def test_game_from_the_start_form_keeps_its_lineup(self, org, organizer):
        tour = finished_tour(*NAMES)
        data = {"key": str(uuid.uuid4()), "kind": SeasonKind.CASH, "date": "2026-09-28"}
        org.post(reverse("live:start"), data)
        game = cash_games().get()
        seat(game, "Дельта")
        log = list(game.live_actions.values_list("pk", flat=True))

        assert start(org, tour)["Location"] == board_url(game)

        assert cash_games().get() == game and lineup(game) == ["Дельта"]
        assert list(game.live_actions.values_list("pk", flat=True)) == log

    @pytest.mark.parametrize("seated", [[], ["Дельта"]])
    def test_start_form_wins_the_race(self, org, monkeypatch, seated):
        """The start form on another phone created the game after "Начать кэш" looked for one."""
        tour = finished_tour(*NAMES)
        other = actions.start_game(key(), None, kind=SeasonKind.CASH, date=tour.date).action.game
        seat(other, *seated)
        monkeypatch.setattr(actions, "cash_game_for", lambda tour: None)

        assert start(org, tour)["Location"] == board_url(other)
        assert cash_games().get() == other and lineup(other) == seated


class TestTwelveHours:
    """The button lives 12 hours from the logged finish, whatever the calendar date."""

    FINISHED = datetime.datetime(2026, 9, 28, 20, 30, tzinfo=datetime.UTC)  # 23:30 local
    IN_TIME = datetime.timedelta(hours=11, minutes=59)
    LATE = datetime.timedelta(hours=12, minutes=1)

    @pytest.fixture
    def at(self, monkeypatch, client, organizer):
        """Move the clock to this long after the finish, signed in anew."""

        def move(after=datetime.timedelta(0)):
            monkeypatch.setattr(timezone, "now", lambda: self.FINISHED + after)
            client.force_login(organizer)
            return client

        return move

    @pytest.fixture
    def tour_at_night(self, at):
        at()
        return finished_tour(*NAMES)

    def test_shown_and_started_in_time(self, at, tour_at_night):
        org = at(self.IN_TIME)
        assert timezone.localdate() > tour_at_night.date  # the next day already
        assert START in org.get(sheet_url(tour_at_night)).text

        response = start(org, tour_at_night)

        game = cash_games().get()
        assert response["Location"] == board_url(game)
        assert game.date == tour_at_night.date
        assert lineup(game) == NAMES

    def test_hidden_and_refused_after(self, at, tour_at_night):
        stale = form_field(
            at(self.IN_TIME).get(sheet_url(tour_at_night)).text, start_url(tour_at_night), "key"
        )
        org = at(self.LATE)
        assert_no_button(org.get(sheet_url(tour_at_night)).text, tour_at_night)

        response = start(org, tour_at_night, stale)

        assert response.status_code == 200
        assert actions.CASH_START_TOO_LATE in plain(response)
        with pytest.raises(actions.RuleError, match="в течение 12 часов"):
            actions.start_cash_after(tour_at_night.pk, key(), None)
        assert not cash_games().exists()
        assert not Season.objects.filter(kind=SeasonKind.CASH).exists()

    def test_the_question_about_the_year_does_not_come_first(self, at):
        at()
        tour = finished_tour(*NAMES, season=make_season(2025, SeasonKind.TOUR))
        assert "Начать?" in plain(start(at(self.IN_TIME), tour))
        for fields in ({}, {"confirm": "2025:cash"}):
            refused = plain(start(at(self.LATE), tour, **fields))
            assert actions.CASH_START_TOO_LATE in refused and "Начать?" not in refused
        assert not cash_games().exists()

    def test_its_live_cash_game_still_opens(self, at, tour_at_night):
        start(at(self.IN_TIME), tour_at_night)
        cash = cash_games().get()

        org = at(self.LATE)
        text = org.get(sheet_url(tour_at_night)).text

        assert START not in text
        assert re.search(rf'href="{board_url(cash)}"[^>]*>\s*{OPEN}', text)
        assert start(org, tour_at_night)["Location"] == board_url(cash)
        assert cash_games().get() == cash

    def test_its_finished_cash_game_is_still_linked(self, at, tour_at_night):
        start(at(self.IN_TIME), tour_at_night)
        cash = cash_games().get()
        Game.objects.filter(pk=cash.pk).update(live_stage="")

        org = at(self.LATE)
        text = org.get(sheet_url(tour_at_night)).text

        assert_no_button(text, tour_at_night)
        assert "В этот вечер также" in text and f'href="{sheet_url(cash)}"' in text
        assert start(org, tour_at_night)["Location"] == sheet_url(cash)

    def test_another_evenings_live_cash_is_not_offered(self, at, tour_at_night):
        org = at(self.LATE)
        season = make_season(2026, SeasonKind.CASH)
        make_game(season, day=29, month=9, live_stage=Game.Stage.CASH, started_at=timezone.now())
        assert_no_button(org.get(sheet_url(tour_at_night)).text, tour_at_night)
        assert actions.CASH_START_TOO_LATE in plain(start(org, tour_at_night))

    @pytest.mark.parametrize("after", [IN_TIME, LATE])
    def test_never_on_an_imported_tournament(self, at, after):
        org = at(after)
        game = make_game(make_season(2026, SeasonKind.TOUR), day=28, month=9)
        make_result(game, make_player("Альфа"), payout=50, place=1)
        cash = make_season(2026, SeasonKind.CASH)
        make_game(cash, day=28, month=9, live_stage=Game.Stage.CASH, started_at=timezone.now())
        assert_no_button(org.get(sheet_url(game)).text, game)


class TestSeason:
    def test_missing_season_is_created_as_the_start_form_does(self, org):
        structure = make_structure()
        previous = make_season(
            2025,
            SeasonKind.CASH,
            chips_per_lei=10,
            cash_step=20,
            default_blinds=structure,
            sheet_managed=True,
            sheet_title="Кэш прошлый",
        )
        tour = finished_tour(*NAMES)

        start(org, tour)
        ours = cash_games().get().season
        rules = {field: getattr(ours, field) for field in INHERITED}
        assert rules == {field: getattr(previous, field) for field in INHERITED}
        assert (ours.year, ours.sheet_title) == (2026, "")
        assert set(cash_games().get().results.values_list("buyin", flat=True)) == {20}

        # The start form, from the same state, makes the same season.
        cash_games().delete()
        ours.delete()
        data = {"key": str(uuid.uuid4()), "kind": SeasonKind.CASH, "date": "2026-09-28"}
        org.post(reverse("live:start"), data)
        theirs = cash_games().get().season
        assert {field: getattr(theirs, field) for field in INHERITED} == rules

    def test_first_cash_season_of_the_club_gets_the_defaults(self, org):
        tour = finished_tour(*NAMES)
        start(org, tour)
        season = Season.objects.get(kind=SeasonKind.CASH)
        assert (season.year, season.cash_step) == (2026, 50)

    @pytest.mark.parametrize(
        ("season_exists", "question"),
        [
            (False, "Будет создан сезон Кэш 2026. Начать?"),
            (True, "Игра попадёт в сезон 2026. Начать?"),
        ],
    )
    def test_another_year_asks_first(self, on, season_exists, question):
        """Past midnight on 1 January the tournament of 31 December belongs to the old year."""
        org = on(datetime.date(2027, 1, 1))
        if season_exists:
            make_season(2026, SeasonKind.CASH)
        tour = finished_tour(*NAMES, day=31, month=12)
        sheet = org.get(sheet_url(tour)).text
        same = form_field(sheet, start_url(tour), "key")

        response = start(org, tour, same)

        assert response.status_code == 200
        assert question in plain(response)
        assert Season.objects.filter(kind=SeasonKind.CASH).exists() == season_exists
        assert not cash_games().exists()
        confirm = form_field(response.text, start_url(tour), "confirm")
        assert confirm == "2026:cash"
        assert form_field(response.text, start_url(tour), "key") == same

        confirmed = start(org, tour, same, confirm=confirm)
        game = cash_games().get()
        assert confirmed["Location"] == board_url(game)
        assert (game.date, game.season.year) == (tour.date, 2026)
        assert lineup(game) == NAMES
        assert not Season.objects.filter(year=2027).exists()
        # A second tap on "Начать", and a fresh tap on the sheet: no question, the same game.
        assert start(org, tour, same, confirm=confirm)["Location"] == board_url(game)
        assert start(org, tour)["Location"] == board_url(game)
        assert cash_games().count() == 1

    @pytest.mark.parametrize("confirm", ["2027:cash", "2026:tour", "garbage"])
    def test_another_confirmation_asks_again(self, on, confirm):
        org = on(datetime.date(2027, 1, 1))
        tour = finished_tour(*NAMES)
        response = start(org, tour, confirm=confirm)
        assert response.status_code == 200
        assert "Будет создан сезон Кэш 2026" in plain(response)
        assert not cash_games().exists()


class TestRefusals:
    def assert_refused(self, response, message):
        assert response.status_code == 200
        assert message in plain(response)
        assert "start_cash.html" in " ".join(t.name for t in response.templates if t.name)

    def test_live_tournament(self, org, tour):
        game, _ = tour
        with pytest.raises(actions.RuleError, match="после завершения турнира"):
            actions.start_cash_after(game.pk, key(), None)
        self.assert_refused(start(org, game), NOT_FINISHED)
        assert not cash_games().exists()
        assert not Season.objects.filter(kind=SeasonKind.CASH).exists()

    def test_imported_tournament(self, org):
        game = make_game(make_season(2026, SeasonKind.TOUR), day=28, month=9)
        make_result(game, make_player("Альфа"), payout=50, place=1)
        self.assert_refused(start(org, game), NOT_FINISHED)
        assert not cash_games().exists()

    def test_cash_game(self, org):
        game = live_game(SeasonKind.CASH)
        seat(game, "Альфа")
        self.assert_refused(start(org, game), NOT_FINISHED)
        assert cash_games().get() == game

    def test_refusal_of_the_start_itself(self, org, monkeypatch):
        """The evening's cash game was finished after "Начать кэш" looked for one: start_game's
        own refusal, with nothing left behind."""
        tour = finished_tour(*NAMES)
        cash = make_game(make_season(2026, SeasonKind.CASH), day=28, month=9)
        monkeypatch.setattr(actions, "cash_game_for", lambda tour: None)
        self.assert_refused(start(org, tour), "В этот день игра этого сезона уже записана.")
        assert cash_games().get() == cash and not cash.results.exists()

    @pytest.mark.parametrize("data", [{}, {"key": ""}, {"key": "garbage"}])
    def test_bad_key(self, org, data):
        tour = finished_tour(*NAMES)
        assert org.post(start_url(tour), data).status_code == 400
        assert not cash_games().exists()

    def test_unknown_game(self, org):
        assert org.post(reverse("live:start_cash", args=[999999]), {}).status_code == 404


class TestWholeEvening:
    def test_prefilled_game_is_an_ordinary_one(self, org):
        tour = finished_tour(*NAMES)
        make_player("Дельта", nickname="Трактор")
        start(org, tour)
        game = cash_games().get()
        who = lambda name: Result.objects.get(game=game, player__name=name)  # noqa: E731

        # Lineup: Альфа goes home, comes back (undo), goes home after all; Дельта joins by search.
        act(org, game, "unseat", result=who("Альфа"), stage="lineup")
        assert lineup(game) == ["Чарли", "Браво"]
        unseated = game.live_actions.get(kind=ActionKind.UNSEAT)
        undone = org.post(reverse("live:undo", args=[game.pk, unseated.pk]), **HTMX)
        assert "Отменено" in undone.text
        assert lineup(game) == NAMES  # back in the same seat
        assert game.live_actions.filter(kind=ActionKind.SEAT, result=who("Альфа")).exists()
        act(org, game, "unseat", result=who("Альфа"), stage="lineup")
        (found,) = org.get(board_url(game), {"q": "трак"}).context["candidates"]
        data = {"key": str(uuid.uuid4()), "player": found.pk, "stage": "lineup"}
        org.post(reverse("live:seat", args=[game.pk]), data, **HTMX)
        assert lineup(game) == ["Чарли", "Браво", "Дельта"]

        # To the collection, back to the lineup, and to the collection again.
        stage = lambda: Game.objects.get(pk=game.pk).live_stage  # noqa: E731
        act(org, game, "stage", **{"from": "lineup", "to": "collect"})
        assert stage() == "collect"
        act(org, game, "stage", **{"from": "collect", "to": "lineup"})
        assert stage() == "lineup" and lineup(game) == ["Чарли", "Браво", "Дельта"]
        act(org, game, "stage", **{"from": "lineup", "to": "collect"})

        collect = org.get(board_url(game)).context["collection"]
        assert (collect.players, collect.unpaid, collect.collected) == (3, 3, 0)
        for name in ("Чарли", "Дельта"):
            answer = act(org, game, "paid-on", result=who(name), row="1")
            assert answer["HX-Reswap"] == "none"
        assert [who(n).entry_paid for n in ("Чарли", "Браво", "Дельта")] == [True, False, True]

        # Play: Браво pays late, Чарли tops up, everyone leaves.
        act(org, game, "stage", **{"from": "collect"})
        assert stage() == "cash"
        act(org, game, "paid-on", result=who("Браво"))
        act(org, game, "topup", result=who("Чарли"))
        for name, chips, paid in (("Чарли", 0, 0), ("Браво", 12000, 120), ("Дельта", 8000, 80)):
            response = org.post(
                reverse("live:exit", args=[game.pk, who(name).pk]),
                {"key": str(uuid.uuid4()), "chips": chips, "paid": paid},
                **HTMX,
            )
            assert response.status_code == 200
        assert act(org, game, "close")["HX-Redirect"] == sheet_url(game)
        assert stage() == ""

        sheet = org.get(sheet_url(game))
        rows = {r.player.name: (r.buyin, r.payout, r.net) for r in sheet.context["results"]}
        assert rows == {"Чарли": (100, 0, -100), "Браво": (50, 120, 70), "Дельта": (50, 80, 30)}
        assert all(who(name).entry_paid for name in rows)
        text = org.get(sheet_url(tour)).text
        assert_no_button(text, tour)
        assert f'href="{sheet_url(game)}"' in text


class TestQueryCounts:
    def count(self, client, game) -> int:
        with CaptureQueriesContext(connection) as queries:
            assert client.get(sheet_url(game)).status_code == 200
        return len(queries)

    def test_organizers_sheet_costs_the_same_for_any_table(self, client, organizer):
        season = make_season(2026, SeasonKind.TOUR)
        small = finished_tour("Альфа", "Браво", season=season, day=21)
        big = finished_tour(*(f"Тестов {n}" for n in range(12)), season=season, day=28)
        anonymous = self.count(client, small)
        assert self.count(client, big) == anonymous
        client.force_login(organizer)
        # The session, the user and the shortcuts, as on every public page; then the group
        # check, the evening's cash game, the finish time and a cash game in progress.
        assert self.count(client, small) == anonymous + 3 + 4
        assert self.count(client, big) == anonymous + 3 + 4
        actions.start_cash_after(big.pk, key(), None)
        assert self.count(client, big) == anonymous + 3 + 2
