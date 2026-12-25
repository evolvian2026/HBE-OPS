import secrets
from datetime import timedelta

from django.contrib.auth.models import AbstractUser
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone


def new_code():
    return f"{secrets.randbelow(10**6):06}"


def new_token():
    return secrets.token_urlsafe(24)


class User(AbstractUser):
    """Everyone who logs in. The username is always the lower-case email."""

    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        CENTRAL = "central", "Central team"
        REVIEWER = "reviewer", "Content reviewer"
        TRAINER = "trainer", "Trainer"

    role = models.CharField(max_length=10, choices=Role.choices, default=Role.TRAINER)
    full_name = models.CharField(max_length=150)
    phone = models.CharField(max_length=16, blank=True)
    trainer_code = models.CharField(max_length=30, unique=True, null=True, blank=True)
    subjects = models.CharField(max_length=250, blank=True)
    # The number this person agreed to get messages on. A new phone number needs a new yes.
    whatsapp_number = models.CharField(max_length=16, blank=True)
    failed_logins = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    REQUIRED_FIELDS = ["email", "full_name"]

    def save(self, *args, **kwargs):
        self.email = (self.email or "").strip().lower()
        self.username = self.email or self.username
        super().save(*args, **kwargs)

    @property
    def is_operations(self):
        return self.role in (self.Role.ADMIN, self.Role.CENTRAL)

    @property
    def is_platform_admin(self):
        return self.role == self.Role.ADMIN

    def __str__(self):
        return self.full_name or self.username


class College(models.Model):
    name = models.CharField(max_length=200, unique=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    radius_m = models.PositiveIntegerField("allowed distance in metres", default=1000)

    class Meta:
        ordering = ["name"]

    @property
    def has_location(self):
        return self.latitude is not None and self.longitude is not None

    def __str__(self):
        return self.name


class Project(models.Model):
    college = models.ForeignKey(College, on_delete=models.PROTECT, related_name="projects")
    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=200)
    start_date = models.DateField()
    end_date = models.DateField()

    class Meta:
        ordering = ["college__name", "code"]

    def __str__(self):
        return f"{self.code} – {self.name}"


class Batch(models.Model):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="batches")
    name = models.CharField(max_length=80)
    rep_name = models.CharField("class representative", max_length=150)
    rep_phone = models.CharField("representative's phone", max_length=16)
    # Whoever has this token can see the batch's class codes without a login.
    rep_token = models.CharField(max_length=40, unique=True, default=new_token)

    class Meta:
        ordering = ["project__code", "name"]
        constraints = [
            models.UniqueConstraint(fields=["project", "name"], name="unique_batch_in_project")
        ]

    def __str__(self):
        return f"{self.project.code} / {self.name}"


class Student(models.Model):
    """Roll numbers are unique within a college, not across colleges."""

    college = models.ForeignKey(College, on_delete=models.PROTECT, related_name="students")
    roll_no = models.CharField("roll number", max_length=40)
    name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=16, blank=True)
    batches = models.ManyToManyField(Batch, related_name="students")

    class Meta:
        ordering = ["roll_no"]
        constraints = [
            models.UniqueConstraint(fields=["college", "roll_no"], name="unique_roll_in_college")
        ]

    def __str__(self):
        return f"{self.roll_no} – {self.name}"


