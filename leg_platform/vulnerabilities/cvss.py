"""CVSS base scores from the vector of an advisory (D-145). Standard library only: the root tools import this module.

* v3.0 and v3.1: the equations of the FIRST specification, section 7.1, weights of section 7.4, ``Roundup`` of
  appendix A (v3.1) and of the v3.0 specification (ceiling to one decimal). Sources:
  https://www.first.org/cvss/v3.1/specification-document, https://www.first.org/cvss/v3.0/specification-document.
* v4.0: the MacroVector method of the specification, section 8 (https://www.first.org/cvss/v4.0/specification-document),
  ported from the reference calculator of FIRST (``cvss_score.js``; Copyright (c) 2023 FIRST.ORG, Inc., Red Hat, and
  contributors; BSD-2-Clause, licence text in ``cvss4_tables``). Only the
  base metrics count: threat and environmental metrics are read as "not defined" (CVSS-B).
* v2 and other types are not read: such an advisory has no score here ("not severe until it has one", owner decision).

A vector that does not parse gives ``None`` (no score), never an exception.
"""

import math
from dataclasses import dataclass

from leg_platform.vulnerabilities import cvss4_tables

V3_WEIGHTS = {
    "AV": {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2},
    "AC": {"L": 0.77, "H": 0.44},
    "UI": {"N": 0.85, "R": 0.62},
    "C": {"H": 0.56, "L": 0.22, "N": 0.0},
    "I": {"H": 0.56, "L": 0.22, "N": 0.0},
    "A": {"H": 0.56, "L": 0.22, "N": 0.0},
}
V3_PRIVILEGES = {"U": {"N": 0.85, "L": 0.62, "H": 0.27}, "C": {"N": 0.85, "L": 0.68, "H": 0.5}}
V3_BASE = ("AV", "AC", "PR", "UI", "S", "C", "I", "A")
V4_BASE_VALUES = {
    "AV": "NALP", "AC": "LH", "AT": "NP", "PR": "NLH", "UI": "NPA",
    "VC": "HLN", "VI": "HLN", "VA": "HLN", "SC": "HLN", "SI": "HLN", "SA": "HLN",
}


@dataclass(frozen=True)
class Score:
    """The base score of one vector and whether its confidentiality impact is High (v3 ``C:H``, v4 ``VC:H``)."""

    version: str
    vector: str
    base: float
    confidentiality_high: bool


def _metrics(parts):
    values = {}
    for part in parts:
        key, separator, value = part.partition(":")
        if not separator or not key or not value or key in values:
            return None
        values[key] = value
    return values


def score(vector):
    """The ``Score`` of a CVSS v3.0, v3.1 or v4.0 vector string, or None."""
    if not isinstance(vector, str) or len(vector) > 300:
        return None
    parts = vector.strip().split("/")
    prefix = parts[0]
    metrics = _metrics(parts[1:])
    if metrics is None:
        return None
    if prefix in ("CVSS:3.0", "CVSS:3.1"):
        base = _v3(metrics, prefix == "CVSS:3.1")
        if base is None:
            return None
        return Score(prefix[5:], vector.strip(), base, metrics["C"] == "H")
    if prefix == "CVSS:4.0":
        base = _v4(metrics)
        if base is None:
            return None
        return Score("4.0", vector.strip(), base, metrics["VC"] == "H")
    return None


def _roundup_31(value):
    """Appendix A of CVSS v3.1: integer arithmetic against floating point errors."""
    whole = round(value * 100000)
    if whole % 10000 == 0:
        return whole / 100000.0
    return (math.floor(whole / 10000) + 1) / 10.0


def _roundup_30(value):
    return math.ceil(value * 10) / 10


def _v3(metrics, is_31):
    try:
        scope = metrics["S"]
        if scope not in V3_PRIVILEGES:
            return None
        weights = {key: V3_WEIGHTS[key][metrics[key]] for key in V3_WEIGHTS}
        privileges = V3_PRIVILEGES[scope][metrics["PR"]]
    except KeyError:
        return None
    iss = 1 - (1 - weights["C"]) * (1 - weights["I"]) * (1 - weights["A"])
    if scope == "U":
        impact = 6.42 * iss
    else:
        impact = 7.52 * (iss - 0.029) - 3.25 * (iss - 0.02) ** 15
    exploitability = 8.22 * weights["AV"] * weights["AC"] * privileges * weights["UI"]
    if impact <= 0:
        return 0.0
    roundup = _roundup_31 if is_31 else _roundup_30
    if scope == "U":
        return roundup(min(impact + exploitability, 10))
    return roundup(min(1.08 * (impact + exploitability), 10))


