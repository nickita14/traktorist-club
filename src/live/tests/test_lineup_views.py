"""The lineup and collection screens, the sheets of the board (start with unpaid entries, a
player's row, bust confirmation) and late entries on the seating page."""

import re
import uuid

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from club.models import Game, Result, SeasonKind
from club.tests.factories import make_player
from live import actions, views
from live.models import LiveAction
from live.tests.conftest import key, lineup_game, live_game, seat
from live.views import bust_lines

pytestmark = pytest.mark.django_db

HTMX = {"HTTP_HX_REQUEST": "true", "HTTP_HX_TARGET": "board"}


@pytest.fixture
def org(client, organizer):
    client.force_login(organizer)
    return client


def act(client, game, name, *, result=None, **extra):
    data = {"key": str(uuid.uuid4())} | extra
    if result is not None:
        data["result"] = result.pk
    return client.post(reverse("live:act", args=[game.pk, name]), data, **HTMX)


def board(client, game, **params) -> str:
    return client.get(reverse("live:board", args=[game.pk]), params).text


def stage(game) -> str:
    game.refresh_from_db()
    return game.live_stage


def text(html: str) -> str:
    """The visible words of a fragment, tags dropped and whitespace squeezed."""
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def form_values(html: str, url: str, **having) -> dict:
    """The hidden fields of the form that posts to ``url`` with the fields ``having``: what a
    phone showing ``html`` would send."""
    forms = re.findall(rf'<form\b[^>]*hx-post="{re.escape(url)}"[^>]*>(.*?)</form>', html, re.S)
    for form in forms:
        values = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form))
        if all(values.get(name) == str(value) for name, value in having.items()):
            return values
    raise AssertionError(f"no form for {url} with {having}")


@pytest.fixture
def lineup():
    game = lineup_game(SeasonKind.TOUR, entry_price=100)
    return game, seat(game, "Альфа", "Браво", "Чарли")


@pytest.fixture
def collect(lineup):
    game, results = lineup
    actions.advance_stage(game.pk, key(), None, "lineup")
    return game, results


