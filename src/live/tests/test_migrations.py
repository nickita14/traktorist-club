import datetime
import uuid

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)

# live 0002 needs club 0004, so step back before both.
BEFORE = [("live", "0001_initial"), ("club", "0003_live_game")]
AFTER = [("live", "0002_game_cascade")]


def migrate(targets):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps


def test_orphaned_actions_are_removed():
    apps = migrate(BEFORE)
    Season = apps.get_model("club", "Season")
    Game = apps.get_model("club", "Game")
    LiveAction = apps.get_model("live", "LiveAction")
    season = Season.objects.create(year=2026, kind="tour")
    game = Game.objects.create(season=season, date=datetime.date(2026, 9, 28))
    kept = LiveAction.objects.create(key=uuid.uuid4(), game=game, kind="start", summary="начата")
    LiveAction.objects.create(key=uuid.uuid4(), game=None, kind="cancel", summary="отменена")

    apps = migrate(AFTER)

    LiveAction = apps.get_model("live", "LiveAction")
    assert list(LiveAction.objects.values_list("pk", flat=True)) == [kept.pk]
    migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


THEME_PERMISSIONS = {
    f"{action}_{model}"
    for model in ("theme", "themeevent", "themesound")
    for action in ("view", "add", "change", "delete")
}


def organizer_theme_permissions(apps) -> set[str]:
    Group = apps.get_model("auth", "Group")
    group = Group.objects.filter(name="Organizer").first()
    if group is None:
        return set()
    return set(
        group.permissions.filter(content_type__app_label="live").values_list("codename", flat=True)
    )


def test_theme_permissions_forward_and_back():
    apps = migrate([("live", "0005_theme_nights")])
    assert organizer_theme_permissions(apps) == set()

    apps = migrate([("live", "0006_organizer_theme_permissions")])
    assert organizer_theme_permissions(apps) == THEME_PERMISSIONS

    apps = migrate([("live", "0005_theme_nights")])
    assert organizer_theme_permissions(apps) == set()
    migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


def test_default_theme_and_level_sound_forward_and_back():
    from django.db import IntegrityError, transaction

    apps = migrate([("live", "0007_theme_accent_cover")])
    Theme = apps.get_model("live", "Theme")
    kept = Theme.objects.create(name="Вечер", is_active=True)

    apps = migrate([("live", "0008_theme_default_level_sound")])
    Theme = apps.get_model("live", "Theme")
    ThemeSound = apps.get_model("live", "ThemeSound")
    theme = Theme.objects.get(pk=kept.pk)
    assert (theme.is_default, theme.level_sound_id) == (False, None)
    sound = ThemeSound.objects.create(
        name="Гонг", content_type="audio/ogg", size=4, sha256="0" * 64, data=b"OggS"
    )
    Theme.objects.filter(pk=theme.pk).update(is_default=True, level_sound=sound)
    other = Theme.objects.create(name="Другая")
    with pytest.raises(IntegrityError), transaction.atomic():
        Theme.objects.filter(pk=other.pk).update(is_default=True)

    apps = migrate([("live", "0007_theme_accent_cover")])
    Theme = apps.get_model("live", "Theme")
    assert Theme.objects.filter(name="Вечер", is_active=True).exists()
    migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())


def test_progress_icon_forward_and_back():
    from django.db import IntegrityError, transaction

    apps = migrate([("live", "0008_theme_default_level_sound")])
    Theme = apps.get_model("live", "Theme")
    kept = Theme.objects.create(name="Вечер", is_active=True)

    apps = migrate([("live", "0009_themeprogressicon")])
    Theme = apps.get_model("live", "Theme")
    ThemeProgressIcon = apps.get_model("live", "ThemeProgressIcon")
    theme = Theme.objects.get(pk=kept.pk)
    fields = {"size": 4, "width": 64, "height": 40, "sha256": "0" * 64, "data": b"\x89PNG"}
    ThemeProgressIcon.objects.create(theme=theme, content_type="image/png", **fields)
    other = Theme.objects.create(name="Другая")
    with pytest.raises(IntegrityError), transaction.atomic():
        ThemeProgressIcon.objects.create(theme=other, content_type="image/jpeg", **fields)
    with pytest.raises(IntegrityError), transaction.atomic():
        ThemeProgressIcon.objects.create(theme=theme, content_type="image/webp", **fields)

    apps = migrate([("live", "0008_theme_default_level_sound")])
    Theme = apps.get_model("live", "Theme")
    assert Theme.objects.filter(name="Вечер", is_active=True).exists()
    migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
