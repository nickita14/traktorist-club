"""Theme nights (live.themes): caption rules, sounds, the theme payload and the table events the
display announces, derived from the action log."""

import hashlib
import struct
import zlib

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from club import stats
from club.models import SeasonKind
from live import actions, themes
from live.models import (
    ACCENT_MIN_CONTRAST,
    EventKind,
    LiveAction,
    OverlayStyle,
    Theme,
    ThemeCover,
    ThemeEvent,
    ThemeProgressIcon,
    ThemeSound,
)
from live.tests.conftest import key, live_game, seat
from live.tests.test_timer import FrozenClock

pytestmark = pytest.mark.django_db

MP3 = b"ID3\x04\x00" + bytes(64)
MP3_FRAME = b"\xff\xfb\x90\x00" + bytes(64)
OGG = b"OggS\x00\x02" + bytes(64)
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(64)
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(64)
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(64)
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + bytes(64)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

# Real images for the progress icon (Значок прогресса), built with the standard library.
PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png_bytes(width, height, colour_type=6, trns=False, pad=0) -> bytes:
    """A valid PNG (8 bits per channel, every pixel zero: transparent where there is alpha).

    ``colour_type`` 0 grey, 2 RGB, 3 palette, 4 grey + alpha, 6 RGBA; ``trns`` adds a tRNS
    chunk (transparency without an alpha channel); ``pad`` adds that many bytes in a text chunk.
    """
    chunks = [_png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, colour_type, 0, 0, 0))]
    if colour_type == 3:
        chunks.append(_png_chunk(b"PLTE", b"\xf2\xed\xe3"))
    if trns:
        chunks.append(_png_chunk(b"tRNS", b"\x00" if colour_type == 3 else b"\x00" * 6))
    row = b"\x00" + bytes(width * PNG_CHANNELS[colour_type])
    chunks.append(_png_chunk(b"IDAT", zlib.compress(row * height)))
    if pad:
        chunks.append(_png_chunk(b"tEXt", b"Comment\x00" + b"x" * pad))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunks)


def webp_bytes(kind, width, height, alpha=True) -> bytes:
    """A WebP whose header is right (the image data after it is not): ``kind`` is "VP8X"
    (extended, ``alpha`` in its flags), "VP8L" (lossless, ``alpha`` in its alpha_is_used bit) or
    "VP8 " (lossy, never alpha)."""
    if kind == "VP8X":
        body = bytes([0x10 if alpha else 0]) + bytes(3)
        body += (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    elif kind == "VP8L":
        bits = (width - 1) | (height - 1) << 14 | int(alpha) << 28
        body = b"\x2f" + bits.to_bytes(4, "little") + bytes(16)
    else:
        body = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height) + bytes(16)
    chunk = kind.encode() + struct.pack("<I", len(body)) + body
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


ICON = png_bytes(64, 40)


@pytest.fixture
def frozen(monkeypatch):
    frozen = FrozenClock()
    monkeypatch.setattr(timezone, "now", lambda: frozen.now)
    return frozen


@pytest.fixture
def five(frozen):
    """A live tournament (3 paid places, entry 100) with five players: places 5 to 1."""
    game = live_game(SeasonKind.TOUR, entry_price=100)
    return game, seat(game, "Альфа", "Браво", "Чарли", "Дельта", "Эхо")


def bust(game, result):
    return actions.eliminate(game.pk, key(), None, result.pk).action


def events(game, cursor=0):
    game.refresh_from_db()
    return themes.table_events(game, cursor, stats.live_totals(game), timezone.now())


def upload(name, data):
    return SimpleUploadedFile(name, data)


