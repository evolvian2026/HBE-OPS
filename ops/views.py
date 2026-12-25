import copy
import math
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import attendance, importer, samples
from .auth import admin_only, operations_only, trainer_only
from .forms import (
    AttendanceForm, CollegeForm, DecisionForm, DisputeForm, ReasonForm, SessionForm, StaffForm,
    StudentForm, UploadForm,
)
from .models import (
    Alert, AuditLog, Batch, Breach, ClassSession, College, ImportRun, Project, Student, User, new_token,
)

Scheduled = ClassSession.Status.SCHEDULED


def log(request, action, detail=""):
    AuditLog.objects.create(actor=request.user, action=action, detail=detail)


def sessions():
    return ClassSession.objects.select_related("batch__project__college", "trainer")


def page_of(request, queryset, size=50):
    return Paginator(queryset, size).get_page(request.GET.get("page"))


def home(request):
    user = request.user
    today = timezone.localdate()
    if user.role == User.Role.TRAINER:
        upcoming = sessions().filter(
            trainer=user, starts_at__date__gte=today, starts_at__date__lte=today + timedelta(days=7)
        )
        for session in upcoming:
            session.actions = attendance.open_actions(session)
        return render(request, "ops/home_trainer.html", {
            "sessions": upcoming, "today": today,
            "breach_count": user.breaches.filter(status=Breach.Status.OPEN).count(),
        })
    if user.role == User.Role.REVIEWER:
        return render(request, "ops/home_reviewer.html")

    attendance.run_checks()  # keeps this page right even if the scheduled check is not running
    trainers = User.objects.filter(role=User.Role.TRAINER, is_active=True)
    counts = [
        ("Projects", Project.objects.count(), "projects"),
        ("Batches", Batch.objects.count(), "projects"),
        ("Students", Student.objects.count(), "projects"),
        ("Active trainers", trainers.count(), "trainers"),
    ]
    todo = []
    empty = Batch.objects.filter(students=None).select_related("project")
    idle = Batch.objects.exclude(
        sessions__in=ClassSession.objects.filter(status=Scheduled, starts_at__gte=timezone.now())
    ).filter(project__end_date__gte=today).select_related("project")
    waiting = trainers.filter(last_login=None).count()
    if empty:
        todo.append(("Batches with no students", ", ".join(map(str, empty)), reverse("imports")))
    if idle:
        todo.append(("Batches with no upcoming classes", ", ".join(map(str, idle)), reverse("imports")))
    no_location = [c for c in College.objects.all() if not c.has_location]
    if no_location:
        todo.append(("Colleges with no campus location", ", ".join(map(str, no_location)), reverse("colleges")))
    if waiting:
        todo.append(("Trainers who have never logged in", str(waiting), reverse("trainers") + "?waiting=1"))
    return render(request, "ops/home_operations.html", {
        "counts": counts, "todo": todo, "today": today,
        "alerts": sorted(
            Alert.objects.filter(closed_at=None).select_related("session__batch__project__college", "trainer"),
            key=lambda a: not a.escalated,
        ),
        "undecided": Breach.objects.filter(status__in=["open", "disputed"]).count(),
        "sessions": sessions().filter(starts_at__date=today),
    })


@operations_only
def projects(request):
    items = Project.objects.select_related("college").annotate(
        batch_count=Count("batches", distinct=True), student_count=Count("batches__students", distinct=True)
    )
    return render(request, "ops/projects.html", {"projects": items})


@operations_only
def project_detail(request, pk):
    project = get_object_or_404(Project.objects.select_related("college"), pk=pk)
    batches = project.batches.annotate(student_count=Count("students"))
    query = request.GET.get("q", "").strip()
    batch_id = request.GET.get("batch", "")
    students = Student.objects.filter(batches__project=project).prefetch_related("batches").distinct()
    if query:
        students = students.filter(Q(name__icontains=query) | Q(roll_no__icontains=query))
    if batch_id.isdigit():
        students = students.filter(batches=int(batch_id))
    return render(request, "ops/project_detail.html", {
        "project": project, "batches": batches, "page": page_of(request, students),
        "query": query, "batch_id": batch_id,
    })


