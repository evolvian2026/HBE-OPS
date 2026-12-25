import io
from datetime import timedelta
from unittest import mock

from django.urls import reverse
from openpyxl import load_workbook

from . import content
from .errors import Refused
from .importer import FileProblem
from .models import AuditLog, Blueprint, BlueprintRow, Paper, Question
from .test_attendance import Base


class ContentBase(Base):
    def setUp(self):
        super().setUp()
        self.r1 = self.user("r1", "reviewer")
        self.r2 = self.user("r2", "reviewer")
        self.admin = self.user("admin", "admin")
        self.blueprint = Blueprint.objects.create(name="B", subject="Maths")
        for topic, kind, count, marks in (("Sums", "mcq", 6, 1), ("Proof", "descriptive", 1, 5)):
            BlueprintRow.objects.create(
                blueprint=self.blueprint, topic=topic, difficulty="easy", kind=kind, count=count, marks=marks
            )
        self.exam = self.make("exam", "Exam")

    def make(self, kind, title, author=None):
        paper = Paper.objects.create(
            kind=kind, title=title, project=self.project, blueprint=self.blueprint,
            needed_on=self.start.date() + timedelta(days=20), author=author or self.trainer,
        )
        content.build_questions(paper)
        return paper

    def write(self, paper, number, text=None, options=None, correct=None, answer=""):
        text = text or f"{paper.title}: what is {number} + 1?"
        if number == 7:
            options, correct, answer = [], "", answer or "Because"
        content.save_question(
            paper.pk, paper.author, number, text, ["1", "2", "3"] if options is None else options,
            "ABC"[number % 3] if correct is None else correct, answer,
        )

    def fill(self, paper):
        for number in range(1, 8):
            self.write(paper, number)

    def submit(self, paper, roll=0.99):
        with mock.patch("random.SystemRandom.random", return_value=roll):
            content.submit(paper.pk, paper.author)
        paper.refresh_from_db()

    def approve(self, paper, reviewer=None):
        reviewer = reviewer or self.r1
        content.claim(paper.pk, reviewer)
        for number in range(1, 8):
            content.review_question(paper.pk, reviewer, number, True, "")
        content.approve(paper.pk, reviewer)
        paper.refresh_from_db()

    def errors(self, paper):
        return content.find_errors(list(paper.questions.all()))


