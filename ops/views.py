import copy
import json
import math
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required, login_required
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Case, Count, Q, When
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from . import attendance, content, importer, reports, samples, server, viva as marks, whatsapp
from .auth import admin_only, operations_only, roles_required, trainer_only
from .errors import Refused
from .forms import (
    AttendanceForm, BlueprintForm, BlueprintRows, CollegeForm, DecisionForm, DisputeForm, PaperForm,
    PaperUploadForm, QuestionForm, ReasonForm, RubricForm, SessionForm, StaffForm, StudentForm,
    UploadForm, VivaForm,
)
from .models import (
    Alert, AuditLog, Batch, Blueprint, Breach, ClassSession, College, ImportRun, MarkChange, Message, Paper,
    Project, Rubric, Student, User, Viva, VivaResult, new_token,
)

Scheduled = ClassSession.Status.SCHEDULED


def log(request, action, detail=""):
    AuditLog.objects.create(actor=request.user, action=action, detail=detail)


def sessions():
    return ClassSession.objects.select_related("batch__project__college", "trainer")


def page_of(request, queryset, size=50):
    return Paginator(queryset, size).get_page(request.GET.get("page"))


@never_cache
@login_not_required
def health(request):
    """For an outside monitor: is the app up, with its database and its every-minute check?"""
    try:
        User.objects.exists()
    except DatabaseError:
        return HttpResponse("database not reachable", status=503, content_type="text/plain")
    if server.checks_stopped():
        return HttpResponse("class check stopped", status=503, content_type="text/plain")
    return HttpResponse("ok", content_type="text/plain")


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
            "vivas": user.vivas.filter(status=Viva.Status.OPEN, date__lte=today + timedelta(days=7))
            .select_related("batch__project__college").order_by("date"),
            "papers": user.papers.filter(status=Paper.Status.DRAFT).select_related("project"),
            "breach_count": user.breaches.filter(status=Breach.Status.OPEN).count(),
        })
    if user.role == User.Role.REVIEWER:
        return papers(request)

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
    overdue = Viva.objects.filter(
        status=Viva.Status.OPEN, first_submitted_at=None, date__lt=today
    ).select_related("batch__project", "trainer")
    if overdue:
        names = "; ".join(f"{v}, {v.trainer}" for v in overdue)
        todo.insert(0, ("Viva marks overdue", names, reverse("vivas") + "?status=open"))
    to_check = Viva.objects.filter(status=Viva.Status.SUBMITTED).count()
    if to_check:
        todo.append(("Vivas waiting for checking", str(to_check), reverse("vivas") + "?status=submitted"))
    asked = MarkChange.objects.filter(status=MarkChange.Status.PENDING).count()
    if asked:
        todo.append(("Requests to change locked marks", str(asked), reverse("mark_changes")))
    late = [p for p in Paper.objects.filter(
        status=Paper.Status.DRAFT, first_submitted_at=None
    ).select_related("project", "author") if p.overdue]
    if late:
        names = "; ".join(f"{p}, {p.author}" for p in late)
        todo.insert(0, ("Content overdue", names, reverse("papers") + "?status=draft"))
    urgent = Paper.objects.filter(
        status__in=[Paper.Status.DRAFT, Paper.Status.REVIEW], needed_on__lte=today + timedelta(days=3)
    ).exclude(pk__in=[p.pk for p in late]).select_related("project")
    if urgent:
        todo.insert(0, ("Content needed within 3 days but not approved", "; ".join(map(str, urgent)), reverse("papers")))
    ready = Paper.objects.filter(status=Paper.Status.APPROVED).count()
    if ready:
        todo.append(("Approved content to release", str(ready), reverse("papers") + "?status=approved"))
    if waiting:
        todo.append(("Trainers who have never logged in", str(waiting), reverse("trainers") + "?waiting=1"))
    silent = whatsapp.people_without().count()
    if silent:
        todo.append((
            "People who have not agreed to WhatsApp messages", str(silent), reverse("messages") + "?show=people"
        ))
    todo = [(label, detail, reverse("messages") + "?show=problems") for label, detail in whatsapp.health()] + todo
    todo = [(label, detail, "") for label, detail in server.problems()] + todo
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
        except Refused as exc:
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
                    raise Refused("Give a reason so the central team can arrange a substitute.")
                attendance.decline(pk, request.user, form.cleaned_data["reason"])
                messages.warning(request, "The central team has been told that you can't come.")
            elif action in attendance.Action.values:
                attendance.check(
                    pk, request.user, action, read_position(request.POST), request.POST.get("code", "")
                )
                messages.success(request, {
                    "arrive": "Arrival recorded.", "start": "Class started.", "finish": "Class finished.",
                }[action])
        except Refused as exc:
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
        except Refused as exc:
            messages.error(request, str(exc))
        return redirect("my_breaches")
    at = timezone.localtime(breach.class_starts_at)
    return render(request, "ops/form.html", {
        "form": form, "title": "Dispute a breach", "subtitle": f"{breach.session}, {at:%d/%m/%Y %H:%M}: {breach.what}",
    })