class TestLineupScreen:
    def test_heading_steps_and_list(self, org, lineup):
        game, _ = lineup
        game.location = "Гараж"
        game.save()

        page = board(org, game)

        words = text(page)
        assert "Посадка" in words and "Идёт игра" not in words
        assert "Турниры 2026 · Пн, 28.09.2026 · Гараж" in words
        assert "Турнир № 1" in words
        assert re.search(
            r'<li aria-current="step">\s*<span><span><span class="font-num">1</span> · Состав', page
        )
        assert "За столом · 3" in words and "Вход 100" in words
        assert page.count('aria-label="Убрать: ') == 3
        assert "без следа" in words
        assert "Состав верен · к сбору" in words
        assert 'href="' + reverse("live:cancel", args=[game.pk]) + '"' in page

    def test_numbered_in_seating_order(self, org, lineup):
        game, _ = lineup
        seat(game, "Аврора")
        words = text(board(org, game))
        assert words.index("1 Альфа") < words.index("2 Браво") < words.index("4 Аврора")

    def test_quick_add_recent_players(self, org, lineup):
        game, _ = lineup
        make_player("Дельта")
        page = board(org, game)
        assert 'aria-label="Посадить Дельта"' in page
        assert 'aria-label="Посадить Альфа"' not in page  # already seated

    def test_search_filters_and_seating_keeps_it(self, org, lineup):
        game, _ = lineup
        make_player("Дельта")
        echo = make_player("Эхо")
        page = board(org, game, q="дел")
        assert 'aria-label="Посадить Дельта"' in page and "Эхо" not in page

        response = org.post(
            reverse("live:seat", args=[game.pk]),
            {"key": str(uuid.uuid4()), "player": echo.pk, "q": "дел"},
            **HTMX,
        )

        assert game.results.filter(player=echo).exists()
        assert 'aria-label="Посадить Дельта"' in response.text
        assert 'aria-label="Посадить Эхо"' not in response.text

    def test_list_rows_show_name_and_nickname(self, org, lineup):
        game, _ = lineup
        make_player("Дмитрий", nickname="Трактор")
        make_player("Ион")
        page = board(org, game)
        assert (
            '<span class="live-name">Дмитрий</span> <span class="live-nick">Трактор</span>' in page
        )
        assert 'aria-label="Посадить Дмитрий (Трактор)"' in page
        # No nickname, no empty muted span.
        assert re.search(r'<span class="live-name">Ион</span></span>', page)
        # The new player is a button of its own, under the list.
        assert page.index("Посадить Ион") < page.index("+ Новый игрок")
        assert "Никого не нашли" not in page

    @pytest.mark.parametrize(
        ("query", "found", "missed"),
        [
            ("ио", "Ion Ceban", "Ivan Rusu"),  # Cyrillic query, Latin name
            ("ivan", "Иван Петров", "Ion Ceban"),  # Latin query, Cyrillic name
            ("stefan", "Ștefan Ţurcanu", "Ion Ceban"),  # diacritics ignored
            ("цуркану", "Ștefan Ţurcanu", "Ion Ceban"),
            ("чобан", "Vasile Ciobanu", "Ion Ceban"),  # the Romanian reading
            ("трак", "Дмитрий", "Ion Ceban"),  # the nickname
        ],
    )
    def test_search_in_any_alphabet(self, org, lineup, query, found, missed):
        game, _ = lineup
        for name in ("Ion Ceban", "Ivan Rusu", "Иван Петров", "Ștefan Ţurcanu", "Vasile Ciobanu"):
            make_player(name)
        make_player("Дмитрий", nickname="Трактор")
        page = board(org, game, q=query)
        assert f'<span class="live-name">{found}</span>' in page
        assert f'<span class="live-name">{missed}</span>' not in page

    def test_search_skips_seated_players(self, org, lineup):
        game, _ = lineup
        make_player("Alfa")
        page = board(org, game, q="альф")
        assert 'aria-label="Посадить Alfa"' in page
        assert 'aria-label="Посадить Альфа"' not in page  # already at the table

    def test_nothing_found(self, org, lineup):
        game, _ = lineup
        page = board(org, game, q="Зорро")
        assert '<p class="mt-3 text-muted italic">Никого не нашли.</p>' in page
        assert "Посадить " not in page
        # "+ Новый игрок" takes the search along and starts the name with it.
        new = re.search(r"<button[^>]*>\+ Новый игрок</button>", page).group()
        assert 'hx-include="#search"' in new
        assert reverse("live:seat_new", args=[game.pk]) in new
        sheet = org.get(reverse("live:seat_new", args=[game.pk]), {"q": " Зорро "}).text
        assert 'name="name" maxlength="100" value="Зорро"' in sheet

    def test_new_player_sheet_without_search(self, org, lineup):
        game, _ = lineup
        sheet = org.get(reverse("live:seat_new", args=[game.pk])).text
        assert 'name="name" maxlength="100" value=""' in sheet

    def test_search_input(self, org, lineup):
        game, _ = lineup
        field = re.search(r'<input id="search"[^>]*>', board(org, game, q="ио")).group()
        for attribute in (
            'placeholder="имя или ник"',
            'value="ио"',
            'autocomplete="off"',
            'autocapitalize="off"',
            'spellcheck="false"',
            'enterkeyhint="search"',
            'hx-preserve="true"',
        ):
            assert attribute in field

    def test_start_is_disabled_with_one_player(self, org):
        game = lineup_game(SeasonKind.CASH)
        seat(game, "Альфа")
        page = board(org, game)
        assert re.search(r"disabled>Состав верен · к сбору<", page)

    def test_unseat_from_the_list(self, org, lineup):
        game, (alpha, *_) = lineup
        response = act(org, game, "unseat", result=alpha)
        assert response.status_code == 200
        assert not Result.objects.filter(pk=alpha.pk).exists()
        assert "Убран из состава: Альфа" in response.text
        assert "За столом · 2" in text(response.text)

    def test_to_the_collection(self, org, lineup):
        game, _ = lineup
        response = act(org, game, "stage", **{"from": "lineup", "to": "collect"})
        assert stage(game) == Game.Stage.COLLECT
        assert "К сбору" in response.text

    def test_query_count(self, org, django_assert_num_queries):
        def check(players):
            game = lineup_game(SeasonKind.TOUR)
            seat(game, *(f"Игрок {players} {i}" for i in range(players)))
            # session, user, organizer check; game, results, totals, number, candidates; the
            # effective theme (live.themes.effective_theme_label, tournaments only)
            with django_assert_num_queries(9):
                assert org.get(reverse("live:board", args=[game.pk])).status_code == 200
            game.delete()
            game.season.delete()

        check(3)
        check(12)

    @pytest.mark.parametrize("query", ["", "ио", "Зорро"])
    def test_query_count_with_a_search(self, org, lineup, django_assert_num_queries, query):
        game, _ = lineup
        for name in ("Ion Ceban", "Ivan Rusu", "Иван Петров", "Ștefan Ţurcanu"):
            make_player(name)
        # The same 9 as above: the search runs in Python over the one candidates query.
        with django_assert_num_queries(9):
            assert org.get(reverse("live:board", args=[game.pk]), {"q": query}).status_code == 200

    def test_search_keeps_the_limits(self, org, lineup):
        game, _ = lineup
        for i in range(40):
            make_player(f"Ion {i:02}")
        assert board(org, game).count('aria-label="Посадить ') == views.QUICK_ADD
        page = board(org, game, q="ио")
        assert page.count('aria-label="Посадить ') == views.SEAT_CANDIDATES


