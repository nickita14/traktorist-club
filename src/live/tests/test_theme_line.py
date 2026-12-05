"""The effective theme on the organizer's tournament board and structure page."""

import pytest
from django.urls import reverse

from club.models import SeasonKind
from live import actions
from live.models import Theme
from live.tests.conftest import key, lineup_game, live_game, seat

pytestmark = pytest.mark.django_db


@pytest.fixture
def org(client, organizer):
    client.force_login(organizer)
    return client


def board(client, game) -> str:
    return client.get(reverse("live:board", args=[game.pk])).text


def structure(client, game) -> str:
    return client.get(reverse("live:blinds", args=[game.pk])).text


@pytest.fixture
def tour(db):
    game = live_game(SeasonKind.TOUR)
    seat(game, "Альфа", "Браво")
    return game


class TestThemeLine:
    def test_active(self, org, tour):
        Theme.objects.create(name="Обычная", is_default=True)
        Theme.objects.create(name="Вечер", is_active=True)
        for page in (board(org, tour), structure(org, tour)):
            assert '<p class="phase-note">Тема: Вечер (активна)</p>' in page
            assert "Обычная" not in page

    def test_default(self, org, tour):
        Theme.objects.create(name="Обычная", is_default=True)
        Theme.objects.create(name="Вечер")
        for page in (board(org, tour), structure(org, tour)):
            assert '<p class="phase-note">Тема: Обычная (по умолчанию)</p>' in page

    def test_none(self, org, tour):
        Theme.objects.create(name="Вечер")
        for page in (board(org, tour), structure(org, tour)):
            assert "Тема:" not in page

    def test_name_is_escaped(self, org, tour):
        Theme.objects.create(name="<b>Вечер</b>", is_active=True)
        page = board(org, tour)
        assert "Тема: &lt;b&gt;Вечер&lt;/b&gt; (активна)" in page
        assert "<b>Вечер</b>" not in page

    @pytest.mark.parametrize("stage", ["lineup", "collect"])
    def test_before_the_start(self, org, stage):
        game = lineup_game(SeasonKind.TOUR)
        seat(game, "Альфа", "Браво")
        if stage == "collect":
            actions.advance_stage(game.pk, key(), None, "lineup")
        Theme.objects.create(name="Вечер", is_active=True)
        assert "Тема: Вечер (активна)" in board(org, game)

    def test_cash_shows_nothing(self, org):
        game = live_game(SeasonKind.CASH)
        seat(game, "Альфа", "Браво")
        Theme.objects.create(name="Вечер", is_active=True)
        assert "Тема:" not in board(org, game)
        game.live_stage = "lineup"
        game.save(update_fields=["live_stage"])
        assert "Тема:" not in board(org, game)

    def test_polled_board_follows_the_admin(self, org, tour):
        url = reverse("live:board", args=[tour.pk])
        headers = {"HX-Request": "true", "HX-Target": "board"}
        assert "Тема:" not in org.get(url, headers=headers).text
        Theme.objects.create(name="Вечер", is_active=True)
        assert "Тема: Вечер (активна)" in org.get(url, headers=headers).text

    def test_polled_structure_editor_pays_nothing(self, org, tour):
        Theme.objects.create(name="Вечер", is_active=True)
        url = reverse("live:blinds", args=[tour.pk])
        page = org.get(url, headers={"HX-Request": "true", "HX-Target": "blinds"}).text
        assert "Тема:" not in page
