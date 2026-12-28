"""Tests for browsing, searching and playing Apple Music.

:copyright: (c) 2026 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import base64
from collections.abc import AsyncIterator
import datetime
import json
import plistlib
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from pyatv import exceptions
from pyatv.const import Protocol
from pyatv.protocols.mrp import messages, protobuf
import pytest
import pytest_asyncio
from ucapi import BrowseOptions, SearchOptions, StatusCodes, UserDataResponse
from ucapi.api_definitions import Paging, RequestUserInput, SetupComplete
from ucapi.media_player import Commands, Features, MediaClass, SearchMediaFilter

from apple_music import AppleMusic, PlayRequest, normalize_token
import apple_music_queue
from apple_music_token import AppleMusicError, WebPlayerToken, token_expiration
from config import AtvDevice, Devices
from media_player import AppleTVMediaPlayer
import setup_flow
from tv import AppleTv

pytestmark = pytest.mark.asyncio

TOKEN = "jwt"  # noqa: S105
USER_TOKEN = "user"  # noqa: S105

# Track list of an album with two songs, verified with a captured message from iOS 27
CAPTURED_TRACKLIST = (
    "126008011208080110bbb4bea5061a1808011212080118cbb4bea50620cbb4bea5062800300018001a1808011212080118d1"
    "b4bea50620d1b4bea506280030001800221e686f6d65202f2067726f7570696e67202f20616c62756d5f64657461696c2000"
    "28013001390000000000001040"
)


def _song(song_id: str, catalog_id: str | None = None, name: str = "Song", **attributes: Any) -> dict[str, Any]:
    library = song_id.startswith("i.")
    params = {"id": song_id, "kind": "song"}
    if catalog_id:
        params["catalogId"] = catalog_id
    return {
        "id": song_id,
        "type": "library-songs" if library else "songs",
        "attributes": {"name": name, "artistName": "Artist", "playParams": params, **attributes},
    }


def _container(kind: str, item_id: str, name: str) -> dict[str, Any]:
    prefix = "library-" if item_id[1] == "." else ""
    return {
        "id": item_id,
        "type": prefix + kind,
        "attributes": {"name": name, "artwork": {"url": "https://example.com/{w}x{h}{c}.{f}"}},
    }


class FakeApi:
    """Minimal Apple Music API."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.albums = [_container("albums", f"l.{i}", f"Album {i}") for i in range(130)]
        self.tracks = {
            "/v1/me/library/playlists/p.1/tracks": [
                _song("i.1", "101"),
                _song("i.2"),  # uploaded by the user
                {"id": "i.9", "type": "library-music-videos", "attributes": {"name": "Video", "playParams": {}}},
                _song("i.3", "103"),
            ],
            "/v1/catalog/fr/albums/500/tracks": [_song("501", durationInMillis=61999), _song("502"), _song("503")],
        }

    async def handle(self, request: web.Request) -> web.Response:
        """Handle all requests."""
        self.requests.append((request.path, dict(request.query)))
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return web.Response(status=401)
        if request.path.startswith("/v1/me/") and request.headers.get("Media-User-Token") != USER_TOKEN:
            return web.Response(status=403)
        assert request.path.startswith("/v1/me/") or "Media-User-Token" not in request.headers
        offset = int(request.query.get("offset", "0"))
        limit = int(request.query.get("limit", "25"))

        if request.path == "/v1/me/library/albums":
            return self._page(self.albums, offset, limit)
        if request.path in self.tracks:
            return self._page(self.tracks[request.path], offset, limit)
        if request.path.endswith("/search"):
            library = "library" in request.path
            kinds = request.query["types"].split(",")
            data: dict[str, list[dict[str, Any]]] = {
                "songs": [_song("501")],
                "albums": [_container("albums", "500", "Catalog album")],
                "library-albums": [_container("albums", "l.1", "Library album")],
            }
            assert all(kind.startswith("library-") == library for kind in kinds)
            return web.json_response({"results": {kind: {"data": data[kind]} for kind in kinds if kind in data}})
        single: dict[str, Any] = {
            "/v1/me/storefront": {"id": "fr"},
            "/v1/storefronts/fr": {"id": "fr"},
            "/v1/storefronts/us": {"id": "us"},
            "/v1/me/library/playlists": _container("playlists", "p.1", "Playlist"),
            "/v1/me/library/playlists/p.1": _container("playlists", "p.1", "Playlist"),
            "/v1/me/library/playlists/p.empty": _container("playlists", "p.empty", "Empty"),
            "/v1/me/library/songs/i.1": _song("i.1", "101"),
            "/v1/catalog/fr/albums/500": _container("albums", "500", "Catalog album"),
        }
        if request.path in single:
            return web.json_response({"data": [single[request.path]]})
        if request.path == "/v1/catalog/fr/charts":
            kind = request.query["types"]
            return web.json_response({"results": {kind: [{"data": [_container(kind, "500", "Top")]}]}})
        return web.Response(status=404)

    @staticmethod
    def _page(items: list[dict[str, Any]], offset: int, limit: int) -> web.Response:
        assert limit <= 100
        body: dict[str, Any] = {"data": items[offset : offset + limit], "meta": {"total": len(items)}}
        if offset + limit < len(items):
            body["next"] = "next"
        return web.json_response(body)


