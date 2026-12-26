"""Inter-reviewer agreement metrics (zero-dependency stdlib implementation)."""

import math
from collections import Counter
from itertools import combinations

Z_95 = 1.959963984540054


def _validate_pair(a: list[str], b: list[str]) -> int:
    if len(a) != len(b):
        raise ValueError("Reviewer label lists must have the same length.")
    if not a:
        raise ValueError("At least one shared item is required.")
    return len(a)


def percent_agreement(a: list[str], b: list[str]) -> float:
    n = _validate_pair(a, b)
    return sum(x == y for x, y in zip(a, b, strict=True)) / n


def cohens_kappa(a: list[str], b: list[str]) -> float:
    """Agreement between two reviewers corrected for chance: (observed - expected) / (1 - expected)."""
    n = _validate_pair(a, b)
    observed = percent_agreement(a, b)
    ca, cb = Counter(a), Counter(b)
    expected = sum(ca[label] * cb[label] for label in set(a) | set(b)) / (n * n)
    if expected == 1.0:
        return 1.0
    return (observed - expected) / (1.0 - expected)


def cohens_kappa_ci(a: list[str], b: list[str], z: float = Z_95) -> tuple[float, float, float]:
    """Cohen's kappa with Fleiss-Cohen-Everitt (1969) large-sample confidence interval."""
    n = _validate_pair(a, b)
    kappa = cohens_kappa(a, b)
    categories = sorted(set(a) | set(b))
    joint = Counter(zip(a, b, strict=True))
    pa = Counter(a)
    pb = Counter(b)
    p_e = sum((pa[c] / n) * (pb[c] / n) for c in categories)
    if p_e >= 1.0:
        return (1.0, 1.0, 1.0)

    one_minus_k = 1.0 - kappa
    diag_term = 0.0
    off_term = 0.0
    for (ci, cj), count in joint.items():
        p_ij = count / n
        if ci == cj:
            diag_term += p_ij * (1.0 - ((pa[ci] + pb[ci]) / n) * one_minus_k) ** 2
        else:
            off_term += p_ij * (((pb[ci] + pa[cj]) / n) ** 2)
    off_term *= one_minus_k ** 2
    mean_term = (kappa - p_e * one_minus_k) ** 2
    var = max(0.0, (diag_term + off_term - mean_term) / (n * (1.0 - p_e) ** 2))
    half = z * math.sqrt(var)
    return (kappa, max(-1.0, kappa - half), min(1.0, kappa + half))


def gwet_ac1(a: list[str], b: list[str], categories: list[str] | None = None) -> float:
    """Gwet's AC1 (2008): chance-corrected agreement robust to the prevalence paradox."""
    n = _validate_pair(a, b)
    observed = percent_agreement(a, b)
    cats = sorted(set(categories) | set(a) | set(b)) if categories else sorted(set(a) | set(b))
    q = len(cats)
    if q < 2:
        return 1.0
    ca, cb = Counter(a), Counter(b)
    pi = [(ca[c] + cb[c]) / (2.0 * n) for c in cats]
    p_e = sum(p * (1.0 - p) for p in pi) / (q - 1)
    if p_e >= 1.0:
        return 1.0
    return (observed - p_e) / (1.0 - p_e)


def fleiss_kappa(ratings_by_item: list[list[str]]) -> float:
    """Fleiss' kappa for multiple reviewers where every item has the same number of ratings (>= 2)."""
    if not ratings_by_item:
        raise ValueError("At least one rated item is required.")
    raters_per_item = len(ratings_by_item[0])
    if raters_per_item < 2:
        raise ValueError("Fleiss' kappa requires at least 2 ratings per item.")
    if any(len(row) != raters_per_item for row in ratings_by_item):
        raise ValueError("Fleiss' kappa requires an equal number of ratings on every item.")

    n_items = len(ratings_by_item)
    totals: Counter[str] = Counter()
    p_i_sum = 0.0
    denom = raters_per_item * (raters_per_item - 1)
    for row in ratings_by_item:
        counts = Counter(row)
        totals.update(counts)
        p_i_sum += (sum(c * c for c in counts.values()) - raters_per_item) / denom

    p_bar = p_i_sum / n_items
    total_ratings = n_items * raters_per_item
    p_e = sum((c / total_ratings) ** 2 for c in totals.values())
    if p_e >= 1.0:
        return 1.0
    return (p_bar - p_e) / (1.0 - p_e)


