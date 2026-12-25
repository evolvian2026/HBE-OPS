"""Exam papers and practice sets: writing, automatic checks, review and release."""
import hashlib
import io
import random
import re
from collections import Counter, defaultdict

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

from . import importer, notices
from .errors import Refused
from .importer import Column, FileProblem
from .models import ClassSession, Paper, Question, User

PRACTICE_REVIEW_SHARE = 0.20
MIN_FOR_KEY_PATTERN = 5
SAME_KEY_SHARE = 0.6
LETTERS = "ABCDE"
LONG_STEM = 40  # shorter wording without numbers, like "Find the odd one out", repeats fairly

Status, Kind, Review = Paper.Status, Paper.Kind, Question.Review
MCQ = Question.Kind.MCQ


# --- Who may do what ---------------------------------------------------------


def can_read(user, paper):
    """Exam questions stay with the author and reviewers until they are approved."""
    if user.pk == paper.author_id or user.role == User.Role.ADMIN:
        return True
    if user.role == User.Role.REVIEWER:
        return paper.status != Status.DRAFT
    if user.role == User.Role.CENTRAL:
        return paper.is_final
    return paper.pk in released_for(user).values_list("pk", flat=True)


def released_for(trainer):
    """Released practice sets of the projects this trainer teaches in."""
    teaches = ClassSession.objects.filter(trainer=trainer, status=ClassSession.Status.SCHEDULED)
    return Paper.objects.filter(
        kind=Kind.PRACTICE, status=Status.RELEASED, project__in=teaches.values("batch__project")
    )


def can_review(user, paper):
    """Nobody reviews their own work, even if the paper was later given to someone else."""
    return (
        user.role in (User.Role.REVIEWER, User.Role.ADMIN)
        and user.pk != paper.author_id
        and not paper.questions.filter(written_by=user).exists()
    )


# --- Writing -----------------------------------------------------------------


def build_questions(paper):
    """Create the empty questions that the blueprint asks for."""
    paper.questions.all().delete()
    slots = [row for row in paper.blueprint.rows.all() for _ in range(row.count)]
    Question.objects.bulk_create(
        Question(paper=paper, number=n, topic=r.topic, difficulty=r.difficulty, kind=r.kind, marks=r.marks)
        for n, r in enumerate(slots, start=1)
    )


def _squash(text):
    """Ignore case, spacing and a final full stop; keep symbols, as 5+3 is not 5-3."""
    return re.sub(r"\s+", "", text).casefold().rstrip(".:?")


def fingerprint(question):
    if not question.text:
        return ""
    parts = [_squash(question.text), *sorted(_squash(o) for o in question.options)]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def stem_print(question):
    """Identify the wording alone, so that changing an option does not hide a reused question."""
    stem = _squash(question.text)
    if len(stem) < LONG_STEM and not re.search(r"\d", stem):
        return ""
    return hashlib.sha256(stem.encode()).hexdigest()


def _locked(pk):
    return Paper.objects.select_for_update(of=("self",)).select_related("project", "blueprint").get(pk=pk)


def _draft(pk, author):
    paper = _locked(pk)
    if paper.author_id != author.pk or paper.status != Status.DRAFT:
        raise Refused("This paper cannot be edited now.")
    return paper


def _write(question, author, text, options, correct, answer):
    """Store new content. A changed question must be reviewed again."""
    new = (text, options, correct, answer)
    if new == (question.text, question.options, question.correct, question.answer):
        return False
    question.text, question.options, question.correct, question.answer = new
    question.fingerprint, question.stem_print = fingerprint(question), stem_print(question)
    question.written_by = author
    question.review_state = Review.NONE  # the note stays, so the reviewer can see what was asked
    question.save()
    return True


@transaction.atomic
def save_question(paper_pk, author, number, text, options, correct, answer):
    paper = _draft(paper_pk, author)
    _write(paper.questions.get(number=number), author, text, options, correct, answer)


# --- Automatic checks --------------------------------------------------------


def question_errors(question):
    """Problems that stop a paper from being submitted."""
    if not question.text:
        return ["The question is empty"]
    errors = []
    if question.kind == MCQ:
        filled = [o for o in question.options if o]
        if len(filled) < 2:
            errors.append("Fewer than two options")
        elif len(filled) != len(question.options):
            errors.append("An option in the middle is empty")
        if len({_squash(o) for o in filled}) != len(filled):
            errors.append("Two options are the same")
        if not question.correct:
            errors.append("The correct option is missing")
        elif LETTERS.index(question.correct) >= len(question.options):
            errors.append(f"The correct option {question.correct} does not exist")
    elif not question.answer:
        errors.append("The model answer is missing")
    return errors


