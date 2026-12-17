"""Manually excluded channels, applied to every data path.

Two sources are combined: ``TIGHNARI_EXCLUDED_CHANNELS`` in ``.env`` (fixed at startup)
and the Hoshi admin list in ``runtime/station-exclusions.json``, which operators edit on
the web and which every process re-reads when the file changes.

Rules are ``NET.STA.LOC.CHA`` separated by commas or whitespace; ``*`` and ``?`` are
wildcards per field and an empty location is written as ``NET.STA..CHA``.

* A two-letter channel (``TW.KNM.10.EH``) excludes the whole instrument.
* A Z component (``TW.ETLH.00.HHZ``) also excludes the whole record for picking,
  location, polarity, magnitude and display, which are all anchored on Z. Waveform
  inversions (CMT/CAP) still use the remaining horizontal traces.
* An N/E (or 1/2) component (``TW.PNG.00.HHN``) blanks only that column, so Z picks
  and polarities remain, while the local magnitude rejects the incomplete station.
"""

from dataclasses import replace
from fnmatch import fnmatchcase
import json
import logging
import os
from pathlib import Path
import re
import threading
import time

import numpy as np

LOG = logging.getLogger(__name__)
FIELD = r"[A-Za-z0-9*?]"
RULE = re.compile(
    rf"^({FIELD}{{1,8}})\.({FIELD}{{1,8}})\.({FIELD}{{0,4}})\.({FIELD}{{2}})([ZNE12*?])?$"
)
# Rotated records are Z, N, E; raw 1/2 horizontals map onto N/E.
AXIS = {"Z": 0, "N": 1, "1": 1, "E": 2, "2": 2}
ALL = frozenset("ZNE")

ADMIN_FILE = "runtime/station-exclusions.json"
HISTORY_ROWS = 200
_rules = ()
_admin = dict(path=None, stamp=None, checked=0.0, rules=(), entries=())
_admin_lock = threading.Lock()


def parse(text):
    """Return (rules, invalid entries) from the setting's text."""
    rules, invalid = [], []
    for entry in re.split(r"[\s,;]+", text or ""):
        if not entry:
            continue
        match = RULE.match(entry.strip().upper())
        if match is None:
            invalid.append(entry)
            continue
        net, sta, loc, family, component = match.groups()
        rules.append((net.upper(), sta.upper(), loc.upper(), family.upper(), component))
    return tuple(rules), invalid


def configure(text, root=None):
    """Install the .env rules; invalid entries are logged and ignored.

    With ``root`` the Hoshi admin list under it is also applied (and re-read on change).
    """
    global _rules
    _rules, invalid = parse(text)
    if invalid:
        LOG.warning("Ignored invalid TIGHNARI_EXCLUDED_CHANNELS entries: %s", ", ".join(invalid))
    if _rules:
        LOG.info("Excluding %d channel rule(s)", len(_rules))
    with _admin_lock:
        _admin.update(
            path=Path(root) / ADMIN_FILE if root else None,
            stamp=None,
            checked=0.0,
            rules=(),
            entries=(),
        )
    _refresh(force=True)
    return _rules


def normalize(text):
    """One rule in canonical upper case, or ValueError."""
    found, invalid = parse(text)
    if invalid or len(found) != 1:
        raise ValueError("規則格式應為 NET.STA.LOC.CHA，例如 TW.KNM.10.EH 或 TW.PNG.00.HHN")
    net, sta, loc, family, component = found[0]
    return f"{net}.{sta}.{loc}.{family}{(component or '').upper()}"


def _read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(entries=[], history=[], updated_at=None)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("invalid station exclusion file")
    data.setdefault("history", [])
    data.setdefault("updated_at", None)
    return data