def describe_changes(form):
    """Old and new values of the changed fields, for the activity log."""
    def show(value):
        if hasattr(value, "strftime"):
            return f"{timezone.localtime(value):%d/%m/%Y %H:%M}"
        if isinstance(value, (list, tuple)) or hasattr(value, "all"):
            return ", ".join(sorted(str(v) for v in value))
        return str(value)

    parts = []
    for name in form.changed_data:
        old = form.initial.get(name, "")
        if name == "trainer":
            old = User.objects.filter(pk=old).first() or ""
        parts.append(f"{form[name].label}: “{show(old)}” → “{show(form.cleaned_data[name])}”")
    return "; ".join(parts)


@operations_only
def student_edit(request, pk):
    student = get_object_or_404(Student.objects.select_related("college"), pk=pk)
    title = str(student)
    form = StudentForm(request.POST or None, instance=student)
    if request.method == "POST" and form.is_valid():
        detail = describe_changes(form)
        with transaction.atomic():
            form.save()
            log(request, "Student edited", f"{title} ({student.college}): {detail or 'no changes'}")
        messages.success(request, "Student saved.")
        return redirect("project_detail", pk=form.cleaned_data["batches"][0].project_id)
    return render(request, "ops/form.html", {"form": form, "title": title, "subtitle": student.college})


@operations_only
def timetable(request):
    try:
        day = date.fromisoformat(request.GET.get("date", ""))
    except ValueError:
        day = timezone.localdate()
    try:
        previous, following = day - timedelta(days=1), day + timedelta(days=1)
    except OverflowError:
        raise Http404 from None
    return render(request, "ops/timetable.html", {
        "day": day, "previous": previous, "following": following,
        "sessions": sessions().filter(starts_at__date=day),
    })


@operations_only
def session_edit(request, pk):
    session = get_object_or_404(sessions(), pk=pk)
    title = str(session)
    old = copy.copy(session)
    form = SessionForm(request.POST or None, instance=session)
    if request.method == "POST" and form.is_valid():
        detail = describe_changes(form)
        with transaction.atomic():
            form.save()
            attendance.after_edit(session, old)
            log(request, "Class edited", f"{title}: {detail or 'no changes'}")
        messages.success(request, "Class saved.")
        day = timezone.localdate(session.starts_at)
        return redirect(f"{reverse('timetable')}?date={day.isoformat()}")
    return render(request, "ops/form.html", {"form": form, "title": title, "subtitle": "Edit or cancel this class"})


@operations_only
def trainers(request):
    query = request.GET.get("q", "").strip()
    waiting = request.GET.get("waiting") == "1"
    people = User.objects.filter(role=User.Role.TRAINER).order_by("trainer_code")
    if query:
        people = people.filter(
            Q(full_name__icontains=query) | Q(trainer_code__icontains=query) | Q(subjects__icontains=query)
        )
    if waiting:
        people = people.filter(last_login=None, is_active=True)
    return render(request, "ops/trainers.html", {"page": page_of(request, people), "query": query, "waiting": waiting})


@admin_only
def staff(request):
    form = StaffForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        person = form.save(commit=False)
        person.set_unusable_password()
        with transaction.atomic():
            person.save()
            log(request, "Staff added", f"{person} ({person.get_role_display()})")
        messages.success(request, f"{person} added. Now create their login link.")
        return redirect("staff")
    people = User.objects.exclude(role=User.Role.TRAINER).order_by("role", "full_name")
    return render(request, "ops/staff.html", {"form": form, "people": people})


def manageable_person(request, pk):
    """Central team members manage trainers only; an admin manages everyone."""
    person = get_object_or_404(User, pk=pk)
    if person.role != User.Role.TRAINER and not request.user.is_platform_admin:
        raise PermissionDenied
    return person


@never_cache
@require_POST
@operations_only
def login_link(request, pk):
    person = manageable_person(request, pk)
    if not person.is_active:
        messages.error(request, f"{person} is deactivated.")
        return redirect("trainers" if person.role == User.Role.TRAINER else "staff")
    path = reverse("set_password", args=[
        urlsafe_base64_encode(force_bytes(person.pk)), default_token_generator.make_token(person),
    ])
    log(request, "Login link created", str(person))
    return render(request, "ops/login_link.html", {"person": person, "link": request.build_absolute_uri(path)})


