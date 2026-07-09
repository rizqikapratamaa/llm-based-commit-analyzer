#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

try:
    from rich.console import Console
    from rich.table import Table

    console: Console | None = Console()
except ImportError:
    console = None

COMMIT_SEP = "\x01COMMIT\x02"
FIELD_SEP = "\x02"
MAX_DIFF_CHARS = 6000
NUMSTAT_RE = re.compile(r"^(\d+|-)\t(\d+|-)\t")

LOCKFILE_PATTERNS = [
    re.compile(p)
    for p in [
        r"package-lock\.json$",
        r"yarn\.lock$",
        r"pnpm-lock\.yaml$",
        r"Cargo\.lock$",
        r"poetry\.lock$",
        r"Gemfile\.lock$",
        r"go\.sum$",
        r"composer\.lock$",
        r"\.min\.(js|css)$",
        r"dist/",
        r"build/",
        r"vendor/",
    ]
]

EFFORT_RUBRIC = (
    "Trivial config/copy change: 0.1-0.3h. Small focused feature or fix: 0.5-2h. "
    "Complex feature with tests: 2-6h. Large refactor spanning many files: 4-10h. "
    "Adjust within these bands based on the actual complexity and novelty of the logic, "
    "not raw line count."
)

ANALYSIS_TOOL_NAME = "return_commit_analysis"
ANALYSIS_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "quality_score": {"type": "integer", "minimum": 1, "maximum": 10},
        "quality_notes": {"type": "array", "items": {"type": "string"}},
        "estimated_hours": {"type": "number"},
        "effort_reasoning": {"type": "string"},
        "risk_flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "quality_score",
        "quality_notes",
        "estimated_hours",
        "effort_reasoning",
        "risk_flags",
    ],
}


@dataclass
class CommitRecord:
    hash: str
    author_date: str
    author_name: str
    author_email: str
    message: str
    files_changed: int
    insertions: int
    deletions: int
    diff: str
    generated_files: list[str] = field(default_factory=list)