def krippendorffs_alpha_nominal(labels_by_reviewer: dict[str, dict[int, str]]) -> float | None:
    """Krippendorff's alpha (nominal) across >= 2 reviewers with arbitrary missingness."""
    by_item: dict[int, list[str]] = {}
    for scores in labels_by_reviewer.values():
        for item_id, label in scores.items():
            by_item.setdefault(item_id, []).append(label)

    multi = [labels for labels in by_item.values() if len(labels) >= 2]
    if not multi:
        return None

    total_n = sum(len(labels) for labels in multi)
    cat_totals: Counter[str] = Counter()
    d_o_num = 0.0
    for labels in multi:
        m_i = len(labels)
        counts = Counter(labels)
        cat_totals.update(counts)
        disagree = sum(c * (m_i - c) for c in counts.values())
        d_o_num += disagree / (m_i - 1)

    d_o = d_o_num / total_n
    d_e = sum(c * (total_n - c) for c in cat_totals.values()) / (total_n * (total_n - 1))
    if d_e == 0.0:
        return 1.0
    return 1.0 - (d_o / d_e)


def interpret_kappa(kappa: float) -> str:
    """Landis & Koch (1977) bands."""
    for limit, name in [(0.0, "poor"), (0.20, "slight"), (0.40, "fair"), (0.60, "moderate"), (0.80, "substantial")]:
        if kappa <= limit:
            return name
    return "almost perfect"


def pairwise_agreement(
    labels_by_reviewer: dict[str, dict[int, str]],
    min_shared: int = 2,
    categories: list[str] | None = None,
) -> list[dict]:
    """For every pair of reviewers, compare labels on the items both scored."""
    rows = []
    for r1, r2 in combinations(sorted(labels_by_reviewer), 2):
        shared = sorted(set(labels_by_reviewer[r1]) & set(labels_by_reviewer[r2]))
        if len(shared) < min_shared:
            continue
        a = [labels_by_reviewer[r1][i] for i in shared]
        b = [labels_by_reviewer[r2][i] for i in shared]
        agreement = percent_agreement(a, b)
        k, ci_low, ci_high = cohens_kappa_ci(a, b)
        ac1 = gwet_ac1(a, b, categories=categories)
        paradox_warning = agreement >= 0.70 and (ac1 - k) >= 0.15
        rows.append(
            {
                "pair": f"{r1} vs {r2}",
                "shared": len(shared),
                "agreement": agreement,
                "kappa": k,
                "kappa_ci_low": ci_low,
                "kappa_ci_high": ci_high,
                "gwet_ac1": ac1,
                "band": interpret_kappa(k),
                "paradox_warning": paradox_warning,
            }
        )
    return rows


def batch_agreement_summary(
    labels_by_reviewer: dict[str, dict[int, str]],
    categories: list[str] | None = None,
    pairs: list[dict] | None = None,
) -> dict:
    """Batch-level agreement across all reviewers, including Krippendorff's alpha and Fleiss' kappa."""
    by_item: dict[int, list[str]] = {}
    for scores in labels_by_reviewer.values():
        for item_id, label in scores.items():
            by_item.setdefault(item_id, []).append(label)

    multi = [labels for labels in by_item.values() if len(labels) >= 2]
    alpha = krippendorffs_alpha_nominal(labels_by_reviewer)

    fk: float | None = None
    if multi:
        counts = {len(labels) for labels in multi}
        if len(counts) == 1:
            fk = fleiss_kappa(multi)

    pair_rows = pairs if pairs is not None else pairwise_agreement(labels_by_reviewer, categories=categories)
    mean_ac1 = sum(p["gwet_ac1"] for p in pair_rows) / len(pair_rows) if pair_rows else None
    paradox_pairs = [p["pair"] for p in pair_rows if p["paradox_warning"]]

    return {
        "num_reviewers": len(labels_by_reviewer),
        "multi_rated_items": len(multi),
        "krippendorff_alpha": alpha,
        "alpha_band": interpret_kappa(alpha) if alpha is not None else None,
        "fleiss_kappa": fk,
        "mean_gwet_ac1": mean_ac1,
        "paradox_pairs": paradox_pairs,
    }
