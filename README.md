# dail-scrub-back

Django REST API for Dail Scrubber. PostgreSQL is required (the scrub and BLA apps use
partitioned tables and `COPY`).

## Run (development, Windows)

```
venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env                 (fill in DJANGO_SECRET_KEY, DB_*, BLA_API_KEY)
python manage.py migrate
python manage.py runserver localhost:8001
```

Background jobs need **Redis** and **Celery** (3 extra terminals):

```
wsl -d Ubuntu-26.04 -- redis-server                                         (Redis, if not running)
celery -A core worker -Q scrub,maintenance -P threads -c 2 -n scrub@%h -l info
celery -A core worker -Q bla_api -P threads -c 4 -n bla@%h -l info          (-c = max parallel BLA calls)
celery -A core beat -l info                                                 (daily cleanup, partitions)
```

`-P threads` is for Windows. On Linux (production) use the default pool.

Tests: `python manage.py test apps` (the BLA API is always faked; no paid calls).

## Apps

| App | What |
|---|---|
| `accounts`, `branches`, `rbac`, `audit` | Users, branches, roles / permissions, audit log (plan 01) |
| `scrub` | Common scrub engine: upload, cleaning, jobs, progress, cancel, downloads (plan 03) |
| `bla` | Blacklist Alliance: API client, good/bad rule, saved answers, Data Bank (plan 03) |

## Scrub / BLA in short

- Upload CSV / .xlsx (max 100 MB) -> pick column + checks -> job runs in the background.
- Cleaning: empty rows skipped, numbers cleaned to 10 digits, invalid set aside, duplicates removed.
- Database first: bad numbers are kept forever, good numbers 7 days. Only unknown numbers go to the paid API.
- Data Bank: one combined table, each branch sees only its own numbers with the latest status.
- Downloads: one-time links (60 s), streamed CSV.
- Big tables are partitioned; old data is removed by dropping partitions (instant).

Plans: `../Md files/03-bla-app-plan.md`.
