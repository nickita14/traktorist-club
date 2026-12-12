"""Theme nights (Тематика) on the display (табло): announcements built from the table log.

The display syncs its state every few seconds (``live.views.display_state``) and passes the last
action it has seen (the cursor). ``table_events`` answers with what happened since, as public
facts only (``Player.label``, the place, a rebuy's amount), and ``theme_payload`` with how to
show each kind: the effective theme's rows (``effective_theme``: the active theme, else the
default one), else ``DEFAULTS``. The whole theme wins: an active theme never borrows a row or a
sound from the default theme.

Kinds of a bust, by the place the player got (``LiveAction.place``, stored when it was pressed)
and the season's paid places: ``bubble_burst`` (place paid + 1: everyone left is in the money),
else ``bust_itm`` (a prize place), else ``bust``. The bust at place 2 is followed by ``winner``,
the one player still in. A bust or rebuy that was undone (or a bust reversed by "вернуть") before
the display saw it is never sent; one already shown stays shown. ``break`` is no event: the
display sees the break on its own clock.
"""

import datetime
import hashlib
import string
import struct
from dataclasses import dataclass
from typing import NamedTuple

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Max, Prefetch, Q
from django.urls import reverse

from club import stats
from club.models import Game, Season
from live.models import (
    ActionKind,
    CoverType,
    EventKind,
    IconType,
    LiveAction,
    OverlayStyle,
    SoundType,
    Theme,
    ThemeCover,
    ThemeEvent,
    ThemeProgressIcon,
    ThemeSound,
)

# What a caption or title of each kind may use, in the order the admin lists them.
PLACEHOLDER_ORDER = ("name", "place", "amount", "count")
PLACEHOLDERS = {
    EventKind.BUST: {"name", "place"},
    EventKind.BUST_ITM: {"name", "place"},
    EventKind.BUBBLE_BURST: {"name", "place"},
    EventKind.REBUY: {"name", "amount", "count"},
    EventKind.WINNER: {"name"},
    EventKind.BREAK: set(),
}
PLACEHOLDER_HELP = "{name} имя, {place} место (выбывание), {amount} сумма и {count} номер ребая."
# No prize amount on a bust or the winner: payouts are known only on the results screen
# ("Итоги"), where the bank is split among the places actually filled in and can be edited.


def _event(enabled, title, caption, style, seconds) -> dict:
    return {
        "enabled": enabled,
        "title": title,
        "caption": caption,
        "style": style,
        "seconds": seconds,
        "sound": None,
    }


# Without a theme (active or default), or for a kind the theme has no row for: the club's own
# announcement.
DEFAULTS = {
    EventKind.BUST: _event(True, "Выбыл", "{name} · {place} место", OverlayStyle.STAMP, 5),
    EventKind.BUST_ITM: _event(
        True, "Выбыл в призах", "{name} · {place} место", OverlayStyle.STAMP, 6
    ),
    EventKind.BUBBLE_BURST: _event(
        True, "Все в призах", "{name} · {place} место", OverlayStyle.STAMP, 6
    ),
    EventKind.WINNER: _event(True, "Победитель", "{name}", OverlayStyle.STAMP, 0),
    EventKind.REBUY: _event(False, "Ребай", "{name}", OverlayStyle.LOWER_THIRD, 4),
    EventKind.BREAK: _event(False, "Перерыв", "", OverlayStyle.FULLSCREEN, 0),
}

# Bust and rebuy presses: the only actions the display announces.
EVENT_ACTIONS = (ActionKind.ELIMINATE, ActionKind.REBUY)
# Events per sync at most; the rest come with the next one.
MAX_EVENTS = 20


