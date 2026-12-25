"""Queue and send WhatsApp messages through Meta's WhatsApp Cloud API.

`queue` only stores a message. `send_due`, run every minute by `check_classes`,
sends what is due. So a slow or broken WhatsApp never holds up a page.
Without WHATSAPP_TOKEN the app is in test mode: messages are recorded, not sent.
"""
import hashlib
import hmac
import json
import re
import secrets
import urllib.error
import urllib.request
from datetime import timedelta

from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone

from .models import Message, User

MAX_ATTEMPTS = 5  # waiting 1, 2, 4 and 8 minutes in between
BATCH = 100  # per run
STUCK_AFTER = timedelta(minutes=10)
TIMEOUT_S = 10
MAX_PARAM = 200
# Meta's codes for "too many messages" or "try again later".
TEMPORARY = {1, 2, 4, 80007, 130429, 131000, 131016, 131056, 133004}
STOP_WORDS = {"stop", "unsubscribe", "cancel"}

Status = Message.Status

# The exact wording to register with Meta, with sample values. Changing a text here
# needs a new approval from Meta. {{n}} may not start or end the text.
TEMPLATES = {
    "class_reminder": (
        "Hello {{1}}. You have {{2}} class(es) on {{3}}: {{4}}. "
        "Please open the app and confirm by {{5}}, or say that you can't come.",
        ["Trainer 1 Sample", "2", "Tuesday, 16 March", "9:00 AM at North Sample University; 2:00 PM at North Sample University", "6:00 PM today"],
    ),
    "class_not_started": (
        "Hello {{1}}. Your class {{2}} at {{3}} was due to start at {{4}} and has not been started in the app. "
        "If you are there, start it now. If not, call the central team.",
        ["Trainer 1 Sample", "Python", "North Sample University", "9:00 AM"],
    ),
    "checkout_reminder": (
        "Hello {{1}}. Your class {{2}} ended at {{3}} but you have not checked out. "
        "Please finish it in the app before {{4}}, or it will be recorded as a breach.",
        ["Trainer 1 Sample", "Python", "11:00 AM", "11:30 AM"],
    ),
    "breach_recorded": (
        "Hello {{1}}. A breach was recorded for your class {{2}} on {{3}}: {{4}}. Result: {{5}}. "
        "If you disagree, dispute it in the app before {{6}}. After that it cannot be disputed.",
        ["Trainer 1 Sample", "Python", "16 March", "Started 20 min late", "Warning", "18 March, 11:00 AM"],
    ),
    "breach_decided": (
        "Hello {{1}}. The breach for your class {{2}} on {{3}} has been {{4}}. Result: {{5}}. "
        "You can see the details in the app.",
        ["Trainer 1 Sample", "Python", "16 March", "upheld", "Warning"],
    ),
    "work_due": (
        "Hello {{1}}. Your work is due {{2}}: {{3}}. Please submit it in the app.",
        ["Trainer 1 Sample", "today", "viva marks for Final Viva"],
    ),
    "work_returned": (
        "Hello {{1}}. Your work was returned to you: {{2}}. Please open the app to see what to fix, then submit it again.",
        ["Trainer 1 Sample", "viva marks for Final Viva"],
    ),
    "class_problem": (
        "Class alert: {{1}}. Trainer: {{2}}, phone {{3}}. Class: {{4}} at {{5}}, {{6}}. "
        "Please act on it in the app.",
        ["Class has not started", "Trainer 1 Sample", "+91 00000 00201", "Python (SU-TECH-01 / Batch A)", "South Sample University", "16 March, 9:00 AM"],
    ),
    "unconfirmed_classes": (
        "Class alert: {{1}} class(es) on {{2}} are not confirmed. Trainers: {{3}}. Please call them today.",
        ["3", "16 March", "Trainer 1 Sample, Trainer 2 Sample and 1 more"],
    ),
}


