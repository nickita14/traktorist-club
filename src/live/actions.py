"""Everything the live game screens change, as small atomic operations.

Each operation runs in one transaction that first locks the game row, so actions on one game are
serialized: two organizers on two phones cannot interleave, and rule checks (stage, who is still
in) see the state the change applies to. Values change through ``F()`` expressions and subqueries
in the ``UPDATE`` itself, never computed in Python.

Every request carries an idempotency key (see LiveAction). A key that is already logged changes
nothing: the caller gets the logged action back with ``replayed`` set.

Rule violations raise RuleError with a message for the organizer; they are not server errors.
"""

import dataclasses
import datetime
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from django.contrib.admin.models import DELETION, LogEntry
from django.db import IntegrityError, transaction
from django.db.models import F, Max, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from club.formatting import format_money
from club.models import (
    LIVE_STAGES_BY_KIND,
    BlindStructure,
    Game,
    LiveStage,
    Player,
    Result,
    Season,
    SeasonKind,
)
from club.seasons import season_for
from live import clock
from live.models import TIMER_KINDS, ActionKind, BlindTimer, LiveAction, TimerLevel, display_token

# Result fields an action may touch; undo compares and restores all of them.
SNAPSHOT_FIELDS = (
    "buyin",
    "payout",
    "place",
    "chips_out",
    "rebuys",
    "addon",
    "out_order",
    "entry_paid",
)

# The toast shows "отменить" for a few seconds; the server accepts it a little longer, for a
# slow network.
UNDO_WINDOW = datetime.timedelta(minutes=2)


class RuleError(Exception):
    """The action does not fit the game's current state; the message is for the organizer."""


class GameGone(Exception):
    """The game does not exist (any more) or is not live."""


@dataclass(frozen=True)
class Outcome:
    action: LiveAction
    replayed: bool = False
    # An undo that restored only part of the action: what the organizer should know.
    note: str | None = None


@dataclass(frozen=True)
class Change:
    """What an operation did: the logged part of a LiveAction."""

    kind: str
    summary: str
    result_id: int | None = None
    before: dict | None = None
    after: dict | None = None
    # A bust: the place it gave (LiveAction.place).
    place: int | None = None


def _lock(game_pk: int, *, live: bool = True) -> Game:
    """The game with its season, its row locked until the transaction ends."""
    try:
        game = Game.objects.select_for_update(of=("self",)).select_related("season").get(pk=game_pk)
    except Game.DoesNotExist as error:
        raise GameGone from error
    if live and not game.is_live:
        raise GameGone
    return game


def _logged(key: uuid.UUID) -> LiveAction | None:
    return LiveAction.objects.filter(key=key).first()


def perform(
    game_pk: int, key: uuid.UUID, user, operation: Callable[[Game], Change], *, live: bool = True
) -> Outcome:
    """Run ``operation`` on the locked game once per ``key`` and log it."""
    with transaction.atomic():
        try:
            game = _lock(game_pk, live=live)
        except GameGone:
            # The game may be finished by now, but this very request was applied before it.
            existing = _logged(key)
            if existing is not None:
                return Outcome(existing, replayed=True)
            raise
        existing = _logged(key)
        if existing is not None:
            return Outcome(existing, replayed=True)
        return Outcome(_record(game, key, user, operation(game)))


def _record(game: Game, key: uuid.UUID, user, change: Change) -> LiveAction:
    return LiveAction.objects.create(
        key=key,
        game=game,
        result_id=change.result_id,
        kind=change.kind,
        summary=change.summary,
        before=change.before,
        after=change.after,
        place=change.place,
        user=user if user and user.is_authenticated else None,
    )


# Reading and writing one result row.


def _row(game: Game, result_pk: int) -> Result:
    result = Result.objects.filter(game=game, pk=result_pk).select_related("player").first()
    if result is None:
        raise RuleError("Этого игрока нет в игре.")
    return result


def _snapshot(result: Result) -> dict:
    return {field: getattr(result, field) for field in SNAPSHOT_FIELDS}


def _update(result: Result, kind: str, summary: str, **values) -> Change:
    """Apply ``values`` (expressions) to ``result`` and return the change with both snapshots."""
    before = _snapshot(result)
    Result.objects.filter(pk=result.pk).update(**values)
    result.refresh_from_db(fields=SNAPSHOT_FIELDS)
    return Change(kind, summary, result.pk, before, _snapshot(result))


def _next_out_order():
    """1 + the game's highest out_order, computed inside the UPDATE."""
    highest = (
        Result.objects.filter(game=OuterRef("game"))
        .order_by()
        .values("game")
        .annotate(highest=Max("out_order"))
        .values("highest")
    )
    return Coalesce(Subquery(highest), 0) + 1


def _require_stage(game: Game, *stages: str, message: str) -> None:
    if game.live_stage not in stages:
        raise RuleError(message)


def _require_in(result: Result) -> None:
    if result.out_order is not None:
        raise RuleError(f"{result.player.label} уже не в игре.")


def _require_out(result: Result) -> None:
    if result.out_order is None:
        raise RuleError(f"{result.player.label} и так в игре.")


def _require_kind(game: Game, kind: str) -> None:
    if game.season.kind != kind:
        raise RuleError("В этой игре так нельзя.")


# Starting and seating.


def entry_amount(season: Season) -> int:
    """What a seat costs: the tournament entry, or one cash step."""
    return season.entry_price if season.kind == SeasonKind.TOUR else season.cash_step


# The steps before play: who sits down, then who handed over the entry.
PRE_GAME = (LiveStage.LINEUP, LiveStage.COLLECT)


def next_season(kind: str, year: int) -> Season:
    """The season of ``kind`` for ``year``, created like the previous one if missing."""
    return season_for(kind, year)


# ``blinds`` for start_game: the season's default structure.
SEASON_BLINDS = "season"