@pytest_asyncio.fixture(name="server")
async def fixture_server() -> AsyncIterator[tuple[FakeApi, str]]:
    """Start the fake API."""
    api = FakeApi()
    app = web.Application()
    app.router.add_get("/{path:.*}", api.handle)
    server = TestServer(app)
    await server.start_server()
    yield api, str(server.make_url("")).rstrip("/")
    await server.close()


@pytest_asyncio.fixture(name="music")
async def fixture_music(server: tuple[FakeApi, str]) -> AsyncIterator[AppleMusic]:
    """Create a client with library access."""
    client = AppleMusic(TOKEN, USER_TOKEN, api_url=server[1])
    yield client
    await client.close()


async def test_root_contains_library_and_catalog(music: AppleMusic) -> None:
    """The root lists all folders if there's a valid media user token."""
    result = await music.browse(BrowseOptions(paging=Paging(1, 50)))
    assert result.media is not None and result.media.items is not None
    titles = [item.title for item in result.media.items]
    assert titles[:4] == ["Playlists", "Albums", "Artists", "Songs"]
    assert result.pagination.count == len(titles)


async def test_root_without_user_token_hides_library() -> None:
    """The library requires a media user token."""
    result = await AppleMusic(TOKEN).browse(BrowseOptions(paging=Paging(1, 50)))
    assert result.media is not None and result.media.items is not None
    assert all(item.media_id.startswith("music://charts/") for item in result.media.items)


async def test_browse_folder_paging_exceeds_api_limit(music: AppleMusic) -> None:
    """Pages larger than the API limit are loaded with multiple requests."""
    result = await music.browse(BrowseOptions(media_id="music://library/albums", paging=Paging(1, 120)))
    assert result.media is not None and result.media.items is not None
    assert [item.media_id for item in result.media.items] == [f"music://album/l.{i}" for i in range(120)]
    assert result.pagination.count == 130
    item = result.media.items[0]
    assert item.can_browse and item.can_play
    assert item.thumbnail == "https://example.com/480x480bb.jpg"

    result = await music.browse(BrowseOptions(media_id="music://library/albums", paging=Paging(2, 120)))
    assert result.media is not None and result.media.items is not None
    assert len(result.media.items) == 10


async def test_browse_album_uses_storefront_of_account(music: AppleMusic) -> None:
    """Tracks keep the reference to the album."""
    result = await music.browse(BrowseOptions(media_id="music://album/500"))
    assert result.media is not None and result.media.items is not None
    assert result.media.title == "Catalog album"
    assert [item.media_id for item in result.media.items] == [f"music://album/500/{i}" for i in (501, 502, 503)]
    assert result.media.items[0].duration == 61
    assert not result.media.items[0].can_browse


