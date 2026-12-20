"""Take screenshots of the running app (used by .github/workflows/screenshots.yml).

Assumes: server on http://127.0.0.1:8000, `seed_demo --password Demo-pass-2026` run on an empty database.
"""

import email
import re
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from printing.sample_pdf import numbered_pdf  # noqa: E402  (no Django needed)

BASE = "http://127.0.0.1:8000"
GATEWAY = "http://127.0.0.1:8001"
PASSWORD = "Demo-pass-2026"
OUTBOX = Path(__file__).resolve().parents[2] / "outbox"  # emails saved by the server (no SMTP in CI)
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "screenshots")
OUT.mkdir(parents=True, exist_ok=True)


def pdf(path, pages=6, title="Thesis chapter"):
    """A PDF with visible page numbers, so previews show something."""
    Path(path).write_bytes(numbered_pdf(pages, title=title))


def shoot(page, name, url=None):
    if url:
        page.goto(BASE + url)
    page.wait_for_load_state("networkidle")
    page.screenshot(path=str(OUT / f"{name}.png"), full_page=True)
    print("saved", name)


def printers_report_ready():
    """Stand in for the printer hub (not started here): switched-on printers report AVAILABLE.

    Chapify takes no payment for a printer that is offline or reports a problem, and no
    station is running yet in this part of the run. Queued jobs are printed later by the
    real print station started in the workflow.
    """
    code = (
        "from printing.models import Printer; "
        "print(Printer.objects.filter(is_on=True, station_key_hash='').update(printer_status='AVAILABLE', reported_status='AVAILABLE'))"
    )
    subprocess.run([sys.executable, "manage.py", "shell", "-c", code], check=True, cwd=Path(__file__).resolve().parents[2])


def login_code(since):
    """The newest login code emailed after ``since`` (read from the server's outbox folder)."""
    for _ in range(50):
        files = sorted((path for path in OUTBOX.glob("*.eml") if path.stat().st_mtime >= since), key=lambda p: p.stat().st_mtime)
        for path in reversed(files):
            subject = email.message_from_bytes(path.read_bytes())["Subject"] or ""
            match = re.search(r"login code: (\d{6})", subject)
            if match:
                return match.group(1)
        time.sleep(0.2)
    raise RuntimeError("No login code arrived in " + str(OUTBOX))


def login(page, username, shot=None):
    """Two-factor login: password, then the 6-digit code from the email."""
    page.goto(BASE + "/login/")
    page.fill("#id_username", username)
    page.fill("#id_password", PASSWORD)
    since = time.time() - 1
    page.press("#id_password", "Enter")
    page.wait_for_selector("#id_code")
    if shot:
        shoot(page, shot)
    page.fill("#id_code", login_code(since))
    page.press("#id_code", "Enter")
    page.wait_for_load_state("networkidle")


def pay_with_card(page, number):
    """Fill in the card form on the Chapify Pay checkout page and pay."""
    assert page.url.startswith(GATEWAY), page.url
    page.fill("#id_name", "Demo Student")
    page.fill("#id_number", number)
    page.fill("#id_expiry", "12/30")
    page.fill("#id_cvc", "123")
    page.click("button.pay-button")
    page.wait_for_load_state("networkidle")


def run(browser, prefix, viewport):
    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    errors = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)

    if prefix == "desktop-":
        # Every printer starts switched off: the administrator switches them on first.
        login(page, "demo_admin")
        page.goto(BASE + "/admin-printers/")
        page.click("text=Switch all on")
        page.wait_for_load_state("networkidle")
        context.clear_cookies()
        printers_report_ready()

    shoot(page, f"{prefix}01-login", "/login/")
    shoot(page, f"{prefix}02-register", "/register/")

    login(page, "demo_student", shot=f"{prefix}01b-login-code")
    shoot(page, f"{prefix}03-user-home")
    shoot(page, f"{prefix}04-history", "/history/")
    shoot(page, f"{prefix}05-request-completed", "/status/1/")
    shoot(page, f"{prefix}06-request-queued", "/status/3/")
    shoot(page, f"{prefix}06b-request-digital-copy", "/status/7/")
    shoot(page, f"{prefix}06c-scan-start", "/scan/")
    shoot(page, f"{prefix}07-help", "/help/")
    shoot(page, f"{prefix}08-account", "/account/")

    page.goto(BASE + "/upload/")
    shoot(page, f"{prefix}09-upload")
    pdf("/tmp/thesis_chapter.pdf")
    page.set_input_files("input[type=file]", "/tmp/thesis_chapter.pdf")
    page.wait_for_selector("[data-upload-preview]:not([hidden])")
    page.wait_for_timeout(1500)  # let the browser's PDF viewer draw the pages
    shoot(page, f"{prefix}10-upload-preview")
    page.click("main button[type=submit]")
    page.wait_for_load_state("networkidle")
    if prefix == "desktop-":
        page.check("input[name=color_mode][value=COLOR]", force=True)
        page.check("input[name=page_choice][value=CUSTOM]", force=True)
        page.fill("input[name=page_range]", "1-3, 5")
    page.wait_for_timeout(1500)
    shoot(page, f"{prefix}11-settings")
    page.click("main button[type=submit]")
    page.wait_for_load_state("networkidle")
    shoot(page, f"{prefix}12-payment")
    page.click("main form button[type=submit]")
    page.wait_for_load_state("networkidle")
    shoot(page, f"{prefix}13-gateway")
    pay_with_card(page, "4242 4242 4242 4242")
    shoot(page, f"{prefix}14-after-payment")
    if prefix == "desktop-":
        # Request 5 (seed data) is waiting for payment: pay it with a card that is declined.
        page.goto(BASE + "/payment/5/")
        page.click("main form button[type=submit]")
        page.wait_for_load_state("networkidle")
        pay_with_card(page, "4000 0000 0000 9995")
        shoot(page, f"{prefix}16-gateway-declined")
        page.click("a.pay-button")
        page.wait_for_load_state("networkidle")
        shoot(page, f"{prefix}17-after-decline")
    shoot(page, f"{prefix}15-404", "/no-such-page/")
    context.clear_cookies()

    login(page, "demo_admin")
    shoot(page, f"{prefix}20-admin-overview")
    shoot(page, f"{prefix}21-admin-requests", "/admin-requests/")
    shoot(page, f"{prefix}21b-admin-request-details", "/admin-requests/2/")
    shoot(page, f"{prefix}22-admin-users", "/admin-users/")
    shoot(page, f"{prefix}22b-admin-organisations", "/admin-organisations/")
    shoot(page, f"{prefix}23-admin-payments", "/admin-transactions/")
    shoot(page, f"{prefix}24-admin-printers", "/admin-printers/")
    shoot(page, f"{prefix}25-admin-audit", "/admin-audit/")
    shoot(page, f"{prefix}26-admin-reports", "/admin-report/")
    shoot(page, f"{prefix}27-django-admin", "/admin/printing/printrequest/")
    page.goto(BASE + "/api/docs/")
    page.wait_for_selector(".swagger-ui .info", timeout=15000)
    shoot(page, f"{prefix}28-api-docs")

    if errors:
        print("CONSOLE ERRORS:", *errors, sep="\n  ")
    context.close()
    return [e for e in errors if "Content Security Policy" in e]


