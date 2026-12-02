"""ev.log, sequence refs, redaction, hash chain, output caps."""
import json
import hashlib
import re

from .constants import DEFAULT_REDACTION, GENESIS


def parse_line(line):
    """Parse one ev.log line → dict or None. Robust to legacy and new formats."""
    if not line:
        return None
    line = line.rstrip("\n")
    # new format: [seq][ts] step type src {json}
    m = re.match(r"^\[(\d+)\]\[(\d+)\]\s+(\S+)\s+(\S+)\s+(\S+)\s*(\{.*\})$", line)
    if m:
        seq, ts, step, etype, src, body = m.groups()
        try:
            data = json.loads(body)
        except Exception:
            data = {"raw": body}
        return {"seq": int(seq), "ts": int(ts), "step": step, "type": etype, "src": src, "data": data}
    # legacy format: [ts] step type {json}
    m = re.match(r"^\[(\d+)\]\s+(\S+)\s+(\S+)\s+(\{.*\})$", line)
    if m:
        ts, step, etype, body = m.groups()
        try:
            data = json.loads(body)
        except Exception:
            data = {"raw": body}
        return {"seq": None, "ts": int(ts), "step": step, "type": etype, "src": "agent", "data": data}
    return None


def redact_payload(payload):
    if not isinstance(payload, dict):
        payload = {"data": payload}
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    redacted = False
    for pat, repl in DEFAULT_REDACTION:
        new = re.sub(pat, repl, text)
        if new != text:
            redacted = True
            text = new
    if redacted:
        payload = json.loads(text)
        if isinstance(payload, dict):
            payload["redacted"] = True
        else:
            payload = {"data": payload, "redacted": True}
    return payload, redacted


def next_seq(text):
    n = len([l for l in text.splitlines() if l.strip()])
    max_seq = None
    for line in text.splitlines():
        if not line.strip():
            continue
        entry = parse_line(line)
        if entry is not None and isinstance(entry.get("seq"), int) and entry["seq"] > 0:
            if max_seq is None or entry["seq"] > max_seq:
                max_seq = entry["seq"]
    if max_seq is not None:
        return max_seq + 1
    return n + 1


def chain_prev(text, pol):
    """Return the full stored hash of the last evidence entry (or GENESIS)."""
    if not (pol or {}).get("hash_chain"):
        return None
    lines = [l for l in (text or "").splitlines() if l.strip()]
    if not lines:
        return GENESIS
    entry = parse_line(lines[-1])
    if isinstance(entry, dict):
        data = entry.get("data")
        chain = data.get("chain") if isinstance(data, dict) else None
        if isinstance(chain, dict) and isinstance(chain.get("hash"), str) and len(chain["hash"]) == 64:
            return chain["hash"]
    return GENESIS


def canonical_entry(seq, ts, step, etype, src, data):
    payload = dict(data) if isinstance(data, dict) else {"data": data}
    payload.pop("chain", None)
    canonical = {"seq": seq, "ts": ts, "step": step, "type": etype, "src": src, "data": payload}
    return json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def chain_hash(prev_hash, seq, ts, step, etype, src, data):
    canonical = canonical_entry(seq, ts, step, etype, src, data)
    return hashlib.sha256((prev_hash + canonical).encode("utf-8")).hexdigest()


def evidence_refs(text, step_ids=None):
    refs = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        entry = parse_line(line)
        if entry is None:
            continue
        sid = entry.get("step")
        if not isinstance(sid, str):
            continue
        if step_ids is not None and sid not in step_ids:
            continue
        seq = entry.get("seq") or 0
        if seq <= 0:
            continue
        refs.setdefault(sid, []).append(seq)
    out = {}
    for sid, seqs in refs.items():
        first, last = seqs[0], seqs[-1]
        out[sid] = "ev:%d" % first if first == last else "ev:%d-%d" % (first, last)
    return out


def evidence_steps(text, src="engine"):
    out = set()
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        entry = parse_line(line)
        if entry is None:
            continue
        if entry.get("src") == src:
            out.add(entry.get("step"))
    return out


def apply_cap(out, cap):
    warnings = []
    out = dict(out)
    while True:
        text = json.dumps(out, ensure_ascii=False, sort_keys=True)
        if len(text) <= cap:
            if warnings:
                out["w"] = (out.get("w") or []) + warnings
            return out
        # drop completed summaries oldest-first
        c = out.get("c") or []
        if len(c) > 2:
            dropped = c[:-2]
            out["c"] = c[-2:]
            out["c_more"] = len(dropped) + (out.get("c_more") or 0)
            warnings.append("completed summaries dropped to respect %d-char cap" % cap)
            continue
        if out.get("sp") and len(str(out.get("sp"))) > 80:
            out["sp"] = str(out["sp"])[:80] + "…"
            warnings.append("note truncated to respect %d-char cap" % cap)
            continue
        if out.get("s") and len(str(out.get("s"))) > 80:
            out["s"] = str(out["s"])[:80] + "…"
            warnings.append("summary truncated to respect %d-char cap" % cap)
            continue
        # final: drop the plan descriptions if still over cap
        p = out.get("p") or []
        if len(p) > 4:
            out["p"] = p[:4]
            out["plan_more"] = len(p) - 4
            warnings.append("plan truncated to respect %d-char cap" % cap)
            continue
        out["w"] = (out.get("w") or []) + ["max context cap reached — output truncated"]
        return out


def verify_chain(text):
    """Verify the hash-chain integrity of an ev.log text (returns [] when clean)."""
    errors = []
    try:
        lines = [l for l in (text or "").splitlines() if l.strip()]
    except Exception:
        return errors
    if not lines:
        return errors
    expected_prev = GENESIS
    for i, line in enumerate(lines, 1):
        entry = parse_line(line)
        if not isinstance(entry, dict):
            continue
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        chain = data.get("chain")
        if not (isinstance(chain, dict) and isinstance(chain.get("prev"), str)
                and isinstance(chain.get("hash"), str) and len(chain["hash"]) == 64):
            continue
        if chain["prev"] != expected_prev:
            errors.append("hash chain: line %d prev link mismatch" % i)
        try:
            payload = {k: v for k, v in data.items() if k != "chain"}
            builtin = chain_hash(chain["prev"], entry.get("seq"), entry.get("ts"),
                                 entry.get("step"), entry.get("type"),
                                 entry.get("src"), payload)
            if builtin != chain["hash"]:
                errors.append("hash chain: line %d hash mismatch (tampered payload/seq/src?)" % i)
        except Exception as e:
            errors.append("hash chain: line %d: %s" % (i, e))
        expected_prev = chain["hash"]
    return errors


__all__ = [
    "parse_line", "redact_payload", "next_seq", "chain_prev", "canonical_entry",
    "chain_hash", "evidence_refs", "evidence_steps", "apply_cap", "verify_chain",
]