def start_game(
    key: uuid.UUID,
    user,
    *,
    season: Season | None = None,
    kind: str | None = None,
    date: datetime.date,
    location: str = "",
    blinds: int | str | None = None,
    note: str = "",
) -> Outcome:
    """Create a live game, or return the one this key already created.

    Without ``season``, the season of ``kind`` for the date's year is created if needed. A
    finished game on the same season and date is refused; a live one is resumed. A new game
    starts with its lineup; play starts after the entry collection (change_stage).

    ``blinds`` gives a tournament its blind timer: a BlindStructure pk, SEASON_BLINDS for the
    season's default, or None for no timer. The game gets its own copy, paused at level 1.
    ``note`` ends the summary in the log.
    """
    with transaction.atomic():
        existing = _logged(key)
        if existing is not None:
            return Outcome(existing, replayed=True)
        if season is None:
            season = next_season(kind, date.year)
        if date.year != season.year:
            raise RuleError(f"Дата должна быть в {season.year} году.")
        game = Game.objects.filter(season=season, date=date).first()
        if game is not None and not game.is_live:
            raise RuleError("В этот день игра этого сезона уже записана.")
        if game is None:
            try:
                with transaction.atomic():
                    game = Game.objects.create(
                        season=season,
                        date=date,
                        location=location,
                        live_stage=LiveStage.LINEUP,
                        started_at=timezone.now(),
                    )
            except IntegrityError:
                # The other phone started the same game a moment ago.
                game = Game.objects.get(season=season, date=date)
        structure = _structure(season, blinds)
        if structure is not None and not BlindTimer.objects.filter(game=game).exists():
            _copy_structure(game, structure)
        summary = f"Игра начата: {season}, {date:%d.%m.%Y}{note}"
        return Outcome(_record(game, key, user, Change(ActionKind.START, summary)))


# "Начать кэш" belongs to the tournament's evening, which often runs past midnight: it is
# counted from the moment the results were saved, not by the date.
CASH_START_WINDOW = datetime.timedelta(hours=12)
CASH_START_NOT_FINISHED = "Кэш с тем же составом начинают после завершения турнира."
CASH_START_TOO_LATE = "Кэш с составом турнира начинают в течение 12 часов после его завершения."


def is_played_tour(game: Game) -> bool:
    """A finished tournament that was played live (imported and admin-entered ones have no
    ``started_at``): the only game whose players "Начать кэш" can take."""
    return game.season.kind == SeasonKind.TOUR and not game.is_live and game.started_at is not None


def cash_game_for(tour: Game) -> Game | None:
    """The cash game "Начать кэш" opens instead of starting one, or None when it may start one.

    The cash game of the tournament's date (there is at most one), live or finished, whatever
    the tournament's age. Without one, only within CASH_START_WINDOW of the tournament's logged
    finish: any cash game in progress, else None. RuleError when there is nothing to open and
    nothing may be started.
    """
    if not is_played_tour(tour):
        raise RuleError(CASH_START_NOT_FINISHED)
    games = Game.objects.select_related("season").filter(season__kind=SeasonKind.CASH)
    evening = games.filter(date=tour.date).first()
    if evening is not None:
        return evening
    finishes = tour.live_actions.filter(kind=ActionKind.FINISH)
    finished_at = finishes.aggregate(latest=Max("created_at"))["latest"]
    if finished_at is None or timezone.now() - finished_at > CASH_START_WINDOW:
        raise RuleError(CASH_START_TOO_LATE)
    return games.live().order_by("-started_at", "-pk").first()


def start_cash_after(tour_pk: int, key: uuid.UUID, user) -> Game:
    """Start a cash game on the tournament's date with everyone who played it, busted or not,
    in their seating order; or return the cash game there already is. cash_game_for
    decides, and refuses a tournament finished too long ago.

    The game is in its lineup, like any new one: each player is an ordinary logged SEAT with the
    entry unpaid. The tournament's row is locked, so two phones start one game.
    """
    with transaction.atomic():
        tour = _lock(tour_pk, live=False)
        existing = cash_game_for(tour)
        if existing is not None:
            return existing
        start = start_game(
            key,
            user,
            kind=SeasonKind.CASH,
            date=tour.date,
            location=tour.location,
            note=" · состав турнира",
        ).action
        game = _lock(start.game_id)
        if game.live_actions.exclude(pk=start.pk).exists():
            # The start form on another phone created it a moment ago: its lineup is theirs.
            return game
        for result in tour.results.select_related("player").order_by("pk"):
            _record(game, uuid.uuid4(), user, _seat(game, result.player, None))
        return game


STAGE_CHANGED = "Пока вы смотрели, этап сменился."
LATE_ENTRY_UNPAID_UNKNOWN = "Укажите, внёс ли игрок деньги за вход."


def _require_seen_stage(game: Game, stage: str | None) -> None:
    """``stage`` is the stage the form was rendered in (like ``from_stage`` and ``place``): a
    control left on a screen from an earlier stage must not act in the new one."""
    if stage is not None and stage != game.live_stage:
        raise RuleError(STAGE_CHANGED)


def seat(
    game_pk: int,
    key: uuid.UUID,
    user,
    player_pk: int,
    *,
    paid: bool | None = None,
    stage: str | None = None,
) -> Outcome:
    """Seat an existing player with the entry price (tour) or one cash step.

    In the lineup nobody has paid yet (the collection step marks it), so ``paid`` is ignored. A
    late entry (after the start) must say whether the entry is in the cash box: ``paid`` True or
    False, never left out. ``stage``: see _require_seen_stage.
    """

    def operation(game: Game) -> Change:
        _require_seen_stage(game, stage)
        player = Player.objects.filter(pk=player_pk).first()
        if player is None:
            raise RuleError("Такого игрока нет.")
        return _seat(game, player, paid)

    return perform(game_pk, key, user, operation)


