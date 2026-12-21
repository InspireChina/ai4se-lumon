"""Run local media and signature checks without recording tool output."""

import asyncio

from lumon.errors import PreflightError


async def command(argv: tuple[str, ...], *, label: str, timeout: float = 60) -> None:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(timeout):
                if await process.wait():
                    raise PreflightError(f"{label} failed.")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    except (TimeoutError, OSError) as exc:
        raise PreflightError(f"{label} unavailable or timed out.") from exc