def _refresh(force=False):
    """Re-read the admin file when its mtime/size changed; at most once a second."""
    path = _admin["path"]
    if path is None:
        return
    now = time.monotonic()
    if not force and now - _admin["checked"] < 1.0:
        return
    with _admin_lock:
        _admin["checked"] = now
        try:
            info = path.stat()
            stamp = (info.st_mtime_ns, info.st_size)
        except FileNotFoundError:
            stamp = None
        if not force and stamp == _admin["stamp"]:
            return
        try:
            entries = _read(path)["entries"] if stamp else []
            found, invalid = parse(" ".join(str(e.get("rule", "")) for e in entries))
        except (OSError, ValueError) as exc:
            # Keep the last good list: a half-written or broken file must not re-enable data.
            LOG.warning(
                "Station exclusion file unreadable (%s); keeping previous rules", type(exc).__name__
            )
            return
        if invalid:
            LOG.warning("Ignored invalid admin exclusion entries: %s", ", ".join(invalid))
        _admin.update(stamp=stamp, rules=found, entries=tuple(entries))
        if found:
            LOG.info("Excluding %d admin channel rule(s)", len(found))


def rules():
    _refresh()
    return _rules + _admin["rules"]


def env_rules():
    return _rules


def admin_entries():
    _refresh()
    return [dict(e) for e in _admin["entries"]]


def rule_text():
    """Every active rule as setting text, for isolated workers that read no files."""
    return " ".join(f"{n}.{s}.{loc}.{f}{c or ''}" for n, s, loc, f, c in rules())


def version():
    """Changes whenever the active rule set does."""
    return hash(rules())


def history(limit=50):
    path = _admin["path"]
    if path is None:
        return []
    try:
        return list(reversed(_read(path)["history"][-limit:]))
    except (OSError, ValueError):
        return []


def set_admin_rule(rule, excluded, reason="", actor=None):
    """Add or remove one admin rule; returns True when the list changed."""
    path = _admin["path"]
    if path is None:
        raise RuntimeError("station exclusions not configured with a root")
    rule = normalize(rule)
    with _admin_lock:
        data = _read(path)
        entries = [e for e in data["entries"] if e.get("rule") != rule]
        present = len(entries) != len(data["entries"])
        if present == excluded:
            return False
        now = time.time()
        if excluded:
            entries.append(dict(rule=rule, reason=reason, actor=actor, created_at=now))
        data["entries"] = sorted(entries, key=lambda e: e["rule"])
        data["history"] = (
            data["history"]
            + [dict(rule=rule, excluded=excluded, reason=reason, actor=actor, at=now)]
        )[-HISTORY_ROWS:]
        data["updated_at"] = now
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temporary, path)
    _refresh(force=True)
    return True


def excluded_components(record_id, active=None):
    """Excluded rotated components ({'Z','N','E'} subset) of ``NET.STA.LOC.FAM``."""
    parts = record_id.split(".")
    if len(parts) != 4:
        return frozenset()
    net, sta, loc, family = (p.upper() for p in parts)
    found = set()
    for r_net, r_sta, r_loc, r_family, component in rules() if active is None else active:
        if not (
            fnmatchcase(net, r_net)
            and fnmatchcase(sta, r_sta)
            and fnmatchcase(loc, r_loc)
            and fnmatchcase(family, r_family)
        ):
            continue
        if component in (None, "*", "?"):
            return ALL
        found.add("ZNE"[AXIS[component]])
    return frozenset(found)


def apply_records(records, active=None):
    """Drop or blank excluded data in calibrated Records (columns Z, N, E)."""
    kept = []
    for record in records:
        components = excluded_components(record.id, active)
        if not components:
            kept.append(record)
            continue
        if "Z" in components:
            continue
        velocity = np.array(record.velocity, dtype=float, copy=True)
        for name in components:
            velocity[:, AXIS[name]] = np.nan
        metadata = dict(record.metadata, excluded_components=sorted(components))
        kept.append(replace(record, velocity=velocity, metadata=metadata))
    return kept


def filter_stream(stream, active=None):
    """Remove excluded traces from an ObsPy Stream in place and return it."""
    for trace in list(stream):
        component = trace.stats.channel[-1:].upper()
        family = trace.stats.channel[:2]
        record_id = ".".join(
            (trace.stats.network, trace.stats.station, trace.stats.location, family)
        )
        components = excluded_components(record_id, active)
        axis = AXIS.get(component)
        if components and (components == ALL or axis is None or "ZNE"[axis] in components):
            stream.remove(trace)
    return stream