# --- CVSS v4.0 (port of cvss_score.js of the FIRST reference calculator) ------------------------------------------

V4_EPSILON = 10**-5
AV_LEVELS = {"N": 0.0, "A": 0.1, "L": 0.2, "P": 0.3}
PR_LEVELS = {"N": 0.0, "L": 0.1, "H": 0.2}
UI_LEVELS = {"N": 0.0, "P": 0.1, "A": 0.2}
AC_LEVELS = {"L": 0.0, "H": 0.1}
AT_LEVELS = {"N": 0.0, "P": 0.1}
VC_LEVELS = {"H": 0.0, "L": 0.1, "N": 0.2}
VI_LEVELS = VC_LEVELS
VA_LEVELS = VC_LEVELS
SC_LEVELS = {"H": 0.1, "L": 0.2, "N": 0.3}
SI_LEVELS = {"S": 0.0, "H": 0.1, "L": 0.2, "N": 0.3}
SA_LEVELS = SI_LEVELS
CR_LEVELS = {"H": 0.0, "M": 0.1, "L": 0.2}
IR_LEVELS = CR_LEVELS
AR_LEVELS = CR_LEVELS
LEVELS = {
    "AV": AV_LEVELS, "PR": PR_LEVELS, "UI": UI_LEVELS, "AC": AC_LEVELS, "AT": AT_LEVELS,
    "VC": VC_LEVELS, "VI": VI_LEVELS, "VA": VA_LEVELS, "SC": SC_LEVELS, "SI": SI_LEVELS, "SA": SA_LEVELS,
    "CR": CR_LEVELS, "IR": IR_LEVELS, "AR": AR_LEVELS,
}


def _effective(base):
    """The value of a metric for the base score: threat and environmental metrics not defined (``m()`` of the
    reference: E:X is E:A, CR/IR/AR:X are H, no modified metric)."""
    values = dict(base)
    values.update({"E": "A", "CR": "H", "IR": "H", "AR": "H", "MSI": "X", "MSA": "X"})
    return values


def _macro_vector(m):
    if m["AV"] == "N" and m["PR"] == "N" and m["UI"] == "N":
        eq1 = 0
    elif (m["AV"] == "N" or m["PR"] == "N" or m["UI"] == "N") and m["AV"] != "P":
        eq1 = 1
    else:
        eq1 = 2
    eq2 = 0 if (m["AC"] == "L" and m["AT"] == "N") else 1
    if m["VC"] == "H" and m["VI"] == "H":
        eq3 = 0
    elif m["VC"] == "H" or m["VI"] == "H" or m["VA"] == "H":
        eq3 = 1
    else:
        eq3 = 2
    if m["MSI"] == "S" or m["MSA"] == "S":
        eq4 = 0
    elif m["SC"] == "H" or m["SI"] == "H" or m["SA"] == "H":
        eq4 = 1
    else:
        eq4 = 2
    eq5 = {"A": 0, "P": 1, "U": 2}[m["E"]]
    if (m["CR"] == "H" and m["VC"] == "H") or (m["IR"] == "H" and m["VI"] == "H") or (
        m["AR"] == "H" and m["VA"] == "H"
    ):
        eq6 = 0
    else:
        eq6 = 1
    return (eq1, eq2, eq3, eq4, eq5, eq6)


def _key(levels):
    return "".join(str(level) for level in levels)


def _lookup(levels):
    return cvss4_tables.LOOKUP.get(_key(levels))


def _value_of(metric, vector):
    """``extractValueMetric`` of the reference: the value of ``metric`` in a composed max vector."""
    for part in vector.split("/"):
        key, _separator, value = part.partition(":")
        if key == metric:
            return value
    return None


