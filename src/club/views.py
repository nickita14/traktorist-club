from urllib.parse import urlencode

from django.conf import settings
from django.core.paginator import InvalidPage, Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from club import achievements, charts, stats, year_report
from club.models import Game, Player, Season, SeasonKind
from club.seasons import with_finished_games
from club.sorting import BADGES, CASH_STANDINGS, PLAYERS, TOUR_STANDINGS, parse_sort
from live import actions
from live.access import is_organizer, signed_in

RECENT_GAMES = 8
RECENT_AWARDS = 10
PLAYER_RECENT_GAMES = 10
PLAYER_GAMES_PER_PAGE = 50
# The cash note shows the chip rate for a round sum, like on the club's paper sheets.
RATE_EXAMPLE_LEI = 50

NAV_SECTION = {SeasonKind.TOUR: "tour", SeasonKind.CASH: "cash"}


def home(request):
    played = with_finished_games(Season.objects.filter(kind=SeasonKind.TOUR))
    season = played.order_by("-year").first()
    return redirect(season if season is not None else "all_time")


def _season(year: int, kind: str) -> Season:
    seasons = stats.annotate_season_totals(Season.objects.filter(kind=kind))
    return get_object_or_404(seasons, year=year)


def season_standings(request, year: int, kind: str):
    season = _season(year, kind)
    # Years with a finished game; the shown one too, if someone opens an empty season.
    played = with_finished_games(Season.objects.filter(kind=kind))
    years = sorted({*played.values_list("year", flat=True), season.year})
    sort = parse_sort(request.GET, CASH_STANDINGS if kind == SeasonKind.CASH else TOUR_STANDINGS)
    return render(
        request,
        "club/season_standings.html",
        {
            "season": season,
            "standings": stats.season_standings(
                season, order_by=sort.field, descending=sort.descending
            ),
            "sort": sort,
            # The year switcher keeps the order.
            "sort_suffix": f"?{sort.query}" if sort.query else "",
            "recent_games": stats.recent_games(season, RECENT_GAMES),
            "years": years,
            # No stored "closed" flag: the season of the current year is the running one.
            "is_ongoing": season.year == timezone.localdate().year,
            "cash": kind == SeasonKind.CASH,
            "report_link": _report_link(
                request,
                season.year,
                year_report.history_start(),
                url=reverse("year_report", args=[season.year]),
                target="Отчёт клуба",
            )
            if season.games_count
            else None,
            "nav_section": NAV_SECTION[kind],
        },
    )


def season_games(request, year: int, kind: str):
    season = _season(year, kind)
    return render(
        request,
        "club/season_games.html",
        {
            "season": season,
            "games": stats.season_games(season),
            "nav_section": NAV_SECTION[kind],
        },
    )


def _cash_start(request, game: Game) -> dict | None:
    """The organizer's "Начать кэш" on a live tournament's finished sheet: ``game`` is the cash
    game already in progress (the button opens it) or None (it starts one). None for everyone
    else, at no query; once the tournament has been over for too long (actions.CASH_START_WINDOW);
    and once that evening's cash game is finished: the link box leads to it."""
    if not actions.is_played_tour(game):
        return None
    if not (signed_in(request) and is_organizer(request.user)):
        return None
    try:
        cash = actions.cash_game_for(game)
    except actions.RuleError:
        return None  # finished too long ago to start one
    return {"game": cash} if cash is None or cash.is_live else None


def game_detail(request, pk: int):
    # A game still being played has no public sheet until its results are saved.
    game = get_object_or_404(
        stats.annotate_leftover_check(Game.objects.finished().select_related("season")), pk=pk
    )
    chips_per_lei = game.season.chips_per_lei
    results = stats.game_results(game)
    awards = achievements.load().game(game.pk)
    for result in results:
        result.badges = awards.badges.get(result.player_id, [])
    return render(
        request,
        "club/game_detail.html",
        {
            "game": game,
            "season": game.season,
            "position": stats.game_position(game),
            "same_evening": stats.same_evening(game),
            "cash_start": _cash_start(request, game),
            "results": results,
            # Chip and pot columns only when someone's final stack was written down.
            "show_chips": any(result.chips_out is not None for result in results),
            "rate_example": {"chips": RATE_EXAMPLE_LEI * chips_per_lei, "lei": RATE_EXAMPLE_LEI},
            # Ranks and diplomas this game earned (badges are marked in the table).
            "reached": awards.reached,
            "nav_section": NAV_SECTION[game.season.kind],
        },
    )


