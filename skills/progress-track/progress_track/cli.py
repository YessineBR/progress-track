"""argparse setup, command dispatch, JSON output formatting."""
import argparse
import json
import sys
from pathlib import Path

from .engine import CheckpointPlugin, _install_rules
from .constants import ENGINE_VERSION, _INSTALL_HARNESSES
from .io import _load_json, _read_stdin



def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))


def _resolve_input_path(value, workspace):
    if isinstance(value, str) and value != "-" and not Path(value).is_absolute():
        value = str(Path(workspace).resolve() / value)
    return value


def _json_from_input(value, workspace):
    if value == "-":
        text = _read_stdin()
        if not text or not text.strip():
            return None, "empty stdin"
        try:
            return json.loads(text), None
        except json.JSONDecodeError as e:
            return None, "invalid JSON from stdin: %s" % e
    return _load_json(_resolve_input_path(value, workspace))



def _extract_plan(obj):
    """Extract a plan list from a JSON input. Accepts a bare array or an
    object with a 'steps' or 'plan' array (both are valid)."""
    if isinstance(obj, list):
        return obj, None
    if isinstance(obj, dict):
        steps = obj.get("steps")
        if isinstance(steps, list):
            return steps, None
        plan = obj.get("plan")
        if isinstance(plan, list):
            return plan, None
        return None, "input must be a JSON array or an object with a 'steps' or 'plan' array"
    return None, "input must be a JSON object or array"

def _cmd_init(args):
    plugin = CheckpointPlugin(args.workspace)
    obj = None
    plan = None
    goal = args.goal
    if args.plan_file:
        obj, err = _json_from_input(args.plan_file, args.workspace)
        if err:
            _print_json({"ok": False, "error": "plan file: " + err})
            return 1
        plan, err = _extract_plan(obj)
        if err:
            _print_json({"ok": False, "error": err})
            return 1
        if goal is None and isinstance(obj, dict) and isinstance(obj.get("goal"), str):
            goal = obj["goal"]
    policy = None
    if args.policy_file:
        obj, err = _json_from_input(args.policy_file, args.workspace)
        if err:
            _print_json({"ok": False, "error": "policy file: " + err})
            return 1
        if not isinstance(obj, dict):
            _print_json({"ok": False, "error": "policy file must be a JSON object"})
            return 1
        policy = obj
    result = plugin.init(goal=goal, plan=plan, policy=policy,
                         migrate_from=args.migrate_from, force=args.force,
                         allow_exec=args.allow_exec)
    _print_json(result)
    return 0 if result.get("ok") else 2




def _cmd_plan(args):
    plugin = CheckpointPlugin(args.workspace)
    obj, err = _json_from_input(args.input, args.workspace)
    if err:
        _print_json({"ok": False, "error": err})
        return 1
    plan, err = _extract_plan(obj)
    if err:
        _print_json({"ok": False, "error": err})
        return 1
    goal = obj.get("goal") if isinstance(obj, dict) else None
    result = plugin.plan(plan, goal=goal)
    _print_json(result)
    return 0 if result.get("ok") else 2

