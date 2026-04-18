#!/usr/bin/env python3
"""
Strava OOCL Logger
==================
Fetches Strava activities and logs them to a Microsoft Form.

Commands:
  auth     - Set up Strava OAuth authentication (first-time setup)
  fetch    - Fetch activities from Strava and export to CSV for review
  submit   - Submit activities to Microsoft Form (from CSV)
  run      - Full pipeline: fetch + export CSV + submit

Setup:
  1. Create a Strava API app at https://www.strava.com/settings/api
     - Set "Authorization Callback Domain" to: localhost
  2. Copy .env.example to .env and fill in STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET
  3. Run:  python strava-oocl-logger.py auth
  4. Run:  python strava-oocl-logger.py fetch   (review the CSV)
  5. Run:  python strava-oocl-logger.py submit  (log to MS Form)
"""

import os
import sys
import csv
import json
import time
import logging
import argparse
import webbrowser
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import requests as http_requests
from dotenv import load_dotenv
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
load_dotenv()

STRAVA_CLIENT_ID = os.getenv("STRAVA_CLIENT_ID")
STRAVA_CLIENT_SECRET = os.getenv("STRAVA_CLIENT_SECRET")
STRAVA_REFRESH_TOKEN = os.getenv("STRAVA_REFRESH_TOKEN")

FORM_URL = (
    "https://forms.office.com/pages/responsepage.aspx?"
    "id=zLRReFwsn0WW2RZzHWtMpAG3hh-6RVdAhicgfCO7NjFUMTU4RVVKRVM0WE5HUDQ5U01VTFVIOFhSSC4u"
    "&route=shorturl"
)

BUSINESS_UNIT = "ISD"
GROUP_NAME = "Crampions 🏆"

# Only fetch activities on or after this date
START_DATE = datetime(2025, 8, 14, tzinfo=timezone.utc)

# File paths (next to this script)
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SUBMITTED_FILE = os.path.join(SCRIPT_DIR, "submitted_activities.json")
CSV_FILE = os.path.join(SCRIPT_DIR, "strava_activities.csv")
TOKEN_FILE = os.path.join(SCRIPT_DIR, "strava_tokens.json")
LOG_FILE = os.path.join(SCRIPT_DIR, "strava_logger.log")

# Strava API endpoints
STRAVA_AUTH_URL = "https://www.strava.com/oauth/authorize"
STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
STRAVA_API_BASE = "https://www.strava.com/api/v3"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 1 – Strava OAuth
# ═══════════════════════════════════════════════════════════════════════════
class _OAuthCallbackHandler(BaseHTTPRequestHandler):
    """Tiny handler that captures the OAuth redirect."""

    auth_code = None

    def do_GET(self):
        query = parse_qs(urlparse(self.path).query)
        if "code" in query:
            _OAuthCallbackHandler.auth_code = query["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<h1>Authorization successful!</h1>"
                b"<p>You can close this tab and return to the terminal.</p>"
            )
        else:
            self.send_response(400)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h1>Authorization failed.</h1>")

    def log_message(self, *_args):
        pass  # silence HTTP noise


