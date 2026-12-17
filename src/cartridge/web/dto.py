"""Response DTOs for the web layer (spec 9, 10), built field by field from catalog and registry dataclasses.

Rows are never splatted into a response, so a path, target ref or host can't reach a browser by accident.
"""

from __future__ import annotations

from typing import Literal, TypedDict

from cartridge import __version__
from cartridge.catalog import (
    Availability,
    GameAbout,
    GameItem,
    GamePlay,
    Library,
    PlayDevice,
    PlayedItem,
    RatedItem,
    Ratings,
    RecentItem,
    Stats,
    SyncState,
    SystemItem,
)
from cartridge.core import Core
from cartridge.db import Facets, FacetValue
from cartridge.icons import IconStore

Mode = Literal["lan", "remote"]


class ErrorDTO(TypedDict):
    code: str
    message: str


class NowPlayingDTO(TypedDict):
    title: str
    system_id: str
    game: str | None
    started_at: str | None


class LastLaunchedDTO(TypedDict):
    game: str
    title: str
    at: str


class SyncDTO(TypedDict):
    running: bool
    status: str | None
    finished_at: str | None
    last_good_at: str | None
    error: str | None
    seen: int
    added: int
    missing: int


class DeviceDTO(TypedDict):
    name: str
    label: str
    model: str
    platform: str
    state: str
    message: str | None
    version: str | None
    now_playing: NowPlayingDTO | None
    last_launched: LastLaunchedDTO | None
    sync: SyncDTO | None


class SyncEventDTO(TypedDict):
    device: str
    status: str | None
    added: int | None  # games new in a finished run; None for started or interrupted runs
    missing: int | None


class SystemDTO(TypedDict):
    id: str
    name: str
    manufacturer: str | None
    game_count: int
    pinned: bool
    icon_url: str  # always set: a custom icon's route (with a version), else a bundled file
    icon_uploaded: bool  # the icon in use was chosen in the browser, so it can be put back to the default


class AvailabilityDTO(TypedDict):
    available: bool
    reason: str | None


class VariantDTO(TypedDict):
    id: str  # a game id: launch, star and art take it like any other
    label: str  # from the file name only, never a path or folder
    favorite: bool
    devices: dict[str, AvailabilityDTO]
    art_url: str  # /art/<id>, plus ?v=<version> while it shows an uploaded cover (spec 8)
    uploaded_cover: bool  # it has an uploaded cover of its own, so "Use automatic cover" applies (spec 10)


class GameDTO(TypedDict):
    id: str  # the group's primary member
    title: str
    system_id: str
    system_name: str
    favorite: bool  # any member is a favorite
    devices: dict[str, AvailabilityDTO]  # the union over members
    variants: list[VariantDTO]  # the offered members, primary first; one entry for a game with one version
    art_url: str  # the tile's art: the primary's, as VariantDTO.art_url
    rating: (
        float | None
    )  # stars, 0.5 to 5 in halves: the tile's own, whichever version it was set from; null if unrated


class PlayDeviceDTO(TypedDict):
    name: str
    label: str


class PlayByDeviceDTO(TypedDict):
    name: str
    label: str
    seconds: int
    last_played_at: str


class PlayByVersionDTO(TypedDict):
    label: str  # the version's label, never a path
    seconds: int


class PlaySessionDTO(TypedDict):
    started_at: str
    seconds: int
    device: PlayDeviceDTO


class PlayDTO(TypedDict):
    last_played_at: str | None  # null when never played
    last_device: PlayDeviceDTO | None
    first_played_at: str | None
    total_seconds: int
    sessions: int
    by_device: list[PlayByDeviceDTO]  # empty unless more than one device has sessions
    by_version: list[PlayByVersionDTO]  # empty unless more than one version has sessions
    recent: list[PlaySessionDTO]  # newest first, at most five
    playing_on: str | None  # a device name while a session of this game runs
    as_of: str | None  # set when an offline device has the game: its numbers are as of this time


class GameDetailDTO(GameDTO):
    """The answer for one game (`/api/games/{id}`): the tile, plus what the list leaves out."""

    play: PlayDTO


class FacetValueDTO(TypedDict):
    value: str  # what the list takes back (genre=, players=, decade=, board=)
    label: str  # plain text from a tag, never a path
    count: int  # tiles


