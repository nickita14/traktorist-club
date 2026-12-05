"""The blind timer on the live screens: the board strip, the structure editor, the display and
its secret link."""

import datetime
import uuid

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from club.models import Game, SeasonKind
from club.tests.factories import make_game, make_season, make_structure
from live import actions
from live.models import ActionKind, BlindTimer, LiveAction
from live.tests.conftest import key, live_game, seat
from live.tests.test_timer import FrozenClock

pytestmark = pytest.mark.django_db

ADMIN_PATH = f"/{settings.ADMIN_URL}"


@pytest.fixture
def org(client, organizer):
    client.force_login(organizer)
    return client


@pytest.fixture
def frozen(monkeypatch):
    frozen = FrozenClock()
    monkeypatch.setattr(timezone, "now", lambda: frozen.now)
    return frozen


@pytest.fixture
def timed(frozen):
    """A live tournament, three players, the test structure's timer paused at level 1."""
    game = live_game(SeasonKind.TOUR)
    seat(game, "Альфа", "Браво", "Чарли")
    actions.start_timer(game.pk, key(), None, make_structure().pk)
    return game


def timer(game) -> BlindTimer:
    return BlindTimer.objects.get(game=game)


def act(client, game, name, *, target="board", **data):
    return client.post(
        reverse("live:act", args=[game.pk, name]),
        {"key": str(uuid.uuid4())} | data,
        headers={"HX-Request": "true", "HX-Target": target},
    )


def board(client, game) -> str:
    return client.get(reverse("live:board", args=[game.pk])).text


class TestBoardStrip:
    def test_timer_replaces_the_stage_time(self, org, timed):
        page = board(org, timed)

        assert 'Уровень <span class="font-num">1</span>' in page
        assert '<span class="font-num" data-clock>20:00</span>' in page
        assert '<span class="font-num num-run">25 / 50</span>' in page
        assert 'data-remaining="1200" data-stopped' in page
        assert "Ребаи открыты до конца" in page
        assert "идёт <span" not in page  # no stage 1 elapsed line
        assert ">Пуск</button>" in page
        assert reverse("live:blinds", args=[timed.pk]) in page
        assert reverse("live:tablo", args=[timed.pk]) in page

    def test_running_with_ante(self, org, timed, frozen):
        actions.set_paused(timed.pk, key(), None, False)
        frozen.advance(minutes=45, seconds=23)

        page = board(org, timed)

        assert '<span class="font-num" data-clock>14:37</span>' in page
        assert (
            '<span class="phase-quiet">анте</span> <span class="font-num num-run">25</span>' in page
        )
        assert 'data-remaining="877">' in page
        assert ">Пауза</button>" in page
        assert '<input type="hidden" name="from" value="3">' in page

    def test_addon_break_is_suggested_but_not_applied(self, org, timed, frozen):
        actions.set_paused(timed.pk, key(), None, False)
        frozen.advance(minutes=62)

        page = board(org, timed)

        assert "По таймеру перерыв на аддон" in page
        assert "Перерыв на аддон</button>" in page
        timed.refresh_from_db()
        assert timed.live_stage == Game.Stage.REBUYS

    def test_levels_ran_out(self, org, timed, frozen):
        actions.set_paused(timed.pk, key(), None, False)
        frozen.advance(minutes=300)

        page = board(org, timed)

        assert "уровни закончились · добавьте уровень" in page
        assert f'href="{reverse("live:blinds", args=[timed.pk])}#add-level">+ Уровень</a>' in page
        assert "data-stopped" in page

    def test_without_a_timer_the_board_offers_one(self, org):
        game = live_game(SeasonKind.TOUR)
        page = board(org, game)
        assert "Подключить таймер блайндов" in page
        assert "data-timer" not in page

    def test_cash_board_has_no_timer(self, org):
        page = board(org, live_game(SeasonKind.CASH))
        assert "таймер" not in page.lower()


