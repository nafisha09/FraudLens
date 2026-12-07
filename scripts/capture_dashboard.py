from pathlib import Path
from playwright.sync_api import sync_playwright
from datetime import datetime
import shutil
import json
import time

# ==============================
# Configuration
# ==============================

URL = "http://localhost:8501"
ROOT = Path(__file__).resolve().parents[1]

TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
OUTPUT = ROOT / f"dashboard_screenshots_{TIMESTAMP}"
OUTPUT.mkdir(exist_ok=True)

PAGES = [
    "Overview",
    "Pattern Explorer",
    "Performance",
    "Correctness",
    "SQL vs Cypher",
]

report = []


# ==============================
# Helper functions
# ==============================

def wait_for_page(page):
    page.wait_for_selector(
        '[data-testid="stAppViewContainer"]',
        timeout=60000
    )

    # Allow Streamlit components and charts to render
    page.wait_for_timeout(3000)


def capture(page, name):
    filename = OUTPUT / f"{name}.png"

    wait_for_page(page)

    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(1000)

    page.screenshot(
        path=str(filename),
        full_page=True,
        animations="disabled"
    )

    print(f"[CAPTURED] {filename.name}")


def navigate(page, name):
    candidates = [
        page.get_by_role("tab", name=name, exact=True),
        page.get_by_role("radio", name=name, exact=True),
        page.get_by_role("button", name=name, exact=True),
        page.get_by_role("link", name=name, exact=True),
        page.get_by_text(name, exact=True),
        page.get_by_role("tab", name=name),
        page.get_by_role("radio", name=name),
        page.get_by_role("button", name=name),
    ]

    for locator in candidates:
        try:
            for index in range(locator.count()):
                element = locator.nth(index)

                if element.is_visible():
                    element.click(timeout=3000)
                    wait_for_page(page)
                    return True

        except Exception:
            continue

    return False


# ==============================
# Launch existing Google Chrome
# ==============================

with sync_playwright() as p:

    browser = p.chromium.launch(
        channel="chrome",
        headless=True
    )

    page = browser.new_page(
        viewport={
            "width": 1920,
            "height": 1080
        },
        device_scale_factor=1
    )

    print("=" * 60)
    print("FRAUDLENS DASHBOARD SCREENSHOT CAPTURE")
    print("=" * 60)

    print("\nOpening application...")

    page.goto(
        URL,
        wait_until="domcontentloaded",
        timeout=60000
    )

    wait_for_page(page)

    # Initial dashboard screenshot
    capture(page, "00_initial_dashboard")

    # Capture all five pages
    for index, name in enumerate(PAGES, start=1):

        print(f"\nOpening {name}...")

        safe_name = (
            name.lower()
            .replace(" ", "_")
            .replace("/", "_")
        )

        try:
            if navigate(page, name):

                capture(
                    page,
                    f"{index:02d}_{safe_name}"
                )

                report.append({
                    "page": name,
                    "status": "captured"
                })

            else:

                print(f"[WARNING] Navigation not found: {name}")

                report.append({
                    "page": name,
                    "status": "navigation_not_found"
                })

        except Exception as error:

            print(f"[ERROR] {name}: {error}")

            report.append({
                "page": name,
                "status": "failed",
                "error": str(error)
            })

    # ==============================
    # Responsive layout screenshots
    # ==============================

    print("\nCapturing responsive layouts...")

    if navigate(page, "Overview"):

        # Laptop
        page.set_viewport_size({
            "width": 1366,
            "height": 768
        })

        capture(page, "06_laptop_view")

        # Tablet
        page.set_viewport_size({
            "width": 768,
            "height": 1024
        })

        capture(page, "07_tablet_view")

        # Mobile
        page.set_viewport_size({
            "width": 390,
            "height": 844
        })

        capture(page, "08_mobile_view")

    else:
        print("[WARNING] Could not return to Overview.")

    browser.close()


# ==============================
# Save capture report
# ==============================

report_path = OUTPUT / "capture_report.json"

with report_path.open("w", encoding="utf-8") as f:
    json.dump(report, f, indent=2)


# ==============================
# Create ZIP archive
# ==============================

zip_path = shutil.make_archive(
    str(OUTPUT),
    "zip",
    root_dir=OUTPUT
)

successful = sum(
    item["status"] == "captured"
    for item in report
)

print("\n" + "=" * 60)
print("SCREENSHOT CAPTURE COMPLETED")
print("=" * 60)

print(f"Pages captured: {successful}/{len(PAGES)}")
print(f"Screenshots:    {OUTPUT}")
print(f"ZIP file:       {zip_path}")

print("\nUpload the generated ZIP file to ChatGPT.")
