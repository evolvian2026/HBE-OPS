"""Made-up data for trying the app. No real people."""
from datetime import time, timedelta

from .models import ImportRun

Kind = ImportRun.Kind
FIRST = ["Aarav", "Diya", "Kabir", "Meera", "Rohan", "Isha", "Arjun", "Tara", "Vivaan", "Naina"]
LAST = ["Sample", "Example", "Demo", "Test"]
PROJECTS = [
    ("NU-APT-01", "Aptitude Training", "North Sample University"),
    ("SU-TECH-01", "Technical Training", "South Sample University"),
]
BATCHES = ["Batch A", "Batch B"]
SUBJECTS = ["Quantitative Aptitude", "Verbal Ability", "Python", "Data Structures"]
PER_BATCH = 20


def sample_rows(kind, today):
    if kind == Kind.PROJECTS:
        return [
            (code, name, college, batch, f"Rep {p * 2 + b + 1} Sample", f"90000001{p}{b}",
             today - timedelta(days=7), today + timedelta(days=90))
            for p, (code, name, college) in enumerate(PROJECTS)
            for b, batch in enumerate(BATCHES)
        ]
    if kind == Kind.TRAINERS:
        return [
            (f"T{n:03}", f"Trainer {n} Sample", f"trainer{n}@example.com", f"90000002{n:02}",
             SUBJECTS[(n - 1) % 4])
            for n in range(1, 5)
        ]
    if kind == Kind.STUDENTS:
        rows = []
        for p, (code, _, _) in enumerate(PROJECTS):
            for n in range(PER_BATCH * len(BATCHES)):
                roll = f"{code.split('-')[0]}27{n + 1:03}"
                name = f"{FIRST[n % 10]} {LAST[n // 10]}"
                rows.append((code, BATCHES[n // PER_BATCH], roll, name,
                             f"{roll.lower()}@example.com", f"9000{p + 1}{n + 1:05}"))
        return rows
    rows = []
    for day in range(14):
        date = today + timedelta(days=day)
        if date.weekday() == 6:
            continue
        for p, (code, _, _) in enumerate(PROJECTS):
            for b, batch in enumerate(BATCHES):
                n = p * 2 + b
                for start, end, who in ((time(9), time(11), n), (time(14), time(16), p * 2 + 1 - b)):
                    rows.append((code, batch, date, start, end, SUBJECTS[who], f"T{who + 1:03}", f"Room {101 + n}"))
    return rows


def broken_student_rows(today):
    """The student sample with typical mistakes, to show what the checks catch."""
    rows = [list(r) for r in sample_rows(Kind.STUDENTS, today)[:12]]
    rows[2][3] = ""
    rows[4][2] = rows[3][2]
    rows[6][5] = "98765"
    rows[8][1] = "Batch Z"
    rows[10][4] = "not-an-email"
    return rows