# --- Viva marks: central team ------------------------------------------------


def all_vivas():
    return Viva.objects.select_related("batch__project__college", "trainer", "rubric", "locked_by")


def with_marks(results, criteria):
    """Attach each result's marks in the order of the criteria, for tables."""
    results = list(results)
    for result in results:
        result.marks = [result.scores.get(str(c.pk), "") for c in criteria]
    return results


@operations_only
def vivas(request):
    items = all_vivas().annotate(
        total_students=Count("results"),
        done=Count("results", filter=~Q(results__status=VivaResult.Status.PENDING)),
    )
    status = request.GET.get("status", "")
    if status in Viva.Status.values:
        items = items.filter(status=status)
    return render(request, "ops/vivas.html", {
        "page": page_of(request, items), "status": status, "choices": Viva.Status.choices,
    })


@operations_only
def viva_edit(request, pk=None):
    viva = get_object_or_404(all_vivas(), pk=pk) if pk else None
    if viva and viva.status != Viva.Status.OPEN:
        messages.error(request, "Submitted marks cannot be edited here. Return them to the trainer first.")
        return redirect("viva_detail", pk=pk)
    if not Rubric.objects.exists():
        messages.info(request, "Create a rubric first.")
        return redirect("rubric_new")
    form = VivaForm(request.POST or None, instance=viva)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            viva = form.save()
            marks.sync_students(viva)
            log(request, "Viva edited" if pk else "Viva created", f"{viva}, {viva.date:%d/%m/%Y}, {viva.trainer}")
        messages.success(request, "Viva saved.")
        return redirect("viva_detail", pk=viva.pk)
    return render(request, "ops/form.html", {
        "form": form, "title": viva or "New viva", "subtitle": "Marks are due on the day of the viva.",
    })


@require_POST
@operations_only
def viva_delete(request, pk):
    with transaction.atomic():
        viva = get_object_or_404(Viva.objects.select_for_update(), pk=pk)
        if viva.status != Viva.Status.OPEN or viva.results.exclude(status=VivaResult.Status.PENDING).exists():
            messages.error(request, "This viva already has marks, so it cannot be deleted.")
            return redirect("viva_detail", pk=pk)
        log(request, "Viva deleted", str(viva))
        viva.delete()
    messages.success(request, "Viva deleted.")
    return redirect("vivas")


@operations_only
def viva_detail(request, pk):
    viva = get_object_or_404(all_vivas(), pk=pk)
    if request.method == "POST":
        action, note = request.POST.get("action"), request.POST.get("note", "").strip()[:300]
        try:
            if action in ("correct", "problem"):
                result_pk = request.POST.get("result", "")
                result = get_object_or_404(viva.results, pk=result_pk if result_pk.isdigit() else 0)
                marks.record_check(pk, result.pk, request.user, action == "correct", note)
                return redirect(f"{reverse('viva_detail', args=[pk])}#to-check")
            if action == "return":
                with transaction.atomic():
                    marks.return_to_trainer(pk, note)
                    log(request, "Viva marks returned", f"{viva}: {note}")
                messages.success(request, "Returned to the trainer.")
            elif action == "lock":
                with transaction.atomic():
                    marks.lock(pk, request.user, note)
                    log(request, "Viva marks locked", f"{viva}. {note}")
                messages.success(request, "Marks locked.")
        except Refused as exc:
            messages.error(request, str(exc))
        return redirect("viva_detail", pk=pk)
    marks.sync_students(viva)
    criteria = list(viva.rubric.criteria.all())
    results = with_marks(viva.results.select_related("student", "checked_by"), criteria)
    return render(request, "ops/viva_detail.html", {
        "v": viva, "criteria": criteria, "results": results,
        "done": sum(r.status != VivaResult.Status.PENDING for r in results),
        "to_check": [r for r in results if r.needs_check] if viva.status == Viva.Status.SUBMITTED else [],
        "wait": marks.why_not_lock(results),
    })


