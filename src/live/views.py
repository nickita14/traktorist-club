"""Live game screens for organizers at the table. Thin views over live.actions.

Pages render in full on a normal request. With htmx, a mutating request answers with the
fragment its form targets (``HX-Target``: the board, or the list on the seating page) plus an
out-of-band toast, so every phone shows the state the server holds.
"""

import datetime
import math
import uuid
from dataclasses import dataclass
from fractions import Fraction
from itertools import islice
from types import SimpleNamespace
from typing import NamedTuple

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import F, Max
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from club import search, stats
from club.formatting import ru_plural
from club.models import BlindStructure, Game, LiveStage, Player, Result, SeasonKind
from live import actions, clock, themes
from live import manifest as app_manifest
from live.access import is_organizer, organizer_required
from live.actions import GameGone, Outcome, RuleError
from live.forms import ExitForm, NewPlayerForm, StartForm, parse_int
from live.models import (
    BlindTimer,
    EventKind,
    LiveAction,
    ThemeCover,
    ThemeProgressIcon,
    ThemeSound,
)

SEAT_CANDIDATES = 30
# Quick-add buttons on the lineup before anything is searched.
QUICK_ADD = 12


def _game(pk: int) -> Game:
    return get_object_or_404(Game.objects.select_related("season"), pk=pk)


def _key(request) -> uuid.UUID | None:
    try:
        return uuid.UUID(request.POST.get("key", ""))
    except ValueError:
        return None


def _hx_redirect(url: str) -> HttpResponse:
    response = HttpResponse(status=204)
    response["HX-Redirect"] = url
    return response


def _is_htmx(request) -> bool:
    return request.headers.get("HX-Request") == "true"


@require_GET
def manifest(request):
    """The home screen manifest. It holds the admin path, so everyone else gets a plain 404."""
    user = request.user
    if not (user.is_authenticated and is_organizer(user)):
        raise Http404
    response = JsonResponse(app_manifest.manifest(), json_dumps_params={"ensure_ascii": False})
    response["Content-Type"] = "application/manifest+json"
    return response


# Board.


@dataclass(frozen=True)
class StageTime:
    """How long stage 1 has been going, against the season's rough guide (``rebuy_minutes``).

    Only a hint: the organizer closes rebuys whenever the table agrees.
    """

    elapsed: datetime.timedelta
    guide: datetime.timedelta

    @property
    def elapsed_text(self) -> str:
        """'1:17' (hours:minutes), whole minutes played."""
        minutes = int(self.elapsed.total_seconds()) // 60
        return f"{minutes // 60}:{minutes % 60:02d}"

    @property
    def usual_end(self) -> bool:
        return self.elapsed >= self.guide

    @property
    def progress(self) -> int:
        """Seconds towards the guide, for the progress bar (it stops full)."""
        return int(min(self.elapsed, self.guide).total_seconds())

    @property
    def total(self) -> int:
        return int(self.guide.total_seconds())


def stage_time(game: Game, now: datetime.datetime) -> StageTime:
    elapsed = max(now - game.started_at, datetime.timedelta(0))
    return StageTime(elapsed, datetime.timedelta(minutes=game.season.rebuy_minutes))


def game_timer(game: Game) -> BlindTimer | None:
    """The tournament's blind timer with its levels (two queries), or None (a cash game: none)."""
    if game.season.kind != SeasonKind.TOUR:
        return None
    return BlindTimer.objects.filter(game=game).prefetch_related("levels").first()


def timer_clock(timer: BlindTimer | None, now: datetime.datetime) -> clock.Clock | None:
    if timer is None:
        return None
    rows = clock.rows_of(timer.levels.all())
    return clock.clock_at(rows, timer.position, timer.started_at, timer.paused_at, now)


@dataclass(frozen=True)
class Collection:
    """The entry collection, from the live totals: everyone at the table owes one entry."""

    entry: int
    players: int
    unpaid: int

    @property
    def due(self) -> int:
        return self.players * self.entry

    @property
    def collected(self) -> int:
        return (self.players - self.unpaid) * self.entry


def live_number(game: Game) -> int:
    """The number the game gets in its season once finished ("ТУРНИР № 7"). One query."""
    games = stats.annotate_live_number(Game.objects.filter(pk=game.pk))
    return games.values_list("number", flat=True).get()


def pre_game_context(game: Game, results: list[Result], totals, query: str) -> dict:
    """The lineup and the collection: the heading, the step strip, the seated players."""
    context = {
        "number": live_number(game),
        "collection": Collection(actions.entry_amount(game.season), totals.players, totals.unpaid),
        "can_collect": totals.players >= actions.MIN_PLAYERS,
        "play_stage": actions.play_stage(game.season),
    }
    if game.live_stage == LiveStage.LINEUP:
        query = query.strip()
        context |= {
            # Seating order: the list is numbered as people sit down.
            "seated": sorted(results, key=lambda result: result.pk),
            "query": query,
            "candidates": seat_candidates(game, query, QUICK_ADD if not query else SEAT_CANDIDATES),
        }
    else:
        context["seated"] = results
    return context


def collect_row_context(game: Game, result_pk: int) -> dict:
    """What one entry mark changes on the collection screen: the tapped row (None: no such
    player in this game), the totals and the bar. Two queries, however many players sit."""
    totals = stats.live_totals(game)
    entry = actions.entry_amount(game.season)
    return {
        "game": game,
        "season": game.season,
        "result": game.results.select_related("player").filter(pk=result_pk).first(),
        "entry": entry,
        "collection": Collection(entry, totals.players, totals.unpaid),
        "play_stage": actions.play_stage(game.season),
    }