def _v4(metrics):
    base = {}
    for key, allowed in V4_BASE_VALUES.items():
        value = metrics.get(key)
        if value is None or len(value) != 1 or value not in allowed:
            return None
        base[key] = value
    m = _effective(base)
    if all(m[key] == "N" for key in ("VC", "VI", "VA", "SC", "SI", "SA")):
        return 0.0
    macro = _macro_vector(m)
    eq1, eq2, eq3, eq4, eq5, eq6 = macro
    value = _lookup(macro)

    lower_eq1 = _lookup((eq1 + 1, eq2, eq3, eq4, eq5, eq6))
    lower_eq2 = _lookup((eq1, eq2 + 1, eq3, eq4, eq5, eq6))
    if eq3 == 1 and eq6 == 1:
        lower_eq3eq6 = _lookup((eq1, eq2, eq3 + 1, eq4, eq5, eq6))
    elif eq3 == 0 and eq6 == 1:
        lower_eq3eq6 = _lookup((eq1, eq2, eq3 + 1, eq4, eq5, eq6))
    elif eq3 == 1 and eq6 == 0:
        lower_eq3eq6 = _lookup((eq1, eq2, eq3, eq4, eq5, eq6 + 1))
    elif eq3 == 0 and eq6 == 0:
        left = _lookup((eq1, eq2, eq3, eq4, eq5, eq6 + 1))
        right = _lookup((eq1, eq2, eq3 + 1, eq4, eq5, eq6))
        # JavaScript: a comparison with undefined is false, so the right one is taken then.
        lower_eq3eq6 = left if (left is not None and right is not None and left > right) else right
    else:
        lower_eq3eq6 = _lookup((eq1, eq2, eq3 + 1, eq4, eq5, eq6 + 1))
    lower_eq4 = _lookup((eq1, eq2, eq3, eq4 + 1, eq5, eq6))
    lower_eq5 = _lookup((eq1, eq2, eq3, eq4, eq5 + 1, eq6))

    composed = cvss4_tables.MAX_COMPOSED
    max_vectors = [
        a + b + c + d + e
        for a in composed[1][eq1]
        for b in composed[2][eq2]
        for c in composed[3][eq3][eq6]
        for d in composed[4][eq4]
        for e in composed[5][eq5]
    ]
    distances = {}
    for max_vector in max_vectors:
        distances = {
            key: LEVELS[key][m[key]] - LEVELS[key][_value_of(key, max_vector)]
            for key in ("AV", "PR", "UI", "AC", "AT", "VC", "VI", "VA", "SC", "SI", "SA", "CR", "IR", "AR")
        }
        if any(distance < 0 for distance in distances.values()):
            continue
        break

    current_eq1 = distances["AV"] + distances["PR"] + distances["UI"]
    current_eq2 = distances["AC"] + distances["AT"]
    current_eq3eq6 = (
        distances["VC"] + distances["VI"] + distances["VA"] + distances["CR"] + distances["IR"] + distances["AR"]
    )
    current_eq4 = distances["SC"] + distances["SI"] + distances["SA"]

    step = 0.1
    severity = cvss4_tables.MAX_SEVERITY
    max_eq1 = severity["eq1"][eq1] * step
    max_eq2 = severity["eq2"][eq2] * step
    max_eq3eq6 = severity["eq3eq6"][eq3][eq6] * step
    max_eq4 = severity["eq4"][eq4] * step

    existing = 0
    normalized = 0.0
    for lower, current, maximum in (
        (lower_eq1, current_eq1, max_eq1),
        (lower_eq2, current_eq2, max_eq2),
        (lower_eq3eq6, current_eq3eq6, max_eq3eq6),
        (lower_eq4, current_eq4, max_eq4),
    ):
        if lower is not None:
            existing += 1
            normalized += (value - lower) * (current / maximum)
    if lower_eq5 is not None:
        # The proportion of EQ5 is always 0.
        existing += 1
    mean = normalized / existing if existing else 0.0
    value -= mean
    value = min(max(value, 0.0), 10.0)
    # Half up, with a small addition against floating point errors (8.6 - 7.15 = 1.4499999999999993 must give 1.5),
    # as the RedHat ``cvss`` package (3.6, ``final_rounding``); the reference calculator's plain ``Math.round`` gives
    # 0.1 less on 522 of the 104,976 base vectors (compared 2026-12-20). The higher value is the exact arithmetic.
    return math.floor(value * 10 + 0.5 + V4_EPSILON) / 10
