"""Cross-method evidence. No catalogued solution is used during event selection."""

from itertools import combinations
import json
import math

import numpy as np

from .cmt import kagan

AGREEMENT = 30
CONFLICT = 35
FAMILIES = {
    "regional_cap": "cap",
    "regional_cap_joint": "cap",
    "iris_cap": "regional",
    "iris_gdms_anchored": "regional",
    "regional_phase_windows": "regional",
    "regional_multiband": "regional",
    "regional_short": "regional",
    "regional_aqua": "aqua",
    "first_motion": "polarity",
    "global": "global",
    "wphase": "global",
}


def family(key):
    return FAMILIES.get(key.split(":")[0])


def independent(a, b):
    if family(a) == family(b):
        return False
    # A joint inversion already used the observed polarities.
    return not (
        "polarity" in (family(a), family(b))
        and any(k.startswith("regional_cap_joint") for k in (a, b))
    )


def tensor(row):
    try:
        mt = np.asarray(row.get("tensor_ned_nm"), float)
        if (
            mt.shape == (3, 3)
            and np.isfinite(mt).all()
            and np.allclose(mt, mt.T, atol=0)
            and kagan(mt, mt) is not None
        ):
            return mt
    except (TypeError, ValueError, np.linalg.LinAlgError):
        pass


def assess(rows, state):
    """Require pairwise agreement, not chaining. Tied groups cannot resolve ambiguity."""
    valid = {r["id"]: r for r in rows if family(r["id"]) and not r.get("previous_location")}
    tensors = {key: tensor(row) for key, row in valid.items()}
    keys = sorted(k for k in state["candidates"] if tensors.get(k) is not None)

    def angle(a, b):
        return kagan(tensors[a], tensors[b])

    distances = {(a, b): angle(a, b) for a, b in combinations(keys, 2)}
    groups = []
    # Only one representative per family. At most five families exist.
    for size in range(len({family(k) for k in keys}), 1, -1):
        groups = [
            group
            for group in combinations(keys, size)
            if all(
                independent(a, b) and distances[a, b] is not None and distances[a, b] <= AGREEMENT
                for a, b in combinations(group, 2)
            )
        ]
        if groups:
            break
    members = set()
    if groups and len(groups[0]) * 2 > len({family(k) for k in keys}):
        union = sorted(set().union(*groups))
        if all(
            distances[a, b] is not None and distances[a, b] <= AGREEMENT
            for a, b in combinations(union, 2)
        ):
            members.update(union)
    outliers = [
        k
        for k in keys
        if members and k not in members and all(angle(k, m) > CONFLICT for m in members)
    ]
    reviews = []
    for key, row in valid.items():
        if (
            tensors[key] is None
            or key in keys
            or row.get("status") != "unconstrained"
            or not row.get("reasons")
        ):
            continue
        supports = []
        conflicts = []
        for other in keys:
            if not independent(key, other):
                continue
            deg = angle(key, other)
            if deg is None or deg > CONFLICT:
                conflicts.append(other)
            elif deg <= AGREEMENT:
                supports.append(dict(id=other, family=family(other), kagan_deg=deg))
        if supports:
            check = (row.get("first_motion_check") or {}).get("status")
            reviews.append(
                dict(
                    id=key,
                    reasons=row["reasons"],
                    support=supports,
                    conflicts=conflicts,
                    polarity=check,
                    holdout_vr_pct=row.get("holdout_vr_pct"),
                    review_only=not conflicts and check != "conflict",
                )
            )
    pick = state.get("representative")
    trial = pick
    if not pick and members and outliers and len(members) + len(outliers) == len(keys):
        trial = min(
            members,
            key=lambda k: (
                sum(angle(k, m) for m in members if independent(k, m))
                / sum(independent(k, m) for m in members),
                k,
            ),
        )
    grade = "C" if trial and trial in members else "D" if pick else "E"
    return dict(
        trial_grade=grade,
        members=sorted(members),
        families=sorted({family(k) for k in members}),
        outliers=outliers,
        trial=trial,
        review=reviews,
        holdout={k: valid[k].get("holdout_vr_pct") for k in keys},
    )


def release_eligible(row, consensus, path):
    """Fail closed unless this exact CAP variant and Green store passed blind validation."""
    from .cap import VERSION, LIMITS
    from .cmt_benchmark import qualifies

    if (
        row["id"] not in consensus["members"]
        or family(row["id"]) != "cap"
        or consensus["outliers"]
        or row.get("diagnostic_grid") is not False
        or row.get("status") != "experimental"
        or row.get("reasons")
        or consensus.get("trial") != row["id"]
        or row.get("method_version") != VERSION
        or not row.get("green_version")
        or (row.get("first_motion_check") or {}).get("status") == "conflict"
        or not (
            row.get("holdout_vr_pct") is not None and row["holdout_vr_pct"] >= LIMITS["holdout_vr"]
        )
    ):
        return False
    try:
        record = json.loads(path.read_text())[row["id"]]
        return (
            record["method"] == VERSION
            and record["green_version"] == row["green_version"]
            and record["passed"] is True
            and qualifies(record)[0]
            and record["independent_ab_events"] >= 15
            and 0 <= record["ab_median_deg"] <= 20
            and 0.75 <= record["ab_fraction_within_30"] <= 1
            and math.isfinite(record["independent_ab_events"])
        )
    except (OSError, KeyError, TypeError, ValueError):
        return False
