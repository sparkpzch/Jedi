#!/usr/bin/env python3
"""Evidence gate for Hermes Flow: acceptance checks are run by code, not judged by an LLM.

The expander writes checks.json next to spec.yaml: one shell command per acceptance
criterion (exit 0 = pass). hflow locks that file when the expand stage finishes, so the
executor cannot weaken the checks later, then runs them itself:
  - at every review hand-off (evidence/round-N.json, also shown to the verifier)
  - after the verifier says PASS (final gate: decides whether the summarizer may start)

Checks run sandboxed (macOS sandbox-exec): no network except localhost, no file writes
outside the run directory and temp dirs, a time limit, and a deny-list in front.

    python3 flow_gate.py check <run_dir>          # run the locked checks now (workers' self-check)
    python3 flow_gate.py gate <run_dir>           # final-gate verdict as JSON (no side effects on the board)
    python3 flow_gate.py run-cmd <dir> -- <cmd>   # one sandboxed command (used by claude_run.py)
Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

CHECK_TIMEOUT = 120          # seconds per check
LOG_TAIL = 4000              # chars of output kept per check
MAX_CHECKS = 20
AC_ID = re.compile(r"^AC\d+$")
# The check's own shell failed (its command is malformed) — says nothing about the work.
# Results that prove nothing about the work: the criterion falls back to the verifier's review.
BY_HAND = {"manual", "vacuous", "broken", "detached"}
CHECK_BROKEN = re.compile(r"^(/bin/)?bash: (line \d+: )?.*(invalid format character|syntax error|unexpected EOF"
                          r"|bad substitution|unexpected end of file)", re.M)

# Refused before anything runs. The sandbox is the real boundary; this catches the
# obvious cases with a clear message instead of an opaque "Operation not permitted".
DENY = [
    (r"\bsudo\b", "sudo"),
    (r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+(/|~|\$HOME)(\s|$|/)", "recursive delete outside the workspace"),
    (r"\bgit\s+(push|reset\s+--hard|clean\s+-[a-z]*f)", "destructive git"),
    (r"(?:^|[;&|(]|\$\()\s*(ssh|scp|rsync|ftp|nc|telnet)\s", "remote access"),
    (r"\b(curl|wget)\b[^|]*\|\s*(ba|z)?sh\b", "piping a download into a shell"),
    (r"\b(mkfs|diskutil|dd\s+if=|shutdown|reboot|launchctl|killall|osascript|defaults\s+write)\b", "system change"),
    (r"\b(pip3?|npm|brew|gem|cargo)\s+(install|uninstall|i)\b", "package install"),
]


# --------------------------------------------------------------------------- files
# Files hflow and the workers write for coordination — not the deliverable itself.
PIPELINE_FILES = {"REQUEST.md", "spec.yaml", "checks.json", "disputes.json", "REVIEW.md", "WORK_NOTES.md",
                  "REPORT.md", "run.json"}


def check_broken(output: str) -> bool:
    """The check's own code failed, not the work: a shell error in the check, or a Python
    SyntaxError located in the check's inline `python3 -c` code."""
    if CHECK_BROKEN.search(output):
        return True
    if "SyntaxError" in output:
        files = re.findall(r'File "([^"]+)"', output[:output.rfind("SyntaxError")])
        return bool(files) and files[-1] == "<string>"
    return False


def work_files(run_dir: Path) -> list[Path]:
    return [f for f in run_dir.rglob("*") if f.is_file() and f.name not in PIPELINE_FILES
            and not any(part.startswith(".") or part in ("evidence", "__pycache__") for part in
                        f.relative_to(run_dir).parts)]


def touches_work(cmd: str, files: list[Path]) -> bool:
    """Does the check reference any produced file (by name, or module name for imports), or an
    absolute path to an existing file outside the workspace / temp dirs?"""
    for f in files:
        if f.name in cmd or (f.suffix == ".py" and re.search(rf"\b{re.escape(f.stem)}\b", cmd)):
            return True
    for path in re.findall(r"(?:~|/Users/|/opt/|/usr/local/)[^\s'\"|;&)]+", cmd):
        if Path(path).expanduser().exists() and not path.startswith(("/tmp", "/private/tmp")):
            return True
    return False


def evidence_dir(run_dir: Path) -> Path:
    d = run_dir / "evidence"
    d.mkdir(exist_ok=True)
    return d