def board_context(game: Game, query: str = "") -> dict:
    results = list(
        stats.annotate_result_net(game.results.select_related("player")).order_by(
            "player__name", "player__nickname"
        )
    )
    places = stats.elimination_places({result.pk: result.out_order for result in results})
    pre_game = game.live_stage in actions.PRE_GAME
    for result in results:
        result.live_place = places[result.pk]
        result.can_unseat = not pre_game and actions.unseat_allowed(result, game)
    now = timezone.localtime()
    totals = stats.live_totals(game)
    # The lineup and the collection show no timer: it waits for "Пуск" after the start.
    timer = None if pre_game else game_timer(game)
    cash = game.season.kind == SeasonKind.CASH
    context = {
        "game": game,
        "season": game.season,
        "cash": cash,
        "entry": actions.entry_amount(game.season),
        "timer": timer,
        "clock": timer_clock(timer, now),
        "totals": totals,
        # The place the next bust gets. "ВЫБЫЛ" asks first near the money and while rebuys are
        # open (a bust without a rebuy is rare there, and the display announces it).
        "bust_place": totals.in_game,
        "confirm_bust": (
            game.live_stage == Game.Stage.REBUYS or totals.in_game <= game.season.paid_places + 1
        ),
        "playing": [result for result in results if result.out_order is None],
        # Latest out first: that is the one a "вернуть" is most likely for.
        "out": sorted(
            (result for result in results if result.out_order is not None),
            key=lambda result: -result.out_order,
        ),
        "now": now,
        "stage_time": stage_time(game, now) if game.live_stage == Game.Stage.REBUYS else None,
        "poll_seconds": settings.LIVE_POLL_SECONDS,
        # The cash rate for one step: "шаг 50 = 5 000 фишек".
        "step_chips": game.season.cash_step * game.season.chips_per_lei,
        # The theme the display plays (one query, tournaments only): polled with the board, so
        # a theme switched on in the admin shows up here.
        "theme_line": None if cash else themes.effective_theme_label(),
    }
    if pre_game:
        context |= pre_game_context(game, results, totals, query)
    return context


def _toast(outcome: Outcome | None, message: str | None, warning: bool) -> dict:
    if outcome is None:
        return {"toast_message": message, "toast_warning": warning}
    action = outcome.action
    text = action.summary if not outcome.replayed else f"Уже записано: {action.summary}"
    return {"toast_message": text, "toast_action": action if action.undoable else None}


def refresh(
    request,
    game_pk: int,
    *,
    outcome: Outcome | None = None,
    message: str | None = None,
    warning: bool = True,
    level: int | None = None,
    focus_new_row: bool = False,
    collect_row: int | None = None,
    close_sheet: bool = False,
):
    """The answer to a mutating htmx request: the targeted fragment plus a toast (the action
    with "отменить", or a plain message; a warning is a refused action).

    A structure editor row (``level``, its position) gets only itself and the toast, both out of
    band: the request swaps nothing, so the field the organizer is typing in is never replaced
    (``assets/js/live.js`` also skips the row while focus is back in it). ``focus_new_row`` marks
    the last row of the editor, for live.js to focus after "+ Уровень" / "+ Перерыв".

    An entry mark on the collection screen (``collect_row``, the result's pk) gets its row, the
    totals, the bar and the toast, all out of band: the organizer goes down the list tapping
    fast, and replacing the whole board would take the next button from under the finger. Only
    while the game is still collecting and the player is in it: once another phone moved on, or
    took the player off, the screen itself is stale and the full board comes back.
    ``close_sheet`` also empties the sheet the mark was sent from (a full board always does)."""
    game = Game.objects.select_related("season").filter(pk=game_pk).first()
    if game is None:
        return _hx_redirect(reverse("live:index"))
    if not game.is_live:
        return _hx_redirect(reverse("game_detail", args=[game.pk]))
    reswap = None  # the swap the form asked for
    row_context = None
    if collect_row is not None and game.live_stage == LiveStage.COLLECT:
        row_context = collect_row_context(game, collect_row)
    if level is not None:
        context = blinds_context(request, game)
        rows = context.get("rows", [])
        context["level"] = next((row for row in rows if row.row.position == level), None)
        context["row_refused"] = message  # only a refused save has a message
        fragment = "live/_level_saved.html"
    elif row_context is not None and row_context["result"] is not None:
        context = row_context | {"row_oob": True, "close_sheet": close_sheet}
        fragment = "live/_collect_saved.html"
        reswap = "none"
    elif request.headers.get("HX-Target") == "player-list":
        context = seating_context(game, request.POST.get("q", ""))
        fragment = "live/_seating_list.html"
    elif request.headers.get("HX-Target") == "blinds":
        context = blinds_context(request, game)
        if focus_new_row and context.get("rows"):
            context["focus_position"] = context["rows"][-1].row.position
        fragment = "live/_blinds.html"
    else:
        context = board_context(game, request.POST.get("q", ""))
        fragment = "live/_board.html"
    context |= _toast(outcome, message, warning) | {"oob": True}
    response = render(request, fragment, context)
    if reswap is not None:
        response["HX-Reswap"] = reswap
    return response


def gone(request, game_pk: int):
    """The game was finished or cancelled on another phone."""
    game = Game.objects.filter(pk=game_pk).first()
    url = reverse("game_detail", args=[game.pk]) if game else reverse("live:index")
    return _hx_redirect(url) if _is_htmx(request) else redirect(url)


@organizer_required
@require_GET
def index(request):
    games = stats.annotate_game_totals(Game.objects.live().select_related("season")).order_by(
        "-started_at"
    )
    return render(request, "live/index.html", {"games": games})


@organizer_required
@require_http_methods(["GET", "POST"])
def start(request):
    if request.method == "POST":
        form = StartForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            confirmation = form.confirmation(timezone.localdate())
            if confirmation is not None:
                # Another year than today's: nothing is created until the organizer confirms.
                confirm, question = confirmation
                context = {"form": form, "confirm": confirm, "question": question}
                return render(request, "live/start.html", context)
            try:
                outcome = actions.start_game(
                    data["key"],
                    request.user,
                    kind=data["kind"],
                    date=data["date"],
                    location=data["location"],
                    blinds=data["blinds"],
                )
            except RuleError as error:
                form.add_error(None, str(error))
            else:
                game = outcome.action.game
                url = reverse("live:board", args=[game.pk])
                return _hx_redirect(url) if _is_htmx(request) else redirect(url)
    else:
        last = Game.objects.exclude(location="").order_by("-date").first()
        form = StartForm(
            initial={
                "key": uuid.uuid4(),
                "kind": SeasonKind.TOUR,
                "date": timezone.localdate(),
                "location": last.location if last else "",
                "blinds": actions.SEASON_BLINDS,
            }
        )
    return render(request, "live/start.html", {"form": form})