def _cmd_brief(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.brief()
    _print_json(result)
    return 0 if result.get("ok", True) else 2


def _cmd_load(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.load(full=args.full)
    _print_json(result)
    return 0


def _cmd_save(args):
    plugin = CheckpointPlugin(args.workspace)
    obj, err = _json_from_input(args.input, args.workspace)
    if err:
        _print_json({"ok": False, "error": err})
        return 1
    plan, err = _extract_plan(obj)
    if err:
        _print_json({"ok": False, "error": "save input must be a JSON object with a 'steps' or 'plan' array"})
        return 1
    result = plugin.save(
        goal=obj.get("goal") if isinstance(obj, dict) else None,
        plan=plan,
        current_step=obj.get("current_step"),
        completed=obj.get("completed"),
        scratchpad=obj.get("scratchpad"),
        summary=obj.get("summary"),
        evidence=obj.get("evidence"),
        policy=obj.get("policy"),
        base_rev=obj.get("base_rev", args.if_rev),
        allow_exec=args.allow_exec or bool(obj.get("allow_exec")),
        confirm_migrated=args.confirm_migrated or bool(obj.get("confirm_migrated")),
        touched_paths=obj.get("touched_paths"),
    )
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_verify(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.verify(paths=args.paths, deep=args.deep, all_files=args.all)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_status(args):
    plugin = CheckpointPlugin(args.workspace)
    print(plugin.status())
    return 0


def _cmd_check(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.check(args.step, allow_exec=args.allow_exec,
                          confirm_migrated=args.confirm_migrated)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_approve(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.approve(args.step, args.by, args.note, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_begin(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.begin(intent=args.intent, step_id=args.step, if_rev=args.if_rev, paths=args.paths)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_reconcile(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.reconcile(step_id=args.step, intent=args.intent)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_finish(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.finish(step_id=args.step, notes=args.notes,
                           allow_exec=args.allow_exec,
                           confirm_migrated=args.confirm_migrated,
                           if_rev=args.if_rev, touched_paths=args.touched_paths)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_next(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.next()
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_block(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.block(args.step, args.reason, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_unblock(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.unblock(args.step, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_track(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.track(args.paths, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_untrack(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.untrack(args.paths, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_doctor(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.doctor(repair=args.repair, force_stale_lock=args.force_stale_lock, all_files=args.all)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_restore(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.restore(to=args.to, at=args.at, confirm=args.confirm, if_rev=args.if_rev)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_history(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.history(limit=args.limit)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_diff(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.diff(from_rev=args.from_rev, to=args.to)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_evidence(args):
    plugin = CheckpointPlugin(args.workspace)
    result = plugin.evidence(seq=args.seq, step_id=args.step, src=args.src,
                             limit=args.limit)
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_install_rules(args):
    result = _install_rules(workspace=args.workspace, harness=args.harness, global_scope=args.global_scope)
    _print_json(result)
    return 0 if result.get("ok") else 2



def _cmd_migrate(args):
    plugin = CheckpointPlugin(args.workspace)
    if args.stdin_mode and args.from_file:
        result = {"ok": False, "error": "--stdin and --from are mutually exclusive"}
    elif args.list_backups:
        result = plugin.migrate_list_backups()
    elif args.restore:
        result = plugin.migrate_restore(args.restore)
    elif args.detect:
        result = plugin.migrate_detect()
    elif args.stdin_mode:
        result = plugin.migrate_from(None, to=args.to, dry_run=args.dry_run,
                                      force=args.force, stdin_mode=True)
    elif args.from_file:
        result = plugin.migrate_from(args.from_file, to=args.to,
                                     dry_run=args.dry_run, force=args.force)
    else:
        result = plugin.migrate_detect()
    _print_json(result)
    return 0 if result.get("ok") else 2


def _cmd_version(args):
    print(ENGINE_VERSION)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="progress-track checkpoint engine (self-contained, stdlib only)",
    )
    parser.add_argument("--version", action="version",
                        version="%(prog)s " + ENGINE_VERSION)
    sub = parser.add_subparsers(dest="cmd", required=True)

    # init
    p = sub.add_parser("init", help="initialize or migrate a checkpoint state")
    p.add_argument("--goal", default=None)
    p.add_argument("--plan-file", default=None, metavar="F", help="JSON plan file, or '-' for stdin")
    p.add_argument("--policy-file", default=None, metavar="F", help="JSON policy file, or '-' for stdin")
    p.add_argument("--migrate-from", default=None, metavar="PATH")
    p.add_argument("--force", action="store_true")
    p.add_argument("--allow-exec", action="store_true")
    p.add_argument("--workspace", default=".", help="project workspace (default: cwd)")


    # plan
    p = sub.add_parser("plan", help="set the current plan from a JSON plan file")
    p.add_argument("--input", required=True, metavar="F", help="JSON plan file, or '-' for stdin")
    p.add_argument("--workspace", default=".")

    # brief
    p = sub.add_parser("brief", help="compact context output (~120 tokens)")
    p.add_argument("--workspace", default=".")

    # load
    p = sub.add_parser("load", help="load current checkpoint state")
    p.add_argument("--full", action="store_true", help="full output (not capped)")
    p.add_argument("--workspace", default=".")

    # save
    p = sub.add_parser("save", help="save checkpoint state")
    p.add_argument("--input", required=True, metavar="F", help="JSON file or '-' for stdin")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to save if current rev != N")
    p.add_argument("--allow-exec", action="store_true")
    p.add_argument("--confirm-migrated", action="store_true")
    p.add_argument("--workspace", default=".")

    # verify
    p = sub.add_parser("verify", help="verify tracked files against the manifest")
    p.add_argument("--paths", nargs="*", default=None)
    p.add_argument("--deep", action="store_true", help="force full hash even if sampled")
    p.add_argument("--all", action="store_true", help="walk the whole workspace (explicit)")
    p.add_argument("--workspace", default=".")

    # status
    p = sub.add_parser("status", help="print one line per checkpoint")
    p.add_argument("--workspace", default=".")

    # check
    p = sub.add_parser("check", help="run verification checks for an artifact/test/approval step")
    p.add_argument("--step", required=True, help="step id")
    p.add_argument("--allow-exec", action="store_true")
    p.add_argument("--confirm-migrated", action="store_true")
    p.add_argument("--workspace", default=".")

    # approve
    p = sub.add_parser("approve", help="record user attestation for an approval step")
    p.add_argument("--step", required=True)
    p.add_argument("--by", required=True, help="user name (not the agent)")
    p.add_argument("--note", default=None)
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # begin
    p = sub.add_parser("begin", help="start a step (record wip)")
    p.add_argument("--step", default=None, help="step id (default: next eligible)")
    p.add_argument("--intent", default=None)
    p.add_argument("--paths", nargs="*", default=None, help="paths to track for this step")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # reconcile
    p = sub.add_parser("reconcile", help="reconcile wip — re-assert intent and continue")
    p.add_argument("--step", default=None)
    p.add_argument("--intent", default=None)
    p.add_argument("--workspace", default=".")

    # finish
    p = sub.add_parser("finish", help="mark wip step done")
    p.add_argument("--step", default=None)
    p.add_argument("--notes", default=None)
    p.add_argument("--allow-exec", action="store_true")
    p.add_argument("--confirm-migrated", action="store_true")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--touched-paths", nargs="*", default=None, help="paths to add to tracked scope")
    p.add_argument("--workspace", default=".")

    # next
    p = sub.add_parser("next", help="return next eligible step")
    p.add_argument("--workspace", default=".")

    # block / unblock
    p = sub.add_parser("block", help="mark a step blocked")
    p.add_argument("--step", required=True)
    p.add_argument("--reason", default="")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    p = sub.add_parser("unblock", help="unmark a step blocked")
    p.add_argument("--step", required=True)
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # track / untrack
    p = sub.add_parser("track", help="track explicit paths")
    p.add_argument("--paths", nargs="+", required=True)
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    p = sub.add_parser("untrack", help="untrack explicit paths")
    p.add_argument("--paths", nargs="+", required=True)
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # doctor
    p = sub.add_parser("doctor", help="validate/repair state")
    p.add_argument("--repair", action="store_true", help="repair state")
    p.add_argument("--force-stale-lock", action="store_true", help="explicitly break ambiguous locks")
    p.add_argument("--all", action="store_true", help="audit the full workspace walk (not just tracked/scoped paths)")
    p.add_argument("--workspace", default=".")

    # restore
    p = sub.add_parser("restore", help="restore from a historical snapshot")
    p.add_argument("--to", default=None, help="exact snapshot id/file, or target timestamp (seconds)")
    p.add_argument("--at", default=None, help="target timestamp (seconds) for fuzzy time selection")
    p.add_argument("--confirm", action="store_true", help="confirm fuzzy time selection")
    p.add_argument("--if-rev", type=int, default=None, help="CAS: refuse to write if current rev != N")
    p.add_argument("--workspace", default=".")

    # history
    p = sub.add_parser("history", help="list historical snapshots")
    p.add_argument("action", choices=["list"], help="history action")
    p.add_argument("--limit", type=int, default=None, help="keep at most N snapshots")
    p.add_argument("--workspace", default=".")

    # diff
    p = sub.add_parser("diff", help="diff two states")
    p.add_argument("--from", dest="from_rev", type=int, default=None)
    p.add_argument("--to", type=int, default=None)
    p.add_argument("--workspace", default=".")

    # install-rules
    p = sub.add_parser("install-rules", help="append the activation marker block to the harness's always-on file")
    p.add_argument("--harness", default="opencode", choices=sorted(_INSTALL_HARNESSES),
                   help="always-on file to install the block into (default: opencode)")
    p.add_argument("--global", dest="global_scope", action="store_true",
                   help="write the global always-on file instead of the project one")
    p.add_argument("--workspace", default=".", help="project workspace (default: cwd)")

    # migrate
    p = sub.add_parser("migrate", help="migrate from any existing progress tracking record")
    p.add_argument("--detect", action="store_true", help="scan for candidate files and return them")
    p.add_argument("--from", dest="from_file", default=None, metavar="FILE", help="file to migrate")
    p.add_argument("--to", default=None, metavar="FILE", help="target cp.json path (default: .agent/cp.json)")
    p.add_argument("--list-backups", dest="list_backups", action="store_true", help="list migration backups")
    p.add_argument("--restore", default=None, metavar="BACKUP", help="restore an original file from a backup")
    p.add_argument("--stdin", dest="stdin_mode", action="store_true", help="read structured JSON from stdin")
    p.add_argument("--dry-run", action="store_true", help="show what would be migrated without writing")
    p.add_argument("--force", action="store_true", help="overwrite existing state when migrating")
    p.add_argument("--workspace", default=".", help="project workspace (default: cwd)")

    # evidence
    p = sub.add_parser("evidence", help="read evidence lines")
    p.add_argument("--seq", type=int, default=None)
    p.add_argument("--step", default=None)
    p.add_argument("--src", default=None, choices=["engine", "agent", "user"])
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--workspace", default=".")

    args = parser.parse_args(argv)

    handlers = {
        "init": _cmd_init, "plan": _cmd_plan, "brief": _cmd_brief, "load": _cmd_load,
        "save": _cmd_save, "verify": _cmd_verify, "status": _cmd_status,
        "check": _cmd_check, "approve": _cmd_approve,
        "begin": _cmd_begin, "reconcile": _cmd_reconcile, "finish": _cmd_finish,
        "next": _cmd_next, "block": _cmd_block, "unblock": _cmd_unblock,
        "track": _cmd_track, "untrack": _cmd_untrack,
        "doctor": _cmd_doctor, "restore": _cmd_restore, "diff": _cmd_diff,
        "history": _cmd_history, "evidence": _cmd_evidence,
        "install-rules": _cmd_install_rules, "migrate": _cmd_migrate,
    }
    return handlers[args.cmd](args)