def find_errors(questions):
    """[(question number, message)] for everything that must be fixed."""
    errors = [(q.number, message) for q in questions for message in question_errors(q)]
    seen = {}
    for q in questions:
        if q.fingerprint and seen.setdefault(q.fingerprint, q.number) != q.number:
            errors.append((q.number, f"Same as question {seen[q.fingerprint]}"))
    return sorted(errors)


def find_flags(paper, questions):
    """[{number, text, private}] that a reviewer should look at.

    Private flags mention other people's exam papers, so the author never sees them.
    """
    flags = []
    prints = {q.fingerprint: q.number for q in questions if q.fingerprint}
    stems = {q.stem_print: q.number for q in questions if q.stem_print}
    used = Question.objects.filter(
        Q(fingerprint__in=prints) | Q(stem_print__in=stems)
    ).exclude(paper=paper).select_related("paper__project")
    for other in used:
        exact = other.fingerprint in prints
        private = other.paper.kind == Kind.EXAM and other.paper.author_id != paper.author_id
        flags.append({
            "number": prints[other.fingerprint] if exact else stems[other.stem_print], "private": private,
            "text": f"{'Also' if exact else 'Same wording as'} question {other.number} of {other.paper.get_kind_display().lower()} {other.paper}",
        })
    repeats = defaultdict(list)
    for q in questions:
        if q.stem_print:
            repeats[q.stem_print].append(q)
    for same in repeats.values():
        for q in same[1:]:
            if q.fingerprint != same[0].fingerprint:
                flags.append({"number": q.number, "private": False,
                              "text": f"Same wording as question {same[0].number}, with other options"})
    keys = [q.correct for q in questions if q.kind == MCQ and q.correct]
    if len(keys) >= MIN_FOR_KEY_PATTERN:
        letter, count = Counter(keys).most_common(1)[0]
        if count / len(keys) >= SAME_KEY_SHARE:
            flags.append({"number": None, "private": False,
                          "text": f"The answer is {letter} in {count} of {len(keys)} multiple choice questions"})
    return sorted(flags, key=lambda f: f["number"] or 0)


# --- Review and release ------------------------------------------------------


@transaction.atomic
def submit(pk, author):
    paper = _draft(pk, author)
    questions = list(paper.questions.all())
    errors = find_errors(questions)
    if errors:
        raise Refused(f"{len(errors)} problems must be fixed before submitting.")
    if any(q.review_state == Review.CHANGE for q in questions):
        raise Refused("Change every question that the reviewer marked, then submit.")
    paper.flags = find_flags(paper, questions)
    if paper.picked_for_review is None:
        chance = random.SystemRandom().random() < PRACTICE_REVIEW_SHARE
        paper.picked_for_review = paper.kind == Kind.EXAM or chance
    if paper.flags:
        paper.picked_for_review = True
    paper.first_submitted_at = paper.first_submitted_at or timezone.now()
    if paper.picked_for_review:
        paper.status = Status.REVIEW
    else:
        paper.status, paper.approved_at, paper.reviewer = Status.APPROVED, timezone.now(), None
    paper.return_note = ""
    paper.save()
    return paper


def _in_review(pk, user):
    paper = _locked(pk)
    if paper.status != Status.REVIEW:
        raise Refused("This paper is not in review.")
    if not can_review(user, paper):
        raise Refused("You cannot review your own work. Another reviewer must do it.")
    return paper


@transaction.atomic
def claim(pk, user):
    """Start a review, or take it over from another reviewer."""
    paper = _in_review(pk, user)
    paper.reviewer = user
    paper.save()


def _my_review(pk, user):
    paper = _in_review(pk, user)
    if paper.reviewer_id != user.pk:
        raise Refused("Start the review first.")
    return paper


@transaction.atomic
def review_question(pk, user, number, ok, note):
    paper = _my_review(pk, user)
    if not ok and not note:
        raise Refused("Say what must change.")
    question = paper.questions.get(number=number)
    question.review_state = Review.OK if ok else Review.CHANGE
    question.review_note = note
    question.save()


@transaction.atomic
def approve(pk, user):
    paper = _my_review(pk, user)
    left = paper.questions.exclude(review_state=Review.OK).count()
    if left:
        raise Refused(f"{left} questions are not marked OK yet.")
    paper.status, paper.approved_at = Status.APPROVED, timezone.now()
    paper.save()


@transaction.atomic
def send_back(pk, user, note):
    paper = _my_review(pk, user)
    marked = paper.questions.filter(review_state=Review.CHANGE).count()
    if not note and not marked:
        raise Refused("Mark a question that needs change, or write a note.")
    paper.status = Status.DRAFT
    paper.return_note = note or f"{marked} questions need changes."
    paper.times_returned += 1
    paper.save()
    notices.on_returned(paper.author, f"{paper.get_kind_display().lower()} {paper.title}", paper)