@organizer_required
@require_http_methods(["GET", "POST"])
def start_cash(request, pk: int):
    """ "Начать кэш" on a finished tournament's sheet: a cash game on its date with its players,
    or the cash game there already is. The start form's rules apply: the season comes from the
    date, and a date in another year than today's (past midnight on 1 January) asks first."""
    tour = _game(pk)
    if request.method == "GET":
        return gone(request, pk)  # back from the login page, or a reload
    try:
        existing = actions.cash_game_for(tour)
    except RuleError as error:
        # Before the question about the year: a refused start is never asked about.
        return render(request, "live/start_cash.html", {"game": tour, "error": str(error)})
    if existing is not None:
        return _to_game(existing)
    form = StartForm(
        {
            "key": request.POST.get("key"),
            "kind": SeasonKind.CASH,
            "date": tour.date,
            "location": tour.location,
            "confirm": request.POST.get("confirm"),
        }
    )
    if not form.is_valid():
        return HttpResponseBadRequest("Неизвестное действие.")
    context = {"game": tour, "key": form.cleaned_data["key"]}
    confirmation = form.confirmation(timezone.localdate())
    if confirmation is not None:
        context["confirm"], context["question"] = confirmation
        return render(request, "live/start_cash.html", context)
    try:
        return _to_game(actions.start_cash_after(pk, form.cleaned_data["key"], request.user))
    except RuleError as error:
        return render(request, "live/start_cash.html", context | {"error": str(error)})
    except GameGone:
        return gone(request, pk)


def _to_game(game: Game) -> HttpResponse:
    return redirect("live:board", game.pk) if game.is_live else redirect(game)


@organizer_required
@require_GET
def board(request, pk: int):
    game = _game(pk)
    if not game.is_live:
        return gone(request, pk)
    context = board_context(game, request.GET.get("q", ""))
    if _is_htmx(request) and request.headers.get("HX-Target") == "board":
        return render(request, "live/_board.html", context)
    return render(request, "live/board.html", context)


def _row_action(name: str):
    def call(pk, key, user, post):
        result = parse_int(post.get("result"), minimum=1)
        return getattr(actions, name)(pk, key, user, result)

    return call


def _numbers(post, *names: str, minimum: int = 0) -> list[int]:
    """Whole numbers from the form, or a RuleError for the organizer."""
    values = [parse_int(post.get(name), minimum=minimum) for name in names]
    if None in values:
        raise RuleError("Нужны целые числа.")
    return values


def _blinds(post) -> dict:
    """Small and big blind from the structure editor. An empty big blind is twice the small one
    (the editor fills it in while the small one is typed). A posted ante is ignored: the editor
    has none (the club plays without), so an edit keeps the level's ante and a new level gets 0."""
    (small,) = _numbers(post, "small")
    (big,) = _numbers(post, "big") if post.get("big", "").strip() else (small * 2,)
    return {"small": small, "big": big}


def _edit_level(pk, key, user, post):
    (position, minutes) = _numbers(post, "position", "minutes", minimum=1)
    blinds = _blinds(post) if "small" in post else {}  # no ante: the level keeps its own
    return actions.edit_level(pk, key, user, position, minutes=minutes, **blinds)


def _add_level(pk, key, user, post):
    (minutes,) = _numbers(post, "minutes")
    return actions.add_level(pk, key, user, minutes=minutes, ante=0, **_blinds(post))


def _add_break(pk, key, user, post):
    (minutes,) = _numbers(post, "minutes", minimum=1)
    label, addon = post.get("label", ""), post.get("addon") == "on"
    return actions.add_break(pk, key, user, label=label, minutes=minutes, addon=addon)


def _step(step: int):
    def call(pk, key, user, post):
        (position,) = _numbers(post, "from", minimum=1)
        return actions.step_level(pk, key, user, position, step)

    return call


def _eliminate(pk, key, user, post):
    result = parse_int(post.get("result"), minimum=1)
    place = parse_int(post.get("place"), minimum=1) if post.get("place") else None
    return actions.eliminate(pk, key, user, result, place)


def _paid(paid: bool):
    def call(pk, key, user, post):
        return actions.set_paid(pk, key, user, parse_int(post.get("result"), minimum=1), paid)

    return call


ACTIONS = {
    "rebuy": _row_action("rebuy"),
    "eliminate": _eliminate,
    "unseat": lambda pk, key, user, post: actions.unseat(
        pk, key, user, parse_int(post.get("result"), minimum=1), stage=_seen_stage(post)
    ),
    "paid-on": _paid(True),
    "paid-off": _paid(False),
    "restore": _row_action("restore"),
    "topup": _row_action("top_up"),
    "return": _row_action("cash_return"),
    "addon-on": lambda pk, key, user, post: actions.set_addon(
        pk, key, user, parse_int(post.get("result"), minimum=1), True
    ),
    "addon-off": lambda pk, key, user, post: actions.set_addon(
        pk, key, user, parse_int(post.get("result"), minimum=1), False
    ),
    "stage": lambda pk, key, user, post: actions.advance_stage(
        pk, key, user, post.get("from"), post.get("to") or None
    ),
    "close": lambda pk, key, user, post: actions.close_cash(pk, key, user),
    "timer-start": lambda pk, key, user, post: actions.start_timer(
        pk, key, user, *_numbers(post, "structure", minimum=1)
    ),
    "timer-pause": lambda pk, key, user, post: actions.set_paused(pk, key, user, True),
    "timer-run": lambda pk, key, user, post: actions.set_paused(pk, key, user, False),
    "timer-next": _step(1),
    "timer-prev": _step(-1),
    "timer-plus": lambda pk, key, user, post: actions.add_minute(pk, key, user),
    "level-edit": _edit_level,
    "level-add": _add_level,
    "break-add": _add_break,
    "bulk-minutes": lambda pk, key, user, post: actions.bulk_minutes(
        pk, key, user, *_numbers(post, "from", "minutes", minimum=1)
    ),
    "link-reset": lambda pk, key, user, post: actions.reset_link(pk, key, user),
    "cancel": lambda pk, key, user, post: actions.cancel_game(pk, user),
}