def seat_new(
    game_pk: int,
    key: uuid.UUID,
    user,
    name: str,
    nickname: str,
    *,
    paid: bool | None = None,
    stage: str | None = None,
) -> Outcome:
    """Create a player (validated like the admin form) and seat them in one action."""

    def operation(game: Game) -> Change:
        _require_seen_stage(game, stage)
        player = Player(name=name, nickname=nickname)
        player.full_clean()  # ValidationError goes back to the form
        player.save()
        return _seat(game, player, paid)

    return perform(game_pk, key, user, operation)


def can_seat(game: Game) -> bool:
    """New players sit down in the lineup, and later while a tournament's rebuys are open or at
    any time of a cash game. Not during the collection: the lineup is confirmed there."""
    return game.live_stage in (LiveStage.LINEUP, LiveStage.REBUYS, LiveStage.CASH)


def _seat(game: Game, player: Player, paid: bool | None) -> Change:
    season = game.season
    if not can_seat(game):
        if game.live_stage == LiveStage.COLLECT:
            raise RuleError("Состав уже утверждён: вернитесь к составу, чтобы добавить игрока.")
        raise RuleError("Новых игроков можно сажать только на этапе 1.")
    lineup = game.live_stage == LiveStage.LINEUP
    if Result.objects.filter(game=game, player=player).exists():
        raise RuleError(f"{player.label} уже за столом.")
    if not lineup and paid is None:
        raise RuleError(LATE_ENTRY_UNPAID_UNKNOWN)
    fields = {"buyin": entry_amount(season), "entry_paid": bool(paid) and not lineup}
    if season.kind == SeasonKind.TOUR:
        fields |= {"rebuys": 0, "addon": False}
    result = Result.objects.create(game=game, player=player, **fields)
    summary = f"За стол: {player.label}, {fields['buyin']}"
    if not lineup:
        summary += " · внёс" if paid else " · не сдал"
    # The player in the snapshot lets undoing an earlier unseat of them see it was superseded.
    after = _snapshot(result) | {"player_id": player.pk}
    return Change(ActionKind.SEAT, summary, result.pk, None, after)


def unseat_allowed(result: Result, game: Game) -> bool:
    """Whether a seated player can be taken off the list as if they never sat down.

    In the lineup anyone can. During the collection nobody: the lineup is confirmed (go back to
    it). From the start on only a player nothing has happened to yet: no rebuy or add-on, still
    in, nothing paid out, no chips counted, and the single entry as the buy-in.
    """
    if game.live_stage == LiveStage.LINEUP:
        return True
    if game.live_stage == LiveStage.COLLECT:
        return False
    return (
        not result.rebuys
        and not result.addon
        and result.out_order is None
        and result.payout == 0
        and result.chips_out is None
        and result.buyin == entry_amount(game.season)
    )


def unseat(
    game_pk: int, key: uuid.UUID, user, result_pk: int, *, stage: str | None = None
) -> Outcome:
    """Remove a player who never played: the row is deleted, nothing is left behind.

    The snapshot keeps the row and the actions that pointed at it (deleting the row clears
    their link), so undo puts both back exactly. ``stage``: see _require_seen_stage.
    """

    def operation(game: Game) -> Change:
        _require_seen_stage(game, stage)
        if game.live_stage == LiveStage.COLLECT:
            raise RuleError("Состав утверждён: вернитесь к составу, чтобы убрать игрока.")
        result = _row(game, result_pk)
        if not unseat_allowed(result, game):
            raise RuleError(f"{result.player.label} уже в игре: убрать нельзя.")
        before = {"id": result.pk, "player_id": result.player_id} | _snapshot(result)
        before["action_ids"] = list(
            LiveAction.objects.filter(result=result).order_by("pk").values_list("pk", flat=True)
        )
        result.delete()
        return Change(ActionKind.UNSEAT, f"Убран из состава: {result.player.label}", before=before)

    return perform(game_pk, key, user, operation)


def set_paid(game_pk: int, key: uuid.UUID, user, result_pk: int, paid: bool) -> Outcome:
    """Mark the entry as handed over, or clear the mark. Only the mark: the buy-in is recorded
    at seating either way. The target state is explicit, so a stale screen cannot flip it."""

    def operation(game: Game) -> Change:
        result = _row(game, result_pk)
        label = result.player.label
        if result.entry_paid == paid:
            raise RuleError(f"У {label} вход уже {'принят' if paid else 'не отмечен'}.")
        amount = entry_amount(game.season)
        if paid:
            return _update(
                result, ActionKind.PAID_ON, f"Вход принят: {label}, {amount}", entry_paid=True
            )
        return _update(result, ActionKind.PAID_OFF, f"Вход не сдан: {label}", entry_paid=False)

    return perform(game_pk, key, user, operation)


# Tournament.


def rebuy(game_pk: int, key: uuid.UUID, user, result_pk: int) -> Outcome:
    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.TOUR)
        _require_stage(game, LiveStage.REBUYS, message="Ребаи закрыты.")
        result = _row(game, result_pk)
        _require_in(result)
        price = game.season.rebuy_price
        return _update(
            result,
            ActionKind.REBUY,
            f"Ребай: {result.player.label} +{price}",
            buyin=F("buyin") + price,
            rebuys=Coalesce(F("rebuys"), 0) + 1,
        )

    return perform(game_pk, key, user, operation)