# ``?year=`` of the player card and history: a season year, or every year.
ALL_YEARS = "all"


def _player_year(request, years: list[int]) -> int | None:
    """The year a player page shows: ``?year=all`` is every year (None); a year the player has
    games in is that year; anything else (no value, garbage, a year without their games) is the
    latest year with games. None for a player without games."""
    requested = request.GET.get("year")
    if requested == ALL_YEARS or not years:
        return None
    try:
        year = int(requested)
    except (TypeError, ValueError):
        return years[-1]
    return year if year in years else years[-1]


def _year_query(year: int | None) -> str:
    return urlencode({"year": ALL_YEARS if year is None else year})


def _player_year_links(url: str, years: list[int], current: int | None) -> list[dict]:
    """The year switcher of a player page: every year with games, oldest first, then all years.
    Each link names its year explicitly and carries nothing else."""
    links = [
        {"label": year, "url": f"{url}?{_year_query(year)}", "current": year == current}
        for year in years
    ]
    links.append(
        {
            "label": "Все годы",
            "url": f"{url}?{_year_query(None)}",
            "current": current is None,
            "words": True,
        }
    )
    return links


def player_detail(request, slug: str):
    player = get_object_or_404(stats.annotate_player_card(Player.objects.all()), slug=slug)
    context = {"player": player, "nav_section": "players"}
    # A player created ahead of their first game gets the heading only.
    if player.games_played:
        years = stats.player_years(player)
        year = _player_year(request, years)
        totals = player if year is None else stats.player_year_card(player, year)
        timeline = stats.player_net_timeline(player, year)
        awards = achievements.load()
        context |= {
            "year": year,
            "totals": totals,
            "year_links": _player_year_links(player.get_absolute_url(), years, year),
            "seasons": stats.player_season_breakdown(player, year),
            "chart": charts.net_chart(timeline)
            if year is None
            else charts.year_chart(timeline, year),
            "recent_results": stats.player_results(player, year)[:PLAYER_RECENT_GAMES],
            "has_more_games": totals.games_played > PLAYER_RECENT_GAMES,
            "games_url": f"{reverse('player_games', args=[player.slug])}?{_year_query(year)}",
            "awards": awards.player(player.pk),
            "report_link": _report_link(
                request,
                year,
                year_report.first_year(awards),
                url=reverse("year_report_player", args=[year, player.slug]) if year else "",
                target="Личный отчёт",
            ),
        }
    return render(request, "club/player_detail.html", context)


def player_games(request, slug: str):
    player = get_object_or_404(Player, slug=slug)
    years = stats.player_years(player)
    year = _player_year(request, years)
    paginator = Paginator(stats.player_results(player, year), PLAYER_GAMES_PER_PAGE)
    try:
        page = paginator.page(request.GET.get("page", 1))
    except InvalidPage as error:
        raise Http404("Нет такой страницы.") from error
    return render(
        request,
        "club/player_games.html",
        {
            "player": player,
            "page": page,
            "year": year,
            "year_links": (
                _player_year_links(reverse("player_games", args=[player.slug]), years, year)
                if years
                else []
            ),
            "year_query": _year_query(year),
            "nav_section": "players",
        },
    )


# The meta line of /players/: what the order is, then ", в обратном порядке" if flipped.
PLAYER_ORDER_LABELS = {
    "name": "по алфавиту",
    "nick": "по нику",
    "games": "по числу игр",
    "net": "по итогу",
}


def player_list(request):
    sort = parse_sort(request.GET, PLAYERS)
    label = PLAYER_ORDER_LABELS[sort.key]
    if sort.descending != PLAYERS.start(sort.key).descending:
        label += ", в обратном порядке"
    return render(
        request,
        "club/player_list.html",
        {
            "players": stats.player_index(sort.field, descending=sort.descending),
            "sort": sort,
            "order_label": label,
            "nav_section": "players",
        },
    )