@transaction.atomic
def release(pk):
    paper = _locked(pk)
    if paper.status != Status.APPROVED:
        raise Refused("Only approved content can be released.")
    paper.status, paper.released_at = Status.RELEASED, timezone.now()
    paper.save()


@transaction.atomic
def reopen(pk, note):
    """Withdraw approved or released content because a mistake was found."""
    paper = _locked(pk)
    if not paper.is_final:
        raise Refused("Only approved or released content can be withdrawn.")
    if not note:
        raise Refused("Say what is wrong, so the author can fix it.")
    paper.status, paper.return_note, paper.picked_for_review = Status.DRAFT, note, True
    paper.approved_at = paper.released_at = None
    paper.times_returned += 1
    paper.save()
    notices.on_returned(paper.author, f"{paper.get_kind_display().lower()} {paper.title}", paper)
    paper.questions.update(review_state=Review.NONE)


# --- Excel -------------------------------------------------------------------

COLUMNS = [
    Column("number", "No", ""),
    Column("topic", "Topic", ""),
    Column("difficulty", "Difficulty", ""),
    Column("kind", "Type", ""),
    Column("marks", "Marks", ""),
    Column("text", "Question", ""),
    *[Column(f"option_{x}", f"Option {x}", "") for x in LETTERS],
    Column("correct", "Correct Option", ""),
    Column("answer", "Answer", ""),
]
HELP = [
    "Fill in the white columns only: Question, Options, Correct Option and Answer.",
    "Do not change No, Topic, Difficulty, Type or Marks. They come from the blueprint.",
    "Multiple choice: fill at least two options, in order from A, and write the letter of the correct one. "
    "Answer is an optional explanation.",
    "Descriptive: leave the options empty and write the model answer or marking points in Answer.",
    "Press Alt+Enter for a new line inside a cell. Pictures are not read.",
    "You can upload a partly filled file. Rows with an empty Question are skipped.",
]


def _fixed(question):
    return [str(question.number), question.topic, question.get_difficulty_display(),
            question.get_kind_display(), str(question.marks)]


def build_excel(paper):
    book = Workbook()
    sheet = book.active
    sheet.title = "Questions"
    sheet.append([c.title for c in COLUMNS])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for q in paper.questions.all():
        options = [*q.options, "", "", "", "", ""][:5]
        for x, value in enumerate([*_fixed(q), q.text, *options, q.correct, q.answer], start=1):
            cell = sheet.cell(q.number + 1, x)
            cell.number_format = "@"  # text, so Excel does not turn 1/2 into a date
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if value:
                cell.value = value
                cell.data_type = "s"
    for letter, width in zip("ABCDEFGHIJKLM", (6, 20, 11, 16, 8, 60, 22, 22, 22, 22, 22, 10, 50)):
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "A2"
    guide = book.create_sheet("Help")
    for line in HELP:
        guide.append([line])
    guide.column_dimensions["A"].width = 120
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


@transaction.atomic
def load_excel(pk, author, name, data):
    """Fill questions from a file. Any error rejects the whole file. Returns the number changed."""
    paper = _draft(pk, author)
    rows = importer.read_rows(COLUMNS, name, data, keep_lines=True)
    questions = {str(q.number): q for q in paper.questions.all()}
    errors, seen, ready = [], set(), []
    for row in rows:
        at = f"Row {row['_row']}"
        question = questions.get(row["number"])
        if question is None or row["number"] in seen:
            errors.append(f"{at}: No “{row['number'][:10]}” is not in this paper or is repeated")
            continue
        seen.add(row["number"])
        if [row[c.key].casefold() for c in COLUMNS[:5]] != [v.casefold() for v in _fixed(question)]:
            errors.append(f"{at}: the topic, difficulty, type or marks were changed")
            continue
        content = [row[c.key] for c in COLUMNS[5:]]
        if importer.DATE_MARK in content:
            errors.append(f"{at}: Excel changed a value into a date or time. Format the cell as Text and type it again")
            continue
        if any(len(value) > 5000 for value in content):
            errors.append(f"{at}: a cell is longer than 5000 characters")
            continue
        text, *options, correct, answer = content
        if not text:
            if any((*options, correct, answer)):
                errors.append(f"{at}: the question is empty but other columns are filled")
            continue
        correct = correct.upper()
        if question.kind == MCQ:
            while options and not options[-1]:
                options.pop()
            if correct and correct not in set(LETTERS):
                errors.append(f"{at}: Correct Option must be one letter from A to E")
                continue
        elif any(options) or correct:
            errors.append(f"{at}: a descriptive question cannot have options")
            continue
        else:
            options = []
        ready.append((question, text, options, correct, answer))
    if errors:
        more = f" …and {len(errors) - 8} more." if len(errors) > 8 else ""
        raise FileProblem("Nothing was saved. " + ". ".join(errors[:8]) + "." + more)
    return sum(_write(question, author, *content) for question, *content in ready)
