#!/usr/bin/env python3
"""Ingest the maintainer's Claude Code SNANA knowledge into this repository.

Sources (private, on the maintainer's machine):
  * every ``*.md`` file in ``$SNANA_KNOWLEDGE_DIR`` (default ``~/.claude/snana-knowledge``)
  * the Claude Code skill files listed in ``$SNANA_SKILL_FILES`` (colon separated;
    default: the ``snana`` and ``pipeline-debug`` skills in ``~/.claude-pro/skills``,
    or in ``~/.claude/skills`` when the first folder does not hold them)

Outputs (public, committed through a reviewed pull request):
  * ``knowledge/notes/<name>.md``: a cleaned copy of every source file, which
    ``search_gotchas`` falls back to when the user has no local notes folder.
  * ``knowledge/entries.yaml``: failure modes found in ``gotchas.md`` and the
    ``pipeline-debug`` skill, added as ``status: unverified`` entries whose
    ``source`` starts with ``snana-knowledge/``.

Each source file is split into sections at ``#``/``##``/``###`` headings. Every
section is sent once to an LLM, which removes private material (personal names
from private correspondence, absolute paths, credentials, career or
administrative content) and, for failure mode files, extracts entries. Results
are cached by section hash in ``$SYNC_CACHE_DIR`` (default
``~/.cache/snana-assistant-sync``), outside the repository, so an unchanged
section never costs a second call. The outputs are rebuilt in full on every
run, so edits and deletions in the sources carry through.

A deterministic check runs on every cleaned section afterwards: absolute site
paths are shortened, and any remaining secret-like string, email address or
term from the private block list (``~/.config/snana-assistant/scrub_terms.txt``,
one term per line) causes that section to be withheld and reported.

Never published: ``active_work.md`` and ``sessions_log.md`` (working notes and the
session log) are excluded by a rule in this script, and ``$SYNC_EXCLUDE`` (comma or
colon separated file names) can only add to that list. An excluded file gets no note
and no entries, and a copy left under ``knowledge/notes/`` by an older run is deleted.
A section that holds the marker ``<!-- sync: private -->`` is dropped in the same way,
without a model call.

Private rules: the file ``$SYNC_RULES`` (default ``sync_rules.txt`` in the knowledge
folder, so that it travels with the notes and is never ingested itself) holds one rule
per line; ``#`` starts a comment:
  ``exclude-file: name.md``       one more file that is never read
  ``drop-heading: REGEX``         drop a section whose heading line matches
  ``drop-text: REGEX``            drop a section whose text matches anywhere
  ``replace: REGEX => TEXT``      rewrite the cleaned note and the entries
  ``block: TERM``                 one more term for the safety check
Matching ignores case. Dropped sections cost no model call. A line that cannot be
read stops the run, so that a broken rule never lets a section through.

Two ways to ask the model, chosen with ``$SYNC_LLM``:
  * ``api``: the ``anthropic`` Python package with ``ANTHROPIC_API_KEY``.
  * ``claude-cli``: the ``claude`` program in print mode, which uses the login of that
    program, so no key file is needed. It runs without tools and from an empty
    temporary directory.
  * unset: ``api`` when a key is in the environment and the package is installed,
    else ``claude-cli``.
Both ways share the system prompt, the parsing, the safety check and the cache.

Usage::

    python scripts/ingest_claude_knowledge.py --dry-run     # list changed sections, no LLM calls
    python scripts/ingest_claude_knowledge.py --report r.md # full run
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

import yaml

# SYNC_REPO_ROOT lets the tests, or a run from another checkout, write somewhere else.
REPO_ROOT = Path(os.environ.get("SYNC_REPO_ROOT") or Path(__file__).resolve().parents[1]).expanduser()
NOTES_DIR = REPO_ROOT / "knowledge" / "notes"
ENTRIES_PATH = REPO_ROOT / "knowledge" / "entries.yaml"
GENERATED_SOURCE_PREFIX = "snana-knowledge/"
PROMPT_VERSION = "1"  # bump to invalidate the cache when the prompt changes

HOME = Path.home()
KNOWLEDGE_DIR = Path(os.environ.get("SNANA_KNOWLEDGE_DIR", HOME / ".claude" / "snana-knowledge")).expanduser()
# The skills live in ~/.claude-pro/skills on Perlmutter and in ~/.claude/skills on Delta.
_SKILLS_ROOT = next(
    (r for r in (HOME / ".claude-pro" / "skills", HOME / ".claude" / "skills") if (r / "snana" / "SKILL.md").is_file()),
    HOME / ".claude-pro" / "skills",
)
DEFAULT_SKILLS = [
    _SKILLS_ROOT / "snana" / "SKILL.md",
    _SKILLS_ROOT / "pipeline-debug" / "SKILL.md",
]
CACHE_DIR = Path(os.environ.get("SYNC_CACHE_DIR", HOME / ".cache" / "snana-assistant-sync")).expanduser()
SCRUB_TERMS_FILE = Path(
    os.environ.get("SYNC_SCRUB_TERMS", HOME / ".config" / "snana-assistant" / "scrub_terms.txt")
).expanduser()
MODEL = os.environ.get("SYNC_MODEL", "claude-sonnet-5-5")
# Cached results made with these other models are accepted too (comma separated), so a
# change of model does not pay again for sections that are already done.
CACHE_MODELS = [m.strip() for m in os.environ.get("SYNC_CACHE_MODELS", "").split(",") if m.strip()]
LLM_CHOICE = os.environ.get("SYNC_LLM", "").strip().lower()
CLAUDE_BIN = os.environ.get("SYNC_CLAUDE_BIN", "claude")
CLI_TIMEOUT = int(os.environ.get("SYNC_CLI_TIMEOUT", "600"))
RETRY_WAIT = float(os.environ.get("SYNC_RETRY_WAIT", "5"))

# Files that never leave the private notes folder. SYNC_EXCLUDE adds names; nothing
# removes these two short of editing this line.
ALWAYS_EXCLUDED = ("active_work.md", "sessions_log.md")
PRIVATE_MARKER_RE = re.compile(r"<!--\s*sync:\s*private\s*-->", re.I)
RULES_FILE = Path(os.environ.get("SYNC_RULES") or KNOWLEDGE_DIR / "sync_rules.txt").expanduser()
RULE_KINDS = ("exclude-file", "drop-heading", "drop-text", "replace", "block")

# Files whose sections may yield entries.yaml failure modes (by output note name).
ENTRY_SOURCES = {"gotchas", "skill_pipeline-debug"}

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(api[_-]?key|token|password)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}"),
]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
EMAIL_ALLOW = {"git@github.com", "noreply@anthropic.com"}
# NERSC roots, then NCSA Delta roots (/projects/, /work/hdd/, /work/nvme/, /u/).
SITE_PATH_RE = re.compile(
    r"(?<![\w$])/(?:global|pscratch|tmp/claude|projects/|work/(?:hdd|nvme)/|u/)[^\s`'\")\]>,;]*"
)

SYSTEM_PROMPT = """You prepare private research notes for publication in a PUBLIC open source repository
(an SNANA/Pippin pipeline diagnosis assistant). You receive one section of a markdown notes file.

