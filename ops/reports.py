"""Figures for the dashboard and the monthly trainer records.

Nothing here is stored. Every figure is worked out from the attendance, breaches,
vivas and content, so a corrected record corrects its report too.

- A class counts once its end time has passed. Cancelled classes never count.
- A class ran as planned if it was taken and has no breach, or only a cancelled one.
- Vivas count by their date, content by its submission deadline.
"""
import io
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, DateField, Exists, F, OuterRef, Q
from django.db.models.functions import TruncMonth
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font

from .models import Breach, ClassSession, MarkChange, Paper, Project, User, Viva

MONTHS_SHOWN = 6  # in the dashboard's chart
MONTHS_OFFERED = 24


# --- Months ------------------------------------------------------------------


def add_months(first, n):
    index = first.year * 12 + first.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)


def months():
    """The first day of each month a report can be opened for, newest first."""
    this = timezone.localdate().replace(day=1)
    return [add_months(this, -n) for n in range(MONTHS_OFFERED)]


def read_month(text):
    """The month written as 2027-03, or the current month if that is not offered."""
    offered = months()
    return next((m for m in offered if f"{m:%Y-%m}" == text), offered[0])


def _span(first, count=1):
    """The start of the month, and the start of the month after the last one."""
    return tuple(
        timezone.make_aware(datetime.combine(day, time())) for day in (first, add_months(first, count))
    )


def percent(part, whole):
    """Rounded down, so that 100% always means all of them."""
    return 100 * part // whole if whole else None


# --- What counts -------------------------------------------------------------


def due_classes(first, count=1):
    start, end = _span(first, count)
    return ClassSession.objects.filter(
        status=ClassSession.Status.SCHEDULED, starts_at__gte=start, starts_at__lt=end,
        ends_at__lte=timezone.now(),
    )


def live_breaches(first):
    start, end = _span(first)
    return Breach.objects.filter(class_starts_at__gte=start, class_starts_at__lt=end).exclude(
        status=Breach.Status.CANCELLED
    )


def due_vivas(first):
    """Vivas of the month whose marks are in, or should be."""
    return Viva.objects.filter(date__gte=first, date__lt=add_months(first, 1)).filter(
        Q(date__lt=timezone.localdate()) | Q(first_submitted_at__isnull=False)
    )


def due_papers(first):
    """Content whose deadline is in the month and that is in, or should be."""
    in_month, passed = Q(), Q(first_submitted_at__isnull=False)
    for kind, days in Paper.LEAD_DAYS.items():
        lead = timedelta(days=days)
        in_month |= Q(kind=kind, needed_on__gte=first + lead, needed_on__lt=add_months(first, 1) + lead)
        passed |= Q(kind=kind, needed_on__lt=timezone.localdate() + lead)
    return Paper.objects.filter(in_month).filter(passed)


def is_late(item):
    """For a viva or a paper: handed in after its deadline, or still not handed in."""
    return item.overdue or item.submitted_late


# --- Dashboard ---------------------------------------------------------------


def _ran_as_planned():
    breach = Breach.objects.filter(session=OuterRef("pk")).exclude(status=Breach.Status.CANCELLED)
    return Q(started_at__isnull=False) & ~Exists(breach)


def trend(first, college=None):
    """[(month, classes due, ran as planned, percent)] up to and including `first`."""
    start = add_months(first, 1 - MONTHS_SHOWN)
    classes = due_classes(start, MONTHS_SHOWN)
    if college:
        classes = classes.filter(batch__project__college=college)
    found = {
        row["month"]: row for row in classes.annotate(
            month=TruncMonth("starts_at", output_field=DateField())
        ).order_by().values("month").annotate(due=Count("pk"), good=Count("pk", filter=_ran_as_planned()))
    }
    rows = []
    for n in range(MONTHS_SHOWN):
        month = add_months(start, n)
        row = found.get(month, {"due": 0, "good": 0})
        rows.append((month, row["due"], row["good"], percent(row["good"], row["due"])))
    return rows


FIGURES = (
    "due", "good", "not_taken", "late", "early", "no_checkout", "breaches",
    "vivas", "vivas_late", "papers", "papers_late",
)