class TestTemplates:
    @pytest.mark.parametrize(
        ("kind", "text"),
        [
            (EventKind.BUST, "{name} · {place} место"),
            (EventKind.BUST_ITM, "{name} · {place} место"),
            (EventKind.REBUY, "{name}: ребай № {count}, {amount}"),
            (EventKind.WINNER, "{name} забирает банк"),
            (EventKind.BREAK, "Перерыв"),
            (EventKind.BUST, "{{скобки}} и {name}"),
            (EventKind.BUST, ""),
        ],
    )
    def test_valid(self, kind, text):
        assert themes.template_error(kind, text) is None

    @pytest.mark.parametrize(
        ("kind", "text", "message"),
        [
            (EventKind.BUST, "{who}", "подстановка {who}: здесь можно {name}, {place}."),
            (EventKind.BUST, "{amount}", "Неизвестная подстановка {amount}"),
            # No prize amounts: payouts are known only on the results screen.
            (EventKind.BUST_ITM, "{amount}", "здесь можно {name}, {place}."),
            (EventKind.WINNER, "{amount}", "здесь можно {name}."),
            (EventKind.BUBBLE_BURST, "{amount}", "Неизвестная подстановка {amount}"),
            (EventKind.WINNER, "{place}", "Неизвестная подстановка {place}"),
            (EventKind.BREAK, "{name}", "здесь подстановок нет."),
            (EventKind.BUST, "{}", "Неизвестная подстановка {}"),
            (EventKind.BUST, "{0}", "Неизвестная подстановка {0}"),
            (EventKind.BUST, "{name.__class__}", "{name.__class__}"),
            (EventKind.BUST, "{name[0]}", "{name[0]}"),
            (EventKind.BUST, "{name!r}", "{name!r}"),
            (EventKind.BUST, "{place:>5}", "{place:>5}"),
            (EventKind.BUST, "{name", "Непарная фигурная скобка"),
            (EventKind.BUST, "name}", "Непарная фигурная скобка"),
        ],
    )
    def test_refused(self, kind, text, message):
        assert message in themes.template_error(kind, text)

    def test_event_clean(self, db):
        theme = Theme.objects.create(name="Вечер")
        event = ThemeEvent(theme=theme, kind=EventKind.BUST, title="{who}", caption="{amount}")
        with pytest.raises(ValidationError) as error:
            event.full_clean()
        assert set(error.value.message_dict) == {"title", "caption"}

    def test_seconds_zero_only_for_the_winner(self, db):
        theme = Theme.objects.create(name="Вечер")
        with pytest.raises(ValidationError) as error:
            ThemeEvent(theme=theme, kind=EventKind.BUST, seconds=0).full_clean()
        assert "seconds" in error.value.message_dict
        ThemeEvent(theme=theme, kind=EventKind.WINNER, seconds=0).full_clean()

    def test_break_is_fullscreen(self, db):
        theme = Theme.objects.create(name="Вечер")
        with pytest.raises(ValidationError) as error:
            ThemeEvent(theme=theme, kind=EventKind.BREAK, style=OverlayStyle.STAMP).full_clean()
        assert "style" in error.value.message_dict
        ThemeEvent(theme=theme, kind=EventKind.BREAK, style=OverlayStyle.FULLSCREEN).full_clean()