def run_git(args: list[str], cwd: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout


def resolve_repo_dir(repo: str, do_pull: bool) -> tuple[str, bool]:
    is_remote = bool(re.match(r"^(https?://|git@)", repo))
    if is_remote:
        workdir = tempfile.mkdtemp(prefix="commit-analyzer-")
        print(f"Cloning {repo} into {workdir} ...")
        subprocess.run(["git", "clone", "--quiet", repo, workdir], check=True)
        return workdir, True

    repo_path = str(Path(repo).expanduser().resolve())
    if not (Path(repo_path) / ".git").exists():
        raise SystemExit(f"'{repo_path}' is not a git repository.")
    if do_pull:
        print(f"Pulling latest changes in {repo_path} ...")
        subprocess.run(["git", "pull", "--quiet"], cwd=repo_path, check=True)
    return repo_path, False


def resolve_author(repo_dir: str, author: str | None, all_authors: bool) -> str | None:
    if all_authors:
        return None
    if author:
        return author
    try:
        return run_git(["config", "user.email"], repo_dir).strip()
    except subprocess.CalledProcessError:
        print(
            "Warning: could not determine author email from git config "
            "(no --author given, and no user.email set in this repo). "
            "Falling back to commits from all authors — pass --author to filter."
        )
        return None


def strip_generated_diffs(diff_text: str) -> tuple[str, list[str]]:
    if not diff_text:
        return diff_text, []

    file_diffs = re.split(r"(?=^diff --git )", diff_text, flags=re.MULTILINE)
    kept: list[str] = []
    generated: list[str] = []

    for chunk in file_diffs:
        if not chunk.strip():
            continue
        header_match = re.match(r"^diff --git a/(\S+) b/(\S+)", chunk)
        filename = header_match.group(2) if header_match else ""
        if filename and any(p.search(filename) for p in LOCKFILE_PATTERNS):
            generated.append(filename)
            header_line = chunk.splitlines()[0]
            kept.append(f"{header_line}\n[lockfile/generated file — diff omitted]\n")
        else:
            kept.append(chunk)

    return "".join(kept), generated


def split_numstat_and_diff(lines: list[str]) -> tuple[list[str], str]:
    split_at = len(lines)
    for i, line in enumerate(lines):
        if NUMSTAT_RE.match(line) or line.strip() == "":
            continue
        split_at = i
        break

    numstat_lines = [line for line in lines[:split_at] if NUMSTAT_RE.match(line)]
    diff_text = "".join(lines[split_at:])
    return numstat_lines, diff_text


def parse_git_log(raw: str) -> list[CommitRecord]:
    commits: list[CommitRecord] = []
    chunks = raw.split(COMMIT_SEP)[1:]

    for chunk in chunks:
        header_line, _, rest = chunk.partition("\n")
        commit_hash, author_date, author_name, author_email, subject = header_line.split(
            FIELD_SEP
        )

        numstat_lines, diff_text = split_numstat_and_diff(rest.splitlines(keepends=True))

        insertions = 0
        deletions = 0
        for line in numstat_lines:
            ins, dels, _ = line.split("\t", 2)
            insertions += int(ins) if ins.isdigit() else 0
            deletions += int(dels) if dels.isdigit() else 0

        diff_text, generated_files = strip_generated_diffs(diff_text)
        if len(diff_text) > MAX_DIFF_CHARS:
            diff_text = diff_text[:MAX_DIFF_CHARS] + "\n[... diff truncated ...]"

        commits.append(
            CommitRecord(
                hash=commit_hash,
                author_date=author_date,
                author_name=author_name,
                author_email=author_email,
                message=subject,
                files_changed=len(numstat_lines),
                insertions=insertions,
                deletions=deletions,
                diff=diff_text,
                generated_files=generated_files,
            )
        )

    return commits


def collect_commits(repo_dir: str, author: str | None, since: str) -> list[CommitRecord]:
    fmt = f"{COMMIT_SEP}%H{FIELD_SEP}%ad{FIELD_SEP}%an{FIELD_SEP}%ae{FIELD_SEP}%s"
    args = ["log", f"--since={since}", "--no-merges", "--date=iso-strict", "--numstat", "-p", f"--format={fmt}"]
    if author:
        args.insert(1, f"--author={author}")
    raw = run_git(args, repo_dir)
    return parse_git_log(raw)


def build_system_prompt() -> str:
    return (
        "You are a senior engineer reviewing a single git commit. Assess its code "
        "quality and estimate the human effort to write it. Judge effort by the "
        "complexity and novelty of the logic, not raw line count — discount generated "
        f"files, lockfiles, and boilerplate. Use this rubric: {EFFORT_RUBRIC} "
        "Reason carefully before answering, then call the "
        f"{ANALYSIS_TOOL_NAME} tool with your structured assessment. quality_score is "
        "1-10 (10 = exemplary). quality_notes are short specific observations "
        "(readability, structure, naming, error handling, tests). effort_reasoning must "
        "explain what drove the estimate (e.g. 'net-new async logic in 2 files, rest is "
        "boilerplate'). risk_flags calls out concerns like missing tests, likely bugs, "
        "or code smells."
    )


def analyze_commit(client: Any, model: str, commit: CommitRecord) -> dict:
    user_content = (
        f"Commit: {commit.message}\n"
        f"Stats: +{commit.insertions}/-{commit.deletions}, {commit.files_changed} files\n"
        f"Generated/lockfiles touched: {commit.generated_files or 'none'}\n\n"
        f"Diff:\n{commit.diff or '(no diff content)'}"
    )

    last_error: Exception | None = None
    for _ in range(2):
        try:
            completion = client.chat.completions.create(
                model=model,
                max_tokens=4096,
                messages=[
                    {"role": "system", "content": build_system_prompt()},
                    {"role": "user", "content": user_content},
                ],
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": ANALYSIS_TOOL_NAME,
                            "description": "Return structured code quality and effort analysis for a commit.",
                            "parameters": ANALYSIS_INPUT_SCHEMA,
                        },
                    }
                ],
                tool_choice={"type": "function", "function": {"name": ANALYSIS_TOOL_NAME}},
            )
            choice = completion.choices[0]
            tool_calls = choice.message.tool_calls
            if tool_calls:
                try:
                    return json.loads(tool_calls[0].function.arguments)
                except json.JSONDecodeError as exc:
                    reason = choice.finish_reason
                    last_error = RuntimeError(
                        f"model returned invalid JSON (finish_reason={reason}): {exc}"
                    )
                    continue
            last_error = RuntimeError("Model did not return a tool call.")
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"Analysis failed for {commit.hash[:7]}: {last_error}")


