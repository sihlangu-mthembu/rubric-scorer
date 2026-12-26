"""Real-data evaluation harness for rubric-scorer on Davidson et al. (2017).

Supports strict train/build vs held-back splits and baseline speed/parity comparison.
Run:
    python scripts/real_eval.py build --dataset <path/to/davidson_2017.csv>
    python scripts/real_eval.py held  --dataset <path/to/davidson_2017.csv>
    python scripts/real_eval.py held  --dataset <path/to/davidson_2017.csv> --baseline-only
"""

import argparse
import csv
import io
import json
import os
import random
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LABELS = ["hate_speech", "offensive_language", "neither"]
SPLITS = {
    "build": (0, 500),
    "held": (12000, 12500),
}
DEFAULT_DATASET = Path(
    r"C:\Users\Sihla\.gemini\antigravity\brain\8d309a72-222b-49fd-a0fe-1629776ba5ef"
    r"\scratch\real_annotations\davidson_2017.csv"
)


def load_davidson_split(dataset_path: Path, split: str) -> list[dict]:
    start, end = SPLITS[split]
    rows = []
    with dataset_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader):
            if idx < start:
                continue
            if idx >= end:
                break
            votes = (
                ["hate_speech"] * int(row["hate_speech"])
                + ["offensive_language"] * int(row["offensive_language"])
                + ["neither"] * int(row["neither"])
            )
            rng = random.Random(20261226 + idx)
            rng.shuffle(votes)
            three = votes[:3]
            tweet = " ".join((row["tweet"] or "").split())[:300] or f"item-{idx}"
            rows.append(
                {
                    "orig_idx": idx,
                    "prompt": f"Classify tweet #{idx}",
                    "response": tweet,
                    "raters": {
                        "rater_a": three[0],
                        "rater_b": three[1],
                        "rater_c": three[2],
                    },
                }
            )
    assert len(rows) == end - start, f"Expected {end - start} rows, got {len(rows)}"
    return rows


# --- Independent reference formulas (no imports from rubric.metrics) -----------------------

def ref_cohens_kappa(a: list[str], b: list[str]) -> float:
    n = len(a)
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum((ca[c] / n) * (cb[c] / n) for c in set(a) | set(b))
    return 1.0 if pe == 1.0 else (po - pe) / (1.0 - pe)


def ref_gwet_ac1(a: list[str], b: list[str], categories: list[str]) -> float:
    n = len(a)
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    cats = sorted(set(categories) | set(a) | set(b))
    q = len(cats)
    ca, cb = Counter(a), Counter(b)
    pe = sum(((ca[c] + cb[c]) / (2 * n)) * (1 - (ca[c] + cb[c]) / (2 * n)) for c in cats) / (q - 1)
    return 1.0 if pe >= 1.0 else (po - pe) / (1.0 - pe)


def ref_fleiss_kappa(item_rows: list[list[str]]) -> float:
    m = len(item_rows[0])
    n_items = len(item_rows)
    cats = sorted({x for r in item_rows for x in r})
    p_j = {c: sum(r.count(c) for r in item_rows) / (n_items * m) for c in cats}
    p_e = sum(v * v for v in p_j.values())
    p_bar = sum((sum(r.count(c) ** 2 for c in cats) - m) / (m * (m - 1)) for r in item_rows) / n_items
    return 1.0 if p_e >= 1.0 else (p_bar - p_e) / (1.0 - p_e)


def ref_krippendorff_alpha(item_rows: list[list[str]]) -> float:
    # Build explicit nominal coincidence matrix O[c, k]
    cats = sorted({x for r in item_rows for x in r})
    o_mat = {(c, k): 0.0 for c in cats for k in cats}
    for r in item_rows:
        m_u = len(r)
        if m_u < 2:
            continue
        for i in range(m_u):
            for j in range(m_u):
                if i != j:
                    o_mat[(r[i], r[j])] += 1.0 / (m_u - 1)
    n_c = {c: sum(o_mat[(c, k)] for k in cats) for c in cats}
    total = sum(n_c.values())
    d_o = sum(o_mat[(c, k)] for c in cats for k in cats if c != k)
    d_e = sum(n_c[c] * n_c[k] for c in cats for k in cats if c != k) / (total - 1)
    return 1.0 if d_e == 0.0 else 1.0 - d_o / d_e