class ClassSession(models.Model):
    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        CANCELLED = "cancelled", "Cancelled"

    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="sessions")
    trainer = models.ForeignKey(User, on_delete=models.PROTECT, related_name="sessions")
    subject = models.CharField(max_length=150)
    venue = models.CharField(max_length=150)
    starts_at = models.DateTimeField("starts")
    ends_at = models.DateTimeField("ends")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SCHEDULED)
    note = models.CharField("reason", max_length=250, blank=True)

    start_code = models.CharField(max_length=6, default=new_code)
    end_code = models.CharField(max_length=6, default=new_code)
    # When this trainer was given this time slot. Short notice is not penalised.
    assigned_at = models.DateTimeField(default=timezone.now)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    declined_at = models.DateTimeField(null=True, blank=True)
    decline_reason = models.CharField(max_length=250, blank=True)
    arrived_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    manual_reason = models.CharField(max_length=250, blank=True)

    class Meta:
        ordering = ["starts_at", "batch__name"]
        indexes = [models.Index(fields=["trainer", "starts_at"])]
        constraints = [
            models.CheckConstraint(condition=Q(ends_at__gt=F("starts_at")), name="ends_after_start"),
            models.UniqueConstraint(
                fields=["batch", "starts_at"],
                condition=Q(status="scheduled"),
                name="one_class_per_batch_start",
            ),
        ]

    def __str__(self):
        return f"{self.subject} ({self.batch})"

    @property
    def state(self):
        """(label, css class) describing where this class stands right now."""
        now = timezone.now()
        if self.status == self.Status.CANCELLED:
            return "Cancelled", "bad"
        if self.ended_at:
            return "Finished", "good"
        if self.started_at:
            return ("In progress", "good") if now < self.ends_at else ("Not checked out", "bad")
        if now >= self.ends_at:
            return "No check-in", "bad"
        if now >= self.starts_at:
            return "Not started", "bad"
        if self.arrived_at:
            return "Trainer arrived", "good"
        if self.declined_at:
            return "Trainer can't come", "bad"
        if self.confirmed_at:
            return "Confirmed", "good"
        return "Not confirmed", ""


class CheckAttempt(models.Model):
    """Every press of Arrived, Start or Finish, including refused ones."""

    class Action(models.TextChoices):
        ARRIVE = "arrive", "Arrived"
        START = "start", "Start class"
        FINISH = "finish", "Finish class"

    class Result(models.TextChoices):
        OK = "ok", "Accepted"
        NO_LOCATION = "no_location", "Refused: phone gave no location"
        TOO_FAR = "too_far", "Refused: too far from campus"
        WRONG_CODE = "wrong_code", "Refused: wrong code"

    session = models.ForeignKey(ClassSession, on_delete=models.CASCADE, related_name="attempts")
    trainer = models.ForeignKey(User, on_delete=models.PROTECT)
    action = models.CharField(max_length=10, choices=Action.choices)
    result = models.CharField(max_length=12, choices=Result.choices)
    distance_m = models.PositiveIntegerField(null=True)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-at"]


class Alert(models.Model):
    class Kind(models.TextChoices):
        NOT_CONFIRMED = "not_confirmed", "Trainer has not confirmed"
        DECLINED = "declined", "Trainer can't come"
        NOT_ARRIVED = "not_arrived", "Trainer has not arrived"
        NOT_STARTED = "not_started", "Class has not started"
        NOT_FINISHED = "not_finished", "Trainer has not checked out"

    session = models.ForeignKey(ClassSession, on_delete=models.CASCADE, related_name="alerts")
    trainer = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    class_starts_at = models.DateTimeField()
    kind = models.CharField(max_length=15, choices=Kind.choices)
    created_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    outcome = models.CharField(max_length=250, blank=True)

    class Meta:
        ordering = ["class_starts_at", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "trainer", "class_starts_at", "kind"], name="one_alert_per_problem"
            )
        ]

    @property
    def escalated(self):
        return self.kind == self.Kind.NOT_STARTED