def aggregate(results: list[dict]) -> dict:
    if not results:
        return {
            "commit_count": 0,
            "total_estimated_hours": 0,
            "average_quality": 0,
            "best_commit": None,
            "riskiest_commit": None,
        }

    total_hours = sum(r["analysis"]["estimated_hours"] for r in results)
    avg_quality = statistics.mean(r["analysis"]["quality_score"] for r in results)
    best = max(
        results,
        key=lambda r: (r["analysis"]["quality_score"], -len(r["analysis"]["risk_flags"])),
    )
    riskiest = max(
        results,
        key=lambda r: (len(r["analysis"]["risk_flags"]), -r["analysis"]["quality_score"]),
    )

    return {
        "commit_count": len(results),
        "total_estimated_hours": round(total_hours, 2),
        "average_quality": round(avg_quality, 2),
        "best_commit": best["hash"][:7],
        "riskiest_commit": riskiest["hash"][:7],
    }


def to_report_entry(commit: CommitRecord, analysis: dict) -> dict:
    return {
        "hash": commit.hash[:7],
        "message": commit.message,
        "date": commit.author_date,
        "files_changed": commit.files_changed,
        "insertions": commit.insertions,
        "deletions": commit.deletions,
        "quality_score": analysis["quality_score"],
        "quality_notes": analysis["quality_notes"],
        "estimated_hours": analysis["estimated_hours"],
        "effort_reasoning": analysis["effort_reasoning"],
        "risk_flags": analysis["risk_flags"],
    }


def print_report(entries: list[dict], summary: dict) -> None:
    if console:
        table = Table(title="Commit Analysis")
        for col in ["Hash", "Message", "Quality", "Est. Hours", "Risks"]:
            table.add_column(col)
        for e in entries:
            table.add_row(
                e["hash"],
                e["message"][:60],
                str(e["quality_score"]),
                str(e["estimated_hours"]),
                ", ".join(e["risk_flags"]) or "-",
            )
        console.print(table)
        console.print(
            f"\n[bold]Summary[/bold]: {summary['commit_count']} commits, "
            f"{summary['total_estimated_hours']}h estimated, "
            f"avg quality {summary['average_quality']}/10\n"
            f"Best: {summary['best_commit']}  Riskiest: {summary['riskiest_commit']}"
        )
    else:
        print("\n=== Commit Analysis ===")
        for e in entries:
            print(f"- {e['hash']} {e['message'][:60]}")
            print(
                f"    quality={e['quality_score']}/10  est_hours={e['estimated_hours']}"
                f"  risks={e['risk_flags'] or 'none'}"
            )
        print("\n=== Summary ===")
        print(
            f"{summary['commit_count']} commits, {summary['total_estimated_hours']}h "
            f"estimated, avg quality {summary['average_quality']}/10"
        )
        print(f"Best: {summary['best_commit']}  Riskiest: {summary['riskiest_commit']}")


