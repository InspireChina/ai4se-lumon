"""Resolve the one simulator application allowed for an iOS test session."""

import plistlib
from enum import StrEnum
from pathlib import Path
from typing import cast
from xml.parsers.expat import ExpatError

from lumon.auto_test.process import command
from lumon.errors import PreflightError


class IosHost(StrEnum):
    DEVICE_HUB = "com.apple.dt.Devices"
    SIMULATOR = "com.apple.iphonesimulator"

    @property
    def names(self) -> tuple[str, ...]:
        if self is IosHost.DEVICE_HUB:
            return ("Device Hub", "DeviceHub")
        return ("Simulator",)

    def open_command(self, app: Path, udid: str) -> tuple[str, ...]:
        if self is IosHost.DEVICE_HUB:
            return ("open", "-a", str(app), f"devices://device/open?id={udid}")
        return ("open", "-a", str(app), "--args", "-CurrentDeviceUDID", udid)


async def simulator_host() -> tuple[IosHost, Path]:
    raw = await command(("xcode-select", "-p"), label="Find the selected Xcode", read=True)
    developer = Path(raw.decode().strip())
    if not developer.is_absolute():
        raise PreflightError("Select an Xcode installation on the Auto Test worker.")
    for host, app in (
        (IosHost.DEVICE_HUB, developer.parent / "Applications/DeviceHub.app"),
        (IosHost.SIMULATOR, developer / "Applications/Simulator.app"),
    ):
        try:
            info: object = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        except (OSError, ValueError, ExpatError, plistlib.InvalidFileException):
            continue
        if (
            isinstance(info, dict)
            and cast(dict[str, object], info).get("CFBundleIdentifier") == host
        ):
            return host, app
    raise PreflightError("The selected Xcode has no usable Device Hub or Simulator app.")
