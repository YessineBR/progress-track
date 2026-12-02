"""Schema definitions, v1→v2 migration, validation."""
import time

from .constants import DEFAULT_POLICY, SCHEMA, VALID_STATUSES, VALID_SPEC_TYPES
from .io import _now_ts, _atomic_write_json


def detect_cycles(plan):
    id_set = {item["id"] for item in plan}
    deps = {item["id"]: set(item.get("deps") or []) for item in plan}
    visited = set()
    cycles = []

    def dfs(node, path):
        if node in visited:
            return
        if node in path:
            cycles.append(path[path.index(node):])
            return
        for d in deps.get(node, set()):
            dfs(d, path + [node])
        visited.add(node)

    for iid in id_set:
        dfs(iid, [])
    if cycles:
        return "cycle in deps: " + " -> ".join(cycles[0])
    return None


def validate_plan(plan):
    if not isinstance(plan, list) or not plan:
        return "plan must be a non-empty list"
    ids = set()
    for item in plan:
        if not isinstance(item, dict):
            return "plan items must be objects"
        iid = item.get("id")
        if not isinstance(iid, str) or not iid.strip():
            return "plan item missing id"
        iid = iid.strip()
        if iid in ids:
            return "duplicate plan id: %s" % iid
        ids.add(iid)
        if not isinstance(item.get("d"), str) or not item["d"].strip():
            return "plan item %s missing description" % iid
        st = item.get("s", "pending")
        if st not in VALID_STATUSES:
            return "plan item %s has invalid status: %s" % (iid, st)
        vspec = item.get("v")
        if vspec is not None and (not isinstance(vspec, dict) or vspec.get("type") not in VALID_SPEC_TYPES):
            return "plan item %s has invalid verification spec" % iid
        deps = item.get("deps")
        if deps is not None:
            if not isinstance(deps, list):
                return "plan item %s has invalid deps" % iid
            for d in deps:
                if not isinstance(d, str) or not d.strip():
                    return "plan item %s has invalid dep %r" % (iid, d)
        rank = item.get("rank")
        if rank is not None and not isinstance(rank, int):
            return "plan item %s has invalid rank" % iid
        effort = item.get("effort")
        if effort is not None and (not isinstance(effort, int) or not (1 <= effort <= 5)):
            return "plan item %s has invalid effort (1-5)" % iid
    all_ids = {item["id"] for item in plan}
    for item in plan:
        for d in item.get("deps") or []:
            if d not in all_ids:
                return "plan item %s depends on unknown step: %s" % (item["id"], d)
    return detect_cycles(plan)


def validate_policy(pol):
    merged = dict(DEFAULT_POLICY)
    if isinstance(pol, dict):
        for k, v in pol.items():
            merged[k] = v
    if not isinstance(merged.get("stop_on"), list):
        merged["stop_on"] = list(DEFAULT_POLICY["stop_on"])
    if not isinstance(merged.get("quality_gates"), list):
        merged["quality_gates"] = []
    return merged


def fresh_state(err=None):
    return {
        "v": SCHEMA, "rev": None, "g": None, "p": [], "cs": None, "c": [],
        "sp": "", "s": "", "pol": dict(DEFAULT_POLICY),
        "mf": {"ok": True}, "err": err, "fresh": True,
        "wip": None, "blockers": [], "tracked": [], "migrated": False,
        "plan_origin": None,
    }