class TestActiveTheme:
    def test_activating_one_switches_the_other_off(self, db):
        first = Theme.objects.create(name="Первая", is_active=True)
        second = Theme(name="Вторая", is_active=True)
        second.full_clean()  # the one-active rule is no form error
        second.save()

        first.refresh_from_db()
        assert not first.is_active
        assert list(Theme.objects.filter(is_active=True)) == [second]

    def test_one_default(self, db):
        first = Theme.objects.create(name="Первая", is_default=True)
        second = Theme(name="Вторая", is_default=True)
        second.full_clean()  # the one-default rule is no form error
        second.save()

        first.refresh_from_db()
        assert not first.is_default
        assert list(Theme.objects.filter(is_default=True)) == [second]

    @pytest.mark.parametrize("flag", ["is_active", "is_default"])
    def test_save_without_the_flag_leaves_the_others(self, db, flag):
        """A save limited to other fields does not write the flag, so it switches nothing off:
        a stale copy that still says True must not take the flag from the theme that has it."""
        stale = Theme.objects.create(name="Старая", **{flag: True})
        current = Theme.objects.create(name="Новая", **{flag: True})  # takes the flag
        assert getattr(stale, flag)  # the copy in memory is stale

        stale.name = "Старая, переименована"
        stale.save(update_fields=["name"])

        current.refresh_from_db()
        assert getattr(current, flag)
        assert list(Theme.objects.filter(**{flag: True})) == [current]

    @pytest.mark.parametrize("flag", ["is_active", "is_default"])
    def test_save_with_the_flag_switches_the_other_off(self, db, flag):
        first = Theme.objects.create(name="Первая", **{flag: True})
        second = Theme.objects.create(name="Вторая")
        setattr(second, flag, True)
        second.save(update_fields=[flag])

        first.refresh_from_db()
        assert not getattr(first, flag)

    def test_insert_without_is_default_gets_false(self, db):
        """The column has a database default: the previous release's container, which knows no
        is_default, can still add a theme while a deploy runs."""
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {Theme._meta.db_table} (name, is_active, tips, accent, updated_at)"
                " VALUES (%s, false, '', '', now())",
                ["Старый контейнер"],
            )
        assert Theme.objects.get(name="Старый контейнер").is_default is False

    def test_default_and_active_are_separate(self, db):
        default = Theme.objects.create(name="Обычная", is_default=True)
        Theme.objects.create(name="Вечер", is_active=True)
        default.refresh_from_db()
        assert default.is_default and not default.is_active

    def test_database_keeps_one_default(self, db):
        Theme.objects.create(name="Первая", is_default=True)
        second = Theme.objects.create(name="Вторая")
        with pytest.raises(IntegrityError), transaction.atomic():
            Theme.objects.filter(pk=second.pk).update(is_default=True)

    def test_deleted_level_sound_leaves_the_theme(self, db):
        sound = themes.store_sound("gong.ogg", OGG, "audio/ogg")
        theme = Theme.objects.create(name="Вечер", level_sound=sound)
        sound.delete()
        theme.refresh_from_db()
        assert theme.level_sound is None

    def test_tips(self, db):
        theme = Theme(name="Вечер", tips="  первый  \n\n второй\n")
        assert theme.tip_list == ["первый", "второй"]


class TestSounds:
    @pytest.mark.parametrize(
        ("name", "data", "kind"),
        [
            ("a.mp3", MP3, "audio/mpeg"),
            ("b.MP3", MP3_FRAME, "audio/mpeg"),
            ("c.ogg", OGG, "audio/ogg"),
            ("d.wav", WAV, "audio/wav"),
        ],
    )
    def test_accepted(self, name, data, kind):
        assert themes.read_sound(upload(name, data)) == (data, kind)

    @pytest.mark.parametrize(
        ("name", "data", "message"),
        [
            ("a.flac", MP3, "только mp3, ogg или wav"),
            ("noext", MP3, "только mp3, ogg или wav"),
            ("a.mp3", OGG, "Это не mp3"),
            ("a.ogg", b"<html>" + bytes(32), "Это не ogg"),
            ("a.wav", b"RIFF\x00\x00\x00\x00AVI " + bytes(32), "Это не wav"),
            ("a.mp3", b"", "Файл пустой."),
        ],
    )
    def test_refused(self, name, data, message):
        with pytest.raises(ValidationError, match=message):
            themes.read_sound(upload(name, data))

    def test_size_limit(self, settings):
        settings.THEME_SOUND_MAX_BYTES = 32
        with pytest.raises(ValidationError, match="больше"):
            themes.read_sound(upload("a.mp3", MP3))

    def test_stored_once(self, db):
        first = themes.store_sound("a.mp3", MP3, "audio/mpeg")
        again = themes.store_sound("другое.mp3", MP3, "audio/mpeg")

        assert first == again
        assert ThemeSound.objects.count() == 1
        assert (first.size, len(first.sha256)) == (len(MP3), 64)