@organizer_required
@require_POST
def act(request, pk: int, name: str):
    """One button on the board. The form carries ``key`` and, for a row, ``result``; an entry
    mark on the collection screen also ``row=1``, to get its own row back and not the board."""
    operation = ACTIONS.get(name)
    key = _key(request)
    if operation is None or key is None:
        return HttpResponseBadRequest("Неизвестное действие.")
    # A structure editor row answers with itself only (0: no such row, the toast alone).
    level = None
    if name == "level-edit":
        level = parse_int(request.POST.get("position"), minimum=1) or 0
    # The same for an entry mark: a refused or repeated one too shows what is recorded now.
    mark = {}
    if name in ("paid-on", "paid-off") and request.POST.get("row") == "1":
        row = parse_int(request.POST.get("result"), minimum=1) or 0
        mark = {"collect_row": row, "close_sheet": name == "paid-off"}
    try:
        outcome = operation(pk, key, request.user, request.POST)
    except RuleError as error:
        if name in ("close", "cancel"):
            # Their own pages already say why; the board shows the current state.
            return _hx_redirect(reverse("live:board", args=[pk]))
        return refresh(request, pk, message=str(error), level=level, **mark)
    except GameGone:
        return gone(request, pk)
    if name == "cancel":
        url = reverse("live:index")
        return _hx_redirect(url) if _is_htmx(request) else redirect(url)
    added = name in ("level-add", "break-add") and not outcome.replayed
    return refresh(request, pk, outcome=outcome, level=level, focus_new_row=added, **mark)


@organizer_required
@require_POST
def undo(request, pk: int, action_pk: int):
    get_object_or_404(LiveAction, pk=action_pk, game_id=pk)
    try:
        outcome = actions.undo(action_pk, request.user)
    except RuleError as error:
        return refresh(request, pk, message=str(error))
    except GameGone:
        return gone(request, pk)
    message = outcome.note or f"Отменено: {outcome.action.summary}"
    return refresh(request, pk, message=message, warning=False)


# Blind structure of a game.


BULK_MINUTES = (10, 15, 20, 30)


@dataclass(frozen=True)
class LevelRow:
    row: clock.Row
    played: bool
    current: bool
    blinds_editable: bool


def blinds_context(request, game: Game) -> dict:
    timer = game_timer(game)
    current = timer_clock(timer, timezone.now())
    context = {"game": game, "season": game.season, "timer": timer, "clock": current}
    if timer is None:
        return context | {"structures": BlindStructure.objects.all()}
    rows = [
        LevelRow(
            row,
            played=current.played(row),
            current=row == current.current,
            blinds_editable=not row.is_break
            and not current.played(row)
            and (row != current.current or current.fix_blinds_open),
        )
        for row in current.rows
    ]
    # "С уровня N": levels that have not been played yet.
    bulk_from = [row.row.number for row in rows if row.row.number is not None and not row.played]
    last = next(row for row in reversed(current.rows) if not row.is_break)
    return context | {
        "rows": rows,
        "bulk_from": bulk_from,
        "bulk_minutes": BULK_MINUTES,
        "last_level": last,
        "display_url": request.build_absolute_uri(
            reverse("tablo_public", args=[timer.display_token])
        ),
        "poll_seconds": settings.LIVE_POLL_SECONDS,
    }


@organizer_required
@require_GET
def blinds(request, pk: int):
    """The game's own blind structure: minutes and blinds of the levels still to come."""
    game = _game(pk)
    if not game.is_live:
        return gone(request, pk)
    if game.season.kind != SeasonKind.TOUR:
        return redirect("live:board", pk)
    context = blinds_context(request, game)
    if _is_htmx(request) and request.headers.get("HX-Target") == "blinds":
        return render(request, "live/_blinds.html", context)
    # The theme line sits outside the polled editor: the full page only (one query).
    context["theme_line"] = themes.effective_theme_label()
    return render(request, "live/blinds.html", context)


# The display (табло): a laptop at the table. The organizer's page has controls; the secret link
# (a random token per game) shows the same display read-only, without a login. The browser counts
# the seconds itself (assets/js/tablo.js) and resyncs with the state JSON every few seconds.

TIMER_ACTIONS = ("timer-pause", "timer-run", "timer-next", "timer-prev", "timer-plus")


def _epoch_ms(moment: datetime.datetime | None) -> int | None:
    return None if moment is None else round(moment.timestamp() * 1000)


def display_state(
    game: Game, timer: BlindTimer, totals: stats.LiveTotals, *, after: str | None = None
) -> dict:
    """Everything the display needs to count on its own; ``now`` lets it correct its clock.

    With ``after`` (the last action the display has seen, from its sync) the state also carries
    the theme and the table events since (live.themes); a missing or garbage cursor gets none
    and the latest one.
    """
    now = timezone.now()
    state = _clock_state(game, timer, totals, now)
    if after is not None:
        cursor = themes.parse_cursor(after)
        if cursor is None:
            events, cursor = [], themes.latest_cursor(game)
        else:
            events, cursor = themes.table_events(game, cursor, totals, now)
        state |= {
            "cursor": cursor,
            "events": [event.as_json() for event in events],
            "theme": themes.theme_payload(themes.effective_theme()),
        }
    return state


def _clock_state(game: Game, timer: BlindTimer, totals: stats.LiveTotals, now) -> dict:
    return {
        "now": _epoch_ms(now),
        "position": timer.position,
        "started": _epoch_ms(timer.started_at),
        "paused": _epoch_ms(timer.paused_at),
        "levels": [row.as_json() for row in clock.rows_of(timer.levels.all())],
        "stage": game.live_stage,
        "players": totals.in_game,
        "total": totals.players,
        "bank": totals.bank,
    }


def display_context(game: Game, timer: BlindTimer, *, controls: bool, state_url: str) -> dict:
    number = stats.annotate_live_number(Game.objects.filter(pk=game.pk)).values("number")
    totals = stats.live_totals(game)
    return {
        "game": game,
        "number": number[0]["number"],
        "timer": timer,
        "clock": timer_clock(timer, timezone.now()),
        "totals": totals,
        "controls": controls,
        "state_url": state_url,
        "sync_seconds": settings.TIMER_SYNC_SECONDS,
        "event_cursor": themes.latest_cursor(game),
        "tip_seconds": settings.THEME_TIP_SECONDS,
    }