def normalize_state(obj):
    pol = dict(DEFAULT_POLICY)
    src = obj.get("pol")
    if isinstance(src, dict):
        for k, v in src.items():
            pol[k] = v
    p = []
    for item in obj.get("p") or []:
        if not isinstance(item, dict):
            continue
        iid = item.get("id")
        if not isinstance(iid, str) or not iid.strip():
            continue
        st = item.get("s") if isinstance(item.get("s"), str) else "pending"
        if st not in VALID_STATUSES:
            st = "pending"
        norm = {
            "id": iid.strip(),
            "d": item.get("d") if isinstance(item.get("d"), str) else "",
            "s": st,
            "rank": item.get("rank") if isinstance(item.get("rank"), int) else None,
            "effort": item.get("effort") if isinstance(item.get("effort"), int) else None,
            "deps": [str(x) for x in (item.get("deps") or []) if isinstance(x, str)] if isinstance(item.get("deps"), list) else [],
            "attempts": item.get("attempts") if isinstance(item.get("attempts"), int) else 0,
            "origin": item.get("origin") if isinstance(item.get("origin"), str) else None,
        }
        vspec = item.get("v")
        if isinstance(vspec, dict) and vspec.get("type") in VALID_SPEC_TYPES:
            norm["v"] = vspec
        p.append(norm)
    c = []
    for entry in obj.get("c") or []:
        if not isinstance(entry, dict):
            continue
        iid = entry.get("id")
        if not isinstance(iid, str) or not iid:
            continue
        c.append({
            "id": iid,
            "e": entry.get("e") if isinstance(entry.get("e"), str) else "",
            "l": entry.get("l") if isinstance(entry.get("l"), str) else None,
            "src": entry.get("src") if isinstance(entry.get("src"), str) else "agent",
        })
    wip = obj.get("wip") if isinstance(obj.get("wip"), dict) else None
    blockers = []
    for b in obj.get("blockers") or []:
        if isinstance(b, dict) and isinstance(b.get("id"), str) and b.get("id"):
            blockers.append({
                "id": b["id"],
                "reason": b.get("reason") if isinstance(b.get("reason"), str) else "",
                "since": b.get("since") if isinstance(b.get("since"), (int, float)) else None,
            })
    tracked = [str(t) for t in (obj.get("tracked") or []) if isinstance(t, str)] if isinstance(obj.get("tracked"), list) else []
    return {
        "v": obj.get("v", SCHEMA),
        "rev": obj.get("rev") if isinstance(obj.get("rev"), int) else None,
        "g": obj.get("g") if isinstance(obj.get("g"), str) else None,
        "p": p,
        "cs": obj.get("cs") if isinstance(obj.get("cs"), str) else None,
        "c": c,
        "sp": obj.get("sp") if isinstance(obj.get("sp"), str) else "",
        "s": obj.get("s") if isinstance(obj.get("s"), str) else "",
        "pol": pol,
        "mf": {"ok": True},
        "err": None,
        "fresh": False,
        "wip": wip,
        "blockers": blockers,
        "tracked": tracked,
        "migrated": bool(obj.get("migrated")),
        "plan_origin": obj.get("plan_origin") if obj.get("plan_origin") in ("user", "llm") else None,
    }


def migrate_v1(raw, backup_dir, engine_steps, user_steps):
    try:
        backup_name = "cp-v1-%s.json" % _now_ts()
        _atomic_write_json(backup_dir / backup_name, {
            "ts": int(time.time()), "cp": raw,
        })
    except Exception:
        pass
    plan = [dict(x) for x in (raw.get("p") or []) if isinstance(x, dict)]
    for i, item in enumerate(plan):
        if item.get("s") == "done" and item.get("id") not in engine_steps and item.get("id") not in user_steps:
            item["s"] = "done_unverified"
        if "rank" not in item or item["rank"] is None:
            item["rank"] = i + 1
        if "effort" not in item or item["effort"] is None:
            item["effort"] = 3
        if "deps" not in item or item["deps"] is None:
            item["deps"] = []
        if "attempts" not in item or item["attempts"] is None:
            item["attempts"] = 0
        if "origin" not in item:
            item["origin"] = None
    completed = []
    for entry in raw.get("c") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        completed.append({
            "id": entry["id"],
            "e": entry.get("e") if isinstance(entry.get("e"), str) else "",
            "l": entry.get("l") if isinstance(entry.get("l"), str) else None,
            "src": entry.get("src") if isinstance(entry.get("src"), str) else "agent",
        })
    pol = dict(DEFAULT_POLICY)
    src_pol = raw.get("pol")
    if isinstance(src_pol, dict):
        for k, v in src_pol.items():
            pol[k] = v
    return {
        "v": SCHEMA,
        "rev": raw.get("rev") if isinstance(raw.get("rev"), int) and raw.get("rev") > 0 else 1,
        "g": raw.get("g") if isinstance(raw.get("g"), str) else None,
        "p": plan,
        "cs": raw.get("cs") if isinstance(raw.get("cs"), str) else None,
        "c": completed,
        "sp": raw.get("sp") if isinstance(raw.get("sp"), str) else "",
        "s": raw.get("s") if isinstance(raw.get("s"), str) else "",
        "pol": pol,
        "mf": {"ok": True},
        "err": None,
        "fresh": False,
        "wip": None,
        "blockers": [],
        "tracked": [],
        "migrated": True,
        "plan_origin": "user",
    }


__all__ = [
    "SCHEMA", "VALID_STATUSES", "VALID_SPEC_TYPES", "detect_cycles",
    "validate_plan", "validate_policy", "fresh_state", "normalize_state",
    "migrate_v1",
]
