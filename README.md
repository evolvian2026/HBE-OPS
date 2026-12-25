# HBE Ops

Operations platform for training projects at universities and colleges.

**Built so far:** logins and roles; checked import of projects, trainers, students and timetables;
timetable editing; activity log; class check-in and check-out; alerts; breaches and disputes; viva marks;
exam and practice content with review; dashboard and monthly trainer records;
WhatsApp messages (test mode until an account is connected).

## Try it on a computer

Needs Python 3.12 or later. On Windows, activate with `.venv\Scripts\activate` and use `set DEBUG=1`.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DEBUG=1
python manage.py migrate
python manage.py seed_demo
python manage.py runserver
```

Open http://localhost:8000. `seed_demo` prints the demo logins; all its data is made up.
`demo-trainer@example.com` has a class starting 10 minutes after you run it, for trying check-in.

## Roles

| Role | Access |
|---|---|
| Admin | Everything, including staff accounts and the activity log |
| Central team | Projects, students, timetable, trainers, imports |
| Content reviewer | Reviews exam papers and practice sets; can also be asked to write them |
| Trainer | Own classes, and names and roll numbers in the batches they teach |

There are no default passwords. Admin or the central team creates a one-time login link for each person.

## Import rules

- Order: projects, trainers, students, timetable.
- A file with any error is rejected as a whole. Nothing is saved until someone confirms the preview.
- Uploading again updates matching records. It never deletes records missing from the file.
- Records match on project code + batch, trainer code, college + roll number, and batch + start time.
  So correct a roll number or move a class on its Edit page, not by importing again.

## Class discipline rules

The limits are constants at the top of `ops/attendance.py`.

- Confirm by 18:00 the day before, arrive 15 minutes before, start with the start code, finish with
  the finish code. Each missed step raises an alert; "class has not started" is marked for admin.
- Starting more than 5 minutes late, finishing more than 5 minutes early, not checking out within
  30 minutes of the end, or not taking the class is a breach. One class gives at most one breach.
- The first breach in a calendar month is a warning. Later ones cost half a day's pay (up to 15 minutes,
  or a missing check-out) or a full day's, and never more than one day's pay for one date.
- Trainers have 48 hours to dispute. The central team then upholds or cancels.
- Trainers given a class less than an hour before it starts are not penalised for a late start or no-show.
- Saying "can't come" by 18:00 the day before is not a breach. Later than that, it is.

Class representatives get their codes from a private link (Projects > project > Class code link).

## Viva marks rules

The limits are constants at the top of `ops/viva.py`.

- The central team creates a rubric and a viva; the trainer picks students from the batch list.
- Marks are whole or half numbers within each criterion's maximum. The app adds the total.
- The marks page must be opened with internet. After that, marks are kept on the phone and sent
  when the connection returns.
- Marks can be submitted only when every student is marked or absent. They are due on the day of the viva.
- Flagged for checking: full marks, zero, and totals more than 2 standard deviations from the average
  (with at least 8 marked). A random 10% of the rest is checked too.
- Flagged for the whole viva: half or more students with the same total, or more than 30% absent.
  Locking then needs an explanation.
- Locked marks change only through a request that a second person approves. The original is kept.
- Printing and Excel download work only for locked marks.

## Content rules

The limits are constants at the top of `ops/content.py`.

- A blueprint fixes each question's topic, difficulty, type and marks. Authors fill in the questions on
  screen or in an Excel file that already lists them.
- Exam papers are due 7 days before the exam, practice sets 3 days before use.
- A paper cannot be submitted with an empty question, a missing answer, repeated options or a
  question repeated within it.
- Every exam paper is reviewed. So are a random 20% of practice sets, and any practice set that was
  flagged, for example because a question was used before. Other practice sets are approved automatically.
- Reviewers and admin can review, but nobody can review a paper containing questions they wrote.
- Before approval, exam questions are visible only to the author, reviewers and admin.
- Only approved content can be printed or released. Released practice sets appear for trainers who
  teach in that project; released exam papers do not.
- Content is text only. Pictures and charts are not supported.

## Dashboard and trainer records

`ops/reports.py` works out every figure from the attendance, breaches, vivas and content. Nothing is
stored separately, so correcting a record corrects its report.

- A class counts once its end time has passed. Cancelled classes never count.
- "Ran as planned" means that the class was taken and has no breach, or only a cancelled one.
- Hours taught are the time between check-in and check-out that falls inside the timetable.
  A class with no check-out adds no hours until the central team corrects its attendance.
- Vivas count in the month of the viva, content in the month of its submission deadline.
- A trainer's month is final when it has ended and none of its breaches is undecided.
- Trainers see their own record only.

## WhatsApp messages

`ops/notices.py` decides who is told what and when. `ops/whatsapp.py` sends it and has the exact texts.

| Message | To | When |
|---|---|---|
| Confirm tomorrow's classes | Trainer | 10:00 the day before, one message for all classes |
| Classes not confirmed | Central team | 18:00 the day before, one message for all classes |
| Can't come, or not arrived | Central team | At once |
| Class not started | Trainer, central team, admin | 5 minutes after the start time |
| Not checked out | Trainer | 5 minutes after the end time |
| Breach recorded or decided, work returned | Trainer or author | At once, but only from 8:00 to 20:00 |
| Content due tomorrow, viva marks due today | Author, examiner | 10:00, 17:00 |

- People get messages only after agreeing in the app, for the number they saw. They can stop in the app
  or by replying STOP. A changed phone number needs a new agreement.
- Messages never contain class codes, marks or student details.
- A message is dropped if the problem is solved first or it is too late to be useful.
- Failed messages are retried for about 15 minutes. Problems show on the operations home page.

To go live, in Meta's WhatsApp Manager:

1. Create each text on the Messages > Texts for approval page as a Utility template, with the same name
   and language, and wait for approval.
2. Set `WHATSAPP_TOKEN` (a permanent system user token), `WHATSAPP_PHONE_ID`, `WHATSAPP_APP_SECRET` and
   `WHATSAPP_VERIFY_TOKEN` (any long random value) on the server. Never commit them.
3. Set the webhook address to `https://<your address>/whatsapp/reports/` with that verify token, and
   subscribe it to `messages`.