def render(template, params):
    body = TEMPLATES[template][0] if template in TEMPLATES else template
    return re.sub(r"\{\{(\d+)\}\}", lambda m: str(params[int(m[1]) - 1]), body)


def is_live():
    return bool(settings.WHATSAPP_TOKEN and settings.WHATSAPP_PHONE_ID)


# --- Queue -------------------------------------------------------------------


def _clean(value):
    """Meta refuses line breaks, tabs and long runs of spaces in a value, and empty values."""
    text = " ".join(str(value).split())
    return (text[:MAX_PARAM - 1] + "…" if len(text) > MAX_PARAM else text) or "-"


def why_not(user):
    """Why this person cannot be sent messages, or an empty string."""
    if not user.is_active:
        return "The account is switched off"
    if not user.phone:
        return "No phone number"
    if user.whatsapp_number != user.phone:
        return "Has not agreed to WhatsApp messages on this number"
    return ""


def queue(user, template, params, key, expires_at, send_after=None, alert=None):
    """Store a message for sending. The same key for the same person is stored only once."""
    now = timezone.now()
    problem = why_not(user)
    message, created = Message.objects.get_or_create(user=user, key=key, defaults={
        "template": template, "params": [_clean(p) for p in params], "phone": user.phone, "alert": alert,
        "created_at": now, "send_after": send_after or now, "expires_at": expires_at,
        "status": Status.SKIPPED if problem else Status.QUEUED, "problem": problem,
    })
    return message if created else None


# --- Send --------------------------------------------------------------------


class SendError(Exception):
    def __init__(self, text, temporary=False, affects_all=False):
        super().__init__(text)
        self.temporary, self.affects_all = temporary, affects_all


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The token must never follow a redirect to another address."""

    def redirect_request(self, *args):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _post(message):
    """Send one message. Returns Meta's id for it, or raises SendError."""
    payload = {
        "messaging_product": "whatsapp", "to": message.phone.lstrip("+"), "type": "template",
        "template": {
            "name": message.template, "language": {"code": settings.WHATSAPP_LANGUAGE},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": p} for p in message.params]}],
        },
    }
    request = urllib.request.Request(
        f"{settings.WHATSAPP_API}/{settings.WHATSAPP_PHONE_ID}/messages", data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}", "Content-Type": "application/json"},
    )
    try:
        with _opener.open(request, timeout=TIMEOUT_S) as response:
            return json.load(response)["messages"][0]["id"]
    except urllib.error.HTTPError as exc:
        try:
            error = json.loads(exc.read(100_000))["error"]
            code, text = error.get("code"), str(error.get("message", ""))
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            code, text = None, f"HTTP {exc.code}"
        no_access = exc.code == 401 or code == 190
        temporary = no_access or exc.code == 429 or exc.code >= 500 or code in TEMPORARY
        raise SendError(text, temporary, no_access) from None
    except OSError as exc:  # no connection, or no answer in time
        raise SendError(f"WhatsApp could not be reached: {getattr(exc, 'reason', exc)}", True, True) from None
    except (ValueError, KeyError, IndexError, TypeError):
        raise SendError("WhatsApp gave an answer that could not be read") from None


def _skip_reason(message, now):
    if message.expires_at <= now:
        return "Too late to be useful"
    if message.alert and message.alert.closed_at:
        return "The problem was solved first"
    if message.user.phone != message.phone:
        return "The phone number was changed"
    return why_not(message.user)