class Breach(models.Model):
    """At most one per trainer per class, however many things went wrong in it."""

    class Status(models.TextChoices):
        OPEN = "open", "Waiting for decision"
        DISPUTED = "disputed", "Disputed"
        UPHELD = "upheld", "Upheld"
        CANCELLED = "cancelled", "Cancelled"

    class Cause(models.TextChoices):
        COLLEGE = "college", "Delay caused by the college"
        TECHNICAL = "technical", "App, location or network failure"
        CORRECTED = "corrected", "Attendance record corrected"
        OTHER = "other", "Other"

    session = models.ForeignKey(ClassSession, on_delete=models.PROTECT, related_name="breaches")
    trainer = models.ForeignKey(User, on_delete=models.PROTECT, related_name="breaches")
    class_starts_at = models.DateTimeField()
    late_minutes = models.PositiveIntegerField(default=0)
    early_minutes = models.PositiveIntegerField(default=0)
    no_show = models.BooleanField(default=False)
    no_checkout = models.BooleanField(default=False)
    # Days of pay. Zero means a warning only.
    deduction_days = models.DecimalField(max_digits=2, decimal_places=1, default=0)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    recorded_at = models.DateTimeField(default=timezone.now)
    dispute_reason = models.TextField(blank=True, max_length=1000)
    disputed_at = models.DateTimeField(null=True, blank=True)
    cancel_cause = models.CharField(max_length=10, choices=Cause.choices, blank=True)
    decision_note = models.CharField(max_length=250, blank=True)
    decided_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-class_starts_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["session", "trainer"], name="one_breach_per_class")
        ]

    @property
    def undecided(self):
        return self.status in (self.Status.OPEN, self.Status.DISPUTED)

    @property
    def what(self):
        parts = []
        if self.no_show:
            parts.append("Did not take the class")
        if self.late_minutes:
            parts.append(f"Started {self.late_minutes} min late")
        if self.early_minutes:
            parts.append(f"Finished {self.early_minutes} min early")
        if self.no_checkout:
            parts.append("Did not check out")
        return ", ".join(parts)

    @property
    def consequence(self):
        if self.status == self.Status.CANCELLED:
            return "None"
        return {0: "Warning", 0.5: "Half a day's pay"}.get(float(self.deduction_days), "One day's pay")


class ImportRun(models.Model):
    class Kind(models.TextChoices):
        PROJECTS = "projects", "Projects and batches"
        TRAINERS = "trainers", "Trainers"
        STUDENTS = "students", "Students"
        TIMETABLE = "timetable", "Timetable"

    class Status(models.TextChoices):
        PREVIEW = "preview", "Waiting for confirmation"
        APPLIED = "applied", "Imported"
        DISCARDED = "discarded", "Discarded"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PREVIEW)
    file_name = models.CharField(max_length=255)
    uploaded_by = models.ForeignKey(User, on_delete=models.PROTECT)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    # Holds personal data, so it is emptied once the import is applied or discarded.
    rows = models.JSONField(default=list)
    summary = models.CharField(max_length=250, blank=True)

    class Meta:
        ordering = ["-uploaded_at"]


class AuditLog(models.Model):
    at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(User, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=80)
    detail = models.TextField(blank=True)

    class Meta:
        ordering = ["-at", "-id"]


class Rubric(models.Model):
    """What a viva is scored on. Fixed once a viva uses it."""

    name = models.CharField(max_length=120, unique=True)

    class Meta:
        ordering = ["name"]

    @property
    def total(self):
        return sum(c.max_marks for c in self.criteria.all())

    def __str__(self):
        return self.name


class Criterion(models.Model):
    rubric = models.ForeignKey(Rubric, on_delete=models.CASCADE, related_name="criteria")
    name = models.CharField(max_length=120)
    max_marks = models.PositiveIntegerField()
    position = models.PositiveIntegerField()

    class Meta:
        ordering = ["position"]


class Viva(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Marks being entered"
        SUBMITTED = "submitted", "Waiting for checking"
        LOCKED = "locked", "Locked"

    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="vivas")
    title = models.CharField(max_length=150)
    date = models.DateField()
    trainer = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="vivas", verbose_name="examiner"
    )
    rubric = models.ForeignKey(Rubric, on_delete=models.PROTECT, related_name="vivas")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    first_submitted_at = models.DateTimeField(null=True, blank=True)
    # Patterns across the whole viva, found when marks are submitted.
    warnings = models.JSONField(default=list, blank=True)
    return_note = models.CharField(max_length=500, blank=True)
    times_returned = models.PositiveIntegerField(default=0)  # to the author or examiner
    lock_note = models.CharField(max_length=500, blank=True)
    locked_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    locked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-date", "batch__project__code", "title"]
        constraints = [
            models.UniqueConstraint(fields=["batch", "title"], name="unique_viva_title_in_batch")
        ]

    def __str__(self):
        return f"{self.title} ({self.batch})"

    @property
    def overdue(self):
        return self.first_submitted_at is None and timezone.localdate() > self.date

    @property
    def submitted_late(self):
        return bool(self.first_submitted_at) and timezone.localdate(self.first_submitted_at) > self.date


