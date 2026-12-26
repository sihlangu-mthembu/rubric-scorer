"""Batches of AI responses: create, score, review agreement, adjudicate, export."""

import csv
import io

from flask import Blueprint, Response, abort, flash, g, jsonify, redirect, render_template, request, url_for

from .auth import admin_required, login_required
from .db import create_batch, get_db
from .metrics import batch_agreement_summary, pairwise_agreement

bp = Blueprint("batches", __name__, url_prefix="/batches")

MAX_ITEMS = 500
HIGH_RISK_KEYWORDS = ("unsafe", "hallucinat", "hate", "harm", "reject", "critical", "severe", "violation")
FORMULA_TRIGGERS = ("=", "+", "-", "@")
CONTROL_PREFIXES = ("\t", "\r", "\n")


@login_required
def index():
    """Dashboard: every batch with the current user's progress."""
    rows = get_db().execute(
        """
        SELECT b.id, b.name, b.created_at,
               (SELECT COUNT(*) FROM items i WHERE i.batch_id = b.id) AS total,
               (SELECT COUNT(*) FROM scores s JOIN items i ON s.item_id = i.id
                 WHERE i.batch_id = b.id AND s.user_id = ?) AS done
        FROM batches b ORDER BY b.id DESC
        """,
        (g.user["id"],),
    ).fetchall()
    return render_template("index.html", batches=rows)


def _get_batch(batch_id: int):
    batch = get_db().execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
    if batch is None:
        abort(404)
    return batch


def _detect_csv_delimiter(text: str) -> str:
    """Support comma CSV and semicolon CSV (common on South African / European Windows Excel)."""
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    for delim in (",", ";"):
        fields = {f.strip().lower() for f in next(csv.reader([first_line], delimiter=delim), [])}
        if {"prompt", "response"} <= fields:
            return delim
    return ","


