"""
Apple Music catalog and library access for media browsing and searching.

Uses the web API of the Apple Music web player with two tokens:

- The developer token (JWT) gives access to the catalog. It's loaded automatically from the web player.
- The optional media user token gives access to the user's library. It has to be provided by the user.

:copyright: (c) 2026 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from http import HTTPStatus
import logging
import re
import time
from typing import Any

import aiohttp
from ucapi import BrowseMediaItem, BrowseOptions, BrowseResults, Pagination, SearchOptions, SearchResults, StatusCodes
from ucapi.api_definitions import Paging
from ucapi.media_player import MediaClass, MediaContentType

from apple_music_token import WEB_PLAYER_URL, AppleMusicError, WebPlayerToken, get_web_player_token

_LOG = logging.getLogger(__name__)

API_URL = "https://amp-api.music.apple.com"
DEFAULT_STOREFRONT = "us"
REQUEST_TIMEOUT = 10.0
ARTWORK_SIZE = 480
MAX_PLAY_TRACKS = 500
"""Maximum number of tracks to play. Every 100 tracks require a request before playback can be started."""
MAX_TITLE_LENGTH = 255
PAGE_SIZE = 100
SMALL_PAGE_SIZE = 25
"""Page size of the search, recently added and catalog artist endpoints."""
RECENTLY_PLAYED_PAGE_SIZE = 10
MIN_QUERY_LENGTH = 2
USER_TOKEN_CHECK_INTERVAL = 3600.0
"""Time in seconds before an accepted media user token is verified again when opening the media browser."""

SCHEME = "music://"
SEARCH_MEDIA_CLASSES = [MediaClass.ALBUM, MediaClass.PLAYLIST, MediaClass.ARTIST, MediaClass.TRACK]
SEARCH_LIBRARY_CLASS = MediaClass.DIRECTORY
"""Additional search filter to search the library of the user instead of the catalog."""

_MEDIA_ID_PATTERN = re.compile(
    r"music://(?:(?P<type>song|album|artist|playlist)/(?P<id>[A-Za-z0-9][A-Za-z0-9._-]*))(?:/(?P<track>[A-Za-z0-9][A-Za-z0-9._-]*))?"
)
_USER_PATH = "/v1/me/"
"""Path prefix of all requests which require a media user token."""
_LIBRARY_ID_PREFIXES = ("l.", "p.", "i.", "r.")


class UserTokenError(AppleMusicError):
    """The media user token has expired or has been revoked. Only the user can get a new one."""

    def __init__(self) -> None:
        """Create instance."""
        super().__init__("Media user token is not valid or has expired", StatusCodes.UNAUTHORIZED)


@dataclass(frozen=True)
class _Folder:
    """Predefined container in the browser hierarchy."""

    title: str
    media_class: MediaClass
    media_type: MediaContentType
    path: str
    """API path. ``{storefront}`` is replaced with the storefront of the user."""
    page_size: int = PAGE_SIZE
    chart: str | None = None
    """Result type if the path is the chart endpoint."""

    @property
    def library(self) -> bool:
        """Return True if the folder requires a media user token."""
        return self.path.startswith(_USER_PATH)


_CHARTS = "/v1/catalog/{storefront}/charts"
_FOLDERS: dict[str, _Folder] = {
    "library/playlists": _Folder(
        "Playlists", MediaClass.PLAYLIST, MediaContentType.PLAYLIST, "/v1/me/library/playlists"
    ),
    "library/albums": _Folder("Albums", MediaClass.ALBUM, MediaContentType.ALBUM, "/v1/me/library/albums"),
    "library/artists": _Folder("Artists", MediaClass.ARTIST, MediaContentType.ARTIST, "/v1/me/library/artists"),
    "library/songs": _Folder("Songs", MediaClass.TRACK, MediaContentType.TRACK, "/v1/me/library/songs"),
    "library/recently-added": _Folder(
        "Recently added",
        MediaClass.DIRECTORY,
        MediaContentType.MUSIC,
        "/v1/me/library/recently-added",
        SMALL_PAGE_SIZE,
    ),
    "library/recently-played": _Folder(
        "Recently played",
        MediaClass.DIRECTORY,
        MediaContentType.MUSIC,
        "/v1/me/recent/played",
        RECENTLY_PLAYED_PAGE_SIZE,
    ),
    "charts/playlists": _Folder(
        "Top playlists", MediaClass.PLAYLIST, MediaContentType.PLAYLIST, _CHARTS, SMALL_PAGE_SIZE, "playlists"
    ),
    "charts/albums": _Folder(
        "Top albums", MediaClass.ALBUM, MediaContentType.ALBUM, _CHARTS, SMALL_PAGE_SIZE, "albums"
    ),
    "charts/songs": _Folder("Top songs", MediaClass.TRACK, MediaContentType.TRACK, _CHARTS, SMALL_PAGE_SIZE, "songs"),
}

# API resource type without ``library-`` prefix: media class, media type
_RESOURCES: dict[str, tuple[MediaClass, MediaContentType]] = {
    "songs": (MediaClass.TRACK, MediaContentType.TRACK),
    "albums": (MediaClass.ALBUM, MediaContentType.ALBUM),
    "artists": (MediaClass.ARTIST, MediaContentType.ARTIST),
    "playlists": (MediaClass.PLAYLIST, MediaContentType.PLAYLIST),
}
_CLASS_TO_RESOURCE: dict[str, str] = {
    MediaClass.TRACK: "songs",
    MediaClass.ALBUM: "albums",
    MediaClass.ARTIST: "artists",
    MediaClass.PLAYLIST: "playlists",
}


@dataclass(frozen=True)
class PlayRequest:
    """Tracks to play on the Apple TV."""

    track_ids: list[int]
    album_id: int | None = None


@dataclass
class _Page:
    items: list[dict[str, Any]]
    total: int | None = None


def normalize_token(token: str) -> str:
    """Remove white space and the authorization scheme from a pasted token."""
    return "".join(token.strip().removeprefix("Bearer ").split())


def _is_library_id(item_id: str) -> bool:
    return item_id.startswith(_LIBRARY_ID_PREFIXES)


def _artwork_url(attributes: Mapping[str, Any]) -> str | None:
    url = (attributes.get("artwork") or {}).get("url")
    if not url:
        return None
    url = url.replace("{w}", str(ARTWORK_SIZE)).replace("{h}", str(ARTWORK_SIZE))
    return url.replace("{c}", "bb").replace("{f}", "jpg")


def _short(text: str | None) -> str | None:
    return text[:MAX_TITLE_LENGTH] if text else None


def _to_media_item(resource: Mapping[str, Any], parent_id: str | None = None) -> BrowseMediaItem | None:
    """
    Convert an API resource to a media item.

    :param resource: API resource
    :param parent_id: media identifier of the album or playlist if the resource is a track of it
    :return: media item, or None if the resource isn't supported.
    """
    kind = resource["type"].removeprefix("library-")
    attributes = resource.get("attributes")
    if kind not in _RESOURCES or not attributes:
        return None
    media_class, media_type = _RESOURCES[kind]
    is_track = kind == "songs"
    if is_track and _track_id(resource) is None:
        # neither playable nor a container
        return None

    media_id = f"{SCHEME}{kind.removesuffix('s')}/{resource['id']}"
    if is_track and parent_id:
        media_id = f"{parent_id}/{resource['id']}"
    artist = attributes.get("artistName")
    duration = attributes.get("durationInMillis")
    return BrowseMediaItem(
        media_id=media_id,
        title=_short(attributes.get("name")) or "---",
        subtitle=_short(artist or attributes.get("curatorName")),
        artist=_short(artist),
        album=_short(attributes.get("albumName")),
        media_class=media_class,
        media_type=media_type,
        can_browse=not is_track,
        can_play=kind != "artists",
        can_search=False,
        thumbnail=_artwork_url(attributes),
        duration=duration // 1000 if duration else None,
    )


def _token_expired_item() -> BrowseMediaItem:
    """Return an item without function to inform the user in the media browser."""
    return BrowseMediaItem(
        media_id=f"{SCHEME}token-expired",
        title="Library access has expired",
        subtitle="Enter a new media user token in the integration setup",
        media_class=MediaClass.DIRECTORY,
        media_type=MediaContentType.MUSIC,
        can_browse=False,
        can_play=False,
        can_search=False,
    )


def _track_id(resource: Mapping[str, Any]) -> int | None:
    """
    Return the catalog identifier of a song.

    Returns None for music videos and for songs uploaded by the user, which aren't available in the catalog.
    """
    if resource["type"].removeprefix("library-") != "songs":
        return None
    params = resource.get("attributes", {}).get("playParams") or {}
    track_id = str(params.get("catalogId") or resource["id"])
    return int(track_id) if params and track_id.isdecimal() else None


class AppleMusic:
    """Apple Music web API client."""

    def __init__(
        self,
        token: str | None = None,
        user_token: str | None = None,
        storefront: str | None = None,
        api_url: str = API_URL,
        web_player_token: WebPlayerToken | None = None,
    ) -> None:
        """
        Create instance.

        :param token: optional developer token (JWT). The web player token is used if not set or if it has expired.
        :param user_token: optional media user token for library access
        :param storefront: country code of the catalog. Determined from the user's account or from the
                           settings of the Remote if not set.
        :param api_url: API base url
        :param web_player_token: provider of the web player token, the shared instance is used by default.
        """
        self._token = token
        self._user_token = user_token
        self._storefront = storefront.lower() if storefront else None
        self._api_url = api_url
        self._web_player_token = web_player_token or get_web_player_token()
        self._session: aiohttp.ClientSession | None = None
        self._user_token_checked_at: float | None = None
        """Time of the last request accepted with the media user token."""

    async def close(self) -> None:
        """Close all connections."""
        if self._session:
            await self._session.close()
            self._session = None

    async def verify(self) -> None:
        """
        Verify the configured tokens.

        :raises AppleMusicError: if a token is not valid or the service is not available.
        """
        storefront = await self._get_storefront()
        await self._get(f"/v1/storefronts/{storefront}")
        if self._user_token:
            await self._get("/v1/me/library/playlists", {"limit": 1})

    # --- requests ---

    async def _get(self, path: str, params: Mapping[str, str | int] | None = None) -> dict[str, Any]:
        token = self._token or await self._web_player_token.get()
        status, data = await self._request(path, params, token)
        if status == HTTPStatus.UNAUTHORIZED:
            # The token has been replaced by Apple, or the token configured by the user has expired
            _LOG.info("Developer token is not accepted, trying a new one")
            token = await self._web_player_token.get(rejected=token)
            status, data = await self._request(path, params, token)
            if status != HTTPStatus.UNAUTHORIZED:
                self._token = None

        library = path.startswith(_USER_PATH)
        match status:
            case HTTPStatus.OK:
                if library:
                    self._user_token_checked_at = time.monotonic()
                return data
            case HTTPStatus.UNAUTHORIZED:
                msg = "Developer token is not valid or has expired"
                raise AppleMusicError(msg, StatusCodes.UNAUTHORIZED)
            case HTTPStatus.FORBIDDEN if library:
                self._user_token_checked_at = None
                raise UserTokenError
            case HTTPStatus.NOT_FOUND:
                msg = f"Not found: {path}"
                raise AppleMusicError(msg, StatusCodes.NOT_FOUND)
            case _:
                msg = f"Request {path} failed with status {status}"
                raise AppleMusicError(msg)

    async def _request(
        self, path: str, params: Mapping[str, str | int] | None, token: str
    ) -> tuple[int, dict[str, Any]]:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                headers={"Origin": WEB_PLAYER_URL}, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            )
        try:
            headers = {"Authorization": f"Bearer {token}"}
            if self._user_token and path.startswith(_USER_PATH):
                # An expired media user token must not have an influence on catalog requests
                headers["Media-User-Token"] = self._user_token
            async with self._session.get(self._api_url + path, params=params, headers=headers) as response:
                data = await response.json(content_type=None) if response.status == HTTPStatus.OK else {}
                return response.status, data
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            msg = f"Request {path} failed: {type(err).__name__}"
            raise AppleMusicError(msg) from err

    async def _get_storefront(self) -> str:
        if self._storefront:
            return self._storefront
        if self._user_token:
            try:
                data = await self._get("/v1/me/storefront")
            except UserTokenError as err:
                # The catalog must remain available if the media user token has expired
                _LOG.warning("Cannot get country of the account: %s", err)
            else:
                self._storefront = data["data"][0]["id"]
                return data["data"][0]["id"]
        # Not stored: the country of the Remote might not be known yet
        return self._web_player_token.storefront or DEFAULT_STOREFRONT

    async def _get_items(self, path: str, offset: int, limit: int, page_size: int = PAGE_SIZE) -> _Page:
        """Get a range of items of a collection."""
        items: list[dict[str, Any]] = []
        total: int | None = None
        while len(items) < limit:
            size = min(page_size, limit - len(items))
            try:
                data = await self._get(path, {"limit": size, "offset": offset + len(items)})
            except AppleMusicError as err:
                # an empty collection or an offset after the last item is reported as not found
                if err.status_code == StatusCodes.NOT_FOUND:
                    total = offset + len(items)
                    break
                raise
            page = data.get("data", [])
            items += page
            total = data.get("meta", {}).get("total")
            if not data.get("next") or not page:
                total = offset + len(items) if total is None else total
                break
        return _Page(items, total)

    async def _get_chart(self, path: str, chart: str, offset: int, limit: int, page_size: int) -> _Page:
        items: list[dict[str, Any]] = []
        while len(items) < limit:
            size = min(page_size, limit - len(items))
            data = await self._get(path, {"types": chart, "limit": size, "offset": offset + len(items)})
            charts = data.get("results", {}).get(chart, [])
            page = charts[0].get("data", []) if charts else []
            items += page
            if not page or not charts[0].get("next"):
                return _Page(items, offset + len(items))
        return _Page(items)

    async def _resource_path(self, item_type: str, item_id: str) -> str:
        if _is_library_id(item_id):
            if not self._user_token:
                msg = "A media user token is required to access the library"
                raise AppleMusicError(msg, StatusCodes.UNAUTHORIZED)
            return f"/v1/me/library/{item_type}s/{item_id}"
        return f"/v1/catalog/{await self._get_storefront()}/{item_type}s/{item_id}"

    @staticmethod
    def _parse_item_id(media_id: str) -> tuple[str, str, str | None]:
        """
        Split a media identifier.

        :return: item type, Apple Music identifier, identifier of the track in an album or playlist
        """
        match = _MEDIA_ID_PATTERN.fullmatch(media_id)
        if match is None:
            msg = f"Invalid media identifier: {media_id}"
            raise AppleMusicError(msg, StatusCodes.BAD_REQUEST)
        return match["type"], match["id"], match["track"] or None

    # --- browse ---

    def _folder_item(self, folder_id: str) -> BrowseMediaItem:
        folder = _FOLDERS[folder_id]
        return BrowseMediaItem(
            media_id=SCHEME + folder_id,
            title=folder.title,
            media_class=folder.media_class,
            media_type=folder.media_type,
            can_browse=True,
            can_play=False,
            can_search=True,
        )

    async def browse(self, options: BrowseOptions) -> BrowseResults:
        """
        Browse the library and the catalog.

        If the media user token has expired, an item with an explanation is returned instead of the library.

        :raises AppleMusicError: if the request failed.
        """
        paging = options.paging or Paging()
        media_id = options.media_id or SCHEME

        if media_id == SCHEME:
            return await self._browse_root(paging)
        try:
            return await self._browse_container(media_id, paging)
        except UserTokenError as err:
            _LOG.warning("Cannot browse %s: %s", media_id, err)
            folder_id = media_id.removeprefix(SCHEME)
            media = self._folder_item(folder_id) if folder_id in _FOLDERS else self._root_item()
            media.media_id = media_id
            media.items = [_token_expired_item()]
            return BrowseResults(media=media, pagination=Pagination(paging.page, 1, 1))

    @staticmethod
    def _root_item() -> BrowseMediaItem:
        return BrowseMediaItem(
            media_id=SCHEME,
            title="Apple Music",
            media_class=MediaClass.DIRECTORY,
            media_type=MediaContentType.MUSIC,
            can_browse=True,
            can_play=False,
            can_search=True,
        )

    async def _browse_root(self, paging: Paging) -> BrowseResults:
        library = await self._is_library_available()
        items = [self._folder_item(key) for key, folder in _FOLDERS.items() if library or not folder.library]
        if self._user_token and not library:
            items.insert(0, _token_expired_item())
        root = self._root_item()
        root.items = items[paging.offset : paging.offset + paging.limit]
        return BrowseResults(media=root, pagination=Pagination(paging.page, len(root.items), len(items)))

    async def _is_library_available(self) -> bool:
        """Return False if there's no media user token or if it isn't accepted anymore."""
        if not self._user_token:
            return False
        checked_at = self._user_token_checked_at
        if checked_at is not None and time.monotonic() - checked_at < USER_TOKEN_CHECK_INTERVAL:
            return True
        try:
            await self._get("/v1/me/storefront")
        except UserTokenError as err:
            _LOG.warning("Library is not available: %s", err)
            return False
        except AppleMusicError as err:
            # Not related to the token, e.g. a network error
            _LOG.warning("Cannot verify media user token: %s", err)
        return True

    async def _browse_container(self, media_id: str, paging: Paging) -> BrowseResults:

        folder_id = media_id.removeprefix(SCHEME)
        if folder_id in _FOLDERS:
            folder = _FOLDERS[folder_id]
            path = folder.path
            if not folder.library:
                path = path.format(storefront=await self._get_storefront())
            if folder.chart:
                result = await self._get_chart(path, folder.chart, paging.offset, paging.limit, folder.page_size)
            else:
                result = await self._get_items(path, paging.offset, paging.limit, folder.page_size)
            media = self._folder_item(folder_id)
            parent_id = None
        else:
            media, result = await self._browse_item(media_id, paging)
            parent_id = media.media_id

        media.items = [item for resource in result.items if (item := _to_media_item(resource, parent_id))]
        return BrowseResults(media=media, pagination=Pagination(paging.page, len(media.items), result.total))

    async def _browse_item(self, media_id: str, paging: Paging) -> tuple[BrowseMediaItem, _Page]:
        item_type, item_id, track = self._parse_item_id(media_id)
        if item_type == "song" or track:
            msg = "A song can't be browsed"
            raise AppleMusicError(msg, StatusCodes.BAD_REQUEST)
        path = await self._resource_path(item_type, item_id)
        children = "albums" if item_type == "artist" else "tracks"
        page_size = SMALL_PAGE_SIZE if item_type == "artist" else PAGE_SIZE
        resource, result = await asyncio.gather(
            self._get(path),
            self._get_items(f"{path}/{children}", paging.offset, paging.limit, page_size),
        )
        media = _to_media_item(resource["data"][0])
        if media is None:
            msg = f"Item not supported: {media_id}"
            raise AppleMusicError(msg, StatusCodes.NOT_FOUND)
        return media, result

    # --- search ---

    async def search(self, options: SearchOptions) -> SearchResults:
        """
        Search the catalog or the library.

        The library is searched if the search is started from a library folder, or if the filter contains the media
        class ``directory``.

        :raises AppleMusicError: if the request failed.
        """
        paging = options.paging or Paging()
        search_filter = options.filter
        terms = [options.query]
        if search_filter:
            terms += [search_filter.artist or "", search_filter.album or ""]
        query = " ".join(term.strip() for term in terms if term.strip())
        kinds = self._search_kinds(options)
        if len(query) < MIN_QUERY_LENGTH:
            return SearchResults(media=[], pagination=Pagination(paging.page, 0, 0))

        library = bool(self._user_token) and (
            (options.media_id or "").startswith(f"{SCHEME}library/")
            or bool(search_filter and SEARCH_LIBRARY_CLASS in (search_filter.media_classes or []))
        )
        path = "/v1/me/library/search" if library else f"/v1/catalog/{await self._get_storefront()}/search"
        prefix = "library-" if library else ""

        # The limit applies to every requested type: split the page between the types.
        limit = max(1, min(SMALL_PAGE_SIZE, paging.limit // len(kinds)))
        params = {
            "term": query,
            "types": ",".join(prefix + kind for kind in kinds),
            "limit": limit,
            "offset": limit * (paging.page - 1),
        }
        try:
            results = (await self._get(path, params)).get("results", {})
        except UserTokenError as err:
            _LOG.warning("Cannot search the library: %s", err)
            return SearchResults(media=[_token_expired_item()], pagination=Pagination(paging.page, 1, 1))
        except AppleMusicError as err:
            if err.status_code != StatusCodes.NOT_FOUND:
                raise
            results = {}

        media: list[BrowseMediaItem] = []
        has_more = False
        for kind in kinds:
            group = results.get(prefix + kind, {})
            has_more = has_more or bool(group.get("next"))
            media += [item for resource in group.get("data", []) if (item := _to_media_item(resource))]
        media = media[: paging.limit]
        count = None if has_more else paging.offset + len(media)
        return SearchResults(media=media, pagination=Pagination(paging.page, len(media), count))

    @staticmethod
    def _search_kinds(options: SearchOptions) -> list[str]:
        """Return the resource types to search for. Everything is searched if there's no restriction."""
        media_classes = (options.filter.media_classes if options.filter else None) or []
        kinds = [_CLASS_TO_RESOURCE[item] for item in media_classes if item in _CLASS_TO_RESOURCE]
        if not kinds:
            folder = _FOLDERS.get((options.media_id or "").removeprefix(SCHEME))
            media_type = folder.media_type if folder else options.media_type
            if media_type in _CLASS_TO_RESOURCE:
                kinds = [_CLASS_TO_RESOURCE[media_type]]
        return list(dict.fromkeys(kinds)) or [_CLASS_TO_RESOURCE[item] for item in SEARCH_MEDIA_CLASSES]

    # --- play ---

    async def get_play_request(self, media_id: str) -> PlayRequest:
        """
        Get the tracks of a song, album or playlist.

        If a track of an album or playlist is requested, the queue starts with this track and continues with the
        following ones.

        :raises AppleMusicError: if the request failed or if there's nothing to play.
        """
        item_type, item_id, track = self._parse_item_id(media_id)
        if item_type == "artist":
            msg = "Playing an artist is not supported"
            raise AppleMusicError(msg, StatusCodes.BAD_REQUEST)
        if item_type == "song":
            return PlayRequest([await self._get_song(item_id)])

        path = await self._resource_path(item_type, item_id)
        result = await self._get_items(f"{path}/tracks", 0, MAX_PLAY_TRACKS)
        resources = result.items
        if result.total and result.total > len(resources):
            _LOG.info("Only the first %d of %d tracks are available for playback", len(resources), result.total)
        if track:
            index = next((i for i, resource in enumerate(resources) if resource["id"] == track), None)
            if index is None:
                return PlayRequest([await self._get_song(track)])
            resources = resources[index:]

        track_ids = [track_id for resource in resources if (track_id := _track_id(resource)) is not None]
        if skipped := len(resources) - len(track_ids):
            _LOG.info("Skipping %d tracks which are not available in the catalog", skipped)
        if not track_ids:
            msg = f"No playable tracks: {media_id}"
            raise AppleMusicError(msg, StatusCodes.NOT_FOUND)
        album_id = int(item_id) if item_type == "album" and item_id.isdecimal() else None
        return PlayRequest(track_ids, album_id)

    async def _get_song(self, song_id: str) -> int:
        """Get the catalog identifier of a song."""
        if song_id.isdecimal():
            return int(song_id)
        resource = (await self._get(await self._resource_path("song", song_id)))["data"][0]
        track_id = _track_id(resource)
        if track_id is None:
            msg = f"Song is not available in the catalog: {song_id}"
            raise AppleMusicError(msg, StatusCodes.NOT_FOUND)
        return track_id