@operations_only
def viva_print(request, pk):
    viva = get_object_or_404(all_vivas(), pk=pk, status=Viva.Status.LOCKED)
    criteria = list(viva.rubric.criteria.all())
    return render(request, "ops/viva_print.html", {
        "v": viva, "criteria": criteria, "now": timezone.now(),
        "results": with_marks(viva.results.select_related("student"), criteria),
    })


@operations_only
def viva_excel(request, pk):
    viva = get_object_or_404(all_vivas(), pk=pk, status=Viva.Status.LOCKED)
    log(request, "Viva marks downloaded", str(viva))
    return HttpResponse(
        marks.build_excel(viva),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="viva-marks-{viva.pk}.xlsx"'},
    )


@operations_only
def rubrics(request):
    items = Rubric.objects.prefetch_related("criteria").annotate(used=Count("vivas"))
    return render(request, "ops/rubrics.html", {"rubrics": items})


@operations_only
def rubric_edit(request, pk=None):
    rubric = get_object_or_404(Rubric, pk=pk) if pk else None
    if rubric and rubric.vivas.exists():
        messages.error(request, "This rubric is used by a viva, so it cannot change. Create a new one.")
        return redirect("rubrics")
    form = RubricForm(request.POST or None, instance=rubric)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            log(request, "Rubric saved", form.instance.name)
        messages.success(request, "Rubric saved.")
        return redirect("rubrics")
    return render(request, "ops/form.html", {"form": form, "title": rubric or "New rubric", "subtitle": ""})


# --- Viva marks: changes after locking ---------------------------------------


@roles_required(User.Role.ADMIN, User.Role.CENTRAL, User.Role.TRAINER)
def mark_change_new(request, pk):
    allowed = VivaResult.objects.filter(viva__status=Viva.Status.LOCKED)
    if not request.user.is_operations:
        allowed = allowed.filter(viva__trainer=request.user)
    result = get_object_or_404(allowed.select_related("student", "viva__batch__project", "viva__rubric"), pk=pk)
    criteria = list(result.viva.rubric.criteria.all())
    back = redirect("viva_detail" if request.user.is_operations else "my_viva", pk=result.viva_id)
    entered = {str(c.pk): request.POST.get(f"c{c.pk}", "") for c in criteria}
    absent, reason = request.POST.get("absent") == "1", request.POST.get("reason", "").strip()[:500]
    if request.method == "POST":
        try:
            if not reason:
                raise Refused("Give a reason for the change.")
            with transaction.atomic():
                marks.request_change(pk, request.user, absent, entered, reason)
                log(request, "Mark change requested", f"{result.viva}, {result.student}: {reason}")
        except Refused as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Sent for approval. The marks stay as they are until then.")
            return back
    else:
        entered, absent = result.scores, result.status == VivaResult.Status.ABSENT
    return render(request, "ops/mark_change_new.html", {
        "r": result, "reason": reason, "absent": absent,
        "fields": [(c, entered.get(str(c.pk), "")) for c in criteria],
    })


@operations_only
def mark_changes(request):
    items = MarkChange.objects.select_related(
        "result__student", "result__viva__batch__project", "requested_by", "decided_by"
    )
    items = items.order_by(Case(When(status="pending", then=0), default=1), "-requested_at")
    page = page_of(request, items, 25)
    for change in page:
        names = {str(c.pk): c.name for c in change.result.viva.rubric.criteria.all()}
        change.differences = [
            (name, change.old["scores"].get(key, "–"), change.new["scores"].get(key, "–"))
            for key, name in names.items()
            if change.old["scores"].get(key) != change.new["scores"].get(key)
        ]
    return render(request, "ops/mark_changes.html", {"page": page})