class TestBoardActions:
    def test_run_pause_next(self, org, timed, frozen):
        response = act(org, timed, "timer-run")
        assert "Таймер запущен" in response.text
        frozen.advance(minutes=3)

        response = act(org, timed, "timer-next", **{"from": 1})
        assert "Таймер: уровень 2 · 50 / 100" in response.text
        assert 'data-remaining="1200">' in response.text

        response = act(org, timed, "timer-pause")
        assert "Таймер: пауза, уровень 2" in response.text
        assert "отменить" in response.text

    def test_stale_next_is_a_warning(self, org, timed):
        act(org, timed, "timer-next", **{"from": 1})
        response = act(org, timed, "timer-next", **{"from": 1})
        assert "toast-warn" in response.text
        assert "Уровень уже сменился." in response.text

    def test_same_key_twice_counts_once(self, org, timed):
        same = str(uuid.uuid4())
        for _ in range(2):
            org.post(
                reverse("live:act", args=[timed.pk, "timer-next"]),
                {"key": same, "from": 1},
                headers={"HX-Request": "true", "HX-Target": "board"},
            )
        assert timer(timed).position == 2
        assert LiveAction.objects.filter(kind=ActionKind.LEVEL_NEXT).count() == 1

    def test_bad_numbers(self, org, timed):
        response = act(org, timed, "timer-next", **{"from": "x"})
        assert "Нужны целые числа." in response.text

    def test_undo_from_the_toast(self, org, timed, frozen):
        act(org, timed, "timer-run")
        frozen.advance(minutes=5)
        act(org, timed, "timer-plus")
        action = LiveAction.objects.get(kind=ActionKind.PLUS_MINUTE)

        response = org.post(
            reverse("live:undo", args=[timed.pk, action.pk]),
            headers={"HX-Request": "true", "HX-Target": "board"},
        )

        assert "Отменено: Таймер: +1 минута" in response.text
        assert '<span class="font-num" data-clock>15:00</span>' in response.text

    def test_undo_of_the_final_stage_says_the_timer_stayed(self, org, timed, frozen):
        act(org, timed, "timer-run")
        actions.advance_stage(timed.pk, key(), None, Game.Stage.REBUYS)
        frozen.advance(minutes=65)  # on the add-on break
        act(org, timed, "stage", **{"from": Game.Stage.ADDON})
        stage = LiveAction.objects.filter(kind=ActionKind.STAGE).latest("pk")
        assert timer(timed).position == 5
        act(org, timed, "timer-pause")

        response = org.post(
            reverse("live:undo", args=[timed.pk, stage.pk]),
            headers={"HX-Request": "true", "HX-Target": "board"},
        )

        assert "Этап вернули, таймер оставили как есть." in response.text
        timed.refresh_from_db()
        assert timed.live_stage == Game.Stage.ADDON
        assert timer(timed).position == 5


class TestWinnerPause:
    """The bust that leaves one player stops the clock; the toast and the strip say so."""

    def test_last_bust_pauses_the_clock(self, org, timed, frozen):
        alpha, bravo, _ = timed.results.order_by("pk")
        act(org, timed, "timer-run")
        frozen.advance(minutes=3)
        act(org, timed, "eliminate", result=alpha.pk)
        assert "Пауза" in board(org, timed)

        response = act(org, timed, "eliminate", result=bravo.pk, place=2)

        label = bravo.player.label
        assert f"Выбыл: {label}. Таймер на паузе: победитель определён." in response.text
        assert '<span class="text-accent">пауза</span>' in response.text
        assert ">Пуск<" in response.text
        assert '<span class="font-num" data-clock>17:00</span>' in response.text
        data = org.get(reverse("live:tablo_state", args=[timed.pk])).json()
        assert data["paused"] == round(frozen.now.timestamp() * 1000)
        assert data["players"] == 1

    def test_undo_says_the_clock_stays_paused(self, org, timed, frozen):
        alpha, bravo, _ = timed.results.order_by("pk")
        act(org, timed, "timer-run")
        act(org, timed, "eliminate", result=alpha.pk)
        act(org, timed, "eliminate", result=bravo.pk)
        bust = LiveAction.objects.filter(kind=ActionKind.ELIMINATE).latest("pk")
        frozen.advance(minutes=1)

        response = org.post(
            reverse("live:undo", args=[timed.pk, bust.pk]),
            headers={"HX-Request": "true", "HX-Target": "board"},
        )

        assert "Игрока вернули. Таймер на паузе: запустите его." in response.text
        assert ">Пуск<" in response.text
        assert timer(timed).paused_at is not None