def station_setup(browser):
    """Connect Library Printer 1 to a print station through the admin UI; save the key."""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    login(page, "demo_admin")
    page.goto(BASE + "/admin-printers/")
    row = page.locator("tr", has_text="Library Printer 1")
    row.get_by_role("button", name="Connect a print station").click()
    page.wait_for_load_state("networkidle")
    shoot(page, "desktop-30-station-key")
    key = page.locator("code.secret").inner_text().strip()
    Path("station.key").write_text(key)
    context.close()


def scan_request(browser):
    """A student asks to scan at Library Printer 1 (its station is running)."""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    login(page, "demo_student")
    shoot(page, "desktop-50-scan-start", "/scan/")
    value = page.locator("select[name=printer] option", has_text="Library Printer 1").get_attribute("value")
    page.select_option("select[name=printer]", value)
    page.click("main form button[type=submit]")
    page.wait_for_load_state("networkidle")
    shoot(page, "desktop-51-scan-waiting")
    Path("scan.url").write_text(page.url)
    pdf("scan_sample.pdf", pages=4, title="Lab report (scanned)")
    context.close()


def scan_result(browser):
    """The station has scanned the paper: choose copies and a digital copy, pay."""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    login(page, "demo_student")
    page.goto(Path("scan.url").read_text())
    page.wait_for_load_state("networkidle")
    page.check("input[name=output][value=PRINT_AND_DIGITAL]", force=True)
    page.check("input[name=page_choice][value=CUSTOM]", force=True)
    page.fill("input[name=page_range]", "1-2")
    page.fill("input[name=copies]", "2")
    page.wait_for_timeout(1500)
    shoot(page, "desktop-53-scan-settings")
    page.click("main button[type=submit]")
    page.wait_for_load_state("networkidle")
    shoot(page, "desktop-54-scan-payment")
    page.click("main form button[type=submit]")
    page.wait_for_load_state("networkidle")
    shoot(page, "desktop-55-gateway-line-items")
    pay_with_card(page, "4242 4242 4242 4242")
    shoot(page, "desktop-56-scan-paid")
    context.close()


def station_result(browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    login(page, "demo_admin")
    shoot(page, "desktop-33-printers-with-station", "/admin-printers/")
    shoot(page, "desktop-34-overview-with-station", "/admin-dashboard/")
    shoot(page, "desktop-35-audit-with-station", "/admin-audit/?status=PRINT_STATION")
    shoot(page, "desktop-36-admin-payments", "/admin-transactions/")

    # The gateway's own merchant dashboard (separate application and login).
    page.goto(GATEWAY + "/dashboard/login/")
    page.fill("#id_username", "gateway_admin")
    page.fill("#id_password", PASSWORD)
    page.press("#id_password", "Enter")
    page.wait_for_load_state("networkidle")
    page.goto(GATEWAY + "/dashboard/checkout/checkoutsession/")
    shoot(page, "desktop-40-gateway-sessions")
    page.goto(GATEWAY + "/dashboard/checkout/webhookevent/")
    shoot(page, "desktop-41-gateway-webhooks")
    page.goto(GATEWAY + "/")
    shoot(page, "desktop-42-gateway-home")
    context.close()


MODE = sys.argv[2] if len(sys.argv) > 2 else "pages"

with sync_playwright() as p:
    # The full Chromium (new headless mode) includes the built-in PDF viewer used by the previews.
    try:
        browser = p.chromium.launch(channel="chromium")
    except Exception as error:  # older Playwright: headless shell only (no PDF viewer)
        print("Full Chromium not available, previews may be blank:", error)
        browser = p.chromium.launch()
    violations = []
    if MODE == "pages":
        violations = run(browser, "desktop-", {"width": 1440, "height": 900})
        violations += run(browser, "mobile-", {"width": 390, "height": 844})
    elif MODE == "station-setup":
        station_setup(browser)
    elif MODE == "station-result":
        station_result(browser)
    elif MODE == "scan-request":
        scan_request(browser)
    elif MODE == "scan-result":
        scan_result(browser)
    browser.close()

if violations:
    sys.exit("Content-Security-Policy violations found (see console errors above).")