async def test_browse_charts_and_empty_playlist(music: AppleMusic) -> None:
    """Charts have a different response format, empty playlists are reported as not found."""
    result = await music.browse(BrowseOptions(media_id="music://charts/albums"))
    assert result.media is not None and result.media.items is not None
    assert [item.title for item in result.media.items] == ["Top"]

    result = await music.browse(BrowseOptions(media_id="music://playlist/p.empty"))
    assert result.media is not None and result.media.items == []


@pytest.mark.parametrize(
    ("media_id", "expected"),
    [
        ("music://song/501", PlayRequest([501])),
        ("music://song/i.1", PlayRequest([101])),
        ("music://album/500", PlayRequest([501, 502, 503], 500)),
        ("music://album/500/502", PlayRequest([502, 503], 500)),
        ("music://playlist/p.1", PlayRequest([101, 103])),
        ("music://playlist/p.1/i.3", PlayRequest([103])),
    ],
)
async def test_play_request(music: AppleMusic, media_id: str, expected: PlayRequest) -> None:
    """Library items are resolved to catalog songs, playback continues after the selected track."""
    assert await music.get_play_request(media_id) == expected


@pytest.mark.parametrize(
    "media_id",
    [
        "",
        "music://",
        "music://artist/1",
        "music://album/../../me",
        "music://album/1?x=1",
        "music://song/",
        "http://a/b",
    ],
)
async def test_play_request_rejects_invalid_ids(music: AppleMusic, media_id: str) -> None:
    """Identifiers must not be able to change the request path."""
    with pytest.raises(AppleMusicError) as err:
        await music.get_play_request(media_id)
    assert err.value.status_code == StatusCodes.BAD_REQUEST


async def test_search_catalog_and_library(server: tuple[FakeApi, str], music: AppleMusic) -> None:
    """The catalog is searched by default, the library with the directory class or from a library folder."""
    result = await music.search(SearchOptions(query="abc"))
    assert [item.title for item in result.media] == ["Catalog album", "Song"]

    search_filter = SearchMediaFilter(media_classes=[MediaClass.DIRECTORY, MediaClass.ALBUM])
    result = await music.search(SearchOptions(query="abc", filter=search_filter))
    assert [item.title for item in result.media] == ["Library album"]
    assert server[0].requests[-1][1]["types"] == "library-albums"

    result = await music.search(SearchOptions(query="abc", media_id="music://library/albums"))
    assert [item.title for item in result.media] == ["Library album"]

    count = len(server[0].requests)
    assert (await music.search(SearchOptions(query=" a "))).media == []
    assert len(server[0].requests) == count


async def test_expired_tokens(server: tuple[FakeApi, str]) -> None:
    """Expired tokens are reported as unauthorized."""
    provider = MagicMock()
    provider.get = AsyncMock(return_value="also old")
    provider.storefront = "fr"
    for client in (
        AppleMusic("old", api_url=server[1], web_player_token=provider),
        AppleMusic(TOKEN, "old", "fr", api_url=server[1], web_player_token=provider),
    ):
        with pytest.raises(AppleMusicError) as err:
            await client.verify()
        assert err.value.status_code == StatusCodes.UNAUTHORIZED
        await client.close()


async def test_catalog_is_available_with_expired_user_token(server: tuple[FakeApi, str]) -> None:
    """Only the library must fail if the media user token has expired."""
    provider = MagicMock()
    provider.storefront = "fr"
    client = AppleMusic(TOKEN, "old", api_url=server[1], web_player_token=provider)
    result = await client.browse(BrowseOptions(media_id="music://album/500"))
    assert result.media is not None and result.media.title == "Catalog album"
    await client.close()


