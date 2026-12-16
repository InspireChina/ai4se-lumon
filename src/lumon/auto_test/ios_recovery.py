"""Recover the run's simulator without stopping shared Xcode services."""

from __future__ import annotations

import asyncio
from typing import Literal

from pydantic import BaseModel, ValidationError

from lumon.auto_test.diagnostics import RunLog
from lumon.auto_test.ios_host import IosHost, simulator_host
from lumon.auto_test.process import CommandFailed, CommandTimeout, command
from lumon.errors import PreflightError

SIMULATOR_NAME = "Lumon Auto Test"


class ScreenUnavailable(PreflightError):
    """A read failed even after reconnecting to the original simulator."""


class _Device(BaseModel):
    udid: str
    name: str
    state: str
    isAvailable: bool


class _Inventory(BaseModel):
    devices: dict[str, list[_Device]]


async def _probe() -> bytes:
    return await command(
        ("xcrun", "simctl", "list", "devices", "--json"),
        label="Probe CoreSimulator",
        read=True,
        timeout=8,
    )


async def _device_state(udid: str) -> Literal["Booted", "Shutdown"]:
    try:
        try:
            raw = await _probe()
        except (CommandTimeout, CommandFailed):
            # Give CoreSimulator a chance to reconnect without killing a shared daemon.
            await asyncio.sleep(1)
            raw = await _probe()
        inventory = _Inventory.model_validate_json(raw)
    except CommandTimeout as exc:
        raise PreflightError("CoreSimulator probe timed out after retry.") from exc
    except (PreflightError, ValidationError) as exc:
        raise PreflightError("CoreSimulator probe failed. No shared services changed.") from exc
    matches = [
        item for devices in inventory.devices.values() for item in devices if item.udid == udid
    ]
    if len(matches) != 1 or matches[0].name != SIMULATOR_NAME or not matches[0].isAvailable:
        raise PreflightError("Cannot verify the owned Auto Test simulator.")
    state = matches[0].state
    if state not in ("Booted", "Shutdown"):
        raise PreflightError("The Auto Test simulator is changing state.")
    return state


async def reconnect_screen(udid: str, expected: IosHost | None) -> None:
    if await _device_state(udid) == "Shutdown":
        raise ScreenUnavailable("The Auto Test simulator is shut down.")
    host, app = await simulator_host()
    if expected is not None and host != expected:
        raise PreflightError("The simulator host changed during this case.")
    await command(host.open_command(app, udid), label=f"Reconnect {host.names[0]}", timeout=10)


async def restart_preview_device(udid: str, log: RunLog | None) -> None:
    """Only before the first offline preview frame, with no recording or input in flight."""
    state = await _device_state(udid)
    if state == "Booted":
        await command(
            ("xcrun", "simctl", "shutdown", udid),
            label="Stop the stalled preview simulator",
            timeout=25,
            log=log,
        )
    await command(
        ("xcrun", "simctl", "bootstatus", udid, "-b"),
        label="Boot the preview simulator once",
        timeout=120,
        log=log,
    )
    if await _device_state(udid) != "Booted":
        raise PreflightError("The preview simulator did not finish booting.")