class FacetsDTO(TypedDict):
    """`/api/facets`: the metadata a list could narrow to, each with its tile count under every other filter."""

    genres: list[FacetValueDTO]
    players: list[FacetValueDTO]  # "N+ players"
    decades: list[FacetValueDTO]
    boards: list[FacetValueDTO]  # arcade boards


class ShotDTO(TypedDict):
    kind: str  # screenshot | titleshot
    url: str  # /art/<id>/<kind>


class AboutDTO(TypedDict):
    """`/api/games/{id}/about`: the sheet's About section for one version (spec 10)."""

    id: str
    year: int | None
    players: int | None
    developer: str | None
    genres: list[str]
    boards: list[str]
    description: str | None  # plain text, at most 1200 characters; set as text, never as HTML
    images: list[ShotDTO]  # empty unless a device that has the game is online
    online: bool  # a device that has the game is online


class GamePageDTO(TypedDict):
    games: list[GameDTO]
    total: int
    offset: int


class RecentDTO(TypedDict):
    device: str
    game: str | None
    title: str
    system_id: str
    started_at: str
    play_time: int
    as_of: str | None


class PlayedDTO(TypedDict):
    game: str | None  # the tile's primary member, which opens its sheet; None for a session nothing matched
    last_game: str | None  # the version played last
    title: str
    system_id: str
    system_name: str
    seconds: int
    sessions: int
    last_played: str


class SystemTimeDTO(TypedDict):
    id: str
    name: str
    seconds: int
    sessions: int


class DeviceTimeDTO(TypedDict):
    name: str
    label: str
    seconds: int
    sessions: int


class SessionDTO(TypedDict):
    device: str
    game: str | None
    title: str
    system_id: str
    started_at: str
    ended_at: str | None
    seconds: int


class StatsTotalsDTO(TypedDict):
    seconds: int
    sessions: int
    games: int


class LibraryTotalsDTO(TypedDict):
    systems: int
    games: int
    versions: int
    favorites: int
    played: int
    never_played: int


class LibrarySystemDTO(TypedDict):
    id: str
    name: str
    icon_url: str
    games: int
    versions: int
    played: int
    favorites: int


class LibraryDeviceDTO(TypedDict):
    name: str
    label: str
    games: int
    only_here: int
    last_good_sync_at: str | None


class LibraryCoversDTO(TypedDict):
    uploaded: int
    found: int
    generated: int
    not_looked_up: int


class LibraryDTO(TypedDict):
    totals: LibraryTotalsDTO
    systems: list[LibrarySystemDTO]
    devices: list[LibraryDeviceDTO]
    covers: LibraryCoversDTO


class RatingCountDTO(TypedDict):
    stars: float  # 0.5 to 5
    count: int  # tiles


class RatedGameDTO(TypedDict):
    game: str  # the tile's primary member, which opens its sheet
    title: str
    system_id: str
    system_name: str
    stars: float
    seconds: int  # time played over every version, all time
    last_played: str | None  # null when never played


class RatingSystemDTO(TypedDict):
    id: str
    name: str
    icon_url: str
    rated: int
    average: float


class RatingsDTO(TypedDict):
    rated: int  # tiles with a rating
    average: float | None  # null when nothing is rated
    counts: list[RatingCountDTO]  # always ten entries, 0.5 to 5 stars
    top: list[RatedGameDTO]
    systems: list[RatingSystemDTO]
    revisit: list[RatedGameDTO]  # four stars or more and not played in the last 90 days


class StatsDTO(TypedDict):
    period: str
    totals: StatsTotalsDTO
    most_time: list[PlayedDTO]
    most_sessions: list[PlayedDTO]
    systems: list[SystemTimeDTO]
    devices: list[DeviceTimeDTO]
    recent: list[SessionDTO]
    library: LibraryDTO
    ratings: RatingsDTO


class ConfigDTO(TypedDict):
    mode: Mode
    version: str
    devices_configured: int
    synced: bool
    ribbon_stored: bool  # a ribbon chosen in the browser is in effect (so "Reset to default" means something)


def sync_dto(s: SyncState) -> SyncDTO:
    return SyncDTO(
        running=s.running,
        status=s.status,
        finished_at=s.finished_at,
        last_good_at=s.last_good_at,
        error=s.error,
        seen=s.seen,
        added=s.added,
        missing=s.missing,
    )