# --- HTTP workflow runner ------------------------------------------------------------------

def _csrf(client, path="/auth/login") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'name="csrf_token" value="([0-9a-f]+)"', html)
    assert m, f"No CSRF token found on {path}"
    return m.group(1)


def _quality_for_label(label: str, rater_idx: int) -> int:
    base = {"hate_speech": 1, "offensive_language": 2, "neither": 4}[label]
    return max(1, min(5, base + (rater_idx % 2)))


def run_http_batch_workflow(items: list[dict], baseline_only: bool = False) -> dict:
    from rubric import create_app

    with tempfile.TemporaryDirectory(prefix="rubric_eval_") as tmp:
        db_path = os.path.join(tmp, "eval.db")
        app = create_app({"TESTING": True, "DATABASE": db_path, "SECRET_KEY": "eval-secret"})
        client = app.test_client()

        def register(username: str):
            tok = _csrf(client, "/auth/register")
            r = client.post("/auth/register", data={"username": username, "password": "password123", "csrf_token": tok})
            assert r.status_code == 302

        def login(username: str):
            tok = _csrf(client, "/auth/login")
            r = client.post("/auth/login", data={"username": username, "password": "password123", "csrf_token": tok})
            assert r.status_code == 302

        def logout():
            tok = _csrf(client, "/")
            r = client.post("/auth/logout", data={"csrf_token": tok})
            assert r.status_code == 302

        # Setup accounts (not timed: scrypt password hashing is intentionally slow)
        for u in ("admin", "rater_a", "rater_b", "rater_c"):
            register(u)

        # Build CSV upload payload
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["prompt", "response"])
        for it in items:
            w.writerow([it["prompt"], it["response"]])
        csv_bytes = buf.getvalue().encode("utf-8")

        login("admin")
        tok = _csrf(client, "/batches/new")
        r_new = client.post(
            "/batches/new",
            data={
                "name": "Davidson 2017 Batch",
                "labels": ",".join(LABELS),
                "file": (io.BytesIO(csv_bytes), "davidson.csv"),
                "csrf_token": tok,
            },
            content_type="multipart/form-data",
        )
        assert r_new.status_code == 302
        logout()

        # Time the core production workload: 3 reviewers x 500 scores + results + export
        t0 = time.perf_counter()
        for rater_idx, rater in enumerate(("rater_a", "rater_b", "rater_c")):
            login(rater)
            # Fetch CSRF token once per authenticated session (matches browser session reuse)
            tok = _csrf(client, "/batches/1")
            for item_num, it in enumerate(items, start=1):
                lbl = it["raters"][rater]
                r_sc = client.post(
                    f"/batches/items/{item_num}",
                    data={
                        "label": lbl,
                        "quality": _quality_for_label(lbl, rater_idx),
                        "rationale": f"Davidson crowd annotation recorded as {lbl}.",
                        "csrf_token": tok,
                    },
                )
                assert r_sc.status_code == 302
            logout()

        login("admin")
        t_res0 = time.perf_counter()
        res_html = client.get("/batches/1/results").get_data(as_text=True)
        t_res = time.perf_counter() - t_res0

        t_exp0 = time.perf_counter()
        exp_csv = client.get("/batches/1/export.csv").get_data(as_text=True)
        t_exp = time.perf_counter() - t_exp0
        total_s = time.perf_counter() - t0

        csv_rows = list(csv.DictReader(io.StringIO(exp_csv)))
        assert len(csv_rows) == len(items) * 3

        out = {
            "items": len(items),
            "scores": len(csv_rows),
            "total_seconds": round(total_s, 4),
            "results_seconds": round(t_res, 4),
            "export_seconds": round(t_exp, 4),
            "scores_per_sec": round(len(csv_rows) / total_s, 1),
        }

        if baseline_only:
            if hasattr(app, "extensions") and "rubric_db_pool" in app.extensions:
                app.extensions["rubric_db_pool"].close_all()
            return out

        # --- M1: Security & CSV boundary checks --------------------------------------------
        from rubric.batches import _safe_cell, parse_items_csv_detailed

        owasp_payloads = [
            "=CMD|' /C calc'!A0",
            "+1+1",
            "-2+3",
            "@SUM(1+1)",
            "\t=HYPERLINK(\"http://evil\")",
            "\r+cmd",
            "\n@SUM(1,2)",
            "  =HYPERLINK(\"http://evil\")",
        ]
        m1_csv_ok = all(_safe_cell(p).startswith("'") for p in owasp_payloads)

        semi_rows, semi_skipped = parse_items_csv_detailed("prompt;response\nQ1;A1\nQ2;\nQ3;A3\n")
        m1_semi_ok = (len(semi_rows) == 2 and semi_skipped == 1)

        logout()
        pre_tok = _csrf(client, "/auth/login")
        redirect_targets = ["//evil.example.com", "/\\evil.example.com", "/ok\r\nSet-Cookie:a=1"]
        m1_redir_ok = True
        for bad in redirect_targets:
            tok = _csrf(client, "/auth/login")
            r_login = client.post(
                "/auth/login",
                query_string={"next": bad},
                data={"username": "admin", "password": "password123", "csrf_token": tok},
            )
            if r_login.headers.get("Location") != "/":
                m1_redir_ok = False
            headers_ok = (
                r_login.headers.get("X-Content-Type-Options") == "nosniff"
                and r_login.headers.get("X-Frame-Options") == "DENY"
                and r_login.headers.get("Referrer-Policy") == "same-origin"
            )
            if not headers_ok:
                m1_redir_ok = False
            logout()

        # Verify CSRF rotation on login
        pre_tok = _csrf(client, "/auth/login")
        client.post("/auth/login", data={"username": "admin", "password": "password123", "csrf_token": pre_tok})
        m1_csrf_rot_ok = client.post("/auth/logout", data={"csrf_token": pre_tok}).status_code == 400
        m1_pass = m1_csv_ok and m1_semi_ok and m1_redir_ok and m1_csrf_rot_ok

        # --- M2: Multi-reviewer agreement exactness against independent reference ----------
        rj = client.get("/batches/1/results.json").get_json()
        item_rows = [[it["raters"]["rater_a"], it["raters"]["rater_b"], it["raters"]["rater_c"]] for it in items]
        ref_alpha = ref_krippendorff_alpha(item_rows)
        ref_fk = ref_fleiss_kappa(item_rows)

        max_err = max(
            abs(rj["summary"]["krippendorff_alpha"] - ref_alpha),
            abs(rj["summary"]["fleiss_kappa"] - ref_fk),
        )
        pair_details = []
        for p in rj["pairs"]:
            r1, r2 = p["pair"].split(" vs ")
            a = [it["raters"][r1] for it in items]
            b = [it["raters"][r2] for it in items]
            rk = ref_cohens_kappa(a, b)
            rac1 = ref_gwet_ac1(a, b, LABELS)
            max_err = max(max_err, abs(p["kappa"] - rk), abs(p["gwet_ac1"] - rac1))
            ci_valid = -1.0 <= p["kappa_ci_low"] <= p["kappa"] <= p["kappa_ci_high"] <= 1.0
            assert ci_valid
            pair_details.append(
                {
                    "pair": p["pair"],
                    "agreement": round(p["agreement"], 4),
                    "kappa": round(p["kappa"], 4),
                    "kappa_ci": [round(p["kappa_ci_low"], 4), round(p["kappa_ci_high"], 4)],
                    "gwet_ac1": round(p["gwet_ac1"], 4),
                    "paradox_warning": p["paradox_warning"],
                }
            )
        m2_html_ok = "Krippendorff" in res_html and "Gwet's AC1" in res_html
        m2_pass = max_err <= 1e-12 and m2_html_ok

        # --- M3: Prioritized disagreements & end-to-end admin adjudication -----------------
        disagreements = rj["disagreements"]
        total_disagreements = len(disagreements)
        assert total_disagreements > 0
        # Check high-risk hate_speech disagreements appear before non-hate_speech ones
        saw_non_high = False
        m3_priority_ok = True
        for d in disagreements:
            has_hate = "hate_speech" in d["labels"].values()
            if has_hate and saw_non_high:
                m3_priority_ok = False
            if not has_hate:
                saw_non_high = True

        # Reviewer gets 403 on adjudicate
        top_item_id = disagreements[0]["item_id"]
        logout()
        login("rater_a")
        tok_ra = _csrf(client, "/batches/1")
        m3_reviewer_403 = (
            client.post(
                f"/batches/items/{top_item_id}/adjudicate",
                data={"final_label": "hate_speech", "csrf_token": tok_ra},
            ).status_code
            == 403
        )
        logout()

        # Admin invalid label rejected, then valid adjudication succeeds for top 5 disagreements
        login("admin")
        tok_adm = _csrf(client, "/batches/1/results")
        client.post(
            f"/batches/items/{top_item_id}/adjudicate",
            data={"final_label": "invalid_label", "csrf_token": tok_adm},
        )
        m3_invalid_rejected = len(client.get("/batches/1/results.json").get_json()["adjudicated"]) == 0

        adjudicated_ids = [d["item_id"] for d in disagreements[:5]]
        for iid in adjudicated_ids:
            # Pick majority label (or hate_speech if tied)
            d_obj = next(x for x in disagreements if x["item_id"] == iid)
            counts = Counter(d_obj["labels"].values())
            gold = counts.most_common(1)[0][0]
            r_adj = client.post(
                f"/batches/items/{iid}/adjudicate",
                data={"final_label": gold, "note": "\t=CHECK verified by admin", "csrf_token": tok_adm},
            )
            assert r_adj.status_code == 302

        rj_after = client.get("/batches/1/results.json").get_json()
        m3_queue_decremented = (
            len(rj_after["disagreements"]) == total_disagreements - len(adjudicated_ids)
            and len(rj_after["adjudicated"]) == len(adjudicated_ids)
        )
        exp_after = list(csv.DictReader(io.StringIO(client.get("/batches/1/export.csv").get_data(as_text=True))))
        adj_rows = [row for row in exp_after if int(row["item_id"]) in adjudicated_ids]
        m3_export_ok = (
            len(adj_rows) == len(adjudicated_ids) * 3
            and all(row["adjudicated_label"] in LABELS for row in adj_rows)
            and all(row["adjudication_note"].startswith("'=CHECK") for row in adj_rows)
            and all(row["adjudicated_by"] == "admin" for row in adj_rows)
        )
        m3_pass = m3_priority_ok and m3_reviewer_403 and m3_invalid_rejected and m3_queue_decremented and m3_export_ok

        out.update(
            {
                "m1_security": {
                    "pass": m1_pass,
                    "csv_owasp": m1_csv_ok,
                    "semicolon_csv": m1_semi_ok,
                    "redirect_and_headers": m1_redir_ok,
                    "csrf_rotation": m1_csrf_rot_ok,
                },
                "m2_metrics": {
                    "pass": m2_pass,
                    "max_abs_error": max_err,
                    "krippendorff_alpha": round(rj["summary"]["krippendorff_alpha"], 6),
                    "fleiss_kappa": round(rj["summary"]["fleiss_kappa"], 6),
                    "mean_gwet_ac1": round(rj["summary"]["mean_gwet_ac1"], 6),
                    "paradox_pairs": rj["summary"]["paradox_pairs"],
                    "pairs": pair_details,
                },
                "m3_adjudication": {
                    "pass": m3_pass,
                    "initial_disagreements": total_disagreements,
                    "high_priority_count": sum(1 for d in disagreements if d["priority"] == "high"),
                    "adjudicated_count": len(adjudicated_ids),
                    "remaining_disagreements": len(rj_after["disagreements"]),
                    "priority_order_ok": m3_priority_ok,
                    "reviewer_403": m3_reviewer_403,
                    "invalid_label_rejected": m3_invalid_rejected,
                    "export_neutralized_ok": m3_export_ok,
                },
            }
        )
        if hasattr(app, "extensions") and "rubric_db_pool" in app.extensions:
            app.extensions["rubric_db_pool"].close_all()
        return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("split", choices=sorted(SPLITS))
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--baseline-only", action="store_true")
    args = parser.parse_args()

    items = load_davidson_split(args.dataset, args.split)
    result = run_http_batch_workflow(items, baseline_only=args.baseline_only)
    result["split"] = args.split
    result["baseline_only"] = args.baseline_only
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