def parse_items_csv_detailed(text: str) -> tuple[list[dict], int]:
    """Read a CSV with `prompt` and `response` columns; return (rows, skipped_incomplete_count)."""
    delimiter = _detect_csv_delimiter(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames or not {"prompt", "response"} <= {f.strip().lower() for f in reader.fieldnames}:
        raise ValueError("The CSV needs a header row with 'prompt' and 'response' columns.")
    rows = []
    skipped = 0
    for row in reader:
        cleaned = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        if cleaned.get("prompt") and cleaned.get("response"):
            rows.append({"prompt": cleaned["prompt"], "response": cleaned["response"]})
        elif any(cleaned.values()):
            skipped += 1
    if not rows:
        raise ValueError("No rows with both a prompt and a response were found.")
    if len(rows) > MAX_ITEMS:
        raise ValueError(f"Batches are limited to {MAX_ITEMS} items.")
    return rows, skipped


def parse_items_csv(text: str) -> list[dict]:
    """Read a CSV with `prompt` and `response` columns; raise ValueError with a clear message."""
    rows, _ = parse_items_csv_detailed(text)
    return rows


@bp.route("/new", methods=("GET", "POST"))
@admin_required
def new():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        labels = [x.strip() for x in request.form.get("labels", "").split(",") if x.strip()]
        upload = request.files.get("file")
        try:
            if not name:
                raise ValueError("Give the batch a name.")
            if len(labels) < 2 or len(set(labels)) != len(labels):
                raise ValueError("Enter at least two distinct labels, separated by commas.")
            if upload is None or not upload.filename:
                raise ValueError("Choose a CSV file to upload.")
            rows, skipped = parse_items_csv_detailed(upload.read().decode("utf-8-sig"))
        except UnicodeDecodeError:
            flash("The file must be UTF-8 text (save it as 'CSV UTF-8').")
        except ValueError as e:
            flash(str(e))
        else:
            batch_id = create_batch(name, labels, rows, g.user["id"])
            if skipped:
                flash(f"Created batch with {len(rows)} items (skipped {skipped} incomplete rows).")
            else:
                flash(f"Created batch with {len(rows)} items.")
            return redirect(url_for("batches.view", batch_id=batch_id))
    return render_template("batches/new.html")


@bp.route("/<int:batch_id>")
@login_required
def view(batch_id: int):
    batch = _get_batch(batch_id)
    items = get_db().execute(
        """SELECT i.id, i.prompt, s.label, s.quality
           FROM items i LEFT JOIN scores s ON s.item_id = i.id AND s.user_id = ?
           WHERE i.batch_id = ? ORDER BY i.id""",
        (g.user["id"], batch_id),
    ).fetchall()
    return render_template("batches/view.html", batch=batch, items=items)


def _next_unscored_item(db, batch_id: int, user_id: int, after_item_id: int):
    """Find next unscored item in O(1) for sequential scoring, wrapping around if needed."""
    nxt = db.execute(
        """SELECT i.id FROM items i
           LEFT JOIN scores s ON s.item_id = i.id AND s.user_id = ?
           WHERE i.batch_id = ? AND i.id > ? AND s.id IS NULL
           ORDER BY i.id LIMIT 1""",
        (user_id, batch_id, after_item_id),
    ).fetchone()
    if nxt:
        return nxt
    return db.execute(
        """SELECT i.id FROM items i
           LEFT JOIN scores s ON s.item_id = i.id AND s.user_id = ?
           WHERE i.batch_id = ? AND i.id < ? AND s.id IS NULL
           ORDER BY i.id LIMIT 1""",
        (user_id, batch_id, after_item_id),
    ).fetchone()


@bp.route("/items/<int:item_id>", methods=("GET", "POST"))
@login_required
def score(item_id: int):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    batch = _get_batch(item["batch_id"])
    labels = batch["labels"].split(",")

    if request.method == "POST":
        label = request.form.get("label")
        rationale = request.form.get("rationale", "").strip()
        try:
            quality = int(request.form.get("quality", ""))
        except ValueError:
            quality = 0
        if label not in labels:
            flash("Choose one of the rubric labels.")
        elif not 1 <= quality <= 5:
            flash("Quality must be between 1 and 5.")
        elif len(rationale) < 10:
            flash("Write a rationale of at least 10 characters.")
        else:
            # Insert or, if this reviewer already scored the item, update their score.
            db.execute(
                """INSERT INTO scores (item_id, user_id, label, quality, rationale) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (item_id, user_id) DO UPDATE SET
                     label = excluded.label, quality = excluded.quality,
                     rationale = excluded.rationale, created_at = CURRENT_TIMESTAMP""",
                (item_id, g.user["id"], label, quality, rationale),
            )
            db.commit()
            nxt = _next_unscored_item(db, batch["id"], g.user["id"], item_id)
            if nxt:
                return redirect(url_for("batches.score", item_id=nxt["id"]))
            flash("Batch complete. Thank you!")
            return redirect(url_for("batches.view", batch_id=batch["id"]))

    existing = db.execute("SELECT * FROM scores WHERE item_id = ? AND user_id = ?",
                          (item_id, g.user["id"])).fetchone()
    return render_template("batches/score.html", item=item, batch=batch, labels=labels, existing=existing)


def _scores(batch_id: int):
    return get_db().execute(
        """SELECT i.id AS item_id, i.prompt, i.response, u.username, s.label, s.quality, s.rationale, s.created_at,
                  a.final_label AS adjudicated_label, a.note AS adjudication_note,
                  au.username AS adjudicated_by, a.adjudicated_at
           FROM scores s
           JOIN items i ON s.item_id = i.id
           JOIN users u ON s.user_id = u.id
           LEFT JOIN adjudications a ON a.item_id = i.id
           LEFT JOIN users au ON a.adjudicated_by = au.id
           WHERE i.batch_id = ?
           ORDER BY i.id, u.username""",
        (batch_id,),
    ).fetchall()


def _is_high_risk_label(label: str) -> bool:
    low = label.lower()
    return any(kw in low for kw in HIGH_RISK_KEYWORDS)


def _disagreement_priority(item_id: int, info: dict) -> tuple[int, int, int, int, str]:
    """Rank disagreements so high-risk safety labels, multi-way splits, and wide quality gaps surface first."""
    labels_set = set(info["labels"].values())
    has_high_risk = any(_is_high_risk_label(lbl) for lbl in labels_set)
    qualities = list(info["qualities"].values())
    quality_spread = (max(qualities) - min(qualities)) if len(qualities) >= 2 else 0
    distinct_labels = len(labels_set)
    if has_high_risk:
        priority_tag = "high"
    elif distinct_labels >= 3 or quality_spread >= 2:
        priority_tag = "medium"
    else:
        priority_tag = "normal"
    return (0 if has_high_risk else 1, -distinct_labels, -quality_spread, item_id, priority_tag)


def _build_results_context(batch):
    rows = _scores(batch["id"])
    categories = batch["labels"].split(",")
    by_reviewer: dict[str, dict[int, str]] = {}
    by_item: dict[int, dict] = {}
    for r in rows:
        by_reviewer.setdefault(r["username"], {})[r["item_id"]] = r["label"]
        entry = by_item.setdefault(
            r["item_id"],
            {
                "prompt": r["prompt"],
                "labels": {},
                "qualities": {},
                "adjudicated_label": r["adjudicated_label"],
                "adjudication_note": r["adjudication_note"] or "",
                "adjudicated_by": r["adjudicated_by"],
                "adjudicated_at": r["adjudicated_at"],
            },
        )
        entry["labels"][r["username"]] = r["label"]
        entry["qualities"][r["username"]] = r["quality"]

    label_counts = {label: 0 for label in categories}
    for r in rows:
        label_counts[r["label"]] = label_counts.get(r["label"], 0) + 1

    disagreements = []
    adjudicated = []
    for iid, info in by_item.items():
        is_disagreement = len(info["labels"]) > 1 and len(set(info["labels"].values())) > 1
        if info["adjudicated_label"]:
            adjudicated.append(
                {
                    "item_id": iid,
                    "prompt": info["prompt"],
                    "labels": info["labels"],
                    "adjudicated_label": info["adjudicated_label"],
                    "adjudication_note": info["adjudication_note"],
                    "adjudicated_by": info["adjudicated_by"],
                    "adjudicated_at": info["adjudicated_at"],
                }
            )
        elif is_disagreement:
            risk_rank, neg_distinct, neg_spread, sort_id, priority_tag = _disagreement_priority(iid, info)
            disagreements.append(
                {
                    "item_id": iid,
                    "prompt": info["prompt"],
                    "labels": info["labels"],
                    "quality_spread": -neg_spread,
                    "priority": priority_tag,
                    "_sort_key": (risk_rank, neg_distinct, neg_spread, sort_id),
                }
            )

    disagreements.sort(key=lambda d: d["_sort_key"])
    for d in disagreements:
        d.pop("_sort_key", None)
    adjudicated.sort(key=lambda a: a["item_id"])

    pairs = pairwise_agreement(by_reviewer, categories=categories)
    summary = batch_agreement_summary(by_reviewer, categories=categories, pairs=pairs)
    return {
        "batch": batch,
        "categories": categories,
        "reviewers": sorted(by_reviewer),
        "pairs": pairs,
        "summary": summary,
        "label_counts": label_counts,
        "disagreements": disagreements,
        "adjudicated": adjudicated,
        "total_scores": len(rows),
    }


@bp.route("/<int:batch_id>/results")
@admin_required
def results(batch_id: int):
    batch = _get_batch(batch_id)
    ctx = _build_results_context(batch)
    return render_template("batches/results.html", **ctx)


@bp.route("/<int:batch_id>/results.json")
@admin_required
def results_json(batch_id: int):
    batch = _get_batch(batch_id)
    ctx = _build_results_context(batch)
    return jsonify(
        {
            "batch_id": batch["id"],
            "batch_name": batch["name"],
            "labels": ctx["categories"],
            "total_scores": ctx["total_scores"],
            "reviewers": ctx["reviewers"],
            "summary": ctx["summary"],
            "pairs": ctx["pairs"],
            "label_counts": ctx["label_counts"],
            "disagreements": ctx["disagreements"],
            "adjudicated": ctx["adjudicated"],
        }
    )


@bp.route("/items/<int:item_id>/adjudicate", methods=("POST",))
@admin_required
def adjudicate(item_id: int):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    batch = _get_batch(item["batch_id"])
    labels = batch["labels"].split(",")
    final_label = request.form.get("final_label", "").strip()
    note = request.form.get("note", "").strip()
    if final_label not in labels:
        flash("Choose a valid rubric label to adjudicate this item.")
        return redirect(url_for("batches.results", batch_id=batch["id"]))
    db.execute(
        """INSERT INTO adjudications (item_id, final_label, note, adjudicated_by)
           VALUES (?, ?, ?, ?)
           ON CONFLICT (item_id) DO UPDATE SET
             final_label = excluded.final_label,
             note = excluded.note,
             adjudicated_by = excluded.adjudicated_by,
             adjudicated_at = CURRENT_TIMESTAMP""",
        (item_id, final_label, note, g.user["id"]),
    )
    db.commit()
    flash(f"Adjudicated item {item_id} as '{final_label}'.")
    return redirect(url_for("batches.results", batch_id=batch["id"]))


def _safe_cell(value):
    """Stop spreadsheet formula injection (OWASP): prefix =, +, -, @, control chars, or leading-space formulas."""
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip(" \t\r\n")
    if value[0] in CONTROL_PREFIXES or value[0] in FORMULA_TRIGGERS or stripped[:1] in FORMULA_TRIGGERS:
        return "'" + value
    return value


@bp.route("/<int:batch_id>/export.csv")
@admin_required
def export(batch_id: int):
    batch = _get_batch(batch_id)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        [
            "item_id",
            "prompt",
            "response",
            "reviewer",
            "label",
            "quality",
            "rationale",
            "scored_at",
            "adjudicated_label",
            "adjudication_note",
            "adjudicated_by",
        ]
    )
    for r in _scores(batch_id):
        writer.writerow(
            [
                _safe_cell(v)
                for v in (
                    r["item_id"],
                    r["prompt"],
                    r["response"],
                    r["username"],
                    r["label"],
                    r["quality"],
                    r["rationale"],
                    r["created_at"],
                    r["adjudicated_label"] or "",
                    r["adjudication_note"] or "",
                    r["adjudicated_by"] or "",
                )
            ]
        )
    filename = f"batch-{batch['id']}-scores.csv"
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})
