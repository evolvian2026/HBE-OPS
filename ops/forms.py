import re
from datetime import timedelta

from django import forms
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .importer import clean_code, clean_phone
from .models import (
    Batch, Blueprint, BlueprintRow, Breach, ClassSession, College, Criterion, ImportRun, Paper,
    Question, Rubric, Student, User, Viva,
)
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
        locked = set()
        if self.instance.started_at:
            locked = {"trainer", "starts_at", "status", "note"}
        if self.instance.ended_at or timezone.now() >= self.instance.ends_at:
            locked |= {"trainer", "starts_at", "ends_at"}
        for name in locked:
            self.fields[name].disabled = True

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


class CollegeForm(forms.ModelForm):
    coordinates = forms.CharField(
        required=False,
        help_text="In Google Maps, right-click the campus and click the two numbers to copy them. "
        "Leave empty to check in with codes only.",
    )

    class Meta:
        model = College
        fields = ["radius_m"]
        help_texts = {"radius_m": "How far from that point a trainer may check in."}

    field_order = ["coordinates", "radius_m"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.has_location:
            self.initial["coordinates"] = f"{self.instance.latitude}, {self.instance.longitude}"

    def clean_radius_m(self):
        radius = self.cleaned_data["radius_m"]
        if not 50 <= radius <= 10000:
            raise forms.ValidationError("Enter a distance from 50 to 10000 metres.")
        return radius

    def clean_coordinates(self):
        text = self.cleaned_data["coordinates"].strip(" ()")
        if not text:
            self.instance.latitude = self.instance.longitude = None
            return ""
        match = re.fullmatch(r"(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)", text)
        if not match:
            raise forms.ValidationError("Enter two numbers like 30.12345, 76.12345.")
        latitude, longitude = map(float, match.groups())
        if abs(latitude) > 90 or abs(longitude) > 180:
            raise forms.ValidationError("These numbers are not a place on the map.")
        self.instance.latitude, self.instance.longitude = latitude, longitude
        return f"{latitude}, {longitude}"


class ReasonForm(forms.Form):
    reason = forms.CharField(max_length=250)


class DisputeForm(forms.Form):
    reason = forms.CharField(
        max_length=1000, widget=forms.Textarea(attrs={"rows": 4}), label="What happened?"
    )


class AttendanceForm(forms.Form):
    """Central team's correction when the trainer could not use the app."""

    started_at = forms.DateTimeField(required=False, label="Class started")
    ended_at = forms.DateTimeField(required=False, label="Class ended")
    reason = forms.CharField(max_length=250, help_text="How you confirmed these times.")

    def __init__(self, *args, session, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        for name in ("started_at", "ended_at"):
            self.fields[name].widget = forms.DateTimeInput(
                attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
            )
            self.initial.setdefault(name, getattr(session, name))

    def clean(self):
        data = super().clean()
        # The form shows whole minutes, so keep the exact time if it was not changed.
        for name in ("started_at", "ended_at"):
            stored = getattr(self.session, name)
            if stored and data.get(name) == stored.replace(second=0, microsecond=0):
                data[name] = stored
        started, ended = data.get("started_at"), data.get("ended_at")
        now = timezone.now()
        for name in ("started_at", "ended_at"):
            if data.get(name) and data[name] > now:
                self.add_error(name, "This time is in the future.")
        if started and not self.session.starts_at - timedelta(hours=1) <= started < self.session.ends_at:
            self.add_error("started_at", "This is not within the class time.")
        if ended and not started:
            self.add_error("started_at", "Enter when the class started.")
        if started and ended and ended <= started:
            self.add_error("ended_at", "The class must end after it starts.")
        if ended and ended > self.session.ends_at + timedelta(hours=6):
            self.add_error("ended_at", "This is too long after the class.")
        return data


class DecisionForm(forms.Form):
    decision = forms.ChoiceField(choices=[("uphold", "Uphold"), ("cancel", "Cancel the breach")])
    cause = forms.ChoiceField(
        required=False, label="Reason for cancelling",
        choices=[("", "---------")] + [c for c in Breach.Cause.choices if c[0] != Breach.Cause.CORRECTED],
    )
    note = forms.CharField(required=False, max_length=250, help_text="The trainer can see this.")

    def clean(self):
        data = super().clean()
        if data.get("decision") == "cancel":
            if not data.get("cause"):
                self.add_error("cause", "Choose a reason.")
            elif data["cause"] == Breach.Cause.OTHER and not data.get("note"):
                self.add_error("note", "Explain the reason.")
        return data


class RubricForm(forms.ModelForm):
    criteria = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 7}),
        help_text="One per line, with the maximum marks after an equals sign.",
    )

    class Meta:
        model = Rubric
        fields = ["name"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            lines = [f"{c.name} = {c.max_marks}" for c in self.instance.criteria.all()]
        else:
            lines = ["Project understanding = 10", "Implementation = 15", "Presentation = 10",
                     "Answers to questions = 15"]
        self.initial["criteria"] = "\n".join(lines)

    def clean_criteria(self):
        rows, names = [], set()
        for line in self.cleaned_data["criteria"].splitlines():
            if not line.strip():
                continue
            match = re.fullmatch(r"\s*(.+?)\s*=\s*([0-9]{1,3})\s*", line)
            if not match or not int(match[2]):
                raise forms.ValidationError(f"“{line.strip()[:60]}” should look like: Presentation = 10")
            name = match[1]
            if len(name) > 120 or name.lower() in names:
                raise forms.ValidationError(f"“{name[:60]}” is repeated or too long.")
            names.add(name.lower())
            rows.append((name, int(match[2])))
        if not 1 <= len(rows) <= 15:
            raise forms.ValidationError("Enter from 1 to 15 criteria.")
        return rows

    @transaction.atomic
    def save(self, commit=True):
        rubric = super().save()
        rubric.criteria.all().delete()
        Criterion.objects.bulk_create(
            Criterion(rubric=rubric, name=name, max_marks=marks, position=n)
            for n, (name, marks) in enumerate(self.cleaned_data["criteria"])
        )
        return rubric


class VivaForm(forms.ModelForm):
    class Meta:
        model = Viva
        fields = ["batch", "title", "date", "trainer", "rubric"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["batch"].queryset = Batch.objects.select_related("project")
        self.fields["trainer"].queryset = User.objects.filter(role=User.Role.TRAINER).filter(
            Q(is_active=True) | Q(pk=self.instance.trainer_id)
        ).order_by("full_name")
        if self.instance.pk:
            self.fields["batch"].disabled = True
            if self.instance.results.exclude(status="pending").exists():
                self.fields["rubric"].disabled = True

    def clean(self):
        data = super().clean()
        batch, date = data.get("batch"), data.get("date")
        if batch and date and not batch.project.start_date <= date <= batch.project.end_date:
            self.add_error("date", "This is outside the project's dates.")
        return data


class BlueprintForm(forms.ModelForm):
    class Meta:
        model = Blueprint
        fields = ["name", "subject"]


class BaseBlueprintRows(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        rows = [f.cleaned_data for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        if not rows:
            raise forms.ValidationError("Fill in at least one row.")
        if sum(row["count"] for row in rows) > 200:
            raise forms.ValidationError("A paper can have at most 200 questions.")


BlueprintRows = forms.inlineformset_factory(
    Blueprint, BlueprintRow, formset=BaseBlueprintRows, extra=8, max_num=30,
    fields=["topic", "difficulty", "kind", "count", "marks"],
    widgets={
        "count": forms.NumberInput(attrs={"min": 1, "max": 200}),
        "marks": forms.NumberInput(attrs={"min": 1, "max": 100}),
    },
)


class PaperForm(forms.ModelForm):
    class Meta:
        model = Paper
        fields = ["kind", "title", "project", "blueprint", "needed_on", "minutes", "author"]
        widgets = {"needed_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}
        help_texts = {"needed_on": "Exam papers are due 7 days before this date, practice sets 3 days before."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["author"].queryset = User.objects.filter(
            role__in=[User.Role.TRAINER, User.Role.REVIEWER]
        ).filter(Q(is_active=True) | Q(pk=self.instance.author_id)).order_by("full_name")
        if self.instance.pk:
            if self.instance.first_submitted_at:
                self.fields["kind"].disabled = True  # or an exam could skip its review
            if self.instance.questions.exclude(text="").exists():
                self.fields["blueprint"].disabled = True

    def clean(self):
        data = super().clean()
        project, date = data.get("project"), data.get("needed_on")
        if project and date and not project.start_date <= date <= project.end_date:
            self.add_error("needed_on", "This is outside the project's dates.")
        return data


class QuestionForm(forms.Form):
    text = forms.CharField(label="Question", max_length=5000, required=False, widget=forms.Textarea(attrs={"rows": 5}))

    def __init__(self, *args, question, **kwargs):
        self.question = question
        initial = {"text": question.text, "correct": question.correct, "answer": question.answer}
        initial |= {f"option_{x}": o for x, o in question.lettered_options}
        super().__init__(*args, initial=initial, **kwargs)
        self.mcq = question.kind == Question.Kind.MCQ
        if self.mcq:
            for x in "ABCDE":
                self.fields[f"option_{x}"] = forms.CharField(
                    label=f"Option {x}", max_length=1000, required=False
                )
            self.fields["correct"] = forms.ChoiceField(
                label="Correct option", required=False, choices=[("", "---------")] + [(x, x) for x in "ABCDE"]
            )
        self.fields["answer"] = forms.CharField(
            label="Explanation (optional)" if self.mcq else "Model answer or marking points",
            max_length=5000, required=False, widget=forms.Textarea(attrs={"rows": 4}),
        )

    def content(self):
        data = {k: v.replace("\r\n", "\n") for k, v in self.cleaned_data.items()}
        options = [data[f"option_{x}"] for x in "ABCDE"] if self.mcq else []
        while options and not options[-1]:
            options.pop()
        return data["text"], options, data.get("correct", ""), data["answer"]


class PaperUploadForm(forms.Form):
    file = forms.FileField(label="Filled Excel file")