class TestCollectScreen:
    def test_totals(self, org, collect):
        game, (alpha, *_) = collect
        actions.set_paid(game.pk, key(), None, alpha.pk, True)

        page = board(org, game)

        strip = text(re.search(r'<dl id="collect-totals".*?</dl>', page, re.S).group())
        assert strip == "К сбору 300 Собрано 100 Не сдали 2"
        assert '<dd class="stat-value text-accent">2</dd>' in page

    def test_nobody_unpaid(self, org, collect):
        game, results = collect
        for result in results:
            actions.set_paid(game.pk, key(), None, result.pk, True)
        page = board(org, game)
        assert "Собрано 300 Не сдали ·" in text(page)
        assert 'class="stat-value text-accent"' not in page
        # Everyone paid: the button starts the game at once.
        assert f'name="to" value="{Game.Stage.REBUYS}"' in page
        assert reverse("live:begin", args=[game.pk]) not in page

    def test_accept_and_clear_without_a_row(self, org, collect):
        """A form without ``row`` (a screen from before it) still gets the whole board."""
        game, (alpha, *_) = collect
        accept = reverse("live:act", args=[game.pk, "paid-on"])
        unpay = reverse("live:unpay", args=[game.pk, alpha.pk])
        page = board(org, game)
        assert page.count(accept) == 3
        assert "entry-mark" not in page and unpay not in page

        response = act(org, game, "paid-on", result=alpha)

        alpha.refresh_from_db()
        assert alpha.entry_paid and alpha.buyin == 100
        assert '<section id="board"' in response.text and "HX-Reswap" not in response
        # The paid row has a mark, not a button; its name opens the sheet that clears it.
        assert response.text.count(accept) == 2
        assert response.text.count('class="entry-mark"') == 1
        assert response.text.count(unpay) == 1
        assert "aria-pressed" not in response.text

        response = act(org, game, "paid-off", result=alpha)

        alpha.refresh_from_db()
        assert not alpha.entry_paid
        assert '<section id="board"' in response.text and response.text.count(accept) == 3

    def test_back_to_the_lineup(self, org, collect):
        game, _ = collect
        page = board(org, game)
        assert "← Состав" in page
        act(org, game, "stage", **{"from": "collect", "to": "lineup"})
        assert stage(game) == Game.Stage.LINEUP

    def test_start_opens_the_sheet_while_someone_is_unpaid(self, org, collect):
        game, _ = collect
        assert reverse("live:begin", args=[game.pk]) in board(org, game)

    def test_query_count(self, org, django_assert_num_queries):
        def check(players):
            game = lineup_game(SeasonKind.CASH)
            seat(game, *(f"Игрок {players} {i}" for i in range(players)))
            actions.advance_stage(game.pk, key(), None, "lineup")
            # session, user, organizer check; game, results, totals, number
            with django_assert_num_queries(7):
                assert org.get(reverse("live:board", args=[game.pk])).status_code == 200
            game.delete()
            game.season.delete()

        check(3)
        check(12)


@pytest.fixture(params=[SeasonKind.TOUR, SeasonKind.CASH])
def table(request):
    """A tournament (entry 100) or cash game (step 50) collecting, three players unpaid."""
    game = lineup_game(request.param, entry_price=100)
    results = seat(game, "Альфа", "Браво", "Чарли")
    actions.advance_stage(game.pk, key(), None, "lineup")
    game.refresh_from_db()
    return game, results


