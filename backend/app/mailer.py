"""Sending an access code to the person who paid for it.

Two delivery paths. The default is ``smtplib`` from the standard library --
no new dependency, no account with anyone in particular, and the same code
works against a free Gmail app password, a transactional provider's SMTP
bridge, or a self-hosted relay. The only thing that changes is which
environment variables (or panel settings) are filled in.

The second path, a Resend API key, exists because raw SMTP has a real
failure mode this project hit in practice: some hosts -- many free-tier PaaS
platforms among them -- block outbound traffic on the SMTP ports (25, 465,
587 alike) as a blanket anti-abuse measure, regardless of which server you're
trying to reach. No amount of host or port tweaking gets past that, because
the block isn't about the destination. An HTTPS call to Resend's API doesn't
hit that wall, since the app's own traffic already depends on outbound HTTPS
working. When an API key is set, it's used instead of SMTP; the From address
still comes from ``smtp_from`` either way, so switching paths is one field.

Email is optional throughout. A deployment with nothing configured still
issues codes perfectly well; the admin copies the code and sends it however
they already talk to their customers. ``is_configured()`` is what the API
uses to say so honestly instead of failing at send time.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage

import requests
from sqlalchemy.orm import Session

from app.config import get_settings

logger = logging.getLogger(__name__)

RESEND_API_URL = "https://api.resend.com/emails"


class EmailNotConfigured(RuntimeError):
    """Raised when a send is attempted with no SMTP settings present."""


@dataclass
class SendResult:
    sent: bool
    error: str | None = None


@dataclass
class MailConfig:
    host: str
    port: int
    user: str
    password: str
    sender: str
    use_tls: bool
    timeout: float
    site_url: str
    resend_api_key: str


def resolve_config(db: Session | None = None) -> MailConfig:
    """Database overrides first, environment underneath.

    ``db`` is optional so this module stays usable from a script or a context
    with no session; without one it reads the environment alone.
    """

    settings = get_settings()
    values: dict = {}
    if db is not None:
        from app import app_settings

        values = app_settings.all_values(db)

    def pick(key: str, fallback):
        return values.get(key, fallback) if values else fallback

    return MailConfig(
        host=str(pick("smtp_host", settings.smtp_host) or ""),
        port=int(pick("smtp_port", settings.smtp_port) or 587),
        user=str(pick("smtp_user", settings.smtp_user) or ""),
        password=str(pick("smtp_password", settings.smtp_password) or ""),
        sender=str(pick("smtp_from", settings.smtp_from) or ""),
        use_tls=bool(pick("smtp_use_tls", settings.smtp_use_tls)),
        timeout=settings.smtp_timeout,
        site_url=str(pick("public_site_url", settings.public_site_url) or ""),
        resend_api_key=str(pick("resend_api_key", settings.resend_api_key) or ""),
    )


def is_configured(db: Session | None = None) -> bool:
    config = resolve_config(db)
    if config.resend_api_key:
        return bool(config.sender)
    return bool(config.host and config.sender)


def _connect(config: MailConfig) -> smtplib.SMTP | smtplib.SMTP_SSL:
    # Port 465 is implicit TLS (SMTP_SSL); 587 is plaintext upgraded with
    # STARTTLS. Picking the wrong one hangs rather than erroring, which is a
    # miserable thing to debug, so it is derived from the port rather than
    # left as another setting to get wrong.
    if config.port == 465:
        return smtplib.SMTP_SSL(config.host, config.port, timeout=config.timeout,
                                context=ssl.create_default_context())

    client = smtplib.SMTP(config.host, config.port, timeout=config.timeout)
    client.ehlo()
    if config.use_tls:
        client.starttls(context=ssl.create_default_context())
        client.ehlo()
    return client


def _send_via_resend(config: MailConfig, to: str, subject: str, body: str) -> None:
    response = requests.post(
        RESEND_API_URL,
        headers={"Authorization": f"Bearer {config.resend_api_key}"},
        json={"from": config.sender, "to": [to], "subject": subject, "text": body},
        timeout=config.timeout,
    )
    response.raise_for_status()


def _send_via_smtp(config: MailConfig, to: str, subject: str, body: str) -> None:
    message = EmailMessage()
    message["From"] = config.sender
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)

    client = _connect(config)
    try:
        if config.user:
            client.login(config.user, config.password)
        client.send_message(message)
    finally:
        try:
            client.quit()
        except Exception:  # noqa: BLE001 -- a failed teardown must not mask a successful send
            pass


def send_email(to: str, subject: str, body: str, db: Session | None = None) -> SendResult:
    """Deliver one plain-text message, over Resend's API if a key is set,
    otherwise SMTP.

    Returns a result rather than raising on delivery failure. Every caller so
    far is doing something else that already succeeded -- issuing an access
    code -- and turning "the code exists but the email bounced" into an
    exception would roll back the code and lose it. Reporting the failure
    upward lets the caller keep the code and tell the admin to send it by
    hand.
    """

    config = resolve_config(db)
    configured = bool(config.sender) and (config.resend_api_key or config.host)
    if not configured:
        raise EmailNotConfigured(
            "Email is not configured. Set a Resend API key, or SMTP_HOST and SMTP_FROM (plus "
            "SMTP_USER and SMTP_PASSWORD if your provider requires authentication)."
        )

    try:
        if config.resend_api_key:
            _send_via_resend(config, to, subject, body)
        else:
            _send_via_smtp(config, to, subject, body)
    except Exception as exc:  # noqa: BLE001 -- any delivery failure is reported, never raised
        logger.warning("Failed to send email to %s: %s", to, exc)
        return SendResult(sent=False, error=f"{type(exc).__name__}: {exc}")

    logger.info("Sent %r to %s", subject, to)
    return SendResult(sent=True)


def access_code_message(code: str, duration_days: int, site_url: str | None = None) -> tuple[str, str]:
    """Subject and body for an access-code handover.

    Deliberately plain text. An HTML mail from a new domain with a code in it
    is a shape spam filters know well, and there is nothing here that needs
    formatting.
    """

    days = "1 day" if duration_days == 1 else f"{duration_days} days"
    where = site_url or "the site"
    body = (
        "Here is your access code.\n\n"
        f"    {code}\n\n"
        f"It gives you {days} of access once you redeem it. The clock starts when\n"
        "you redeem it, not now, so there's no rush.\n\n"
        f"To use it: sign in at {where}, and enter the code when prompted.\n"
        "If you don't have an account yet, register first with this email address.\n\n"
        "Predictions are model probabilities, never guarantees of outcome.\n"
    )
    return "Your access code", body


def slip_posted_message(slips: list[tuple[str, int]], site_url: str | None = None) -> tuple[str, str]:
    """Subject and body for "a new slip was posted". ``slips`` is (label,
    number of games) for each one waiting for this member -- usually one, a
    few when the daily limit held some back. Like the weekly email it names
    the slip and its size only, never the legs or the booking code: those
    are behind the login."""

    where = site_url or "the site"
    if len(slips) == 1:
        label, games = slips[0]
        subject = f"New slip posted: {label}"
        lines = f"  - {label} ({games} game{'s' if games != 1 else ''})"
        intro = "A new slip has just been posted."
    else:
        subject = f"{len(slips)} new slips posted"
        lines = "\n".join(f"  - {label} ({games} game{'s' if games != 1 else ''})" for label, games in slips)
        intro = f"{len(slips)} new slips have been posted."
    body = (
        f"{intro}\n\n{lines}\n\n"
        f"Sign in at {where} and open the Dashboard to see the games and book it before kickoff.\n\n"
        "Model probabilities, never guarantees. Only stake what you can afford to lose.\n\n"
        "Don't want these emails? Turn them off any time from Profile -> Email preferences.\n"
    )
    return subject, body


_RISK_ORDER = {"high": 0, "medium": 1, "low": 2}
_COUNT_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine"}


def _weekly_label(label: str) -> str:
    """"Low Risk -- Weekly Accumulator" as the email writes it: "Low-Risk Weekly Accumulator"."""

    return " ".join(label.replace(" Risk -- ", "-Risk ").replace(" Risk ", "-Risk ").replace(" -- ", " ").split())


def weekly_picks_message(labels: list[str], site_url: str | None = None) -> tuple[str, str]:
    """Subject and body for the weekly "this week's picks are up" nudge.

    Lists each live AdminPick's own ``label`` (High, then Medium, then Low risk) rather than recomputing anything
    from the legs. Names what's live and its shape only -- never the legs themselves. Those are the product, behind
    the login; an email is somewhere this project doesn't control what happens to it once sent (forwarded, left in
    an inbox someone else reads), so it stays a pointer back to the site rather than a copy of what the site shows.
    """

    where = site_url or "the site"
    ordered = sorted(labels, key=lambda label: _RISK_ORDER.get(label.split(" ")[0].lower(), len(_RISK_ORDER)))
    if ordered:
        count = _COUNT_WORDS.get(len(ordered), str(len(ordered)))
        what = "selection" if len(ordered) == 1 else "selections"
        lines = "\n".join(f"* {_weekly_label(label)}" for label in ordered)
        picks = (
            f"We have prepared {count} accumulator {what} based on different risk profiles:\n\n"
            f"{lines}\n\n"
            "Each selection comes with its corresponding fixtures, predictions, and supporting analysis.\n\n"
        )
        opening = "This week's system-generated football accumulators are now available!\n\n"
    else:
        opening = "There are no new system-generated football accumulators this week.\n\n"
        picks = "Nothing cleared this week's targets -- check back next week, or see today's picks on the site.\n\n"
    body = (
        f"{opening}"
        f"{picks}"
        "To view the complete picks, individual selections (legs), and the reasoning behind each prediction:\n\n"
        f"Visit {where}, sign in to your account, and navigate to your Dashboard.\n\n"
        "A quick reminder: Our predictions are based on model-generated probabilities, not guaranteed outcomes. "
        "Football is unpredictable, and even the strongest statistical predictions can occasionally miss. A losing "
        "selection does not necessarily indicate a system error.\n\n"
        "You can manage or disable these email notifications at any time by navigating to "
        "Profile \u2192 Email Preferences.\n\n"
        "Thank you for being part of Socca Intelligence!\n"
    )
    return "This week's picks are up", body


def access_reminder_message(site_url: str | None = None, whatsapp: str | None = None) -> tuple[str, str]:
    """Subject and body for the "you're still on the free tier" nudge --
    sent to an active account with no live AccessGrant, prompting them to
    get a code. Same free-tier framing as welcome_message's own no-trial
    branch (one headline pick per league) and the same WhatsApp CTA, since
    this is the same offer repeated, not a different one.
    """

    where = site_url or "the site"
    contact = (
        f"To get one, message {format_whatsapp(whatsapp)} on WhatsApp -- WhatsApp only, no calls or texts.\n\n"
        if whatsapp
        else ""
    )
    body = (
        "You're still on the free tier -- one headline pick per league, rather than\n"
        "full AI Picks: every Guda Pick, Admin Pick, and the weekly and random\n"
        "accumulators, across every match we cover.\n\n"
        "An access code unlocks all of it the moment you redeem it.\n\n"
        f"{contact}"
        f"Already have a code? Sign in at {where} and enter it from Access in the menu.\n\n"
        "If you've already reached out about one, there's nothing else to do -- ignore this.\n"
    )
    return "Unlock full AI Picks", body


def comeback_message(
    name: str | None, picks: list[str], site_url: str | None = None, telegram_url: str | None = None,
) -> tuple[str, str]:
    """Subject and body for the "come back" reminder an admin sends to members who haven't used the site in a week
    or more (app.reengagement): today's free picks, what's waiting, a link back, and how to stop these emails."""

    where = site_url or "the site"
    first = (name or "").strip().split(" ")[0]
    hello = f"Hi {first},\n\n" if first else "Hi,\n\n"
    pick_lines = ""
    if picks:
        pick_lines = "Today's free picks:\n" + "".join(f"  - {p}\n" for p in picks) + "\n"
    telegram = f"Free picks every day on Telegram: {telegram_url}\n\n" if telegram_url else ""
    body = (
        f"{hello}"
        "We haven't seen you for a while -- there are big games coming up, and the model has rated every one.\n\n"
        f"{pick_lines}"
        "On the site right now:\n"
        "  - AI Picks: today's and this week's slips, with every result posted\n"
        "  - AI Generation: describe the slip you want and get it in seconds\n\n"
        f"Sign in: {where}\n\n"
        f"{telegram}"
        "Every pick is our model's estimate, not a promise -- please play responsibly. 18+.\n\n"
        "Don't want these reminders? Turn them off under Profile -> Email on the site.\n"
    )
    return "Big games this week -- your picks are waiting", body


def winning_slip_message(
    name: str | None, caption: str, won_on, site_url: str | None = None, telegram_url: str | None = None,
) -> tuple[str, str]:
    """Subject and body for the "new winning slip" email an admin sends to members who used the site in the last two
    weeks (app.winning_slip_notify): a slip built on our picks just won, see it on the site, and how to stop these
    emails. The screenshot itself stays on the site."""

    where = site_url or "the site"
    first = (name or "").strip().split(" ")[0]
    hello = f"Hi {first},\n\n" if first else "Hi,\n\n"
    what = f'"{caption.strip()}"' if caption and caption.strip() else "A new slip"
    when = f" (won {won_on.strftime('%d %b %Y').lstrip('0')})" if won_on else ""
    telegram = f"Free picks every day on Telegram: {telegram_url}\n\n" if telegram_url else ""
    body = (
        f"{hello}"
        f"{what}{when} just landed -- a winning slip built on our picks is up on the site.\n\n"
        f"See it on your Dashboard: {where}\n\n"
        "Today's AI Picks and AI Generation are waiting there too.\n\n"
        f"{telegram}"
        "Every pick is our model's estimate, not a promise -- please play responsibly. 18+.\n\n"
        "Don't want these emails? Turn off picks emails under Profile -> Email on the site.\n"
    )
    return "A new winning slip just landed", body


def pricing_announcement_message(price_label: str, site_url: str | None = None, whatsapp: str | None = None) -> tuple[str, str]:
    """Subject and body announcing the current price -- sent to every active
    account, not just ones without access, since someone already subscribed
    still wants to know what their next code will cost. ``price_label`` is
    shown verbatim (e.g. "GHC 20 / week"); there is still no in-app payment
    gateway, so this names a price, not a place to pay one.
    """

    where = site_url or "the site"
    contact = (
        f"To get a code, message {format_whatsapp(whatsapp)} on WhatsApp -- WhatsApp only, no calls or texts.\n\n"
        if whatsapp
        else ""
    )
    body = (
        f"Access is {price_label}.\n\n"
        "That unlocks full AI Picks -- every Guda Pick, Admin Pick, and the weekly and "
        "random accumulators, across every match we cover -- for the code's duration "
        "once you redeem it.\n\n"
        f"{contact}"
        f"Already have a code? Sign in at {where} and enter it from Access in the menu.\n"
    )
    return f"Access is {price_label}", body


def format_whatsapp(digits: str) -> str:
    """Digits-only contact number (e.g. ``233596909643``) as ``+233 59 690 9643``.

    Falls back to a bare ``+``-prefixed string for any length that isn't the
    3-country-code + 9-subscriber-digit shape this was written for, rather
    than producing a mis-grouped number.
    """

    digits = digits.strip()
    if len(digits) == 12:
        return f"+{digits[:3]} {digits[3:5]} {digits[5:8]} {digits[8:]}"
    return f"+{digits}" if digits else digits


def welcome_message(site_url: str | None = None, trial_days: int = 0, whatsapp: str | None = None) -> tuple[str, str]:
    """Subject and body for a new account's confirmation email.

    ``trial_days`` mirrors whatever registration actually granted (the
    ``trial_enabled``/``trial_duration_days`` settings, read once at
    registration time), so the email never promises a trial that didn't
    happen -- or stays silent about one that did. ``whatsapp`` is the
    ``contact_whatsapp`` setting, digits only -- formatted for display here.
    """

    where = site_url or "the site"
    contact = (
        f"To get a code, message {format_whatsapp(whatsapp)} on WhatsApp -- WhatsApp only, no calls or texts.\n\n"
        if whatsapp
        else ""
    )
    if trial_days:
        days = "1 day" if trial_days == 1 else f"{trial_days} days"
        body = (
            "Your account has been created.\n\n"
            f"Sign in at {where} whenever you're ready -- you'll have full access to\n"
            f"predictions, teams and matches for the next {days}, no code needed yet.\n\n"
            "Once the trial ends, you'll drop to the free tier (one headline pick per\n"
            "league) until you redeem an access code. There's no rush -- your account\n"
            "and everything in it stays put either way.\n\n"
            f"{contact}"
            "If you didn't create this account, you can ignore this email.\n"
        )
    else:
        body = (
            "Your account has been created.\n\n"
            f"Sign in at {where} whenever you're ready. You'll start on the free tier\n"
            "(one headline pick per league) until you redeem an access code.\n\n"
            f"{contact}"
            "If you didn't create this account, you can ignore this email.\n"
        )
    return "Your account is ready", body


def account_approved_message(site_url: str | None = None, trial_days: int = 0, whatsapp: str | None = None) -> tuple[str, str]:
    """Sent when an admin approves (activates) an account by hand -- for
    someone who couldn't use the confirmation link. Says so, rather than the
    generic "account created" of a self-confirmed signup."""

    where = site_url or "the site"
    if trial_days:
        days = "1 day" if trial_days == 1 else f"{trial_days} days"
        access = f"You have full access to predictions, teams and matches for the next {days}, no code needed yet."
    else:
        access = "You'll start on the free tier (one headline pick per league) until you redeem an access code."
    contact = (
        f"\n\nTo get a code, message {format_whatsapp(whatsapp)} on WhatsApp -- WhatsApp only, no calls or texts."
        if whatsapp
        else ""
    )
    body = f"Good news -- an admin has approved your account.\n\nSign in at {where}. {access}{contact}\n"
    return "Your account has been approved", body


def account_reinstated_message(site_url: str | None = None) -> tuple[str, str]:
    """Sent when an admin lifts a suspension: the account works again."""

    where = site_url or "the site"
    body = (
        "Your account has been reinstated by an admin.\n\n"
        f"You can sign in again at {where}. Everything in your account is as you left it.\n"
    )
    return "Your account has been reinstated", body


def password_changed_message() -> tuple[str, str]:
    """Subject and body for a password-change security notice."""

    body = (
        "Your password was just changed.\n\n"
        "If this was you, there's nothing else to do.\n\n"
        "If it wasn't, someone else may have access to your account -- contact "
        "a Super Admin right away so they can secure it.\n"
    )
    return "Your password was changed", body


def verify_email_message(link: str, trial_days: int = 0) -> tuple[str, str]:
    """Subject and body for the confirm-your-address email sent at signup.

    The free trial starts when this link is used, not at registration --
    see routes_auth.verify_email -- so the email says so.
    """

    if trial_days:
        days = "1 day" if trial_days == 1 else f"{trial_days} days"
        why = f"Confirm your email to start your free {days} of full access:\n\n"
    else:
        why = "Confirm your email to finish setting up your account:\n\n"
    body = (
        "Welcome!\n\n"
        f"{why}"
        f"{link}\n\n"
        "The link works for 3 days.\n\n"
        "If you didn't create this account, you can ignore this email.\n"
    )
    return "Confirm your email", body


def password_reset_message(link: str) -> tuple[str, str]:
    """Subject and body for a password-reset link."""

    body = (
        "Someone asked to reset the password for this account.\n\n"
        "If it was you, choose a new password here:\n\n"
        f"{link}\n\n"
        "The link works once, for 30 minutes.\n\n"
        "If it wasn't you, ignore this email -- your password stays the same.\n"
    )
    return "Reset your password", body


def access_ending_message(
    hours_left: int,
    *,
    trial: bool,
    site_url: str | None = None,
    whatsapp: str | None = None,
    price_label: str | None = None,
) -> tuple[str, str]:
    """Subject and body for the automatic heads-up a day before access ends
    -- see app.access_reminders."""

    where = (site_url or "").rstrip("/") or "the site"
    what = "free trial" if trial else "access"
    price = f" Access is {price_label}." if price_label else ""
    contact = (
        f"To keep going, message {format_whatsapp(whatsapp)} on WhatsApp for an access code.{price}\n\n"
        if whatsapp
        else f"To keep going, get an access code from the team.{price}\n\n"
    )
    body = (
        f"Your {what} ends in about {hours_left} hours.\n\n"
        "After that you'll drop to the free tier (one headline pick per league).\n"
        "Your account, history and saved slips all stay put.\n\n"
        f"{contact}"
        f"Already have a code? Redeem it at {where}/app/access\n"
    )
    subject = "Your free trial ends tomorrow" if trial else "Your access ends tomorrow"
    return subject, body


def payment_reported_message(account_email: str, reference: str, site_url: str | None = None) -> tuple[str, str]:
    """Subject and body for the Super Admin alert when an account says it
    has paid -- see routes_access.report_payment."""

    where = f"{site_url.rstrip('/')}/app/admin" if site_url else "the admin panel"
    body = (
        f"{account_email} says they've paid for access.\n\n"
        f"Reference they gave: {reference}\n\n"
        "Check it against your payment records, then issue their code from\n"
        f"{where}\n"
    )
    return f"Payment reported: {account_email}", body
