"""Spreadsheet import: read a file, check every row, then apply it.

`read_file` turns a spreadsheet into plain rows, `check` finds every problem
without saving anything, and `apply` saves the rows only if `check` is clean.
"""
import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from . import attendance
from .models import Batch, ClassSession, College, ImportRun, Project, Student, User, new_token
from .scheduling import find_clashes

MAX_BYTES = 5 * 1024 * 1024
MAX_UNZIPPED = 100 * 1024 * 1024
MAX_ROWS = 15000
Kind = ImportRun.Kind


@dataclass(frozen=True)
class Column:
    key: str
    title: str
    help: str
    required: bool = True
    aliases: tuple = ()
    max_length: int = 150


COLUMNS = {
    Kind.PROJECTS: [
        Column("project_code", "Project Code", "Short unique code, e.g. LPU-APT-01", max_length=30),
        Column("project_name", "Project Name", "e.g. Aptitude Training 2027", max_length=200),
        Column("college", "College", "Spell it the same way every time", aliases=("university", "college name"), max_length=200),
        Column("batch", "Batch", "One row for each batch", aliases=("batch name", "section"), max_length=80),
        Column("rep_name", "Class Rep Name", "Person who receives the class codes", aliases=("class representative",)),
        Column("rep_phone", "Class Rep Phone", "10-digit mobile number", aliases=("class rep mobile",)),
        Column("start_date", "Start Date", "DD/MM/YYYY"),
        Column("end_date", "End Date", "DD/MM/YYYY"),
    ],
    Kind.TRAINERS: [
        Column("trainer_code", "Trainer Code", "Unique code, e.g. T001", aliases=("trainer id",), max_length=30),
        Column("name", "Name", "Full name", aliases=("trainer name", "full name")),
        Column("email", "Email", "Used to log in", aliases=("email id", "email address"), max_length=150),
        Column("phone", "Phone", "10-digit WhatsApp number", aliases=("mobile", "mobile no", "phone no", "phone number")),
        Column("subjects", "Subjects", "Separate with commas", required=False, aliases=("subject",), max_length=250),
    ],
    Kind.STUDENTS: [
        Column("project_code", "Project Code", "Must already be imported", max_length=30),
        Column("batch", "Batch", "Must already be imported", aliases=("batch name", "section"), max_length=80),
        Column("roll_no", "Roll No", "Unique within the college", aliases=("roll number", "enrollment no", "enrolment no", "registration no"), max_length=40),
        Column("name", "Name", "Full name", aliases=("student name", "full name")),
        Column("email", "Email", "Optional", required=False, aliases=("email id", "email address"), max_length=254),
        Column("phone", "Phone", "Optional, 10 digits", required=False, aliases=("mobile", "mobile no", "phone no", "phone number")),
    ],
    Kind.TIMETABLE: [
        Column("project_code", "Project Code", "Must already be imported", max_length=30),
        Column("batch", "Batch", "Must already be imported", aliases=("batch name", "section"), max_length=80),
        Column("date", "Date", "DD/MM/YYYY"),
        Column("start", "Start Time", "e.g. 09:00 or 9:00 AM"),
        Column("end", "End Time", "e.g. 11:00 or 11:00 AM"),
        Column("subject", "Subject", "Topic of the class"),
        Column("trainer_code", "Trainer Code", "Must already be imported", aliases=("trainer id",), max_length=30),
        Column("venue", "Venue", "Room or hall", aliases=("room",)),
    ],
}


class FileProblem(Exception):
    """The file as a whole cannot be read."""


@dataclass
class Report:
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    changes: list = field(default_factory=list)
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    items: list = field(default_factory=list)

    def error(self, row, message):
        self.errors.append({"row": row, "message": message})

    def warn(self, row, message):
        self.warnings.append({"row": row, "message": message})

    def finish(self):
        self.errors.sort(key=lambda e: e["row"])
        self.warnings.sort(key=lambda e: e["row"])
        return self

    @property
    def summary(self):
        return f"{self.new} new, {self.updated} updated, {self.unchanged} unchanged"

    @property
    def ok(self):
        return not self.errors


# --- Reading -----------------------------------------------------------------


# Stands for a date or time cell when the caller wanted free text.
DATE_MARK = "\x00date"