class TestStructureEditor:
    def url(self, game):
        return reverse("live:blinds", args=[game.pk])

    def test_rows(self, org, timed, frozen):
        actions.set_paused(timed.pk, key(), None, False)
        frozen.advance(minutes=25)  # level 2, 5 minutes in

        page = org.get(self.url(timed)).text

        played = page.split('class="blinds-row blinds-row-played"')[1].split("</li>")[0]
        current = page.split('aria-current="step"')[1].split("</li>")[0]
        assert "<input" not in played
        assert 'aria-current="step"' in page
        # The current level is past its first minute: minutes only, blinds locked.
        assert 'name="minutes"' in current and 'name="small"' not in current
        assert 'id="small-3"' in page  # a later level stays open
        assert '<option value="1">' not in page.split('name="from"')[1].split("</select>")[0]
        for minutes in (10, 15, 20, 30):
            assert f'value="{minutes}" aria-label="По {minutes} минут"' in page
        assert 'value="200" data-big="add-big" aria-label="Малый блайнд нового уровня"' in page
        assert f'value="http://testserver/tablo/{timer(timed).display_token}/"' in page

    def test_current_blinds_open_while_paused(self, org, timed):
        current = org.get(self.url(timed)).text.split('aria-current="step"')[1].split("</li>")[0]
        assert 'name="small"' in current

    def test_edit_answers_with_its_row_only(self, org, timed):
        """The row being typed in is never swapped by its own request: the answer is the row and
        the toast, both out of band, and the row's form swaps nothing (live.js holds the row back
        while focus is in it)."""
        response = act(
            org, timed, "level-edit", target="", position=5, minutes=25, small=200, big=400,
        )  # fmt: skip

        assert '<section id="blinds"' not in response.text
        assert response.text.count("<li ") == 1
        assert '<li id="level-5" class="blinds-row" hx-swap-oob="true">' in response.text
        assert '<div id="toast" hx-swap-oob="true">' in response.text
        assert "Таймер: уровень 4 · 200 / 400, анте 25, 25 мин" in response.text  # its own ante
        assert 'id="minutes-5" class="live-input live-input-xs" type="number"' in response.text

    def test_refused_edit_answers_with_the_stored_row(self, org, timed):
        response = act(org, timed, "level-edit", target="", position=5, minutes=25, small=500,
                       big=400)  # fmt: skip

        assert "toast-warn" in response.text
        # Why, on the row too: live.js marks a row it keeps as typed (focus back in it).
        reason = "Блайнды: малый от 1 и не больше большого."
        assert (
            f'<li id="level-5" class="blinds-row" hx-swap-oob="true" data-save-refused="{reason}">'
        ) in response.text
        assert 'name="small" value="150"' in response.text  # what is stored, not what was typed

    def test_saved_row_is_not_marked_refused(self, org, timed):
        response = act(org, timed, "level-edit", target="", position=5, minutes=25, small=200,
                       big=400)  # fmt: skip
        assert "data-save-refused" not in response.text

    def test_rows_save_on_leaving_and_swap_nothing(self, org, timed):
        """The regression of the caret jump: no row may save on "change" and swap the editor."""
        page = org.get(self.url(timed)).text
        editor = page.split('<ol class="blinds-list">')[1].split("</ol>")[0]

        assert 'hx-trigger="change"' not in page
        forms = editor.count("<form ")
        assert forms == 7  # every row: nothing has been played
        assert editor.count('data-level-form hx-post="') == forms
        assert editor.count('hx-trigger="level-save" hx-swap="none" novalidate>') == forms
        assert "hx-target" not in editor
        assert "autofocus" not in page
        for position in range(1, 8):
            assert f'<li id="level-{position}" ' in editor
        assert 'name="small" value="25" data-big="big-1"' in editor
        assert editor.count('enterkeyhint="next"') == editor.count('inputmode="numeric"')

    def test_no_ante_in_the_editor(self, org, timed):
        page = org.get(self.url(timed)).text
        assert "Анте" not in page
        assert 'name="ante"' not in page
        assert "<span></span><span>Мал.</span><span>Бол.</span><span>Мин</span>" in page

    def test_edit_keeps_the_levels_ante(self, org, timed):
        act(org, timed, "level-edit", target="", position=5, minutes=25, small=200, big=400)
        level = timer(timed).levels.get(position=5)
        assert (level.small_blind, level.big_blind, level.ante) == (200, 400, 25)

    def test_posted_ante_changes_nothing(self, org, timed):
        act(org, timed, "level-edit", target="", position=5, minutes=20, small=150, big=300,
            ante=50)  # fmt: skip
        assert timer(timed).levels.get(position=5).ante == 25  # its own, kept
        act(org, timed, "level-edit", target="", position=1, minutes=20, small=25, big=50, ante=50)
        assert timer(timed).levels.get(position=1).ante == 0
        act(org, timed, "level-add", target="blinds", small=300, big=600, ante=50, minutes=15)
        assert timer(timed).levels.get(position=8).ante == 0

    @pytest.mark.parametrize(
        ("small", "big"),
        [(1_000_001, 2_000_002), (600_000, ""), (10**30, "")],  # the doubled one too
    )
    def test_blinds_have_a_ceiling(self, org, timed, small, big):
        before = list(timer(timed).levels.values_list("small_blind", "big_blind"))
        edit = act(org, timed, "level-edit", target="", position=5, minutes=20, small=small,
                   big=big)  # fmt: skip
        add = act(org, timed, "level-add", target="blinds", small=small, big=big, minutes=15)

        for response in (edit, add):
            assert response.status_code == 200
            assert "toast-warn" in response.text
            assert "Блайнды: не больше 1\u00a0000\u00a0000." in response.text
        assert list(timer(timed).levels.values_list("small_blind", "big_blind")) == before

    def test_ceiling_itself_is_allowed(self, org, timed):
        act(org, timed, "level-add", target="blinds", small=500_000, big="", minutes=15)
        level = timer(timed).levels.get(position=8)
        assert (level.small_blind, level.big_blind) == (500_000, 1_000_000)

    def test_big_blind_by_hand_is_rendered_so(self, org, timed):
        timer(timed).levels.filter(position=5).update(small_blind=100, big_blind=250)
        page = org.get(self.url(timed)).text
        assert 'name="big" value="250" data-manual aria-label' in page
        assert 'name="big" value="200" aria-label' in page  # 100 / 200 at position 3
        # And in the answer to a row's save.
        response = act(org, timed, "level-edit", target="", position=5, minutes=20, small=100,
                       big=250)  # fmt: skip
        assert 'name="big" value="250" data-manual aria-label' in response.text

    def test_empty_big_blind_is_twice_the_small(self, org, timed):
        act(org, timed, "level-edit", target="", position=5, minutes=25, small=150, big="")
        level = timer(timed).levels.get(position=5)
        assert (level.small_blind, level.big_blind) == (150, 300)

        act(org, timed, "level-add", target="blinds", small=400, big=" ", minutes=15)
        level = timer(timed).levels.order_by("position").last()
        assert (level.small_blind, level.big_blind, level.ante) == (400, 800, 0)

    def test_added_row_is_marked_for_focus(self, org, timed):
        response = act(org, timed, "level-add", target="blinds", small=300, big=600, minutes=15)
        assert response.text.count("data-focus-new") == 1
        new_row = response.text.split('<li id="level-8" ')[1].split("</li>")[0]
        assert "data-focus-new" in new_row

        response = act(org, timed, "break-add", target="blinds", label="Перекус", minutes=20)
        new_row = response.text.split('<li id="level-9" ')[1].split("</li>")[0]
        assert "data-focus-new" in new_row
        assert "data-focus-new" not in org.get(self.url(timed)).text

    def test_break_minutes_only(self, org, timed):
        act(org, timed, "level-edit", target="blinds", position=4, minutes=20)
        assert timer(timed).levels.get(position=4).minutes == 20

    def test_refused_edit_is_a_warning(self, org, timed, frozen):
        actions.set_paused(timed.pk, key(), None, False)
        frozen.advance(minutes=25)
        response = act(org, timed, "level-edit", target="blinds", position=1, minutes=30)
        assert "toast-warn" in response.text
        assert "уже сыгран" in response.text

    def test_bulk_and_add(self, org, timed):
        act(org, timed, "bulk-minutes", target="blinds", **{"from": 2, "minutes": 15})
        act(org, timed, "level-add", target="blinds", small=300, big=600, minutes=15)

        minutes = list(timer(timed).levels.values_list("minutes", flat=True))
        assert minutes == [20, 15, 15, 15, 15, 10, 15, 15]
        assert timer(timed).levels.get(position=8).ante == 0

    def test_bottom_bar_and_tablo_section(self, org, timed):
        page = org.get(self.url(timed)).text
        link = f"http://testserver/tablo/{timer(timed).display_token}/"
        bar = page.split('<nav class="bottom-bar"')[1].split("</nav>")[0]
        board = reverse("live:board", args=[timed.pk])
        assert f'<a class="btn btn-primary" href="{board}">← К игре</a>' in bar
        assert f'data-share="{link}"' in bar and ">Поделиться табло</button>" in bar
        # The page ends with the tablo section right above the bar.
        tablo = page.split('<h2 class="live-heading">Табло</h2>')[1].split("<nav")[0]
        assert f'value="{link}"' in tablo and ">Открыть</a>" in tablo
        assert 'hx-confirm="Сделать новую ссылку? Старая перестанет работать' in tablo
        assert ">Новая ссылка</button>" in tablo

    def test_add_block_joins_its_forms(self, org, timed):
        page = org.get(self.url(timed)).text
        block = page.split('<h2 class="live-heading">Добавить</h2>')[1].split("<h2")[0]
        assert block.count('form="add-level"') == 4  # three inputs (no ante) and the button
        assert block.count('form="add-break"') == 3  # name, minutes and the button
        assert '<button type="submit" form="add-level" class="btn">+ Уровень</button>' in block

    def test_without_a_timer_the_bar_only_goes_back(self, org, frozen):
        page = org.get(self.url(live_game(SeasonKind.TOUR))).text
        bar = page.split('<nav class="bottom-bar"')[1].split("</nav>")[0]
        assert "← К игре" in bar and "data-share" not in bar

    def test_add_a_break(self, org, timed):
        page = org.get(self.url(timed)).text
        assert ">+ Перерыв</button>" in page
        assert 'name="addon"' not in page  # the structure already has its add-on break

        response = act(org, timed, "break-add", target="blinds", label="Перекус", minutes=20)

        assert "Таймер: добавлен перерыв «Перекус», 20 мин" in response.text
        assert timer(timed).levels.get(position=8).label == "Перекус"

    def test_add_the_addon_break(self, org, frozen):
        game = live_game(SeasonKind.TOUR)
        plain = make_structure(name="Без аддона", rows=[(25, 50, 20), (50, 100, 20)])
        actions.start_timer(game.pk, key(), None, plain.pk)
        assert (
            '<input form="add-break" type="checkbox" name="addon">' in org.get(self.url(game)).text
        )

        response = act(
            org, game, "break-add", target="blinds", label="Аддон", minutes=15, addon="on"
        )

        assert timer(game).levels.get(position=3).addon_break
        assert 'name="addon"' not in response.text

    def test_attach_a_timer(self, org, frozen):
        structure = make_structure(name="Обычный турнир")
        season = make_season(2026, SeasonKind.TOUR, default_blinds=structure)
        game = actions.start_game(
            key(), None, season=season, date=datetime.date(2026, 9, 28)
        ).action.game
        page = org.get(self.url(game)).text
        assert f'<option value="{structure.pk}" selected>Обычный турнир</option>' in page

        response = act(org, game, "timer-start", target="blinds", structure=structure.pk)

        assert "Таймер: Обычный турнир" in response.text
        assert BlindTimer.objects.filter(game=game).exists()

    def test_cash_game_has_no_editor(self, org):
        game = live_game(SeasonKind.CASH)
        assert org.get(self.url(game)).url == reverse("live:board", args=[game.pk])

    def test_reset_link(self, org, timed):
        old = timer(timed).display_token
        response = act(org, timed, "link-reset", target="blinds")
        assert "Табло: новая ссылка" in response.text
        assert timer(timed).display_token != old
        assert old not in response.text