def template_error(kind: str, text: str) -> str | None:
    """Why ``text`` is no valid title or caption for ``kind`` (None when it is).

    Only bare ``{name}``-style fields of the kind are allowed: no format specs, conversions,
    attributes or indexes. The server never formats a caption; the display substitutes the
    values itself.
    """
    allowed = PLACEHOLDERS.get(kind, set())
    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError:
        return "Непарная фигурная скобка: саму скобку пишите как {{ или }}."
    for _literal, field, spec, conversion in parsed:
        if field is None:
            continue
        if field in allowed and not spec and conversion is None:
            continue
        names = [f"{{{name}}}" for name in PLACEHOLDER_ORDER if name in allowed]
        can = f"можно {', '.join(names)}" if names else "подстановок нет"
        shown = (
            "{" + field + (f"!{conversion}" if conversion else "") + (f":{spec}" if spec else "")
        )
        shown += "}"
        return f"Неизвестная подстановка {shown}: здесь {can}."
    return None


# Sounds.

EXTENSIONS = {".mp3": SoundType.MP3, ".ogg": SoundType.OGG, ".wav": SoundType.WAV}


def sniff(head: bytes) -> str | None:
    """The sound type the file's first bytes say, or None."""
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return SoundType.MP3
    if head.startswith(b"OggS"):
        return SoundType.OGG
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return SoundType.WAV
    return None


def read_sound(upload) -> tuple[bytes, str]:
    """The bytes and type of an uploaded sound; ValidationError for a wrong one."""
    limit = settings.THEME_SOUND_MAX_BYTES
    name = upload.name or ""
    extension = name[name.rfind(".") :].lower() if "." in name else ""
    expected = EXTENSIONS.get(extension)
    if expected is None:
        raise ValidationError("Звук: только mp3, ogg или wav.")
    if upload.size is not None and upload.size > limit:
        raise ValidationError(f"Звук больше {limit // 1024} КБ.")
    data = b"".join(upload.chunks())
    if len(data) > limit:
        raise ValidationError(f"Звук больше {limit // 1024} КБ.")
    if not data:
        raise ValidationError("Файл пустой.")
    if sniff(data[:16]) != expected:
        raise ValidationError(f"Это не {expected.label}: файл не похож на звук такого формата.")
    return data, expected


def store_sound(name: str, data: bytes, content_type: str) -> ThemeSound:
    """The sound with these bytes: a new row, or the one already stored."""
    digest = hashlib.sha256(data).hexdigest()
    sound, _ = ThemeSound.objects.get_or_create(
        sha256=digest,
        defaults={
            "name": name[:100],
            "content_type": content_type,
            "size": len(data),
            "data": data,
        },
    )
    return sound


def sound_url(sound: ThemeSound | None) -> str | None:
    return None if sound is None else reverse("tablo_sound", args=[sound.sha256])


def size_label(size: int) -> str:
    """A file size for the admin: "12 КБ", "1,4 МБ"."""
    if size < 1024 * 1024:
        return f"{max(round(size / 1024), 1)} КБ"
    return f"{size / (1024 * 1024):.1f} МБ".replace(".", ",")


# The break screen image (Обложка). No SVG: it can carry scripts, and uploads are served from
# the site's own origin.

COVER_EXTENSIONS = {
    ".jpg": CoverType.JPEG,
    ".jpeg": CoverType.JPEG,
    ".png": CoverType.PNG,
    ".webp": CoverType.WEBP,
}


def sniff_cover(head: bytes) -> str | None:
    """The image type the file's first bytes say, or None."""
    if head.startswith(b"\xff\xd8\xff"):
        return CoverType.JPEG
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return CoverType.PNG
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return CoverType.WEBP
    return None


def read_cover(upload) -> tuple[bytes, str]:
    """The bytes and type of an uploaded cover; ValidationError for a wrong one."""
    limit = settings.THEME_COVER_MAX_BYTES
    too_big = f"Обложка больше {limit // (1024 * 1024)} МБ."
    name = upload.name or ""
    extension = name[name.rfind(".") :].lower() if "." in name else ""
    expected = COVER_EXTENSIONS.get(extension)
    if expected is None:
        raise ValidationError("Обложка: только jpg, png или webp.")
    if upload.size is not None and upload.size > limit:
        raise ValidationError(too_big)
    data = b"".join(upload.chunks())
    if len(data) > limit:
        raise ValidationError(too_big)
    if not data:
        raise ValidationError("Файл пустой.")
    if sniff_cover(data[:16]) != expected:
        raise ValidationError(f"Это не {expected.label}: файл не похож на картинку такого формата.")
    return data, expected