def _cell_text(value, keep_lines=False):
    if value is None:
        return ""
    if keep_lines:
        if isinstance(value, (date, time)):
            return DATE_MARK
        if isinstance(value, str):
            return value.replace("\x00", "").replace("\r\n", "\n").strip()
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d" if value.time() == time(0) else "%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return re.sub(r"\s+", " ", str(value).replace("\x00", "")).strip()


def _heading(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _xlsx_rows(data, keep_lines):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(i.file_size for i in archive.infolist()) > MAX_UNZIPPED:
                raise FileProblem("This file is too large to open.")
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheet = book.worksheets[0]
        # Some programs save a wrong sheet size, which would hide rows.
        sheet.reset_dimensions()
        for row in sheet.iter_rows(values_only=True):
            yield [_cell_text(v, keep_lines) for v in row]
    except FileProblem:
        raise
    except Exception as exc:  # openpyxl raises many types for damaged files
        raise FileProblem("This file could not be opened. Save it again as .xlsx and retry.") from exc


def _csv_rows(data, keep_lines):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    try:
        for row in csv.reader(io.StringIO(text, newline="")):
            yield [_cell_text(v, keep_lines) for v in row]
    except csv.Error as exc:
        raise FileProblem("This CSV file could not be read.") from exc


def read_file(kind, name, data):
    return read_rows(COLUMNS[kind], name, data)


def read_rows(columns, name, data, keep_lines=False):
    """Return [{"_row": spreadsheet row number, column key: text, ...}, ...]."""
    if len(data) > MAX_BYTES:
        raise FileProblem("The file is larger than 5 MB. Split it into smaller files.")
    if name.lower().endswith(".xlsx"):
        source = _xlsx_rows(data, keep_lines)
    elif name.lower().endswith(".csv"):
        source = _csv_rows(data, keep_lines)
    else:
        raise FileProblem("Upload an .xlsx or .csv file.")

    positions, rows = None, []
    for number, cells in enumerate(source, start=1):
        if not any(cells):
            continue
        if positions is None:
            positions = _match_headings(columns, cells)
            continue
        row = {"_row": number}
        for key, index in positions.items():
            row[key] = cells[index] if index < len(cells) else ""
        if not any(v for k, v in row.items() if k != "_row"):
            continue
        rows.append(row)
        if len(rows) > MAX_ROWS:
            raise FileProblem(f"The file has more than {MAX_ROWS} rows. Split it into smaller files.")
    if not rows:
        raise FileProblem("The file has no data rows.")
    return rows


def _match_headings(columns, cells):
    names = {}
    for column in columns:
        for label in (column.title, *column.aliases):
            names[_heading(label)] = column
    positions = {}
    for index, cell in enumerate(cells):
        column = names.get(_heading(cell))
        if column is None:
            continue
        if column.key in positions:
            raise FileProblem(f"Two columns both look like “{column.title}”. Keep only one.")
        positions[column.key] = index
    missing = [c.title for c in columns if c.required and c.key not in positions]
    if missing:
        raise FileProblem(
            "Missing columns in the first row: " + ", ".join(missing) + ". Use the template's headings."
        )
    return positions


# --- Checking individual values ----------------------------------------------


def clean_phone(text):
    """Return +<country><number>; a plain 10-digit number is taken as Indian."""
    text = re.sub(r"[\s\-().]", "", text)
    if re.fullmatch(r"(\+?91|0)?[6-9]\d{9}", text):
        return "+91" + text[-10:]
    if re.fullmatch(r"\+(?!91)[1-9]\d{7,14}", text):
        return text
    raise ValueError(f"“{text}” is not a valid mobile number")


def clean_email(text):
    text = text.lower()
    try:
        validate_email(text)
    except ValidationError:
        raise ValueError(f"“{text}” is not a valid email address") from None
    return text


def clean_date(text):
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d-%b-%Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"“{text}” is not a valid date (use DD/MM/YYYY)")


def clean_time(text):
    text = text.upper().replace(".", ":")
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).time().replace(second=0)
        except ValueError:
            continue
    raise ValueError(f"“{text}” is not a valid time (use 09:00 or 9:00 AM)")


def clean_code(text):
    return re.sub(r"\s+", "", text).upper()


CLEANERS = {
    "project_code": clean_code,
    "trainer_code": clean_code,
    "roll_no": clean_code,
    "phone": clean_phone,
    "rep_phone": clean_phone,
    "email": clean_email,
    "date": clean_date,
    "start_date": clean_date,
    "end_date": clean_date,
    "start": clean_time,
    "end": clean_time,
}


