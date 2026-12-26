# Real-Data Production Evaluation Result — `rubric-scorer`

- **Pre-registered plan commit:** `4d9b107` (`real/PLAN.md`)
- **Baseline commit:** `248e643`
- **Frozen upgraded commit evaluated:** `1e37a37` (no changes to `rubric/` after opening the held-back split)
- **Dataset:** Davidson et al. (2017) *Automated Hate Speech Detection and the Problem of Offensive Language* (`labeled_data.csv`), held-back split `rows[12000:12500]` (500 unseen real items × 3 human reviewers = 1,500 HTTP score submissions).
- **Overall score:** **5 / 5 pre-registered marks passed**

## Scorecard (Held-Back Split `12000:12500`)

| Mark | Criterion | Measured Result | Status |
|---|---|---|---|
| **M1** | Security & CSV boundary hardening (OWASP formula bypasses, open-redirect `/\` + CRLF, CSRF rotation on login, security headers, semicolon CSV + skipped rows) | All checks passed (`csv_owasp=true`, `semicolon_csv=true`, `redirect_and_headers=true`, `csrf_rotation=true`) | **PASS** |
| **M2** | Multi-reviewer agreement exactness (`<= 1e-12` vs independent reference) + HTML/JSON surfacing | Max abs error **`2.78e-15`** across Krippendorff's alpha, Fleiss' kappa, Cohen's kappa (+ 95% CI), and Gwet's AC1; rendered in `/results` and `/results.json` | **PASS** |
| **M3** | Prioritized disagreement queue & end-to-end admin adjudication + neutralized CSV export | 132 disagreements found; **69 high-priority `hate_speech` items** ranked strictly first; reviewer got `403`; invalid label rejected; resolving top 5 reduced open queue `132 -> 127`; neutralized gold labels exported in `/export.csv` | **PASS** |
| **M4** | End-to-end HTTP throughput speedup (`>= 2.0x` vs baseline `248e643` on held-back 500-item / 1,500-score batch) | Baseline `248e643`: **43.6061 s** (`34.4 scores/s`) → Frozen `1e37a37`: **12.8106 s** (`117.1 scores/s`) = **`3.40x` faster** (on `build` split: `40.0646 s -> 6.0331 s` = `6.64x` faster) | **PASS** |
| **M5** | Zero regressions on all 17 original tests + new tests + `ruff check .` = 0 | **41 / 41** `pytest` tests passed (all 17 in `tests/test_app.py` unmodified), `ruff check .` = 0 errors | **PASS** |

## Agreement Findings on the 500 Unseen Real Items

Even though the three human reviewers agreed on **80.6%–85.2%** of items, skewed class prevalence caused Cohen's kappa (`0.51–0.62`) to understate agreement by **0.20–0.25 points** compared to Gwet's AC1 (`0.76–0.82`). The new prevalence-paradox detector flagged **all three reviewer pairs** automatically so an admin is not misled by a "moderate" kappa label.

- **Krippendorff's alpha (nominal, 3 reviewers, 500 items):** `0.551158`
- **Fleiss' kappa (fixed 3 reviewers, 500 items):** `0.550859`
- **Mean Gwet's AC1:** `0.780044`

| Pair | Shared | Raw Agreement | Cohen's kappa (95% CI) | Gwet's AC1 | Paradox Flag |
|---|---:|---:|---:|---:|:---:|
| `rater_a vs rater_b` | 500 | 85.2% | `0.6207` (`[0.5444, 0.6970]`) | `0.8161` | Yes |
| `rater_a vs rater_c` | 500 | 81.2% | `0.5216` (`[0.4417, 0.6014]`) | `0.7660` | Yes |
| `rater_b vs rater_c` | 500 | 80.6% | `0.5114` (`[0.4305, 0.5922]`) | `0.7580` | Yes |

## Honest Notes & Limits

- `/results` rendering time on `held` increased slightly from `0.0890 s` (baseline) to `0.1192 s` (`+30 ms`) because it now computes Krippendorff's alpha, Fleiss' kappa, Gwet's AC1, Fleiss-Cohen-Everitt 95% CIs, joins `adjudications`, and priority-sorts all 132 disagreements with inline adjudication forms.
- Total wall time (`12.81 s`) still includes 4 intentional Werkzeug `scrypt` password checks during reviewer/admin logins; password hashing strength was intentionally kept unchanged.
- Held-back run command: `python scripts/real_eval.py held` (verified against `248e643` via `git worktree` using `--baseline-only`).