def device_dto(core: Core, name: str) -> DeviceDTO:
    """KeyError for a name nobody configured."""
    info = core.registry.info(name)
    if info is None:
        raise KeyError(name)
    status = core.registry.status(name)
    playing = core.catalog.resolve_now_playing(name)
    last = core.catalog.last_launched(name)
    sync = core.catalog.sync_state(name)
    return DeviceDTO(
        name=info.name,
        label=info.label,
        model=info.model,
        platform=info.platform,
        state=status.state,
        message=info.problem if info.problem is not None else status.message,
        version=status.version,
        now_playing=None
        if playing is None
        else NowPlayingDTO(
            title=playing.title, system_id=playing.system_id, game=playing.game_id, started_at=playing.started_at
        ),
        last_launched=None if last is None else LastLaunchedDTO(game=last.game_id, title=last.title, at=last.at),
        sync=None if sync is None else sync_dto(sync),
    )


def devices_dto(core: Core) -> list[DeviceDTO]:
    return [device_dto(core, n) for n in core.registry.names()]


def system_dto(s: SystemItem, icons: IconStore) -> SystemDTO:
    return SystemDTO(
        id=s.id,
        name=s.name,
        manufacturer=s.manufacturer,
        game_count=s.game_count,
        pinned=s.pinned,
        icon_url=icons.url(s.id),
        icon_uploaded=icons.is_upload(s.id),
    )


def _devices(availability: dict[str, Availability]) -> dict[str, AvailabilityDTO]:
    return {d: AvailabilityDTO(available=a.available, reason=a.reason) for d, a in availability.items()}


def art_url(game_id: str, cover: str | None) -> str:
    """The art route for a game id; an uploaded cover's version makes it a new URL, so browsers fetch it at once."""
    return f"/art/{game_id}" if cover is None else f"/art/{game_id}?v={cover}"


def game_dto(item: GameItem) -> GameDTO:
    return GameDTO(
        id=item.id,
        title=item.title,
        system_id=item.system_id,
        system_name=item.system_name,
        favorite=item.favorite,
        devices=_devices(item.availability),
        variants=[
            VariantDTO(
                id=v.id,
                label=v.label,
                favorite=v.favorite,
                devices=_devices(v.availability),
                art_url=art_url(v.id, v.cover),
                uploaded_cover=v.own_cover,
            )
            for v in item.variants
        ],
        art_url=art_url(item.id, item.cover),
        rating=item.rating,
    )


def _play_device(d: PlayDevice) -> PlayDeviceDTO:
    return PlayDeviceDTO(name=d.name, label=d.label)


def play_dto(p: GamePlay) -> PlayDTO:
    return PlayDTO(
        last_played_at=p.last_played_at,
        last_device=None if p.last_device is None else _play_device(p.last_device),
        first_played_at=p.first_played_at,
        total_seconds=p.total_seconds,
        sessions=p.sessions,
        by_device=[
            PlayByDeviceDTO(name=d.name, label=d.label, seconds=d.seconds, last_played_at=d.last_played_at)
            for d in p.by_device
        ],
        by_version=[PlayByVersionDTO(label=v.label, seconds=v.seconds) for v in p.by_version],
        recent=[
            PlaySessionDTO(started_at=s.started_at, seconds=s.seconds, device=_play_device(s.device)) for s in p.recent
        ],
        playing_on=p.playing_on,
        as_of=p.as_of,
    )


def game_detail_dto(item: GameItem, play: GamePlay) -> GameDetailDTO:
    return GameDetailDTO(**game_dto(item), play=play_dto(play))


def _facet_values(values: list[FacetValue]) -> list[FacetValueDTO]:
    return [FacetValueDTO(value=v.value, label=v.label, count=v.count) for v in values]


def facets_dto(f: Facets) -> FacetsDTO:
    return FacetsDTO(
        genres=_facet_values(f.genres),
        players=_facet_values(f.players),
        decades=_facet_values(f.decades),
        boards=_facet_values(f.boards),
    )


def about_dto(a: GameAbout) -> AboutDTO:
    return AboutDTO(
        id=a.game_id,
        year=a.year,
        players=a.players,
        developer=a.developer,
        genres=list(a.genres),
        boards=list(a.boards),
        description=a.description,
        images=[ShotDTO(kind=k, url=f"/art/{a.game_id}/{k}") for k in a.images],
        online=a.online,
    )