class TestCollectTaps:
    """An entry mark with ``row=1``: the answer is the tapped row, the totals, the bar and the
    toast, so the next taps of a fast organizer still land on the buttons they aimed at."""

    @staticmethod
    def url(game, name="paid-on"):
        return reverse("live:act", args=[game.pk, name])

    def tap(self, client, game, html, result):
        """Press "Принять" of ``result`` as ``html`` shows it."""
        values = form_values(html, self.url(game), result=result.pk)
        return client.post(self.url(game), values, **HTMX)

    @staticmethod
    def undo(client, html):
        """Press "отменить" in the toast of ``html``."""
        (url,) = re.findall(r'hx-post="([^"]*/undo/\d+/)"', html)
        return client.post(url, **HTMX)

    @staticmethod
    def totals(html) -> str:
        return text(re.search(r'<dl id="collect-totals".*?</dl>', html, re.S).group())

    @staticmethod
    def assert_partial(response, result):
        """Only ``result``'s row and the shared pieces, each out of band, nothing swapped."""
        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert re.findall(r'id="entry-(\d+)"', response.text) == [str(result.pk)]
        assert 'id="board"' not in response.text
        for piece in (f"entry-{result.pk}", "collect-totals", "collect-bar", "toast"):
            (tag,) = re.findall(rf'<[^>]*\bid="{piece}"[^>]*>', response.text)
            assert 'hx-swap-oob="true"' in tag

    def test_answers_with_the_tapped_row(self, org, table):
        game, (alpha, *_) = table
        entry = actions.entry_amount(game.season)

        response = self.tap(org, game, board(org, game), alpha)

        self.assert_partial(response, alpha)
        alpha.refresh_from_db()
        assert (alpha.entry_paid, alpha.buyin) == (True, entry)
        assert 'class="entry-mark"' in response.text
        assert self.url(game) not in response.text  # nothing left to press twice
        assert "Браво" not in response.text and "Чарли" not in response.text
        assert self.totals(response.text) == f"К сбору {3 * entry} Собрано {entry} Не сдали 2"
        assert f"Вход принят: Альфа, {entry}" in response.text
        assert reverse("live:begin", args=[game.pk]) in response.text
        assert 'id="sheet"' not in response.text

    def test_last_player_frees_the_start(self, org, table):
        game, results = table
        page = board(org, game)
        for result in results:
            response = self.tap(org, game, page, result)

        self.assert_partial(response, results[-1])
        assert reverse("live:begin", args=[game.pk]) not in response.text
        play = actions.play_stage(game.season)
        start = form_values(response.text, self.url(game, "stage"), to=play)
        org.post(self.url(game, "stage"), start, **HTMX)
        assert stage(game) == play

    def test_a_stale_screen_is_not_refused(self, org, table):
        """The second tap is sent from the screen as it was before the first one's answer."""
        game, (alpha, bravo, charlie) = table
        before = board(org, game)

        first = self.tap(org, game, before, alpha)
        second = self.tap(org, game, before, bravo)

        for response, result in ((first, alpha), (second, bravo)):
            self.assert_partial(response, result)
            assert "toast-warn" not in response.text
        assert set(game.results.filter(entry_paid=True)) == {alpha, bravo}
        assert "Не сдали 1" in self.totals(second.text)

        # The bar that came with the second answer is fresh: its stage change goes through.
        back = form_values(second.text, self.url(game, "stage"), to="lineup")
        assert back["from"] == "collect"
        response = org.post(self.url(game, "stage"), back, **HTMX)
        assert "toast-warn" not in response.text
        assert stage(game) == Game.Stage.LINEUP

    def test_undo_from_the_answer(self, org, table):
        game, (alpha, bravo, _) = table
        before = board(org, game)
        self.tap(org, game, before, alpha)
        response = self.undo(org, self.tap(org, game, before, bravo).text)

        assert "toast-warn" not in response.text
        assert '<section id="board"' in response.text
        assert set(game.results.filter(entry_paid=True)) == {alpha}

    def test_same_key_twice_records_once(self, org, table):
        game, (alpha, *_) = table
        before = board(org, game)
        self.tap(org, game, before, alpha)

        response = self.tap(org, game, before, alpha)

        self.assert_partial(response, alpha)
        assert "Уже записано: Вход принят: Альфа" in response.text
        assert "toast-warn" not in response.text
        assert 'class="entry-mark"' in response.text
        assert game.live_actions.filter(kind=LiveAction.Kind.PAID_ON).count() == 1

    def test_another_phone_took_the_money(self, org, table):
        game, (alpha, *_) = table
        before = board(org, game)
        actions.set_paid(game.pk, key(), None, alpha.pk, True)

        response = self.tap(org, game, before, alpha)

        self.assert_partial(response, alpha)
        assert "toast-warn" in response.text and "вход уже принят" in response.text
        # The row shows what is recorded, not what the stale screen held.
        assert 'class="entry-mark"' in response.text
        assert game.live_actions.filter(kind=LiveAction.Kind.PAID_ON).count() == 1

    def test_resend_after_an_undo_writes_nothing(self, org, table):
        """A tap kept by a phone without an answer, sent again after the mark was undone."""
        game, (alpha, *_) = table
        before = board(org, game)
        self.undo(org, self.tap(org, game, before, alpha).text)

        response = self.tap(org, game, before, alpha)

        self.assert_partial(response, alpha)
        alpha.refresh_from_db()
        assert alpha.entry_paid is False
        assert 'class="entry-mark"' not in response.text
        assert form_values(response.text, self.url(game), result=alpha.pk)["row"] == "1"
        assert "/undo/" not in response.text
        assert game.live_actions.filter(kind=LiveAction.Kind.PAID_ON).count() == 1

    def test_clearing_the_mark(self, org, table):
        game, (alpha, *_) = table
        actions.set_paid(game.pk, key(), None, alpha.pk, True)
        sheet = org.get(reverse("live:unpay", args=[game.pk, alpha.pk])).text
        clear = self.url(game, "paid-off")

        response = org.post(clear, form_values(sheet, clear, result=alpha.pk), **HTMX)

        self.assert_partial(response, alpha)
        alpha.refresh_from_db()
        assert alpha.entry_paid is False
        assert game.live_actions.filter(kind=LiveAction.Kind.PAID_OFF).count() == 1
        assert "Вход не сдан: Альфа" in response.text
        assert re.search(r'<div id="sheet" hx-swap-oob="true">\s*</div>', response.text)

        self.undo(org, response.text)

        alpha.refresh_from_db()
        assert alpha.entry_paid is True

    @pytest.mark.parametrize("back", [False, True])
    def test_another_phone_moved_on(self, org, table, back):
        """The money is taken either way; the stale collection screen is replaced as a whole."""
        game, (alpha, *_) = table
        before = board(org, game)
        to = "lineup" if back else actions.play_stage(game.season)
        actions.advance_stage(game.pk, key(), None, "collect", to)

        response = self.tap(org, game, before, alpha)

        alpha.refresh_from_db()
        assert alpha.entry_paid is True
        assert "HX-Reswap" not in response
        assert '<section id="board"' in response.text
        assert "toast-warn" not in response.text
        assert 'id="collect-bar"' not in response.text

    def test_finished_game_sends_the_phone_away(self, org, table):
        game, (alpha, *_) = table
        before = board(org, game)
        Game.objects.filter(pk=game.pk).update(live_stage="")

        response = self.tap(org, game, before, alpha)

        assert response["HX-Redirect"] == reverse("game_detail", args=[game.pk])
        alpha.refresh_from_db()
        assert alpha.entry_paid is False

    @pytest.mark.parametrize("posted", ["", "0", "999999999"])
    def test_no_such_row(self, org, table, posted):
        """A player taken off on another phone: the whole board, so the stale row goes away."""
        game, _ = table
        data = {"key": str(uuid.uuid4()), "row": "1", "result": posted}
        response = org.post(self.url(game), data, **HTMX)
        assert "HX-Reswap" not in response
        assert '<section id="board"' in response.text
        assert "toast-warn" in response.text and "Этого игрока нет в игре." in response.text
        assert response.text.count('id="entry-') == 3

    def test_query_count(self, org):
        def count(players):
            game = lineup_game(SeasonKind.CASH)
            alpha, *_ = seat(game, *(f"Игрок {players} {i}" for i in range(players)))
            actions.advance_stage(game.pk, key(), None, "lineup")
            with CaptureQueriesContext(connection) as queries:
                assert act(org, game, "paid-on", result=alpha, row="1").status_code == 200
            game.delete()
            game.season.delete()
            return len(queries)

        few = count(3)
        # session, user, organizer check; the action (savepoint, lock, key, row, update, reread,
        # log, release); game, totals, row
        assert few <= 14
        assert count(12) == few