class TestCovers:
    @pytest.mark.parametrize(
        ("name", "data", "kind"),
        [
            ("a.jpg", JPEG, "image/jpeg"),
            ("b.JPEG", JPEG, "image/jpeg"),
            ("c.png", PNG, "image/png"),
            ("d.webp", WEBP, "image/webp"),
        ],
    )
    def test_accepted(self, name, data, kind):
        assert themes.read_cover(upload(name, data)) == (data, kind)

    @pytest.mark.parametrize(
        ("name", "data", "message"),
        [
            ("a.svg", SVG, "только jpg, png или webp"),
            ("a.gif", b"GIF89a" + bytes(32), "только jpg, png или webp"),
            ("noext", JPEG, "только jpg, png или webp"),
            # A script dressed as a picture: the bytes decide, not the name.
            ("a.png", SVG, "Это не png"),
            ("a.jpg", b"<html>" + bytes(32), "Это не jpg"),
            ("a.jpg", PNG, "Это не jpg"),
            ("a.webp", WAV, "Это не webp"),
            ("a.png", b"", "Файл пустой."),
        ],
    )
    def test_refused(self, name, data, message):
        with pytest.raises(ValidationError, match=message):
            themes.read_cover(upload(name, data))

    def test_size_limit(self, settings):
        assert settings.THEME_COVER_MAX_BYTES == 3 * 1024 * 1024
        data = JPEG + bytes(settings.THEME_COVER_MAX_BYTES)
        with pytest.raises(ValidationError, match="Обложка больше 3 МБ."):
            themes.read_cover(upload("a.jpg", data))
        just = JPEG + bytes(settings.THEME_COVER_MAX_BYTES - len(JPEG))
        assert themes.read_cover(upload("a.jpg", just))[1] == "image/jpeg"

    def test_store_replaces(self, db):
        theme = Theme.objects.create(name="Вечер")
        first = themes.store_cover(theme, JPEG, "image/jpeg")
        second = themes.store_cover(theme, PNG, "image/png")

        assert first.pk == second.pk
        cover = ThemeCover.objects.get()
        assert (cover.content_type, cover.size, bytes(cover.data)) == ("image/png", len(PNG), PNG)
        assert cover.sha256 == hashlib.sha256(PNG).hexdigest()