async def test_expired_user_token_is_shown_in_browser(server: tuple[FakeApi, str]) -> None:
    """The user must be informed in the media browser if the media user token has expired."""
    api, url = server
    provider = MagicMock()
    provider.storefront = "fr"
    client = AppleMusic(TOKEN, USER_TOKEN, api_url=url, web_player_token=provider)
    notice = "Library access has expired"

    async def titles(media_id: str | None = None) -> list[str]:
        result = await client.browse(BrowseOptions(media_id=media_id, paging=Paging(1, 50)))
        assert result.media is not None and result.media.items is not None
        assert result.pagination.count == len(result.media.items)
        return [item.title for item in result.media.items]

    # An accepted token is not verified every time
    assert notice not in await titles()
    count = len(api.requests)
    assert notice not in await titles()
    assert len(api.requests) == count

    client._user_token = "old"  # noqa: S105, SLF001
    assert await titles("music://library/albums") == [notice]
    assert await titles("music://playlist/p.1") == [notice]
    root = await titles()
    assert root[0] == notice
    assert len(root) == 4  # charts are still available
    assert "Top songs" in root
    assert await titles("music://charts/albums") == ["Top"]

    result = await client.search(SearchOptions(query="abc", media_id="music://library/albums"))
    assert [item.title for item in result.media] == [notice]
    assert not result.media[0].can_play
    assert not result.media[0].can_browse
    result = await client.search(SearchOptions(query="abc"))
    assert [item.title for item in result.media] == ["Catalog album", "Song"]
    await client.close()


async def test_library_folders_remain_if_token_cannot_be_verified() -> None:
    """A network error doesn't mean that the token has expired."""
    client = AppleMusic(TOKEN, USER_TOKEN, api_url="http://127.0.0.1:1")
    result = await client.browse(BrowseOptions(paging=Paging(1, 50)))
    assert result.media is not None and result.media.items is not None
    assert result.media.items[0].title == "Playlists"
    await client.close()


async def test_token_helpers() -> None:
    """Tokens can be pasted with the authorization scheme and line breaks."""
    assert normalize_token(" Bearer abc\n.def ") == "abc.def"
    payload = base64.urlsafe_b64encode(json.dumps({"exp": 1800000000}).encode()).decode().rstrip("=")
    assert token_expiration(f"a.{payload}.b") == datetime.datetime.fromtimestamp(1800000000, tz=datetime.UTC)
    assert token_expiration("invalid") is None


async def test_tracklist_matches_captured_message() -> None:
    """The track list must be identical to the one sent by the iOS Music app."""
    tracklist = apple_music_queue.build_tracklist(
        [1689229899, 1689229905], 1689229883, "home / grouping / album_detail"
    )
    assert tracklist.hex() == CAPTURED_TRACKLIST


def _result(status: int) -> Any:
    result = messages.command_result("id")
    protobuf.extract_inner(result).handlerReturnStatus = status  # pyright: ignore
    return result


async def test_play_tracks_sends_both_commands() -> None:
    """The Music app is prepared before the queue is set."""
    protocol = MagicMock()
    protocol.send_and_receive = AsyncMock(return_value=_result(protobuf.HandlerReturnStatus.Success))
    await apple_music_queue.play_tracks(protocol, [1, 2])

    commands = [protobuf.extract_inner(call.args[0]) for call in protocol.send_and_receive.await_args_list]
    assert [item.command for item in commands] == [58, 48]
    assert all(item.playerPath.client.bundleIdentifier == "com.apple.TVMusic" for item in commands)
    assert plistlib.loads(commands[1].options.systemAppPlaybackQueueData)["PQty"] == 7


async def test_play_tracks_reports_handler_error() -> None:
    """An error of the Music app must not be ignored."""
    protocol = MagicMock()
    protocol.send_and_receive = AsyncMock(return_value=_result(protobuf.HandlerReturnStatus.NoSuchContent))
    with pytest.raises(exceptions.CommandError, match="NoSuchContent"):
        await apple_music_queue.play_tracks(protocol, [1])