def _no_index(response: HttpResponse) -> HttpResponse:
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _organizer_timer(pk: int) -> tuple[Game, BlindTimer]:
    game = _game(pk)
    timer = game_timer(game) if game.is_live else None
    if timer is None:
        raise Http404
    return game, timer


@organizer_required
@require_GET
def tablo(request, pk: int):
    game, timer = _organizer_timer(pk)
    context = display_context(
        game, timer, controls=True, state_url=reverse("live:tablo_state", args=[pk])
    )
    return _no_index(render(request, "live/tablo.html", context))


@organizer_required
@require_GET
def tablo_state(request, pk: int):
    game, timer = _organizer_timer(pk)
    state = display_state(game, timer, stats.live_totals(game), after=request.GET.get("after"))
    return _no_index(JsonResponse(state))


@organizer_required
@require_POST
def tablo_act(request, pk: int, name: str):
    """A display button: the same timer actions as the phone, answered with the new state."""
    key = _key(request)
    if name not in TIMER_ACTIONS or key is None:
        return HttpResponseBadRequest("Неизвестное действие.")
    error = None
    try:
        ACTIONS[name](pk, key, request.user, request.POST)
    except RuleError as rule:
        error = str(rule)
    except GameGone:
        raise Http404 from None
    game, timer = _organizer_timer(pk)
    state = display_state(game, timer, stats.live_totals(game))
    return JsonResponse(state | {"error": error})


def _public_timer(token: str) -> BlindTimer:
    """The timer of a live game by its display token; revoked tokens and finished games 404."""
    timer = (
        BlindTimer.objects.select_related("game__season")
        .filter(display_token=token, game__live_stage__gt="")
        .first()
    )
    if timer is None:
        raise Http404
    return timer


@require_GET
def tablo_public(request, token: str):
    """The display through the secret link: no login, no controls, nothing about ADMIN_URL."""
    timer = _public_timer(token)
    context = display_context(
        timer.game,
        timer,
        controls=False,
        state_url=reverse("tablo_public_state", args=[token]),
    )
    return _no_index(render(request, "live/tablo.html", context))


@require_GET
def tablo_public_state(request, token: str):
    timer = _public_timer(token)
    game = timer.game
    state = display_state(game, timer, stats.live_totals(game), after=request.GET.get("after"))
    return _no_index(JsonResponse(state))


def _by_hash(request, model, digest: str) -> HttpResponse:
    """A stored file by its hash, cached for good: the URL changes with the bytes. Several rows
    may hold the same bytes (two themes with one cover), so any of them will do."""
    etag = f'"{digest}"'
    if request.headers.get("If-None-Match") == etag:
        response = HttpResponse(status=304)
    else:
        row = model.objects.filter(sha256=digest).only("data", "content_type").first()
        if row is None:
            raise Http404
        response = HttpResponse(bytes(row.data), content_type=row.content_type)
    response["ETag"] = etag
    response["Cache-Control"] = "public, max-age=31536000, immutable"
    return _no_index(response)


@require_GET
def tablo_sound(request, digest: str):
    """A theme sound by its hash, for the display and the admin. Nothing in the URL names a game
    or a display link."""
    return _by_hash(request, ThemeSound, digest)


@require_GET
def tablo_cover(request, digest: str):
    """A theme's break screen image by its hash, for the display and the admin."""
    return _by_hash(request, ThemeCover, digest)


@require_GET
def tablo_progress_icon(request, digest: str):
    """A theme's progress icon (Значок прогресса) by its hash, for the display and the admin."""
    return _by_hash(request, ThemeProgressIcon, digest)


# The theme preview ("Проверить" on a theme in the admin): the display with an invented board and
# a button per event, for any theme, active or not. Nothing is written and no game is needed.

PREVIEW_LEVELS = [
    clock.Row(1, 100, 200, 0, 20, "", False, 1),
    clock.Row(2, None, None, 0, 10, "Перерыв", False, None),
    clock.Row(3, 200, 400, 0, 20, "", False, 2),
]
PREVIEW_PLAYED = {"level": (1, 6), "break": (2, 2)}  # scene: (position, minutes played)


def _theme(pk: int):
    theme = themes.theme_with_events(pk)
    if theme is None:
        raise Http404
    return theme


@organizer_required
@require_GET
def theme_preview(request, pk: int):
    theme = _theme(pk)
    now = timezone.now()
    position, played = PREVIEW_PLAYED["level"]
    started = now - datetime.timedelta(minutes=played)
    context = {
        "preview": True,
        "theme": theme,
        "number": 1,
        "game": SimpleNamespace(pk=0, date=timezone.localdate(), live_stage=LiveStage.REBUYS),
        "clock": clock.clock_at(PREVIEW_LEVELS, position, started, None, now),
        "totals": SimpleNamespace(
            in_game=themes.SAMPLE_PLAYERS - 3,
            players=themes.SAMPLE_PLAYERS,
            bank=themes.SAMPLE_BANK,
        ),
        "controls": False,
        "state_url": reverse("live:theme_preview_state", args=[pk]),
        "sync_seconds": 3600,
        "event_cursor": 0,
        "tip_seconds": settings.THEME_TIP_SECONDS,
        "preview_kinds": [
            (kind, label) for kind, label in EventKind.choices if kind != EventKind.BREAK
        ],
    }
    return _no_index(render(request, "live/tablo.html", context))


@organizer_required
@require_GET
def theme_preview_state(request, pk: int):
    theme = _theme(pk)
    scene = request.GET.get("scene")
    position, played = PREVIEW_PLAYED.get(scene, PREVIEW_PLAYED["level"])
    now = timezone.now()
    return _no_index(
        JsonResponse(
            {
                "now": _epoch_ms(now),
                "position": position,
                "started": _epoch_ms(now - datetime.timedelta(minutes=played)),
                "paused": None,
                "levels": [row.as_json() for row in PREVIEW_LEVELS],
                "stage": LiveStage.REBUYS,
                "players": themes.SAMPLE_PLAYERS - 3,
                "total": themes.SAMPLE_PLAYERS,
                "bank": themes.SAMPLE_BANK,
                "theme": themes.theme_payload(theme),
                "samples": themes.sample_events(),
            }
        )
    )