class TestStartForm:
    def test_season_default_preselected(self, org):
        page = org.get(reverse("live:start")).text
        assert '<option value="season" selected>Как в сезоне</option>' in page
        assert '<option value="">Без таймера</option>' in page

    def test_start_with_a_structure(self, org, frozen):
        structure = make_structure()
        season = make_season(2026, SeasonKind.TOUR)
        org.post(
            reverse("live:start"),
            {"key": str(uuid.uuid4()), "kind": "tour", "date": "2026-09-28",
             "blinds": structure.pk},
        )  # fmt: skip
        assert BlindTimer.objects.filter(game__season=season).exists()

    def test_start_without_a_timer(self, org, frozen):
        season = make_season(2026, SeasonKind.TOUR, default_blinds=make_structure())
        org.post(
            reverse("live:start"),
            {"key": str(uuid.uuid4()), "kind": "tour", "date": "2026-09-28", "blinds": ""},
        )
        assert Game.objects.filter(season=season).exists()
        assert not BlindTimer.objects.exists()


STATE_KEYS = {"now", "position", "started", "paused", "levels", "stage", "players", "total", "bank"}


class TestDisplay:
    def test_organizer_page_has_controls(self, org, timed):
        response = org.get(reverse("live:tablo", args=[timed.pk]))
        page = response.text

        assert response.status_code == 200
        assert response["X-Robots-Tag"] == "noindex, nofollow"
        assert 'data-act="toggle"' in page and ">Продолжить</button>" in page
        assert f'data-act-url="{reverse("live:tablo_act", args=[timed.pk, "NAME"])}"' in page
        assert 'data-state-url="' + reverse("live:tablo_state", args=[timed.pk]) in page
        assert 'Турнир № <span class="font-num">1</span>' in page
        assert (
            'Уровень <span class="font-num">1</span> · из <span class="font-num">5</span>' in page
        )

    def test_first_frame(self, org, timed, frozen):
        actions.set_paused(timed.pk, key(), None, False)
        frozen.advance(minutes=6)
        page = org.get(reverse("live:tablo", args=[timed.pk])).text

        assert 'data-clock role="timer" aria-live="off">14:00</p>' in page
        assert "data-until-break>54:00</dd>" in page
        assert 'после <span class="font-num">3</span>-го уровня · аддон' in page
        assert 'до конца <span class="font-num">3</span>-го уровня' in page
        assert "data-players>3 / 3</dd>" in page
        assert "data-bank>150</dd>" in page
        assert "data-paused-stamp hidden" in page

    def test_no_break_left_hides_the_block(self, org, timed, frozen):
        actions.set_paused(timed.pk, key(), None, False)
        frozen.advance(minutes=106)  # the last level
        page = org.get(reverse("live:tablo", args=[timed.pk])).text
        assert "data-until-break-block hidden" in page

    def test_break_replaces_the_blinds(self, org, timed, frozen):
        actions.set_paused(timed.pk, key(), None, False)
        frozen.advance(minutes=61)
        page = org.get(reverse("live:tablo", args=[timed.pk])).text
        assert "tablo-is-break" in page
        assert "data-blinds hidden" in page
        assert "data-break-label>Перерыв · аддон</span>" in page

    def test_state(self, org, timed, frozen):
        data = org.get(reverse("live:tablo_state", args=[timed.pk])).json()

        assert set(data) == STATE_KEYS
        assert data["now"] == round(frozen.now.timestamp() * 1000)
        assert data["paused"] == data["started"]
        assert (data["position"], data["stage"], data["players"], data["bank"]) == (
            1, "rebuys", 3, 150,
        )  # fmt: skip
        assert data["levels"][3] == {
            "position": 4, "small": None, "big": None, "ante": 0, "minutes": 15,
            "label": "Перерыв · аддон", "addon": True,
        }  # fmt: skip

    def test_act_answers_with_the_state(self, org, timed):
        url = reverse("live:tablo_act", args=[timed.pk, "timer-run"])
        data = org.post(url, {"key": str(uuid.uuid4()), "from": 1}).json()
        assert data["paused"] is None
        assert data["error"] is None

        data = org.post(url, {"key": str(uuid.uuid4()), "from": 1}).json()
        assert data["error"] == "Таймер уже идёт."

    def test_act_is_idempotent(self, org, timed):
        url = reverse("live:tablo_act", args=[timed.pk, "timer-next"])
        same = str(uuid.uuid4())
        for _ in range(3):
            org.post(url, {"key": same, "from": 1})
        assert timer(timed).position == 2

    def test_act_only_timer_actions(self, org, timed):
        url = reverse("live:tablo_act", args=[timed.pk, "rebuy"])
        assert org.post(url, {"key": str(uuid.uuid4())}).status_code == 400

    def test_no_timer_or_finished_game(self, org, timed):
        game = make_game(
            timed.season, day=29, month=9, live_stage="rebuys", started_at=timezone.now()
        )
        assert org.get(reverse("live:tablo", args=[game.pk])).status_code == 404
        Game.objects.filter(pk=timed.pk).update(live_stage="")
        assert org.get(reverse("live:tablo_state", args=[timed.pk])).status_code == 404