def set_addon(game_pk: int, key: uuid.UUID, user, result_pk: int, on: bool) -> Outcome:
    """Mark or unmark the add-on. The target state is explicit, so a stale screen cannot flip it
    the wrong way."""

    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.TOUR)
        _require_stage(game, LiveStage.ADDON, message="Аддон берут только в перерыве.")
        result = _row(game, result_pk)
        _require_in(result)
        label = result.player.label
        price = game.season.addon_price
        if bool(result.addon) == on:
            raise RuleError(f"У {label} аддон уже {'отмечен' if on else 'снят'}.")
        if on:
            return _update(
                result,
                ActionKind.ADDON_ON,
                f"Аддон: {label} +{price}",
                buyin=F("buyin") + price,
                addon=True,
            )
        return _update(
            result,
            ActionKind.ADDON_OFF,
            f"Аддон снят: {label} −{price}",
            buyin=F("buyin") - price,
            addon=False,
        )

    return perform(game_pk, key, user, operation)


def eliminate(
    game_pk: int, key: uuid.UUID, user, result_pk: int, place: int | None = None
) -> Outcome:
    """A tournament player busts. ``place`` is the place the organizer was shown: if someone
    else busted in between, the place would differ, so the tap is refused."""

    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.TOUR)
        _require_stage(
            game, LiveStage.REBUYS, LiveStage.FINAL, message="В перерыве никто не выбывает."
        )
        result = _row(game, result_pk)
        _require_in(result)
        in_game = game.results.filter(out_order__isnull=True).count()
        if in_game <= 1:
            raise RuleError(f"{result.player.label} остался один: это победитель.")
        if place is not None and place != in_game:
            raise RuleError("Пока вы подтверждали, выбыл кто-то ещё: проверьте место.")
        change = _update(
            result,
            ActionKind.ELIMINATE,
            f"Выбыл: {result.player.label}",
            out_order=_next_out_order(),
        )
        change = dataclasses.replace(change, place=in_game)
        if in_game == 2:
            change = _pause_for_the_winner(game, change)
        return change

    return perform(game_pk, key, user, operation)


WINNER_PAUSE = "Таймер на паузе: победитель определён."


def _pause_for_the_winner(game: Game, change: Change) -> Change:
    """The bust left one player: a running timer stops, in the same action. Its snapshots go
    under ``"timer"``; undoing the bust restores the player only (see _undo_change)."""
    timer = BlindTimer.objects.filter(game=game).first()
    if timer is None or timer.paused_at is not None:
        return change
    now = timezone.now()
    before = _timer_snapshot(timer)
    BlindTimer.objects.filter(pk=timer.pk).update(**_pause_values(_clock(timer, now), now))
    timer.refresh_from_db(fields=TIMER_FIELDS)
    return dataclasses.replace(
        change,
        summary=f"{change.summary}. {WINNER_PAUSE}",
        before=change.before | {"timer": before},
        after=change.after | {"timer": _timer_snapshot(timer)},
    )


def restore(game_pk: int, key: uuid.UUID, user, result_pk: int) -> Outcome:
    """Bring an eliminated player back (a wrong tap)."""

    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.TOUR)
        result = _row(game, result_pk)
        _require_out(result)
        return _update(
            result,
            ActionKind.RESTORE,
            f"Вернули в игру: {result.player.label}",
            out_order=None,
        )

    return perform(game_pk, key, user, operation)


# Every stage change there is: (from, to) -> summary. The first step from a stage is its
# forward step. Starting play also restarts the game's clock (see change_stage).
STAGE_CHANGES = {
    (LiveStage.LINEUP, LiveStage.COLLECT): "Состав верен, сбор входа",
    (LiveStage.COLLECT, LiveStage.LINEUP): "Назад к составу",
    (LiveStage.COLLECT, LiveStage.REBUYS): "Игра начата",
    (LiveStage.COLLECT, LiveStage.CASH): "Игра начата",
    (LiveStage.REBUYS, LiveStage.ADDON): "Ребаи закрыты, перерыв на аддон",
    (LiveStage.ADDON, LiveStage.FINAL): "Начат финальный этап",
}

# The forward step of a stage where it does not depend on the season kind.
NEXT_STAGE = {
    LiveStage.LINEUP: LiveStage.COLLECT,
    LiveStage.REBUYS: LiveStage.ADDON,
    LiveStage.ADDON: LiveStage.FINAL,
}

MIN_PLAYERS = 2


def play_stage(season: Season) -> str:
    """The stage play starts with."""
    return LiveStage.REBUYS if season.kind == SeasonKind.TOUR else LiveStage.CASH


def advance_stage(
    game_pk: int, key: uuid.UUID, user, from_stage: str, to_stage: str | None = None
) -> Outcome:
    """Move a game to another stage. ``from_stage`` is what the organizer saw, so a second phone
    pressing the same button does not skip a stage. Without ``to_stage``, the forward step
    (from the collection: play)."""

    def operation(game: Game) -> Change:
        if game.live_stage != from_stage:
            raise RuleError("Этап уже сменился.")
        target = to_stage
        if target is None:
            target = (
                play_stage(game.season)
                if from_stage == LiveStage.COLLECT
                else NEXT_STAGE.get(from_stage)
            )
        summary = STAGE_CHANGES.get((from_stage, target))
        if summary is None or target not in LIVE_STAGES_BY_KIND[game.season.kind]:
            raise RuleError("Такой смены этапа нет.")
        if target == LiveStage.COLLECT and game.results.count() < MIN_PLAYERS:
            raise RuleError(f"Для игры нужно хотя бы {MIN_PLAYERS} игрока.")
        before = {"live_stage": from_stage}
        after = {"live_stage": target}
        if from_stage == LiveStage.COLLECT and target == play_stage(game.season):
            # The game clock ("идёт 1:17") counts play, not the lineup and the collection.
            before["started_at"] = game.started_at.isoformat()
            after["started_at"] = timezone.now().isoformat()
        Game.objects.filter(pk=game.pk).update(**after)
        if (from_stage, target) == (LiveStage.ADDON, LiveStage.FINAL):
            moved = _leave_addon_break(game)
            if moved is not None:
                row, before["timer"], after["timer"] = moved
                summary = f"{summary}, таймер: {_row_name(row)}"
        return Change(ActionKind.STAGE, summary, before=before, after=after)

    return perform(game_pk, key, user, operation)


