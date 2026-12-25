"""Class discipline rules: check-in, alerts, breaches and deductions.

All agreed limits are the constants below. `run_checks` raises whatever is due
and can safely be called any number of times.
"""
import math
import secrets
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import notices
from .errors import Refused
from .models import Alert, Breach, CheckAttempt, ClassSession, User

CONFIRM_BY = time(18, 0)  # on the day before the class
ARRIVE_OPENS = timedelta(hours=2)
ARRIVE_BY = timedelta(minutes=15)
START_OPENS = timedelta(minutes=30)
TOLERANCE = timedelta(minutes=5)
HALF_DAY_LIMIT = 15  # minutes; anything longer costs a full day
CHECKOUT_CLOSES = timedelta(minutes=30)
FAIR_NOTICE = timedelta(hours=1)
DISPUTE_WINDOW = timedelta(hours=48)
MAX_WRONG_CODES = 10
MAX_ACCURACY_M = 200  # how much GPS error is given in the trainer's favour
LOOK_BACK = timedelta(days=7)

Action, Result = CheckAttempt.Action, CheckAttempt.Result
Kind = Alert.Kind
Scheduled = ClassSession.Status.SCHEDULED


# --- Trainer actions ---------------------------------------------------------


def confirm_deadline(session):
    day = timezone.localdate(session.starts_at) - timedelta(days=1)
    return timezone.make_aware(datetime.combine(day, CONFIRM_BY))


def open_actions(session):
    """What the trainer may do with this class now."""
    now = timezone.now()
    if session.status != Scheduled or session.ended_at:
        return set()
    if session.started_at:
        return {"finish"} if now <= session.ends_at + CHECKOUT_CLOSES else set()
    actions = set()
    if now < session.starts_at:
        day_before = timezone.localdate(session.starts_at) - timedelta(days=1)
        if timezone.localdate(now) >= day_before and not session.arrived_at:
            if not session.confirmed_at:
                actions.add("confirm")
            if not session.declined_at:
                actions.add("decline")
        if not session.arrived_at and now >= session.starts_at - ARRIVE_OPENS:
            actions.add("arrive")
    if session.starts_at - START_OPENS <= now < session.ends_at:
        actions.add("start")
    return actions


def _own_session(pk, trainer, action):
    session = (
        ClassSession.objects.select_for_update(of=("self",))
        .select_related("batch__project__college", "trainer")
        .get(pk=pk, trainer=trainer)
    )
    if action not in open_actions(session):
        raise Refused("This is not possible for this class right now.")
    return session


@transaction.atomic
def confirm(pk, trainer):
    session = _own_session(pk, trainer, "confirm")
    session.confirmed_at, session.declined_at, session.decline_reason = timezone.now(), None, ""
    session.save()
    close_alerts(session, [Kind.NOT_CONFIRMED, Kind.DECLINED], "Trainer confirmed")


@transaction.atomic
def decline(pk, trainer, reason):
    session = _own_session(pk, trainer, "decline")
    session.declined_at, session.confirmed_at = timezone.now(), None
    session.decline_reason = reason
    session.save()
    close_alerts(session, [Kind.NOT_CONFIRMED], "Trainer said they can't come")
    raise_alert(session, Kind.DECLINED, reopen=True)


def distance_m(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    h = math.sin((lat2 - lat1) / 2) ** 2
    h += math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(min(1, h)))


def _check_location(college, position):
    """Return (problem or None, distance). position is (lat, lon, accuracy) or None."""
    if not college.has_location:
        return None, None
    if position is None:
        return Result.NO_LOCATION, None
    latitude, longitude, accuracy = position
    distance = distance_m(college.latitude, college.longitude, latitude, longitude)
    allowed = college.radius_m + min(max(accuracy, 0), MAX_ACCURACY_M)
    return (Result.TOO_FAR if distance > allowed else None), round(distance)