class TestUnpaySheet:
    def test_asks_before_clearing(self, org, table):
        game, (alpha, *_) = table
        actions.set_paid(game.pk, key(), None, alpha.pk, True)
        logged = game.live_actions.count()

        response = org.get(reverse("live:unpay", args=[game.pk, alpha.pk]))

        words = text(response.text)
        entry = actions.entry_amount(game.season)
        assert "Альфа" in words
        assert f"Вход {entry} отмечен как сданный. Снять отметку?" in words
        values = form_values(response.text, reverse("live:act", args=[game.pk, "paid-off"]))
        assert (values["result"], values["row"]) == (str(alpha.pk), "1")
        assert re.search(r"<button[^>]*data-close-sheet[^>]*>Отмена</button>", response.text)
        # Looking changes nothing.
        alpha.refresh_from_db()
        assert alpha.entry_paid is True
        assert game.live_actions.count() == logged

    def test_no_longer_paid(self, org, table):
        game, (alpha, *_) = table
        sheet = org.get(reverse("live:unpay", args=[game.pk, alpha.pk])).text
        assert "Отметки уже нет." in text(sheet)
        assert "Закрыть" in text(sheet) and "Отмена" not in text(sheet)
        assert "<form" not in sheet

    def test_another_games_row(self, org, table):
        game, _ = table
        other = live_game(
            SeasonKind.CASH if game.season.kind == SeasonKind.TOUR else SeasonKind.TOUR
        )
        (delta,) = seat(other, "Дельта")
        assert org.get(reverse("live:unpay", args=[game.pk, delta.pk])).status_code == 404

    def test_finished_game(self, org, table):
        game, (alpha, *_) = table
        Game.objects.filter(pk=game.pk).update(live_stage="")
        assert org.get(reverse("live:unpay", args=[game.pk, alpha.pk])).status_code == 404

    def test_organizers_only(self, client, table):
        game, (alpha, *_) = table
        url = reverse("live:unpay", args=[game.pk, alpha.pk])
        assert client.get(url)["Location"].startswith(reverse("admin:login"))
        client.force_login(User.objects.create_user("test-guest", is_staff=True))
        assert client.get(url).status_code == 403


class TestBeginSheet:
    def test_lists_exactly_the_unpaid(self, org, collect):
        game, (alpha, bravo, charlie) = collect
        actions.set_paid(game.pk, key(), None, bravo.pk, True)

        sheet = org.get(reverse("live:begin", args=[game.pk])).text

        words = text(sheet)
        assert "Начать игру" in words and "2 не сдали" in words
        assert "Альфа" in words and "Чарли" in words and "Браво" not in words
        assert "Закупка всё равно засчитана" in words
        assert "К сбору" in words and "Начать всё равно" in words
        assert f'name="to" value="{Game.Stage.REBUYS}"' in sheet

    def test_one_unpaid_is_singular(self, org, collect):
        game, (alpha, bravo, charlie) = collect
        for result in (alpha, bravo):
            actions.set_paid(game.pk, key(), None, result.pk, True)
        assert "1 не сдал" in text(org.get(reverse("live:begin", args=[game.pk])).text)

    def test_start_anyway(self, org, collect):
        game, _ = collect
        act(org, game, "stage", **{"from": "collect", "to": "rebuys"})
        assert stage(game) == Game.Stage.REBUYS
        assert game.results.filter(entry_paid=False).count() == 3


class TestAfterTheStart:
    @pytest.fixture
    def playing(self, collect):
        game, results = collect
        actions.set_paid(game.pk, key(), None, results[0].pk, True)
        actions.advance_stage(game.pk, key(), None, "collect")
        return game, results

    def test_unpaid_line_on_the_board(self, org, playing):
        game, _ = playing
        words = text(board(org, game))
        assert words.count("не сдал 100 · принять") == 2

    def test_unpaid_line_stays_after_a_bust(self, org, playing):
        game, (_, bravo, _) = playing
        actions.eliminate(game.pk, key(), None, bravo.pk)
        page = board(org, game)
        assert text(page).count("не сдал 100 · принять") == 2

    def test_player_sheet_accepts_the_money(self, org, playing):
        game, (_, bravo, _) = playing
        sheet = org.get(reverse("live:player", args=[game.pk, bravo.pk])).text
        assert "Принять вход 100" in text(sheet)
        assert "paid-on" in sheet

        act(org, game, "paid-on", result=bravo)

        bravo.refresh_from_db()
        assert bravo.entry_paid
        assert text(board(org, game)).count("не сдал 100") == 1

    def test_never_seated_is_offered_only_while_allowed(self, org, playing):
        game, (alpha, bravo, _) = playing
        url = reverse("live:player", args=[game.pk, bravo.pk])
        sheet = org.get(url).text
        assert "Не садился · убрать" in sheet and "hx-confirm" in sheet

        actions.rebuy(game.pk, key(), None, bravo.pk)

        assert "Не садился" not in org.get(url).text
        response = act(org, game, "unseat", result=bravo)
        assert "уже в игре: убрать нельзя" in response.text
        assert Result.objects.filter(pk=bravo.pk).exists()

    def test_never_seated_removes_the_row(self, org, playing):
        game, (alpha, *_) = playing
        act(org, game, "unseat", result=alpha)
        assert not Result.objects.filter(pk=alpha.pk).exists()

    def test_finished_games_have_no_sheets(self, org, playing):
        game, (alpha, *_) = playing
        Game.objects.filter(pk=game.pk).update(live_stage="")
        assert org.get(reverse("live:player", args=[game.pk, alpha.pk])).status_code == 404


