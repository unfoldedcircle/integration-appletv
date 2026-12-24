"""Tests for the configuration file.

:copyright: (c) 2026 by Unfolded Circle ApS.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import json
from pathlib import Path

import pytest

from config import Devices

pytestmark = pytest.mark.asyncio


async def test_entries_without_identifier_are_ignored(tmp_path: Path) -> None:
    """The file of another integration must neither crash the driver nor be overwritten without a backup."""
    content = json.dumps([{"id": "other", "name": "Other"}, {"identifier": "atv", "name": "TV", "mac_address": "atv"}])
    (tmp_path / "config.json").write_text(content, encoding="utf-8")

    devices = Devices(str(tmp_path), None, None)
    await devices.migrate()

    assert [device.identifier for device in devices.all()] == ["atv"]
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == content
    assert (tmp_path / "config.json.bak").read_text(encoding="utf-8") == content
