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


async def test_downloads_path_rejects_root_data_dir_and_files(db: Database, tmp_path: Path) -> None:
    service = SettingsService(db=db, settings=_settings(tmp_path))
    root = Path(tmp_path.anchor)
    with pytest.raises(ValueError, match="root"):
        await service.set_downloads_path(str(root))
    with pytest.raises(ValueError, match="data directory"):
        await service.set_downloads_path(str(tmp_path))
    regular_file = tmp_path / "not_a_dir.txt"
    regular_file.write_bytes(b"x")
    with pytest.raises(ValueError, match="directory"):
        await service.set_downloads_path(str(regular_file))
    with pytest.raises(ValueError, match="invalid"):
        await service.set_downloads_path(f"{tmp_path}/bad\x00dir")
    with pytest.raises(ValueError, match="absolute"):
        await service.set_downloads_path("relative/downloads")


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


async def test_preferred_player_defaults_updates_and_coerces(db: Database, tmp_path: Path) -> None:
    from corbula.db.repositories import SettingRepo
    from corbula.services.settings_service import KEY_PREFERRED_PLAYER

    service = SettingsService(db=db, settings=_settings(tmp_path))
    assert await service.get_preferred_player() == "builtin"

    assert await service.set_preferred_player("frame") == "frame"
    assert await service.get_preferred_player() == "frame"
    assert await service.set_preferred_player("vlc") == "vlc"
    assert await service.set_preferred_player("mpv") == "mpv"
    assert await service.get_preferred_player() == "mpv"
    assert await service.set_preferred_player("iina") == "iina"
    assert await service.set_preferred_player("builtin") == "builtin"

    with pytest.raises(ValueError):
        await service.set_preferred_player("mplayer")

    async with db.session() as session:
        await SettingRepo(session).set(KEY_PREFERRED_PLAYER, "corrupted")
    assert await service.get_preferred_player() == "builtin"


async def test_auto_mount_defaults_off_persists_and_stays_local(
    db: Database, tmp_path: Path
) -> None:
    from corbula.db.repositories import SettingRepo
    from corbula.services.settings_service import KEY_AUTO_MOUNT

    sync_notified = 0

    def _on_sync() -> None:
        nonlocal sync_notified
        sync_notified += 1

    service = SettingsService(db=db, settings=_settings(tmp_path), on_sync_op=_on_sync)
    assert await service.get_auto_mount() is False

    assert await service.set_auto_mount(True) is True
    assert await service.get_auto_mount() is True
    assert await service.set_auto_mount(False) is False
    assert await service.get_auto_mount() is False
    assert sync_notified == 0

    async with db.session() as session:
        await SettingRepo(session).set(KEY_AUTO_MOUNT, "invalid")
    assert await service.get_auto_mount() is False
