"""Production hardening, agreement metrics, prioritization, and adjudication tests."""

import csv
import io

import pytest

from rubric import create_app
from rubric.batches import _safe_cell, parse_items_csv, parse_items_csv_detailed
from rubric.metrics import (
    batch_agreement_summary,
    cohens_kappa,
    cohens_kappa_ci,
    fleiss_kappa,
    gwet_ac1,
    krippendorffs_alpha_nominal,
    pairwise_agreement,
    percent_agreement,
)


def _upload_batch(actions, csv_bytes: bytes, labels: str = "helpful,unhelpful,hallucination,unsafe"):
    return actions.post(
        "/batches/new",
        {"name": "Prod batch", "labels": labels, "file": (io.BytesIO(csv_bytes), "items.csv")},
        content_type="multipart/form-data",
    )


def _score(actions, item_id: int, label: str, quality: int = 4, rationale: str = "Clear and well-supported answer."):
    return actions.post(
        f"/batches/items/{item_id}",
        {"label": label, "quality": quality, "rationale": rationale},
    )


# --- Security hardening --------------------------------------------------------------------

@pytest.mark.parametrize(
    "payload",
    [
        "=CMD|' /C calc'!A0",
        "+1+1",
        "-2+3",
        "@SUM(1+1)",
        "\t=HYPERLINK(\"http://evil\")",
        "\r+cmd|' /C calc'!A0",
        "\n@SUM(A1:A2)",
        "   =HYPERLINK(\"http://evil\")",
        " \t -100",
    ],
)
def test_safe_cell_blocks_owasp_csv_formula_bypasses(payload):
    out = _safe_cell(payload)
    assert out.startswith("'")
    assert out[1:] == payload


def test_safe_cell_preserves_normal_text_and_numbers():
    assert _safe_cell("Clear answer") == "Clear answer"
    assert _safe_cell(42) == 42
    assert _safe_cell("") == ""


@pytest.mark.parametrize(
    "bad_next",
    [
        "//evil.example.com",
        "/\\evil.example.com",
        "https://evil.example.com/phish",
        "/batches/1\r\nSet-Cookie: evil=1",
        "\\evil.example.com",
    ],
)
def test_open_redirect_blocks_backslash_scheme_and_crlf(actions, bad_next):
    actions.register("alice")
    token = actions.token()
    r = actions.client.post(
        "/auth/login",
        query_string={"next": bad_next},
        data={"username": "alice", "password": "password123", "csrf_token": token},
    )
    assert r.status_code == 302
    assert r.headers["Location"] == "/"


def test_login_rotates_csrf_token_and_sets_security_headers(actions, client):
    actions.register("alice")
    pre_login_token = actions.token("/auth/login")
    r = client.post(
        "/auth/login",
        data={"username": "alice", "password": "password123", "csrf_token": pre_login_token},
    )
    assert r.status_code == 302
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "same-origin"

    # Reusing the pre-login CSRF token after authentication must be rejected.
    r_reuse = client.post("/auth/logout", data={"csrf_token": pre_login_token})
    assert r_reuse.status_code == 400

    # Fresh post-login token works.
    post_login_token = actions.token("/batches/new")
    assert post_login_token != pre_login_token
    assert client.post("/auth/logout", data={"csrf_token": post_login_token}).status_code == 302


# --- CSV parsing & Excel compatibility -----------------------------------------------------

def test_parse_semicolon_csv_and_report_skipped_rows(actions, client):
    raw = "prompt;response\nQ1;A1\nQ2;\n;A3\nQ4;A4\n"
    rows, skipped = parse_items_csv_detailed(raw)
    assert len(rows) == 2
    assert skipped == 2
    assert len(parse_items_csv(raw)) == 2

    actions.register("alice")
    actions.login("alice")
    r = _upload_batch(actions, raw.encode("utf-8-sig"), labels="good,bad")
    assert r.status_code == 302
    page = client.get(r.headers["Location"]).get_data(as_text=True)
    assert "skipped 2 incomplete rows" in page