def _clean_rows(kind, rows, report):
    """Yield (row number, cleaned values) for rows whose values are all valid."""
    for row in rows:
        values, valid = {}, True
        for column in COLUMNS[kind]:
            text = row.get(column.key, "")
            try:
                if not text:
                    if column.required:
                        raise ValueError(f"{column.title} is empty")
                    values[column.key] = ""
                    continue
                if len(text) > column.max_length:
                    raise ValueError(f"{column.title} is longer than {column.max_length} characters")
                cleaner = CLEANERS.get(column.key)
                values[column.key] = cleaner(text) if cleaner else text
            except ValueError as exc:
                report.error(row["_row"], str(exc))
                valid = False
        if valid:
            yield row["_row"], values


def _update(obj, values, label, report):
    """Set changed values on an existing record and describe the changes."""
    changed = []
    for name, value in values.items():
        old = getattr(obj, name)
        if old != value:
            changed.append(f"{obj._meta.get_field(name).verbose_name}: “{old}” → “{value}”")
            setattr(obj, name, value)
    if changed:
        report.updated += 1
        report.changes.append(f"{label} – " + "; ".join(changed))
    return bool(changed)


# --- Checking each kind of file ----------------------------------------------


def _check_projects(rows, report):
    colleges = {c.name.lower(): c for c in College.objects.all()}
    projects = {p.code: p for p in Project.objects.select_related("college")}
    batches = {(b.project.code, b.name.lower()): b for b in Batch.objects.select_related("project")}
    first_seen, seen_batches = {}, {}
    for number, v in _clean_rows(Kind.PROJECTS, rows, report):
        code = v["project_code"]
        if v["end_date"] < v["start_date"]:
            report.error(number, "End Date is before Start Date")
            continue
        key = (code, v["batch"].lower())
        if key in seen_batches:
            report.error(number, f"Batch {v['batch']} of {code} is repeated (see row {seen_batches[key]})")
            continue
        seen_batches[key] = number

        details = (v["project_name"], v["college"].lower(), v["start_date"], v["end_date"])
        if code in first_seen:
            if first_seen[code][1] != details:
                report.error(number, f"{code} has a different name, college or dates from row {first_seen[code][0]}")
                continue
        else:
            first_seen[code] = (number, details)
            college = colleges.get(v["college"].lower())
            if college is None:
                college = colleges[v["college"].lower()] = College(name=v["college"])
                report.warn(number, f"New college will be created: {v['college']}. Check it is not a different spelling.")
            fields = {"name": v["project_name"], "start_date": v["start_date"], "end_date": v["end_date"]}
            project = projects.get(code)
            if project is None:
                projects[code] = Project(code=code, college=college, **fields)
                report.new += 1
            elif project.college != college:
                report.error(number, f"{code} already belongs to {project.college}")
                continue
            elif not _update(project, fields, code, report):
                report.unchanged += 1
        fields = {"rep_name": v["rep_name"], "rep_phone": v["rep_phone"]}
        batch = batches.get(key)
        if batch is None:
            batch = Batch(project=projects[code], name=v["batch"], **fields)
            report.new += 1
        else:
            if batch.rep_phone != v["rep_phone"]:
                batch.rep_token = new_token()  # the old representative loses access
            if not _update(batch, fields, f"{code} / {batch.name}", report):
                report.unchanged += 1
        report.items.append((projects[code], batch))


def _apply_projects(report):
    for project, batch in report.items:
        if project.college.pk is None:
            project.college.save()
        project.college = project.college  # refresh the stored id after saving
        project.save()
        batch.project = project
        batch.save()


def _check_trainers(rows, report):
    users = list(User.objects.all())
    by_code = {u.trainer_code: u for u in users if u.trainer_code}
    by_email = {u.email: u for u in users}
    codes, emails, phones = {}, {}, {}
    for number, v in _clean_rows(Kind.TRAINERS, rows, report):
        code, email = v["trainer_code"], v["email"]
        clash = False
        for label, seen, value in (("Trainer Code", codes, code), ("Email", emails, email)):
            if value in seen:
                report.error(number, f"{label} {value} is repeated (see row {seen[value]})")
                clash = True
            else:
                seen[value] = number
        trainer = by_code.get(code)
        owner = by_email.get(email)
        if owner and owner is not trainer:
            report.error(number, f"Email {email} is already used by {owner}")
            clash = True
        if clash:
            continue
        if v["phone"] in phones:
            report.warn(number, f"Same phone number as row {phones[v['phone']]}")
        phones.setdefault(v["phone"], number)
        fields = {"full_name": v["name"], "email": email, "phone": v["phone"], "subjects": v["subjects"]}
        if trainer is None:
            trainer = User(trainer_code=code, role=User.Role.TRAINER, **fields)
            trainer.set_unusable_password()
            report.new += 1
        elif not _update(trainer, fields, code, report):
            report.unchanged += 1
        report.items.append(trainer)