def _device(token: str | None = None, user_token: str | None = None) -> AtvDevice:
    return AtvDevice(
        "test", "Test", [], apple_music=token is not None, apple_music_token=token, apple_music_user_token=user_token
    )


async def test_features_depend_on_configuration() -> None:
    """Media browsing is only announced if Apple Music is configured."""
    loop = asyncio.get_running_loop()
    device = _device()
    assert Features.BROWSE_MEDIA not in AppleTVMediaPlayer(device, AppleTv(device, loop), MagicMock()).features
    device = _device(TOKEN)
    entity = AppleTVMediaPlayer(device, AppleTv(device, loop), MagicMock())
    assert {Features.BROWSE_MEDIA, Features.SEARCH_MEDIA, Features.PLAY_MEDIA} <= set(entity.features)
    assert MediaClass.DIRECTORY not in entity.attributes["search_media_classes"]


async def test_play_media_command() -> None:
    """The play command is sent with the MRP protocol of the connected device."""
    device = _device(TOKEN)
    apple_tv = AppleTv(device, asyncio.get_running_loop())
    mrp = SimpleNamespace(protocol=object())
    apple_tv._atv = MagicMock()  # noqa: SLF001
    apple_tv._atv.remote_control.get.side_effect = {Protocol.MRP: mrp}.get  # noqa: SLF001
    apple_tv._is_enabled = True  # noqa: SLF001
    entity = AppleTVMediaPlayer(device, apple_tv, MagicMock())
    with patch("tv.apple_music_queue.play_tracks", new_callable=AsyncMock) as play:
        result = await entity.command(Commands.PLAY_MEDIA, {"media_id": "music://song/42", "media_type": "track"})
    assert result == StatusCodes.OK
    play.assert_awaited_once_with(mrp.protocol, [42], None)


async def test_config_tokens_are_stored_but_not_logged(tmp_path: Any) -> None:
    """Tokens are persisted, but not part of the string representation used in log messages."""
    devices = Devices(str(tmp_path), None, None)
    device = _device("secret-jwt", "secret-user")
    devices.add_or_update(device)
    assert "secret" not in repr(device)
    stored = Devices(str(tmp_path), None, None).get("test")
    assert stored is not None
    assert (stored.apple_music_token, stored.apple_music_user_token) == ("secret-jwt", "secret-user")


