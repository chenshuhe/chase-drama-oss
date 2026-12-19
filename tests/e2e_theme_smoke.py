# -*- coding: utf-8 -*-
"""Optional Playwright smoke test for the five themes and six main panes.

Run from the repository root:

    python3 tests/e2e_theme_smoke.py

It starts an isolated Flask instance with a temporary database, checks
horizontal overflow/console errors in classic, editorial, cards, midnight and
atelier at desktop/tablet/mobile widths, and writes representative screenshots
to docs/screenshots/. It never touches the configured production database.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
THEMES = ("classic", "editorial", "cards", "midnight", "atelier")
VIEWPORTS = {
    "desktop": (1440, 900),
    "tablet": (768, 1024),
    "mobile": (390, 844),
}
PANES = ("shows", "folders", "search", "logs", "tasks", "settings")


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_health(base_url, proc, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("Flask server exited during startup")
        try:
            with urllib.request.urlopen(base_url + "/health", timeout=1) as response:
                if response.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError("Flask server did not become healthy")


def main():
    from playwright.sync_api import sync_playwright

    out_dir = ROOT / "docs" / "screenshots"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="chase-theme-e2e-")
    port = _free_port()
    base = "http://127.0.0.1:%d" % port
    env = dict(os.environ)
    env.update({
        "DB_PATH": os.path.join(tmp, "chase.db"),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "AUTH_ENABLED": "0",
        "PYTHONUNBUFFERED": "1",
    })
    env.pop("TMDB_API_KEY", None)
    proc = subprocess.Popen(
        [sys.executable, "app.py"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "themes": list(THEMES),
        "viewports": {k: list(v) for k, v in VIEWPORTS.items()},
        "panes": list(PANES),
        "checks": 0,
        "console_errors": [],
        "page_errors": [],
        "failed_requests": [],
        "overflow": [],
        "screenshots": [],
    }
    try:
        _wait_health(base, proc)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            for viewport_name, (width, height) in VIEWPORTS.items():
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    device_scale_factor=1,
                )
                page = context.new_page()
                page.on("console", lambda msg: report["console_errors"].append(
                    {"viewport": viewport_name, "text": msg.text[:400]}
                ) if msg.type == "error" else None)
                page.on("pageerror", lambda exc: report["page_errors"].append(
                    {"viewport": viewport_name, "text": str(exc)[:400]}
                ))
                page.on("response", lambda resp: report["failed_requests"].append(
                    {"viewport": viewport_name, "status": resp.status, "url": resp.url}
                ) if resp.status >= 400 else None)
                for theme in THEMES:
                    response = context.request.post(
                        base + "/api/theme",
                        data={"theme": theme},
                    )
                    if response.status != 200:
                        raise RuntimeError("theme switch failed for %s: %s" % (theme, response.status))
                    page.goto(base + "/", wait_until="domcontentloaded")
                    page.wait_for_timeout(500)
                    actual = page.evaluate("document.body.dataset.theme")
                    if actual != theme:
                        raise AssertionError("theme %s rendered as %s" % (theme, actual))
                    for pane in PANES:
                        page.evaluate(
                            """(pane) => {
                                const nodes = Array.from(document.querySelectorAll(
                                    '[data-tab="' + pane + '"], [data-pane="' + pane + '"]'
                                ));
                                const visible = nodes.find((n) => n.offsetParent !== null);
                                if (visible) visible.click();
                            }""",
                            pane,
                        )
                        page.wait_for_timeout(150)
                        widths = page.evaluate(
                            """() => ({
                                pane: document.documentElement.scrollWidth,
                                body: document.body.scrollWidth,
                                window: window.innerWidth,
                            })"""
                        )
                        report["checks"] += 1
                        if max(widths["pane"], widths["body"]) > widths["window"] + 1:
                            report["overflow"].append({
                                "viewport": viewport_name,
                                "theme": theme,
                                "pane": pane,
                                **widths,
                            })
                    page.evaluate(
                        """() => {
                            const nodes = Array.from(document.querySelectorAll(
                                '[data-tab="shows"], [data-pane="shows"]'
                            ));
                            const visible = nodes.find((n) => n.offsetParent !== null);
                            if (visible) visible.click();
                        }"""
                    )
                    page.wait_for_timeout(250)
                    shot = "theme-%s-%s.png" % (theme, viewport_name)
                    page.screenshot(path=str(out_dir / shot), full_page=True)
                    report["screenshots"].append(shot)
                context.close()
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)

    (out_dir / "manifest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps({
        "checks": report["checks"],
        "screenshots": len(report["screenshots"]),
        "overflow": len(report["overflow"]),
        "console_errors": len(report["console_errors"]),
        "page_errors": len(report["page_errors"]),
        "failed_requests": len(report["failed_requests"]),
    }, ensure_ascii=False))
    if report["overflow"] or report["console_errors"] or report["page_errors"] or report["failed_requests"]:
        print(json.dumps(report, ensure_ascii=False, indent=2)[:12000])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