def _apply_trainers(report):
    for trainer in report.items:
        trainer.save()


def _batch_lookup():
    return {
        (b.project.code, b.name.lower()): b
        for b in Batch.objects.select_related("project__college")
    }


def _find_batch(batches, number, v, report):
    batch = batches.get((v["project_code"], v["batch"].lower()))
    if batch is None:
        report.error(number, f"There is no batch “{v['batch']}” in project {v['project_code']}. Import projects first.")
    return batch


def _check_students(rows, report):
    batches = _batch_lookup()
    cleaned = []
    for number, v in _clean_rows(Kind.STUDENTS, rows, report):
        batch = _find_batch(batches, number, v, report)
        if batch:
            cleaned.append((number, v, batch))
    college_ids = {batch.project.college_id for _, _, batch in cleaned}
    existing = {
        (s.college_id, s.roll_no): s for s in Student.objects.filter(college_id__in=college_ids)
    }
    enrolled = set(
        Student.batches.through.objects.filter(student__college_id__in=college_ids)
        .values_list("student_id", "batch_id")
    )
    seen, contacts, in_batch = {}, {}, {}
    for number, v, batch in cleaned:
        key = (batch.project.college_id, v["roll_no"])
        if (key, batch.pk) in in_batch:
            report.error(number, f"Roll No {v['roll_no']} is repeated in {batch} (see row {in_batch[key, batch.pk]})")
            continue
        in_batch[key, batch.pk] = number
        fields = {"name": v["name"], "email": v["email"], "phone": v["phone"]}
        if key in seen:  # same student, second batch
            first, student, first_fields = seen[key]
            if fields != first_fields:
                report.error(number, f"Roll No {v['roll_no']} has different details in row {first}")
                continue
        else:
            student = existing.get(key)
            if student is None:
                student = Student(college_id=key[0], roll_no=v["roll_no"], **fields)
                report.new += 1
            else:
                # An empty optional cell must not wipe a stored email or phone.
                kept = {k: value for k, value in fields.items() if value}
                joins = (student.pk, batch.pk) not in enrolled
                if not _update(student, kept, v["roll_no"], report):
                    if joins:
                        report.updated += 1
                        report.changes.append(f"{v['roll_no']} – added to {batch}")
                    else:
                        report.unchanged += 1
            seen[key] = (number, student, fields)
            for label in ("email", "phone"):
                if v[label]:
                    first = contacts.setdefault((label, v[label]), number)
                    if first != number:
                        report.warn(number, f"Same {label} as row {first}, but a different student")
        report.items.append((student, batch))


def _apply_students(report):
    students = list({id(s): s for s, _ in report.items}.values())
    Student.objects.bulk_create([s for s in students if s.pk is None], batch_size=500)
    Student.objects.bulk_update(
        [s for s in students if s.pk is not None], ["name", "email", "phone"], batch_size=500
    )
    link = Student.batches.through
    link.objects.bulk_create(
        [link(student_id=s.pk, batch_id=b.pk) for s, b in report.items],
        batch_size=500,
        ignore_conflicts=True,
    )


