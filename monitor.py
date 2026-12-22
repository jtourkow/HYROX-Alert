import os
import re
import smtplib
import sys
import time
from email.message import EmailMessage
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

URL = "https://usa.hyrox.com/tickets/6ae9ed7c0d921b7c5db5a99b"
TO_EMAIL = os.environ.get("ALERT_TO_EMAIL", "jcararas@gmail.com")
STATE_FILE = Path("state.txt")

# Set to True if you also want alerts for $600 fundraising charity tickets
INCLUDE_CHARITY = False

# Matches ticket heading lines like:
#   "HYROX WOMEN | Thursday"
#   "CHARITY: RACE FOR IMPACT | HYROX WOMEN | Thursday"
#   "HYROX ADAPTIVE WOMEN | Thursday" (captured so debug mode proves our parser detects on-sale cards)
ANY_WOMEN_TITLE_RE = re.compile(
    r"^(?:CHARITY\s*:.*?\|\s*)?HYROX\s+(?:ADAPTIVE\s+)?WOMEN\s*(?:\|.*)?$",
    re.IGNORECASE,
)

CHARITY_RE = re.compile(r"\b(charity|race\s+for\s+impact)\b", re.IGNORECASE)
EXCLUDE_RE = re.compile(
    r"\b(adaptive|pro|doubles|relay|spectator|mixed)\b", re.IGNORECASE
)

# Standalone badge lines indicating a ticket cannot be purchased.
# Kept anchored so fine-print prose mentioning "sold out" cannot cause false negatives.
UNAVAILABLE_BADGE_RE = re.compile(
    r"^(unavailable|sold\s*out|waitlist|wait\s*list|coming\s*soon|"
    r"not\s*(currently\s*)?available|sales?\s*ended|closed|off\s*sale)$",
    re.IGNORECASE,
)

PRICE_RE = re.compile(
    r"^\$[\d,]+(?:\.\d{2})?(?:\s*(?:USD|incl\.|plus|\+).*)?$", re.IGNORECASE
)

IGNORED_PREV_LINES = {"read more", "women", "back", "tickets"}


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


def click_step(
    page,
    step_name: str,
    exact_pattern: str,
    loose_pattern: str,
    exclude_pattern: str | None = None,
    allow_disabled_exit: bool = False,
) -> tuple[str, bool]:
    """Wait for and click a filter button (Singles -> Open -> Women)."""
    roles = ["button", "tab", "radio", "option", "link"]
    exact_re = re.compile(exact_pattern, re.IGNORECASE)
    loose_re = re.compile(loose_pattern, re.IGNORECASE)
    exclude_re = re.compile(exclude_pattern, re.IGNORECASE) if exclude_pattern else None

    start = time.monotonic()
    deadline = start + 15.0
    fallback_after = start + 5.0

    def try_locator(loc, label_prefix: str) -> tuple[str, bool] | None:
        count = loc.count()
        for i in range(count):
            el = loc.nth(i)
            try:
                if not el.is_visible():
                    continue
                text = (el.inner_text() or "").replace("\n", " ").strip()
                aria = (el.get_attribute("aria-label") or "").strip()
                combined = f"{text} {aria}".strip()
                if not combined or len(combined) > 80:
                    continue
                if exclude_re and exclude_re.search(combined):
                    continue

                is_disabled = (not el.is_enabled()) or (
                    el.get_attribute("aria-disabled") == "true"
                )
                if is_disabled:
                    if allow_disabled_exit:
                        return (f"{label_prefix}='{combined}' (disabled)", True)
                    continue

                el.scroll_into_view_if_needed()
                el.click()
                page.wait_for_timeout(800)
                return (f"{label_prefix}='{combined}'", False)
            except Exception:
                continue
        return None

    while time.monotonic() < deadline:
        for role in roles:
            hit = try_locator(page.get_by_role(role, name=exact_re), f"role={role}")
            if hit:
                return hit

        hit = try_locator(page.locator("label").filter(has_text=exact_re), "label")
        if hit:
            return hit

        for role in roles:
            hit = try_locator(page.get_by_role(role, name=loose_re), f"role={role}")
            if hit:
                return hit

        if time.monotonic() >= fallback_after:
            hit = try_locator(page.locator("label").filter(has_text=loose_re), "label")
            if hit:
                return hit
            hit = try_locator(page.get_by_text(exact_re), "text")
            if hit:
                return hit
            hit = try_locator(page.get_by_text(loose_re), "text")
            if hit:
                return hit

        page.wait_for_timeout(500)

    raise RuntimeError(f"Could not find clickable element for step '{step_name}'.")


