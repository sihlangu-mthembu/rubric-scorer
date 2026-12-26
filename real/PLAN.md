# Real-Data Production Evaluation Plan — `rubric-scorer`

**Pre-registered before code changes on commit `248e643` (2026-12-26).**

## 1. Objective & Real Dataset

Test `rubric-scorer` end-to-end on real multi-annotator human evaluation data at the application's full batch capacity (`MAX_ITEMS = 500` items per batch, 3 independent human reviewers = 1,500 HTTP score submissions per batch), rather than synthetic 4-row fixtures.

- **Dataset:** Davidson et al. (2017) *Automated Hate Speech Detection and the Problem of Offensive Language* (ICWSM 2017), `labeled_data.csv` (24,783 real tweets each independently labeled by 3–9 CrowdFlower human annotators across `hate_speech`, `offensive_language`, `neither`).
- **Deterministic reviewer reconstruction:** Each real item carries exact human vote counts `(hate_speech, offensive_language, neither)` summing to `count >= 3`. For each item, we deterministically expand the first 3 real human votes into 3 reviewer streams (`rater_a`, `rater_b`, `rater_c`) using a fixed-seed shuffle per item ID so marginal class proportions and item-level human disagreements are preserved exactly without leaking across splits.
- **Strict split:**
  - **Building split:** rows `0:500` (500 real items, 1,500 human scores) — used during development and sanity checking.
  - **Held-back split:** rows `12000:12500` (500 unseen real items, 1,500 human scores) — **never opened until the upgraded code is frozen and committed**.
- **Rule:** After running the held-back evaluation once on the frozen commit, no application code in `rubric/` may be retuned to chase any metric. All passes and misses are reported verbatim in `real/RESULT.md`.

## 2. Production Failure Modes Targeted (Identified at `248e643`)

1. **Security & boundary gaps:**
   - `_safe_cell()` in `rubric/batches.py` only checks `value[:1] in ("=", "+", "-", "@")`, missing OWASP CSV formula injection bypasses via leading control characters (`\t`, `\r`, `\n`) or leading spaces before `=+-@` (e.g. `"\t=CMD|..."`, `" =HYPERLINK(...)"`).
   - Open-redirect check in `rubric/auth.py` allows backslash bypasses (`/\evil.example.com`) and control characters.
   - Login reuses the pre-authentication CSRF token instead of rotating it, CSRF check uses `!=` instead of constant-time comparison, and responses omit standard hardening headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`) and cookie attributes (`HttpOnly`, `SameSite=Lax`).
   - `parse_items_csv()` rejects semicolon-delimited CSVs (common on South African Windows Excel) and silently drops rows with blank prompt/response without reporting skipped counts.
2. **Database lock contention & per-request DDL overhead:**
   - `get_db()` executes `g.db.executescript(SCHEMA)` (4 `CREATE TABLE IF NOT EXISTS` statements + implicit write transaction) on **every single HTTP request**, has no `busy_timeout`, and lacks indexes on `items(batch_id)` and `scores(item_id)` / `scores(user_id)`.
3. **Agreement blindness on imbalanced real batches:**
   - `rubric/metrics.py` computes only pairwise Cohen's kappa and raw agreement — no Gwet's AC1 (needed to detect the kappa prevalence paradox on imbalanced real human-eval batches like Davidson 2017), no 95% confidence interval, no multi-reviewer Krippendorff's alpha (nominal) or Fleiss' kappa, and empty inputs raise `ZeroDivisionError`.
4. **Incomplete human-in-the-loop adjudication workflow:**
   - `/batches/<id>/results` lists disagreements in arbitrary item-ID order with no priority ranking (safety/high-risk labels, multi-way splits, quality-score spread) and no endpoint to record an admin's adjudicated gold label or export it cleanly.

## 3. Pre-Registered Marks (Evaluated on Held-Back Split `12000:12500`)

| # | Mark | Pass Criterion |
|---|---|---|
| M1 | **Security & CSV boundary hardening** | 100% pass across OWASP CSV formula payloads (`\t=`, `\r+`, `" =CMD"`, `\n@`), open-redirect bypasses (`/\evil.example.com`, `//evil.example.com`, `/ok\r\nSet-Cookie:x=1`), CSRF rotation on login, security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy`), and semicolon CSV upload with skipped-row reporting. |
| M2 | **Multi-reviewer agreement exactness on 500 real held-back items (1,500 scores)** | `cohens_kappa` (+ 95% CI), `gwet_ac1`, `fleiss_kappa`, and `krippendorffs_alpha_nominal` all match independent reference calculations within `<= 1e-12`, and `/batches/<id>/results` + `/results.json` report Krippendorff's alpha, Gwet's AC1, and prioritized disagreements. |
| M3 | **End-to-end admin adjudication & gold-label export** | On the held-back batch, disagreements are ranked with `hate_speech` / widest-spread items first; reviewers receive `403` on `POST /batches/items/<id>/adjudicate`; invalid labels are rejected; admin adjudication resolves disagreements, decrements the unresolved queue count on `/results`, and exports neutralized gold labels in `/export.csv`. |
| M4 | **Full-batch HTTP throughput speedup** | End-to-end wall time on the held-back 500-item / 3-reviewer (1,500 score POSTs + `/results` + `/export.csv`) workflow is `>= 2.0x` faster than baseline commit `248e643` measured on the same machine, with exact score parity. |
| M5 | **Zero regressions & clean static checks** | All 17 original tests in `tests/test_app.py` pass unmodified, all new production/adversarial tests pass, and `ruff check .` reports 0 errors. |
