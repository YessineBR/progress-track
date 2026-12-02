"""Format parsers for migration: markdown/tables/JSON/plain-text.

Deterministic, pure stdlib; unknown formats fall back to a best-effort line
parse with a warning. Duplicates are renamed; unverifiable DONE steps become
done_unverified.
"""
import json
import re
import time

from .constants import _MIGRATE_STATUS_MAP, _JSON_PLAN_KEYS


def _preview(text, max_chars=200):
    s = " ".join((text or "").split())
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "…"


def _table_cells(line):
    cells = [c.strip() for c in line.split("|")]
    if cells and cells[0] == "":
        cells = cells[1:]
    if cells and cells[-1] == "":
        cells = cells[:-1]
    return cells


def _find_col(headers, *names):
    low = [h.lower().strip().strip("*").strip() for h in headers]
    for i, h in enumerate(low):
        if h in names:
            return i
    for i, h in enumerate(low):
        if any(n in h for n in names):
            return i
    return None


def _classify_format(text):
    """Return (format, confidence) — best effort."""
    stripped = (text or "").strip()
    if not stripped:
        return ("unknown", 0.2)
    try:
        obj = json.loads(stripped)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        if any(isinstance(obj.get(k), list) and obj.get(k) for k in _JSON_PLAN_KEYS):
            return ("json_plan", 0.95)
        if obj.get("goal") or obj.get("objective") or obj.get("title"):
            return ("json_plan", 0.5)
        return ("unknown", 0.4)
    if isinstance(obj, list) and obj:
        return ("json_plan", 0.7)
    lines = stripped.splitlines()
    if any(re.match(r"^\s*[-*+]\s*\[[ xX]\]", l) for l in lines):
        return ("markdown_checklist", 0.9)
    table_lines = [l for l in lines if l.strip().startswith("|")]
    if len(table_lines) >= 2:
        headers = _table_cells(table_lines[0])
        hits = sum(1 for h in headers if h.lower().strip("*").strip() in
                    ("step", "status", "evidence", "check", "description", "task", "item", "name", "goal"))
        if hits >= 2:
            return ("markdown_table", 0.9)
        if hits == 1:
            return ("markdown_table", 0.6)
    marker_lines = [l for l in lines if re.match(
        r"^\s*(?:done|complete|completed|finished|in\s*progress|pending|todo|blocked|on\s*hold)\s*[:\-—]", l, re.I)]
    if marker_lines:
        return ("plain_text", 0.9)
    nonempty = sum(1 for l in lines if l.strip())
    if nonempty >= 2:
        return ("unknown", 0.35)
    return ("unknown", 0.2)


def _parse_checklist(text):
    steps = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*[-*+]\s*\[([ xX])\]\s*(.+?)\s*$", line)
        if not m:
            continue
        desc = m.group(2).strip()
        if not desc:
            continue
        done = m.group(1).lower() == "x"
        steps.append({"d": desc, "status": "done" if done else "pending"})
    return steps


def _parse_table(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip().startswith("|")]
    if len(lines) < 2:
        return []
    headers = _table_cells(lines[0])
    rows = lines[1:]
    sep = _table_cells(lines[1]) if len(lines) >= 2 else []
    if len(lines) >= 2 and sep and all(re.match(r"^:?-+:?$", h or "---") for h in sep):
        rows = lines[2:]
    steps = []
    for row in rows:
        cells = _table_cells(row)
        if not cells:
            continue
        d_idx = _find_col(headers, "step", "description", "task", "item", "name", "title", "checkpoint")
        if d_idx is None or d_idx >= len(cells):
            continue
        desc = cells[d_idx].strip()
        if not desc:
            continue
        step = {"d": desc, "status": "pending"}
        status_idx = _find_col(headers, "status", "state", "phase")
        if status_idx is not None and status_idx < len(cells):
            st = cells[status_idx].strip()
            if st:
                step["status"] = st
        e_idx = _find_col(headers, "evidence", "notes", "note", "results", "details")
        if e_idx is not None and e_idx < len(cells):
            ev = cells[e_idx].strip()
            if ev:
                step["evidence"] = ev
        deps_idx = _find_col(headers, "deps", "dependencies", "depends", "depends on")
        if deps_idx is not None and deps_idx < len(cells):
            deps = cells[deps_idx].strip()
            if deps:
                step["deps"] = [d.strip() for d in re.split(r"[,;]", deps) if d.strip()]
        rank_idx = _find_col(headers, "rank", "order")
        if rank_idx is not None and rank_idx < len(cells):
            try:
                step["rank"] = int(cells[rank_idx].strip())
            except Exception:
                pass
        effort_idx = _find_col(headers, "effort", "size")
        if effort_idx is not None and effort_idx < len(cells):
            try:
                step["effort"] = int(cells[effort_idx].strip())
            except Exception:
                pass
        steps.append(step)
    return steps