class TestProgressIcon:
    @pytest.mark.parametrize(
        ("name", "data", "facts"),
        [
            ("rgba.png", png_bytes(64, 40), ("image/png", 64, 40)),
            ("grey.PNG", png_bytes(32, 32, colour_type=4), ("image/png", 32, 32)),
            ("palette.png", png_bytes(48, 24, colour_type=3, trns=True), ("image/png", 48, 24)),
            ("rgb.png", png_bytes(20, 40, colour_type=2, trns=True), ("image/png", 20, 40)),
            ("lossless.webp", webp_bytes("VP8L", 100, 50), ("image/webp", 100, 50)),
            ("extended.webp", webp_bytes("VP8X", 512, 128), ("image/webp", 512, 128)),
            ("smallest.png", png_bytes(16, 16), ("image/png", 16, 16)),
            ("tall.png", png_bytes(16, 32), ("image/png", 16, 32)),
        ],
    )
    def test_accepted(self, name, data, facts):
        icon = themes.read_progress_icon(upload(name, data))
        assert icon == themes.ProgressIconFile(data, *facts)
        assert themes.check_progress_icon(data, name) == icon

    @pytest.mark.parametrize(
        ("name", "data", "message"),
        [
            ("a.svg", SVG, "Значок: только png или webp."),
            ("a.gif", b"GIF89a" + bytes(32), "Значок: только png или webp."),
            ("a.jpg", JPEG, "Значок: только png или webp."),
            ("noext", ICON, "Значок: только png или webp."),
            ("a.png", JPEG, "Это не png: файл не похож на картинку такого формата."),
            ("a.png", b"<html>" + bytes(64), "Это не png"),
            ("a.png", SVG, "Это не png"),
            ("a.webp", ICON, "Это не webp"),
            ("a.png", webp_bytes("VP8L", 64, 40), "Это не png"),
            ("a.png", ICON[:20], "Это не png"),
            ("a.png", ICON[:40], "Это не png"),
            ("a.png", PNG, "Это не png"),  # IHDR with garbage after it
            ("a.webp", WEBP[:20], "Это не webp"),
            ("a.webp", b"RIFF\x24\x00\x00\x00WEBPALPH" + bytes(64), "Это не webp"),
            ("a.png", png_bytes(64, 40, colour_type=2), "Значок без прозрачного фона."),
            ("a.png", png_bytes(64, 40, colour_type=0), "Значок без прозрачного фона."),
            ("a.png", png_bytes(64, 40, colour_type=3), "Значок без прозрачного фона."),
            ("a.webp", webp_bytes("VP8 ", 64, 40), "Значок без прозрачного фона."),
            ("a.webp", webp_bytes("VP8X", 64, 40, alpha=False), "Значок без прозрачного фона."),
            ("a.webp", webp_bytes("VP8L", 64, 40, alpha=False), "Значок без прозрачного фона."),
            ("a.png", b"", "Файл пустой."),
            ("a.png", png_bytes(15, 15), "Значок: от 16 до 512 px по каждой стороне."),
            ("a.png", png_bytes(40, 15), "от 16 до 512 px"),
            ("a.png", png_bytes(513, 513), "от 16 до 512 px"),
            ("a.webp", webp_bytes("VP8X", 600, 200), "от 16 до 512 px"),
            ("a.png", png_bytes(80, 16), "Значок слишком вытянутый: от 1:2 до 4:1."),
            ("a.png", png_bytes(16, 33), "Значок слишком вытянутый"),
        ],
    )
    def test_refused(self, name, data, message):
        with pytest.raises(ValidationError, match=message):
            themes.read_progress_icon(upload(name, data))

    def test_size_limit(self, settings):
        assert settings.THEME_PROGRESS_ICON_MAX_BYTES == 512 * 1024
        big = png_bytes(64, 40, pad=settings.THEME_PROGRESS_ICON_MAX_BYTES)
        with pytest.raises(ValidationError, match="Значок больше 512 КБ."):
            themes.read_progress_icon(upload("a.png", big))
        with pytest.raises(ValidationError, match="Значок больше 512 КБ."):
            themes.check_progress_icon(big, "a.png")
        just = png_bytes(64, 40, pad=settings.THEME_PROGRESS_ICON_MAX_BYTES - len(ICON) - 20)
        assert len(just) == settings.THEME_PROGRESS_ICON_MAX_BYTES
        assert themes.read_progress_icon(upload("a.png", just)).width == 64

    def test_store_replaces(self, db):
        theme = Theme.objects.create(name="Вечер")
        first = themes.store_progress_icon(theme, themes.check_progress_icon(ICON, "a.png"))
        webp = webp_bytes("VP8L", 100, 50)
        second = themes.store_progress_icon(theme, themes.check_progress_icon(webp, "b.webp"))

        assert first.pk == second.pk
        icon = ThemeProgressIcon.objects.get()
        assert (icon.content_type, icon.size, bytes(icon.data)) == ("image/webp", len(webp), webp)
        assert (icon.width, icon.height) == (100, 50)
        assert icon.sha256 == hashlib.sha256(webp).hexdigest()
        assert themes.theme_progress_icon(Theme.objects.get()) == icon
        assert themes.progress_icon_url(icon) == f"/tablo/icon/{icon.sha256}/"

    def test_none(self, db):
        assert themes.theme_progress_icon(None) is None
        assert themes.theme_progress_icon(Theme(name="Новая")) is None
        assert themes.theme_progress_icon(Theme.objects.create(name="Вечер")) is None
        assert themes.progress_icon_url(None) is None


def store_icon(theme, data=ICON, name="a.png"):
    return themes.store_progress_icon(theme, themes.check_progress_icon(data, name))


class TestAccent:
    def test_contrast(self):
        assert themes.contrast("#000000", "#ffffff") == pytest.approx(21)
        assert themes.contrast("#777777", "#777777") == pytest.approx(1)

    @pytest.mark.parametrize("color", ["#F2B630", "#f2ede3", "#c8281e", "#ffffff"])
    def test_light_enough_on_ink(self, color):
        theme = Theme(name="Вечер", accent=color)
        theme.full_clean()
        assert theme.accent == color.lower()
        assert themes.contrast_on_ink(theme.accent) >= ACCENT_MIN_CONTRAST

    @pytest.mark.parametrize("color", ["#b3261e", "#1d1b18", "#333333"])
    def test_too_dark_on_ink(self, color):
        with pytest.raises(ValidationError, match="Слишком тёмный") as error:
            Theme(name="Вечер", accent=color).full_clean()
        assert "accent" in error.value.message_dict

    @pytest.mark.parametrize("color", ["red", "#fff", "#gggggg", "f2b630", "#f2b6300"])
    def test_hex_only(self, color):
        with pytest.raises(ValidationError) as error:
            Theme(name="Вечер", accent=color).full_clean()
        assert "accent" in error.value.message_dict

    def test_empty_is_the_plain_look(self):
        Theme(name="Вечер", accent="").full_clean()


