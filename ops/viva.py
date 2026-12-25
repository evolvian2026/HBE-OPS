"""Viva marks: entry, automatic checks, verification, locking and later changes."""
import io
import math
import random
import statistics
from collections import Counter
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font

from . import notices
from .errors import Refused
from .models import MarkChange, Viva, VivaResult

SAMPLE_SHARE = 0.10
MARK_STEP = Decimal("0.5")
MIN_FOR_PATTERNS = 5  # fewer students than this say nothing about a pattern
MIN_FOR_OUTLIERS = 8
OUTLIER_DEVIATIONS = 2
SAME_TOTAL_SHARE = 0.5
ABSENT_SHARE = 0.3

Status = VivaResult.Status
Check = VivaResult.Check


class Conflict(Exception):
    """The result was changed on another device since this copy was loaded."""

    def __init__(self, result):
        self.result = result


def sync_students(viva):
    """Match an open viva to its batch. Results that are already marked are kept."""
    if viva.status != Viva.Status.OPEN:
        return
    wanted = set(viva.batch.students.values_list("pk", flat=True))
    present = set(viva.results.values_list("student_id", flat=True))
    VivaResult.objects.bulk_create(
        [VivaResult(viva=viva, student_id=pk) for pk in sorted(wanted - present)], ignore_conflicts=True
    )
    viva.results.filter(status=Status.PENDING).exclude(student_id__in=wanted).delete()


def clean_marks(criteria, absent, scores):
    """Return (status, scores, total), or refuse marks that cannot be right."""
    if absent:
        return Status.ABSENT, {}, None
    clean, total = {}, Decimal(0)
    if not isinstance(scores, dict):
        raise Refused("The marks could not be read.")
    for criterion in criteria:
        text = str(scores.get(str(criterion.pk), "")).strip()
        if not text:
            raise Refused(f"Enter marks for {criterion.name}.")
        try:
            marks = Decimal(text)
        except InvalidOperation:
            raise Refused(f"{criterion.name}: “{text[:20]}” is not a number.") from None
        if not marks.is_finite() or not 0 <= marks <= criterion.max_marks:
            raise Refused(f"{criterion.name} must be from 0 to {criterion.max_marks}.")
        if marks % MARK_STEP:
            raise Refused(f"{criterion.name}: use whole or half marks.")
        clean[str(criterion.pk)] = f"{marks.normalize():f}"
        total += marks
    return Status.MARKED, clean, total


def _locked_viva(pk, **filters):
    return Viva.objects.select_for_update(of=("self",)).select_related(
        "batch__project", "rubric"
    ).get(pk=pk, **filters)


@transaction.atomic
def save_result(viva_pk, trainer, result_pk, version, absent, scores, remarks):
    """Save one student's marks. Sending the same marks twice is harmless."""
    viva = _locked_viva(viva_pk, trainer=trainer)
    if viva.status != Viva.Status.OPEN:
        raise Refused("These marks have already been submitted.")
    if timezone.localdate() < viva.date:
        raise Refused("Marks can be entered from the day of the viva.")
    result = viva.results.filter(pk=result_pk).first()
    if result is None:
        raise Refused("This student is no longer in the batch.")
    status, clean, total = clean_marks(viva.rubric.criteria.all(), absent, scores)
    same = (result.status, result.scores, result.remarks) == (status, clean, remarks)
    if same:
        return result
    if result.version != version:
        raise Conflict(result)
    result.status, result.scores, result.total, result.remarks = status, clean, total, remarks
    result.version += 1
    if result.check_state:
        result.in_sample = True  # it was checked before, so the new marks must be too
    result.check_state, result.check_note, result.checked_by = Check.NONE, "", None
    result.save()
    return result