def _parse_plain(text):
    steps = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*([A-Za-z][A-Za-z\s\-]+?)\s*[:\-—]\s*(.+?)\s*$", line)
        if not m:
            continue
        desc = m.group(2).strip()
        if not desc:
            continue
        marker = m.group(1).strip().lower().replace(" ", "_").replace("-", "_")
        status = _MIGRATE_STATUS_MAP.get(marker)
        if status is None:
            continue
        steps.append({"d": desc, "status": status})
    return steps


def _parse_best_effort(text):
    steps = []
    for line in (text or "").splitlines():
        s = line.strip().lstrip("-*+ ").strip()
        s = re.sub(r"^\d+[.)]\s*", "", s)
        if not s:
            continue
        steps.append({"d": s, "status": "pending"})
    return steps


def _normalize_status(raw):
    s = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    return _MIGRATE_STATUS_MAP.get(s)


def _raw_evidence(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    try:
        s = json.dumps(value, ensure_ascii=False, sort_keys=True)
        return s.strip() or None
    except Exception:
        return str(value)


def _raw_deps(value):
    if value is None:
        return None
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[,;]", value) if p.strip()]
    if isinstance(value, list):
        parts = [str(x).strip() for x in value if str(x).strip()]
        return parts or None
    return None


def _normalize_json_steps(raw_list):
    steps = []
    warnings = []
    for i, item in enumerate(raw_list):
        if not isinstance(item, dict):
            warnings.append("Step %d: skipped non-object entry" % (i + 1))
            continue
        steps.append({
            "id": item.get("id"),
            "d": item.get("d") or item.get("desc") or item.get("description") or item.get("title") or item.get("name"),
            "status": item.get("status") or item.get("s") or "pending",
            "evidence": item.get("evidence") or item.get("notes") or item.get("note") or item.get("details"),
            "rank": item.get("rank"),
            "effort": item.get("effort"),
            "deps": item.get("deps") or item.get("dependencies"),
            "v": item.get("v") or item.get("verification") or item.get("check"),
        })
    return steps, warnings


def _parse_json_plan(obj):
    """→ (goal, raw steps, warnings)."""
    if isinstance(obj, dict):
        goal = obj.get("goal") or obj.get("objective") or obj.get("title")
        steps_raw = None
        for key in _JSON_PLAN_KEYS:
            v = obj.get(key)
            if isinstance(v, list) and v:
                steps_raw = v
                break
        if steps_raw is None:
            return goal, [], ["No steps found in JSON plan (looked for: steps, plan, checkpoints, items, checklist)"]
        raw_steps, w = _normalize_json_steps(steps_raw)
        return goal, raw_steps, w
    if isinstance(obj, list):
        raw_steps, w = _normalize_json_steps(obj)
        return None, raw_steps, w
    return None, [], ["Unrecognized JSON plan (expected an object with steps/plan/checkpoints, or a top-level list)"]


def _extract_goal(text):
    m = re.search(r"^#{1,6}\s*(?:goals?|objectives?|objective|summary)\s*[:\-—]?\s*(.*)$", text, re.I | re.M)
    if m:
        goal = m.group(1).strip()
        if not goal:
            tail = text[m.end():]
            lines = [l.strip() for l in tail.splitlines() if l.strip()]
            if lines:
                goal = lines[0]
        if goal:
            return goal
    m = re.search(r"(?im)^\s*(?:goal|objective|objectives?)\s*[:\-—]\s*(.+?)\s*$", text)
    if m:
        return m.group(1).strip()
    return None


def _normalize_steps(raw_steps):
    """→ (steps, completed, warnings). Steps are normalized plan items."""
    warnings = []
    seen = set()
    steps = []
    v_default_steps = []
    deps_absent_count = 0
    for i, raw in enumerate(raw_steps or []):
        if not isinstance(raw, dict):
            warnings.append("Step %d: skipped non-object entry" % (i + 1))
            continue
        desc = str(raw.get("d") or "").strip()
        if not desc:
            warnings.append("Step %d: no description, skipped" % (i + 1))
            continue
        iid = raw.get("id")
        iid = str(iid).strip() if iid is not None else ""
        if not iid:
            iid = "s%d" % (i + 1)
        if iid in seen:
            iid = "%s-%d" % (iid, i + 1)
            warnings.append("Duplicate step id — renamed to '%s'" % iid)
        seen.add(iid)
        status = _normalize_status(raw.get("status"))
        if status is None:
            warnings.append("Step '%s' has unknown status '%s', set to pending" % (iid, raw.get("status")))
            status = "pending"
        evidence = _raw_evidence(raw.get("evidence"))
        if status == "done" and not evidence:
            status = "done_unverified"
        rank = raw.get("rank")
        try:
            rank = int(rank) if rank is not None else None
        except Exception:
            rank = None
        if rank is None:
            rank = i + 1
        effort = raw.get("effort")
        try:
            effort = int(effort) if effort is not None else None
        except Exception:
            effort = None
        if effort is None:
            effort = 3
        elif not (1 <= effort <= 5):
            warnings.append("Step '%s' has invalid effort, set to 3" % iid)
            effort = 3
        v = raw.get("v")
        if isinstance(v, dict) and v.get("type") in VALID_SPEC_TYPES:
            vspec = dict(v)
        elif isinstance(v, str) and v.strip():
            vspec = {"type": "test", "cmd": v.strip(), "expect": "exit 0"}
        else:
            vspec = {"type": "artifact", "checks": ["exists"]}
            v_default_steps.append(iid)
        deps = _raw_deps(raw.get("deps"))
        if not deps:
            deps_absent_count += 1
            deps = []
        steps.append({
            "id": iid, "d": desc, "s": status, "rank": rank, "effort": effort,
            "deps": list(deps), "attempts": 0,
            "origin": "migrated", "v": vspec,
            "_evidence": evidence,
        })
    if v_default_steps:
        warnings.append("No verification spec for: %s — added default (artifact: exists)" % ", ".join(v_default_steps))
    if deps_absent_count:
        warnings.append("Could not infer dependencies, set deps=[]")
    id_set = {s["id"] for s in steps}
    for s in steps:
        unknown = [d for d in s["deps"] if d not in id_set]
        if unknown:
            s["deps"] = [d for d in s["deps"] if d in id_set]
            warnings.append("Step '%s' has unknown dependencies %s, set to []" % (s["id"], ", ".join(unknown)))
        s["deps"] = [d for d in s["deps"] if d != s["id"]]
    completed = []
    for s in steps:
        if s["s"] in ("done", "done_unverified") and s.get("_evidence"):
            completed.append({"id": s["id"], "e": s["_evidence"], "l": None, "src": "agent"})
    for s in steps:
        s.pop("_evidence", None)
    return steps, completed, warnings


def _parse(text, fallback_goal):
    """Parse a source file/text into (goal, steps, completed, warnings)."""
    warnings = []
    try:
        obj = json.loads(text)
    except Exception:
        obj = None
    goal = None
    raw_steps = []
    if isinstance(obj, dict):
        steps_json = None
        for key in _JSON_PLAN_KEYS:
            v = obj.get(key)
            if isinstance(v, list) and v:
                steps_json = v
                break
        if steps_json is not None:
            goal = obj.get("goal") or obj.get("objective") or obj.get("title")
            raw_steps, w = _normalize_json_steps(steps_json)
            warnings.extend(w)
        else:
            # JSON with no plan keys — goal only, no steps
            goal = obj.get("goal") or obj.get("objective") or obj.get("title")
            warnings.append("No steps found in JSON plan (looked for: steps, plan, checkpoints, items, checklist)")
    elif isinstance(obj, list) and obj:
        raw_steps, w = _normalize_json_steps(obj)
        warnings.extend(w)
    else:
        cl = _parse_checklist(text)
        if cl:
            raw_steps = cl
        else:
            table = _parse_table(text)
            if table:
                raw_steps = table
            else:
                plain = _parse_plain(text)
                if plain:
                    raw_steps = plain
                else:
                    raw_steps = _parse_best_effort(text)
                    warnings.append("Unknown format, used best-effort parsing")
    if not (isinstance(goal, str) and goal.strip()):
        goal = _extract_goal(text)
    if not (isinstance(goal, str) and goal.strip()):
        goal = fallback_goal
        warnings.append("No goal found, using filename as goal")
    steps, completed, w2 = _normalize_steps(raw_steps)
    warnings.extend(w2)
    return goal, steps, completed, warnings


def _strip_backup_ts(name):
    """Strip a trailing timestamp suffix from a backup name."""
    m = re.match(r"^(?P<stem>.+)\.(?P<ts>\d{4,})$", name)
    return m.group("stem") if m else name


def _unique_backup_name(existing, base):
    """Pick a unique backup name given the set of existing names."""
    if not existing or base not in existing:
        return base
    for n in range(2, 5):
        candidate = "%s.%d" % (base, n)
        if candidate not in existing:
            return candidate
    return "%s.%s" % (base, int(time.time() * 1000))