# Filter values of /all-time/: query value -> season kind (None is everything).
ALL_TIME_KINDS = {None: None, "tour": SeasonKind.TOUR, "cash": SeasonKind.CASH}


def all_time(request):
    filter_value = request.GET.get("kind")
    if filter_value not in ALL_TIME_KINDS:
        raise Http404("Нет такого формата.")
    kind = ALL_TIME_KINDS[filter_value]
    sort = parse_sort(request.GET, CASH_STANDINGS if kind == SeasonKind.CASH else TOUR_STANDINGS)
    return render(
        request,
        "club/all_time.html",
        {
            "kind": kind,
            "cash": kind == SeasonKind.CASH,
            "standings": stats.all_time_standings(
                kind, order_by=sort.field, descending=sort.descending
            ),
            "sort": sort,
            "kind_links": _kind_links(kind, sort),
            "totals": stats.club_totals(kind),
            "nav_section": "all-time",
        },
    )


def _kind_links(current: str | None, sort) -> list[dict]:
    """The format filter of /all-time/, keeping the order where the target table has that
    column (ITM does not exist on the cash table)."""
    links = []
    for value, label in [(None, "Все"), ("tour", "Турниры"), ("cash", "Кэш")]:
        params = {"kind": value} if value else {}
        table = CASH_STANDINGS if value == SeasonKind.CASH else TOUR_STANDINGS
        if sort.key in table.fields:
            params |= sort.params
        query = urlencode(params)
        links.append(
            {
                "label": label,
                "url": reverse("all_time") + (f"?{query}" if query else ""),
                "current": ALL_TIME_KINDS[value] == current,
            }
        )
    return links


def honors(request):
    """Доска почёта. Without ``?year=``: the latest year with games plus every running title;
    a year the switcher does not offer is a 404."""
    awards = achievements.load()
    years = awards.honor_years()
    default_year = awards.latest_game_year()
    requested = request.GET.get("year")
    if requested is None:
        year = default_year
    else:
        try:
            year = int(requested)
        except ValueError:
            raise Http404("Нет такого года.") from None
        if year not in years:
            raise Http404("Нет такого года.")
    board = awards.honors(year, running=requested is None) if year is not None else None
    columns = board.badge_codes if board else []
    sort = parse_sort(request.GET, BADGES)
    if sort.key in achievements.BADGES and sort.key not in columns:
        sort = BADGES.default_sort  # an old link to a column nobody has earned yet
    rules = awards.badge_rules()
    title_rules = awards.title_rules()
    game_years = {date.year for date in awards.evenings}
    report_link = _report_link(
        request,
        year if year in game_years else None,
        year_report.first_year(awards),
        url=reverse("year_report", args=[year]) if year else "",
        target="Отчёт клуба",
    )
    return render(
        request,
        "club/honors.html",
        {
            "board": board,
            "badge_rows": (
                achievements.sort_badge_rows(
                    board.badge_rows, sort.key, sort.descending, codes=columns
                )
                if board
                else []
            ),
            "badge_columns": [
                (code, achievements.BADGES[code], achievements.BADGE_HEADERS[code])
                for code in columns
            ],
            # Every badge, earned or not, so the page still says how to earn one.
            "badge_rules": [
                (title, rules[code], code in columns) for code, title in achievements.BADGES.items()
            ],
            "title_rules": [
                (title, title_rules[code]) for code, title in achievements.TITLES.items()
            ],
            "ladders": awards.ladders,
            "year_links": _year_links(years, year, default_year, sort),
            "sort": sort,
            "recent_awards": awards.recent(RECENT_AWARDS),
            "report_link": report_link,
            "nav_section": "honors",
        },
    )


def _year_links(years: list[int], current: int | None, default: int | None, sort) -> list[dict]:
    """The year switcher of /honors/, oldest first like the season pages. The default year
    links to the page without ``?year=`` (which also lists the running titles); the order of
    the badge table is kept."""
    links = []
    for year in sorted(years):
        params = ({} if year == default else {"year": year}) | sort.params
        query = urlencode(params)
        links.append(
            {
                "year": year,
                "url": reverse("honors") + (f"?{query}" if query else ""),
                "current": year == current,
            }
        )
    return links