def check(pk, trainer, action, position, code=""):
    """Record arrival, start or finish. Refused tries are kept as evidence."""
    with transaction.atomic():
        session = _own_session(pk, trainer, action)
        now = timezone.now()
        tries = session.attempts.filter(trainer=trainer, action=action, result=Result.WRONG_CODE)
        if tries.count() >= MAX_WRONG_CODES:
            raise Refused("Too many wrong codes. Contact the central team.")
        problem, distance = _check_location(session.batch.project.college, position)
        if problem is None and action != Action.ARRIVE:
            expected = session.start_code if action == Action.START else session.end_code
            if not secrets.compare_digest(code.strip().encode(), expected.encode()):
                problem = Result.WRONG_CODE
        CheckAttempt.objects.create(
            session=session, trainer=trainer, action=action, at=now,
            result=problem or Result.OK, distance_m=distance,
        )
        if problem is None:
            if action == Action.ARRIVE:
                session.arrived_at = now
            elif action == Action.START:
                session.started_at = now
            else:
                session.ended_at = now
            session.save()
            after_progress(session)
    # Raised outside the transaction so that the failed try stays recorded.
    if problem == Result.NO_LOCATION:
        raise Refused("Your phone did not share its location. Allow location for this site and try again.")
    if problem == Result.TOO_FAR:
        raise Refused(f"You appear to be {distance / 1000:.1f} km from the campus.")
    if problem == Result.WRONG_CODE:
        raise Refused("That code is wrong. Ask the class representative to read it again.")


# --- Alerts ------------------------------------------------------------------


def raise_alert(session, kind, reopen=False):
    alert, created = Alert.objects.get_or_create(
        session=session, trainer=session.trainer, class_starts_at=session.starts_at, kind=kind
    )
    if not created and reopen and alert.closed_at:
        alert.closed_at, alert.closed_by, alert.outcome = None, None, ""
        alert.created_at = timezone.now()
        alert.save()
        notices.on_alert(alert)
    if created:
        notices.on_alert(alert)
    return created


def close_alerts(session, kinds, outcome):
    session.alerts.filter(kind__in=kinds, closed_at=None).update(
        closed_at=timezone.now(), outcome=outcome
    )


def close_stale_alerts(session):
    """Close alerts about a trainer or time this class no longer has."""
    session.alerts.filter(closed_at=None).exclude(
        trainer=session.trainer, class_starts_at=session.starts_at
    ).update(closed_at=timezone.now(), outcome="Class was reassigned or moved")


def after_progress(session):
    """Close answered alerts and review breaches after attendance changes."""
    before = [Kind.NOT_CONFIRMED, Kind.DECLINED, Kind.NOT_ARRIVED]
    if session.arrived_at or session.started_at:
        close_alerts(session, before, "Trainer arrived")
    if session.started_at:
        close_alerts(session, [Kind.NOT_STARTED], "Class started")
    if session.ended_at:
        close_alerts(session, [Kind.NOT_FINISHED], "Checked out")
    evaluate(session)


def run_checks():
    """Raise alerts and breaches that are due. Returns (alerts, breaches) created."""
    now = timezone.now()
    alerts = breaches = 0
    active = ClassSession.objects.filter(status=Scheduled).select_related("trainer", "batch__project__college")

    waiting = active.filter(
        started_at=None, starts_at__lte=now + timedelta(hours=30), ends_at__gt=now
    )
    for session in waiting:
        if now >= session.starts_at:
            kinds = [Kind.NOT_STARTED]
        else:
            kinds = []
            quiet = not session.arrived_at and not session.declined_at
            if quiet and not session.confirmed_at and now >= confirm_deadline(session):
                kinds.append(Kind.NOT_CONFIRMED)
            if quiet and now >= session.starts_at - ARRIVE_BY:
                kinds.append(Kind.NOT_ARRIVED)
        for kind in kinds:
            alerts += raise_alert(session, kind)

    over = active.filter(ends_at__lte=now, ends_at__gte=now - LOOK_BACK).filter(
        Q(started_at=None) | Q(ended_at=None)
    )
    for session in over:
        if session.started_at and now > session.ends_at + TOLERANCE:
            alerts += raise_alert(session, Kind.NOT_FINISHED)
        if not session.breaches.filter(trainer=session.trainer).exists():
            breaches += evaluate(session) is not None
    return alerts, breaches


