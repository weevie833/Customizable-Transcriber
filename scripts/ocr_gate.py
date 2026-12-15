"""Release gate for Open Code Review (ocr) JSON results.

Reads the file written by `ocr review|scan --format json --output <file>`,
prints the findings grouped by severity, writes a Markdown summary next to
it, and exits 1 when any finding is at or above the blocking severity.

ocr itself exits 0 whenever the review ran, however serious the findings,
so this script is what turns findings into a pass/fail for a release.

Usage: python3 -I scripts/ocr_gate.py <result.json> [--fail-on critical|high|medium|low|none]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SEVERITIES = ["critical", "high", "medium", "low"]
TEXT_KEYS = ("title", "message", "comment", "content", "body", "description", "summary")
FILE_KEYS = ("file", "file_path", "path", "filename")
LINE_KEYS = ("line", "start_line", "line_start", "new_line")


def find_findings(node):
    """Collect every object that carries a known severity.

    Walks the whole document instead of assuming one layout, so a change in
    where ocr nests its comments does not silently produce an empty (passing)
    result.
    """
    found = []
    if isinstance(node, dict):
        sev = node.get("severity")
        if isinstance(sev, str) and sev.lower() in SEVERITIES:
            found.append(node)
        else:
            for value in node.values():
                found.extend(find_findings(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(find_findings(item))
    return found


def count_comment_lists(node):
    """Number of items in any non-empty list stored under a 'comments' key."""
    total = 0
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "comments" and isinstance(value, list):
                total += sum(1 for v in value if isinstance(v, dict))
            total += count_comment_lists(value)
    elif isinstance(node, list):
        for item in node:
            total += count_comment_lists(item)
    return total


def first(d, keys, default=""):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return default


def describe(f):
    where = str(first(f, FILE_KEYS, "?"))
    line = first(f, LINE_KEYS, "")
    if line != "":
        where += f":{line}"
    text = str(first(f, TEXT_KEYS, "(no message)")).strip().splitlines()[0]
    cat = f.get("category", "")
    return where, cat, text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("result")
    ap.add_argument("--fail-on", default="high", choices=SEVERITIES + ["none"])
    args = ap.parse_args()

    path = Path(args.result)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"GATE ERROR: cannot read {path}: {exc}", file=sys.stderr)
        return 2

    findings = find_findings(data)
    if not findings and count_comment_lists(data):
        print(
            "GATE ERROR: the result has comments but none carry a known severity; "
            "ocr's output format may have changed. Check the JSON by hand.",
            file=sys.stderr,
        )
        return 2
    by_sev = {s: [] for s in SEVERITIES}
    for f in findings:
        by_sev[f["severity"].lower()].append(f)

    if args.fail_on == "none":
        blocking_levels = []
    else:
        blocking_levels = SEVERITIES[: SEVERITIES.index(args.fail_on) + 1]
    blocking = sum(len(by_sev[s]) for s in blocking_levels)

    lines = [f"# Open Code Review gate: {path.name}", ""]
    counts = ", ".join(f"{s} {len(by_sev[s])}" for s in SEVERITIES)
    lines.append(f"Findings: {counts}. Blocks on: {args.fail_on}.")
    lines.append("")
    for sev in SEVERITIES:
        if not by_sev[sev]:
            continue
        lines.append(f"## {sev.capitalize()} ({len(by_sev[sev])})")
        lines.append("")
        for f in by_sev[sev]:
            where, cat, text = describe(f)
            tag = f" [{cat}]" if cat else ""
            lines.append(f"- `{where}`{tag} {text}")
        lines.append("")

    verdict = (
        f"FAIL: {blocking} finding(s) at or above '{args.fail_on}'."
        if blocking
        else "PASS: nothing at or above the blocking severity."
    )
    lines.append(f"**{verdict}**")
    report = "\n".join(lines) + "\n"

    summary_path = path.with_suffix(".md")
    summary_path.write_text(report, encoding="utf-8")
    print(report)
    print(f"Summary written to {summary_path}")
    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main())