# Годовой отчёт (форма № 7): a celebration page per year and per player (club.year_report).


def _can_manage(request) -> bool:
    """An organizer (or a superuser) with a verified session under ADMIN_REQUIRE_2FA: the only
    viewers of a preliminary report and of the link to "Годовые отчёты"."""
    return signed_in(request) and is_organizer(request.user)


def _year_report(request, year: int):
    """The report of ``year`` as this viewer may see it: a closed year for everyone, computed as
    of 1 January; a preliminary one for organizers only, as of today. Anything else is a 404,
    so a preliminary report looks exactly like a year without one."""
    state = year_report.release(year)
    manager = _can_manage(request)
    if not (state.closed or manager):
        raise Http404("Нет такого отчёта.")
    report = year_report.load(year, state.computation_date)
    if report is None:
        raise Http404("Нет такого отчёта.")
    return state, report, manager


def _report_link(request, year: int | None, first_year: int | None, *, url: str, target: str):
    """The link-box to a year report from a ledger page, for a year with finished games: None
    for the first year of history, and for a preliminary year unless the viewer is an organizer
    (so a preliminary report stays invisible). A past year costs no query (the fallback)."""
    if year is None or first_year is None or year <= first_year:
        return None
    if year_report.is_closed(year):
        return {"url": url, "year": year, "target": target, "preliminary": False}
    if _can_manage(request):
        return {"url": url, "year": year, "target": target, "preliminary": True}
    return None


def _report_context(state, report, manager: bool) -> dict:
    context = {
        "state": state,
        "club": report.club,
        "manager": manager,
        "stamp_text": state.stamp_text(report.club.evening_count),
    }
    if manager and not state.closed:
        # Only for organizers: the URL is under ADMIN_URL.
        context["close_url"] = reverse("admin:club_yearclosure_close", args=[report.year])
    return context


CLUB_SHEETS = ["cover", "evenings", "players", "tour", "cash", "honors", "closing", "roster"]


def year_report_club(request, year: int):
    state, report, manager = _year_report(request, year)
    club = report.club
    shown = {
        "tour": bool(club.podium),
        "cash": bool(club.cash_leaders),
        "honors": bool(club.honors),
    }
    sheets = [
        f"club/includes/year_report/club_{name}.html"
        for name in CLUB_SHEETS
        if shown.get(name, True)
    ]
    return render(
        request,
        "club/year_report.html",
        _report_context(state, report, manager)
        | {
            "sheets": sheets,
            "bars": charts.month_bars(
                [bar.evenings for bar in club.months], [bar.letter for bar in club.months]
            ),
            "season_kind": SeasonKind.TOUR if club.tournaments else SeasonKind.CASH,
        },
    )


PLAYER_SHEETS = ["cover", "attendance", "net", "evening", "awards", "closing"]


def year_report_player(request, year: int, slug: str):
    state, report, manager = _year_report(request, year)
    player = next((p for p in report.club.participants if p.slug == slug), None)
    page = report.player(player.pk) if player is not None else None
    if page is None:
        raise Http404("Нет такого отчёта.")
    shown = {"awards": bool(page.awards or page.honors)}
    sheets = [
        f"club/includes/year_report/player_{name}.html"
        for name in PLAYER_SHEETS
        if shown.get(name, True)
    ]
    return render(
        request,
        "club/year_report_player.html",
        _report_context(state, report, manager)
        | {
            "page": page,
            "player": page.player,
            "sheets": sheets,
            "chart": charts.year_chart(stats.player_net_timeline(page.player, year), year),
            "card_url": f"{page.player.get_absolute_url()}?{_year_query(year)}",
        },
    )


@require_GET
def favicon(request):
    """Browsers ask for /favicon.ico on their own; the file itself is a (hashed) static file."""
    response = redirect(static("icons/favicon.ico"))
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_GET
def robots_txt(request):
    # The blind timer display (/tablo/) and the login stay out even when the rest may be indexed.
    if settings.SITE_INDEXING:
        rules = f"Allow: /\nDisallow: /tablo/\nDisallow: {reverse('login')}"
    else:
        rules = "Disallow: /"
    return HttpResponse(f"User-agent: *\n{rules}\n", content_type="text/plain")
