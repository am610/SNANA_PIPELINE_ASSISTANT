"""End to end test of scripts/auto_knowledge_pr.sh against a throwaway copy of this
repository, a local bare remote, and stand ins for the claude and gh programs.
No model is called and nothing leaves the temporary directory.

Ensures:
* the run needs no key file and no fixed Python path
* the notes folder is pulled first when it is a git checkout
* only the sync branch is pushed; main on the remote stays as it was
* the working notes and the session log never reach the pushed branch
* the API way without a key stops before anything is changed
"""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BRANCH = "auto/snana-knowledge-sync"

CLAUDE_STUB = r'''#!/usr/bin/env python3
import sys
prompt = sys.stdin.read()
body = prompt.split("--- SECTION START ---\n", 1)[1].split("\n--- SECTION END ---", 1)[0]
print("<note>\n" + body + "\n</note>\n<entries>\n</entries>")
'''

GH_STUB = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["GH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
'''


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def world(tmp_path, monkeypatch):
    if shutil.which("git") is None or not (REPO / ".git").exists():
        pytest.skip("needs git and a git checkout of the repository")
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    executable(bin_dir / "claude", CLAUDE_STUB)
    executable(bin_dir / "gh", GH_STUB)
    env = {
        "HOME": str(home),
        "PATH": os.pathsep.join([str(bin_dir), str(Path(sys.executable).parent), os.environ["PATH"]]),
        "GH_LOG": str(tmp_path / "gh.jsonl"),
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.org",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.org",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        "SNANA_SKILL_FILES": str(tmp_path / "no_such_skill" / "SKILL.md"),
    }
    for k in ("REPO", "SYNC_PYTHON", "SYNC_ENV", "SYNC_LLM", "SYNC_MODEL", "SYNC_EXCLUDE", "SYNC_CACHE_DIR",
              "SYNC_CACHE_MODELS", "SYNC_RULES", "SYNC_CLAUDE_BIN", "SYNC_REPO_ROOT", "SYNC_SCRUB_TERMS", "ANTHROPIC_API_KEY",
              "SNANA_KNOWLEDGE_DIR", "PYTHONPATH"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    # A copy of the working tree as the main branch of a local remote.
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / "clone"
    work.mkdir()
    for rel in git(REPO, "ls-files").splitlines() + ["eval/test_auto_knowledge_pr.py", "eval/test_ingest_knowledge.py"]:
        src = REPO / rel
        if src.is_file() and not rel.startswith("knowledge/notes/"):
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, work / rel)
    git(work, "init", "-q", "-b", "main")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "main")
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "-u", "origin", "main")

    # The private notes as a git checkout that is one commit behind its remote.
    notes_origin = tmp_path / "notes_origin"
    notes_origin.mkdir()
    git(notes_origin, "init", "-q", "-b", "main")
    (notes_origin / "pippin.md").write_text("# Pippin\nAn old lesson.\n")
    (notes_origin / "active_work.md").write_text("# Active work\nSECRETPLAN.\n")
    (notes_origin / "sessions_log.md").write_text("# Sessions\nSECRETPLAN.\n")
    git(notes_origin, "add", "-A")
    git(notes_origin, "commit", "-q", "-m", "one")
    notes = home / ".claude" / "snana-knowledge"
    notes.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", str(notes_origin), str(notes)], check=True)
    (notes_origin / "pippin.md").write_text("# Pippin\nAn old lesson.\n\n## New\nA FRESHLESSON from another machine.\n")
    git(notes_origin, "commit", "-q", "-am", "two")
    return {"work": work, "origin": origin, "tmp": tmp_path, "main": git(origin, "rev-parse", "main")}


def run_script(world, **extra):
    env = dict(os.environ, **extra)
    return subprocess.run(["bash", str(world["work"] / "scripts" / "auto_knowledge_pr.sh")],
                          env=env, capture_output=True, text=True, timeout=300)


def test_run_without_key_pushes_only_the_sync_branch(world):
    proc = run_script(world)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "llm=claude-cli" in proc.stdout
    # main on the remote is untouched; the sync branch sits on top of it.
    assert git(world["origin"], "rev-parse", "main") == world["main"]
    assert git(world["origin"], "for-each-ref", "--format=%(refname:short)") .split() == [BRANCH, "main"]
    assert git(world["origin"], "rev-parse", f"{BRANCH}~1") == world["main"]
    files = git(world["origin"], "ls-tree", "-r", "--name-only", BRANCH).splitlines()
    assert "knowledge/notes/pippin.md" in files
    assert "src/snana_assistant/data/notes/pippin.md" in files
    assert not [f for f in files if "active_work" in f or "sessions_log" in f]
    # The pulled lesson is in; the excluded files are not, anywhere in the change.
    assert "FRESHLESSON" in git(world["origin"], "show", f"{BRANCH}:knowledge/notes/pippin.md")
    assert "SECRETPLAN" not in git(world["origin"], "show", BRANCH)
    # The clone is back on its starting branch, and one pull request was asked for.
    assert git(world["work"], "rev-parse", "--abbrev-ref", "HEAD") == "main"
    gh_calls = [json.loads(line) for line in Path(os.environ["GH_LOG"]).read_text().splitlines()]
    assert [c[:2] for c in gh_calls] == [["pr", "list"], ["pr", "create"]]
    body = Path(gh_calls[1][gh_calls[1].index("--body-file") + 1]).read_text()
    assert "active_work.md" in body and "excluded by a rule" in body


def test_api_way_without_key_stops_before_any_change(world):
    proc = run_script(world, SYNC_LLM="api")
    assert proc.returncode == 2
    assert "needs ANTHROPIC_API_KEY" in proc.stdout + proc.stderr
    assert git(world["origin"], "for-each-ref", "--format=%(refname:short)").split() == ["main"]
    assert not Path(os.environ["GH_LOG"]).exists()


def test_unknown_way_is_refused(world):
    proc = run_script(world, SYNC_LLM="other")
    assert proc.returncode == 2 and "SYNC_LLM must be" in proc.stdout + proc.stderr
