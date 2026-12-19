# -*- coding: utf-8 -*-
"""Optional Playwright check for the folder-like TMDB picker.

Run from the repository root:

    python3 tests/e2e_tmdb_season.py

Starts an isolated Flask instance, mocks only the TMDB candidate/detail/season
responses, and verifies all five themes can open the picker, select one whole
season plus specific episodes from another season, and return the selection
to the add form. It also verifies that switching back to the whole project
clears the per-season selection.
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
CANDIDATES = {
    "ok": True,
    "recommended": {"id": 257161, "name": "喜人奇妙夜", "year": "2024", "score": 8.1,
                    "poster": None, "overview": "测试简介"},
    "items": [
        {"id": 257161, "name": "喜人奇妙夜", "year": "2024", "score": 8.1,
         "poster": None, "overview": "测试简介", "match": "exact"},
    ],
}
DETAIL = {
    "ok": True,
    "item": {
        "id": 257161, "name": "喜人奇妙夜", "year": "2024", "score": 8.1,
        "poster": None, "overview": "测试简介", "number_of_seasons": 3,
        "seasons": [
            {"season_number": 0, "name": "特别篇", "episode_count": 1},
            {"season_number": 1, "name": "第 1 季", "episode_count": 10},
            {"season_number": 2, "name": "第 2 季", "episode_count": 8},
        ],
    },
}
SEASONS = {
    0: {"ok": True, "season": 0, "name": "特别篇", "episodes": [
        {"episode_number": 1, "name": "特别篇第 1 集"}]},
    1: {"ok": True, "season": 1, "name": "第 1 季", "episodes": [
        {"episode_number": i, "name": "第一季第 %d 集" % i} for i in range(1, 11)]},
    2: {"ok": True, "season": 2, "name": "第 2 季", "episodes": [
        {"episode_number": i, "name": "第二季第 %d 集" % i} for i in range(1, 9)]},
}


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


def _state(page):
    return page.evaluate("""() => {
        const input = document.getElementById('addName');
        const status = document.getElementById('addTmdbStatus');
        return {
            name: input && input.value,
            id: status && status.dataset.tmdbId,
            season: status && status.dataset.tmdbSeason,
            seasons: status && status.dataset.tmdbSeasons,
            episodes: status && status.dataset.tmdbEpisodes,
            status: status && status.textContent,
        };
    }""")


def _open_picker(page):
    name_input = page.locator("#addName")
    if not name_input.is_visible():
        summary = page.locator("#addDetails > summary")
        if summary.count():
            summary.first.click()
            page.wait_for_timeout(150)
    page.locator("#addName").fill("喜人奇妙夜")
    page.locator('button[onclick*="matchTmdb(\'add\')"]').first.click()
    page.locator("#tmdbMask").wait_for(state="visible", timeout=5000)
    page.locator("#tmdbPickBody .tmdb-result").first.wait_for(timeout=5000)
    page.locator("#tmdbPickBody .tmdb-result").first.click()
    page.locator("#tmdbPickBody .tp-season").filter(has_text="第 1 季").wait_for(timeout=5000)


def main():
    from playwright.sync_api import sync_playwright

    out_dir = ROOT / "docs" / "screenshots"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="chase-season-e2e-")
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
        "themes": [],
        "mobile_themes": [],
        "console_errors": [],
        "page_errors": [],
        "screenshots": [],
    }
    try:
        _wait_health(base, proc)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.on("console", lambda msg: report["console_errors"].append(msg.text[:400])
                    if msg.type == "error" else None)
            page.on("pageerror", lambda exc: report["page_errors"].append(str(exc)[:400]))
            page.route("**/api/tmdb/candidates*", lambda route: route.fulfill(json=CANDIDATES))
            page.route("**/api/tmdb/series/*/season/*", lambda route: route.fulfill(
                json=SEASONS.get(int(route.request.url.rstrip("/").split("/")[-1]), {"ok": False})))
            page.route("**/api/tmdb/series/*", lambda route: route.fulfill(json=DETAIL))
            for theme in THEMES:
                response = context.request.post(base + "/api/theme", data={"theme": theme})
                if response.status != 200:
                    raise RuntimeError("theme switch failed for %s: %s" % (theme, response.status))
                page.goto(base + "/", wait_until="domcontentloaded")
                page.wait_for_timeout(300)
                _open_picker(page)
                if not page.locator('#tmdbPickBody [data-tp-all]').is_checked():
                    raise AssertionError("%s: whole project should be checked by default" % theme)
                page.locator('#tmdbPickBody [data-tp-all]').uncheck()
                page.locator('#tmdbPickBody [data-tp-season-check="1"]').check()
                page.locator('#tmdbPickBody [data-tp-expand="2"]').click()
                ep1 = page.locator('#tmdbPickBody [data-tp-ep="1"][data-tp-season="2"]')
                ep1.wait_for(timeout=5000)
                ep1.check()
                page.locator('#tmdbPickBody [data-tp-ep="3"][data-tp-season="2"]').check()
                selected = page.locator('#tmdbPickFoot .tp-summary').text_content() or ""
                if "第 1 季" not in selected or "第 2 季" not in selected \
                        or "第 1 集" not in selected or "第 3 集" not in selected:
                    raise AssertionError("%s: selection summary mismatch: %r" % (theme, selected))
                shot = "tmdb-season-%s.png" % theme
                page.screenshot(path=str(out_dir / shot), full_page=False)
                report["screenshots"].append(shot)
                page.locator("#tmdbPickFoot [data-tp-apply]").click()
                page.locator("#tmdbMask").wait_for(state="hidden", timeout=5000)
                state = _state(page)
                if state["name"] != "喜人奇妙夜" or state["id"] != "257161":
                    raise AssertionError("%s: TMDB name/id mismatch: %r" % (theme, state))
                if json.loads(state["seasons"]) != [1] \
                        or json.loads(state["episodes"]) != {"2": [1, 3]}:
                    raise AssertionError("%s: selection state mismatch: %r" % (theme, state))
                if "第 1 季" not in (state["status"] or "") \
                        or "第 2 季" not in (state["status"] or ""):
                    raise AssertionError("%s: status text mismatch: %r" % (theme, state))
                if state["season"]:
                    raise AssertionError("%s: legacy season should be empty: %r" % (theme, state))
                report["themes"].append({"theme": theme, **state})

            # Switching back to all projects must clear the stored selection.
            page.goto(base + "/", wait_until="domcontentloaded")
            page.wait_for_timeout(300)
            _open_picker(page)
            page.locator('#tmdbPickBody [data-tp-all]').check()
            page.locator("#tmdbPickFoot [data-tp-apply]").click()
            page.locator("#tmdbMask").wait_for(state="hidden", timeout=5000)
            state = _state(page)
            if state["season"] or json.loads(state["seasons"]) or json.loads(state["episodes"]) \
                    or "全项目" not in (state["status"] or ""):
                raise AssertionError("all-project restore mismatch: %r" % state)
            report["all_project_restore"] = state

            # Mobile: the same tree must stay inside the viewport with the
            # footer fully visible; the tree scrolls instead of pushing Apply
            # below the screen.
            mobile_ctx = browser.new_context(viewport={"width": 390, "height": 844})
            m_page = mobile_ctx.new_page()
            m_page.on("console", lambda msg: report["console_errors"].append(msg.text[:400])
                      if msg.type == "error" else None)
            m_page.on("pageerror", lambda exc: report["page_errors"].append(str(exc)[:400]))
            m_page.route("**/api/tmdb/candidates*", lambda route: route.fulfill(json=CANDIDATES))
            m_page.route("**/api/tmdb/series/*/season/*", lambda route: route.fulfill(
                json=SEASONS.get(int(route.request.url.rstrip("/").split("/")[-1]), {"ok": False})))
            m_page.route("**/api/tmdb/series/*", lambda route: route.fulfill(json=DETAIL))
            for theme in THEMES:
                response = mobile_ctx.request.post(base + "/api/theme", data={"theme": theme})
                if response.status != 200:
                    raise RuntimeError("mobile theme switch failed for %s: %s"
                                       % (theme, response.status))
                m_page.goto(base + "/", wait_until="domcontentloaded")
                m_page.wait_for_timeout(300)
                _open_picker(m_page)
                m_page.locator('#tmdbPickBody [data-tp-all]').uncheck()
                m_page.locator('#tmdbPickBody [data-tp-season-check="1"]').check()
                m_page.locator('#tmdbPickBody [data-tp-expand="2"]').click()
                ep = m_page.locator('#tmdbPickBody [data-tp-ep="1"][data-tp-season="2"]')
                ep.wait_for(timeout=5000)
                ep.check()
                layout = m_page.evaluate("""() => {
                    const mask = document.getElementById('tmdbMask');
                    const panel = mask.querySelector('.tmdb-modal,.tmdb-dialog,.tmdb-sheet');
                    const foot = document.querySelector('#tmdbPickFoot .tp-foot');
                    const r = panel.getBoundingClientRect();
                    const f = foot.getBoundingClientRect();
                    return {vw: window.innerWidth, vh: window.innerHeight,
                            left: r.left, right: r.right, bottom: r.bottom,
                            footTop: f.top, footBottom: f.bottom,
                            scrollW: mask.scrollWidth, clientW: mask.clientWidth};
                }""")
                if layout["left"] < -1 or layout["right"] > layout["vw"] + 1 \
                        or layout["bottom"] > layout["vh"] + 1 \
                        or layout["footTop"] < 0 or layout["footBottom"] > layout["vh"] + 1 \
                        or layout["scrollW"] > layout["clientW"] + 1:
                    raise AssertionError("%s mobile layout overflow: %r" % (theme, layout))
                shot = "tmdb-season-%s-mobile.png" % theme
                m_page.screenshot(path=str(out_dir / shot), full_page=False)
                report["screenshots"].append(shot)
                report["mobile_themes"].append({"theme": theme, **layout})
                m_page.locator("#tmdbPickFoot [data-tp-apply]").click()
                m_page.locator("#tmdbMask").wait_for(state="hidden", timeout=5000)
                state = _state(m_page)
                if json.loads(state["seasons"]) != [1] or json.loads(state["episodes"]) != {"2": [1]}:
                    raise AssertionError("%s mobile selection mismatch: %r" % (theme, state))
            mobile_ctx.close()
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)

    (out_dir / "tmdb-season-manifest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps({
        "themes": len(report["themes"]),
        "mobile_themes": len(report["mobile_themes"]),
        "screenshots": len(report["screenshots"]),
        "console_errors": len(report["console_errors"]),
        "page_errors": len(report["page_errors"]),
    }, ensure_ascii=False))
    if report["console_errors"] or report["page_errors"]:
        print(json.dumps(report, ensure_ascii=False, indent=2)[:12000])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