Rewrite it so that it keeps all reusable technical knowledge (SNANA/Pippin/Slurm behaviour, error
messages, causes, fixes, configuration keys, commands, verified numbers and lessons) and removes:
- names of people mentioned as private contacts or collaborators (for example "X said", "meeting
  with X", "X will measure"); write "a collaborator" instead. Published literature citations such as
  "Bailey+2022", "Mitra+2025 (M25)", "Scaramella+22" and the public SNANA author credit ("Kessler") may stay.
- the maintainer's own name, user names, emails, account or allocation ids, ticket numbers, job ids,
  process ids, credentials or anything that looks like a key.
- absolute filesystem paths: replace with an environment variable or a short placeholder such as
  `<user area>/PIPPIN_EUCLID_DDF/...`, keeping only the informative tail.
- career, job search, grant, funding, personal motivation, embargo or approval logistics,
  administrative or disciplinary matters, and opinions about named people.
- internal instructions to an AI assistant about the maintainer's personal preferences.
If nothing technical remains, return an empty note.

Keep the original markdown heading and structure where possible. Do not invent facts, numbers or
fixes; only shorten or rephrase what is there.

Reply with exactly these two blocks and nothing else:
<note>
...cleaned markdown, or empty...
</note>
<entries>
...JSON array or empty...
</entries>

Fill <entries> ONLY if asked to extract entries AND the section describes a concrete failure mode with
an observable symptom, a cause and a fix. Write a JSON array (valid JSON, strings escaped), one object
per distinct failure mode, with exactly these keys:
  "id": short-kebab-case-id
  "symptom": what the user observes (exact error text where given)
  "cause": root cause as stated in the notes
  "fix": the concrete fix or workaround as stated in the notes
  "scope": "universal" | "slurm" | "perlmutter" | "delta"
The entries must obey the same removal rules as the note."""


# --------------------------------------------------------------------------- sources


_rules = None


def load_rules() -> dict:
    """Read the private rules file once. Any line that cannot be read stops the run."""
    global _rules
    if _rules is not None:
        return _rules
    rules: dict = {k: [] for k in RULE_KINDS}
    if RULES_FILE.is_file():
        for n, line in enumerate(RULES_FILE.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            kind, sep, value = line.partition(":")
            kind, value = kind.strip().lower(), value.strip()
            try:
                if not sep or kind not in RULE_KINDS or not value:
                    raise ValueError("unknown kind or empty rule")
                if kind in ("drop-heading", "drop-text"):
                    rules[kind].append(re.compile(value, re.I))
                elif kind == "replace":
                    pattern, arrow, text = value.partition("=>")
                    if not arrow or not pattern.strip():
                        raise ValueError("replace needs 'REGEX => TEXT'")
                    rules[kind].append((re.compile(pattern.strip(), re.I), text.strip()))
                else:
                    rules[kind].append(value)
            except (ValueError, re.error) as exc:  # never echo the rule itself
                raise SystemExit(f"ERROR: {RULES_FILE.name} line {n}: {type(exc).__name__}; fix the rule and run again")
    _rules = rules
    return rules


def excluded_names() -> set[str]:
    """Lower case file names that are never read, the two fixed ones always among them."""
    names = {n.lower() for n in ALWAYS_EXCLUDED}
    more = re.split(r"[,:\s]+", os.environ.get("SYNC_EXCLUDE", "")) + load_rules()["exclude-file"]
    for raw in more:
        raw = raw.strip().lower()
        if raw:
            names.add(raw if raw.endswith(".md") else raw + ".md")
    return names


def is_private_section(text: str) -> bool:
    """True for a section that carries the marker or meets a drop rule."""
    if PRIVATE_MARKER_RE.search(text):
        return True
    rules = load_rules()
    heading = text.lstrip().splitlines()[0] if text.strip() else ""
    return any(r.search(heading) for r in rules["drop-heading"]) or any(r.search(text) for r in rules["drop-text"])


def apply_replacements(text: str) -> str:
    for pattern, new in load_rules()["replace"]:
        text = pattern.sub(new, text)
    return text


def is_excluded(filename: str) -> bool:
    return Path(filename).name.lower() in excluded_names()


def source_files() -> list[tuple[str, Path]]:
    """Return (note_name, path) pairs in a stable order, without the excluded files."""
    out: list[tuple[str, Path]] = []
    if KNOWLEDGE_DIR.is_dir():
        for p in sorted(KNOWLEDGE_DIR.glob("*.md")):
            if is_excluded(p.name):
                continue
            out.append((p.stem, p))
    else:
        print(f"WARNING: knowledge dir not found: {KNOWLEDGE_DIR}", file=sys.stderr)
    env_skills = os.environ.get("SNANA_SKILL_FILES")
    skills = [Path(s).expanduser() for s in env_skills.split(":") if s] if env_skills else DEFAULT_SKILLS
    for p in skills:
        if p.is_file():
            out.append((f"skill_{p.parent.name}", p))
        else:
            print(f"WARNING: skill file not found: {p}", file=sys.stderr)
    return out


HEADING_RE = re.compile(r"^#{1,3} ")


def split_sections(text: str) -> list[str]:
    """Split markdown at level 1 to 3 headings, never inside a fenced code block."""
    sections: list[list[str]] = [[]]
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and HEADING_RE.match(line) and sections[-1]:
            sections.append([])
        sections[-1].append(line)
    return ["\n".join(s).strip("\n") for s in sections if "\n".join(s).strip()]


def section_key(name: str, text: str, want_entries: bool, model: str | None = None) -> str:
    h = hashlib.sha256()
    h.update(f"{PROMPT_VERSION}|{model or MODEL}|{want_entries}|".encode())
    h.update(text.encode())
    return h.hexdigest()


def cached_key(cache: dict, name: str, text: str, want_entries: bool) -> str:
    """Key of a cached result for this section (any accepted model), else the key to fill."""
    own = section_key(name, text, want_entries)
    for model in [MODEL] + CACHE_MODELS:
        k = section_key(name, text, want_entries, model)
        if k in cache:
            return k
    return own


# --------------------------------------------------------------------------- cache


def load_cache() -> dict:
    f = CACHE_DIR / "cache.json"
    if f.exists():
        return json.loads(f.read_text())
    return {}


def save_cache(cache: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_DIR / "cache.json.tmp"
    tmp.write_text(json.dumps(cache, indent=1))
    tmp.replace(CACHE_DIR / "cache.json")


# --------------------------------------------------------------------------- LLM


_client = None


def client():
    global _client
    if _client is None:
        import anthropic

        _client = anthropic.Anthropic()
    return _client


def llm_mode() -> str:
    """Return "api" or "claude-cli" from $SYNC_LLM, or pick one when it is unset."""
    if LLM_CHOICE in ("api", "claude-cli"):
        return LLM_CHOICE
    if LLM_CHOICE:
        raise SystemExit(f"ERROR: SYNC_LLM must be 'api' or 'claude-cli', not {LLM_CHOICE!r}")
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            import anthropic  # noqa: F401

            return "api"
        except ImportError:
            pass
    return "claude-cli"


def ask_api(user: str) -> str:
    resp = client().messages.create(
        model=MODEL,
        max_tokens=8000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user}],
    )
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


def cli_command() -> list[str]:
    """The print mode call: one answer, no tools, no customizations, nothing saved."""
    return [
        CLAUDE_BIN,
        "-p",
        "--safe-mode",  # no CLAUDE.md, memory, skills, hooks or plugins of the user
        "--tools", "",  # no built in tools
        "--strict-mcp-config",  # no MCP servers either
        "--disable-slash-commands",
        "--no-session-persistence",
        "--system-prompt", SYSTEM_PROMPT,
        "--model", MODEL,
        "--output-format", "text",
    ]


def ask_cli(user: str) -> str:
    # An empty directory of its own, so that no project instruction file is read.
    with tempfile.TemporaryDirectory(prefix="snana-sync-") as empty:
        proc = subprocess.run(
            cli_command(), input=user, cwd=empty, capture_output=True, text=True, timeout=CLI_TIMEOUT
        )
    if proc.returncode != 0:
        raise RuntimeError(f"claude exited with status {proc.returncode}")
    return proc.stdout


def parse_reply(out: str, want_entries: bool) -> dict:
    note = re.search(r"<note>(.*?)</note>", out, re.S)
    ents = re.search(r"<entries>(.*?)</entries>", out, re.S)
    if note is None:
        raise ValueError("reply has no <note> block")
    entries = []
    if want_entries and ents and ents.group(1).strip():
        raw = ents.group(1).strip()
        raw = re.sub(r"^```(?:json|yaml)?\s*|\s*```$", "", raw)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = yaml.safe_load(raw)  # entries cached before the JSON prompt
        if isinstance(parsed, dict):
            parsed = [parsed]
        entries = [e for e in (parsed or []) if isinstance(e, dict)]
    return {"note": note.group(1).strip(), "entries": entries}


def call_llm(name: str, text: str, want_entries: bool) -> dict:
    task = "Extract entries: YES" if want_entries else "Extract entries: NO (leave <entries> empty)"
    user = f"File: {name}.md\n{task}\n\n--- SECTION START ---\n{text}\n--- SECTION END ---"
    ask = ask_api if llm_mode() == "api" else ask_cli
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            return parse_reply(ask(user), want_entries)
        except Exception as exc:  # network, rate limit, parse error
            last_err = exc
            time.sleep(RETRY_WAIT * (attempt + 1))
    raise RuntimeError(f"LLM failed for a section of {name}: {last_err}")


# --------------------------------------------------------------------------- safety check


def load_scrub_terms() -> list[str]:
    terms = ["ayanmitr"] + list(load_rules()["block"])
    if SCRUB_TERMS_FILE.exists():
        for line in SCRUB_TERMS_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                terms.append(line)
    return terms


def shorten_paths(text: str) -> str:
    def repl(m: re.Match) -> str:
        tail = m.group(0).rstrip("/").split("/")[-1]
        return f"<site path>/{tail}" if tail else "<site path>"

    return SITE_PATH_RE.sub(repl, text)


def safety_problems(text: str, terms: list[str]) -> list[str]:
    problems = []
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            problems.append("secret-like string")
            break
    for em in EMAIL_RE.findall(text):
        if em.lower() not in EMAIL_ALLOW:
            problems.append("email address")
            break
    for t in terms:
        if re.search(rf"(?i)(?<![A-Za-z]){re.escape(t)}(?![A-Za-z])", text):
            problems.append("blocked term")  # never echo the term itself
            break
    return problems


def clean_value(v) -> str:
    return apply_replacements(shorten_paths(str(v if v is not None else ""))).strip()


# --------------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="List sections that need an LLM call; change nothing.")
    ap.add_argument("--max-calls", type=int, default=600, help="Abort before calling the LLM more than this.")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--report", type=Path, help="Write a summary (counts only, no content) to this file.")
    args = ap.parse_args()

    files = source_files()
    if not files:
        print("ERROR: no source files found", file=sys.stderr)
        return 2

    cache = load_cache()
    terms = load_scrub_terms()
    mode = llm_mode()
    skipped = sorted(p.name for p in KNOWLEDGE_DIR.glob("*.md") if is_excluded(p.name)) if KNOWLEDGE_DIR.is_dir() else []
    marked = 0
    plan: list[tuple[str, int, str, bool, str]] = []  # (name, idx, text, want_entries, key)
    for name, path in files:
        want = name in ENTRY_SOURCES
        for i, sec in enumerate(split_sections(path.read_text(encoding="utf-8", errors="replace"))):
            if is_private_section(sec):
                marked += 1
                continue
            plan.append((name, i, sec, want, cached_key(cache, name, sec, want)))

    todo = [p for p in plan if p[4] not in cache]
    print(
        f"{len(files)} source files, {len(plan)} sections, {len(todo)} need an LLM call "
        f"(model {MODEL}, through {mode}); {len(skipped)} files excluded by rule, "
        f"{marked} sections dropped as private (marker or rule)."
    )
    if args.dry_run:
        for name, i, sec, _, _ in todo:
            print(f"  {name}.md section {i}: {len(sec)} chars")
        return 0
    if len(todo) > args.max_calls:
        print(f"ERROR: {len(todo)} calls exceeds --max-calls {args.max_calls}", file=sys.stderr)
        return 3
    if todo and mode == "claude-cli" and shutil.which(CLAUDE_BIN) is None:
        print(f"ERROR: program not found: {CLAUDE_BIN} (set SYNC_CLAUDE_BIN, or SYNC_LLM=api)", file=sys.stderr)
        return 2

    failures: list[str] = []
    if todo:
        today = date.today().isoformat()
        with cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(call_llm, n, s, w): (n, i, k) for n, i, s, w, k in todo}
            for done, fut in enumerate(cf.as_completed(futs), 1):
                n, i, k = futs[fut]
                try:
                    res = fut.result()
                    res["first_seen"] = today
                    cache[k] = res
                except Exception as exc:
                    failures.append(f"{n}.md section {i}: {type(exc).__name__}")
                if done % 20 == 0:
                    save_cache(cache)
                    print(f"  {done}/{len(todo)} sections processed")
        save_cache(cache)

    # Rebuild notes.
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    withheld: list[str] = []
    new_entries: list[dict] = []
    written = set()
    for name, path in files:
        parts = []
        for pname, i, _, _, k in (p for p in plan if p[0] == name):
            res = cache.get(k)
            if res is None:
                continue  # failed this run; reported above
            note = apply_replacements(shorten_paths(res.get("note", "")))
            probs = safety_problems(note, terms)
            if probs:
                withheld.append(f"{name}.md section {i} note: {', '.join(probs)}")
            elif note:
                parts.append(note)
            for e in res.get("entries", []):
                ent = {f: clean_value(e.get(f)) for f in ("id", "symptom", "cause", "fix", "scope")}
                if not (ent["id"] and ent["symptom"] and ent["fix"]):
                    continue
                if safety_problems(" ".join(ent.values()), terms):
                    withheld.append(f"{name}.md section {i} entry: failed safety check")
                    continue
                ent["id"] = re.sub(r"[^a-z0-9-]+", "-", ent["id"].lower()).strip("-")
                if ent["scope"] not in ("universal", "slurm", "perlmutter", "delta"):
                    ent["scope"] = "universal"
                ent["status"] = "unverified"
                ent["source"] = f"{GENERATED_SOURCE_PREFIX}{name}.md (auto ingested {res.get('first_seen', '')})"
                new_entries.append(ent)
        if not parts:
            continue
        header = (
            f"<!-- Auto generated by scripts/ingest_claude_knowledge.py from the maintainer's\n"
            f"     private notes ({name}.md). Do not edit by hand: changes are overwritten. -->\n\n"
        )
        (NOTES_DIR / f"{name}.md").write_text(header + "\n\n".join(parts) + "\n")
        written.add(f"{name}.md")
    # Everything not written in this run goes, which also removes a copy of an
    # excluded file that an older run left behind.
    for old in NOTES_DIR.glob("*.md"):
        if old.name not in written or is_excluded(old.name):
            old.unlink()

    # Rebuild generated entries, keeping hand curated ones and any that were promoted to verified.
    existing = yaml.safe_load(ENTRIES_PATH.read_text()) or []
    kept = [e for e in existing if not str(e.get("source", "")).startswith(GENERATED_SOURCE_PREFIX)
            or e.get("status") == "verified"]
    taken = {e["id"] for e in kept}
    added = 0
    for ent in new_entries:
        base, n = ent["id"], 2
        while ent["id"] in taken:
            ent["id"] = f"{base}-{n}"
            n += 1
        taken.add(ent["id"])
        kept.append(ent)
        added += 1
    with open(ENTRIES_PATH, "w") as f:
        # Same settings as KnowledgeBase.promote and knowledge/sync_new_issues.py, so
        # hand curated entries round trip byte for byte and diffs stay small.
        yaml.safe_dump(kept, f, sort_keys=False, default_flow_style=False)

    summary = [
        f"* Source files: {len(files)}; sections: {len(plan)}; new LLM calls this run: {len(todo)} (model `{MODEL}`, through `{mode}`)",
        # The summary goes into a public pull request: name only the two fixed files.
        f"* Files excluded by rule (never published): {', '.join(f'`{n}`' for n in ALWAYS_EXCLUDED)}"
        f" and {sum(1 for n in skipped if n.lower() not in ALWAYS_EXCLUDED)} more named by private settings"
        f" ({len(skipped)} present in the notes folder)",
        f"* Sections dropped as private (marker or rule in the notes folder): {marked}",
        f"* Notes files written: {len(written)}",
        f"* Auto ingested unverified entries: {added}",
        f"* Sections withheld by the safety check: {len(withheld)}",
        f"* Sections that failed (left out, retried next run): {len(failures)}",
    ]
    detail = [f"  * {w}" for w in withheld] + [f"  * {x}" for x in failures]
    text = "\n".join(summary + (["", "Withheld or failed:"] + detail if detail else [])) + "\n"
    print(text)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
