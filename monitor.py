import os
import re
import smtplib
import sys
from email.message import EmailMessage
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

URL = "https://usa.hyrox.com/tickets/6ae9ed7c0d921b7c5db5a99b"
TO_EMAIL = os.environ.get("ALERT_TO_EMAIL", "jcararas@gmail.com")
STATE_FILE = Path("state.txt")

# Phrases indicating the ticket is NOT currently purchasable
UNAVAILABLE_PATTERNS = re.compile(
    r"\b(sold\s*out|unavailable|waitlist|wait\s*list|coming\s*soon|"
    r"not\s*(currently\s*)?available|sales?\s*ended|closed|off\s*sale|notify\s*me)\b",
    re.IGNORECASE,
)

# Phrases indicating the ticket CAN be purchased
AVAILABLE_PATTERNS = re.compile(
    r"\b(buy(\s*now|\s*tickets?)?|add\s*to\s*cart|select(\s*tickets?)?|"
    r"register(\s*now)?|book(\s*now)?|get\s*tickets?|checkout|available|in\s*stock|on\s*sale)\b",
    re.IGNORECASE,
)

# Exclude other divisions that also contain "women" and "open"
EXCLUDE_PATTERNS = re.compile(r"\b(doubles|relay|pro)\b", re.IGNORECASE)


def send_email(subject: str, body: str) -> None:
    smtp_user = os.environ.get("SMTP_USER")
    smtp_pass = os.environ.get("SMTP_PASS")
    if not smtp_user or not smtp_pass:
        raise RuntimeError("Missing SMTP_USER or SMTP_PASS environment variables.")

    msg = EmailMessage()
    msg["From"] = smtp_user
    msg["To"] = TO_EMAIL
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)
    print(f"Email sent to {TO_EMAIL}: {subject}")


def extract_page_snapshot(url: str) -> tuple[str, list[dict]]:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 900},
            )
            page = context.new_page()
            try:
                page.goto(url, wait_until="networkidle", timeout=30000)
            except PlaywrightTimeoutError:
                # Some ticketing widgets keep background requests open
                page.wait_for_timeout(4000)

            page.wait_for_timeout(2500)
            body_text = page.inner_text("body")
            cards = page.evaluate(
                """() => {
                  const elements = Array.from(
                    document.querySelectorAll('div, li, tr, section, article')
                  );
                  const matches = elements.filter(el => {
                    const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (!text || text.length > 700) return false;
                    const lower = text.toLowerCase();
                    return lower.includes('women') && lower.includes('open');
                  });
                  const innermost = matches.filter(
                    el => !matches.some(other => other !== el && el.contains(other))
                  );
                  return innermost.map(el => ({
                    text: (el.innerText || '').replace(/\\s+/g, ' ').trim(),
                    controls: Array.from(el.querySelectorAll('button, a')).map(c => ({
                      text: (c.innerText || '').replace(/\\s+/g, ' ').trim(),
                      disabled: !!c.disabled || c.getAttribute('aria-disabled') === 'true'
                    }))
                  }));
                }"""
            )
            return body_text, cards
        finally:
            browser.close()


def is_card_available(card: dict) -> bool:
    text = card["text"]
    if EXCLUDE_PATTERNS.search(text):
        return False

    controls = card.get("controls", [])
    has_enabled_action = any(
        (not c["disabled"])
        and (
            c["text"].strip() == "+"
            or bool(AVAILABLE_PATTERNS.search(c["text"]))
        )
        and not bool(UNAVAILABLE_PATTERNS.search(c["text"]))
        for c in controls
    )

    if UNAVAILABLE_PATTERNS.search(text) and not has_enabled_action:
        return False

    if has_enabled_action:
        return True

    return bool(AVAILABLE_PATTERNS.search(text)) and not bool(
        UNAVAILABLE_PATTERNS.search(text)
    )


def main() -> int:
    debug = "--debug" in sys.argv or os.environ.get("DEBUG") == "1"
    test_email = "--test-email" in sys.argv or os.environ.get("TEST_EMAIL") == "1"

    if test_email:
        send_email(
            subject="[TEST] HYROX ticket alert bot is working",
            body=f"Test alert successful. Monitoring:\n{URL}",
        )
        return 0

    body_text, cards = extract_page_snapshot(URL)
    lower_body = body_text.lower()

    if (
        len(body_text.strip()) < 50
        or "just a moment" in lower_body
        or "access denied" in lower_body
    ):
        print("Page appears empty or blocked by bot protection. Skipping alert.")
        if debug:
            print("--- BODY SAMPLE ---")
            print(body_text[:1500])
        return 1

    if debug:
        print(f"Found {len(cards)} card(s) mentioning both 'women' and 'open':")
        for i, card in enumerate(cards, 1):
            print(f"\n{i}")
            print(f"    Controls: {card['controls']}")
            print(f"    Detected available: {is_card_available(card)}")

        if not cards:
            print("\nNo combined 'women'+'open' card matched. Lines containing 'women':")
            for line in body_text.splitlines():
                if "women" in line.lower():
                    print("  ", line.strip())

    available_cards = [c for c in cards if is_card_available(c)]
    prev_state = STATE_FILE.read_text().strip() if STATE_FILE.exists() else "unavailable"
    new_state = "available" if available_cards else "unavailable"

    if new_state == "available" and prev_state != "available":
        details = "\n\n".join(f"- {c['text']}" for c in available_cards[:5])
        send_email(
            subject="HYROX Ticket Alert: Women Open Ticket Available!",
            body=(
                "A Women Open (solo/single) ticket appears to be on sale and available:\n\n"
                f"{details}\n\n"
                f"Buy link:\n{URL}\n\n"
                "Note: Automated text match — confirm the category before checkout."
            ),
        )
        STATE_FILE.write_text("available")
    elif new_state == "unavailable" and prev_state != "unavailable":
        STATE_FILE.write_text("unavailable")
        print("Tickets no longer appear available. Reset state to 'unavailable'.")
    else:
        print(f"No state change (current state: {new_state}).")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