def _leave_addon_break(game: Game) -> tuple[clock.Row, dict, dict] | None:
    """The final stage starts after the add-on: a timer still on the add-on break moves to the
    next row, starting now (a paused timer stays paused, as with "УР. ▶"). Returns the new row
    and the timer's snapshots, or None when the timer is elsewhere (or there is none)."""
    timer = BlindTimer.objects.filter(game=game).first()
    if timer is None:
        return None
    now = timezone.now()
    current = _clock(timer, now)
    index = current.index + 1
    if not current.at_addon_break or index >= len(current.rows):
        return None
    row = current.rows[index]
    before = _timer_snapshot(timer)
    BlindTimer.objects.filter(pk=timer.pk).update(
        position=row.position, started_at=timer.paused_at or now
    )
    timer.refresh_from_db(fields=TIMER_FIELDS)
    return row, before, _timer_snapshot(timer)


def save_results(
    game_pk: int, key: uuid.UUID, user, rows: Mapping[int, tuple[int | None, int]]
) -> Outcome:
    """Store place and payout per result (``rows``: result pk -> (place, payout)) and finish the
    tournament. Saving is allowed whether or not the balance matches."""

    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.TOUR)
        _require_stage(game, LiveStage.FINAL, message="Результаты вносят после финального этапа.")
        results = {result.pk: result for result in game.results.all()}
        if set(rows) != set(results):
            raise RuleError("Список игроков изменился, откройте результаты заново.")
        for pk, (place, payout) in rows.items():
            results[pk].place, results[pk].payout = place, payout
        Result.objects.bulk_update(results.values(), ["place", "payout"])
        Game.objects.filter(pk=game.pk).update(live_stage="")
        return Change(ActionKind.FINISH, f"Турнир завершён: {game}")

    return perform(game_pk, key, user, operation)


# Cash.

# The largest value of Result.chips_out, a 32-bit column.
MAX_CHIPS_OUT = 2_147_483_647


def top_up(game_pk: int, key: uuid.UUID, user, result_pk: int) -> Outcome:
    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.CASH)
        result = _row(game, result_pk)
        _require_in(result)
        step = game.season.cash_step
        return _update(
            result,
            ActionKind.TOPUP,
            f"Докупка: {result.player.label} +{step}",
            buyin=F("buyin") + step,
        )

    return perform(game_pk, key, user, operation)


def cash_exit(
    game_pk: int, key: uuid.UUID, user, result_pk: int, chips: int | None, paid: int
) -> Outcome:
    """A player leaves the cash table with ``chips`` and is paid ``paid`` lei.

    ``chips`` is None when the organizer entered only the money: the stack is then worth exactly
    what was paid, at the season's rate. A given stack is stored as it is: worth more (the rest
    stays on the table) or less (rounded in the player's favor; the sheet only warns).

    A player who comes back and leaves again adds to chips_out and payout, so chip value minus
    payout (what was left on the table) and the net stay right.
    """

    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.CASH)
        result = _row(game, result_pk)
        _require_in(result)
        stack = paid * game.season.chips_per_lei if chips is None else chips
        if (result.chips_out or 0) + stack > MAX_CHIPS_OUT:
            raise RuleError("Слишком много фишек: проверьте числа.")
        return _update(
            result,
            ActionKind.EXIT,
            f"Выход: {result.player.label}, выдано {paid}",
            chips_out=Coalesce(F("chips_out"), 0) + stack,
            payout=F("payout") + paid,
            out_order=_next_out_order(),
        )

    return perform(game_pk, key, user, operation)


def cash_return(game_pk: int, key: uuid.UUID, user, result_pk: int) -> Outcome:
    """A player who left sits down again with one cash step."""

    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.CASH)
        result = _row(game, result_pk)
        _require_out(result)
        step = game.season.cash_step
        return _update(
            result,
            ActionKind.RETURN,
            f"Вернулся: {result.player.label} +{step}",
            buyin=F("buyin") + step,
            out_order=None,
        )

    return perform(game_pk, key, user, operation)


def close_cash(game_pk: int, key: uuid.UUID, user) -> Outcome:
    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.CASH)
        if not game.results.exists():
            raise RuleError("За столом никого не было: игру можно только отменить.")
        if game.results.filter(out_order__isnull=True).exists():
            raise RuleError("Не все вышли из-за стола.")
        Game.objects.filter(pk=game.pk).update(live_stage="")
        return Change(ActionKind.FINISH, f"Вечер закрыт: {game}")

    return perform(game_pk, key, user, operation)


# Any game.


def cancel_game(game_pk: int, user) -> None:
    """Delete a live game started by mistake: before play starts (the lineup and the collection,
    whoever is seated), or later while nobody is seated.

    The game's action log goes with it, so the deletion is recorded like an admin deletion: a
    LogEntry with the game and the user. Idempotent by nature: a repeated request finds no game
    and raises GameGone.
    """
    with transaction.atomic():
        game = _lock(game_pk)
        if game.live_stage not in PRE_GAME and game.results.exists():
            raise RuleError("Игроки уже за столом: такую игру отменить нельзя.")
        LogEntry.objects.log_actions(
            user.pk,
            [game],
            DELETION,
            change_message="Отменена на экране живой игры.",
            single_object=True,
        )
        game.delete()


# Blind timer.


def _structure(season: Season, blinds: int | str | None) -> BlindStructure | None:
    if season.kind != SeasonKind.TOUR or blinds is None:
        return None
    if blinds == SEASON_BLINDS:
        return season.default_blinds
    structure = BlindStructure.objects.filter(pk=blinds).first()
    if structure is None:
        raise RuleError("Такой структуры блайндов нет.")
    return structure


