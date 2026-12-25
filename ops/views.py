from datetime import date, timedelta

from django.contrib import messages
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

from . import importer, samples
from .auth import admin_only, operations_only, trainer_only
from .forms import SessionForm, StaffForm, StudentForm, UploadForm
from .models import AuditLog, Batch, ClassSession, ImportRun, Project, Student, User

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
        return render(request, "ops/home_trainer.html", {"sessions": upcoming, "today": today})
    if user.role == User.Role.REVIEWER:
        return render(request, "ops/home_reviewer.html")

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
    if waiting:
        todo.append(("Trainers who have never logged in", str(waiting), reverse("trainers") + "?waiting=1"))
    return render(request, "ops/home_operations.html", {
        "counts": counts, "todo": todo, "today": today,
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
    form = SessionForm(request.POST or None, instance=session)
    if request.method == "POST" and form.is_valid():
        detail = describe_changes(form)
        with transaction.atomic():
            form.save()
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
