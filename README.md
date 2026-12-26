# rubric-scorer

![tests](https://github.com/sihlangu-mthembu/rubric-scorer/actions/workflows/tests.yml/badge.svg)

A full-stack web app for **human evaluation of AI responses**. An admin uploads a batch of prompts and AI answers; reviewers log in and score each one against a rubric (label, 1–5 quality score and a written rationale); the admin sees **inter-reviewer agreement (Cohen's kappa)**, the label distribution and the disagreements that need adjudication, and exports everything to CSV.

Built with **Flask, SQLite, Jinja templates and plain CSS**; packaged with **Docker** and served by **gunicorn**.

**Live demo:** https://rubric-scorer.onrender.com (register as a reviewer and score the demo batch; the free host sleeps when idle, so the first visit takes about a minute, and data resets when it restarts).

| Scoring an item | Results |
| --- | --- |
| ![score](docs/score.png) | ![results](docs/results.png) |

## Features

- **Accounts:** registration, login and logout with hashed passwords. Locally, the first account is the admin. In deployment the admin is created at start-up from an `ADMIN_PASSWORD` secret, so nobody can claim admin by registering first; everyone who registers is a reviewer.
- **Batches:** the admin uploads a comma- or semicolon-delimited CSV (UTF-8 / Excel CSV UTF-8) with `prompt` and `response` columns and defines the rubric labels; incomplete rows are skipped and reported explicitly.
- **Scoring:** one item at a time, with validation (a label from the rubric, quality 1–5, a rationale of at least 10 characters). "Save and next" jumps to the next unscored item in O(1) for sequential review; re-scoring updates the earlier score instead of duplicating it.
- **Results & adjudication:** multi-reviewer **Krippendorff's alpha**, **Fleiss' kappa**, pairwise **Cohen's kappa with 95% CI**, **Gwet's AC1** with automatic **kappa prevalence-paradox alerts**, label distribution, a **priority-ranked disagreement queue** (safety/high-risk labels first, then multi-way splits and quality-score spread), inline **admin adjudication** (`POST /batches/items/<id>/adjudicate`), and a structured JSON endpoint (`/batches/<id>/results.json`).
- **Export:** all scores and adjudicated gold labels as CSV (OWASP formula-injection neutralised).

## Security

| Risk | Protection |
| --- | --- |
| Stolen password database | Passwords stored as salted hashes (Werkzeug), never in plain text |
| Cross-site request forgery | Per-session random token verified with `hmac.compare_digest` and rotated on login; POSTs without it are rejected |
| SQL injection | All queries use parameter placeholders |
| Cross-site scripting | Jinja escapes all user content (tested with a `<script>` payload) |
| Spreadsheet formula injection | Exported cells starting with `= + - @`, control chars (`\t`, `\r`, `\n`), or leading-space formulas are neutralised |
| Open redirect after login | `next` must be a clean relative path (`//`, `/\`, schemes, and CRLF are blocked) |
| Browser & cookie hardening | `HttpOnly` + `SameSite=Lax` cookies; `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin` |
| Session fixation | The session is cleared and recreated with a fresh CSRF token on login |
| Unauthorised access | Reviewers get 403 on admin pages (results, results JSON, adjudication, export, new batch) |

## Run it

```bash
pip install -r requirements-dev.txt
flask --app rubric seed-demo --admin admin      # creates an admin and a 12-item demo batch
flask --app rubric run                           # http://127.0.0.1:5000
pytest -q                                        # 41 tests
```

## Real-data evaluation (`real/RESULT.md`)

Evaluated end-to-end on 500 unseen real multi-annotator items (1,500 human scores across 3 reviewers) from Davidson et al. (2017) (`real/PLAN.md` -> frozen `1e37a37` -> `real/RESULT.md`): **5/5 marks passed**, exact metric agreement (`<= 2.78e-15` vs reference), automatic prevalence-paradox detection across all 3 pairs (`80.6%–85.2%` raw agreement vs `0.51–0.62` kappa vs `0.76–0.82` Gwet's AC1), 69 high-risk disagreements prioritized first with admin adjudication, and **`3.40x` faster** end-to-end HTTP batch throughput (`43.61 s -> 12.81 s`, `117.1 scores/s`) via thread-local WAL SQLite pooling and indexed queries.

With Docker:

```bash
docker build -t rubric-scorer .
docker run -p 8000:8000 -e SECRET_KEY=change-me -v rubric-data:/data rubric-scorer
```

Always set a long random `SECRET_KEY` in production.

### Deployment settings

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY` | Signs session cookies; must be long and random |
| `ADMIN_PASSWORD` | If set, creates the admin account (`ADMIN_USERNAME`, default `admin`) at start-up and stops registrations from becoming admin |
| `SEED_DEMO=1` | Loads the demo batch whenever the database is empty |
| `RUBRIC_DB` | Path of the SQLite file |

`render.yaml` deploys all of this on Render's free plan, with `SECRET_KEY` and `ADMIN_PASSWORD` generated by Render (never stored in Git).

## How it connects to my other work

The agreement maths comes from my [annotation-qa-metrics](https://github.com/sihlangu-mthembu/annotation-qa-metrics) project; this app puts it behind a working review workflow, the kind used to run AI evaluation and annotation projects.

## About

Built with AI assistance (Claude) by Sihlangu Mthembu. See `WALKTHROUGH.md` for a file-by-file explanation.