class TestSecretLink:
    def url(self, game, name="tablo_public"):
        return reverse(name, args=[timer(game).display_token])

    def test_read_only_without_login(self, client, timed):
        response = client.get(self.url(timed))
        page = response.text

        assert response.status_code == 200
        assert response["X-Robots-Tag"] == "noindex, nofollow"
        assert '<meta name="robots" content="noindex, nofollow">' in page
        assert "data-act" not in page
        assert "csrf" not in page.lower()
        assert ADMIN_PATH not in page
        assert "/live/" not in page
        assert f'data-state-url="{self.url(timed, "tablo_public_state")}"' in page

    def test_no_admin_path_even_for_an_organizer(self, org, timed):
        page = org.get(self.url(timed)).text
        assert ADMIN_PATH not in page
        assert "data-act" not in page
        assert "manifest" not in page

    def test_state_without_login(self, client, timed):
        data = client.get(self.url(timed, "tablo_public_state")).json()
        assert set(data) == STATE_KEYS

    def test_strict_csp(self, client, timed):
        policy = client.get(self.url(timed))["Content-Security-Policy"]
        assert "script-src 'self'" in policy
        assert "unsafe" not in policy

    def test_revoked(self, client, timed):
        old = self.url(timed)
        old_state = self.url(timed, "tablo_public_state")
        actions.reset_link(timed.pk, key(), None)

        assert client.get(old).status_code == 404
        assert client.get(old_state).status_code == 404
        assert client.get(self.url(timed)).status_code == 200

    def test_finished_game(self, client, timed):
        url = self.url(timed)
        Game.objects.filter(pk=timed.pk).update(live_stage="")
        assert client.get(url).status_code == 404

    def test_unknown_token(self, client, db):
        assert client.get(reverse("tablo_public", args=["nope"])).status_code == 404

    def test_robots(self, client, settings):
        settings.SITE_INDEXING = True
        assert "Disallow: /tablo/" in client.get("/robots.txt").text