@require_POST
@operations_only
def mark_change_decide(request, pk):
    get_object_or_404(MarkChange, pk=pk)
    approve = request.POST.get("action") == "approve"
    try:
        with transaction.atomic():
            change = marks.decide_change(pk, request.user, approve, request.POST.get("note", "").strip()[:300])
            result = change.result
            log(request, f"Mark change {change.status}",
                f"{result.viva}, {result.student}: total {change.old['total'] or 'absent'} → "
                f"{change.new['total'] or 'absent'}. {change.reason}")
        messages.success(request, f"Change {change.status}.")
    except Refused as exc:
        messages.error(request, str(exc))
    return redirect("mark_changes")


# --- Viva marks: trainer -----------------------------------------------------


def result_data(result):
    return {
        "id": result.pk, "status": result.status, "scores": result.scores, "remarks": result.remarks,
        "version": result.version, "total": None if result.total is None else f"{result.total:f}",
    }


@never_cache
@trainer_only
def my_viva(request, pk):
    viva = get_object_or_404(all_vivas(), pk=pk, trainer=request.user)
    if request.method == "POST":
        try:
            with transaction.atomic():
                marks.submit(pk, request.user)
                log(request, "Viva marks submitted", str(viva))
            messages.success(request, "Marks submitted. The central team will check them.")
        except Refused as exc:
            messages.error(request, str(exc))
        return redirect("my_viva", pk=pk)
    marks.sync_students(viva)
    criteria = list(viva.rubric.criteria.all())
    results = viva.results.select_related("student")
    context = {"v": viva, "criteria": criteria, "can_enter": False}
    if viva.status == Viva.Status.OPEN and timezone.localdate() >= viva.date:
        context["can_enter"] = True
        context["data"] = {
            "key": f"viva-{request.user.pk}-{viva.pk}",
            "url": reverse("my_viva_save", args=[pk]),
            "criteria": [{"id": str(c.pk), "name": c.name, "max": c.max_marks} for c in criteria],
            "students": [
                result_data(r) | {
                    "roll": r.student.roll_no, "name": r.student.name,
                    "problem": r.check_note if r.check_state == VivaResult.Check.PROBLEM else "",
                }
                for r in results
            ],
        }
    else:
        context["results"] = with_marks(results, criteria)
    return render(request, "ops/my_viva.html", context)


@require_POST
@trainer_only
def my_viva_save(request, pk):
    get_object_or_404(Viva, pk=pk, trainer=request.user)
    try:
        body = json.loads(request.body)
        result = marks.save_result(
            pk, request.user, int(body["id"]), int(body["version"]), body.get("absent") is True,
            body.get("scores"), str(body.get("remarks", "")).strip()[:300],
        )
    except (ValueError, TypeError, KeyError, OverflowError):
        return JsonResponse({"error": "The marks could not be read."}, status=400)
    except Refused as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except marks.Conflict as exc:
        return JsonResponse({"saved": result_data(exc.result)}, status=409)
    return JsonResponse({"saved": result_data(result)})


# --- Content -----------------------------------------------------------------


def all_papers():
    return Paper.objects.select_related("project__college", "blueprint", "author", "reviewer")


@login_required
def papers(request):
    user = request.user
    if user.is_operations:
        items, status = all_papers(), request.GET.get("status", "")
        if status in Paper.Status.values:
            items = items.filter(status=status)
        return render(request, "ops/papers.html", {
            "page": page_of(request, items.order_by("-needed_on", "title")),
            "status": status, "choices": Paper.Status.choices,
        })
    context = {"mine": all_papers().filter(author=user).order_by("-needed_on")[:100]}
    if user.role == User.Role.REVIEWER:
        context["queue"] = [
            p for p in all_papers().filter(status=Paper.Status.REVIEW) if content.can_review(user, p)
        ]
    else:
        context["released"] = content.released_for(user).select_related("project__college").distinct()
    return render(request, "ops/my_papers.html", context)


