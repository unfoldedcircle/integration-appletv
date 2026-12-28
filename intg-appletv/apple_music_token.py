"""
Developer token of the Apple Music web player.

The web player contains a developer token (JWT) which is the same for every visitor and gives access to the catalog, but
not to any user data. It's renewed by Apple with new releases of the web player. This is not an official interface and
can stop working if Apple changes the web player.

:copyright: (c) 2026 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import base64
import binascii
import datetime
import json
import logging
from pathlib import Path
import re
import time
from typing import Any

import aiohttp
from ucapi import StatusCodes

_LOG = logging.getLogger(__name__)

WEB_PLAYER_URL = "https://music.apple.com"
DOWNLOAD_TIMEOUT = 30.0
"""The script with the token has a size of several megabytes."""
MAX_SCRIPTS = 5
MAX_HEADER_SIZE = 32768
"""The web player sends long response headers, e.g. for the content security policy."""
RENEW_BEFORE = 24 * 3600
"""Renew the token if it expires within this time, in seconds."""
RETRY_INTERVAL = 300
"""Minimum seconds between two downloads if the token isn't accepted or can't be found."""
CACHE_FILENAME = "apple_music.json"
_TOKEN_ISSUER = "AMPWebPlay"  # noqa: S105

_JWT_PATTERN = re.compile(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_SCRIPT_PATTERN = re.compile(r"""["'(]((?:https://music\.apple\.com)?/assets/[A-Za-z0-9._~/-]+\.js)["')]""")
_STOREFRONT_PATTERN = re.compile(r"[a-z]{2}")


class AppleMusicError(Exception):
    """Apple Music request failed."""

    def __init__(self, message: str, status_code: StatusCodes = StatusCodes.SERVICE_UNAVAILABLE) -> None:
        """Create instance with the status code to return to the Remote."""
        super().__init__(message)
        self.status_code = status_code


def _token_claims(token: str) -> dict[str, Any]:
    """Return the claims of a JWT, or an empty dictionary if it's not valid. The signature isn't verified."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, binascii.Error):
        return {}
    return claims if isinstance(claims, dict) else {}


def token_expiration(token: str) -> datetime.datetime | None:
    """Return the expiration date of a JWT, or None if not available."""
    try:
        return datetime.datetime.fromtimestamp(_token_claims(token)["exp"], tz=datetime.UTC)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _is_valid(token: str) -> bool:
    expiration = token_expiration(token)
    return expiration is not None and expiration.timestamp() > time.time() + RENEW_BEFORE


def _find_token(script: str) -> str | None:
    """Return the token of the web player with the latest expiration date."""
    tokens = [
        token
        for token in _JWT_PATTERN.findall(script)
        if _token_claims(token).get("iss") == _TOKEN_ISSUER and _is_valid(token)
    ]
    return max(tokens, key=lambda token: _token_claims(token)["exp"], default=None)


class WebPlayerToken:
    """Loads and caches the developer token of the web player, together with the country of the Remote."""

    def __init__(self, cache_dir: str | Path | None = None, url: str = WEB_PLAYER_URL) -> None:
        """
        Create instance.

        :param cache_dir: optional directory to store the token, to avoid a download after every start.
        :param url: web player url
        """
        self._url = url
        self._cache_file = Path(cache_dir) / CACHE_FILENAME if cache_dir else None
        self._token: str | None = None
        self._storefront: str | None = None
        self._last_attempt: float | None = None
        self._lock = asyncio.Lock()
        self._load_cache()

    async def get(self, rejected: str | None = None) -> str:
        """
        Return the token. It's loaded from the web player if there's no valid token.

        :param rejected: token which is no longer accepted and must be replaced.
        :raises AppleMusicError: if the token can't be loaded.
        """
        async with self._lock:
            if self._token and self._token != rejected and _is_valid(self._token):
                return self._token
            now = time.monotonic()
            if self._last_attempt is not None and now - self._last_attempt < RETRY_INTERVAL:
                msg = "Developer token of the web player is not available"
                raise AppleMusicError(msg)
            self._last_attempt = now
            token = await self._load()
            if token == rejected:
                msg = "Developer token of the web player is not accepted"
                raise AppleMusicError(msg, StatusCodes.UNAUTHORIZED)
            self._token = token
            self._store_cache()
            return token

    @property
    def storefront(self) -> str | None:
        """Return the country code of the Remote, if known."""
        return self._storefront

    def set_storefront(self, country_code: str | None) -> None:
        """Set the country code of the Remote. It's stored to be available before the Remote is connected."""
        storefront = (country_code or "").lower()
        if not _STOREFRONT_PATTERN.fullmatch(storefront) or storefront == self._storefront:
            return
        _LOG.debug("Using country of the Remote for Apple Music: %s", storefront)
        self._storefront = storefront
        self._store_cache()

    async def _load(self) -> str:
        # No user token must be sent to the web player: use a separate session
        _LOG.info("Loading developer token from the Apple Music web player")
        timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
        try:
            async with aiohttp.ClientSession(
                timeout=timeout,
                raise_for_status=True,
                max_field_size=MAX_HEADER_SIZE,
                max_line_size=MAX_HEADER_SIZE,
            ) as session:
                async with session.get(self._url) as response:
                    page = await response.text()
                if token := _find_token(page):
                    return token
                scripts = list(dict.fromkeys(_SCRIPT_PATTERN.findall(page)))
                scripts.sort(key=lambda script: "/index" not in script)  # most likely script first
                for script in scripts[:MAX_SCRIPTS]:
                    url = script if script.startswith("https://") else self._url + script
                    async with session.get(url) as response:
                        content = await response.text()
                    if token := await asyncio.to_thread(_find_token, content):
                        return token
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            self._last_attempt = None  # network problem: try again with the next request
            msg = f"Cannot load the web player: {type(err).__name__}"
            raise AppleMusicError(msg) from err
        msg = "No developer token found in the web player"
        raise AppleMusicError(msg)

    def _load_cache(self) -> None:
        if self._cache_file is None or not self._cache_file.exists():
            return
        try:
            data = json.loads(self._cache_file.read_text(encoding="utf-8"))
            self._token = data["token"]
            self._storefront = data["storefront"]
        except (OSError, ValueError, KeyError, TypeError) as err:
            _LOG.warning("Cannot load cached developer token: %s", type(err).__name__)

    def _store_cache(self) -> None:
        if self._cache_file is None:
            return
        try:
            data = {"token": self._token, "storefront": self._storefront}
            self._cache_file.write_text(json.dumps(data), encoding="utf-8")
        except OSError as err:
            _LOG.warning("Cannot store developer token: %s", err)


web_player_token: WebPlayerToken | None = None
"""Shared instance: the token is the same for all devices. Initialized at startup by ``driver.main()``."""


def get_web_player_token() -> WebPlayerToken:
    """Return the shared instance. Created without a persistent cache if the driver hasn't initialized it."""
    global web_player_token
    if web_player_token is None:
        web_player_token = WebPlayerToken()
    return web_player_token