# --- Breaches ----------------------------------------------------------------


def _minutes(delta):
    """Whole minutes, rounded up, or 0 when within the tolerance."""
    return math.ceil(delta.total_seconds() / 60) if delta > TOLERANCE else 0


def find_faults(session, now):
    """What went wrong in this class, as Breach field values."""
    faults = {"late_minutes": 0, "early_minutes": 0, "no_show": False, "no_checkout": False}
    if session.status != Scheduled or session.assigned_at >= session.ends_at:
        return faults
    fair_notice = session.assigned_at <= session.starts_at - FAIR_NOTICE
    if session.started_at is None:
        warned_in_time = session.declined_at and session.declined_at <= confirm_deadline(session)
        faults["no_show"] = bool(now >= session.ends_at and fair_notice and not warned_in_time)
        return faults
    if fair_notice:
        faults["late_minutes"] = _minutes(session.started_at - session.starts_at)
    if session.ended_at:
        faults["early_minutes"] = _minutes(session.ends_at - session.ended_at)
    else:
        faults["no_checkout"] = now > session.ends_at + CHECKOUT_CLOSES
    return faults


@transaction.atomic
def evaluate(session):
    """Bring the breach record in line with the attendance. Returns the breach, if any."""
    now = timezone.now()
    _lock_trainer(session.trainer_id)
    faults = find_faults(session, now)
    breach = session.breaches.filter(trainer=session.trainer).first()
    if not any(faults.values()):
        if breach and breach.undecided:
            _cancel(breach, None, Breach.Cause.CORRECTED, "Attendance now shows no breach")
        return None
    if breach is None:
        breach = Breach(session=session, trainer=session.trainer)
    elif not breach.undecided and breach.cancel_cause != Breach.Cause.CORRECTED:
        return breach  # a person has already decided
    changed = breach.pk is None or any(getattr(breach, k) != v for k, v in faults.items())
    if changed or not breach.undecided:
        for name, value in faults.items():
            setattr(breach, name, value)
        breach.class_starts_at = session.starts_at
        breach.recorded_at = now  # the trainer gets the full time to dispute
        if not breach.undecided:
            breach.status, breach.cancel_cause, breach.decision_note = Breach.Status.OPEN, "", ""
            breach.decided_at = None
        breach.save()
        reassess_month(breach.trainer_id, breach.class_starts_at)
        breach.refresh_from_db()
        notices.on_breach(breach)
    return breach


def _lock_trainer(trainer_id):
    """Serialise changes to one trainer's breaches, whose amounts affect each other."""
    User.objects.select_for_update().get(pk=trainer_id)


def full_price(breach):
    worst = max(breach.late_minutes, breach.early_minutes)
    return Decimal("1.0") if breach.no_show or worst > HALF_DAY_LIMIT else Decimal("0.5")


def month_of(trainer_id, moment):
    local = timezone.localtime(moment)
    return Breach.objects.filter(
        trainer_id=trainer_id, class_starts_at__year=local.year, class_starts_at__month=local.month
    ).exclude(status=Breach.Status.CANCELLED).order_by("class_starts_at", "id")


def reassess_month(trainer_id, moment):
    """First breach of the month is a warning; the rest cost pay, at most a day per date."""
    per_date = {}
    for index, breach in enumerate(month_of(trainer_id, moment)):
        day = timezone.localdate(breach.class_starts_at)
        used = per_date.get(day, Decimal(0))
        if breach.undecided:
            amount = Decimal(0) if index == 0 else min(full_price(breach), 1 - used)
            amount = max(amount, Decimal(0))
            if amount != breach.deduction_days:
                breach.deduction_days = amount
                breach.save(update_fields=["deduction_days"])
        per_date[day] = used + breach.deduction_days


