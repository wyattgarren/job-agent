"""Record docs/demo.gif: one short walk through the dashboard on made-up
data. Seeds the demo database and serves it by itself, so this is the only
command needed:

    python scripts/capture_demo.py

Also saves a still of each page to docs/screenshots/. Not part of the
installed package -- a standalone dev utility. Needs the dev extra
(`pip install -e ".[dev]"`) for Playwright, plus `playwright install
chromium`.
"""

from __future__ import annotations

import io
import threading
import time
from pathlib import Path

import uvicorn
from demo_dashboard import HOST, PORT, create_demo_app
from dev_seed import NEW_JOB, seed
from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import Locator, Page, expect, sync_playwright

BASE_URL = f"http://{HOST}:{PORT}"
DOCS_DIR = Path(__file__).parent.parent / "docs"
SCREENSHOTS_DIR = DOCS_DIR / "screenshots"

WIDTH, HEIGHT = 1200, 700
CAPTION_HEIGHT = 48
MOVE_STEPS = 9
MOVE_MS = 40
SCROLL_STEPS = 8
SCROLL_MS = 50
EXACT_COLORS = 128
# Mouse pointer outline, tip at (0, 0).
CURSOR = [(0, 0), (0, 20), (5, 16), (8, 23), (12, 21), (9, 14), (15, 14)]