def send_due():
    """Send every message that is due. Returns the number sent, or recorded in test mode."""
    now = timezone.now()
    # A run that was cut off leaves messages behind. A rare repeat is better than a lost alert.
    Message.objects.filter(status=Status.SENDING, claimed_at__lt=now - STUCK_AFTER).update(status=Status.QUEUED)
    due = Message.objects.filter(status=Status.QUEUED, send_after__lte=now).order_by("send_after", "id")
    done = 0
    for message in due.select_related("user", "alert")[:BATCH]:
        # Two runs may overlap. Only the one whose update succeeds may send.
        claimed = Message.objects.filter(pk=message.pk, status=Status.QUEUED).update(
            status=Status.SENDING, claimed_at=timezone.now(), attempts=F("attempts") + 1
        )
        if not claimed:
            continue
        message.attempts += 1
        message.problem = _skip_reason(message, timezone.now())
        stop = False
        if message.problem:
            message.status = Status.SKIPPED
        elif not is_live():
            message.status, message.sent_at = Status.TEST, timezone.now()
            done += 1
        else:
            try:
                message.provider_id = _post(message)
                message.status, message.sent_at = Status.SENT, timezone.now()
                done += 1
            except SendError as exc:
                message.problem, stop = str(exc)[:300], exc.affects_all
                if exc.temporary and message.attempts < MAX_ATTEMPTS:
                    message.status = Status.QUEUED
                    message.send_after = timezone.now() + timedelta(minutes=2 ** (message.attempts - 1))
                else:
                    message.status = Status.FAILED
        message.save(update_fields=["status", "problem", "provider_id", "sent_at", "send_after"])
        if stop:
            break  # every other message would fail too
    return done


# --- Answers from Meta -------------------------------------------------------


def signature_ok(body, header):
    if not settings.WHATSAPP_APP_SECRET:
        return False
    expected = hmac.new(settings.WHATSAPP_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return secrets.compare_digest(f"sha256={expected}".encode(), header.encode())


def verify_token_ok(token):
    wanted = settings.WHATSAPP_VERIFY_TOKEN
    return bool(wanted) and secrets.compare_digest(wanted.encode(), token.encode())


# Reports can arrive out of order, so each one may only move a message forward.
EARLIER = {
    "delivered": [Status.SENDING, Status.SENT],
    "read": [Status.SENDING, Status.SENT, Status.DELIVERED],
    "failed": [Status.SENDING, Status.SENT],
}


def receive(data):
    """Apply delivery reports and STOP replies. Returns the people who asked to stop."""
    stopped = []
    values = [
        change.get("value") or {} for entry in data.get("entry") or [] for change in entry.get("changes") or []
    ]
    for value in values:
        for report in value.get("statuses") or []:
            earlier = EARLIER.get(report.get("status"))
            if not earlier or not report.get("id"):
                continue
            changes = {"status": report["status"]}
            if report["status"] == "failed":
                error = (report.get("errors") or [{}])[0]
                changes["problem"] = str(error.get("title") or error.get("message") or "Not delivered")[:300]
            Message.objects.filter(provider_id=report["id"], status__in=earlier).update(**changes)
        for incoming in value.get("messages") or []:
            text = str((incoming.get("text") or {}).get("body", "")).strip(" .!").casefold()
            if text in STOP_WORDS and incoming.get("from"):
                people = User.objects.filter(whatsapp_number=f"+{incoming['from']}")
                stopped += list(people)
                people.update(whatsapp_number="")
    return stopped


def health(now=None):
    """Problems with sending that the central team should know about: [(label, detail)]."""
    now = now or timezone.now()
    found = []
    waiting = Message.objects.filter(status=Status.QUEUED)
    broken = waiting.filter(attempts__gt=0).exclude(problem="").first()
    if broken:
        found.append(("WhatsApp messages are being retried", broken.problem))
    elif waiting.filter(send_after__lt=now - timedelta(minutes=5)).exists():
        found.append((
            "WhatsApp messages are not going out", "The class check that runs every minute seems to have stopped."
        ))
    failed = Message.objects.filter(status=Status.FAILED, created_at__gte=now - timedelta(days=1))
    if failed.exists():
        found.append(("WhatsApp messages failed in the last 24 hours", f"{failed.count()}. {failed.first().problem}"))
    return found


def people_without():
    """Active trainers and operations staff who will not get messages."""
    return User.objects.filter(is_active=True).exclude(role=User.Role.REVIEWER).filter(
        Q(whatsapp_number="") | ~Q(whatsapp_number=F("phone"))
    )