class VivaResult(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Not marked"
        MARKED = "marked", "Marked"
        ABSENT = "absent", "Absent"

    class Check(models.TextChoices):
        NONE = "", "Not checked"
        CORRECT = "correct", "Correct"
        PROBLEM = "problem", "Problem"

    viva = models.ForeignKey(Viva, on_delete=models.CASCADE, related_name="results")
    student = models.ForeignKey(Student, on_delete=models.PROTECT, related_name="viva_results")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    scores = models.JSONField(default=dict)  # criterion id (text) -> marks (text)
    total = models.DecimalField(max_digits=7, decimal_places=1, null=True)
    remarks = models.CharField(max_length=300, blank=True)
    version = models.PositiveIntegerField(default=0)
    flags = models.JSONField(default=list)
    in_sample = models.BooleanField(default=False)
    check_state = models.CharField(max_length=10, choices=Check.choices, blank=True)
    check_note = models.CharField(max_length=300, blank=True)
    checked_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")

    class Meta:
        ordering = ["student__roll_no"]
        constraints = [
            models.UniqueConstraint(fields=["viva", "student"], name="one_result_per_student")
        ]

    @property
    def needs_check(self):
        return bool(self.flags) or self.in_sample


class MarkChange(models.Model):
    """A request to change a locked result. Someone else must approve it."""

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting for approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    result = models.ForeignKey(VivaResult, on_delete=models.PROTECT, related_name="changes")
    old = models.JSONField()
    new = models.JSONField()
    reason = models.CharField(max_length=500)
    requested_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    requested_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-requested_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["result"], condition=Q(status="pending"), name="one_open_change_per_result"
            )
        ]


class Blueprint(models.Model):
    """The plan of a paper. Fixed once a paper uses it."""

    name = models.CharField(max_length=120, unique=True)
    subject = models.CharField(max_length=150)

    class Meta:
        ordering = ["name"]

    @property
    def total(self):
        return sum(r.count * r.marks for r in self.rows.all())

    @property
    def question_count(self):
        return sum(r.count for r in self.rows.all())

    def __str__(self):
        return self.name


class QuestionPlan(models.Model):
    """What the blueprint fixes about a question."""

    class Difficulty(models.TextChoices):
        EASY = "easy", "Easy"
        MEDIUM = "medium", "Medium"
        HARD = "hard", "Hard"

    class Kind(models.TextChoices):
        MCQ = "mcq", "Multiple choice"
        DESCRIPTIVE = "descriptive", "Descriptive"

    topic = models.CharField(max_length=120)
    difficulty = models.CharField(max_length=10, choices=Difficulty.choices)
    kind = models.CharField("type", max_length=12, choices=Kind.choices)
    marks = models.PositiveIntegerField(
        "marks each", validators=[MinValueValidator(1), MaxValueValidator(100)]
    )

    class Meta:
        abstract = True


class BlueprintRow(QuestionPlan):
    blueprint = models.ForeignKey(Blueprint, on_delete=models.CASCADE, related_name="rows")
    count = models.PositiveIntegerField(
        "number of questions", validators=[MinValueValidator(1), MaxValueValidator(200)]
    )

    class Meta:
        ordering = ["id"]