def find_flags(results, max_total):
    """Return ({result pk: [reasons]}, [warnings about the whole viva])."""
    marked = [r for r in results if r.status == Status.MARKED]
    totals = [float(r.total) for r in marked]
    flags, warnings = {}, []
    mean = statistics.fmean(totals) if totals else 0
    spread = statistics.pstdev(totals) if totals else 0
    for result, total in zip(marked, totals):
        reasons = []
        if total == max_total:
            reasons.append("Full marks")
        if total == 0:
            reasons.append("Zero marks")
        if len(marked) >= MIN_FOR_OUTLIERS and spread and abs(total - mean) > OUTLIER_DEVIATIONS * spread:
            reasons.append(f"Far {'above' if total > mean else 'below'} the average of {mean:.1f}")
        if reasons:
            flags[result.pk] = reasons
    if len(marked) >= MIN_FOR_PATTERNS:
        value, count = Counter(r.total for r in marked).most_common(1)[0]
        if count / len(marked) >= SAME_TOTAL_SHARE:
            warnings.append(f"{count} of {len(marked)} students have the same total, {value.normalize():f}")
    absent = len(results) - len(marked)
    if len(results) >= MIN_FOR_PATTERNS and absent / len(results) > ABSENT_SHARE:
        warnings.append(f"{absent} of {len(results)} students are marked absent")
    return flags, warnings


@transaction.atomic
def submit(viva_pk, trainer):
    viva = _locked_viva(viva_pk, trainer=trainer)
    if viva.status != Viva.Status.OPEN:
        raise Refused("These marks have already been submitted.")
    sync_students(viva)
    results = list(viva.results.all())
    if not results:
        raise Refused("This batch has no students.")
    pending = sum(r.status == Status.PENDING for r in results)
    if pending:
        raise Refused(f"{pending} students have no marks yet. Mark each one, or record them as absent.")
    problems = [r for r in results if r.check_state == Check.PROBLEM]
    flags, viva.warnings = find_flags(results, viva.rubric.total)
    for result in results:
        result.flags = flags.get(result.pk, [])
    # Keep the earlier sample, so resubmitting cannot swap a student out of it.
    plain = [r for r in results if not r.flags]
    short = math.ceil(len(plain) * SAMPLE_SHARE) - sum(r.in_sample for r in plain)
    if short > 0:
        for result in random.SystemRandom().sample([r for r in plain if not r.in_sample], short):
            result.in_sample = True
    for result in problems:
        # The trainer stands by these marks, so the central team must look again.
        result.in_sample, result.check_state = True, Check.NONE
    VivaResult.objects.bulk_update(results, ["flags", "in_sample", "check_state"], batch_size=500)
    viva.status = Viva.Status.SUBMITTED
    viva.first_submitted_at = viva.first_submitted_at or timezone.now()
    viva.save()


def _submitted_viva(pk):
    viva = _locked_viva(pk)
    if viva.status != Viva.Status.SUBMITTED:
        raise Refused("This viva is not waiting for checking.")
    return viva


@transaction.atomic
def record_check(viva_pk, result_pk, user, correct, note):
    viva = _submitted_viva(viva_pk)
    result = viva.results.get(pk=result_pk)
    if not correct and not note:
        raise Refused("Say what is wrong, so the trainer can fix it.")
    result.check_state = Check.CORRECT if correct else Check.PROBLEM
    result.check_note, result.checked_by = note, user
    result.save()


@transaction.atomic
def return_to_trainer(viva_pk, note):
    viva = _submitted_viva(viva_pk)
    if not note:
        raise Refused("Write a note telling the trainer what to fix.")
    viva.status, viva.return_note = Viva.Status.OPEN, note
    viva.times_returned += 1
    viva.save()
    notices.on_returned(viva.trainer, f"viva marks for {viva.title}", viva)


def why_not_lock(results):
    problems = sum(r.check_state == Check.PROBLEM for r in results)
    if problems:
        return f"{problems} with a problem. Return the marks to the trainer."
    left = sum(r.needs_check and not r.check_state for r in results)
    return f"{left} still to check." if left else ""