@require_POST
@operations_only
def toggle_active(request, pk):
    person = manageable_person(request, pk)
    if person == request.user:
        messages.error(request, "You cannot deactivate yourself.")
    else:
        person.is_active = not person.is_active
        person.save(update_fields=["is_active"])
        state = "activated" if person.is_active else "deactivated"
        log(request, f"Person {state}", str(person))
        messages.success(request, f"{person} {state}.")
        if not person.is_active:
            left = person.sessions.filter(status=Scheduled, starts_at__gte=timezone.now()).count()
            if left:
                messages.warning(request, f"{person} still has {left} upcoming classes. Assign another trainer.")
    return redirect("trainers" if person.role == User.Role.TRAINER else "staff")


@operations_only
def imports(request):
    form = UploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        kind, upload = form.cleaned_data["kind"], form.cleaned_data["file"]
        try:
            if upload.size > importer.MAX_BYTES:
                raise importer.FileProblem("The file is larger than 5 MB. Split it into smaller files.")
            rows = importer.read_file(kind, upload.name, upload.read())
        except importer.FileProblem as exc:
            form.add_error("file", str(exc))
        else:
            run = ImportRun.objects.create(
                kind=kind, file_name=upload.name[:255], uploaded_by=request.user, rows=rows
            )
            return redirect("import_preview", pk=run.pk)
    guides = [(kind, label, importer.COLUMNS[kind]) for kind, label in ImportRun.Kind.choices]
    recent = ImportRun.objects.select_related("uploaded_by").defer("rows")[:15]
    return render(request, "ops/imports.html", {"form": form, "guides": guides, "recent": recent})


@operations_only
def import_preview(request, pk):
    run = get_object_or_404(ImportRun, pk=pk)
    if run.status != ImportRun.Status.PREVIEW:
        messages.info(request, f"“{run.file_name}” is already {run.get_status_display().lower()}.")
        return redirect("imports")
    if request.method == "POST":
        try:
            return finish_import(request, pk)
        except IntegrityError:
            messages.error(request, "Someone changed the same data at the same time. Nothing was saved. Try again.")
            return redirect("import_preview", pk=pk)
    return render(request, "ops/import_preview.html", {
        "run": run, "report": importer.check(run.kind, run.rows), "total": len(run.rows),
    })


@transaction.atomic
def finish_import(request, pk):
    # Locking the run stops a double click from importing twice.
    run = get_object_or_404(ImportRun.objects.select_for_update(), pk=pk)
    if run.status != ImportRun.Status.PREVIEW:
        return redirect("imports")
    if request.POST.get("action") == "discard":
        run.status, run.rows = ImportRun.Status.DISCARDED, []
        run.save()
        messages.info(request, "Import discarded. Nothing was saved.")
        return redirect("imports")
    report = importer.apply(run.kind, run.rows)
    if not report.ok:
        messages.error(request, "Nothing was imported. Fix the errors below and upload the file again.")
        return redirect("import_preview", pk=pk)
    run.status, run.rows, run.summary = ImportRun.Status.APPLIED, [], report.summary
    run.save()
    detail = f"{run.get_kind_display()} from {run.file_name}: {report.summary}"
    log(request, "Import", "\n".join([detail, *report.changes]))
    messages.success(request, f"{run.get_kind_display()} imported: {report.summary}.")
    return redirect("imports")


@operations_only
def import_file(request, kind, variant):
    if kind not in ImportRun.Kind.values:
        raise Http404
    today = timezone.localdate()
    if variant == "template":
        rows = []
    elif variant == "sample":
        rows = samples.sample_rows(kind, today)
    elif variant == "with-errors" and kind == ImportRun.Kind.STUDENTS:
        rows = samples.broken_student_rows(today)
    else:
        raise Http404
    return HttpResponse(
        importer.build_workbook(kind, rows),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{kind}-{variant}.xlsx"'},
    )


@admin_only
def activity(request):
    return render(request, "ops/activity.html", {"page": page_of(request, AuditLog.objects.select_related("actor"))})


