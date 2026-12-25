from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import F, Q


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

    class Meta:
        ordering = ["name"]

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