class TestBustConfirmation:
    def tournament(self, players, **season):
        game = live_game(SeasonKind.TOUR, **season)
        return game, seat(game, *(f"Игрок {i}" for i in range(1, players + 1)))

    @pytest.mark.parametrize(("paid_places", "first_sheet"), [(3, 4), (2, 3)])
    def test_final_stage_sheet_only_near_the_money(self, org, paid_places, first_sheet):
        weights = ",".join(["1"] * paid_places)
        game, results = self.tournament(6, paid_places=paid_places, payout_weights=weights)
        Game.objects.filter(pk=game.pk).update(live_stage=Game.Stage.FINAL)
        for result in results[: 6 - first_sheet - 1]:
            actions.eliminate(game.pk, key(), None, result.pk)
        # One above the threshold: the button acts at once and carries the place it shows.
        page = board(org, game)
        assert reverse("live:bust", args=[game.pk, results[-1].pk]) not in page
        assert f'name="place" value="{first_sheet + 1}"' in page

        actions.eliminate(game.pk, key(), None, results[6 - first_sheet - 1].pk)

        page = board(org, game)
        assert reverse("live:bust", args=[game.pk, results[-1].pk]) in page

    def test_rebuy_stage_always_asks(self, org):
        game, results = self.tournament(8)
        page = board(org, game)
        for result in results:
            assert reverse("live:bust", args=[game.pk, result.pk]) in page
        assert 'name="place" value="8"' not in page

    def test_addon_stage_has_no_bust(self, org):
        game, results = self.tournament(8)
        Game.objects.filter(pk=game.pk).update(live_stage=Game.Stage.ADDON)
        page = board(org, game)
        assert reverse("live:bust", args=[game.pk, results[0].pk]) not in page
        assert reverse("live:act", args=[game.pk, "eliminate"]) not in page

    def test_rebuy_stage_far_from_the_money(self, org):
        game, results = self.tournament(8, rebuy_price=50)
        sheet = org.get(reverse("live:bust", args=[game.pk, results[0].pk])).text
        words = text(sheet)
        assert "Ребаи ещё открыты. Игрок 1 выбывает без ребая?" in words
        assert '<span class="bust-place-number">8</span>' in sheet
        assert "место." in words
        assert "без выплаты" not in words and "в призах" not in words
        assert 'Выбыл · <span class="font-num">8</span>-е место' in sheet
        assert 'name="place" value="8"' in sheet
        assert reverse("live:act", args=[game.pk, "rebuy"]) in sheet
        assert 'Ребай <span class="font-num">+50</span>' in sheet
        assert re.search(r"<button[^>]*data-close-sheet autofocus>Отмена</button>", sheet)
        # Two fresh keys: the bust and the rebuy are separate requests.
        keys = re.findall(r'name="key" value="([^"]+)"', sheet)
        assert len(set(keys)) == 2

    def test_rebuy_stage_near_the_money_one_sheet(self, org):
        game, results = self.tournament(4)
        words = text(org.get(reverse("live:bust", args=[game.pk, results[0].pk])).text)
        assert "Ребаи ещё открыты. Игрок 1 выбывает без ребая?" in words
        assert "место, первое без выплаты." in words
        assert "В игре останутся трое, все в призах." in words

    def test_label_is_the_nickname(self, org):
        game = live_game(SeasonKind.TOUR)
        player = make_player("Иван Тестов", nickname="Ваня")
        result = actions.seat(game.pk, key(), None, player.pk, paid=False).action.result
        seat(game, *(f"Игрок {i}" for i in range(1, 8)))
        words = text(org.get(reverse("live:bust", args=[game.pk, result.pk])).text)
        assert "Ребаи ещё открыты. Ваня выбывает без ребая?" in words

    def test_final_stage_sheet_has_no_rebuy(self, org):
        game, results = self.tournament(4)
        Game.objects.filter(pk=game.pk).update(live_stage=Game.Stage.FINAL)
        sheet = org.get(reverse("live:bust", args=[game.pk, results[0].pk])).text
        assert "Ребаи ещё открыты" not in sheet
        assert reverse("live:act", args=[game.pk, "rebuy"]) not in sheet
        assert "autofocus" not in sheet

    def test_rebuy_from_the_sheet(self, org):
        game, results = self.tournament(8, rebuy_price=50)
        before = results[0].buyin
        response = act(org, game, "rebuy", result=results[0])
        assert "toast-warn" not in response.text
        results[0].refresh_from_db()
        assert (results[0].buyin, results[0].rebuys) == (before + 50, 1)
        assert results[0].out_order is None

    def test_bust_from_the_sheet_far_from_the_money(self, org):
        game, results = self.tournament(8)
        act(org, game, "eliminate", result=results[0], place="8")
        results[0].refresh_from_db()
        assert results[0].out_order == 1

    def test_rebuy_refused_after_the_stage_moved_on(self, org):
        game, results = self.tournament(8)
        sheet = org.get(reverse("live:bust", args=[game.pk, results[0].pk])).text
        rebuy_key = re.findall(r'name="key" value="([^"]+)"', sheet)[1]
        actions.advance_stage(game.pk, key(), None, Game.Stage.REBUYS)
        before = (results[0].buyin, results[0].rebuys)
        response = act(org, game, "rebuy", result=results[0], key=rebuy_key)
        assert "toast-warn" in response.text and "Ребаи закрыты." in response.text
        assert 'id="board"' in response.text
        results[0].refresh_from_db()
        assert (results[0].buyin, results[0].rebuys) == before

    def test_first_place_without_payout(self, org):
        game, results = self.tournament(4)
        sheet = org.get(reverse("live:bust", args=[game.pk, results[0].pk])).text
        words = text(sheet)
        assert "Подтвердите выбывание" in words
        assert "Игрок 1" in words
        assert '<span class="bust-place-number">4</span>' in sheet
        assert "место, первое без выплаты." in words
        assert "В игре останутся трое, все в призах." in words
        assert 'Выбыл · <span class="font-num">4</span>-е место' in sheet
        assert 'name="place" value="4"' in sheet

    def test_prize_place(self, org):
        game, results = self.tournament(4)
        actions.eliminate(game.pk, key(), None, results[0].pk)
        sheet = org.get(reverse("live:bust", args=[game.pk, results[1].pk])).text
        assert "место, в призах." in text(sheet)
        assert 'Выбыл · <span class="font-num">3</span>-е место' in sheet

    def test_other_paid_places(self, org):
        game, results = self.tournament(4, paid_places=2, payout_weights="3,2")
        actions.eliminate(game.pk, key(), None, results[0].pk)
        words = text(org.get(reverse("live:bust", args=[game.pk, results[1].pk])).text)
        assert "место, первое без выплаты." in words
        assert "В игре останутся двое, все в призах." in words

    def test_confirm_records_the_bust(self, org):
        game, results = self.tournament(4)
        act(org, game, "eliminate", result=results[0], place="4")
        results[0].refresh_from_db()
        assert results[0].out_order == 1

    def test_stale_confirmation_refused(self, org):
        game, results = self.tournament(4)
        actions.eliminate(game.pk, key(), None, results[1].pk)
        response = act(org, game, "eliminate", result=results[0], place="4")
        assert "выбыл кто-то ещё" in response.text
        results[0].refresh_from_db()
        assert results[0].out_order is None