def _copy_structure(game: Game, structure: BlindStructure) -> BlindTimer:
    """The game's own copy of ``structure``, paused at its first row until "ПУСК"."""
    levels = list(structure.levels.all())
    if not any(level.big_blind is not None for level in levels):
        raise RuleError(f"В структуре «{structure.name}» нет уровней.")
    now = timezone.now()
    timer = BlindTimer.objects.create(
        game=game, structure_name=structure.name, position=1, started_at=now, paused_at=now
    )
    fields = ("small_blind", "big_blind", "ante", "minutes", "label", "addon_break")
    TimerLevel.objects.bulk_create(
        TimerLevel(timer=timer, position=number, **{f: getattr(level, f) for f in fields})
        for number, level in enumerate(levels, start=1)
    )
    return timer


def start_timer(game_pk: int, key: uuid.UUID, user, structure_pk: int) -> Outcome:
    """Give a tournament started without a timer its copy of a structure."""

    def operation(game: Game) -> Change:
        _require_kind(game, SeasonKind.TOUR)
        if BlindTimer.objects.filter(game=game).exists():
            raise RuleError("У игры уже есть таймер.")
        structure = _structure(game.season, structure_pk)
        timer = _copy_structure(game, structure)
        return Change(ActionKind.TIMER, f"Таймер: {timer.structure_name}")

    return perform(game_pk, key, user, operation)


# Timer fields an action may change; undo compares and restores them.
TIMER_FIELDS = ("position", "started_at", "paused_at")


def _timer_snapshot(timer: BlindTimer) -> dict:
    return {
        "position": timer.position,
        "started_at": timer.started_at.isoformat(),
        "paused_at": timer.paused_at.isoformat() if timer.paused_at else None,
    }


def _timer(game: Game) -> BlindTimer:
    timer = BlindTimer.objects.filter(game=game).first()
    if timer is None:
        raise RuleError("У этой игры нет таймера.")
    return timer


def _clock(timer: BlindTimer, now: datetime.datetime) -> clock.Clock:
    rows = clock.rows_of(timer.levels.all())
    return clock.clock_at(rows, timer.position, timer.started_at, timer.paused_at, now)


def _row_name(row: clock.Row) -> str:
    if row.is_break:
        return row.label
    return f"уровень {row.number} · {row.small_blind} / {row.big_blind}"


def _set_timer(timer: BlindTimer, kind: str, summary: str, **values) -> Change:
    before = _timer_snapshot(timer)
    BlindTimer.objects.filter(pk=timer.pk).update(**values)
    timer.refresh_from_db(fields=TIMER_FIELDS)
    return Change(kind, summary, before=before, after=_timer_snapshot(timer))


def _pause_values(current: clock.Clock, now: datetime.datetime) -> dict:
    """The timer fields that stop a running clock (``current``) at ``now``, frozen as it is."""
    position, started_at = clock.settled(current, None, now)
    return {"position": position, "started_at": started_at, "paused_at": now}


def set_paused(game_pk: int, key: uuid.UUID, user, paused: bool) -> Outcome:
    """Pause or run the clock. The target state is explicit, so a stale screen cannot flip it the
    wrong way."""

    def operation(game: Game) -> Change:
        timer = _timer(game)
        now = timezone.now()
        current = _clock(timer, now)
        if current.paused == paused:
            raise RuleError("Таймер уже на паузе." if paused else "Таймер уже идёт.")
        if paused:
            return _set_timer(
                timer,
                ActionKind.PAUSE,
                f"Таймер: пауза, {_row_name(current.current)}",
                **_pause_values(current, now),
            )
        position, started_at = clock.settled(current, timer.paused_at, now)
        first = position == 1 and started_at == timer.paused_at
        return _set_timer(
            timer,
            ActionKind.RESUME,
            "Таймер запущен" if first else f"Таймер: продолжен, {_row_name(current.current)}",
            position=position,
            started_at=started_at + (now - timer.paused_at),
            paused_at=None,
        )

    return perform(game_pk, key, user, operation)


def step_level(game_pk: int, key: uuid.UUID, user, from_position: int, step: int) -> Outcome:
    """Next (``step`` 1) or previous (-1) row, from the row the organizer saw: two devices
    pressing at once do not skip two levels. The new row starts from its full time."""

    def operation(game: Game) -> Change:
        timer = _timer(game)
        now = timezone.now()
        current = _clock(timer, now)
        if current.current.position != from_position:
            raise RuleError("Уровень уже сменился.")
        index = current.index + step
        if not 0 <= index < len(current.rows):
            raise RuleError("Это последний уровень." if step > 0 else "Это первый уровень.")
        row = current.rows[index]
        return _set_timer(
            timer,
            ActionKind.LEVEL_NEXT if step > 0 else ActionKind.LEVEL_PREV,
            f"Таймер: {_row_name(row)}",
            position=row.position,
            started_at=timer.paused_at or now,
        )

    return perform(game_pk, key, user, operation)


def add_minute(game_pk: int, key: uuid.UUID, user) -> Outcome:
    def operation(game: Game) -> Change:
        timer = _timer(game)
        now = timezone.now()
        position, started_at = clock.settled(_clock(timer, now), timer.paused_at, now)
        return _set_timer(
            timer,
            ActionKind.PLUS_MINUTE,
            "Таймер: +1 минута",
            position=position,
            started_at=started_at + datetime.timedelta(minutes=1),
        )

    return perform(game_pk, key, user, operation)


# Editing a game's levels. Played rows are locked; the current row's minutes cannot drop below
# the time it has run, and its blinds can be fixed only while paused or in its first minute.

LEVEL_FIELDS = ("small_blind", "big_blind", "ante", "minutes", "label", "addon_break")
MAX_MINUTES = 240
# A sane ceiling for a blind, far above any real structure and below the column's limit.
MAX_BLIND = 1_000_000