@operations_only
def paper_edit(request, pk=None):
    paper = get_object_or_404(all_papers(), pk=pk) if pk else None
    if paper and paper.status != Paper.Status.DRAFT:
        messages.error(request, "This content has been submitted, so its details cannot change.")
        return redirect("paper_detail", pk=pk)
    if not Blueprint.objects.exists():
        messages.info(request, "Create a blueprint first.")
        return redirect("blueprint_new")
    form = PaperForm(request.POST or None, instance=paper)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            rebuild = paper is None or "blueprint" in form.changed_data
            paper = form.save()
            if rebuild:
                content.build_questions(paper)
            log(request, "Content edited" if pk else "Content requested",
                f"{paper}, {paper.author}, needed {paper.needed_on:%d/%m/%Y}")
        messages.success(request, f"Saved. {paper.author} must submit it by {paper.due_on:%d/%m/%Y}.")
        if paper.overdue:
            messages.warning(request, "That date has already passed.")
        return redirect("paper_detail", pk=paper.pk)
    return render(request, "ops/form.html", {"form": form, "title": paper or "New content", "subtitle": ""})


@require_POST
@operations_only
def paper_delete(request, pk):
    with transaction.atomic():
        paper = get_object_or_404(Paper.objects.select_for_update(), pk=pk)
        if paper.status != Paper.Status.DRAFT or paper.questions.exclude(text="").exists():
            messages.error(request, "This content already has questions, so it cannot be deleted.")
            return redirect("paper_detail", pk=pk)
        log(request, "Content deleted", str(paper))
        paper.delete()
    messages.success(request, "Content deleted.")
    return redirect("papers")


def paper_action(request, paper):
    """Carry out one button of the paper page. Returns the message to show."""
    user, pk = request.user, paper.pk
    action, note = request.POST.get("action"), request.POST.get("note", "").strip()[:500]
    if action == "submit":
        paper = content.submit(pk, user)
        log(request, "Content submitted", str(paper))
        if paper.status == Paper.Status.APPROVED:
            return "Submitted. It passed the automatic checks and is approved."
        return "Submitted for review."
    if action == "claim":
        content.claim(pk, user)
        log(request, "Content review started", str(paper))
        return "You are now reviewing this."
    if action in ("ok", "change"):
        number = request.POST.get("number", "")
        get_object_or_404(paper.questions, number=number if number.isdigit() else 0)
        content.review_question(pk, user, int(number), action == "ok", note)
        return ""
    if action == "approve":
        content.approve(pk, user)
        log(request, "Content approved", str(paper))
        return "Approved. The central team can release it."
    if action == "return":
        content.send_back(pk, user, note)
        log(request, "Content returned", f"{paper}: {note}")
        return "Returned to the author."
    if action in ("release", "reopen"):
        if not user.is_operations:
            raise PermissionDenied
        if action == "release":
            content.release(pk)
            log(request, "Content released", str(paper))
            return "Released."
        content.reopen(pk, note)
        log(request, "Content withdrawn", f"{paper}: {note}")
        return "Withdrawn and returned to the author."
    raise Refused("Unknown action.")


@never_cache
@login_required
def paper_detail(request, pk):
    paper, user = get_object_or_404(all_papers(), pk=pk), request.user
    readable = content.can_read(user, paper)
    if not readable and not user.is_operations:
        raise Http404
    if request.method == "POST":
        try:
            with transaction.atomic():
                message = paper_action(request, paper)
        except Refused as exc:
            messages.error(request, str(exc))
        else:
            if message:
                messages.success(request, message)
            else:
                return redirect(f"{request.path}#q{int(request.POST['number'])}")
        paper.refresh_from_db()
        if user.is_operations or content.can_read(user, paper):
            return redirect("paper_detail", pk=pk)
        return redirect("papers")
    questions = list(paper.questions.all())
    is_author = user.pk == paper.author_id
    may_review = paper.status == Paper.Status.REVIEW and content.can_review(user, paper)
    written = sum(bool(q.text) for q in questions)
    context = {
        "p": paper, "readable": readable, "written": written, "count": len(questions),
        "editing": is_author and paper.status == Paper.Status.DRAFT,
        "may_review": may_review, "reviewing": may_review and paper.reviewer_id == user.pk,
    }
    if readable:
        problems, flags = {}, []
        if context["editing"]:
            for number, text in content.find_errors(questions):
                problems.setdefault(number, []).append(text)
            flags = [f for f in content.find_flags(paper, questions) if not f["private"]]
        elif may_review:
            flags = paper.flags
        for q in questions:
            q.problems = problems.get(q.number, []) if q.text else []
            q.flags = [f["text"] for f in flags if f["number"] == q.number]
        context |= {
            "questions": questions, "general_flags": [f["text"] for f in flags if f["number"] is None],
            "problem_count": sum(map(len, problems.values())), "upload": PaperUploadForm(),
            "left": sum(q.review_state != "ok" for q in questions),
        }
    return render(request, "ops/paper_detail.html", context)