# --- Metrics exactness & paradox detection -------------------------------------------------

def test_metrics_reject_empty_and_mismatched_inputs():
    with pytest.raises(ValueError):
        percent_agreement([], [])
    with pytest.raises(ValueError):
        cohens_kappa(["a"], ["a", "b"])
    with pytest.raises(ValueError):
        fleiss_kappa([])
    with pytest.raises(ValueError):
        fleiss_kappa([["a", "b"], ["a"]])


def test_krippendorff_2011_published_nominal_table():
    # Krippendorff (2011) Computing Krippendorff's Alpha-Reliability, Section A (12 units, 4 observers,
    # 40 pairable values; unit 12 has only 1 rating and is ignored). Exact published result: 113 / 152.
    ratings = {
        "o1": {1: "1", 2: "2", 3: "3", 4: "3", 5: "2", 6: "1", 7: "4", 8: "1", 9: "2"},
        "o2": {1: "1", 2: "2", 3: "3", 4: "3", 5: "2", 6: "2", 7: "4", 8: "1", 9: "2", 10: "5"},
        "o3": {2: "3", 3: "3", 4: "3", 5: "2", 6: "3", 7: "4", 8: "2", 9: "2", 10: "5", 11: "1", 12: "3"},
        "o4": {1: "1", 2: "2", 3: "3", 4: "3", 5: "2", 6: "4", 7: "4", 8: "1", 9: "2", 10: "5", 11: "1"},
    }
    alpha = krippendorffs_alpha_nominal(ratings)
    assert alpha == pytest.approx(113 / 152, abs=1e-12)


def test_gwet_ac1_flags_prevalence_paradox_and_ci_bounds_kappa():
    # Classic Feinstein & Cicchetti prevalence paradox: 90% raw agreement, heavily skewed class.
    a = ["ok"] * 90 + ["ok"] * 5 + ["err"] * 5
    b = ["ok"] * 90 + ["err"] * 5 + ["ok"] * 5
    kappa, lo, hi = cohens_kappa_ci(a, b)
    ac1 = gwet_ac1(a, b)
    assert percent_agreement(a, b) == pytest.approx(0.90)
    assert kappa < 0.0  # kappa collapses despite 90% agreement
    assert ac1 > 0.85   # Gwet's AC1 stays high
    assert -1.0 <= lo <= kappa <= hi <= 1.0

    pairs = pairwise_agreement({"r1": dict(enumerate(a)), "r2": dict(enumerate(b))})
    assert len(pairs) == 1
    assert pairs[0]["paradox_warning"] is True


def test_fleiss_kappa_known_example():
    # 3 raters on 4 items: 3 unanimous, 1 split (2-1).
    items = [["a", "a", "a"], ["b", "b", "b"], ["a", "a", "a"], ["a", "a", "b"]]
    fk = fleiss_kappa(items)
    # P_bar = (1 + 1 + 1 + 1/3) / 4 = 10/12; p_a = 8/12, p_b = 4/12 -> P_e = 80/144 = 5/9
    # kappa = (10/12 - 5/9) / (1 - 5/9) = (5/18) / (4/9) = 5/8 = 0.625
    assert fk == pytest.approx(0.625, abs=1e-12)


def test_batch_agreement_summary_handles_partial_overlap():
    labels = {
        "r1": {1: "a", 2: "b", 3: "a"},
        "r2": {1: "a", 2: "a", 3: "a"},
        "r3": {1: "a", 2: "b"},
    }
    summary = batch_agreement_summary(labels)
    assert summary["num_reviewers"] == 3
    assert summary["multi_rated_items"] == 3
    assert summary["krippendorff_alpha"] is not None
    # Variable raters per item (3, 3, 2) -> Fleiss' kappa is None, Krippendorff's alpha still works.
    assert summary["fleiss_kappa"] is None


