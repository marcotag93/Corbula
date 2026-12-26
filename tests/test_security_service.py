"""SecurityService tests: passcode hashing, verification, lock timeout."""

from __future__ import annotations

import pytest

from corbula.db.repositories import SettingRepo
from corbula.db.session import Database
from corbula.services.security_service import (
    _VERIFY_FREE_ATTEMPTS,
    DEFAULT_LOCK_TIMEOUT_MINUTES,
    KEY_PASSCODE,
    PasscodeThrottledError,
    SecurityService,
)

pytestmark = pytest.mark.asyncio


async def test_default_status(db: Database) -> None:
    service = SecurityService(db=db)
    status = await service.get_status()
    assert status.passcode_set is False
    assert status.lock_timeout_minutes == DEFAULT_LOCK_TIMEOUT_MINUTES


async def test_set_and_verify_passcode(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)

    status = await service.get_status()
    assert status.passcode_set is True
    assert await service.verify_passcode("1234") is True
    assert await service.verify_passcode("0000") is False


async def test_passcode_not_stored_in_plain_text(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("hunter2", current=None)
    async with db.session() as session:
        stored = await SettingRepo(session).get(KEY_PASSCODE)
    assert stored is not None
    assert "hunter2" not in stored


async def test_change_passcode_requires_current(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)

    with pytest.raises(PermissionError):
        await service.set_passcode("5678", current="wrong")

    await service.set_passcode("5678", current="1234")
    assert await service.verify_passcode("5678") is True


async def test_set_passcode_rejects_short(db: Database) -> None:
    service = SecurityService(db=db)
    with pytest.raises(ValueError):
        await service.set_passcode("12", current=None)


async def test_disable_passcode(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)

    with pytest.raises(PermissionError):
        await service.disable_passcode("wrong")

    await service.disable_passcode("1234")
    status = await service.get_status()
    assert status.passcode_set is False
    assert await service.verify_passcode("1234") is False


async def test_disable_when_unset_is_noop(db: Database) -> None:
    service = SecurityService(db=db)
    await service.disable_passcode("whatever")
    assert (await service.get_status()).passcode_set is False


async def test_reset_clears_passcode_and_timeout(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)
    await service.set_lock_timeout(15)

    await service.reset()

    status = await service.get_status()
    assert status.passcode_set is False
    assert status.lock_timeout_minutes == DEFAULT_LOCK_TIMEOUT_MINUTES
    assert await service.verify_passcode("1234") is False
    # Idempotent when nothing is set.
    await service.reset()


async def test_lock_timeout_set_and_bounds(db: Database) -> None:
    service = SecurityService(db=db)
    status = await service.set_lock_timeout(15)
    assert status.lock_timeout_minutes == 15

    with pytest.raises(ValueError):
        await service.set_lock_timeout(-1)
    with pytest.raises(ValueError):
        await service.set_lock_timeout(5000)


async def test_no_passcode_is_never_locked(db: Database) -> None:
    service = SecurityService(db=db)
    assert await service.is_locked() is False


async def test_lock_state_transitions(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)
    assert await service.is_locked() is False  # active session stays unlocked

    service.lock()
    assert await service.is_locked() is True

    assert await service.verify_passcode("0000") is False
    assert await service.is_locked() is True
    assert await service.verify_passcode("1234") is True
    assert await service.is_locked() is False


async def test_reset_unlocks(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)
    service.lock()
    await service.reset()
    assert await service.is_locked() is False


async def test_verify_throttles_after_repeated_failures(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)
    service.lock()

    for _ in range(_VERIFY_FREE_ATTEMPTS):
        assert await service.verify_passcode("0000") is False

    # The free attempts are used up; the next attempt is locked out — even the
    # correct passcode is refused until the window passes.
    with pytest.raises(PasscodeThrottledError) as exc:
        await service.verify_passcode("1234")
    assert exc.value.retry_after_seconds > 0


async def test_verify_success_resets_failure_count(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)
    service.lock()

    for _ in range(_VERIFY_FREE_ATTEMPTS - 1):
        await service.verify_passcode("0000")
    assert await service.verify_passcode("1234") is True
    assert service._verify_failures == 0  # counter cleared, no lurking lockout


async def test_set_and_disable_passcode_share_throttle(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("1234", current=None)

    for _ in range(_VERIFY_FREE_ATTEMPTS):
        with pytest.raises(PermissionError):
            await service.set_passcode("5678", current="wrong")

    with pytest.raises(PasscodeThrottledError):
        await service.disable_passcode("1234")
    with pytest.raises(PasscodeThrottledError):
        await service.set_passcode("5678", current="1234")
    with pytest.raises(PasscodeThrottledError):
        await service.verify_passcode("1234")


async def test_passcode_whitespace_consistent_between_set_and_verify(db: Database) -> None:
    service = SecurityService(db=db)
    await service.set_passcode("  1234  ", current=None)
    assert await service.verify_passcode("1234") is True
    assert await service.verify_passcode(" 1234 ") is True
    await service.disable_passcode(" 1234 ")
    assert (await service.get_status()).passcode_set is False


async def test_on_unlock_fires_on_verify_and_disable_but_not_reset(db: Database) -> None:
    unlocks = 0

    def _on_unlock() -> None:
        nonlocal unlocks
        unlocks += 1

    service = SecurityService(db=db, on_unlock=_on_unlock)
    await service.set_passcode("1234", current=None)
    service.lock()
    assert await service.verify_passcode("1234") is True
    assert unlocks == 1

    await service.disable_passcode("1234")
    assert unlocks == 2

    await service.set_passcode("5678", current=None)
    service.lock()
    await service.reset()
    assert unlocks == 2