def store_cover(theme: Theme, data: bytes, content_type: str) -> ThemeCover:
    """Sets (or replaces) the theme's cover."""
    cover, _ = ThemeCover.objects.update_or_create(
        theme=theme,
        defaults={
            "content_type": content_type,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "data": data,
        },
    )
    return cover


def theme_cover(theme: Theme | None) -> ThemeCover | None:
    """The theme's cover, or None (no query when ``cover`` was select_related)."""
    if theme is None or theme.pk is None:
        return None
    try:
        return theme.cover
    except ThemeCover.DoesNotExist:
        return None


def cover_url(cover: ThemeCover | None) -> str | None:
    return None if cover is None else reverse("tablo_cover", args=[cover.sha256])


# The progress icon (Значок прогресса): rides the display's level progress bar on the felt, so it
# needs a transparent background. png or webp only (no SVG, like the cover); the format, the sides
# and the transparency are read from the bytes with the standard library.

PROGRESS_ICON_EXTENSIONS = {".png": IconType.PNG, ".webp": IconType.WEBP}
PROGRESS_ICON_MIN_PX = 16
PROGRESS_ICON_MAX_PX = 512
# Width over height: from 1:2 (tall) to 4:1 (long, like the tractor).
PROGRESS_ICON_MIN_ASPECT = 1 / 2
PROGRESS_ICON_MAX_ASPECT = 4

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# PNG colour types with an alpha channel: grey + alpha, RGBA. Others need a tRNS chunk.
PNG_ALPHA_TYPES = {4, 6}


class ProgressIconFile(NamedTuple):
    data: bytes
    content_type: str
    width: int
    height: int


class _NotAnImage(Exception):
    """The bytes start like the format but their structure is broken."""


class _ImageFacts(NamedTuple):
    width: int
    height: int
    transparent: bool


def _png_facts(data: bytes) -> _ImageFacts:
    """Sides and transparency of a PNG: IHDR first, then the chunks up to the first IDAT (a
    tRNS chunk before it makes a type without alpha transparent)."""
    position = len(PNG_SIGNATURE)
    if len(data) < position + 8 + 13 + 4:
        raise _NotAnImage
    length, kind = struct.unpack(">I4s", data[position : position + 8])
    if kind != b"IHDR" or length != 13:
        raise _NotAnImage
    width, height, _depth, colour_type = struct.unpack(">IIBB", data[position + 8 : position + 18])
    transparent = colour_type in PNG_ALPHA_TYPES
    position += 8 + length + 4
    # Walk the chunks to the image data: every length must stay inside the file.
    while True:
        if position + 8 > len(data):
            raise _NotAnImage
        length, kind = struct.unpack(">I4s", data[position : position + 8])
        if position + 8 + length + 4 > len(data) or kind == b"IEND":
            raise _NotAnImage
        if kind == b"IDAT":
            return _ImageFacts(width, height, transparent)
        transparent = transparent or kind == b"tRNS"
        position += 8 + length + 4