def read_checks_file(path: Path) -> tuple[list[dict], str]:
    """checks.json -> ([{id, criterion, check}], error). check may be null (manual only)."""
    if not path.exists():
        return [], f"{path.name} missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [], f"{path.name} is not valid JSON ({exc})"
    items = data.get("acceptance_criteria", data) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return [], f"{path.name}: expected a list of criteria"
    out, seen = [], set()
    for item in items[:MAX_CHECKS]:
        if not isinstance(item, dict) or not AC_ID.match(str(item.get("id", ""))):
            return [], f"{path.name}: every entry needs an id like AC1"
        if item["id"] in seen:
            return [], f"{path.name}: duplicate id {item['id']}"
        seen.add(item["id"])
        check = item.get("check")
        out.append({"id": item["id"], "criterion": str(item.get("criterion", ""))[:300],
                    "check": check.strip() if isinstance(check, str) and check.strip() else None})
    if not out:
        return [], f"{path.name}: no criteria"
    return out, ""


def sanity(run_dir: Path, checks: list[dict]) -> list[str]:
    """Checks that look broken before any work exists: shell syntax errors, or a check that
    already passes on the bare workspace (it proves nothing)."""
    warnings = []
    for item in checks:
        if not item["check"]:
            continue
        syntax = subprocess.run(["/bin/bash", "-n", "-c", item["check"]], capture_output=True, text=True)
        if syntax.returncode != 0:
            warnings.append(f"{item['id']}: shell syntax error — {syntax.stderr.strip()[-160:]}")
        elif run_cmd(item["check"], run_dir, timeout=30)["exit"] == 0:
            warnings.append(f"{item['id']}: already passes before any work exists (proves nothing)")
    return warnings


def lock_checks(run_dir: Path) -> dict:
    """Snapshot checks.json once, right after the expand stage. Later edits are ignored;
    only the user can change a locked check (amend_check)."""
    lock = evidence_dir(run_dir) / "checks.lock.json"
    if lock.exists():
        return json.loads(lock.read_text(encoding="utf-8"))
    checks, err = read_checks_file(run_dir / "checks.json")
    warnings = sanity(run_dir, checks)
    data = {"locked_at": time.strftime("%Y-%m-%d %H:%M:%S"), "error": err, "criteria": checks,
            "warnings": warnings, "amendments": [],
            # a check that passes on the bare workspace proves nothing: judged by hand instead
            "vacuous": sorted(w.split(":")[0] for w in warnings if "before any work" in w)}
    lock.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


def relock_checks(run_dir: Path) -> dict:
    """Lock again after the expander re-wrote checks.json — only while the old lock is unusable."""
    lock = run_dir / "evidence" / "checks.lock.json"
    if lock.exists() and not json.loads(lock.read_text(encoding="utf-8")).get("error"):
        return json.loads(lock.read_text(encoding="utf-8"))
    lock.unlink(missing_ok=True)
    return lock_checks(run_dir)


def amend_check(run_dir: Path, ac_id: str, cmd: str | None) -> dict:
    """The user replaces (or with cmd=None removes the automation of) one locked check."""
    lock_path = run_dir / "evidence" / "checks.lock.json"
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    item = next((c for c in data["criteria"] if c["id"] == ac_id), None)
    if item is None:
        raise KeyError(f"{ac_id} is not a locked criterion ({', '.join(c['id'] for c in data['criteria'])})")
    if cmd and denied(cmd):
        raise ValueError(f"refused: {denied(cmd)}")
    data.setdefault("amendments", []).append({"id": ac_id, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                              "by": "user", "old": item["check"], "new": cmd})
    item["check"] = cmd or None
    data["vacuous"] = [v for v in data.get("vacuous", []) if v != ac_id]
    lock_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return item


def disputes(run_dir: Path) -> list[dict]:
    """Workers' claims that a locked check is itself wrong (disputes.json). Never applied
    automatically — shown to the user, who decides with `hflow --amend-check`."""
    path = run_dir / "disputes.json"
    try:
        items = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except ValueError:
        return [{"id": "?", "reason": "disputes.json is not valid JSON"}]
    return [d for d in items if isinstance(d, dict)][:MAX_CHECKS] if isinstance(items, list) else []


def format_disputes(run_dir: Path) -> str:
    items = disputes(run_dir)
    if not items:
        return ""
    lines = ["Workers say these locked checks are wrong (not applied — you decide):"]
    for d in items:
        lines.append(f"  {d.get('id')}: {str(d.get('reason', ''))[:200]}")
        if d.get("proposed_check"):
            lines.append(f"     → hflow --amend-check {run_dir} {d.get('id')} {json.dumps(str(d['proposed_check']))}")
    return "\n".join(lines)