class Recorder:
    """Collects GIF frames from a page. The pointer and the caption bar are
    drawn onto the screenshots, since a headless browser shows neither."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.frames: list[Image.Image] = []
        self.durations: list[int] = []
        self.cursor = (WIDTH * 0.55, HEIGHT * 0.6)
        self.caption = ""
        self.font = ImageFont.load_default(size=22)

    def _screen(self) -> Image.Image:
        return Image.open(io.BytesIO(self.page.screenshot())).convert("RGB")

    def _add(self, screen: Image.Image, ms: int, ring: bool = False) -> None:
        frame = Image.new("RGB", (WIDTH, HEIGHT + CAPTION_HEIGHT), "#1f2937")
        frame.paste(screen, (0, 0))
        draw = ImageDraw.Draw(frame)
        x, y = self.cursor
        if ring:
            draw.ellipse((x - 16, y - 16, x + 16, y + 16), outline="#f59e0b", width=4)
        draw.polygon([(x + dx, y + dy) for dx, dy in CURSOR], fill="black", outline="white")
        draw.text(
            (WIDTH / 2, HEIGHT + CAPTION_HEIGHT / 2), self.caption,
            font=self.font, fill="white", anchor="mm",
        )
        self.frames.append(frame)
        self.durations.append(ms)

    def hold(self, ms: int, caption: str | None = None) -> None:
        if caption is not None:
            self.caption = caption
        self._add(self._screen(), ms)

    def still(self, name: str) -> None:
        self.page.screenshot(path=str(SCREENSHOTS_DIR / name))

    def click(self, target: Locator) -> None:
        """Glide the pointer to target, click it, and let the page settle."""
        box = target.bounding_box()
        if box is None or not (0 <= box["y"] and box["y"] + box["height"] <= HEIGHT):
            raise RuntimeError(f"{target} isn't on screen; scroll to it first")
        end = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        start = self.cursor
        screen = self._screen()
        for i in range(1, MOVE_STEPS + 1):
            t = i / MOVE_STEPS
            t = t * t * (3 - 2 * t)  # ease in and out
            self.cursor = tuple(a + (b - a) * t for a, b in zip(start, end, strict=True))
            self._add(screen, MOVE_MS)
        self._add(screen, 250, ring=True)
        target.click()
        self.settle()

    def settle(self) -> None:
        self.page.wait_for_load_state("networkidle")

    def scroll_to(self, target: Locator, margin: int = 90) -> None:
        """Smoothly scroll so target sits `margin` px below the top."""
        start = self.page.evaluate("window.scrollY")
        top = target.evaluate("el => el.getBoundingClientRect().top") + start - margin
        for i in range(1, SCROLL_STEPS + 1):
            t = i / SCROLL_STEPS
            t = t * t * (3 - 2 * t)
            self.page.evaluate("y => window.scrollTo(0, y)", start + (top - start) * t)
            self._add(self._screen(), SCROLL_MS)

    def save(self, path: Path) -> None:
        # One palette for the whole GIF, so colors don't shimmer between
        # frames and unchanged areas compress to nothing. The page's own
        # colors (backgrounds, buttons, badges) are kept exactly; the many
        # in-between shades of smoothed text share what's left.
        counts: dict[tuple[int, int, int], int] = {}
        for frame, ms in zip(self.frames, self.durations, strict=True):
            if ms >= 500:
                for n, color in frame.getcolors(frame.width * frame.height):
                    counts[color] = max(n, counts.get(color, 0))
        ranked = sorted(counts, key=lambda c: (-counts[c], c))
        exact, shades = ranked[:EXACT_COLORS], ranked[EXACT_COLORS:]
        sample = Image.new("RGB", (len(shades), 1))
        sample.putdata(shades)
        merged = sample.quantize(colors=256 - EXACT_COLORS, dither=Image.Dither.NONE).getpalette()
        palette = Image.new("P", (1, 1))
        palette.putpalette([channel for color in exact for channel in color] + merged)
        frames = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in self.frames]
        frames[0].save(
            path, save_all=True, append_images=frames[1:], duration=self.durations, loop=0
        )
        seconds = sum(self.durations) / 1000
        print(f"wrote {path} ({len(frames)} frames, {seconds:.0f}s, {path.stat().st_size // 1024} KB)")


def record(page: Page) -> Recorder:
    title = NEW_JOB[1]
    rec = Recorder(page)
    nav = page.locator("nav")

    page.goto(f"{BASE_URL}/queue", wait_until="networkidle")
    rec.hold(2600, "job-agent finds, scores and tailors for you. You review and apply.")

    # Run now, from the status card.
    rec.click(page.locator("#run-status").get_by_role("button", name="Run now"))
    rec.hold(2000, "Run now: check every job board right away")
    page.get_by_role("button", name="Run in progress").wait_for()
    while page.get_by_role("button", name="Run in progress").count():
        time.sleep(0.5)
        page.goto(f"{BASE_URL}/runs", wait_until="networkidle")
    rec.still("02_runs.png")
    rec.hold(2200, "The run finished: 1 new job found, scored and tailored")

    # The new job is in the queue, with someone we know there.
    rec.click(nav.get_by_role("link", name="job-agent"))
    page.locator(".run-card-close").click()
    rec.still("01_queue.png")
    rec.hold(2800, "The new match is at the top, and you know 2 people there")
    rec.click(page.get_by_role("link", name=title).first)
    rec.still("03_job_detail.png")
    rec.hold(3000, "Why it fits, and who to ask for a referral")
    rec.scroll_to(page.get_by_role("heading", name="Skills (tailored vs. master)"))
    rec.hold(2800, "Your resume, reworded for this job. Nothing is invented.")
    rec.scroll_to(page.locator("nav"), margin=0)
    rec.click(page.get_by_role("button", name="Approve"))
    rec.hold(1300, "Approve it, apply on the employer's site, then mark it applied")
    rec.click(page.get_by_role("button", name="Mark applied"))
    rec.hold(1300)

    # Applications: record an outcome and watch the funnel change.
    rec.click(nav.get_by_role("link", name="Applications", exact=True))
    rec.still("04_applications.png")
    rec.hold(2800, "Applications: every one in one place, even ones made elsewhere")
    row = page.get_by_role("row").filter(has_text="Orchard Street Labs").filter(
        has=page.locator("select")
    )
    rec.scroll_to(page.locator("table").last, margin=60)
    rec.hold(1800, "Record what happened. Quiet ones get a follow-up reminder.")
    rec.click(row.locator("select"))
    rec.hold(900)
    page.keyboard.press("ArrowDown")  # the first choice: Interview
    page.keyboard.press("Enter")
    expect(row.locator("select")).to_have_value("INTERVIEW")
    rec.hold(700)
    rec.click(row.get_by_role("button", name="Save"))
    rec.hold(2400, "An interview! The funnel updates right away.")

    rec.click(nav.get_by_role("link", name="Network"))
    rec.still("05_network.png")
    rec.hold(3200, "Network: people you know at companies that are hiring")

    rec.click(nav.get_by_role("link", name="Skill gaps"))
    rec.still("06_skill_gaps.png")
    rec.hold(3200, "Skill gaps: what to learn next, from the jobs just out of reach")
    return rec


def serve_in_background() -> uvicorn.Server:
    server = uvicorn.Server(
        uvicorn.Config(create_demo_app(seed()), host=HOST, port=PORT, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        if not thread.is_alive():
            raise SystemExit(f"Could not start the demo dashboard on port {PORT}. Is it in use?")
        time.sleep(0.1)
    return server


def main() -> None:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    server = serve_in_background()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT})
        rec = record(page)
        browser.close()
    server.should_exit = True
    rec.save(DOCS_DIR / "demo.gif")


if __name__ == "__main__":
    main()
