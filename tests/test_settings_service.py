"""SettingsService tests covering downloads-path get/set/reset."""

from __future__ import annotations

from pathlib import Path

import pytest

from corbula.config import Settings
from corbula.db.session import Database
from corbula.services.settings_service import SettingsService

pytestmark = pytest.mark.asyncio


def _settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path)


async def test_default_downloads_path(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    view = await service.get_downloads_path()
    assert view.is_custom is False
    assert view.path == view.default_path
    assert Path(view.default_path).name == "downloads"


async def test_override_and_reset_downloads_path(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    custom = tmp_path / "custom_dl"

    updated = await service.set_downloads_path(str(custom))
    assert updated.is_custom is True
    assert Path(updated.path) == custom.resolve()
    assert custom.is_dir()

    resolved = await service.resolve_downloads_dir()
    assert resolved == custom.resolve()

    cleared = await service.set_downloads_path(None)
    assert cleared.is_custom is False
    assert cleared.path == cleared.default_path


async def test_blank_string_clears_override(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    await service.set_downloads_path(str(tmp_path / "tmp"))
    cleared = await service.set_downloads_path("   ")
    assert cleared.is_custom is False


async def test_auth_persistence_defaults_and_update(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    view = await service.get_auth_persistence()
    assert view.days == 30
    assert view.last_login_iso is None

    updated = await service.set_auth_persistence_days(7)
    assert updated.days == 7

    await service.mark_login()
    after = await service.get_auth_persistence()
    assert after.last_login_iso is not None

    await service.clear_login_timestamp()
    cleared = await service.get_auth_persistence()
    assert cleared.last_login_iso is None


async def test_auth_persistence_rejects_out_of_range(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    with pytest.raises(ValueError):
        await service.set_auth_persistence_days(-1)
    with pytest.raises(ValueError):
        await service.set_auth_persistence_days(366)


async def test_storage_limit_defaults_and_update(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    assert await service.get_storage_limit() == 50 * 1024**3

    assert await service.set_storage_limit(0) == 0  # 0 = unlimited
    assert await service.get_storage_limit() == 0

    new_limit = 12 * 1024**3
    assert await service.set_storage_limit(new_limit) == new_limit
    assert await service.get_storage_limit() == new_limit


async def test_storage_limit_rejects_out_of_range(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    with pytest.raises(ValueError):
        await service.set_storage_limit(-1)
    with pytest.raises(ValueError):
        await service.set_storage_limit((1 << 50) + 1)


async def test_storage_limit_coerces_bad_stored_value(db: Database, tmp_path: Path) -> None:
    from corbula.db.repositories import SettingRepo
    from corbula.services.settings_service import KEY_STORAGE_LIMIT_BYTES

    service = SettingsService(db=db, settings=_settings(tmp_path))
    async with db.session() as session:
        await SettingRepo(session).set(KEY_STORAGE_LIMIT_BYTES, "not-a-number")
    assert await service.get_storage_limit() == 50 * 1024**3


async def test_hidden_channels_default_empty(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    assert await service.get_hidden_channels() == []


async def test_hide_and_unhide_channel(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))

    assert await service.set_channel_hidden(10, hidden=True) == [10]
    assert await service.set_channel_hidden(5, hidden=True) == [5, 10]
    assert await service.set_channel_hidden(10, hidden=True) == [5, 10]

    assert await service.set_channel_hidden(5, hidden=False) == [10]
    assert await service.set_channel_hidden(999, hidden=False) == [10]


async def test_show_all_channels_clears(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    await service.set_channel_hidden(1, hidden=True)
    await service.set_channel_hidden(2, hidden=True)

    assert await service.show_all_channels() == []
    assert await service.get_hidden_channels() == []


async def test_channel_colors_set_get_and_clear(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    assert await service.get_channel_colors() == {}

    await service.set_channel_color(42, "#41D3DA")
    assert await service.get_channel_colors() == {"42": "#41d3da"}

    # None clears just that channel.
    await service.set_channel_color(7, "#ff9e64")
    await service.set_channel_color(42, None)
    assert await service.get_channel_colors() == {"7": "#ff9e64"}


async def test_channel_color_rejects_invalid(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    with pytest.raises(ValueError):
        await service.set_channel_color(1, "red")


async def test_theme_defaults_and_persists(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    assert await service.get_theme() == "light"

    assert await service.set_theme("dark") == "dark"
    assert await service.get_theme() == "dark"


async def test_theme_rejects_invalid(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    with pytest.raises(ValueError):
        await service.set_theme("solarized")