def parse_ticket_cards(body_text: str) -> list[dict]:
    """Parse each Women ticket card from the rendered post-click text."""
    lines = [line.strip() for line in body_text.splitlines() if line.strip()]
    tickets = []

    for i, line in enumerate(lines):
        if not ANY_WOMEN_TITLE_RE.match(line):
            continue

        # Look 1-2 lines above the heading for a status badge, stopping at card boundaries
        prev_badge = None
        for back in (1, 2):
            if i - back < 0:
                break
            candidate = lines[i - back]
            if PRICE_RE.match(candidate) or candidate.lower() in IGNORED_PREV_LINES:
                break
            if UNAVAILABLE_BADGE_RE.match(candidate):
                prev_badge = candidate
                break

        # Scan inside this card until its price line or the next heading
        price = None
        body_badge = None
        for j in range(i + 1, min(len(lines), i + 15)):
            curr = lines[j]
            if ANY_WOMEN_TITLE_RE.match(curr):
                break
            if UNAVAILABLE_BADGE_RE.match(curr) and not body_badge:
                body_badge = curr
            if PRICE_RE.match(curr):
                price = curr
                break

        unavailable_reason = prev_badge or body_badge
        is_charity = bool(CHARITY_RE.search(line))
        is_excluded = bool(EXCLUDE_RE.search(line))
        watched = (not is_excluded) and (INCLUDE_CHARITY or not is_charity)

        tickets.append(
            {
                "title": line,
                "price": price or "unknown price",
                "available": unavailable_reason is None,
                "unavailable_reason": unavailable_reason,
                "is_charity": is_charity,
                "is_excluded": is_excluded,
                "watched": watched,
            }
        )

    return tickets


def inspect_dom_buttons(page, titles: list[str]) -> dict[str, list[dict]]:
    """Debug helper: inspect interactive controls inside each ticket card wrapper."""
    return page.evaluate(
        """(titles) => {
          const out = {};
          const allEls = Array.from(document.querySelectorAll('div, li, article, section, button'));
          for (const title of titles) {
            const candidates = allEls.filter(el => {
              const t = (el.innerText || '').trim();
              return t.includes(title) && t.includes('$') && t.length < 1500;
            });
            // Pick the smallest container that wraps both title and price
            candidates.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
            const card = candidates[0];
            if (!card) {
              out[title] = [];
              continue;
            }
            const controls = Array.from(card.querySelectorAll('button, a, select, input')).map(c => ({
              tag: c.tagName.toLowerCase(),
              text: (c.innerText || c.value || '').replace(/\\s+/g, ' ').trim().slice(0, 40),
              disabled: !!c.disabled || c.getAttribute('aria-disabled') === 'true'
            }));
            out[title] = controls;
          }
          return out;
        }""",
        titles,
    )


def fetch_tickets(url: str, debug: bool = False) -> dict:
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
                page.wait_for_timeout(4000)

            page.wait_for_timeout(2000)
            initial_body = page.inner_text("body")
            lower_initial = initial_body.lower()
            if (
                len(initial_body.strip()) < 50
                or "just a moment" in lower_initial
                or "access denied" in lower_initial
            ):
                return {"blocked": True, "body_sample": initial_body[:1500]}

            click_log = []
            desc, _ = click_step(
                page,
                step_name="singles",
                exact_pattern=r"^\s*singles?\s*$",
                loose_pattern=r"\bsingles?\b",
                exclude_pattern=r"\b(doubles|relay|team|spectator)\b",
            )
            click_log.append(f"1. singles -> {desc}")

            desc, _ = click_step(
                page,
                step_name="open",
                exact_pattern=r"^\s*open\s*$",
                loose_pattern=r"\bopen\b",
                exclude_pattern=r"\b(doubles|relay|pro|adaptive|spectator)\b",
            )
            click_log.append(f"2. open -> {desc}")

            desc, women_disabled = click_step(
                page,
                step_name="women",
                exact_pattern=r"^\s*women(?:'?s)?\s*$",
                loose_pattern=r"\bwomen(?:'?s)?\b",
                exclude_pattern=r"\b(doubles|relay|pro|mixed|spectator)\b",
                allow_disabled_exit=True,
            )
            click_log.append(f"3. women -> {desc}")

            body_text = page.inner_text("body")
            tickets = []
            if not women_disabled:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    body_text = page.inner_text("body")
                    tickets = parse_ticket_cards(body_text)
                    if tickets:
                        page.wait_for_timeout(1200)
                        body_text = page.inner_text("body")
                        tickets = parse_ticket_cards(body_text)
                        break
                    page.wait_for_timeout(500)

            dom_controls = (
                inspect_dom_buttons(page, [t["title"] for t in tickets])
                if debug and tickets
                else {}
            )

            return {
                "blocked": False,
                "women_disabled": women_disabled,
                "click_log": click_log,
                "tickets": tickets,
                "dom_controls": dom_controls,
            }
        finally:
            browser.close()