class TestPayload:
    def test_defaults_without_a_theme(self, db, django_assert_num_queries):
        with django_assert_num_queries(1):
            payload = themes.theme_payload(themes.effective_theme())

        assert payload["name"] == "" and payload["tips"] == []
        assert payload["accent"] == "" and payload["cover"] is None
        assert payload["progress_icon"] is None
        assert set(payload["events"]) == set(EventKind.values)
        assert payload["events"]["bust"] == {
            "enabled": True,
            "title": "Выбыл",
            "caption": "{name} · {place} место",
            "style": "stamp",
            "seconds": 5,
            "sound": None,
        }
        assert payload["events"]["winner"]["seconds"] == 0
        assert not payload["events"]["rebuy"]["enabled"]
        assert not payload["events"]["break"]["enabled"]

    def test_theme_rows_override_their_kind(self, db, django_assert_num_queries):
        theme = Theme.objects.create(name="Вечер", is_active=True, tips="раз\nдва")
        sound = themes.store_sound("a.ogg", OGG, "audio/ogg")
        ThemeEvent.objects.create(
            theme=theme,
            kind=EventKind.REBUY,
            title="Снова в строю",
            caption="{name}",
            style=OverlayStyle.LOWER_THIRD,
            seconds=3,
            sound=sound,
        )
        with django_assert_num_queries(2):
            payload = themes.theme_payload(themes.effective_theme())

        assert payload["name"] == "Вечер" and payload["tips"] == ["раз", "два"]
        assert payload["events"]["rebuy"] == {
            "enabled": True,
            "title": "Снова в строю",
            "caption": "{name}",
            "style": "lower-third",
            "seconds": 3,
            "sound": f"/tablo/sound/{sound.sha256}/",
        }
        assert payload["events"]["bust"] == themes.DEFAULTS["bust"]

    def test_accent_and_cover(self, db, django_assert_num_queries):
        theme = Theme.objects.create(name="Вечер", is_active=True, accent="#f2ede3")
        cover = themes.store_cover(theme, JPEG, "image/jpeg")
        with django_assert_num_queries(2):
            payload = themes.theme_payload(themes.effective_theme())
        assert payload["accent"] == "#f2ede3"
        assert payload["cover"] == f"/tablo/cover/{cover.sha256}/"

        cover.delete()
        assert themes.theme_payload(themes.effective_theme())["cover"] is None

    def test_cover_bytes_are_never_loaded(self, db):
        theme = Theme.objects.create(name="Вечер", is_active=True)
        themes.store_cover(theme, JPEG, "image/jpeg")
        with CaptureQueriesContext(connection) as queries:
            themes.theme_payload(themes.effective_theme())
        sql = " ".join(query["sql"] for query in queries.captured_queries)
        assert '"live_themecover"."sha256"' in sql
        assert '"live_themecover"."data"' not in sql

    def test_progress_icon(self, db, django_assert_num_queries):
        theme = Theme.objects.create(name="Вечер", is_active=True)
        assert themes.theme_payload(themes.effective_theme())["progress_icon"] is None
        icon = store_icon(theme)
        with django_assert_num_queries(2):
            payload = themes.theme_payload(themes.effective_theme())
        assert payload["progress_icon"] == f"/tablo/icon/{icon.sha256}/"

        icon.delete()
        assert themes.theme_payload(themes.effective_theme())["progress_icon"] is None

    def test_progress_icon_bytes_are_never_loaded(self, db):
        theme = Theme.objects.create(name="Вечер", is_active=True)
        store_icon(theme)
        for loaded in (themes.effective_theme, lambda: themes.theme_with_events(theme.pk)):
            with CaptureQueriesContext(connection) as queries:
                themes.theme_payload(loaded())
            sql = " ".join(query["sql"] for query in queries.captured_queries)
            assert '"live_themeprogressicon"."sha256"' in sql
            assert '"live_themeprogressicon"."data"' not in sql

    def test_inactive_theme_is_ignored(self, db):
        Theme.objects.create(name="Вечер")
        assert themes.effective_theme() is None
        assert themes.effective_theme_label() is None

    def test_level_sound(self, db, django_assert_num_queries):
        sound = themes.store_sound("gong.ogg", OGG, "audio/ogg")
        Theme.objects.create(name="Вечер", is_active=True, level_sound=sound)
        with django_assert_num_queries(2) as queries:
            payload = themes.theme_payload(themes.effective_theme())
        assert payload["level_sound"] == f"/tablo/sound/{sound.sha256}/"
        sql = " ".join(query["sql"] for query in queries.captured_queries)
        assert '"live_themesound"."sha256"' in sql
        assert '"live_themesound"."data"' not in sql

    def test_no_level_sound(self, db):
        assert themes.theme_payload(None)["level_sound"] is None
        Theme.objects.create(name="Вечер", is_active=True)
        assert themes.theme_payload(themes.effective_theme())["level_sound"] is None