def can_dispute(breach):
    return breach.status == Breach.Status.OPEN and timezone.now() < breach.recorded_at + DISPUTE_WINDOW


@transaction.atomic
def dispute(pk, trainer, reason):
    _lock_trainer(trainer.pk)
    breach = Breach.objects.get(pk=pk, trainer=trainer)
    if not can_dispute(breach):
        raise Refused("The time to dispute this has passed.")
    breach.status, breach.dispute_reason = Breach.Status.DISPUTED, reason
    breach.disputed_at = timezone.now()
    breach.save()


def why_not_uphold(breach):
    """Reason the breach cannot be upheld yet, or an empty string."""
    if breach.status == Breach.Status.OPEN and can_dispute(breach):
        until = timezone.localtime(breach.recorded_at + DISPUTE_WINDOW)
        return f"The trainer can dispute this until {until:%d/%m/%Y %H:%M}."
    earlier = month_of(breach.trainer_id, breach.class_starts_at).filter(
        status__in=[Breach.Status.OPEN, Breach.Status.DISPUTED], class_starts_at__lt=breach.class_starts_at
    ).first()
    if earlier:
        at = timezone.localtime(earlier.class_starts_at)
        return f"Decide this trainer's earlier breach of {at:%d/%m/%Y %H:%M} first, as it affects the deduction."
    return ""


def _cancel(breach, user, cause, note):
    breach.status, breach.cancel_cause, breach.decision_note = Breach.Status.CANCELLED, cause, note
    breach.decided_by, breach.decided_at = user, timezone.now()
    breach.deduction_days = Decimal(0)
    breach.save()
    notices.on_decision(breach)
    reassess_month(breach.trainer_id, breach.class_starts_at)


@transaction.atomic
def decide(pk, user, uphold, cause="", note=""):
    trainer_id = Breach.objects.values_list("trainer_id", flat=True).get(pk=pk)
    _lock_trainer(trainer_id)
    breach = Breach.objects.select_related("trainer", "session__batch__project").get(pk=pk)
    if not breach.undecided:
        raise Refused("This breach has already been decided.")
    if uphold:
        reason = why_not_uphold(breach)
        if reason:
            raise Refused(reason)
        breach.status, breach.decision_note = Breach.Status.UPHELD, note
        breach.decided_by, breach.decided_at = user, timezone.now()
        breach.save()
        notices.on_decision(breach)
    else:
        _cancel(breach, user, cause, note)
    return breach


# --- Central team changes ----------------------------------------------------


def clear_progress(session):
    """Forget the previous trainer's or time slot's answers. Does not save."""
    session.assigned_at = timezone.now()
    session.confirmed_at = session.declined_at = session.arrived_at = None
    session.decline_reason = ""


def after_edit(session, old):
    """Apply the consequences of editing a class. `old` is the class before the edit."""
    now = timezone.now()
    if session.status != Scheduled:
        close_alerts(session, Kind.values, "Class cancelled")
        for breach in session.breaches.filter(status__in=[Breach.Status.OPEN, Breach.Status.DISPUTED]):
            _cancel(breach, None, Breach.Cause.CORRECTED, "Class cancelled")
        return
    replaced = old.trainer_id != session.trainer_id
    if replaced and old.status == Scheduled and now > old.starts_at + TOLERANCE:
        # The first trainer missed the start, so a substitute does not erase it.
        fair_notice = old.assigned_at <= old.starts_at - FAIR_NOTICE
        warned = old.declined_at and old.declined_at <= confirm_deadline(old)
        if fair_notice and not warned:
            _lock_trainer(old.trainer_id)
            breach, created = Breach.objects.get_or_create(
                session=session, trainer_id=old.trainer_id,
                defaults={"class_starts_at": old.starts_at, "no_show": True},
            )
            reassess_month(old.trainer_id, old.starts_at)
            if created:
                breach.refresh_from_db()
                notices.on_breach(breach)
    if replaced or old.starts_at != session.starts_at or old.status != session.status:
        clear_progress(session)
        session.save()
    close_stale_alerts(session)