def read_prev_available() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    return {
        line.strip()
        for line in STATE_FILE.read_text().splitlines()
        if line.strip() and line.strip().lower() not in ("unavailable", "available")
    }


def write_state(titles: list[str]) -> None:
    content = "\n".join(sorted(titles)) if titles else "unavailable"
    STATE_FILE.write_text(content + "\n")


def main() -> int:
    debug = "--debug" in sys.argv or os.environ.get("DEBUG") == "1"
    test_email = "--test-email" in sys.argv or os.environ.get("TEST_EMAIL") == "1"

    if test_email:
        send_email(
            subject="[TEST] HYROX ticket alert bot is working",
            body=f"Test alert successful. Monitoring:\n{URL}",
        )
        return 0

    try:
        result = fetch_tickets(URL, debug=debug)
    except Exception as exc:
        print(f"Navigation/click failed: {exc}")
        return 1

    if result["blocked"]:
        print("Page appears empty or blocked by bot protection. Skipping alert.")
        if debug:
            print("--- BODY SAMPLE ---")
            print(result["body_sample"])
        return 1

    tickets = result["tickets"]
    watched_tickets = [t for t in tickets if t["watched"]]
    available_watched = [t for t in watched_tickets if t["available"]]

    if debug:
        print("=== CLICK LOG ===")
        for line in result["click_log"]:
            print(" ", line)
        print(
            f"\nParsed {len(tickets)} total ticket card(s) "
            f"({len(watched_tickets)} watched, {len(available_watched)} watched & available):"
        )
        for t in tickets:
            if t["watched"]:
                tag = "WATCHED"
            elif t["is_excluded"]:
                tag = "IGNORED-ADAPTIVE/OTHER"
            else:
                tag = "IGNORED-CHARITY"
            status = (
                "AVAILABLE"
                if t["available"]
                else f"UNAVAILABLE ({t['unavailable_reason']})"
            )
            print(f"  [{tag}] {t['title']} | {t['price']} | {status}")
            if t["title"] in result["dom_controls"]:
                print(f"    Controls: {result['dom_controls'][t['title']]}")

    # Fail loudly if the page markup changes and stops matching regular Women Open cards
    if not result["women_disabled"] and not watched_tickets:
        print("WARNING: Found 0 watched 'HYROX WOMEN' ticket cards after clicking filters.")
        return 1

    prev_titles = read_prev_available()
    curr_titles = sorted(t["title"] for t in available_watched)
    newly_available = [t for t in available_watched if t["title"] not in prev_titles]

    if newly_available:
        details = "\n".join(
            f"- {t['title']} ({t['price']})" for t in newly_available
        )
        send_email(
            subject="HYROX Ticket Alert: Women Open Ticket Available!",
            body=(
                "A Women Open Singles ticket appears to be on sale and available:\n\n"
                f"{details}\n\n"
                f"Buy link:\n{URL}\n\n"
                "Note: Automated check — confirm the division before checkout."
            ),
        )
        write_state(curr_titles)
    elif set(curr_titles) != prev_titles:
        write_state(curr_titles)
        print(f"State updated (available now: {curr_titles or 'none'}).")
    else:
        reason = (
            "women option is disabled"
            if result["women_disabled"]
            else f"{len(watched_tickets)} watched card(s) checked"
        )
        state_label = ", ".join(curr_titles) if curr_titles else "unavailable"
        print(f"No state change (current state: {state_label}; {reason}).")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