@transaction.atomic
def lock(viva_pk, user, note):
    viva = _submitted_viva(viva_pk)
    reason = why_not_lock(viva.results.all())
    if reason:
        raise Refused(f"The marks cannot be locked: {reason}")
    if viva.warnings and not note:
        raise Refused("Explain why the unusual pattern is acceptable, or return the marks.")
    viva.status, viva.lock_note, viva.return_note = Viva.Status.LOCKED, note, ""
    viva.locked_by, viva.locked_at = user, timezone.now()
    viva.save()


# --- Changes after locking ---------------------------------------------------


def snapshot(status, scores, total):
    return {"status": status, "scores": scores, "total": None if total is None else f"{total:f}"}


@transaction.atomic
def request_change(result_pk, user, absent, scores, reason):
    result = VivaResult.objects.select_for_update().get(pk=result_pk)
    if result.viva.status != Viva.Status.LOCKED:
        raise Refused("Only locked marks need a change request.")
    if result.changes.filter(status=MarkChange.Status.PENDING).exists():
        raise Refused("A change for this student is already waiting for approval.")
    status, clean, total = clean_marks(result.viva.rubric.criteria.all(), absent, scores)
    if (status, clean) == (result.status, result.scores):
        raise Refused("These are the same marks as before.")
    return MarkChange.objects.create(
        result=result, requested_by=user, reason=reason,
        old=snapshot(result.status, result.scores, result.total), new=snapshot(status, clean, total),
    )


@transaction.atomic
def decide_change(change_pk, user, approve, note):
    change = MarkChange.objects.select_for_update().get(pk=change_pk)
    if change.status != MarkChange.Status.PENDING:
        raise Refused("This request has already been decided.")
    if change.requested_by_id == user.pk:
        raise Refused("Someone other than the person who asked must decide.")
    if not approve and not note:
        raise Refused("Give a reason for rejecting.")
    change.status = MarkChange.Status.APPROVED if approve else MarkChange.Status.REJECTED
    change.decided_by, change.decided_at, change.decision_note = user, timezone.now(), note
    change.save()
    if approve:
        result = VivaResult.objects.select_for_update().get(pk=change.result_id)
        result.status, result.scores = change.new["status"], change.new["scores"]
        result.total = None if change.new["total"] is None else Decimal(change.new["total"])
        result.version += 1
        result.save()
    return change


# --- Export ------------------------------------------------------------------


def build_excel(viva):
    criteria = list(viva.rubric.criteria.all())
    book = Workbook()
    sheet = book.active
    sheet.title = "Viva marks"
    locked = timezone.localtime(viva.locked_at)
    rows = [
        ["College", viva.batch.project.college.name],
        ["Batch", str(viva.batch)],
        ["Viva", viva.title],
        ["Date", f"{viva.date:%d/%m/%Y}"],
        ["Examiner", str(viva.trainer)],
        ["Locked", f"{locked:%d/%m/%Y %H:%M} by {viva.locked_by}"],
        [],
        ["Roll No", "Name", *[f"{c.name} ({c.max_marks})" for c in criteria], f"Total ({viva.rubric.total})", "Status"],
    ]
    heading = len(rows)
    for result in viva.results.select_related("student"):
        marks = [Decimal(result.scores[str(c.pk)]) if str(c.pk) in result.scores else None for c in criteria]
        rows.append([
            result.student.roll_no, result.student.name, *marks, result.total, result.get_status_display(),
        ])
    for y, row in enumerate(rows, start=1):
        for x, value in enumerate(row, start=1):
            cell = sheet.cell(y, x, value)
            if isinstance(value, str):
                cell.data_type = "s"  # a name starting with "=" must not become a formula
            if y == heading:
                cell.font = Font(bold=True)
    for letter in "ABCDEFGHIJ":
        sheet.column_dimensions[letter].width = 22
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