# Seating.


def seat_candidates(game: Game, query: str, limit: int = SEAT_CANDIDATES):
    """Players not at this table yet, whoever played most recently first. One query.

    The search runs in Python over the club's players (a few dozen): a name matches in any
    alphabet (`club.search`), which a database lookup cannot do.
    """
    players = (
        Player.objects.exclude(pk__in=game.results.values("player"))
        .annotate(last_played=Max("results__game__date"))
        .order_by(F("last_played").desc(nulls_last=True), "name", "nickname")
    )
    query = query.strip()
    if not query:
        return list(players[:limit])
    needles = search.folds(query)
    found = (
        player
        for player in players
        if search.found(needles, search.folds(player.name, player.nickname))
    )
    return list(islice(found, limit))


def seating_context(game: Game, query: str) -> dict:
    seated = list(
        game.results.select_related("player").order_by("player__name", "player__nickname")
    )
    return {
        "game": game,
        "season": game.season,
        "query": query,
        "candidates": seat_candidates(game, query),
        "seated": seated,
        "can_seat": actions.can_seat(game),
        # After the start a new player either paid at once or owes the entry: the organizer says
        # which (the late-entry sheet, the two buttons of the new-player form).
        "late": game.live_stage != LiveStage.LINEUP,
        "entry": actions.entry_amount(game.season),
    }


@organizer_required
@require_GET
def seating(request, pk: int):
    game = _game(pk)
    if not game.is_live:
        return gone(request, pk)
    context = seating_context(game, request.GET.get("q", ""))
    if _is_htmx(request) and request.headers.get("HX-Target") == "player-list":
        return render(request, "live/_seating_list.html", context)
    return render(
        request, "live/seating.html", context | {"new_player": NewPlayerForm(initial=_fresh())}
    )


def _sheet_game(pk: int) -> Game:
    """The live game a sheet belongs to; a finished or deleted one is a 404 (the board, polling
    on, sends the phone away)."""
    game = _game(pk)
    if not game.is_live:
        raise Http404
    return game


@organizer_required
@require_GET
def late_sheet(request, pk: int, player_pk: int):
    """A late entry: paid at once or owes the entry."""
    game = _sheet_game(pk)
    player = get_object_or_404(Player, pk=player_pk)
    return render(
        request,
        "live/_late_sheet.html",
        {"game": game, "player": player, "entry": actions.entry_amount(game.season)},
    )


def _fresh() -> dict:
    return {"key": uuid.uuid4()}


@organizer_required
@require_POST
def seat(request, pk: int):
    key, player = _key(request), parse_int(request.POST.get("player"), minimum=1)
    if key is None or player is None:
        return HttpResponseBadRequest("Нет игрока.")
    try:
        outcome = actions.seat(
            pk,
            key,
            request.user,
            player,
            paid=_paid_flag(request),
            stage=_seen_stage(request.POST),
        )
    except RuleError as error:
        return refresh(request, pk, message=str(error))
    except GameGone:
        return gone(request, pk)
    return refresh(request, pk, outcome=outcome)


def _paid_flag(request) -> bool | None:
    """ "1" paid, "0" owes the entry; anything else is unknown (a late entry refuses it)."""
    return {"1": True, "0": False}.get(request.POST.get("paid"))


def _seen_stage(post) -> str | None:
    """The stage a form was rendered in, posted to refuse controls left from an earlier one."""
    return post.get("stage") or None


def _new_player_context(game: Game, form: NewPlayerForm, target: str) -> dict:
    return {
        "game": game,
        "new_player": form,
        "target": target,
        "sheet": target == "board",
        "late": game.live_stage != LiveStage.LINEUP,
        "entry": actions.entry_amount(game.season),
    }


@organizer_required
@require_http_methods(["GET", "POST"])
def seat_new(request, pk: int):
    """Create a player and seat them. Errors re-render the form in place.

    GET is the lineup's new-player sheet (the board polls, so the form cannot live in it).
    """
    if request.method == "GET":
        game = _sheet_game(pk)
        # "+ Новый игрок" under the search: the name starts as what was typed.
        initial = _fresh() | {"name": request.GET.get("q", "").strip()[:100]}
        context = _new_player_context(game, NewPlayerForm(initial=initial), "board")
        return render(request, "live/_new_player_sheet.html", context)
    form = NewPlayerForm(request.POST)
    target = "board" if request.headers.get("HX-Target") == "board" else "player-list"
    if form.is_valid():
        data = form.cleaned_data
        try:
            outcome = actions.seat_new(
                pk,
                data["key"],
                request.user,
                data["name"],
                data["nickname"],
                paid=_paid_flag(request),
                stage=_seen_stage(request.POST),
            )
        except ValidationError as error:
            form.add_error(None, error)
        except RuleError as error:
            return refresh(request, pk, message=str(error))
        except GameGone:
            return gone(request, pk)
        else:
            response = refresh(request, pk, outcome=outcome)
            if target == "player-list" and response.status_code == 200:
                # A clean form for the next new player (the lineup's sheet just closes).
                context = _new_player_context(_game(pk), NewPlayerForm(initial=_fresh()), target)
                response.content += render_to_string(
                    "live/_new_player.html", context | {"oob": True}, request
                ).encode()
            return response
    context = _new_player_context(_game(pk), form, target)
    response = render(request, "live/_new_player.html", context)
    response["HX-Retarget"] = "#new-player"
    response["HX-Reswap"] = "outerHTML"
    return response


# Cash exit.


@dataclass(frozen=True)
class ExitCalc:
    chips: int | None
    paid: int | None
    paid_chips: int | None
    value: Fraction | None
    quick: list[int]
    pot: Fraction | None
    net: int | None