class TestEffectiveTheme:
    def test_active_wins_over_default(self, db, django_assert_num_queries):
        Theme.objects.create(name="Обычная", is_default=True)
        active = Theme.objects.create(name="Вечер", is_active=True)
        with django_assert_num_queries(2):
            assert themes.effective_theme() == active
        with django_assert_num_queries(1):
            assert themes.effective_theme_label() == ("Вечер", "активна")

    def test_default_without_an_active_theme(self, db):
        default = Theme.objects.create(name="Обычная", is_default=True)
        Theme.objects.create(name="Вечер")
        assert themes.effective_theme() == default
        assert themes.effective_theme_label() == ("Обычная", "по умолчанию")

    def test_active_and_default_at_once(self, db):
        both = Theme.objects.create(name="Вечер", is_active=True, is_default=True)
        assert themes.effective_theme() == both
        assert themes.effective_theme_label() == ("Вечер", "активна")

    def test_none(self, db, django_assert_num_queries):
        with django_assert_num_queries(1):
            assert themes.effective_theme() is None
        with django_assert_num_queries(1):
            assert themes.effective_theme_label() is None

    def test_the_whole_theme_wins(self, db):
        """An active theme never borrows the default theme's sounds, rows or progress icon."""
        gong = themes.store_sound("gong.ogg", OGG, "audio/ogg")
        fanfare = themes.store_sound("fanfare.wav", WAV, "audio/wav")
        default = Theme.objects.create(name="Обычная", is_default=True, level_sound=gong)
        ThemeEvent.objects.create(
            theme=default, kind=EventKind.WINNER, title="Чемпион", caption="{name}", sound=fanfare
        )
        store_icon(default)
        Theme.objects.create(name="Вечер", is_active=True)

        payload = themes.theme_payload(themes.effective_theme())
        assert payload["name"] == "Вечер"
        assert payload["level_sound"] is None
        assert payload["progress_icon"] is None
        assert payload["events"]["winner"] == themes.DEFAULTS["winner"]

    def test_default_theme_turns_on_only_what_it_defines(self, db):
        Theme.objects.create(name="Обычная", is_default=True)
        payload = themes.theme_payload(themes.effective_theme())
        assert payload["name"] == "Обычная"
        assert payload["events"] == themes.theme_payload(None)["events"]


class TestKinds:
    @pytest.mark.parametrize(
        ("place", "kind"),
        [(9, "bust"), (5, "bust"), (4, "bubble_burst"), (3, "bust_itm"), (2, "bust_itm")],
    )
    def test_bust_kind(self, place, kind):
        assert themes.bust_kind(place, 3) == kind