def write_reports(entries: list[dict], summary: dict, out_dir: str) -> None:
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    (out_path / "report.json").write_text(
        json.dumps({"summary": summary, "commits": entries}, indent=2)
    )

    lines = [
        "# Commit Analysis Report",
        "",
        f"- Commits analyzed: {summary['commit_count']}",
        f"- Total estimated hours: {summary['total_estimated_hours']}",
        f"- Average quality: {summary['average_quality']}/10",
        f"- Best commit: `{summary['best_commit']}`",
        f"- Riskiest commit: `{summary['riskiest_commit']}`",
    ]
    if summary.get("skipped_commits"):
        lines.append(
            f"- Skipped (analysis failed after retry): {', '.join(summary['skipped_commits'])}"
        )
    lines += ["", "## Commits", ""]
    for e in entries:
        lines.append(f"### `{e['hash']}` — {e['message']}")
        lines.append(
            f"{e['date']} · +{e['insertions']}/-{e['deletions']} · {e['files_changed']} files"
        )
        lines.append(f"- **Quality**: {e['quality_score']}/10")
        for note in e["quality_notes"]:
            lines.append(f"  - {note}")
        lines.append(f"- **Estimated hours**: {e['estimated_hours']}")
        lines.append(f"  - {e['effort_reasoning']}")
        if e["risk_flags"]:
            lines.append(f"- **Risk flags**: {', '.join(e['risk_flags'])}")
        lines.append("")

    (out_path / "report.md").write_text("\n".join(lines))
    print(f"\nWrote {out_path / 'report.md'} and {out_path / 'report.json'}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Analyze a git author's commits from the past week for code quality and effort."
    )
    parser.add_argument("--repo", default=".", help="Repo URL or local path (default: '.')")
    parser.add_argument("--author", default=None, help="Author email (default: git config user.email)")
    parser.add_argument(
        "--all-authors",
        action="store_true",
        help="Skip author filtering entirely and analyze commits from everyone in the window "
        "(bypasses git config user.email resolution)",
    )
    parser.add_argument("--since", default="1 week ago", help="Git --since date expression")
    parser.add_argument("--model", default=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"))
    parser.add_argument("--out", default="./report", help="Output directory for report.md/report.json")
    parser.add_argument("--pull", action="store_true", help="git pull before analyzing a local repo")
    args = parser.parse_args()

    if not os.environ.get("DEEPSEEK_API_KEY"):
        raise SystemExit("DEEPSEEK_API_KEY is not set (env var or .env file).")

    from openai import OpenAI

    client = OpenAI(
        api_key=os.environ["DEEPSEEK_API_KEY"], base_url="https://api.deepseek.com"
    )

    repo_dir, is_temp_clone = resolve_repo_dir(args.repo, args.pull)
    try:
        author = resolve_author(repo_dir, args.author, args.all_authors)
        who = author if author else "all authors"
        print(f"Analyzing commits by {who} since '{args.since}' in {repo_dir} ...")

        commits = collect_commits(repo_dir, author, args.since)
        if not commits:
            print("No commits found for that author/window.")
            sys.exit(0)

        results = []
        skipped: list[str] = []
        for i, commit in enumerate(commits, 1):
            print(f"[{i}/{len(commits)}] Analyzing {commit.hash[:7]} — {commit.message[:60]}")
            try:
                analysis = analyze_commit(client, args.model, commit)
                results.append({"hash": commit.hash, "commit": commit, "analysis": analysis})
            except RuntimeError as exc:
                print(f"  Skipping {commit.hash[:7]}: {exc}")
                skipped.append(commit.hash[:7])

        if not results:
            print("\nNo commits could be analyzed (all failed) — see warnings above.")
            sys.exit(1)

        entries = [to_report_entry(r["commit"], r["analysis"]) for r in results]
        summary = aggregate(results)
        summary["skipped_commits"] = skipped

        print_report(entries, summary)
        if skipped:
            print(f"\n{len(skipped)} commit(s) skipped after repeated analysis failures: {', '.join(skipped)}")
        write_reports(entries, summary, args.out)
    finally:
        if is_temp_clone:
            shutil.rmtree(repo_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