@trainer_only
def my_batch(request, pk):
    """Trainers see names and roll numbers of batches they teach, not contacts."""
    own = Batch.objects.filter(
        sessions__in=ClassSession.objects.filter(trainer=request.user, status=Scheduled)
    ).select_related("project__college").distinct()
    batch = get_object_or_404(own, pk=pk)
    return render(request, "ops/my_batch.html", {"batch": batch, "students": batch.students.all()})


# --- Class discipline: central team ------------------------------------------


@never_cache
@operations_only
def session_detail(request, pk):
    session = get_object_or_404(sessions(), pk=pk)
    return render(request, "ops/session_detail.html", {
        "s": session, "attempts": session.attempts.select_related("trainer"),
        "alerts": session.alerts.select_related("trainer", "closed_by"),
        "breaches": session.breaches.select_related("trainer"),
    })


@operations_only
def attendance_edit(request, pk):
    session = get_object_or_404(sessions(), pk=pk)
    decided = session.breaches.filter(trainer=session.trainer).exclude(
        status__in=["open", "disputed"]
    ).exclude(cancel_cause=Breach.Cause.CORRECTED)
    if session.status != Scheduled or decided.exists():
        messages.error(request, "Attendance is locked: the class was cancelled or its breach is already decided.")
        return redirect("session_detail", pk=pk)
    form = AttendanceForm(request.POST or None, session=session)
    if request.method == "POST" and form.is_valid():
        detail = describe_changes(form)
        with transaction.atomic():
            session = get_object_or_404(sessions().select_for_update(of=("self",)), pk=pk)
            session.started_at = form.cleaned_data["started_at"]
            session.ended_at = form.cleaned_data["ended_at"]
            session.manual_reason = form.cleaned_data["reason"]
            session.save()
            attendance.after_progress(session)
            log(request, "Attendance entered by hand", f"{session}, {session.trainer}: {detail}")
        messages.success(request, "Attendance saved.")
        return redirect("session_detail", pk=pk)
    return render(request, "ops/form.html", {
        "form": form, "title": "Enter attendance by hand", "subtitle": f"{session}, {session.trainer}",
    })


@require_POST
@operations_only
def alert_close(request, pk):
    alert = get_object_or_404(Alert, pk=pk)
    form = ReasonForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Say what was done before closing the alert.")
    elif alert.closed_at is None:
        alert.closed_at, alert.closed_by = timezone.now(), request.user
        alert.outcome = form.cleaned_data["reason"]
        alert.save()
        messages.success(request, "Alert closed.")
    return redirect("session_detail", pk=alert.session_id)


@operations_only
def colleges(request):
    return render(request, "ops/colleges.html", {"colleges": College.objects.all()})


@operations_only
def college_edit(request, pk):
    college = get_object_or_404(College, pk=pk)
    form = CollegeForm(request.POST or None, instance=college)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            log(request, "Campus location edited", f"{college}: {describe_changes(form) or 'no changes'}")
        messages.success(request, "Campus location saved.")
        return redirect("colleges")
    return render(request, "ops/form.html", {"form": form, "title": college, "subtitle": "Campus location for check-in"})


@never_cache
@operations_only
def rep_link(request, pk):
    batch = get_object_or_404(Batch.objects.select_related("project__college"), pk=pk)
    if request.method == "POST":
        batch.rep_token = new_token()
        batch.save(update_fields=["rep_token"])
        log(request, "Representative link replaced", str(batch))
        messages.success(request, "New link created. The old one no longer works.")
        return redirect("rep_link", pk=pk)
    link = request.build_absolute_uri(reverse("rep_page", args=[batch.rep_token]))
    return render(request, "ops/rep_link.html", {"batch": batch, "link": link})


@operations_only
def breaches(request):
    attendance.run_checks()
    status = request.GET.get("status", "undecided")
    items = Breach.objects.select_related("trainer", "session__batch__project__college")
    if status == "undecided":
        items = items.filter(status__in=["open", "disputed"])
    elif status in Breach.Status.values:
        items = items.filter(status=status)
    query = request.GET.get("q", "").strip()
    if query:
        items = items.filter(Q(trainer__full_name__icontains=query) | Q(trainer__trainer_code__iexact=query))
    return render(request, "ops/breaches.html", {
        "page": page_of(request, items), "status": status, "query": query,
        "choices": [("undecided", "Undecided"), ("all", "All"), *Breach.Status.choices],
    })


