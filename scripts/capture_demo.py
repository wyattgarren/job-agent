"""Capture dashboard screenshots against the seeded demo DB and stitch
them into docs/demo.gif. Run dev_seed.py and start `job_agent dashboard`
first. Not part of the installed package -- a standalone dev utility.
Needs the dev extra (`pip install -e ".[dev]"`) for Playwright, plus
`playwright install chromium`.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

BASE_URL = "http://127.0.0.1:8732"
DOCS_DIR = Path(__file__).parent.parent / "docs"
SCREENSHOTS_DIR = DOCS_DIR / "screenshots"

STEPS = [
    ("01_queue.png", "/queue"),
    ("02_job_detail_review.png", "/jobs/1"),
    ("03_job_detail_needs_human.png", "/jobs/3"),
    ("04_job_detail_applied.png", "/jobs/4"),
]


def _trim_bottom_whitespace(img: Image.Image, padding: int = 24) -> Image.Image:
    gray = img.convert("L")
    width, height = gray.size
    last_content_row = 0
    for y in range(height - 1, -1, -1):
        row = gray.crop((0, y, width, y + 1))
        if row.getextrema()[0] < 250:  # any non-near-white pixel in this row
            last_content_row = y
            break
    bottom = min(height, last_content_row + padding)
    return img.crop((0, 0, width, bottom))


def capture() -> list[Path]:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    paths = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        for filename, route in STEPS:
            page.goto(f"{BASE_URL}{route}", wait_until="networkidle", timeout=30000)
            out_path = SCREENSHOTS_DIR / filename
            page.screenshot(path=str(out_path), full_page=True)
            trimmed = _trim_bottom_whitespace(Image.open(out_path))
            trimmed.save(out_path)
            paths.append(out_path)
            print("captured", out_path)
        browser.close()
    return paths


def make_gif(paths: list[Path], out_path: Path, frame_ms: int = 2500) -> None:
    images = [Image.open(p).convert("RGB") for p in paths]
    max_width = max(im.width for im in images)
    max_height = max(im.height for im in images)

    padded = []
    for im in images:
        canvas = Image.new("RGB", (max_width, max_height), color=(255, 255, 255))
        canvas.paste(im, (0, 0))
        padded.append(canvas)

    # Downscale for a reasonable GIF file size.
    scale = min(1.0, 900 / max_width)
    size = (int(max_width * scale), int(max_height * scale))
    padded = [im.resize(size) for im in padded]

    padded[0].save(
        out_path,
        save_all=True,
        append_images=padded[1:],
        duration=frame_ms,
        loop=0,
    )
    print("wrote", out_path)


if __name__ == "__main__":
    paths = capture()
    make_gif(paths, DOCS_DIR / "demo.gif")