def own_draft(request, pk):
    return get_object_or_404(all_papers(), pk=pk, author=request.user, status=Paper.Status.DRAFT)


@login_required
def question_edit(request, pk, number):
    paper = own_draft(request, pk)
    question = get_object_or_404(paper.questions, number=number)
    form = QuestionForm(request.POST or None, question=question)
    if request.method == "POST" and form.is_valid():
        try:
            content.save_question(pk, request.user, number, *form.content())
        except Refused as exc:
            messages.error(request, str(exc))
            return redirect("papers")
        if "next" in request.POST and paper.questions.filter(number=number + 1).exists():
            return redirect("question_edit", pk=pk, number=number + 1)
        return redirect(f"{reverse('paper_detail', args=[pk])}#q{number}")
    return render(request, "ops/question_edit.html", {"p": paper, "q": question, "form": form})


@require_POST
@login_required
def paper_upload(request, pk):
    own_draft(request, pk)
    form = PaperUploadForm(request.POST, request.FILES)
    if form.is_valid():
        upload = form.cleaned_data["file"]
        try:
            if upload.size > importer.MAX_BYTES:
                raise importer.FileProblem("The file is larger than 5 MB.")
            changed = content.load_excel(pk, request.user, upload.name, upload.read())
            messages.success(request, f"{changed} questions updated from {upload.name}.")
        except (Refused, importer.FileProblem) as exc:
            messages.error(request, str(exc))
    else:
        messages.error(request, "Choose a file first.")
    return redirect("paper_detail", pk=pk)


def readable_paper(request, pk):
    paper = get_object_or_404(all_papers(), pk=pk)
    if not content.can_read(request.user, paper):
        raise Http404
    if paper.kind == Paper.Kind.EXAM and paper.is_final:
        log(request, "Exam paper opened for printing or download", str(paper))
    return paper


@never_cache
@login_required
def paper_excel(request, pk):
    paper = readable_paper(request, pk)
    return HttpResponse(
        content.build_excel(paper),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{paper.kind}-{paper.pk}.xlsx"'},
    )


@never_cache
@login_required
def paper_print(request, pk, part):
    if part not in ("paper", "answers"):
        raise Http404
    paper = readable_paper(request, pk)
    if not paper.is_final:
        messages.error(request, "Only approved content can be printed.")
        return redirect("paper_detail", pk=pk)
    return render(request, "ops/paper_print.html", {
        "p": paper, "questions": paper.questions.all(), "answers": part == "answers",
    })


@operations_only
def blueprints(request):
    items = Blueprint.objects.prefetch_related("rows").annotate(used=Count("papers"))
    return render(request, "ops/blueprints.html", {"blueprints": items})


@operations_only
def blueprint_edit(request, pk=None):
    blueprint = get_object_or_404(Blueprint, pk=pk) if pk else Blueprint()
    if pk and blueprint.papers.exists():
        messages.error(request, "This blueprint is in use, so it cannot change. Create a new one.")
        return redirect("blueprints")
    form = BlueprintForm(request.POST or None, instance=blueprint)
    rows = BlueprintRows(request.POST or None, instance=blueprint)
    if request.method == "POST" and form.is_valid() and rows.is_valid():
        with transaction.atomic():
            form.save()
            rows.save()
            log(request, "Blueprint saved", blueprint.name)
        messages.success(request, f"Blueprint saved: {blueprint.question_count} questions, {blueprint.total} marks.")
        return redirect("blueprints")
    return render(request, "ops/blueprint_edit.html", {"form": form, "rows": rows, "title": blueprint.name or "New blueprint"})


# --- Reports -----------------------------------------------------------------


@operations_only
def dashboard(request):
    attendance.run_checks()
    month = reports.read_month(request.GET.get("month", ""))
    chosen = request.GET.get("college", "")
    college = College.objects.filter(pk=chosen).first() if chosen.isascii() and chosen.isdigit() else None
    rows = reports.project_rows(month, college)
    return render(request, "ops/dashboard.html", {
        "month": month, "months": reports.months(), "college": college, "colleges": College.objects.all(),
        "rows": rows, "total": reports.totals(rows), "trend": reports.trend(month, college),
    })


