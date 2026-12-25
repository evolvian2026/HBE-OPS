from django import forms
from django.db.models import Q

from .importer import clean_code, clean_phone
from .models import Batch, ClassSession, ImportRun, Student, User
from .scheduling import find_clashes


class PhoneMixin:
    def clean_phone(self):
        text = self.cleaned_data["phone"]
        if not text:
            return ""
        try:
            return clean_phone(text)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from None


class UploadForm(forms.Form):
    kind = forms.ChoiceField(choices=ImportRun.Kind.choices, label="What are you importing?")
    file = forms.FileField(label="Spreadsheet (.xlsx or .csv)")


class StaffForm(PhoneMixin, forms.ModelForm):
    role = forms.ChoiceField(
        choices=[c for c in User.Role.choices if c[0] != User.Role.TRAINER]
    )

    class Meta:
        model = User
        fields = ["full_name", "email", "phone", "role"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].required = True

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.objects.filter(username=email).exists():
            raise forms.ValidationError("This email is already in use.")
        return email


class StudentForm(PhoneMixin, forms.ModelForm):
    class Meta:
        model = Student
        fields = ["roll_no", "name", "email", "phone", "batches"]
        widgets = {"batches": forms.CheckboxSelectMultiple}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["batches"].queryset = Batch.objects.filter(
            project__college=self.instance.college
        ).select_related("project")

    def clean_roll_no(self):
        roll_no = clean_code(self.cleaned_data["roll_no"])
        same = Student.objects.filter(college=self.instance.college, roll_no=roll_no)
        if same.exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Another student in this college has this roll number.")
        return roll_no


class SessionForm(forms.ModelForm):
    class Meta:
        model = ClassSession
        fields = ["subject", "venue", "trainer", "starts_at", "ends_at", "status", "note"]
        widgets = {
            name: forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")
            for name in ("starts_at", "ends_at")
        }
        help_texts = {"note": "Required when cancelling a class."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["trainer"].queryset = User.objects.filter(role=User.Role.TRAINER).filter(
            Q(is_active=True) | Q(pk=self.instance.trainer_id)
        ).order_by("full_name")

    def clean(self):
        data = super().clean()
        starts, ends, trainer = data.get("starts_at"), data.get("ends_at"), data.get("trainer")
        if data.get("status") == ClassSession.Status.CANCELLED:
            if not data.get("note"):
                self.add_error("note", "Give a reason for cancelling.")
            return data
        if not (starts and ends and trainer):
            return data
        if ends <= starts:
            self.add_error("ends_at", "The class must end after it starts.")
            return data
        if not trainer.is_active:
            self.add_error("trainer", "This trainer is deactivated. Choose another.")
        project = self.instance.batch.project
        for name in ("starts_at", "ends_at"):
            # Form values are already in India time.
            if not project.start_date <= data[name].date() <= project.end_date:
                self.add_error(name, "This is outside the project's dates.")
        others = (
            ClassSession.objects.filter(
                Q(trainer=trainer) | Q(batch=self.instance.batch),
                status=ClassSession.Status.SCHEDULED, starts_at__lt=ends, ends_at__gt=starts,
            )
            .exclude(pk=self.instance.pk)
            .values("starts_at", "ends_at", "trainer_id", "batch_id")
        )
        mine = {"starts_at": starts, "ends_at": ends, "trainer_id": trainer.pk,
                "batch_id": self.instance.batch_id, "mine": True}
        busy = {who for one, two, who in find_clashes([mine, *others]) if "mine" in one or "mine" in two}
        for who in sorted(busy):
            self.add_error(None, f"The {who} already has another class at this time.")
        return data