def recent_dto(r: RecentItem) -> RecentDTO:
    return RecentDTO(
        device=r.device,
        game=r.game_id,
        title=r.title,
        system_id=r.system_id,
        started_at=r.started_at,
        play_time=r.play_time,
        as_of=r.as_of,
    )


def played_dto(p: PlayedItem) -> PlayedDTO:
    return PlayedDTO(
        game=p.game_id,
        last_game=p.last_game_id,
        title=p.title,
        system_id=p.system_id,
        system_name=p.system_name,
        seconds=p.seconds,
        sessions=p.sessions,
        last_played=p.last_played,
    )


def library_dto(lib: Library, icons: IconStore) -> LibraryDTO:
    t = lib.totals
    return LibraryDTO(
        totals=LibraryTotalsDTO(
            systems=t.systems,
            games=t.games,
            versions=t.versions,
            favorites=t.favorites,
            played=t.played,
            never_played=t.never_played,
        ),
        systems=[
            LibrarySystemDTO(
                id=x.id,
                name=x.name,
                icon_url=icons.url(x.id),
                games=x.games,
                versions=x.versions,
                played=x.played,
                favorites=x.favorites,
            )
            for x in lib.systems
        ],
        devices=[
            LibraryDeviceDTO(
                name=x.name, label=x.label, games=x.games, only_here=x.only_here, last_good_sync_at=x.last_good_sync_at
            )
            for x in lib.devices
        ],
        covers=LibraryCoversDTO(
            uploaded=lib.covers.uploaded,
            found=lib.covers.found,
            generated=lib.covers.generated,
            not_looked_up=lib.covers.not_looked_up,
        ),
    )


def _rated_game(x: RatedItem) -> RatedGameDTO:
    return RatedGameDTO(
        game=x.game_id,
        title=x.title,
        system_id=x.system_id,
        system_name=x.system_name,
        stars=x.stars,
        seconds=x.seconds,
        last_played=x.last_played,
    )


def ratings_dto(r: Ratings, icons: IconStore) -> RatingsDTO:
    return RatingsDTO(
        rated=r.rated,
        average=r.average,
        counts=[RatingCountDTO(stars=(i + 1) / 2, count=n) for i, n in enumerate(r.counts)],
        top=[_rated_game(x) for x in r.top],
        systems=[
            RatingSystemDTO(id=x.id, name=x.name, icon_url=icons.url(x.id), rated=x.rated, average=x.average)
            for x in r.systems
        ],
        revisit=[_rated_game(x) for x in r.revisit],
    )


def stats_dto(s: Stats, library: Library, ratings: Ratings, icons: IconStore) -> StatsDTO:
    return StatsDTO(
        period=s.period,
        totals=StatsTotalsDTO(seconds=s.seconds, sessions=s.sessions, games=s.games),
        most_time=[played_dto(p) for p in s.most_time],
        most_sessions=[played_dto(p) for p in s.most_sessions],
        systems=[SystemTimeDTO(id=x.id, name=x.name, seconds=x.seconds, sessions=x.sessions) for x in s.systems],
        devices=[DeviceTimeDTO(name=x.name, label=x.label, seconds=x.seconds, sessions=x.sessions) for x in s.devices],
        recent=[
            SessionDTO(
                device=r.device,
                game=r.game_id,
                title=r.title,
                system_id=r.system_id,
                started_at=r.started_at,
                ended_at=r.ended_at,
                seconds=r.seconds,
            )
            for r in s.recent
        ],
        library=library_dto(library, icons),
        ratings=ratings_dto(ratings, icons),
    )


def config_dto(core: Core, mode: Mode) -> ConfigDTO:
    names = core.registry.names()
    return ConfigDTO(
        mode=mode,
        version=__version__,
        devices_configured=sum(1 for n in names if core.registry.target(n) is not None),
        synced=any((s := core.catalog.sync_state(n)) is not None and s.last_good_at is not None for n in names),
        ribbon_stored=core.catalog.ribbon_stored,
    )


def sync_event_dto(event: dict[str, object]) -> SyncEventDTO:
    status = event.get("status")

    def count(key: str) -> int | None:
        value = event.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    return SyncEventDTO(
        device=str(event.get("device")),
        status=status if isinstance(status, str) else None,
        added=count("added"),
        missing=count("missing"),
    )
