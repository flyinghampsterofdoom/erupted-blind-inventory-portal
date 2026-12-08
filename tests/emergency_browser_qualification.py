"""Real Chromium interaction qualification, using installed tooling and synthetic API data."""
from pathlib import Path
import subprocess
import pytest


def test_emergency_worksheet_browser(tmp_path):
    modules=[Path('frontend/purchasing-v4/node_modules/playwright/index.mjs'),
        Path('/Users/justinrawlinson/Developer/Erupted/worktrees/purchasing-v4-receiving-20261109/frontend/purchasing-v4/node_modules/playwright/index.mjs')]
    module=next((p.resolve() for p in modules if p.is_file()),None)
    if module is None:
        pytest.fail('Install the existing V4 Playwright dependency for explicit browser qualification')
    browser=Path('/Users/justinrawlinson/Library/Caches/ms-playwright/chromium_headless_shell-1248/chrome-headless-shell-mac-arm64/chrome-headless-shell')
    if not browser.is_file():
        pytest.fail('Installed Chromium fixture required for explicit browser qualification')
    result=subprocess.run(['/opt/homebrew/Cellar/node/25.8.1/bin/node',
        '--max-old-space-size=512','--max-semi-space-size=16','tests/emergency_browser.mjs',
        str(module),str(browser),str(tmp_path)],text=True,capture_output=True,timeout=35)
    print(result.stdout)
    assert result.returncode==0,result.stderr[-12000:]