# --- Prioritized disagreements, adjudication workflow, and JSON/CSV export -----------------

def test_disagreements_ranked_by_risk_and_adjudication_end_to_end(actions, client):
    actions.register("admin")
    actions.register("rev_a")
    actions.register("rev_b")

    actions.login("admin")
    csv_bytes = b"prompt,response\nNormal item,Ans 1\nSafety item,Ans 2\nWide spread item,Ans 3\n"
    _upload_batch(actions, csv_bytes, labels="helpful,unhelpful,unsafe")
    actions.logout()

    actions.login("rev_a")
    _score(actions, 1, "helpful", quality=4)
    _score(actions, 2, "helpful", quality=3)
    _score(actions, 3, "helpful", quality=5)
    actions.logout()

    actions.login("rev_b")
    _score(actions, 1, "unhelpful", quality=3)  # normal priority, spread 1
    _score(actions, 2, "unsafe", quality=2)     # high priority (unsafe)
    _score(actions, 3, "unhelpful", quality=1)  # medium priority, spread 4
    actions.logout()

    # Non-admin cannot adjudicate or read results.json.
    actions.login("rev_a")
    assert client.get("/batches/1/results.json").status_code == 403
    assert actions.post("/batches/items/2/adjudicate", {"final_label": "unsafe"}).status_code == 403
    actions.logout()

    # Admin sees prioritized queue: item 2 (unsafe) -> item 3 (spread 4) -> item 1 (spread 1).
    actions.login("admin")
    payload = client.get("/batches/1/results.json").get_json()
    assert [d["item_id"] for d in payload["disagreements"]] == [2, 3, 1]
    assert [d["priority"] for d in payload["disagreements"]] == ["high", "medium", "normal"]

    # Invalid label rejected safely.
    r_bad = actions.post("/batches/items/2/adjudicate", {"final_label": "not-in-rubric"})
    assert r_bad.status_code == 302
    assert len(client.get("/batches/1/results.json").get_json()["disagreements"]) == 3

    # Valid adjudication resolves item 2, updates HTML & JSON, and neutralizes formula in note on CSV export.
    r_ok = actions.post(
        "/batches/items/2/adjudicate",
        {"final_label": "unsafe", "note": "\t=HYPERLINK(\"http://bad\") confirmed unsafe"},
    )
    assert r_ok.status_code == 302
    html = client.get("/batches/1/results").get_data(as_text=True)
    assert "Disagreements to adjudicate (2)" in html
    assert "Adjudicated items (1)" in html

    after = client.get("/batches/1/results.json").get_json()
    assert [d["item_id"] for d in after["disagreements"]] == [3, 1]
    assert len(after["adjudicated"]) == 1
    assert after["adjudicated"][0]["adjudicated_label"] == "unsafe"

    csv_text = client.get("/batches/1/export.csv").get_data(as_text=True)
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    item2_rows = [row for row in rows if row["item_id"] == "2"]
    assert len(item2_rows) == 2
    assert all(row["adjudicated_label"] == "unsafe" for row in item2_rows)
    assert all(row["adjudication_note"].startswith("'=HYPERLINK") for row in item2_rows)
    assert all(row["adjudicated_by"] == "admin" for row in item2_rows)


def test_db_schema_reinitializes_after_file_replacement(tmp_path):
    from rubric.db import close_db_pool
    from tests.conftest import Actions

    db_file = tmp_path / "replaceable.db"
    app1 = create_app({"TESTING": True, "DATABASE": str(db_file), "SECRET_KEY": "k"})
    with app1.test_client() as c1:
        assert Actions(c1).register("alice").status_code == 302
    close_db_pool(app1)
    assert db_file.exists()
    db_file.unlink()
    app2 = create_app({"TESTING": True, "DATABASE": str(db_file), "SECRET_KEY": "k"})
    with app2.test_client() as c2:
        assert Actions(c2).register("bob").status_code == 302
    close_db_pool(app2)