class RuleTests(ContentBase):
    def test_blueprint_fixes_the_questions(self):
        self.assertEqual((self.exam.questions.count(), self.blueprint.total), (7, 11))
        self.assertEqual(self.exam.questions.last().kind, "descriptive")
        self.assertEqual((self.exam.needed_on - self.exam.due_on).days, 7)
        self.assertEqual((self.exam.needed_on - self.make("practice", "P").due_on).days, 3)

    def test_errors_block_submission(self):
        self.assertEqual(len(self.errors(self.exam)), 7)
        self.fill(self.exam)
        self.assertEqual(self.errors(self.exam), [])
        cases = [
            ((1, "Q?", ["1"], "A"), "Fewer than two"),
            ((1, "Q?", ["1", "", "3"], "A"), "middle is empty"),
            ((1, "Q?", ["Two", "two ", "3"], "A"), "options are the same"),
            ((1, "Q?", ["1", "2"], ""), "correct option is missing"),
            ((1, "Q?", ["1", "2"], "C"), "does not exist"),
            ((2, "exam:  What is 1 + 1 ", ["3", "2", "1"], "A"), "Same as question 1"),
        ]
        for args, message in cases:
            with self.subTest(message):
                self.fill(self.exam)
                self.write(self.exam, *args)
                self.assertIn(message, self.errors(self.exam)[0][1])
                with self.assertRaises(Refused):
                    self.submit(self.exam)

    def test_symbols_matter_when_comparing(self):
        self.fill(self.exam)
        self.write(self.exam, 1, "What is 5+3?")
        self.write(self.exam, 2, "What is 5-3?")
        self.assertEqual(self.errors(self.exam), [])

    def test_exam_is_always_reviewed(self):
        self.fill(self.exam)
        self.submit(self.exam)
        self.assertEqual(self.exam.status, "review")

    def test_practice_sampling(self):
        for roll, status in ((0.99, "approved"), (0.19, "review")):
            paper = self.make("practice", f"Set {roll}")
            self.fill(paper)
            self.submit(paper, roll)
            self.assertEqual(paper.status, status)

    def test_flagged_practice_is_reviewed_and_exam_reuse_stays_private(self):
        self.fill(self.exam)
        paper = self.make("practice", "Set", self.other)
        self.fill(paper)
        self.write(paper, 1, "Exam: what is 1 + 1?")
        self.submit(paper)
        self.assertEqual((paper.status, len(paper.flags), paper.flags[0]["private"]), ("review", 1, True))
        content.claim(paper.pk, self.r1)
        content.send_back(paper.pk, self.r1, "Replace question 1")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse("paper_detail", args=[paper.pk])), "exam paper Exam")
        self.write(paper, 1, "Something new entirely?")
        self.submit(paper)
        self.assertEqual((paper.status, paper.flags), ("review", []))

    def test_changing_an_option_does_not_hide_reuse(self):
        self.write(self.exam, 1, "What is 25% of 80?", ["15", "20"], "B")
        self.write(self.exam, 2, "Find the odd one out", ["15", "20"], "B")
        paper = self.make("practice", "Set")
        self.fill(paper)
        self.write(paper, 3, "Find the odd one out", ["cat", "dog"], "B")
        self.assertEqual(content.find_flags(paper, list(paper.questions.all())), [])
        self.write(paper, 4, "What is 25% of  80", ["15", "20", "40"], "B")
        self.submit(paper, roll=0.99)
        self.assertEqual((paper.status, [f["number"] for f in paper.flags]), ("review", [4]))
        self.assertIn("Same wording as question 1 of exam paper", paper.flags[0]["text"])

    def test_same_answer_letter_is_flagged(self):
        for number in range(1, 8):
            self.write(self.exam, number, correct="B")
        self.submit(self.exam)
        self.assertIn("The answer is B in 6 of 6", self.exam.flags[0]["text"])

    def test_nobody_reviews_their_own_work(self):
        paper = self.make("exam", "Mine", self.r1)
        self.fill(paper)
        self.submit(paper)
        with self.assertRaisesMessage(Refused, "own work"):
            content.claim(paper.pk, self.r1)
        # Handing the paper to someone else does not change who wrote it.
        Paper.objects.filter(pk=paper.pk).update(author=self.trainer)
        with self.assertRaisesMessage(Refused, "own work"):
            content.claim(paper.pk, self.r1)
        self.approve(paper, self.r2)
        self.assertEqual(paper.status, "approved")

    def test_review_round_trip(self):
        self.fill(self.exam)
        self.submit(self.exam)
        with self.assertRaisesMessage(Refused, "Start the review"):
            content.approve(self.exam.pk, self.r1)
        content.claim(self.exam.pk, self.r1)
        with self.assertRaises(Refused):
            content.review_question(self.exam.pk, self.r1, 1, False, "")
        with self.assertRaisesMessage(Refused, "Mark a question"):
            content.send_back(self.exam.pk, self.r1, "")
        content.review_question(self.exam.pk, self.r1, 1, False, "Wrong key")
        for number in range(2, 8):
            content.review_question(self.exam.pk, self.r1, number, True, "")
        with self.assertRaisesMessage(Refused, "1 questions"):
            content.approve(self.exam.pk, self.r1)
        content.send_back(self.exam.pk, self.r1, "")
        with self.assertRaisesMessage(Refused, "Change every question"):
            self.submit(self.exam)
        self.exam.refresh_from_db()
        self.assertEqual(self.exam.times_returned, 1)
        self.write(self.exam, 1, "Better question?")
        self.write(self.exam, 2)  # unchanged, so it stays reviewed
        self.submit(self.exam)
        states = list(self.exam.questions.values_list("review_state", flat=True))
        self.assertEqual(states, ["", "ok", "ok", "ok", "ok", "ok", "ok"])

    def test_release_only_after_approval_and_withdrawal(self):
        with self.assertRaises(Refused):
            content.release(self.exam.pk)
        paper = self.make("practice", "Set")
        self.fill(paper)
        self.submit(paper)
        content.release(paper.pk)
        with self.assertRaises(Refused):
            self.write(paper, 1, "Sneaky edit")
        with self.assertRaises(Refused):
            content.reopen(paper.pk, "")
        content.reopen(paper.pk, "Question 3 is wrong")
        self.write(paper, 3, "Fixed question?")
        self.submit(paper)
        self.assertEqual(paper.status, "review")  # never automatic after a mistake