def _check_timetable(rows, report):
    batches = _batch_lookup()
    trainers = {u.trainer_code: u for u in User.objects.filter(role=User.Role.TRAINER)}
    now = timezone.now()
    planned = {}
    for number, v in _clean_rows(Kind.TIMETABLE, rows, report):
        batch = _find_batch(batches, number, v, report)
        trainer = trainers.get(v["trainer_code"])
        if trainer is None:
            report.error(number, f"Trainer {v['trainer_code']} does not exist. Import trainers first.")
        elif not trainer.is_active:
            report.error(number, f"Trainer {v['trainer_code']} is deactivated")
            trainer = None
        if not (batch and trainer):
            continue
        project = batch.project
        if not project.start_date <= v["date"] <= project.end_date:
            report.error(number, f"{v['date']:%d/%m/%Y} is outside the dates of {project.code}")
            continue
        if v["end"] <= v["start"]:
            report.error(number, "End Time must be after Start Time (check AM/PM)")
            continue
        starts = timezone.make_aware(datetime.combine(v["date"], v["start"]))
        ends = timezone.make_aware(datetime.combine(v["date"], v["end"]))
        key = (batch.pk, starts)
        if key in planned:
            report.error(number, f"{batch} has two classes starting at the same time (see row {planned[key]['row']})")
            continue
        if starts < now:
            report.warn(number, "This class is in the past")
        if ends - starts > timedelta(hours=6):
            report.warn(number, "This class is longer than 6 hours")
        planned[key] = {
            "row": number, "batch": batch, "trainer": trainer, "batch_id": batch.pk,
            "trainer_id": trainer.pk, "starts_at": starts, "ends_at": ends,
            "subject": v["subject"], "venue": v["venue"],
        }
    if not planned:
        return

    first = min(p["starts_at"] for p in planned.values()) - timedelta(days=1)
    last = max(p["ends_at"] for p in planned.values())
    current = {
        (s.batch_id, s.starts_at): s
        for s in ClassSession.objects.filter(
            status=ClassSession.Status.SCHEDULED, starts_at__gte=first, starts_at__lte=last
        ).select_related("batch__project", "trainer")
    }
    slots = list(planned.values()) + [
        {"row": None, "batch": s.batch, "batch_id": s.batch_id, "trainer_id": s.trainer_id,
         "trainer": s.trainer, "starts_at": s.starts_at, "ends_at": s.ends_at}
        for key, s in current.items() if key not in planned
    ]
    for one, two, who in find_clashes(slots):
        if two["row"] is None or (one["row"] and one["row"] > two["row"]):
            one, two = two, one
        if two["row"] is None:
            continue  # both already saved
        name = two["trainer"] if who == "trainer" else two["batch"]
        other = f"row {one['row']}" if one["row"] else "a class already in the timetable"
        at = timezone.localtime(one["starts_at"])
        report.error(two["row"], f"{name} is already busy: overlaps {other} ({one['batch']}, {at:%d/%m/%Y %H:%M})")

    for key, p in planned.items():
        fields = {k: p[k] for k in ("trainer", "subject", "venue", "ends_at")}
        session = current.get(key)
        if session is None:
            session = ClassSession(batch=p["batch"], starts_at=p["starts_at"], **fields)
            report.new += 1
        else:
            # Show local time in the list of changes.
            session.ends_at = timezone.localtime(session.ends_at)
            label = f"{p['batch']} {timezone.localtime(p['starts_at']):%d/%m/%Y %H:%M}"
            old_trainer = session.trainer
            if not _update(session, fields, label, report):
                report.unchanged += 1
            elif session.starts_at <= now:
                report.error(p["row"], "This class has already started. Change it on its Edit page.")
            elif old_trainer != session.trainer:
                attendance.clear_progress(session)
        report.items.append(session)


def _apply_timetable(report):
    for session in report.items:
        existed = session.pk is not None
        session.save()
        if existed:
            attendance.close_stale_alerts(session)


HANDLERS = {
    Kind.PROJECTS: (_check_projects, _apply_projects),
    Kind.TRAINERS: (_check_trainers, _apply_trainers),
    Kind.STUDENTS: (_check_students, _apply_students),
    Kind.TIMETABLE: (_check_timetable, _apply_timetable),
}


def check(kind, rows):
    report = Report()
    HANDLERS[kind][0](rows, report)
    return report.finish()


@transaction.atomic
def apply(kind, rows):
    """Check again, because data may have changed since the preview, then save."""
    report = check(kind, rows)
    if report.ok:
        HANDLERS[kind][1](report)
    return report


# --- Templates ---------------------------------------------------------------


def build_workbook(kind, rows=()):
    """An .xlsx with the right headings, a help sheet and optional rows."""
    book = Workbook()
    sheet = book.active
    sheet.title = Kind(kind).label
    sheet.append([c.title for c in COLUMNS[kind]])
    for row in rows:
        sheet.append(list(row))
    sheet.freeze_panes = "A2"
    guide = book.create_sheet("Help")
    guide.append(["Column", "Required", "What to enter"])
    for column in COLUMNS[kind]:
        guide.append([column.title, "Yes" if column.required else "No", column.help])
    for ws in (sheet, guide):
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for letter in "ABCDEFGH":
            ws.column_dimensions[letter].width = 24
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
