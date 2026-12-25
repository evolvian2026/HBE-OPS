"""Who is told what on WhatsApp, and when."""
from datetime import datetime, time, timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.dateformat import format as date_format

from . import attendance, whatsapp
from .models import Alert, ClassSession, Paper, User, Viva

REMIND_FROM = time(10, 0)  # the day before a class, and for content due tomorrow
VIVA_REMIND_FROM = time(17, 0)  # on the day of the viva
DAY_STARTS, DAY_ENDS = time(8, 0), time(20, 0)  # for messages that can wait
WAIT_BEFORE_NOT_STARTED = timedelta(minutes=5)
KEEP_TRYING = timedelta(hours=24)

Kind = Alert.Kind


def clock(moment):
    return f"{timezone.localtime(moment):%I:%M %p}".lstrip("0")


def day(moment, style="j F"):
    return date_format(timezone.localtime(moment) if isinstance(moment, datetime) else moment, style)


def at(date, moment):
    return timezone.make_aware(datetime.combine(date, moment))


def in_daytime(now):
    """Now, or the next morning when it is late."""
    today = timezone.localdate(now)
    if now < at(today, DAY_STARTS):
        return at(today, DAY_STARTS)
    return now if now < at(today, DAY_ENDS) else at(today + timedelta(days=1), DAY_STARTS)


def some_of(names, most=5):
    names = list(dict.fromkeys(names))
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


def _operations(include_admin):
    roles = [User.Role.CENTRAL] + [User.Role.ADMIN] * include_admin
    return User.objects.filter(role__in=roles, is_active=True)


def _later(user, template, params, key):
    """Queue a message that should not wake anyone up."""
    start = in_daytime(timezone.now())
    whatsapp.queue(user, template, params, key, start + KEEP_TRYING, start)


# --- As things happen --------------------------------------------------------


def on_alert(alert):
    """A class needs action now. Missing confirmations are summed up once by `queue_reminders`."""
    session, trainer = alert.session, alert.trainer
    college = session.batch.project.college
    # An alert that is raised again gets a new time, and so a new message.
    key = f"alert:{alert.pk}:{alert.created_at:%Y%m%d%H%M%S}"
    if alert.kind == Kind.NOT_CONFIRMED:
        return
    if alert.kind == Kind.NOT_FINISHED:
        closes = session.ends_at + attendance.CHECKOUT_CLOSES
        whatsapp.queue(
            trainer, "checkout_reminder", [trainer, session.subject, clock(session.ends_at), clock(closes)],
            key, closes, alert=alert,
        )
        return
    send_after = None
    if alert.kind == Kind.NOT_STARTED:
        send_after = session.starts_at + WAIT_BEFORE_NOT_STARTED
        whatsapp.queue(
            trainer, "class_not_started", [trainer, session.subject, college, clock(session.starts_at)],
            key, session.ends_at, send_after, alert,
        )
    when = f"{day(session.starts_at)}, {clock(session.starts_at)}"
    for person in _operations(include_admin=alert.escalated):
        whatsapp.queue(
            person, "class_problem", [alert.get_kind_display(), trainer, trainer.phone, session, college, when],
            key, session.ends_at, send_after, alert,
        )


def _result(breach):
    if not breach.deduction_days:
        return breach.consequence
    return f"{breach.consequence} deducted" + ("" if settings.DEDUCTIONS_ACTIVE else " (pilot, not applied to pay)")


def on_breach(breach):
    until = breach.recorded_at + attendance.DISPUTE_WINDOW
    _later(breach.trainer, "breach_recorded", [
        breach.trainer, breach.session.subject, day(breach.class_starts_at), breach.what, _result(breach),
        f"{day(until)}, {clock(until)}",
    ], f"breach:{breach.pk}:{breach.recorded_at:%Y%m%d%H%M%S}")


def on_decision(breach):
    _later(breach.trainer, "breach_decided", [
        breach.trainer, breach.session.subject, day(breach.class_starts_at),
        breach.get_status_display().lower(), _result(breach),
    ], f"decided:{breach.pk}:{breach.decided_at:%Y%m%d%H%M%S}")


def on_returned(person, work, item):
    """Viva marks or content went back to the person who must fix them."""
    _later(person, "work_returned", [person, work], f"returned:{item._meta.model_name}:{item.pk}:{item.times_returned}")


# --- Every day ---------------------------------------------------------------


def queue_reminders():
    """Queue the day's reminders that are due. Safe to call every minute."""
    now = timezone.localtime()
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    confirm_by, midnight = at(today, attendance.CONFIRM_BY), at(tomorrow, time())

    if at(today, REMIND_FROM) <= now < confirm_by:
        by_trainer = {}
        waiting = ClassSession.objects.filter(
            status=ClassSession.Status.SCHEDULED, starts_at__date=tomorrow, confirmed_at=None, declined_at=None
        ).select_related("trainer", "batch__project__college")
        for session in waiting:
            by_trainer.setdefault(session.trainer, []).append(session)
        for trainer, classes in by_trainer.items():
            places = "; ".join(f"{clock(s.starts_at)} at {s.batch.project.college}" for s in classes)
            whatsapp.queue(
                trainer, "class_reminder",
                [trainer, len(classes), day(tomorrow, "l, j F"), places, f"{clock(confirm_by)} today"],
                f"confirm:{tomorrow}", confirm_by,
            )
    if now >= at(today, REMIND_FROM):
        for paper in Paper.objects.filter(
            status=Paper.Status.DRAFT, first_submitted_at=None, needed_on__gt=today, needed_on__lte=today + timedelta(days=30)
        ).select_related("author"):
            if paper.due_on == tomorrow:
                whatsapp.queue(paper.author, "work_due", [
                    paper.author, "tomorrow", f"{paper.get_kind_display().lower()} {paper.title}"
                ], f"due:paper:{paper.pk}:{paper.due_on}", at(today, DAY_ENDS))
    if now >= at(today, VIVA_REMIND_FROM):
        for viva in Viva.objects.filter(
            status=Viva.Status.OPEN, first_submitted_at=None, date=today
        ).select_related("trainer"):
            whatsapp.queue(
                viva.trainer, "work_due", [viva.trainer, "today", f"viva marks for {viva.title}"],
                f"due:viva:{viva.pk}:{today}", midnight,
            )
    if now >= confirm_by:
        silent = Alert.objects.filter(
            kind=Kind.NOT_CONFIRMED, closed_at=None, class_starts_at__date=tomorrow
        ).select_related("trainer")
        if silent:
            names = some_of([str(a.trainer) for a in silent])
            for person in _operations(include_admin=False):
                whatsapp.queue(
                    person, "unconfirmed_classes", [len(silent), day(tomorrow), names],
                    f"unconfirmed:{tomorrow}", at(today, time(22, 0)),
                )