def _level_snapshot(level: TimerLevel) -> dict:
    return {"position": level.position} | {field: getattr(level, field) for field in LEVEL_FIELDS}


def _check_minutes(current: clock.Clock, row: clock.Row, minutes: int) -> None:
    if not 1 <= minutes <= MAX_MINUTES:
        raise RuleError(f"Минуты: от 1 до {MAX_MINUTES}.")
    if current.played(row):
        raise RuleError(f"{_row_name(row).capitalize()} уже сыгран: его не меняют.")
    if row == current.current and datetime.timedelta(minutes=minutes) <= current.elapsed:
        played = int(current.elapsed.total_seconds()) // 60
        raise RuleError(f"Уровень идёт уже {played} мин: сделайте больше.")


def _check_blinds(small: int, big: int, ante: int) -> None:
    if not 1 <= small <= big:
        raise RuleError("Блайнды: малый от 1 и не больше большого.")
    if big > MAX_BLIND:
        raise RuleError(f"Блайнды: не больше {format_money(MAX_BLIND)}.")
    if ante < 0:
        raise RuleError("Анте: от 0.")


def edit_level(
    game_pk: int,
    key: uuid.UUID,
    user,
    position: int,
    *,
    minutes: int,
    small: int | None = None,
    big: int | None = None,
    ante: int | None = None,
) -> Outcome:
    """Set a row's minutes and, for a level, its blinds and ante (``ante=None`` keeps the
    level's own: the phone editor has no ante field)."""

    def operation(game: Game) -> Change:
        timer = _timer(game)
        current = _clock(timer, timezone.now())
        level = TimerLevel.objects.filter(timer=timer, position=position).first()
        if level is None:
            raise RuleError("Такого уровня нет.")
        row = next(row for row in current.rows if row.position == position)
        _check_minutes(current, row, minutes)
        values = {"minutes": minutes}
        if not row.is_break and None not in (small, big):
            new_ante = row.ante if ante is None else ante
            _check_blinds(small, big, new_ante)
            values |= {"small_blind": small, "big_blind": big, "ante": new_ante}
            changed = (small, big, new_ante) != (row.small_blind, row.big_blind, row.ante)
            if changed and row == current.current and not current.fix_blinds_open:
                raise RuleError(
                    "Блайнды идущего уровня правят только на паузе или в первую минуту."
                )
        before = _level_snapshot(level)
        TimerLevel.objects.filter(pk=level.pk).update(**values)
        level.refresh_from_db()
        if row.is_break:
            summary = f"Таймер: {row.label}, {minutes} мин"
        else:
            blinds = f"{level.small_blind} / {level.big_blind}"
            with_ante = f", анте {level.ante}" if level.ante else ""
            summary = f"Таймер: уровень {row.number} · {blinds}{with_ante}, {minutes} мин"
        return Change(ActionKind.LEVEL_EDIT, summary, before=before, after=_level_snapshot(level))

    return perform(game_pk, key, user, operation)


def bulk_minutes(game_pk: int, key: uuid.UUID, user, from_number: int, minutes: int) -> Outcome:
    """ "С уровня N и дальше по M мин": every level numbered N or later (breaks keep theirs)."""

    def operation(game: Game) -> Change:
        timer = _timer(game)
        current = _clock(timer, timezone.now())
        rows = [row for row in current.rows if row.number is not None and row.number >= from_number]
        if not rows:
            raise RuleError(f"Уровня {from_number} нет.")
        for row in rows:
            _check_minutes(current, row, minutes)
        levels = TimerLevel.objects.filter(timer=timer, position__in=[row.position for row in rows])
        before = dict(levels.values_list("position", "minutes"))
        levels.update(minutes=minutes)
        return Change(
            ActionKind.BULK_MINUTES,
            f"Таймер: с уровня {from_number} по {minutes} мин",
            before={"minutes": before},
            after={"minutes": dict.fromkeys(before, minutes)},
        )

    return perform(game_pk, key, user, operation)


def _append(
    game_pk: int,
    key: uuid.UUID,
    user,
    fields: dict,
    summary: Callable[[clock.Clock], str],
    check: Callable[[clock.Clock], None] = lambda current: None,
) -> Outcome:
    """A row after the last one. If the clock had run out, the new row starts now.

    ``check`` and ``summary`` get the clock before the change.
    """

    def operation(game: Game) -> Change:
        timer = _timer(game)
        now = timezone.now()
        current = _clock(timer, now)
        if not 1 <= fields["minutes"] <= MAX_MINUTES:
            raise RuleError(f"Минуты: от 1 до {MAX_MINUTES}.")
        check(current)
        if current.finished:
            position, started_at = clock.settled(current, timer.paused_at, now)
            BlindTimer.objects.filter(pk=timer.pk).update(position=position, started_at=started_at)
        row = TimerLevel.objects.create(
            timer=timer, position=current.rows[-1].position + 1, **fields
        )
        return Change(ActionKind.LEVEL_ADD, summary(current), after=_level_snapshot(row))

    return perform(game_pk, key, user, operation)


def add_level(
    game_pk: int, key: uuid.UUID, user, *, small: int, big: int, ante: int, minutes: int
) -> Outcome:
    """A level after the last row."""
    _check_blinds(small, big, ante)
    fields = {"small_blind": small, "big_blind": big, "ante": ante, "minutes": minutes}
    return _append(
        game_pk,
        key,
        user,
        fields,
        lambda current: f"Таймер: добавлен уровень {current.level_count + 1} · {small} / {big}",
    )


