#!/usr/bin/env python3
"""Add, inspect, and explicitly confirm domain terminology for a job."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from common import (
    read_json,
    read_jsonl,
    sha256_json,
    update_pipeline_state,
    utc_now,
    write_json,
    write_jsonl,
)
from normalize_transcript import (
    normalize_transcript_file,
    render_ambiguities,
    resolution_key,
)


def glossary_path(job_dir: Path) -> Path:
    return job_dir / "terms" / "glossary.json"


def resolutions_path(job_dir: Path) -> Path:
    return job_dir / "terms" / "term_resolutions.json"


def find_raw_transcript(job_dir: Path) -> tuple[Path, str] | None:
    transcript_dir = job_dir / "transcript"
    candidates = (
        ("subtitle", "subtitle_raw.json3"),
        ("subtitle", "subtitle_raw.vtt"),
        ("subtitle", "subtitle_raw.srt"),
        ("subtitle", "subtitle_raw.txt"),
        ("asr", "asr_raw.srt"),
        ("asr", "asr_raw.txt"),
    )
    for kind, name in candidates:
        path = transcript_dir / name
        if path.is_file():
            return path, kind
    return None


def resolve_term_candidates(
    job_dir: Path,
    *,
    ids: list[str],
    all_pending: bool,
    decision: str,
    value: str,
    by: str,
    note: str,
) -> dict[str, Any]:
    """Resolve pending term ambiguity candidates without invalidating glossary/ASR cache."""
    corrections_path = job_dir / "transcript" / "term_corrections.jsonl"
    if not corrections_path.exists():
        raise FileNotFoundError(
            f"No terminology corrections found at {corrections_path}; run normalize_transcript.py first"
        )
    rows = list(read_jsonl(corrections_path))
    if not rows:
        raise ValueError("No terminology candidates exist to resolve")
    if decision == "replace" and not value.strip():
        raise ValueError("--value is required when --decision replace is used")

    wanted_ids = {item.strip() for item in ids if item.strip()}
    if not wanted_ids and not all_pending:
        raise ValueError("Pass one or more --id values or --all-pending")

    targets: list[dict[str, Any]] = []
    if all_pending:
        targets = [row for row in rows if not row.get("applied") and not row.get("resolved")]
        if not targets:
            raise ValueError("No pending terminology candidates remain")
    else:
        by_id = {str(row.get("id") or ""): row for row in rows}
        missing = sorted(wanted_ids - set(by_id))
        if missing:
            raise ValueError(f"Unknown term candidate id(s): {', '.join(missing)}")
        targets = [by_id[item] for item in sorted(wanted_ids)]

    store_path = resolutions_path(job_dir)
    store = (
        read_json(store_path)
        if store_path.exists()
        else {"schema_version": "1.0", "resolutions": {}}
    )
    resolution_map = store.setdefault("resolutions", {})
    resolved_at = utc_now()

    resolved_ids: list[str] = []
    for row in targets:
        row_id = str(row["id"])
        occurrence = int(row.get("occurrence") or 0)
        key = resolution_key(
            int(row["cue_index"]),
            occurrence,
            str(row["observed"]),
            str(row["canonical"]),
        )
        record: dict[str, Any] = {
            "id": row_id,
            "cue_index": int(row["cue_index"]),
            "occurrence": occurrence,
            "observed": str(row["observed"]),
            "canonical": str(row["canonical"]),
            "decision": decision,
            "resolved_by": by,
            "resolved_at": resolved_at,
        }
        if decision == "replace":
            record["value"] = value
        if note:
            record["note"] = note
        resolution_map[key] = record
        resolved_ids.append(row_id)

        row["resolved"] = True
        row["resolution"] = decision
        row["resolved_by"] = by
        row["resolved_at"] = resolved_at
        if note:
            row["resolution_note"] = note
        if decision == "keep":
            row["applied"] = False
            row["reason"] = "resolved_keep"
            row.pop("replacement", None)
        elif decision == "replace":
            row["applied"] = True
            row["replacement"] = value
            row["reason"] = "resolved_replace"
        else:
            row["applied"] = True
            row["replacement"] = str(row["canonical"])
            row["reason"] = "resolved_apply"

    store["updated_at"] = resolved_at
    write_json(store_path, store)

    raw_transcript = find_raw_transcript(job_dir)
    renormalized = False
    if raw_transcript is not None:
        raw_path, kind = raw_transcript
        normalize_transcript_file(job_dir, raw_path, kind)
        renormalized = True
    else:
        write_jsonl(corrections_path, rows)
        (job_dir / "review" / "term_ambiguities.md").write_text(
            render_ambiguities(rows), encoding="utf-8"
        )
        unresolved = sum(1 for row in rows if not row.get("applied") and not row.get("resolved"))
        update_pipeline_state(
            job_dir,
            "transcript",
            "needs_review" if unresolved else "complete",
            f"{unresolved} unresolved term candidates remaining",
        )

    final_rows = list(read_jsonl(corrections_path))
    remaining = sum(1 for row in final_rows if not row.get("applied") and not row.get("resolved"))
    return {
        "resolved_ids": resolved_ids,
        "decision": decision,
        "remaining_unresolved": remaining,
        "renormalized": renormalized,
    }


def render_review(job_dir: Path, glossary: dict[str, Any]) -> None:
    lines = ["# Terminology review", "", f"Topic: {glossary.get('topic') or '(not set)'}", ""]
    terms = glossary.get("terms", [])
    if not terms:
        lines.append("No terms have been added.")
    for term in terms:
        lines.extend(
            [
                f"## {term['canonical']}",
                "",
                f"- Full name: {term.get('full_name') or '(not set)'}",
                f"- Chinese name: {term.get('chinese_name') or '(not set)'}",
                f"- Type: {term.get('type') or 'term'}",
                f"- Context: {', '.join(term.get('context_keywords', [])) or '(not set)'}",
                "- Safe aliases: "
                + (", ".join(alias["value"] for alias in term.get("aliases", []) if alias["mode"] == "safe") or "(none)"),
                "- Contextual aliases: "
                + (", ".join(alias["value"] for alias in term.get("aliases", []) if alias["mode"] == "contextual") or "(none)"),
                "",
            ]
        )
    lines.extend(
        [
            "## Confirmation",
            "",
            f"Confirmed: {bool(glossary.get('confirmed'))}",
            f"Confirmed by: {glossary.get('confirmed_by') or '(not confirmed)'}",
            "",
            "Safe aliases may be replaced directly. Contextual aliases are changed only when nearby transcript text contains a configured context keyword.",
        ]
    )
    (job_dir / "terms" / "term_review.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_asr_context(job_dir: Path, glossary: dict[str, Any]) -> None:
    hotwords: list[str] = []
    descriptions: list[str] = []
    for term in glossary.get("terms", []):
        values = [
            term.get("canonical", ""),
            term.get("full_name", ""),
            term.get("chinese_name", ""),
        ]
        hotwords.extend(value for value in values if value)
        if term.get("full_name"):
            descriptions.append(f"{term['canonical']} means {term['full_name']}")
    context = {
        "confirmed": bool(glossary.get("confirmed")),
        "topic": glossary.get("topic", ""),
        "hotwords": list(dict.fromkeys(hotwords)),
        "initial_prompt": "; ".join(descriptions),
        "glossary_hash": glossary.get("confirmed_hash"),
    }
    write_json(job_dir / "terms" / "asr_context.json", context)


def term_payload(args: argparse.Namespace) -> dict[str, Any]:
    aliases = [{"value": value, "mode": "safe"} for value in args.safe_alias]
    aliases.extend({"value": value, "mode": "contextual"} for value in args.alias)
    return {
        "canonical": args.canonical,
        "full_name": args.full_name,
        "chinese_name": args.chinese_name,
        "type": args.type,
        "preserve_case": args.preserve_case,
        "context_keywords": list(dict.fromkeys(args.context)),
        "aliases": aliases,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    add = subparsers.add_parser("add", help="Add or replace one canonical term")
    add.add_argument("job", type=Path)
    add.add_argument("--canonical", required=True)
    add.add_argument("--full-name", default="")
    add.add_argument("--chinese-name", default="")
    add.add_argument("--type", default="term")
    add.add_argument("--context", action="append", default=[])
    add.add_argument("--alias", action="append", default=[], help="Ambiguous/contextual alias")
    add.add_argument("--safe-alias", action="append", default=[])
    add.add_argument("--preserve-case", action=argparse.BooleanOptionalAction, default=True)

    confirm = subparsers.add_parser("confirm", help="Confirm the current glossary")
    confirm.add_argument("job", type=Path)
    confirm.add_argument("--by", required=True)
    confirm.add_argument("--allow-empty", action="store_true")

    show = subparsers.add_parser("show", help="Render the current glossary review")
    show.add_argument("job", type=Path)

    resolve = subparsers.add_parser(
        "resolve",
        help="Resolve pending term ambiguity candidates without invalidating glossary/ASR cache",
    )
    resolve.add_argument("job", type=Path)
    resolve.add_argument(
        "--id",
        dest="ids",
        action="append",
        default=[],
        help="Candidate id from term_ambiguities.md (e.g. T0002); repeatable",
    )
    resolve.add_argument(
        "--all-pending",
        action="store_true",
        help="Apply the decision to all currently unresolved candidates",
    )
    resolve.add_argument(
        "--decision",
        choices=("keep", "apply", "replace"),
        required=True,
        help="keep=leave observed text as-is; apply=replace with canonical; replace=replace with --value",
    )
    resolve.add_argument("--value", default="", help="Custom replacement text for --decision replace")
    resolve.add_argument("--by", required=True, help="Reviewer recording the decision")
    resolve.add_argument("--note", default="", help="Optional rationale for the decision")

    args = parser.parse_args()
    job_dir = args.job.expanduser().resolve()

    if args.command == "resolve":
        try:
            summary = resolve_term_candidates(
                job_dir,
                ids=args.ids,
                all_pending=args.all_pending,
                decision=args.decision,
                value=args.value,
                by=args.by,
                note=args.note,
            )
        except (FileNotFoundError, ValueError) as exc:
            parser.error(str(exc))
        print(
            f"resolved {len(summary['resolved_ids'])} candidate(s) "
            f"({', '.join(summary['resolved_ids'])}); "
            f"remaining_unresolved={summary['remaining_unresolved']}"
        )
        return 0

    path = glossary_path(job_dir)
    glossary = read_json(path)

    if args.command == "add":
        value = term_payload(args)
        terms = glossary.setdefault("terms", [])
        terms[:] = [
            term
            for term in terms
            if term.get("canonical", "").casefold() != args.canonical.casefold()
        ]
        terms.append(value)
        terms.sort(key=lambda term: term["canonical"].casefold())
        glossary.update(
            {
                "confirmed": False,
                "confirmed_at": None,
                "confirmed_by": None,
                "confirmed_hash": None,
            }
        )
        update_pipeline_state(job_dir, "terminology", "blocked", "Glossary changed; reconfirm it")
    elif args.command == "confirm":
        if not glossary.get("terms") and not args.allow_empty:
            parser.error("The glossary is empty; use --allow-empty only after explicit user review")
        confirmed_at = utc_now()
        glossary["confirmed"] = True
        glossary["confirmed_at"] = confirmed_at
        glossary["confirmed_by"] = args.by
        glossary["confirmed_hash"] = sha256_json(glossary.get("terms", []))
        update_pipeline_state(job_dir, "terminology", "complete", f"Confirmed by {args.by}")

    write_json(path, glossary)
    render_review(job_dir, glossary)
    write_asr_context(job_dir, glossary)
    print(job_dir / "terms" / "term_review.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