@pytest.mark.parametrize(
    ("place", "paid_places", "expected"),
    [
        (4, 3, ("место, первое без выплаты.", "В игре останутся трое, все в призах.")),
        (3, 2, ("место, первое без выплаты.", "В игре останутся двое, все в призах.")),
        (2, 1, ("место, первое без выплаты.", "В игре останется 1 игрок, в призах.")),
        (12, 11, ("место, первое без выплаты.", "В игре останутся 11 игроков, все в призах.")),
        (3, 3, ("место, в призах.", "")),
        (2, 3, ("место, в призах.", "")),
        (5, 3, ("место.", "")),
        (12, 3, ("место.", "")),
    ],
)
def test_bust_lines(place, paid_places, expected):
    assert bust_lines(place, paid_places) == (*expected, "")


def test_bust_lines_while_rebuys_are_open():
    lines = bust_lines(4, 3, rebuys_open=True, label="Марина")
    assert lines.rebuy == "Ребаи ещё открыты. Марина выбывает без ребая?"
    assert lines.line == "место, первое без выплаты."


class TestSeatingAfterTheStart:
    def test_candidate_opens_the_late_sheet(self, org):
        game = live_game(SeasonKind.TOUR)
        delta = make_player("Дельта")
        page = org.get(reverse("live:seating", args=[game.pk])).text
        assert reverse("live:late", args=[game.pk, delta.pk]) in page

        sheet = text(org.get(reverse("live:late", args=[game.pk, delta.pk])).text)

        assert "Посадить · внёс 50" in sheet and "Посадить · не сдал" in sheet

    @pytest.mark.parametrize("paid", ["1", "0"])
    def test_seat_paid_or_not(self, org, paid):
        game = live_game(SeasonKind.CASH)
        delta = make_player("Дельта")
        response = org.post(
            reverse("live:seat", args=[game.pk]),
            {"key": str(uuid.uuid4()), "player": delta.pk, "paid": paid},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="player-list",
        )
        assert response.status_code == 200
        assert game.results.get(player=delta).entry_paid is (paid == "1")
        assert 'id="sheet" hx-swap-oob="true"' in response.text

    def test_new_player_form_has_both_buttons(self, org):
        game = live_game(SeasonKind.TOUR)
        page = text(org.get(reverse("live:seating", args=[game.pk])).text)
        assert "Посадить · внёс 50" in page and "Посадить · не сдал" in page

    def test_new_player_paid(self, org):
        game = live_game(SeasonKind.TOUR)
        org.post(
            reverse("live:seat_new", args=[game.pk]),
            {"key": str(uuid.uuid4()), "name": "Дельта", "nickname": "", "paid": "1"},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="player-list",
        )
        assert game.results.get(player__name="Дельта").entry_paid

    def test_closed_during_the_collection(self, org, collect):
        game, _ = collect
        page = org.get(reverse("live:seating", args=[game.pk])).text
        assert "вернитесь к составу" in page


class TestNewPlayerInTheLineup:
    def test_sheet_and_seat(self, org, lineup):
        game, _ = lineup
        sheet = org.get(reverse("live:seat_new", args=[game.pk])).text
        assert 'hx-target="#board"' in sheet and "Создать и посадить" in sheet
        form_key = re.search(r'name="key" value="([^"]+)"', sheet).group(1)

        response = org.post(
            reverse("live:seat_new", args=[game.pk]),
            {"key": form_key, "name": "Дельта", "nickname": "Дед"},
            **HTMX,
        )

        result = game.results.get(player__name="Дельта")
        assert result.entry_paid is False
        assert '<section id="board"' in response.text
        assert 'id="new-player" hx-swap-oob' not in response.text

    def test_errors_stay_in_the_sheet(self, org, lineup):
        game, (alpha, *_) = lineup
        response = org.post(
            reverse("live:seat_new", args=[game.pk]),
            {"key": str(uuid.uuid4()), "name": alpha.player.name, "nickname": ""},
            **HTMX,
        )
        assert response["HX-Retarget"] == "#new-player"
        assert 'hx-target="#board"' in response.text
        assert '<h2 class="live-heading">Новый игрок</h2>' not in response.text