class TestEvents:
    def test_bust_stores_its_place(self, five):
        game, results = five
        assert bust(game, results[0]).place == 5
        assert bust(game, results[1]).place == 4

    def test_a_whole_tournament(self, five):
        game, (a, b, c, d, e) = five
        for result in (a, b, c, d):
            bust(game, result)

        found, cursor = events(game)

        assert [(event.kind, event.name, event.place) for event in found] == [
            ("bust", "Альфа", 5),
            ("bubble_burst", "Браво", 4),
            ("bust_itm", "Чарли", 3),
            ("bust_itm", "Дельта", 2),
            ("winner", "Эхо", 1),
        ]
        # No prize amounts: payouts are known only on the results screen.
        assert [event.amount for event in found] == [None] * 5
        assert [event.note for event in found] == [
            "в игре 4 из 5",
            "в игре 3 из 5",
            "в игре 2 из 5",
            "в игре 1 из 5",
            "1 место из 5",
        ]
        assert cursor == LiveAction.objects.filter(game=game).latest("pk").pk
        assert found[-1].id == f"{found[-2].id}-winner"

    def test_nothing_twice(self, five):
        game, results = five
        bust(game, results[0])
        _, cursor = events(game)

        assert events(game, cursor) == ([], cursor)
        bust(game, results[1])
        found, _ = events(game, cursor)
        assert [event.name for event in found] == ["Браво"]

    def test_cursor_skips_other_actions(self, five):
        game, results = five
        actions.set_paid(game.pk, key(), None, results[0].pk, True)
        assert events(game) == ([], 0)

    def test_undone_bust_is_not_sent(self, five):
        game, results = five
        action = bust(game, results[0])
        actions.undo(action.pk, None)

        found, cursor = events(game)
        assert found == []
        assert cursor == action.pk

    def test_restored_bust_is_not_sent(self, five):
        game, results = five
        bust(game, results[0])
        actions.restore(game.pk, key(), None, results[0].pk)
        assert events(game)[0] == []

    def test_undone_last_bust_has_no_winner(self, five):
        game, results = five
        for result in results[:3]:
            bust(game, result)
        _, cursor = events(game)
        last = bust(game, results[3])
        actions.undo(last.pk, None)

        assert events(game, cursor)[0] == []

    def test_rebuy(self, five):
        game, results = five
        actions.rebuy(game.pk, key(), None, results[0].pk)
        actions.rebuy(game.pk, key(), None, results[0].pk)

        found, _ = events(game)
        assert [(e.kind, e.name, e.amount, e.count, e.note) for e in found] == [
            ("rebuy", "Альфа", 50, 1, "ребай № 1"),
            ("rebuy", "Альфа", 50, 2, "ребай № 2"),
        ]

    def test_hold(self, five, frozen, settings):
        settings.THEME_EVENT_HOLD_SECONDS = 10
        game, results = five
        bust(game, results[0])
        assert events(game) == ([], 0)

        frozen.advance(seconds=10)
        assert [event.name for event in events(game)[0]] == ["Альфа"]

    def test_old_events_are_dropped_but_not_the_winner(self, five, frozen):
        game, results = five
        for result in results[:4]:
            bust(game, result)
        frozen.advance(minutes=5)

        found, _ = events(game)
        assert [event.kind for event in found] == ["winner"]

    def test_query_count(self, five, django_assert_num_queries):
        game, results = five
        for result in results[:3]:
            bust(game, result)
        game.refresh_from_db()
        totals = stats.live_totals(game)
        with django_assert_num_queries(1):
            themes.table_events(game, 0, totals, timezone.now())

        bust(game, results[3])
        with django_assert_num_queries(2):
            found, _ = themes.table_events(game, 0, totals, timezone.now())
        assert found[-1].kind == "winner"

    def test_latest_cursor(self, five):
        game, _ = five
        assert themes.latest_cursor(game) == LiveAction.objects.filter(game=game).latest("pk").pk

    @pytest.mark.parametrize(
        ("value", "cursor"), [("12", 12), ("0", 0), ("", None), ("x", None), ("-3", None)]
    )
    def test_parse_cursor(self, value, cursor):
        assert themes.parse_cursor(value) == cursor


def test_samples_cover_every_announced_kind():
    samples = themes.sample_events()
    assert set(samples) == set(EventKind.values) - {EventKind.BREAK}
    assert all(sample["name"] == themes.SAMPLE_NAME for sample in samples.values())
    assert [kind for kind, sample in samples.items() if sample["amount"] is not None] == ["rebuy"]