`WHATSAPP_API` holds the API version, which Meta retires after about two years. `WHATSAPP_LANGUAGE` must
match the approved templates.

## Live server

Set these environment variables, run `migrate` and `collectstatic`, create the first admin with
`python manage.py create_admin`, and serve `config.wsgi` with gunicorn behind HTTPS.

| Variable | Example |
|---|---|
| `SECRET_KEY` | a long random value |
| `DATABASE_URL` | `postgres://user:password@host/dbname` |
| `ALLOWED_HOSTS` | `ops.example.com` |
| `CSRF_TRUSTED_ORIGINS` | `https://ops.example.com` |
| `SUPPORT_PHONE` | central team number shown to trainers |
| `DEDUCTIONS_ACTIVE` | `1` once deductions really apply to pay; leave unset during the pilot |

Run the class checks every minute, for example with cron. No alerts or messages go out without it:

```
* * * * * cd /path/to/app && .venv/bin/python manage.py check_classes
```

The proxy must set `X-Forwarded-Proto` itself and discard any value sent by the browser.

### Neon database

Use the connection string from Neon's dashboard as `DATABASE_URL`, including `?sslmode=require`.
Run `migrate` with the direct address; the app can use the pooled (`-pooler`) one. The string contains
the password, so keep it out of this repository.

## Tests

```bash
DEBUG=1 python manage.py test --parallel
```

## Preview on GitHub Pages

`docs/` is a click-through preview with made-up data. GitHub Pages serves only fixed files, so it cannot
run the app itself. Rebuild it after changing screens:

```bash
DEBUG=1 python tools/build_preview.py
```