class ExcelTests(ContentBase):
    def sheet(self):
        book = load_workbook(io.BytesIO(content.build_excel(self.exam)))
        return book, book.worksheets[0]

    def load(self, book):
        out = io.BytesIO()
        book.save(out)
        return content.load_excel(self.exam.pk, self.trainer, "q.xlsx", out.getvalue())

    def test_round_trip_keeps_text_exactly(self):
        text = "=SUM(A1)\n  for i in x:\n    print(i)"
        self.write(self.exam, 1, text, ["1/2", "0.50", "=3"], "B")
        book, sheet = self.sheet()
        self.assertEqual((sheet["F2"].data_type, sheet["G2"].number_format), ("s", "@"))
        self.assertEqual(self.load(book), 0)
        for column, value in zip("FGHIL", ("New?", "a", "b", 5, "c")):
            sheet[f"{column}3"] = value
        self.assertEqual(self.load(book), 1)
        q = self.exam.questions.get(number=2)
        self.assertEqual((q.text, q.options, q.correct, q.written_by), ("New?", ["a", "b", "5"], "C", self.trainer))

    def test_bad_files_save_nothing(self):
        def date(sheet):
            sheet["F2"], sheet["G2"] = "Q", self.start.date()

        cases = [
            (lambda s: s.__setitem__("E2", "9"), "marks were changed"),
            (lambda s: s.__setitem__("A3", "1"), "repeated"),
            (date, "into a date"),
            (lambda s: s.__setitem__("G2", "x"), "question is empty"),
            (lambda s: (s.__setitem__("F2", "Q"), s.__setitem__("L2", "AB")), "one letter"),
            (lambda s: (s.__setitem__("F8", "Q"), s.__setitem__("G8", "x")), "descriptive"),
        ]
        for change, message in cases:
            with self.subTest(message):
                book, sheet = self.sheet()
                sheet["F4"] = "A good question?"
                change(sheet)
                with self.assertRaisesRegex(FileProblem, message):
                    self.load(book)
        self.assertFalse(self.exam.questions.exclude(text="").exists())