def project_rows(first, college=None):
    """One row of figures per project that is running or has something to report."""
    projects = Project.objects.select_related("college")
    if college:
        projects = projects.filter(college=college)
    rows = {p.pk: {"project": p, **dict.fromkeys(FIGURES, 0)} for p in projects}

    def add(items):
        for item in items:
            if item["project"] in rows:
                rows[item["project"]].update(item, project=rows[item["project"]]["project"])

    add(due_classes(first).order_by().values(project=F("batch__project")).annotate(
        due=Count("pk"), good=Count("pk", filter=_ran_as_planned()),
        not_taken=Count("pk", filter=Q(started_at=None)),  # whether or not anyone was at fault
    ))
    add(live_breaches(first).order_by().values(project=F("session__batch__project")).annotate(
        breaches=Count("pk"),
        late=Count("pk", filter=Q(late_minutes__gt=0)), early=Count("pk", filter=Q(early_minutes__gt=0)),
        no_checkout=Count("pk", filter=Q(no_checkout=True)),
    ))
    for name, items, project in (
        ("vivas", due_vivas(first).select_related("batch"), lambda v: v.batch.project_id),
        ("papers", due_papers(first), lambda p: p.project_id),
    ):
        for item in items:
            if project(item) in rows:
                rows[project(item)][name] += 1
                rows[project(item)][f"{name}_late"] += is_late(item)
    last = add_months(first, 1)
    shown = [
        row for row in rows.values()
        if any(row[f] for f in FIGURES) or (row["project"].start_date < last and row["project"].end_date >= first)
    ]
    for row in shown:
        row["percent"] = percent(row["good"], row["due"])
    # Worst first; projects with nothing due yet go last.
    return sorted(shown, key=lambda r: (r["percent"] is None, r["percent"], r["project"].code))


def totals(rows):
    total = {f: sum(row[f] for row in rows) for f in FIGURES}
    total["percent"] = percent(total["good"], total["due"])
    for name in ("vivas", "papers"):
        total[f"{name}_on_time"] = total[name] - total[f"{name}_late"]
        total[f"{name}_percent"] = percent(total[f"{name}_on_time"], total[name])
    return total


# --- Trainer records ---------------------------------------------------------

RECORD_FIGURES = (
    "due", "taken", "good", "late", "early", "no_show", "no_checkout", "warnings", "undecided",
    "vivas", "vivas_late", "vivas_returned", "marks_changed", "papers", "papers_late", "papers_returned",
)


def _time_taught(session):
    """Time between check-in and check-out that falls inside the timetable."""
    if not session.started_at or not session.ended_at:
        return timedelta(0)
    taught = min(session.ended_at, session.ends_at) - max(session.started_at, session.starts_at)
    return max(taught, timedelta(0))


