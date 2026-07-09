# Commit Analysis Script

Single-file CLI for **Task 2** of the InstantQR PRD: pulls one author's commits from the last week, scores each for code quality, estimates the hours it took to write (with auditable reasoning, not a lines-of-code guess), and writes a report.

## Run it

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in DEEPSEEK_API_KEY

python analyze_commits.py --repo /path/to/repo-or-git-url \
  --author you@example.com \
  --since "1 week ago" \
  --out ./report
```

Get a `DEEPSEEK_API_KEY` from the [DeepSeek platform](https://platform.deepseek.com/api_keys). The script talks to it via the OpenAI-compatible `chat.completions` API (`base_url=https://api.deepseek.com`), so `openai` is the only LLM dependency (see [requirements.txt](requirements.txt)).

| Flag | Default | Notes |
|---|---|---|
| `--repo` | `.` | Local path, or an `http(s)://`/`git@` URL (cloned to a temp dir automatically, cleaned up when the run finishes) |
| `--author` | `git config user.email` | Resolved from the target repo, not your shell env |
| `--all-authors` | off | Skip author filtering entirely — analyze commits from everyone in the window, bypassing `git config user.email` resolution |
| `--since` | `1 week ago` | Any `git --since` date expression |
| `--model` | `deepseek-chat` | Override via `DEEPSEEK_MODEL` env or this flag |
| `--out` | `./report` | Directory for `report.md` + `report.json` |
| `--pull` | off | Only pulls a **local** repo, and only if you pass this flag — the script never mutates your working tree by surprise |

### About `--author` / SSH clones

If you clone over SSH (`git@github.com:you/repo.git`), commits in that repo were often authored under whatever email GitHub attached at commit time (a work email, a `noreply` GitHub address, a bot identity) — which frequently **isn't** the email in your local `git config user.email`. When that happens, the default author filter silently matches zero commits (it looks like "no commits found" even though the repo has plenty). Two ways around it:

- Pass the exact email the commits were made under: `--author "12345+you@users.noreply.github.com"` (check with `git log --format='%ae'` in the repo).
- Or skip author filtering altogether with `--all-authors` — analyzes everyone's commits in the time window, which is usually what you want when auditing a repo you don't have commit history alignment with locally.

If git can't find *any* `user.email` at all (rare), the script now warns and falls back to `--all-authors` behavior automatically instead of crashing.

## How it works (PRD §4.3–§4.5)

1. `git log --author=... --since=... --numstat -p --no-merges` collects hash, message, timestamp, per-file stats, and the diff for every matching commit ([`collect_commits`](analyze_commits.py)).
2. Lockfiles and vendored/generated files (`package-lock.json`, `yarn.lock`, `*.min.js`, `dist/`, etc. — see `LOCKFILE_PATTERNS`) are still counted in the stats but their diff **body** is stripped and replaced with a one-line note before it ever reaches the model. This is the PRD's "discount auto-generated/vendored files" requirement — it stops a huge lockfile diff from making a commit look artificially large.
3. Each commit is sent to DeepSeek with a system prompt containing a calibration rubric (`EFFORT_RUBRIC`: trivial 0.1–0.3h → large refactor 4–10h) and forced structured output via function-calling (`tool_choice` pinned to `return_commit_analysis`), so the response is always valid JSON — never prose to regex out.
4. The model must return `quality_score`, `quality_notes`, `estimated_hours`, **`effort_reasoning`** (the auditable "why" behind the number — this is what stops the estimate from being a black box), and `risk_flags`.
5. Results are aggregated (`aggregate`): total estimated hours, average quality, best commit (highest quality, fewest risk flags), riskiest commit (most risk flags).
6. Output goes to the terminal (a `rich` table if installed, plain text otherwise) and to `report.md` + `report.json` in `--out`.

## Examples

**Yes — a local repository is not just supported, it's the default** (`--repo` defaults to `.`). Run the script from inside any local git repo, or point `--repo` at one elsewhere on disk:

```bash
# Current directory, your own commits from the last week
python analyze_commits.py

# A specific local path
python analyze_commits.py --repo ~/code/some-project --since "1 week ago"

# Local repo, but skip author filtering (see the SSH note above)
python analyze_commits.py --repo ~/code/some-project --all-authors

# A remote repo — SSH or HTTPS, cloned to a temp dir automatically
python analyze_commits.py --repo git@github.com:you/some-project.git --all-authors
python analyze_commits.py --repo https://github.com/you/some-project.git --author you@example.com

# Custom window + output location
python analyze_commits.py --repo . --since "2026-07-01" --out ./last-sprint-report

# Pull the latest commits first (local repos only, opt-in)
python analyze_commits.py --repo ~/code/some-project --pull --all-authors
```

## Showcasing it

Run it against a real repo with real recent history — your own `Food App` repo (once it's a git repo) or any project you've committed to this week works fine:

```bash
python analyze_commits.py --repo . --since "1 week ago" --all-authors
```

On camera, narrate:
- The terminal summary table as it prints (quality score + estimated hours per commit).
- Open `report.md` and point at one commit's `effort_reasoning` line — that's the "not lines÷rate" prompt engineering the PRD calls out as the key judging criterion for this task.
- If a lockfile or generated file was touched in the window, point out that its diff was omitted (visible in `report.json`'s absence of a huge diff-driven estimate) to show the discount rule working.
