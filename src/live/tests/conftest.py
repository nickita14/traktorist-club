import uuid

import pytest
from django.contrib.auth.models import Group, User
from django.utils import timezone

from club.models import Game, SeasonKind
from club.tests.factories import make_game, make_player, make_season
from live import actions


@pytest.fixture
def organizer(db):
    user = User.objects.create_user("test-organizer", is_staff=True)
    user.groups.add(Group.objects.get(name="Organizer"))
    return user


def key() -> uuid.UUID:
    return uuid.uuid4()


def live_game(kind: str, **season_fields) -> Game:
    stage = Game.Stage.REBUYS if kind == SeasonKind.TOUR else Game.Stage.CASH
    season = make_season(2026, kind, **season_fields)
    return make_game(season, day=28, month=9, live_stage=stage, started_at=timezone.now())


def lineup_game(kind: str, **season_fields) -> Game:
    """A game just started: in its lineup, nobody seated yet."""
    season = make_season(2026, kind, **season_fields)
    return make_game(
        season, day=28, month=9, live_stage=Game.Stage.LINEUP, started_at=timezone.now()
    )


def seat(game, *names):
    """Seat invented players through the real action; return their results in order.

    In a game already playing that is a late entry with the entry unpaid.
    """
    results = []
    for name in names:
        player = make_player(name)
        outcome = actions.seat(game.pk, key(), None, player.pk, paid=False)
        results.append(outcome.action.result)
    return results


def finished_tour(*names, season=None, day=28, month=9, location="Гараж") -> Game:
    """A tournament played live to its end through the real actions, every entry paid: the first
    player wins the bank, the others bust in the order given."""
    season = season or make_season(2026, SeasonKind.TOUR, entry_price=100)
    stage = Game.Stage.REBUYS
    game = make_game(
        season, day, month, live_stage=stage, started_at=timezone.now(), location=location
    )
    results = seat(game, *names)
    for result in results:
        actions.set_paid(game.pk, key(), None, result.pk, True)
    actions.advance_stage(game.pk, key(), None, Game.Stage.REBUYS)
    actions.advance_stage(game.pk, key(), None, Game.Stage.ADDON)
    for result in results[1:]:
        actions.eliminate(game.pk, key(), None, result.pk)
    places = [1, *range(len(results), 1, -1)]
    bank = len(results) * season.entry_price
    rows = {
        result.pk: (place, bank if place == 1 else 0)
        for result, place in zip(results, places, strict=True)
    }
    actions.save_results(game.pk, key(), None, rows)
    game.refresh_from_db()
    return game


@pytest.fixture
def tour(db):
    """A live tournament in stage 1 with Альфа, Браво, Чарли seated.

    Entry 100 (not the default 50): the split tests are worked out on a bank of 300.
    """
    game = live_game(SeasonKind.TOUR, entry_price=100)
    return game, seat(game, "Альфа", "Браво", "Чарли")


@pytest.fixture
def cash(db):
    """A live cash game (step 50, 100 chips per lei) with Альфа and Браво seated."""
    game = live_game(SeasonKind.CASH)
    return game, seat(game, "Альфа", "Браво")