def trainer_records(first, trainer=None):
    """One record per trainer for the month. Trainers who left appear if they did something."""
    people = User.objects.filter(role=User.Role.TRAINER)
    if trainer:
        people = people.filter(pk=trainer.pk)
    records = {
        person.pk: {
            "trainer": person, **dict.fromkeys(RECORD_FIGURES, 0),
            "taught": timedelta(0), "deduction": Decimal(0), "possible": Decimal(0),
        } for person in people
    }

    def owned(queryset, field="trainer"):
        """(record, item) pairs, leaving out authors and examiners who are not trainers."""
        for item in queryset.filter(**{f"{field}__in": people}):
            yield records[getattr(item, f"{field}_id")], item

    broken = set()
    for record, breach in owned(live_breaches(first)):
        broken.add((breach.session_id, breach.trainer_id))
        record["late"] += breach.late_minutes > 0
        record["early"] += breach.early_minutes > 0
        record["no_show"] += breach.no_show
        record["no_checkout"] += breach.no_checkout
        if breach.undecided:
            record["undecided"] += 1
            record["possible"] += breach.deduction_days
        else:
            record["deduction"] += breach.deduction_days
            record["warnings"] += not breach.deduction_days
    for record, session in owned(due_classes(first)):
        record["due"] += 1
        if session.started_at:
            record["taken"] += 1
            record["taught"] += _time_taught(session)
            record["good"] += (session.pk, session.trainer_id) not in broken
    for record, viva in owned(due_vivas(first)):
        record["vivas"] += 1
        record["vivas_late"] += is_late(viva)
        record["vivas_returned"] += viva.times_returned
    changed = MarkChange.objects.filter(
        status=MarkChange.Status.APPROVED, result__viva__in=due_vivas(first), result__viva__trainer__in=people
    )
    for row in changed.order_by().values("result__viva__trainer").annotate(n=Count("pk")):
        records[row["result__viva__trainer"]]["marks_changed"] = row["n"]
    for record, paper in owned(due_papers(first), "author"):
        record["papers"] += 1
        record["papers_late"] += is_late(paper)
        record["papers_returned"] += paper.times_returned

    over = timezone.localdate() >= add_months(first, 1)
    for record in records.values():
        record["percent"] = percent(record["good"], record["due"])
        record["hours"] = round(record["taught"].total_seconds() / 3600, 1)
        record["final"] = over and not record["undecided"]
        record["active"] = any(record[f] for f in RECORD_FIGURES) or bool(record["deduction"])
    shown = [r for r in records.values() if trainer or r["active"] or r["trainer"].is_active]
    # Those who most need a conversation come first.
    return sorted(shown, key=lambda r: (
        -(r["deduction"] + r["possible"]), r["percent"] is None, r["percent"], r["trainer"].full_name
    ))


def trainer_detail(trainer, first):
    """Everything behind one trainer's record, so that every figure can be checked."""
    return {
        "record": trainer_records(first, trainer)[0],
        "breaches": live_breaches(first).filter(trainer=trainer).select_related(
            "session__batch__project__college").order_by("class_starts_at"),
        "classes": due_classes(first).filter(trainer=trainer).select_related("batch__project__college"),
        "vivas": due_vivas(first).filter(trainer=trainer).select_related("batch__project").order_by("date"),
        "papers": due_papers(first).filter(author=trainer).select_related("project"),
    }


COLUMNS = [
    ("Code", lambda r: r["trainer"].trainer_code), ("Trainer", lambda r: r["trainer"].full_name),
    ("Classes due", "due"), ("Classes taken", "taken"), ("Hours taught", "hours"),
    ("Ran as planned", "good"), ("Ran as planned %", "percent"),
    ("Late starts", "late"), ("Early finishes", "early"), ("Missed", "no_show"),
    ("No check-out", "no_checkout"), ("Warnings", "warnings"), ("Deduction (days)", "deduction"),
    ("Breaches undecided", "undecided"), ("Possible further deduction (days)", "possible"),
    ("Vivas", "vivas"), ("Viva marks late", "vivas_late"), ("Vivas returned", "vivas_returned"),
    ("Marks changed after locking", "marks_changed"), ("Content due", "papers"),
    ("Content late", "papers_late"), ("Content returned", "papers_returned"),
    ("Status", lambda r: "Final" if r["final"] else "Not final"),
]


def build_excel(first, pilot):
    book = Workbook()
    sheet = book.active
    sheet.title = f"{first:%b %Y}"
    note = "Pilot: deductions are recorded but not applied to pay." if pilot else ""
    rows = [
        [f"Trainer records, {first:%B %Y}"],
        [f"Created {timezone.localtime():%d/%m/%Y %H:%M}. {note}".strip()], [],
        [title for title, _ in COLUMNS],
    ]
    heading = len(rows)
    for record in trainer_records(first):
        rows.append([record[key] if isinstance(key, str) else key(record) for _, key in COLUMNS])
    for y, row in enumerate(rows, start=1):
        for x, value in enumerate(row, start=1):
            cell = sheet.cell(y, x, value)
            if isinstance(value, str):
                cell.data_type = "s"  # a name starting with "=" must not become a formula
            if y in (1, heading):
                cell.font = Font(bold=True)
    for cell in sheet[heading]:
        sheet.column_dimensions[cell.column_letter].width = max(10, len(cell.value) + 2)
    sheet.column_dimensions["B"].width = 28
    sheet.freeze_panes = sheet.cell(heading + 1, 3)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