def locked(run_dir: Path) -> dict | None:
    lock = run_dir / "evidence" / "checks.lock.json"
    return json.loads(lock.read_text(encoding="utf-8")) if lock.exists() else None


# --------------------------------------------------------------------------- running
def denied(cmd: str) -> str:
    for pattern, why in DENY:
        if re.search(pattern, cmd):
            return why
    return ""


def sandbox_profile(write_dirs: list[Path]) -> str:
    allow = "".join(f'(allow file-write* (subpath "{d}"))' for d in write_dirs)
    return ("(version 1)(allow default)"
            "(deny network-outbound)"
            '(allow network-outbound (remote ip "localhost:*"))'
            "(allow network-outbound (remote unix-socket))"
            '(deny file-write* (subpath "/"))'
            + allow +
            '(allow file-write* (literal "/dev/null") (literal "/dev/stdout") (literal "/dev/stderr")'
            ' (literal "/dev/tty") (regex #"^/dev/fd/"))')


def run_cmd(cmd: str, cwd: Path, timeout: int = CHECK_TIMEOUT) -> dict:
    """Run one shell command sandboxed. Returns {exit, secs, output, refused}."""
    why = denied(cmd)
    if why:
        return {"exit": None, "secs": 0, "output": f"refused by hflow gate: {why}", "refused": why}
    cwd = cwd.resolve()
    tmp = Path(os.environ.get("TMPDIR", "/tmp")).resolve()
    writable = [cwd, tmp, Path("/private/tmp"), Path("/private/var/folders")]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy",
               MPLBACKEND="Agg", CI="1", HFLOW_CHECK="1")
    argv = ["/bin/bash", "-c", cmd]
    if shutil.which("sandbox-exec"):
        argv = ["sandbox-exec", "-p", sandbox_profile(writable)] + argv
    started = time.monotonic()
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        out, code = (out or "") + f"\n[timed out after {timeout}s]", 124
    return {"exit": code, "secs": round(time.monotonic() - started, 1),
            "output": (out or "")[-LOG_TAIL:], "refused": ""}


def run_checks(run_dir: Path, label: str) -> dict:
    """Run every locked check; write evidence/<label>.json + one log per check."""
    lock = locked(run_dir) or lock_checks(run_dir)
    results = []
    logs = evidence_dir(run_dir) / label
    logs.mkdir(exist_ok=True)
    vacuous = set(lock.get("vacuous", []))
    produced = work_files(run_dir)
    for item in lock["criteria"]:
        if not item["check"] or item["id"] in vacuous:
            results.append({**item, "result": "vacuous" if item["check"] else "manual", "exit": None})
            continue
        if produced and not touches_work(item["check"], produced):
            # never runs the deliverable: whatever it returns says nothing about the work
            results.append({**item, "result": "detached", "exit": None})
            continue
        res = run_cmd(item["check"], run_dir)
        result = ("pass" if res["exit"] == 0 else "refused" if res["refused"] else
                  "broken" if check_broken(res["output"]) else "fail")
        (logs / f"{item['id']}.log").write_text(f"$ {item['check']}\n# exit {res['exit']} in {res['secs']}s\n\n"
                                                f"{res['output']}", encoding="utf-8")
        results.append({**item, "result": result, "exit": res["exit"], "secs": res["secs"],
                        "tail": res["output"][-400:]})
    summary = {
        "label": label, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "lock_error": lock.get("error", ""),
        "automated": sum(r["result"] not in BY_HAND for r in results),
        "passed": sum(r["result"] == "pass" for r in results),
        "failing": sorted(r["id"] for r in results if r["result"] in ("fail", "refused")),
        "broken": sorted(r["id"] for r in results if r["result"] in ("broken", "detached")),
        "results": results,
    }
    (evidence_dir(run_dir) / f"{label}.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
                                                         encoding="utf-8")
    return summary