class TestPermissions:
    def urls(self, game):
        return [
            reverse("live:blinds", args=[game.pk]),
            reverse("live:tablo", args=[game.pk]),
            reverse("live:tablo_state", args=[game.pk]),
        ]

    def test_anonymous_goes_to_login(self, client, timed):
        for url in self.urls(timed):
            response = client.get(url)
            assert response.status_code == 302
            assert response.url.startswith(reverse("admin:login"))
        response = client.post(
            reverse("live:tablo_act", args=[timed.pk, "timer-run"]), {"key": str(uuid.uuid4())}
        )
        assert response.status_code == 302
        assert timer(timed).paused_at is not None

    def test_non_organizer_forbidden(self, client, timed):
        client.force_login(User.objects.create_user("test-visitor"))
        for url in self.urls(timed):
            assert client.get(url).status_code == 403
        url = reverse("live:tablo_act", args=[timed.pk, "timer-run"])
        assert client.post(url, {"key": str(uuid.uuid4())}).status_code == 403


class TestQueries:
    def test_public_state(self, client, timed, django_assert_num_queries):
        url = reverse("tablo_public_state", args=[timer(timed).display_token])
        # Timer with game and season, levels, totals.
        with django_assert_num_queries(3):
            client.get(url)

    def test_public_page(self, client, timed, django_assert_num_queries):
        url = reverse("tablo_public", args=[timer(timed).display_token])
        # The state's three plus the game's number and the latest action (the event cursor).
        with django_assert_num_queries(5):
            client.get(url)

    def test_organizer_state(self, org, timed, django_assert_num_queries):
        url = reverse("live:tablo_state", args=[timed.pk])
        # Session, user, organizer check, game, timer, levels, totals.
        with django_assert_num_queries(7):
            org.get(url)

    def test_board_with_a_timer_costs_two_more(self, org, timed, django_assert_max_num_queries):
        with django_assert_max_num_queries(10):
            org.get(reverse("live:board", args=[timed.pk]))