def strava_auth():
    """Run interactive OAuth flow, save tokens."""
    if not STRAVA_CLIENT_ID or not STRAVA_CLIENT_SECRET:
        logger.error("Set STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET in .env first.")
        sys.exit(1)

    redirect_uri = "http://localhost:8089/callback"
    url = (
        f"{STRAVA_AUTH_URL}?client_id={STRAVA_CLIENT_ID}"
        f"&response_type=code&redirect_uri={redirect_uri}"
        f"&scope=activity:read_all&approval_prompt=auto"
    )

    logger.info("Opening browser for Strava authorization …")
    logger.info("If the browser doesn't open, visit:\n  %s", url)
    webbrowser.open(url)

    server = HTTPServer(("localhost", 8089), _OAuthCallbackHandler)
    server.handle_request()

    if not _OAuthCallbackHandler.auth_code:
        logger.error("No authorization code received.")
        sys.exit(1)

    resp = http_requests.post(
        STRAVA_TOKEN_URL,
        data={
            "client_id": STRAVA_CLIENT_ID,
            "client_secret": STRAVA_CLIENT_SECRET,
            "code": _OAuthCallbackHandler.auth_code,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    resp.raise_for_status()
    tokens = resp.json()
    _save_tokens(tokens)
    logger.info("Strava tokens saved to %s", TOKEN_FILE)
    logger.info(
        "Tip: add  STRAVA_REFRESH_TOKEN=%s  to your .env as a backup.",
        tokens["refresh_token"],
    )


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 2 – Token Management
# ═══════════════════════════════════════════════════════════════════════════
def _save_tokens(tokens):
    with open(TOKEN_FILE, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "access_token": tokens["access_token"],
                "refresh_token": tokens["refresh_token"],
                "expires_at": tokens["expires_at"],
            },
            fh,
            indent=2,
        )


def _load_tokens():
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    return None


def _get_access_token():
    """Return a valid access token, refreshing if expired."""
    tokens = _load_tokens()
    refresh_token = None

    if tokens:
        refresh_token = tokens.get("refresh_token")
        if tokens.get("expires_at", 0) > time.time():
            return tokens["access_token"]

    if not refresh_token:
        refresh_token = STRAVA_REFRESH_TOKEN

    if not refresh_token:
        logger.error("No refresh token. Run the 'auth' command first.")
        sys.exit(1)

    logger.info("Refreshing Strava access token …")
    resp = http_requests.post(
        STRAVA_TOKEN_URL,
        data={
            "client_id": STRAVA_CLIENT_ID,
            "client_secret": STRAVA_CLIENT_SECRET,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    resp.raise_for_status()
    new_tokens = resp.json()
    _save_tokens(new_tokens)
    return new_tokens["access_token"]


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 3 – Fetch Strava Activities
# ═══════════════════════════════════════════════════════════════════════════
def fetch_strava_activities():
    """Return raw activity dicts from Strava (after the last submitted activity, or START_DATE)."""
    access_token = _get_access_token()
    headers = {"Authorization": f"Bearer {access_token}"}

    # Use the last submitted activity's epoch if available, else fall back to START_DATE
    _, last_epoch = _load_submitted()
    if last_epoch:
        after_epoch = last_epoch
        logger.info(
            "Resuming from last submitted activity (epoch %d = %s) …",
            last_epoch,
            datetime.fromtimestamp(last_epoch, tz=timezone.utc).strftime("%Y-%m-%d"),
        )
    else:
        after_epoch = int(START_DATE.timestamp())
        logger.info("No prior submissions found – fetching from %s …", START_DATE.date())

    all_activities = []
    page = 1

    while True:
        logger.info("Fetching activities – page %d …", page)
        resp = http_requests.get(
            f"{STRAVA_API_BASE}/athlete/activities",
            headers=headers,
            params={"after": after_epoch, "per_page": 200, "page": page},
            timeout=30,
        )

        if resp.status_code == 429:
            wait = int(resp.headers.get("Retry-After", 60))
            logger.warning("Rate-limited – waiting %ds …", wait)
            time.sleep(wait)
            continue

        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break

        all_activities.extend(batch)
        page += 1
        time.sleep(1)  # be kind to the API

    logger.info("Fetched %d activities from Strava.", len(all_activities))
    return all_activities


def _transform(activity):
    """Map a raw Strava activity to the fields we need."""
    start = datetime.fromisoformat(activity["start_date"].replace("Z", "+00:00"))
    distance_km = round(activity["distance"] / 1000, 2)
    secs = activity.get("moving_time", 0)
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)

    return {
        "activity_id": activity["id"],
        "activity_name": activity.get("name", ""),
        "activity_type": activity.get("type", ""),
        "date": start.strftime("%m/%d/%Y"),
        "distance_km": distance_km,
        "duration": f"{h:02d}:{m:02d}:{s:02d}",
        "link": f"https://www.strava.com/activities/{activity['id']}",
        "business_unit": BUSINESS_UNIT,
        "group_name": GROUP_NAME,
    }


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 4 – CSV Export
# ═══════════════════════════════════════════════════════════════════════════
CSV_FIELDS = [
    "activity_id",
    "activity_name",
    "activity_type",
    "date",
    "distance_km",
    "duration",
    "link",
    "business_unit",
    "group_name",
]


def export_csv(activities):
    """Write transformed activities to CSV_FILE."""
    if not activities:
        logger.info("No activities to export.")
        return
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(activities)
    logger.info("Exported %d activities → %s", len(activities), CSV_FILE)


def load_csv():
    """Read activities back from CSV_FILE."""
    if not os.path.exists(CSV_FILE):
        logger.error("%s not found. Run 'fetch' first.", CSV_FILE)
        sys.exit(1)
    with open(CSV_FILE, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        r["activity_id"] = int(r["activity_id"])
        r["distance_km"] = float(r["distance_km"])
    return rows


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 5 – Deduplication
# ═══════════════════════════════════════════════════════════════════════════
def _load_submitted():
    """
    Returns (ids: set, last_epoch: int|None).
    Supports both the legacy flat-list format and the current dict format.
    """
    if not os.path.exists(SUBMITTED_FILE):
        return set(), None
    with open(SUBMITTED_FILE, encoding="utf-8") as fh:
        data = json.load(fh)
    # Legacy format: plain list of IDs
    if isinstance(data, list):
        return set(data), None
    # Current format: {"ids": [...], "last_epoch": ...}
    return set(data.get("ids", [])), data.get("last_epoch")


def _save_submitted(ids, last_epoch=None):
    """
    Persist submitted IDs and (optionally) the epoch of the latest submitted activity.
    Always keeps the highest epoch seen so far.
    """
    _, existing_epoch = _load_submitted()
    # Never overwrite a higher epoch with a lower one
    if existing_epoch and (last_epoch is None or existing_epoch > last_epoch):
        last_epoch = existing_epoch
    payload = {"ids": sorted(ids), "last_epoch": last_epoch}
    with open(SUBMITTED_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 6 – Microsoft Forms Submission (Selenium)
# ═══════════════════════════════════════════════════════════════════════════

# Keywords used to match each question title on the form.
# Adjust these if the actual form titles differ.
FIELD_KEYWORDS = {
    "business unit": "business_unit",
    "group name": "group_name",
    "date": "date",
    "distance": "distance_km",
    "duration": "duration",
    "strava": "link",
    "activity link": "link",
    "link": "link",
}


def submit_to_form(activities, *, headless=False):
    """Open the MS Form in Chrome and submit each activity."""
    if not activities:
        logger.info("No activities to submit.")
        return

    submitted, _ = _load_submitted()
    pending = [a for a in activities if a["activity_id"] not in submitted]

    if not pending:
        logger.info("All activities have already been submitted.")
        return

    logger.info("Submitting %d activities to Microsoft Form …", len(pending))

    options = webdriver.ChromeOptions()
    options.add_argument("--start-maximized")
    if headless:
        options.add_argument("--headless=new")

    driver = webdriver.Chrome(options=options)
    wait = WebDriverWait(driver, 30)

    try:
        for idx, activity in enumerate(pending, 1):
            logger.info(
                "[%d/%d] Activity %s  |  %s  |  %s km  |  %s",
                idx,
                len(pending),
                activity["activity_id"],
                activity["date"],
                activity["distance_km"],
                activity["duration"],
            )
            try:
                _submit_one(driver, wait, activity, first=(idx == 1))
                submitted.add(activity["activity_id"])
                # Convert activity date (MM/DD/YYYY) to epoch for resume tracking
                act_epoch = int(
                    datetime.strptime(activity["date"], "%m/%d/%Y")
                    .replace(tzinfo=timezone.utc)
                    .timestamp()
                )
                _save_submitted(submitted, last_epoch=act_epoch)
                logger.info("  ✓ Submitted successfully.")
                time.sleep(2)
            except Exception:
                logger.exception(
                    "  ✗ Failed to submit activity %s", activity["activity_id"]
                )
                ss = os.path.join(
                    SCRIPT_DIR, f"error_{activity['activity_id']}.png"
                )
                driver.save_screenshot(ss)
                logger.error("  Screenshot saved → %s", ss)
                # reload form and continue
                driver.get(FORM_URL)
                time.sleep(4)
    finally:
        driver.quit()

    logger.info(
        "Done. %d submitted this run, %d total on record.",
        len(pending) - len([a for a in pending if a["activity_id"] not in submitted]),
        len(submitted),
    )


def _submit_one(driver, wait, activity, *, first=False):
    """Fill out and submit the form for one activity."""
    if first:
        driver.get(FORM_URL)

    # Wait for form questions to render
    time.sleep(4)
    try:
        wait.until(EC.presence_of_element_located(
            (By.CSS_SELECTOR, "[data-automation-id='questionItem']")
        ))
    except TimeoutException:
        wait.until(EC.presence_of_element_located(
            (By.CSS_SELECTOR, ".office-form-question")
        ))

    questions = driver.find_elements(
        By.CSS_SELECTOR, "[data-automation-id='questionItem']"
    )
    if not questions:
        questions = driver.find_elements(By.CSS_SELECTOR, ".office-form-question")
    logger.info("  Found %d question(s) on the form.", len(questions))

    for question in questions:
        # Get the question title
        title = ""
        for sel in [
            "[data-automation-id='questionTitle']",
            ".text-format-content",
            "span[class*='title']",
            "div[class*='title']",
        ]:
            try:
                title = question.find_element(By.CSS_SELECTOR, sel).text.strip().lower()
                if title:
                    break
            except NoSuchElementException:
                continue

        if not title:
            continue

        # Determine which value to fill based on keyword match
        value = None
        for keyword, field_key in FIELD_KEYWORDS.items():
            if keyword in title:
                value = str(activity[field_key])
                break

        if value is None:
            logger.debug("  Skipping unmatched question: '%s'", title)
            continue

        logger.info("  Filling '%s' with '%s'", title, value)
        filled = _fill_field(driver, question, value)
        if not filled:
            logger.warning("  Could not fill question: '%s'", title)

    # Click Submit — use JS click to avoid interception
    try:
        submit_btn = wait.until(EC.presence_of_element_located((
            By.XPATH,
            "//button[@data-automation-id='submitButton']"
            " | //button[normalize-space(text())='Submit']"
            " | //button[@title='Submit']"
        )))
        driver.execute_script("arguments[0].scrollIntoView(true);", submit_btn)
        time.sleep(0.5)
        driver.execute_script("arguments[0].click();", submit_btn)
    except TimeoutException:
        logger.error("  Could not find Submit button.")
        raise

    time.sleep(4)

    # Click "Submit another response" link
    submitted_another = False
    for _ in range(5):
        try:
            another = driver.find_element(
                By.XPATH,
                "//*[contains("
                "translate(normalize-space(.), "
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), "
                "'submit another')]"
            )
            driver.execute_script("arguments[0].scrollIntoView(true);", another)
            driver.execute_script("arguments[0].click();", another)
            submitted_another = True
            time.sleep(3)
            break
        except NoSuchElementException:
            time.sleep(1)

    if not submitted_another:
        logger.warning("  'Submit another response' not found – reloading form.")
        driver.get(FORM_URL)
        time.sleep(4)


def _fill_field(driver, question, value):
    """Try several strategies to fill a form field. Returns True on success."""

    # Strategy 1 – MS Forms dropdown (button that opens a listbox)
    # Must be tried BEFORE plain input because some dropdowns also contain hidden inputs
    try:
        dropdown_btn = question.find_element(
            By.CSS_SELECTOR,
            "[data-automation-id='dropdownButton'], "
            "button[aria-haspopup='listbox'], "
            "div[aria-haspopup='listbox'], "
            "[role='combobox']",
        )
        driver.execute_script("arguments[0].scrollIntoView(true);", dropdown_btn)
        time.sleep(0.3)
        driver.execute_script("arguments[0].click();", dropdown_btn)
        time.sleep(1)
        # Options render in the document root, not inside the question
        opts = driver.find_elements(
            By.CSS_SELECTOR,
            "[role='option'], [data-automation-id='dropdownItem'], li[role='option']",
        )
        val_lower = value.strip().lower()
        for opt in opts:
            opt_text = opt.text.strip().lower()
            if val_lower in opt_text or opt_text in val_lower:
                driver.execute_script("arguments[0].click();", opt)
                time.sleep(0.5)
                return True
        # No matching option – close the dropdown and fall through
        driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
        time.sleep(0.3)
    except NoSuchElementException:
        pass

    # Strategy 2 – plain text / URL / number input or textarea
    try:
        inp = question.find_element(
            By.CSS_SELECTOR,
            "input:not([type='radio']):not([type='checkbox']):not([type='hidden']), textarea",
        )
        driver.execute_script("arguments[0].scrollIntoView(true);", inp)
        inp.clear()
        inp.send_keys(value)
        return True
    except NoSuchElementException:
        pass

    # Strategy 3 – radio / checkbox choices
    try:
        choices = question.find_elements(
            By.CSS_SELECTOR,
            "[data-automation-id='choiceItem'], "
            "[role='radio'], "
            "label.office-form-question-choice",
        )
        val_lower = value.strip().lower()
        for choice in choices:
            if val_lower in choice.text.strip().lower():
                driver.execute_script("arguments[0].click();", choice)
                return True
    except NoSuchElementException:
        pass

    # Strategy 4 – native <select>
    try:
        sel_el = question.find_element(By.CSS_SELECTOR, "select")
        from selenium.webdriver.support.ui import Select
        sel = Select(sel_el)
        try:
            sel.select_by_visible_text(value)
        except Exception:
            # partial match fallback
            for opt in sel.options:
                if value.strip().lower() in opt.text.strip().lower():
                    sel.select_by_visible_text(opt.text)
                    break
        return True
    except NoSuchElementException:
        pass

    # Strategy 5 – date input
    try:
        date_inp = question.find_element(
            By.CSS_SELECTOR,
            "input[type='date'], [data-automation-id='dateInput']",
        )
        driver.execute_script("arguments[0].scrollIntoView(true);", date_inp)
        date_inp.clear()
        date_inp.send_keys(value)
        return True
    except NoSuchElementException:
        pass

    return False


# ═══════════════════════════════════════════════════════════════════════════
# SECTION 7 – CLI
# ═══════════════════════════════════════════════════════════════════════════
def main():
    parser = argparse.ArgumentParser(
        description="Strava → OOCL Microsoft Form Logger",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python strava-oocl-logger.py auth\n"
            "  python strava-oocl-logger.py fetch\n"
            "  python strava-oocl-logger.py submit\n"
            "  python strava-oocl-logger.py run\n"
            "  python strava-oocl-logger.py run --dry-run\n"
        ),
    )
    parser.add_argument(
        "command",
        choices=["auth", "fetch", "submit", "run"],
        help="auth | fetch | submit | run",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Chrome without a visible window",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch & export CSV only – skip form submission",
    )
    args = parser.parse_args()

    try:
        if args.command == "auth":
            strava_auth()

        elif args.command == "fetch":
            raw = fetch_strava_activities()
            transformed = [_transform(a) for a in raw]
            export_csv(transformed)
            logger.info("Done. Review %s before running 'submit'.", CSV_FILE)

        elif args.command == "submit":
            activities = load_csv()
            submit_to_form(activities, headless=args.headless)

        elif args.command == "run":
            raw = fetch_strava_activities()
            transformed = [_transform(a) for a in raw]
            export_csv(transformed)
            if args.dry_run:
                logger.info("Dry run – skipping form submission.")
                return
            submit_to_form(transformed, headless=args.headless)

    except KeyboardInterrupt:
        logger.info("\nInterrupted by user.")
        sys.exit(130)
    except http_requests.HTTPError as exc:
        logger.error("HTTP error: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