def exit_calc(result: Result, chips: int | None, paid: int | None, chips_per_lei: int) -> ExitCalc:
    """What the exit sheet shows: the cash paid in chips, the stack in lei, quick cash
    amounts (floor, down to 10, down to 50), what this exit leaves on the table and the player's
    net after it."""
    value = stats.chips_value(chips, chips_per_lei) if chips is not None else None
    quick = []
    if value is not None:
        whole = math.floor(value)
        for amount in (whole, whole // 10 * 10, whole // 50 * 50):
            if amount not in quick:
                quick.append(amount)
    pot = value - paid if value is not None and paid is not None else None
    net = result.payout + paid - result.buyin if paid is not None else None
    paid_chips = paid * chips_per_lei if paid is not None else None
    return ExitCalc(chips, paid, paid_chips, value, quick, pot, net)


def _cash_row(game: Game, result_pk: int) -> Result:
    return get_object_or_404(Result.objects.select_related("player"), pk=result_pk, game=game)


@organizer_required
@require_http_methods(["GET", "POST"])
def exit_sheet(request, pk: int, result_pk: int):
    """The bottom sheet for a cash player leaving; POST records the exit."""
    game = _game(pk)
    if not game.is_live:
        return gone(request, pk)
    result = _cash_row(game, result_pk)
    rate = game.season.chips_per_lei
    if request.method == "POST":
        form = ExitForm(request.POST, chips_per_lei=rate)
        if form.is_valid():
            data = form.cleaned_data
            try:
                outcome = actions.cash_exit(
                    pk, data["key"], request.user, result.pk, data["chips"], data["paid"]
                )
            except RuleError as error:
                return refresh(request, pk, message=str(error))
            except GameGone:
                return gone(request, pk)
            return refresh(request, pk, outcome=outcome)
    else:
        form = ExitForm(initial=_fresh(), chips_per_lei=rate)
    chips, paid = (
        (parse_int(request.POST.get("chips")), parse_int(request.POST.get("paid")))
        if request.method == "POST"
        else (None, None)
    )
    calc = exit_calc(result, chips, paid, rate)
    response = render(
        request,
        "live/_exit_sheet.html",
        {
            "game": game,
            "result": result,
            "form": form,
            "calc": calc,
            "rate": rate,
            "chips_open": form.chips_open,
            # Typed by the organizer, so the sheet must not recompute it from the money.
            "chips_by_hand": form.chips_open and chips is not None and chips != calc.paid_chips,
        },
    )
    if request.method == "POST":
        response["HX-Retarget"] = "#sheet"
        response["HX-Reswap"] = "innerHTML"
    return response


@organizer_required
@require_GET
def exit_preview(request, pk: int, result_pk: int):
    game = _game(pk)
    result = _cash_row(game, result_pk)
    calc = exit_calc(
        result,
        parse_int(request.GET.get("chips")),
        parse_int(request.GET.get("paid")),
        game.season.chips_per_lei,
    )
    return render(
        request,
        "live/_exit_calc.html",
        {"game": game, "result": result, "calc": calc, "chips_open": "chips" in request.GET},
    )


@organizer_required
@require_GET
def close(request, pk: int):
    """Closing a cash game once everyone has left: totals and the balance stamp."""
    game = _game(pk)
    if not game.is_live:
        return gone(request, pk)
    totals = stats.live_totals(game)
    return render(
        request,
        "live/close.html",
        {
            "game": game,
            "season": game.season,
            "totals": totals,
            "leftover": totals.bank - totals.paid_out,
            "mismatch": stats.leftover_mismatch(SeasonKind.CASH, totals.bank, totals.paid_out),
            "key": uuid.uuid4(),
        },
    )


@organizer_required
@require_GET
def cancel(request, pk: int):
    """Confirmation before deleting a game started by mistake."""
    game = _game(pk)
    if not game.is_live:
        return gone(request, pk)
    has_players = game.results.exists()
    return render(
        request,
        "live/cancel.html",
        {
            "game": game,
            "season": game.season,
            "has_players": has_players,
            "blocked": has_players and game.live_stage not in actions.PRE_GAME,
        },
    )


# Sheets on the board.


@organizer_required
@require_GET
def begin_sheet(request, pk: int):
    """ "НАЧАТЬ ИГРУ" while someone has not paid: who, and start anyway or go on collecting."""
    game = _sheet_game(pk)
    unpaid = list(
        game.results.filter(entry_paid=False)
        .select_related("player")
        .order_by("player__name", "player__nickname")
    )
    return render(
        request,
        "live/_begin_sheet.html",
        {
            "game": game,
            "unpaid": unpaid,
            "entry": actions.entry_amount(game.season),
            "play_stage": actions.play_stage(game.season),
        },
    )


@organizer_required
@require_GET
def unpay_sheet(request, pk: int, result_pk: int):
    """A paid player's name on the collection screen: clear the mark, confirmed first. Taking
    the money is one tap, so undoing it must not be the same tap again."""
    game = _sheet_game(pk)
    result = get_object_or_404(Result.objects.select_related("player"), pk=result_pk, game=game)
    return render(
        request,
        "live/_unpay_sheet.html",
        {"game": game, "result": result, "entry": actions.entry_amount(game.season)},
    )


@organizer_required
@require_GET
def player_sheet(request, pk: int, result_pk: int):
    """A player's row after the start: accept the entry, or take off one who never sat down."""
    game = _sheet_game(pk)
    result = get_object_or_404(Result.objects.select_related("player"), pk=result_pk, game=game)
    return render(
        request,
        "live/_player_sheet.html",
        {
            "game": game,
            "result": result,
            "entry": actions.entry_amount(game.season),
            "can_unseat": actions.unseat_allowed(result, game),
        },
    )


# "трое": how many stay in after a bust, as the table says it.
COLLECTIVE = {
    2: "двое",
    3: "трое",
    4: "четверо",
    5: "пятеро",
    6: "шестеро",
    7: "семеро",
    8: "восьмеро",
    9: "девятеро",
    10: "десятеро",
}


PLAYER_FORMS = ("игрок", "игрока", "игроков")


class BustLines(NamedTuple):
    line: str  # next to the place
    note: str  # quiet, under it
    rebuy: str  # the question while rebuys are open


def bust_lines(
    place: int, paid_places: int, *, rebuys_open: bool = False, label: str = ""
) -> BustLines:
    """What the bust sheet says: the line next to the place, a quiet note, and while rebuys are
    open the question whether the player really leaves without one (``label`` is
    ``Player.label``, in the nominative)."""
    rebuy = f"Ребаи ещё открыты. {label} выбывает без ребая?" if rebuys_open else ""
    if place <= paid_places:
        return BustLines("место, в призах.", "", rebuy)
    if place > paid_places + 1:
        return BustLines("место.", "", rebuy)
    remaining = place - 1
    who = COLLECTIVE.get(remaining) or f"{remaining} {ru_plural(remaining, PLAYER_FORMS)}"
    verb = ru_plural(remaining, ("останется", "останутся", "останутся"))
    every = "все " if remaining > 1 else ""
    return BustLines("место, первое без выплаты.", f"В игре {verb} {who}, {every}в призах.", rebuy)


@organizer_required
@require_GET
def bust_sheet(request, pk: int, result_pk: int):
    """ "ВЫБЫЛ" near the money or while rebuys are open: the place it gives, confirmed before it
    is recorded; in the rebuy stage the sheet also offers the rebuy instead."""
    game = _sheet_game(pk)
    if game.season.kind != SeasonKind.TOUR:
        raise Http404
    result = get_object_or_404(Result.objects.select_related("player"), pk=result_pk, game=game)
    place = game.results.filter(out_order__isnull=True).count()
    rebuys_open = game.live_stage == Game.Stage.REBUYS
    lines = bust_lines(
        place, game.season.paid_places, rebuys_open=rebuys_open, label=result.player.label
    )
    return render(
        request,
        "live/_bust_sheet.html",
        {
            "game": game,
            "season": game.season,
            "result": result,
            "place": place,
            "line": lines.line,
            "note": lines.note,
            "rebuy_line": lines.rebuy,
        },
    )


# Tournament results.


@dataclass
class ResultRow:
    result: Result
    place: str
    payout: str
    error: str = ""


def _result_rows(game: Game, data=None) -> list[ResultRow]:
    results = list(game.results.select_related("player").order_by("pk"))
    places = stats.elimination_places({result.pk: result.out_order for result in results})
    rows = []
    for result in results:
        if data is None:
            place = places[result.pk]
            row = ResultRow(result, "" if place is None else str(place), str(result.payout or ""))
        else:
            row = ResultRow(
                result,
                data.get(f"place-{result.pk}", "").strip(),
                data.get(f"payout-{result.pk}", "").strip(),
            )
        rows.append(row)
    rows.sort(key=lambda row: (parse_int(row.place, minimum=1) or math.inf, row.result.player.name))
    return rows


def _split(game: Game, rows: list[ResultRow], *, overwrite: bool) -> str:
    """Fill the prize rows' payouts with the season's split of the bank (club.stats.split_prizes).

    Without ``overwrite`` (the screen opening) only empty prize rows are filled. With it
    ("РАСПРЕДЕЛИТЬ ЗАНОВО") every prize row is recomputed and every other row is cleared: places
    outside the prizes are always paid 0, so the payouts add up to the bank again. Returns a
    note for the organizer when fewer prize places are filled in than the season pays.
    """
    season = game.season
    bank = sum(row.result.buyin for row in rows)
    places = {index: parse_int(row.place, minimum=1) for index, row in enumerate(rows)}
    payouts = stats.split_prizes(bank, season.prize_weights, places, season.payout_round)
    for index, row in enumerate(rows):
        if index in payouts:
            if overwrite or not row.payout:
                row.payout = str(payouts[index])
        elif overwrite:
            row.payout = ""
    if 0 < len(payouts) < season.paid_places:
        return (
            f"Призовых мест заполнено {len(payouts)} из {season.paid_places}: "
            "банк поделён между ними."
        )
    return ""


def _balance(game: Game, rows: list[ResultRow]) -> dict:
    bank = sum(row.result.buyin for row in rows)
    paid = sum(parse_int(row.payout) or 0 for row in rows)
    return {
        "bank": bank,
        "paid": paid,
        "difference": bank - paid,
        "mismatch": stats.leftover_mismatch(SeasonKind.TOUR, bank, paid),
    }


def _validate(rows: list[ResultRow]) -> dict[int, tuple[int | None, int]] | None:
    cleaned, valid = {}, True
    for row in rows:
        place = parse_int(row.place, minimum=1) if row.place else None
        payout = parse_int(row.payout) if row.payout else 0
        if row.place and place is None:
            row.error, valid = "Место: целое число от 1.", False
        elif payout is None:
            row.error, valid = "Выплата: целое число от 0.", False
        cleaned[row.result.pk] = (place, payout)
    return cleaned if valid else None


@organizer_required
@require_http_methods(["GET", "POST"])
def results(request, pk: int):
    game = _game(pk)
    if not game.is_live:
        return gone(request, pk)
    if game.season.kind != SeasonKind.TOUR or game.live_stage != Game.Stage.FINAL:
        return redirect("live:board", pk)
    data = request.POST if request.method == "POST" else None
    rows = _result_rows(game, data)
    error = note = ""
    if request.method == "GET":
        note = _split(game, rows, overwrite=False)
    elif "redistribute" in request.POST:
        # "Распределить заново": new prize payouts for the places as they are now; no saving.
        note = _split(game, rows, overwrite=True)
    else:
        cleaned = _validate(rows)
        key = _key(request)
        if cleaned is not None and key is not None:
            try:
                actions.save_results(pk, key, request.user, cleaned)
            except RuleError as rule:
                error = str(rule)
            except GameGone:
                return gone(request, pk)
            else:
                url = reverse("game_detail", args=[pk])
                return _hx_redirect(url) if _is_htmx(request) else redirect(url)
    context = {
        "game": game,
        "season": game.season,
        "rows": rows,
        "entry": actions.entry_amount(game.season),
        "balance": _balance(game, rows),
        "error": error,
        "note": note,
        "key": _key(request) if request.method == "POST" else uuid.uuid4(),
    }
    if _is_htmx(request):
        response = render(request, "live/_results_form.html", context)
        response["HX-Retarget"] = "#results-form"
        response["HX-Reswap"] = "outerHTML"
        return response
    return render(request, "live/results.html", context)


@organizer_required
@require_GET
def results_preview(request, pk: int):
    game = _game(pk)
    rows = _result_rows(game, request.GET)
    return render(request, "live/_balance.html", {"balance": _balance(game, rows)})
