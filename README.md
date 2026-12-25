# HBE Ops

Operations platform for training projects at universities and colleges.

**Built so far (step 1):** logins and roles; checked import of projects, trainers, students and
timetables; timetable editing; activity log.

**Next:** class check-in and breaches, viva marks, content review, dashboard, WhatsApp alerts.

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

## Roles

| Role | Access |
|---|---|
| Admin | Everything, including staff accounts and the activity log |
| Central team | Projects, students, timetable, trainers, imports |
| Content reviewer | Content review (not built yet) |
| Trainer | Own classes, and names and roll numbers in the batches they teach |

There are no default passwords. Admin or the central team creates a one-time login link for each person.

## Import rules

- Order: projects, trainers, students, timetable.
- A file with any error is rejected as a whole. Nothing is saved until someone confirms the preview.
- Uploading again updates matching records. It never deletes records missing from the file.
- Records match on project code + batch, trainer code, college + roll number, and batch + start time.
  So correct a roll number or move a class on its Edit page, not by importing again.

## Live server

Set these environment variables, run `migrate` and `collectstatic`, create the first admin with
`python manage.py create_admin`, and serve `config.wsgi` with gunicorn behind HTTPS.

| Variable | Example |
|---|---|
| `SECRET_KEY` | a long random value |
| `DATABASE_URL` | `postgres://user:password@host/dbname` |
| `ALLOWED_HOSTS` | `ops.example.com` |
| `CSRF_TRUSTED_ORIGINS` | `https://ops.example.com` |

The proxy must set `X-Forwarded-Proto` itself and discard any value sent by the browser.

## Tests

```bash
DEBUG=1 python manage.py test --parallel
```