def _jwt(expires_in: float = 70 * 86400, issuer: str = "AMPWebPlay") -> str:
    """Create a token with the header order of the current web player."""

    def encode(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    header = encode({"typ": "JWT", "alg": "ES256", "kid": "WebPlayKid"})
    return f"{header}.{encode({'iss': issuer, 'exp': int(time.time() + expires_in)})}.c2ln"


class FakeWebPlayer:
    """Web player with a redirect to a country page and a script with the token."""

    def __init__(self) -> None:
        self.token = _jwt()
        self.downloads = 0

    def create_app(self) -> web.Application:
        """Create the application."""
        app = web.Application()
        app.router.add_get("/", self._start)
        app.router.add_get("/us/new", self._page)
        app.router.add_get("/assets/{name}", self._script)
        return app

    async def _start(self, _: web.Request) -> web.Response:
        raise web.HTTPFound("/us/new")  # noqa: EM101

    async def _page(self, request: web.Request) -> web.Response:
        assert "Media-User-Token" not in request.headers
        self.downloads += 1
        html = '<script src="/assets/vendor~1.js"></script><script type="module" src="/assets/index~2.js"></script>'
        # force response headers which exceed the default limit of aiohttp
        return web.Response(text=html, content_type="text/html", headers={"X-Policy": "x" * 10000})

    async def _script(self, request: web.Request) -> web.Response:
        tokens = [_jwt(issuer="other"), _jwt(-10), self.token]
        script = "".join(f'const a="{token}";' for token in tokens) if "index" in request.path else "const b=1"
        return web.Response(text=script)


@pytest_asyncio.fixture(name="player")
async def fixture_player() -> AsyncIterator[tuple[FakeWebPlayer, str]]:
    """Start the fake web player."""
    player = FakeWebPlayer()
    server = TestServer(player.create_app())
    await server.start_server()
    yield player, str(server.make_url("")).rstrip("/")
    await server.close()


async def test_web_player_token_is_loaded_once(player: tuple[FakeWebPlayer, str], tmp_path: Any) -> None:
    """The token and the country are cached, also for the next start."""
    provider = WebPlayerToken(tmp_path, player[1])
    tokens = await asyncio.gather(provider.get(), provider.get())
    assert tokens == [player[0].token] * 2
    provider.set_storefront("FR")

    provider = WebPlayerToken(tmp_path, player[1])
    assert await provider.get() == player[0].token
    assert provider.storefront == "fr"
    provider.set_storefront(None)
    provider.set_storefront("../me")
    assert provider.storefront == "fr"
    assert player[0].downloads == 1


async def test_web_player_token_is_renewed(player: tuple[FakeWebPlayer, str], tmp_path: Any) -> None:
    """An expiring token is replaced. An unchanged token isn't loaded again and again if it's rejected."""
    cache = {"token": _jwt(3600), "storefront": "de"}
    (tmp_path / "apple_music.json").write_text(json.dumps(cache), encoding="utf-8")
    provider = WebPlayerToken(tmp_path, player[1])
    assert await provider.get() == player[0].token

    provider = WebPlayerToken(tmp_path, player[1])
    for _ in range(3):
        with pytest.raises(AppleMusicError):
            await provider.get(rejected=player[0].token)
    assert player[0].downloads == 2


async def test_web_player_not_reachable() -> None:
    """Network errors are reported and don't block the next attempt."""
    provider = WebPlayerToken(url="http://127.0.0.1:1")
    for _ in range(2):
        with pytest.raises(AppleMusicError, match="Cannot load the web player"):
            await provider.get()


async def test_catalog_without_any_token(
    server: tuple[FakeApi, str], player: tuple[FakeWebPlayer, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The catalog of the user's country is available without any configuration."""
    monkeypatch.setattr(f"{__name__}.TOKEN", player[0].token)
    provider = WebPlayerToken(url=player[1])
    client = AppleMusic(api_url=server[1], web_player_token=provider)
    await client.verify()
    assert server[0].requests[-1][0] == "/v1/storefronts/us"
    provider.set_storefront("FR")  # the Remote has connected in the meantime
    await client.verify()
    assert server[0].requests[-1][0] == "/v1/storefronts/fr"
    result = await client.browse(BrowseOptions(media_id="music://album/500"))
    assert result.media is not None and result.media.title == "Catalog album"
    await client.close()


async def test_expired_manual_token_is_replaced(
    server: tuple[FakeApi, str], player: tuple[FakeWebPlayer, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The web player token is used if the token of the user is no longer accepted."""
    monkeypatch.setattr(f"{__name__}.TOKEN", player[0].token)
    client = AppleMusic("old", api_url=server[1], web_player_token=WebPlayerToken(url=player[1]))
    await client.verify()
    await client.verify()
    assert player[0].downloads == 1
    await client.close()


async def test_config_of_first_version_is_enabled(tmp_path: Any) -> None:
    """Apple Music was enabled by the developer token in the first version."""
    item = {"identifier": "test", "name": "Test", "credentials": [], "apple_music_token": "jwt"}
    (tmp_path / "config.json").write_text(json.dumps([item]), encoding="utf-8")
    device = Devices(str(tmp_path), None, None).get("test")
    assert device is not None and device.apple_music


async def test_setup(
    server: tuple[FakeApi, str],
    player: tuple[FakeWebPlayer, str],
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apple Music can be enabled without a token. A rejected user token shows the form again."""
    monkeypatch.setattr(f"{__name__}.TOKEN", player[0].token)
    provider = WebPlayerToken(url=player[1])
    devices = Devices(str(tmp_path), None, None)
    devices.add_or_update(_device())
    monkeypatch.setattr("config.devices", devices)
    monkeypatch.setattr("setup_flow.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(
        "setup_flow.AppleMusic", lambda *args: AppleMusic(*args, api_url=server[1], web_player_token=provider)
    )

    async def submit(**values: str) -> Any:
        monkeypatch.setattr(setup_flow, "_setup_step", setup_flow.SetupSteps.CONFIGURATION_MODE)
        form = await setup_flow.driver_setup_handler(UserDataResponse({"choice": "test", "action": "apple_music"}))
        assert isinstance(form, RequestUserInput)
        return await setup_flow.driver_setup_handler(UserDataResponse(values))

    def stored() -> AtvDevice:
        device = devices.get("test")
        assert device is not None
        return device

    assert isinstance(await submit(enabled="true", access_token="", token="", storefront=""), SetupComplete)
    assert stored().apple_music
    assert stored().apple_music_token is None

    result = await submit(enabled="true", access_token="wrong", token="", storefront="")  # noqa: S106
    assert isinstance(result, RequestUserInput)
    assert result.settings[0]["id"] == "error"
    assert "wrong" not in json.dumps(result.settings)

    assert isinstance(await submit(enabled="true", access_token=USER_TOKEN, storefront="FR"), SetupComplete)
    assert (stored().apple_music_user_token, stored().apple_music_storefront) == (USER_TOKEN, "fr")
    assert isinstance(await submit(enabled="true", access_token=""), SetupComplete)
    assert stored().apple_music_user_token == USER_TOKEN
    assert isinstance(await submit(enabled="true", access_token="", remove_user_token="true"), SetupComplete)  # noqa: S106
    assert stored().apple_music_user_token is None
    assert isinstance(await submit(enabled="false"), SetupComplete)
    assert not stored().apple_music


@pytest.mark.parametrize(
    ("values", "enabled"),
    [
        ({"enabled": "false", "access_token": "", "token": "", "storefront": ""}, False),
        ({"enabled": "true", "access_token": ""}, True),
        ({"enabled": "false", "access_token": "user"}, True),
    ],
)
async def test_apple_music_is_optional_in_first_setup(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, values: dict[str, str], *, enabled: bool
) -> None:
    """The Apple Music form is shown after pairing and can be skipped. The paired device is already stored."""
    devices = Devices(str(tmp_path), None, None)
    pairing = MagicMock(identifier="test", address=None, device_config=_device())
    pairing.name = "Test"
    pairing.enter_pin = AsyncMock()
    pairing.disconnect = AsyncMock()
    pairing.finish_pairing = AsyncMock(return_value=SimpleNamespace(credentials="credentials"))
    monkeypatch.setattr("config.devices", devices)
    monkeypatch.setattr("setup_flow.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(setup_flow, "_pairing_apple_tv", pairing)
    monkeypatch.setattr(setup_flow, "_reconfigured_device", None)
    monkeypatch.setattr(setup_flow, "_setup_step", setup_flow.SetupSteps.PAIRING_COMPANION)

    result = await setup_flow.driver_setup_handler(UserDataResponse({"pin_companion": "1234"}))
    assert isinstance(result, RequestUserInput)
    fields = {setting["id"]: setting["field"] for setting in result.settings}
    assert fields["enabled"] == {"checkbox": {"value": False}}
    assert devices.contains("test")

    with patch("setup_flow.AppleMusic.verify", new_callable=AsyncMock) as verify:
        result = await setup_flow.driver_setup_handler(UserDataResponse(values))
    assert isinstance(result, SetupComplete)
    assert verify.await_count == int(enabled)
    device = devices.get("test")
    assert device is not None
    assert device.apple_music == enabled
    assert device.apple_music_user_token == (values["access_token"] or None)
