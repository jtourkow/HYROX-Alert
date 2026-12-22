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

# Phrases indicating a ticket is NOT purchasable
UNAVAILABLE_PATTERNS = re.compile(
    r"\b(sold\s*out|unavailable|waitlist|wait\s*list|coming\s*soon|"
    r"not\s*(currently\s*)?available|sales?\s*ended|closed|off\s*sale|notify\s*me)\b",
    re.IGNORECASE,
)

# Text patterns on enabled buttons/links that indicate an actual purchase action
BUY_CONTROL_PATTERNS = re.compile(
    r"\b(buy(\s*now|\s*tickets?)?|add(\s*to\s*cart)?|checkout|register(\s*now)?|"
    r"book(\s*now)?|get\s*tickets?|continue|proceed|select\s*(ticket|wave|slot))\b",
    re.IGNORECASE,
)

# Text patterns indicating live inventory when no obvious buy button label exists
AVAILABLE_TEXT_PATTERNS = re.compile(
    r"\b(on\s*sale|in\s*stock|available\s*now|tickets?\s*available|spots?\s*available)\b",
    re.IGNORECASE,
)

# Filter/navigation labels to ignore so enabled toggle buttons don't false-positive
FILTER_LABELS = re.compile(
    r"^\s*(singles?|doubles|relay|open|pro|women(?:'?s)?|men(?:'?s)?|"
    r"mixed|adaptive|age\s*group|back|reset|clear)\s*$",
    re.IGNORECASE,
)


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


def snapshot_role_groups(page) -> list[dict]:
    """Capture every div[role='group'] along with its text, HTML, and controls."""
    return page.evaluate(
        r"""() => {
          return Array.from(document.querySelectorAll('div[role="group"]')).map((el, idx) => {
            const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
            const html = (el.innerHTML || '').replace(/\s+/g, ' ').trim();
            const controls = Array.from(
              el.querySelectorAll('button, a, select, input[type="number"]')
            ).map(c => ({
              tag: c.tagName.toLowerCase(),
              text: (c.innerText || c.value || '').replace(/\s+/g, ' ').trim(),
              ariaLabel: (c.getAttribute('aria-label') || '').trim(),
              disabled: !!c.disabled || c.getAttribute('aria-disabled') === 'true'
            }));
            return { idx, text, html, controls };
          });
        }"""
    )


def click_step(
    page,
    step_name: str,
    exact_pattern: str,
    loose_pattern: str,
    exclude_pattern: str | None = None,
    allow_disabled_exit: bool = False,
) -> tuple[str, bool]:
    """
    Wait for and click a step option (e.g., 'singles', 'open', 'women').
    Returns (description, was_disabled).
    """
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
                page.wait_for_timeout(900)
                return (f"{label_prefix}='{combined}'", False)
            except Exception:
                continue
        return None

    while time.monotonic() < deadline:
        # 1. Prefer exact ARIA roles
        for role in roles:
            hit = try_locator(page.get_by_role(role, name=exact_re), f"role={role}")
            if hit:
                return hit

        # 2. Try styled <label> elements (common inside role="group" radio pickers)
        hit = try_locator(page.locator("label").filter(has_text=exact_re), "label")
        if hit:
            return hit

        # 3. Loose ARIA roles (e.g., "HYROX Open" or "Singles (Solo)")
        for role in roles:
            hit = try_locator(page.get_by_role(role, name=loose_re), f"role={role}")
            if hit:
                return hit

        # 4. After 5s, fall back to any short visible text element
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