@operations_only
def records(request):
    attendance.run_checks()
    month = reports.read_month(request.GET.get("month", ""))
    query = request.GET.get("q", "").strip()
    items = [
        r for r in reports.trainer_records(month)
        if query.casefold() in f"{r['trainer'].full_name} {r['trainer'].trainer_code}".casefold()
    ]
    return render(request, "ops/records.html", {
        "month": month, "months": reports.months(), "query": query, "page": page_of(request, items),
    })


@operations_only
def records_excel(request):
    attendance.run_checks()
    month = reports.read_month(request.GET.get("month", ""))
    log(request, "Trainer records downloaded", f"{month:%B %Y}")
    return HttpResponse(
        reports.build_excel(month, pilot=not settings.DEDUCTIONS_ACTIVE),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="trainer-records-{month:%Y-%m}.xlsx"'},
    )


def show_record(request, trainer):
    attendance.run_checks()
    month = reports.read_month(request.GET.get("month", ""))
    return render(request, "ops/record.html", {
        "month": month, "months": reports.months(), "trainer": trainer,
        **reports.trainer_detail(trainer, month),
    })


@never_cache
@operations_only
def record(request, pk):
    return show_record(request, get_object_or_404(User, pk=pk, role=User.Role.TRAINER))


@never_cache
@trainer_only
def my_record(request):
    return show_record(request, request.user)


# --- WhatsApp ----------------------------------------------------------------


@operations_only
def message_list(request):
    show = request.GET.get("show", "all")
    if show == "people":
        page = page_of(request, whatsapp.people_without().order_by("role", "full_name"))
    else:
        items = Message.objects.select_related("user")
        if show == "problems":
            items = items.filter(
                Q(status=Message.Status.FAILED) | Q(status=Message.Status.QUEUED, attempts__gt=0)
            )
        page = page_of(request, items)
        for message in page:
            message.text = whatsapp.render(message.template, message.params)
    return render(request, "ops/messages.html", {
        "page": page, "show": show, "live": whatsapp.is_live(),
        "choices": [("all", "All messages"), ("problems", "Problems"), ("people", "People not getting messages")],
    })


@admin_only
def message_templates(request):
    items = [(name, body, whatsapp.render(name, sample), sample) for name, (body, sample) in whatsapp.TEMPLATES.items()]
    return render(request, "ops/message_templates.html", {"templates": items, "language": settings.WHATSAPP_LANGUAGE})


@login_required
def my_whatsapp(request):
    """Only the person can agree to messages; nobody can do it for them."""
    user = request.user
    if request.method == "POST":
        agree = request.POST.get("agree") == "yes" and bool(user.phone)
        if agree and request.POST.get("number") != user.phone:
            messages.error(request, "Your phone number was changed. Check the new one below.")
            return redirect("my_whatsapp")
        user.whatsapp_number = user.phone if agree else ""
        user.save(update_fields=["whatsapp_number"])
        log(request, "WhatsApp messages accepted" if agree else "WhatsApp messages stopped", user.phone)
        messages.success(request, "You will get class messages on WhatsApp." if agree else "WhatsApp messages stopped.")
        return redirect("home")
    return render(request, "ops/my_whatsapp.html", {})


@csrf_exempt
@login_not_required
@require_http_methods(["GET", "POST"])
def whatsapp_reports(request):
    """Meta calls this address with delivery reports and replies."""
    if request.method == "GET":
        if not whatsapp.verify_token_ok(request.GET.get("hub.verify_token", "")):
            raise PermissionDenied
        return HttpResponse(request.GET.get("hub.challenge", ""), content_type="text/plain")
    if not whatsapp.signature_ok(request.body, request.headers.get("X-Hub-Signature-256", "")):
        raise PermissionDenied
    try:
        stopped = whatsapp.receive(json.loads(request.body))
    except (ValueError, AttributeError, TypeError, KeyError, IndexError):
        return HttpResponse(status=400)
    for person in stopped:
        AuditLog.objects.create(actor=person, action="WhatsApp messages stopped", detail="Replied STOP")
    return HttpResponse("ok")