class PageTests(ContentBase):
    def url(self, name, *args):
        return reverse(name, args=[self.exam.pk, *args])

    def status(self, user, url):
        self.client.force_login(user)
        return self.client.get(url).status_code

    def test_exam_questions_are_hidden_until_approved(self):
        self.fill(self.exam)
        detail, excel, sheet = self.url("paper_detail"), self.url("paper_excel"), self.url("paper_print", "paper")
        secret = "what is 3 + 1"
        self.client.force_login(self.central)
        self.assertNotContains(self.client.get(detail), secret)
        for user in (self.central, self.other, self.r1):
            self.assertEqual(self.status(user, excel), 404)
            self.assertEqual(self.status(user, sheet), 404)
        self.assertEqual(self.status(self.r1, detail), 404)
        self.assertEqual(self.status(self.other, detail), 404)
        self.submit(self.exam)
        self.assertEqual(self.status(self.r1, detail), 200)
        self.assertEqual(self.status(self.central, excel), 404)
        self.approve(self.exam)
        self.assertEqual(self.status(self.central, sheet), 200)
        content.release(self.exam.pk)
        self.make_class(trainer=self.other, start=self.start + timedelta(days=1))
        self.assertEqual(self.status(self.other, sheet), 404)
        self.assertTrue(AuditLog.objects.filter(action__startswith="Exam paper opened").exists())

    def test_released_practice_reaches_the_projects_trainers(self):
        paper = self.make("practice", "Set", self.r1)
        self.fill(paper)
        self.submit(paper)
        sheet = reverse("paper_print", args=[paper.pk, "paper"])
        self.assertEqual(self.status(self.trainer, sheet), 404)
        content.release(paper.pk)
        self.client.force_login(self.trainer)
        self.assertContains(self.client.get(reverse("papers")), "Question sheet")
        self.assertNotContains(self.client.get(sheet), "Because")
        self.assertContains(self.client.get(reverse("paper_print", args=[paper.pk, "answers"])), "Because")
        self.assertEqual(self.status(self.other, sheet), 404)  # teaches elsewhere

    def test_full_flow_through_the_pages(self):
        self.client.force_login(self.trainer)
        detail = self.url("paper_detail")
        for number in range(1, 8):
            data = {"text": f"Q{number}?", "answer": "Because", "next": ""}
            if number < 7:
                data |= {"option_A": "1", "option_B": "2", "correct": "AB"[number % 2]}
            response = self.client.post(self.url("question_edit", number), data)
        self.assertEqual(response.url, f"{detail}#q7")
        self.assertContains(self.client.get(detail), "No problems found")
        self.client.post(detail, {"action": "submit"})
        self.assertEqual(self.client.get(self.url("question_edit", 1)).status_code, 404)
        self.assertEqual(self.client.post(detail, {"action": "release"}).status_code, 403)
        self.client.force_login(self.r1)
        self.assertContains(self.client.get("/"), "To review (1)")
        self.client.post(detail, {"action": "claim"})
        for number in range(1, 8):
            self.client.post(detail, {"action": "ok", "number": number})
        self.client.post(detail, {"action": "approve"})
        self.client.force_login(self.central)
        self.assertContains(self.client.get("/"), "Approved content to release")
        self.client.post(detail, {"action": "release"})
        self.exam.refresh_from_db()
        self.assertEqual((self.exam.status, self.exam.reviewer), ("released", self.r1))
        self.assertContains(self.client.get(self.url("paper_print", "answers")), "Because")
        self.client.post(detail, {"action": "reopen", "note": "Typo"})
        self.exam.refresh_from_db()
        self.assertEqual(self.exam.status, "draft")

    def test_overdue_and_urgent_content(self):
        self.at(self.start + timedelta(days=13))
        self.client.force_login(self.central)
        self.assertNotContains(self.client.get("/"), "Content overdue")
        self.at(self.start + timedelta(days=14))
        self.assertContains(self.client.get("/"), "Content overdue")
        self.fill(self.exam)
        self.submit(self.exam)
        self.at(self.start + timedelta(days=17))
        self.assertContains(self.client.get("/"), "Content needed within 3 days")

    def test_central_forms(self):
        self.client.force_login(self.central)
        rows = {"rows-TOTAL_FORMS": "2", "rows-INITIAL_FORMS": "0", "name": "New", "subject": "S",
                "rows-0-topic": "T", "rows-0-difficulty": "hard", "rows-0-kind": "mcq", "rows-0-count": "3",
                "rows-0-marks": "2", "rows-1-topic": ""}
        url = reverse("blueprint_new")
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertContains(self.client.post(url, rows | {"rows-0-count": "0"}), "greater than or equal to 1")
        self.assertContains(self.client.post(url, rows | {"rows-TOTAL_FORMS": "0"}), "at least one row")
        self.client.post(url, rows)
        blueprint = Blueprint.objects.get(name="New")
        self.assertEqual((blueprint.question_count, blueprint.total), (3, 6))
        data = {"kind": "exam", "title": "T", "project": self.project.pk, "blueprint": blueprint.pk,
                "needed_on": "2027-05-01", "author": self.trainer.pk}
        self.client.post(reverse("paper_new"), data)
        paper = Paper.objects.get(title="T")
        self.assertEqual(paper.questions.count(), 3)
        edit = reverse("paper_edit", args=[paper.pk])
        self.client.post(edit, data | {"blueprint": self.blueprint.pk})
        self.assertEqual(paper.questions.count(), 7)
        self.write(paper, 1)
        self.client.post(edit, data | {"title": "T2"})  # the blueprint is fixed now
        self.assertEqual((paper.questions.count(), Question.objects.filter(paper=paper).first().text != ""), (7, True))
        self.client.post(reverse("paper_delete", args=[paper.pk]))
        self.assertTrue(Paper.objects.filter(pk=paper.pk).exists())
        for name in ("papers", "blueprints"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        self.assertRedirects(self.client.get(reverse("blueprint_edit", args=[self.blueprint.pk])), reverse("blueprints"))
        self.client.force_login(self.trainer)
        self.assertEqual(self.client.get(edit).status_code, 403)