def _webp_facts(data: bytes) -> _ImageFacts:
    """Sides and transparency of a WebP from its first chunk (VP8X, VP8L or the lossy VP8)."""
    if len(data) < 30:
        raise _NotAnImage
    chunk = data[12:16]
    if chunk == b"VP8X":
        transparent = bool(data[20] & 0x10)
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
    elif chunk == b"VP8L":
        if data[20] != 0x2F:
            raise _NotAnImage
        bits = int.from_bytes(data[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        transparent = bool(bits >> 28 & 1)
    elif chunk == b"VP8 ":
        # Lossy without the extended header: no alpha. The sides do not matter then.
        return _ImageFacts(0, 0, False)
    else:
        raise _NotAnImage
    return _ImageFacts(width, height, transparent)


def check_progress_icon(data: bytes, name: str) -> ProgressIconFile:
    """A progress icon's bytes checked against its file name; ValidationError (Russian) when the
    format, size, transparency or sides are wrong. The bytes decide, never the name alone."""
    extension = name[name.rfind(".") :].lower() if "." in name else ""
    expected = PROGRESS_ICON_EXTENSIONS.get(extension)
    if expected is None:
        raise ValidationError("Значок: только png или webp.")
    if not data:
        raise ValidationError("Файл пустой.")
    limit = settings.THEME_PROGRESS_ICON_MAX_BYTES
    if len(data) > limit:
        raise ValidationError(f"Значок больше {limit // 1024} КБ.")
    not_it = f"Это не {expected.label}: файл не похож на картинку такого формата."
    if sniff_cover(data[:16]) != expected:
        raise ValidationError(not_it)
    try:
        facts = _png_facts(data) if expected == IconType.PNG else _webp_facts(data)
    except _NotAnImage:
        raise ValidationError(not_it) from None
    if not facts.transparent:
        raise ValidationError("Значок без прозрачного фона.")
    sides = (facts.width, facts.height)
    if not all(PROGRESS_ICON_MIN_PX <= side <= PROGRESS_ICON_MAX_PX for side in sides):
        raise ValidationError(
            f"Значок: от {PROGRESS_ICON_MIN_PX} до {PROGRESS_ICON_MAX_PX} px по каждой стороне."
        )
    if not PROGRESS_ICON_MIN_ASPECT <= facts.width / facts.height <= PROGRESS_ICON_MAX_ASPECT:
        raise ValidationError("Значок слишком вытянутый: от 1:2 до 4:1.")
    return ProgressIconFile(data, expected.value, facts.width, facts.height)


def read_progress_icon(upload) -> ProgressIconFile:
    """An uploaded progress icon, checked; ValidationError for a wrong one."""
    limit = settings.THEME_PROGRESS_ICON_MAX_BYTES
    too_big = f"Значок больше {limit // 1024} КБ."
    name = upload.name or ""
    extension = name[name.rfind(".") :].lower() if "." in name else ""
    if extension not in PROGRESS_ICON_EXTENSIONS:
        raise ValidationError("Значок: только png или webp.")
    if upload.size is not None and upload.size > limit:
        raise ValidationError(too_big)
    data = bytearray()
    for chunk in upload.chunks():
        data += chunk
        if len(data) > limit:
            raise ValidationError(too_big)
    return check_progress_icon(bytes(data), name)


def store_progress_icon(theme: Theme, icon: ProgressIconFile) -> ThemeProgressIcon:
    """Sets (or replaces) the theme's progress icon."""
    row, _ = ThemeProgressIcon.objects.update_or_create(
        theme=theme,
        defaults={
            "content_type": icon.content_type,
            "size": len(icon.data),
            "width": icon.width,
            "height": icon.height,
            "sha256": hashlib.sha256(icon.data).hexdigest(),
            "data": icon.data,
        },
    )
    return row


def theme_progress_icon(theme: Theme | None) -> ThemeProgressIcon | None:
    """The theme's progress icon, or None (no query when ``progress_icon`` was select_related)."""
    if theme is None or theme.pk is None:
        return None
    try:
        return theme.progress_icon
    except ThemeProgressIcon.DoesNotExist:
        return None


def progress_icon_url(icon: ThemeProgressIcon | None) -> str | None:
    return None if icon is None else reverse("tablo_progress_icon", args=[icon.sha256])


# The accent colour.


def _luminance(color: str) -> float:
    def channel(hex_pair: str) -> float:
        value = int(hex_pair, 16) / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (channel(color[i : i + 2]) for i in (1, 3, 5))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(first: str, second: str) -> float:
    """The WCAG contrast ratio of two #rrggbb colours."""
    light, dark = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def contrast_on_ink(color: str) -> float:
    """Contrast of ``color`` on the break screen's background (the ink token)."""
    from live.manifest import tokens

    return contrast(color, tokens()["ink"])


# The theme.


def _themes():
    """Themes with their cover and progress icon rows, level sound, events and sounds (none of
    their bytes)."""
    events = ThemeEvent.objects.select_related("sound").defer("sound__data")
    return (
        Theme.objects.select_related("cover", "progress_icon", "level_sound")
        .defer("cover__data", "progress_icon__data", "level_sound__data")
        .prefetch_related(Prefetch("events", queryset=events))
    )


def _effective(queryset):
    """The active theme first, else the default one (no row when neither)."""
    return queryset.filter(Q(is_active=True) | Q(is_default=True)).order_by("-is_active")


def effective_theme() -> Theme | None:
    """The theme the display plays: the active theme, else the default theme, else None.

    With its cover, progress icon, level sound, events and sounds (no file bytes). Two queries,
    one when there is no such theme. The theme comes whole: nothing is borrowed from the default
    theme.
    """
    return _effective(_themes()).first()


class ThemeLabel(NamedTuple):
    """How the live screens name the effective theme: "Тема: <name> (<state>)"."""

    name: str
    state: str


ACTIVE_LABEL = "активна"
DEFAULT_LABEL = "по умолчанию"


def effective_theme_label() -> ThemeLabel | None:
    """The effective theme's name and why it plays ("активна" or "по умолчанию"), or None.

    One query.
    """
    row = _effective(Theme.objects).values("name", "is_active").first()
    if row is None:
        return None
    return ThemeLabel(row["name"], ACTIVE_LABEL if row["is_active"] else DEFAULT_LABEL)


def theme_with_events(pk: int) -> Theme | None:
    return _themes().filter(pk=pk).first()


def theme_payload(theme: Theme | None) -> dict:
    """How the display shows each kind, every kind present."""
    rows = {row.kind: row for row in theme.events.all()} if theme else {}
    events = {}
    for kind in EventKind.values:
        row = rows.get(kind)
        if row is None:
            events[kind] = dict(DEFAULTS[kind])
        else:
            events[kind] = {
                "enabled": row.enabled,
                "title": row.title,
                "caption": row.caption,
                "style": row.style,
                "seconds": row.seconds,
                "sound": sound_url(row.sound),
            }
    return {
        "name": theme.name if theme else "",
        "tips": theme.tip_list if theme else [],
        "accent": theme.accent if theme else "",
        "cover": cover_url(theme_cover(theme)),
        "progress_icon": progress_icon_url(theme_progress_icon(theme)),
        "level_sound": sound_url(theme.level_sound) if theme else None,
        "events": events,
    }


# Events.


@dataclass(frozen=True)
class Event:
    id: str
    kind: str
    name: str
    place: int | None = None
    amount: int | None = None
    count: int | None = None
    note: str = ""

    def as_json(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "place": self.place,
            "amount": self.amount,
            "count": self.count,
            "note": self.note,
        }


def latest_cursor(game: Game) -> int:
    """The game's latest action: a display that opens now starts after it. One query."""
    return game.live_actions.aggregate(top=Max("pk"))["top"] or 0


def parse_cursor(value: str | None) -> int | None:
    try:
        cursor = int(value or "")
    except ValueError:
        return None
    return cursor if cursor >= 0 else None


def bust_kind(place: int, paid_places: int) -> str:
    if place == paid_places + 1:
        return EventKind.BUBBLE_BURST
    if place <= paid_places:
        return EventKind.BUST_ITM
    return EventKind.BUST


def in_game_note(left: int, total: int) -> str:
    return f"в игре {left} из {total}"


def table_events(
    game: Game, cursor: int, totals: stats.LiveTotals, now: datetime.datetime
) -> tuple[list[Event], int]:
    """What happened after ``cursor`` and the new cursor. One query, two after the last bust.

    ``game.season`` must be loaded. Presses younger than THEME_EVENT_HOLD_SECONDS wait for the
    next sync; older than THEME_EVENT_MAX_AGE_SECONDS are skipped (the winner is not).
    """
    hold = datetime.timedelta(seconds=settings.THEME_EVENT_HOLD_SECONDS)
    max_age = datetime.timedelta(seconds=settings.THEME_EVENT_MAX_AGE_SECONDS)
    actions = list(
        LiveAction.objects.filter(
            game=game, pk__gt=cursor, kind__in=EVENT_ACTIONS, created_at__lte=now - hold
        )
        .select_related("result__player")
        .order_by("pk")[:MAX_EVENTS]
    )
    if not actions:
        return [], cursor
    season = game.season
    events = []
    for action in actions:
        result = action.result
        if action.undone_at is not None or result is None:
            continue
        fresh = now - action.created_at <= max_age
        label = result.player.label
        if action.kind == ActionKind.REBUY:
            if fresh:
                before, after = action.before or {}, action.after or {}
                events.append(
                    Event(
                        id=str(action.pk),
                        kind=EventKind.REBUY,
                        name=label,
                        amount=after.get("buyin", 0) - before.get("buyin", 0),
                        count=after.get("rebuys"),
                        note=f"ребай № {after.get('rebuys')}",
                    )
                )
            continue
        # A bust still stands while the player's out_order is the one it gave.
        place = action.place
        if place is None or result.out_order != (action.after or {}).get("out_order"):
            continue
        if fresh:
            kind = bust_kind(place, season.paid_places)
            events.append(
                Event(
                    id=str(action.pk),
                    kind=kind,
                    name=label,
                    place=place,
                    note=in_game_note(place - 1, totals.players),
                )
            )
        if place == 2:
            still_in = list(
                game.results.filter(out_order__isnull=True).select_related("player")[:2]
            )
            if len(still_in) == 1:
                events.append(
                    Event(
                        id=f"{action.pk}-winner",
                        kind=EventKind.WINNER,
                        name=still_in[0].player.label,
                        place=1,
                        note=f"1 место из {totals.players}",
                    )
                )
    return events, actions[-1].pk


# The preview page ("Проверить" on a theme): invented values, no game.

SAMPLE_NAME = "Игрок"
SAMPLE_PLAYERS = 9
SAMPLE_BANK = 900


def sample_events() -> dict[str, dict]:
    """One invented event per kind, worked out with the default season rules."""
    season = Season()
    paid = season.paid_places
    bust_place = paid + 4
    return {
        EventKind.BUST: Event(
            "sample-bust",
            EventKind.BUST,
            SAMPLE_NAME,
            place=bust_place,
            note=in_game_note(bust_place - 1, SAMPLE_PLAYERS),
        ).as_json(),
        EventKind.BUBBLE_BURST: Event(
            "sample-bubble",
            EventKind.BUBBLE_BURST,
            SAMPLE_NAME,
            place=paid + 1,
            note=in_game_note(paid, SAMPLE_PLAYERS),
        ).as_json(),
        EventKind.BUST_ITM: Event(
            "sample-itm",
            EventKind.BUST_ITM,
            SAMPLE_NAME,
            place=paid,
            note=in_game_note(paid - 1, SAMPLE_PLAYERS),
        ).as_json(),
        EventKind.WINNER: Event(
            "sample-winner",
            EventKind.WINNER,
            SAMPLE_NAME,
            place=1,
            note=f"1 место из {SAMPLE_PLAYERS}",
        ).as_json(),
        EventKind.REBUY: Event(
            "sample-rebuy",
            EventKind.REBUY,
            SAMPLE_NAME,
            amount=season.rebuy_price,
            count=2,
            note="ребай № 2",
        ).as_json(),
    }
