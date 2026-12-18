"""Browser discovery shared by setup and the PDF renderer."""

import os
import shutil
import sys
from pathlib import Path


def find_chrome_binary() -> str | None:
    candidates = (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    )
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


if __name__ == "__main__":
    # Use the installed driver's own revision and cache location without opening a browser.
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        browser = Path(driver.chromium.executable_path)
        sys.exit(0 if browser.is_file() and os.access(browser, os.X_OK) else 2)