class TestCancelBeforePlay:
    def test_page_allows_it_with_players(self, org, lineup):
        game, _ = lineup
        words = text(org.get(reverse("live:cancel", args=[game.pk])).text)
        assert "Игра удалится вместе с составом" in words
        assert "отменить нельзя" not in words

    def test_cancel(self, org, lineup):
        game, _ = lineup
        response = act(org, game, "cancel")
        assert response["HX-Redirect"] == reverse("live:index")
        assert not Game.objects.filter(pk=game.pk).exists()


def test_results_screen_marks_unpaid(org):
    game = live_game(SeasonKind.TOUR)
    alpha, bravo = seat(game, "Альфа", "Браво")
    actions.set_paid(game.pk, key(), None, alpha.pk, True)
    actions.advance_stage(game.pk, key(), None, "rebuys")
    actions.advance_stage(game.pk, key(), None, "addon")
    words = text(org.get(reverse("live:results", args=[game.pk])).text)
    assert words.count("не сдал 50") == 1


class TestCollectHasNoUnseat:
    def test_no_control_and_refused(self, org, collect):
        game, (alpha, *_) = collect
        page = board(org, game)
        assert "unseat" not in page and "Убрать:" not in page and "Не садился" not in page
        assert "Не садился" not in org.get(reverse("live:player", args=[game.pk, alpha.pk])).text

        response = act(org, game, "unseat", result=alpha)

        assert "Состав утверждён: вернитесь к составу" in response.text
        assert Result.objects.filter(pk=alpha.pk).exists()


class TestStaleLineupControls:
    def test_lineup_forms_post_their_stage(self, org, lineup):
        game, _ = lineup
        page = board(org, game)
        # Every "+" seat and every "убрать" carries it.
        seat_forms = page.count(reverse("live:seat", args=[game.pk]))
        unseat_forms = page.count('aria-label="Убрать: ')
        assert page.count('name="stage" value="lineup"') == seat_forms + unseat_forms
        sheet = org.get(reverse("live:seat_new", args=[game.pk])).text
        assert 'name="stage" value="lineup"' in sheet

    @pytest.fixture(params=["collect", "play"])
    def moved(self, request, lineup):
        game, results = lineup
        actions.advance_stage(game.pk, key(), None, "lineup")
        if request.param == "play":
            actions.advance_stage(game.pk, key(), None, "collect")
        return game, results

    def assert_refused(self, response, game):
        assert response.status_code == 200
        assert "toast-warn" in response.text
        assert "Пока вы смотрели, этап сменился." in response.text
        # The board comes back in the stage the game is in now.
        assert '<section id="board"' in response.text
        assert 'name="stage" value="lineup"' not in response.text

    def test_seat(self, org, moved):
        game, _ = moved
        response = org.post(
            reverse("live:seat", args=[game.pk]),
            {"key": str(uuid.uuid4()), "player": make_player("Дельта").pk, "stage": "lineup"},
            **HTMX,
        )
        self.assert_refused(response, game)
        assert game.results.count() == 3

    def test_seat_new(self, org, moved):
        game, _ = moved
        response = org.post(
            reverse("live:seat_new", args=[game.pk]),
            {"key": str(uuid.uuid4()), "name": "Дельта", "nickname": "", "stage": "lineup"},
            **HTMX,
        )
        self.assert_refused(response, game)
        assert not game.results.filter(player__name="Дельта").exists()

    def test_unseat(self, org, moved):
        game, (alpha, *_) = moved
        response = act(org, game, "unseat", result=alpha, stage="lineup")
        self.assert_refused(response, game)
        assert Result.objects.filter(pk=alpha.pk).exists()


class TestLateEntryViews:
    def test_without_paid_refused(self, org):
        game = live_game(SeasonKind.TOUR)
        response = org.post(
            reverse("live:seat", args=[game.pk]),
            {"key": str(uuid.uuid4()), "player": make_player("Дельта").pk, "stage": "rebuys"},
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="player-list",
        )
        assert "Укажите, внёс ли игрок деньги за вход." in response.text
        assert not game.results.exists()

    def test_sheets_post_their_stage(self, org):
        game = live_game(SeasonKind.TOUR)
        alpha, *_ = seat(game, "Альфа", "Браво")
        late = org.get(reverse("live:late", args=[game.pk, make_player("Дельта").pk])).text
        assert late.count('name="stage" value="rebuys"') == 2
        sheet = org.get(reverse("live:player", args=[game.pk, alpha.pk])).text
        assert 'name="stage" value="rebuys"' in sheet


class TestReturnTheEntry:
    def test_only_for_a_paid_player(self, org):
        game = live_game(SeasonKind.TOUR)
        alpha, bravo = seat(game, "Альфа", "Браво")
        actions.set_paid(game.pk, key(), None, alpha.pk, True)

        paid = org.get(reverse("live:player", args=[game.pk, alpha.pk])).text
        unpaid = org.get(reverse("live:player", args=[game.pk, bravo.pk])).text

        assert "Вход уже сдан. Верните" in text(paid)
        assert 'Верните вход <span class="font-num">50</span>.' in paid
        assert re.search(r'hx-confirm="[^"]*Верните вход 50\."', paid)
        assert "Верните" not in unpaid