class Paper(models.Model):
    """An exam paper or practice set."""

    class Kind(models.TextChoices):
        EXAM = "exam", "Exam paper"
        PRACTICE = "practice", "Practice set"

    class Status(models.TextChoices):
        DRAFT = "draft", "Being written"
        REVIEW = "review", "In review"
        APPROVED = "approved", "Approved"
        RELEASED = "released", "Released"

    kind = models.CharField("type", max_length=10, choices=Kind.choices)
    title = models.CharField(max_length=150)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="papers")
    blueprint = models.ForeignKey(Blueprint, on_delete=models.PROTECT, related_name="papers")
    needed_on = models.DateField("exam date or first use")
    minutes = models.PositiveIntegerField("time allowed in minutes", null=True, blank=True)
    author = models.ForeignKey(User, on_delete=models.PROTECT, related_name="papers")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    first_submitted_at = models.DateTimeField(null=True, blank=True)
    # Decided once per paper, so submitting again cannot escape a review.
    picked_for_review = models.BooleanField(null=True)
    flags = models.JSONField(default=list, blank=True)  # for reviewers only
    return_note = models.CharField(max_length=500, blank=True)
    times_returned = models.PositiveIntegerField(default=0)  # to the author or examiner
    reviewer = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)

    LEAD_DAYS = {"exam": 7, "practice": 3}

    class Meta:
        ordering = ["needed_on", "title"]
        constraints = [
            models.UniqueConstraint(fields=["project", "title"], name="unique_paper_title_in_project")
        ]

    def __str__(self):
        return f"{self.title} ({self.project.code})"

    @property
    def due_on(self):
        return self.needed_on - timedelta(days=self.LEAD_DAYS[self.kind])

    @property
    def overdue(self):
        return self.first_submitted_at is None and timezone.localdate() > self.due_on

    @property
    def submitted_late(self):
        return bool(self.first_submitted_at) and timezone.localdate(self.first_submitted_at) > self.due_on

    @property
    def is_final(self):
        return self.status in (self.Status.APPROVED, self.Status.RELEASED)


class Question(QuestionPlan):
    class Review(models.TextChoices):
        NONE = "", "Not reviewed"
        OK = "ok", "OK"
        CHANGE = "change", "Needs change"

    paper = models.ForeignKey(Paper, on_delete=models.CASCADE, related_name="questions")
    number = models.PositiveIntegerField()
    text = models.TextField("question", blank=True, max_length=5000)
    options = models.JSONField(default=list, blank=True)  # texts of A, B, C...
    correct = models.CharField(max_length=1, blank=True)  # letter
    answer = models.TextField(blank=True, max_length=5000)
    fingerprint = models.CharField(max_length=64, blank=True, db_index=True)  # wording and options
    stem_print = models.CharField(max_length=64, blank=True, db_index=True)  # wording only
    written_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    review_state = models.CharField(max_length=10, choices=Review.choices, blank=True)
    review_note = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["paper", "number"], name="one_question_per_number")
        ]

    @property
    def lettered_options(self):
        return list(zip("ABCDE", self.options))


class Message(models.Model):
    """One WhatsApp message to one person. Also the record of messages not sent, and why."""

    class Status(models.TextChoices):
        QUEUED = "queued", "Waiting to be sent"
        SENDING = "sending", "Being sent"
        TEST = "test", "Test only, not sent"
        SENT = "sent", "Sent"
        DELIVERED = "delivered", "Delivered"
        READ = "read", "Read"
        SKIPPED = "skipped", "Not sent"
        FAILED = "failed", "Failed"

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="whatsapp_messages")
    phone = models.CharField(max_length=16, blank=True)
    template = models.CharField(max_length=40)
    params = models.JSONField(default=list)
    # Names the event, so that the same event never sends two messages to one person.
    key = models.CharField(max_length=120)
    alert = models.ForeignKey(Alert, null=True, on_delete=models.CASCADE, related_name="messages")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    problem = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    send_after = models.DateTimeField()
    expires_at = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)
    claimed_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    provider_id = models.CharField(max_length=200, blank=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["status", "send_after"])]
        constraints = [
            models.UniqueConstraint(fields=["user", "key"], name="one_message_per_event")
        ]