def add_break(
    game_pk: int, key: uuid.UUID, user, *, label: str, minutes: int, addon: bool = False
) -> Outcome:
    """A break after the last row; ``addon`` makes it the add-on break (one per game)."""
    label = label.strip()
    if not label:
        raise RuleError("Укажите название перерыва, например «Перерыв · аддон».")
    if len(label) > TimerLevel._meta.get_field("label").max_length:
        raise RuleError("Название перерыва слишком длинное.")

    def check(current: clock.Clock) -> None:
        if addon and current.addon_row is not None:
            raise RuleError(f"Перерыв на аддон уже есть: «{current.addon_row.label}».")

    fields = {"label": label, "minutes": minutes, "addon_break": addon}
    return _append(
        game_pk,
        key,
        user,
        fields,
        lambda current: f"Таймер: добавлен перерыв «{label}», {minutes} мин",
        check,
    )


def reset_link(game_pk: int, key: uuid.UUID, user) -> Outcome:
    """A new secret link to the display; the old one stops working."""

    def operation(game: Game) -> Change:
        timer = _timer(game)
        BlindTimer.objects.filter(pk=timer.pk).update(display_token=display_token())
        return Change(ActionKind.LINK, "Табло: новая ссылка, старая больше не работает")

    return perform(game_pk, key, user, operation)


def undo(action_pk: int, user) -> Outcome:
    """Restore what ``action_pk`` changed, if nothing touched it since.

    Idempotent: undoing an undone action changes nothing. A result row is restored only while it
    still holds the action's ``after`` values; a stage change only while it is the game's latest
    action.
    """
    with transaction.atomic():
        action = LiveAction.objects.filter(pk=action_pk).first()
        if action is None or action.game_id is None:
            raise GameGone
        game = _lock(action.game_id)
        action.refresh_from_db()
        if action.undone_at is not None:
            return Outcome(action, replayed=True)
        if not action.undoable:
            raise RuleError("Это действие не отменяется.")
        if timezone.now() - action.created_at > UNDO_WINDOW:
            raise RuleError("Отменить уже нельзя: прошло слишком много времени.")
        note = _undo_change(game, action)
        action.undone_at = timezone.now()
        action.save(update_fields=["undone_at"])
        return Outcome(action, note=note)


CHANGED_SINCE = "Отменить нельзя: после этого запись уже изменили."
TIMER_LEFT = "Этап вернули, таймер оставили как есть."
# Undoing the bust that paused the timer for the winner: the player comes back, the timer stays
# as it is (paused, unless the organizer ran it since).
PAUSE_KEPT = "Игрока вернули. Таймер на паузе: запустите его."
PLAYER_BACK = "Игрока вернули."


def _superseded(game: Game, action: LiveAction) -> bool:
    """Whether the player of an unseat was seated or unseated again afterwards (and that was not
    undone): putting the old row back would then undo more than this action. Older SEAT
    snapshots have no player and never match."""
    player_id = action.before.get("player_id")
    later = game.live_actions.filter(pk__gt=action.pk, undone_at__isnull=True)
    return later.filter(
        Q(kind=ActionKind.SEAT, after__player_id=player_id)
        | Q(kind=ActionKind.UNSEAT, before__player_id=player_id)
    ).exists()


def _reseat(game: Game, before: dict) -> int:
    """Put an unseated row back with its pk and values, and relink its actions."""
    fields = {field: before[field] for field in SNAPSHOT_FIELDS if field in before}
    try:
        with transaction.atomic():
            Result.objects.create(
                pk=before["id"], game=game, player_id=before["player_id"], **fields
            )
    except IntegrityError:
        return 0  # the player was seated again meanwhile
    LiveAction.objects.filter(pk__in=before["action_ids"]).update(result_id=before["id"])
    return 1


def _undo_stage_timer(game: Game, action: LiveAction) -> str | None:
    """The timer part of a stage change that left the add-on break: restored while no timer
    action came after it (and was not undone), else left as it is, and the organizer is told.
    The stage itself is always restored: there is no other way back from the final stage."""
    later = game.live_actions.filter(
        pk__gt=action.pk, undone_at__isnull=True, kind__in=TIMER_KINDS
    ).exists()
    if not later:
        restored = BlindTimer.objects.filter(game=game, **action.after["timer"]).update(
            **action.before["timer"]
        )
        if restored:
            return None
    return TIMER_LEFT


def _undo_change(game: Game, action: LiveAction) -> str | None:
    """Restore ``action``; returns a note when only part of it could be restored."""
    if action.kind == ActionKind.STAGE:
        # Timer presses in between do not touch the stage.
        latest = (
            game.live_actions.filter(undone_at__isnull=True)
            .exclude(kind__in=TIMER_KINDS)
            .order_by("-pk")
            .first()
        )
        if latest != action:
            raise RuleError(CHANGED_SINCE)
        before = {field: value for field, value in action.before.items() if field != "timer"}
        after = {field: value for field, value in action.after.items() if field != "timer"}
        changed = Game.objects.filter(pk=game.pk, **after).update(**before)
        if changed and "timer" in action.before:
            return _undo_stage_timer(game, action)
    elif action.kind in TIMER_KINDS:
        changed = BlindTimer.objects.filter(game=game, **action.after).update(**action.before)
    elif action.kind == ActionKind.SEAT:
        changed, _ = Result.objects.filter(pk=action.result_id, **action.after).delete()
    elif action.kind == ActionKind.UNSEAT:
        changed = 0 if _superseded(game, action) else _reseat(game, action.before)
    else:
        # A bust that paused the timer for the winner: only the result is restored.
        before = {field: value for field, value in action.before.items() if field != "timer"}
        after = {field: value for field, value in action.after.items() if field != "timer"}
        try:
            with transaction.atomic():
                changed = Result.objects.filter(pk=action.result_id, **after).update(**before)
        except IntegrityError:
            changed = 0  # the old out_order was taken by someone else meanwhile
        if changed and "timer" in action.before:
            paused = BlindTimer.objects.filter(game=game, paused_at__isnull=False).exists()
            return PAUSE_KEPT if paused else PLAYER_BACK
    if not changed:
        raise RuleError(CHANGED_SINCE)
    return None