def fetch_after_selections(url: str) -> dict:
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

            groups_before = snapshot_role_groups(page)
            html_before = {g["html"] for g in groups_before}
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

            # Wait briefly for div[role="group"] to finish its dynamic DOM update
            groups_after = snapshot_role_groups(page)
            if not women_disabled:
                settle_deadline = time.monotonic() + 5.0
                while time.monotonic() < settle_deadline:
                    groups_after = snapshot_role_groups(page)
                    if any(g["html"] not in html_before for g in groups_after):
                        page.wait_for_timeout(1200)
                        groups_after = snapshot_role_groups(page)
                        break
                    page.wait_for_timeout(400)

            changed_groups = [g for g in groups_after if g["html"] not in html_before]

            return {
                "blocked": False,
                "women_disabled": women_disabled,
                "click_log": click_log,
                "groups_before_count": len(groups_before),
                "groups_after": groups_after,
                "changed_groups": changed_groups,
                "body_sample": page.inner_text("body")[:2000],
            }
        finally:
            browser.close()


def is_group_available(group: dict) -> bool:
    text = group["text"]
    lower = text.lower()
    if len(text) < 5:
        return False
    # Ignore spectator-only blocks if they don't mention women
    if "spectator" in lower and "women" not in lower:
        return False

    has_enabled_buy = False
    for c in group.get("controls", []):
        if c["disabled"]:
            continue
        label = (c["text"] or c["ariaLabel"]).strip()
        if FILTER_LABELS.match(label):
            continue
        if UNAVAILABLE_PATTERNS.search(label):
            continue
        if (
            label == "+"
            or c["tag"] in ("select", "input")
            or bool(BUY_CONTROL_PATTERNS.search(label))
        ):
            has_enabled_buy = True
            break

    if has_enabled_buy:
        return True

    if UNAVAILABLE_PATTERNS.search(text):
        return False

    return bool(AVAILABLE_TEXT_PATTERNS.search(text))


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
        result = fetch_after_selections(URL)
    except Exception as exc:
        print(f"Navigation/click failed: {exc}")
        return 1

    if result["blocked"]:
        print("Page appears empty or blocked by bot protection. Skipping alert.")
        if debug:
            print("--- BODY SAMPLE ---")
            print(result["body_sample"])
        return 1

    # Prefer groups that dynamically updated after clicking; otherwise inspect all groups
    target_groups = result["changed_groups"] or result["groups_after"]
    available_groups = (
        []
        if result["women_disabled"]
        else [g for g in target_groups if is_group_available(g)]
    )

    if debug:
        print("=== CLICK LOG ===")
        for line in result["click_log"]:
            print(" ", line)
        print(
            f"\nFound {len(result['groups_after'])} div[role='group'] element(s) "
            f"({len(result['changed_groups'])} changed after clicks):"
        )
        for g in result["groups_after"]:
            changed_tag = (
                " [CHANGED]" if g in result["changed_groups"] else ""
            )
            print(f"\n[group {g['idx']}]{changed_tag}")
            print(f"  Text: {g['text'][:600]}")
            print(f"  Controls: {g['controls']}")
            print(f"  Detected available: {is_group_available(g)}")
            if g in result["changed_groups"]:
                print(f"  HTML sample: {g['html'][:1000]}")
        print("\n--- BODY SAMPLE (POST-CLICK) ---")
        print(result["body_sample"])

    prev_state = STATE_FILE.read_text().strip() if STATE_FILE.exists() else "unavailable"
    new_state = "available" if available_groups else "unavailable"

    if new_state == "available" and prev_state != "available":
        details = "\n\n".join(f"- {g['text'][:500]}" for g in available_groups[:5])
        send_email(
            subject="HYROX Ticket Alert: Women Open Ticket Available!",
            body=(
                "A Women Open Singles ticket appears to be on sale and available:\n\n"
                f"{details}\n\n"
                f"Buy link:\n{URL}\n\n"
                "Note: Automated check — confirm the category before checkout."
            ),
        )
        STATE_FILE.write_text("available")
    elif new_state == "unavailable" and prev_state != "unavailable":
        STATE_FILE.write_text("unavailable")
        print("Tickets no longer appear available. Reset state to 'unavailable'.")
    else:
        reason = "women option is disabled" if result["women_disabled"] else "no purchase control/status found"
        print(f"No state change (current state: {new_state}; {reason}).")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