@operations_only
def breach_detail(request, pk):
    breach = get_object_or_404(
        Breach.objects.select_related("trainer", "session__batch__project__college", "decided_by"), pk=pk
    )
    form = DecisionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            with transaction.atomic():
                breach = attendance.decide(
                    pk, request.user, data["decision"] == "uphold", data["cause"], data["note"]
                )
                log(request, f"Breach {breach.status}",
                    f"{breach.trainer}, {breach.session}: {breach.what}. {breach.consequence}. {data['note']}")
        except attendance.Refused as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f"Breach {breach.status}.")
        return redirect("breach_detail", pk=pk)
    return render(request, "ops/breach_detail.html", {
        "b": breach, "form": form, "wait": breach.undecided and attendance.why_not_uphold(breach),
    })


# --- Class representative ----------------------------------------------------


@never_cache
@login_not_required
def rep_page(request, token):
    batch = get_object_or_404(Batch.objects.select_related("project__college"), rep_token=token)
    now = timezone.now()
    today = sessions().filter(batch=batch, status=Scheduled, starts_at__date=timezone.localdate())
    for s in today:
        s.show_start = s.starts_at - attendance.START_OPENS <= now < s.ends_at and not s.started_at
        s.show_end = bool(s.started_at) and not s.ended_at and now <= s.ends_at + attendance.CHECKOUT_CLOSES
    return render(request, "ops/rep_page.html", {"batch": batch, "sessions": today})


# --- Trainer -----------------------------------------------------------------


def read_position(data):
    try:
        position = tuple(float(data.get(k, "")) for k in ("latitude", "longitude", "accuracy"))
    except ValueError:
        return None
    if not all(map(math.isfinite, position)) or abs(position[0]) > 90 or abs(position[1]) > 180:
        return None
    return position


@never_cache
@trainer_only
def my_class(request, pk):
    session = get_object_or_404(sessions(), pk=pk, trainer=request.user, status=Scheduled)
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "confirm":
                attendance.confirm(pk, request.user)
                messages.success(request, "Thank you. Your class is confirmed.")
            elif action == "decline":
                form = ReasonForm(request.POST)
                if not form.is_valid():
                    raise attendance.Refused("Give a reason so the central team can arrange a substitute.")
                attendance.decline(pk, request.user, form.cleaned_data["reason"])
                messages.warning(request, "The central team has been told that you can't come.")
            elif action in attendance.Action.values:
                attendance.check(
                    pk, request.user, action, read_position(request.POST), request.POST.get("code", "")
                )
                messages.success(request, {
                    "arrive": "Arrival recorded.", "start": "Class started.", "finish": "Class finished.",
                }[action])
        except attendance.Refused as exc:
            messages.error(request, str(exc))
        return redirect("my_class", pk=pk)
    return render(request, "ops/my_class.html", {
        "s": session, "actions": attendance.open_actions(session),
        "opens": session.starts_at - attendance.START_OPENS,
        "breach": session.breaches.filter(trainer=request.user).first(),
        "early": timezone.now() < session.ends_at - attendance.TOLERANCE,
    })


@trainer_only
def my_breaches(request):
    items = request.user.breaches.select_related("session__batch__project__college")
    page = page_of(request, items)
    for breach in page:
        breach.can_dispute = attendance.can_dispute(breach)
        breach.dispute_until = breach.recorded_at + attendance.DISPUTE_WINDOW
    return render(request, "ops/my_breaches.html", {"page": page})


@trainer_only
def my_dispute(request, pk):
    breach = get_object_or_404(request.user.breaches.select_related("session__batch__project"), pk=pk)
    form = DisputeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            attendance.dispute(pk, request.user, form.cleaned_data["reason"])
            messages.success(request, "Your dispute was sent to the central team.")
        except attendance.Refused as exc:
            messages.error(request, str(exc))
        return redirect("my_breaches")
    at = timezone.localtime(breach.class_starts_at)
    return render(request, "ops/form.html", {
        "form": form, "title": "Dispute a breach", "subtitle": f"{breach.session}, {at:%d/%m/%Y %H:%M}: {breach.what}",
    })