def format_results(summary: dict) -> str:
    """Short text for a card comment / fix-card body."""
    if summary["lock_error"]:
        return f"hflow evidence ({summary['label']}): no automated checks — {summary['lock_error']}"
    lines = [f"hflow evidence ({summary['label']}): {summary['passed']}/{summary['automated']} automated checks pass"]
    for r in summary["results"]:
        if r["result"] in BY_HAND - {"broken"}:
            if r["result"] == "detached":
                lines.append(f"  ⚠ {r['id']} check never touches the deliverable — judged by the verifier instead")
            continue
        mark = "✓" if r["result"] == "pass" else "⚠ check itself broken —" if r["result"] == "broken" else "✗"
        detail = "" if r["result"] == "pass" else f" — exit {r['exit']}: {' '.join(r.get('tail', '').split())[-160:]}"
        lines.append(f"  {mark} {r['id']} `{r['check'][:100]}`{detail}")
    if summary.get("broken"):
        lines.append(f"  {', '.join(summary['broken'])}: the check command itself fails (shell error), so it "
                     "proves nothing either way — judged by the verifier instead; workers: add it to disputes.json "
                     "with a fixed command for the user.")
    lines.append(f"  logs: evidence/{summary['label']}/<AC>.log")
    return "\n".join(lines)


# --------------------------------------------------------------------------- final gate
def review_coverage(run_dir: Path, ids: list[str], verdicts: dict[str, str] | None = None) -> list[str]:
    """Problems with the verifier's per-criterion review of `ids` (the criteria code could not
    prove). Accepted from REVIEW.md or from the structured `criteria` the verifier passed to
    kanban_complete (verdicts: id -> pass/fail)."""
    verdicts = verdicts or {}
    review = run_dir / "REVIEW.md"
    text = review.read_text(encoding="utf-8", errors="replace") if review.exists() else ""
    missing = [i for i in ids if i not in verdicts and not re.search(rf"\b{re.escape(i)}\b", text)]
    if missing:
        return [f"no review for {', '.join(missing)} (REVIEW.md row or criteria in kanban_complete metadata)"]
    return []


def final_gate(run_dir: Path, label: str = "final", verdicts: dict[str, str] | None = None) -> dict:
    """PASS: every automated check passes, and every criterion code could not prove (manual or
    vacuous check) has a passing review from the verifier.
    UNVERIFIED: nothing could be proven by code, but the review covers every criterion.
    FAIL: anything else. kind says who should fix it: 'work' (executor) or 'review' (verifier).
    verdicts: the verifier's structured per-criterion results (id -> pass/fail), if any."""
    lock = locked(run_dir) or lock_checks(run_dir)
    summary = run_checks(run_dir, label)
    by_hand = [r["id"] for r in summary["results"] if r["result"] in BY_HAND]
    verdicts = verdicts or {}
    if lock.get("error"):   # no usable checks: everything rests on the review
        review_problems = review_coverage(run_dir, [], verdicts) if (run_dir / "REVIEW.md").exists() or verdicts \
            else ["no review (REVIEW.md or criteria in kanban_complete metadata)"]
    else:
        review_problems = review_coverage(run_dir, by_hand, verdicts)
    review_fails = sorted(i for i in by_hand if verdicts.get(i) == "fail")
    if summary["failing"] or review_fails:
        verdict, kind = "FAIL", "work"
        summary["failing"] = sorted(set(summary["failing"]) | set(review_fails))
    elif review_problems:
        verdict, kind = "FAIL", "review"
    elif summary["automated"] == 0:
        verdict, kind = "UNVERIFIED", ""
    else:
        verdict, kind = "PASS", ""
    gate = {"verdict": verdict, "kind": kind, "checks": f"{summary['passed']}/{summary['automated']}",
            "judged_by_hand": by_hand, "broken_checks": summary.get("broken", []),
            "failing": summary["failing"], "review_problems": review_problems,
            "lock_error": lock.get("error", ""), "evidence": f"evidence/{label}.json",
            "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    (evidence_dir(run_dir) / "GATE.json").write_text(json.dumps(gate, indent=2, ensure_ascii=False) + "\n",
                                                    encoding="utf-8")
    return gate


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] in ("check", "gate"):
        run_dir = Path(argv[1]).resolve()
        if argv[0] == "check":
            summary = run_checks(run_dir, "selfcheck")
            print(format_results(summary))
            return 0 if not summary["failing"] else 1
        gate = final_gate(run_dir, "gate-cli")
        print(json.dumps(gate, indent=2, ensure_ascii=False))
        return 0 if gate["verdict"] == "PASS" else 1
    if len(argv) >= 4 and argv[0] == "run-cmd" and argv[2] == "--":
        res = run_cmd(" ".join(argv[3:]), Path(argv[1]))
        print(res["output"], end="")
        return 126 if res["refused"] else res["exit"]
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
