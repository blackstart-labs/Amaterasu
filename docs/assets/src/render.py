"""Render the README banner, GitHub social preview and default video cover from banner.html.

The page uses the dark-side tokens of web/ui/src/styles/tokens.css and the
Mona Sans file from web/ui/node_modules, so run `npm ci` in web/ui first.

    python docs/assets/src/render.py [banner|social|cover]      (needs: pip install playwright; playwright install chromium)

Writes docs/assets/blackflare-github-banner.png (3200x1200, transparent
rounded corners), docs/assets/blackflare-social-preview.png (1280x640) and
web/static/images/amaterasu-cover.jpg (1600x900).
Upload the social preview in GitHub: Settings > General > Social preview.
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
OUT = HERE.parent
JOBS = [  # name, width, height, scale, transparent corners, output file
    ("banner", 1600, 600, 2, True, "blackflare-github-banner.png"),
    ("social", 1280, 640, 1, False, "blackflare-social-preview.png"),
    ("cover", 1600, 900, 1, False, "../../web/static/images/amaterasu-cover.jpg"),
]

with sync_playwright() as p:
    browser = p.chromium.launch(args=["--allow-file-access-from-files"])
    for name, w, h, scale, transparent, out in JOBS:
        if sys.argv[1:] and name not in sys.argv[1:]:
            continue
        page = browser.new_page(viewport={"width": w, "height": h}, device_scale_factor=scale)
        page.goto((HERE / "banner.html").as_uri() + "#" + name)
        page.evaluate("document.fonts.ready")
        if not page.evaluate("document.fonts.check('500 40px \"Mona Sans Variable\"')"):
            raise SystemExit("Mona Sans did not load: run `npm ci` in web/ui first.")
        page.locator(".frame").screenshot(
            path=str(OUT / out), omit_background=transparent,
            quality=92 if out.endswith(".jpg") else None,
        )
        print("wrote", out)
        page.close()
    browser.close()
