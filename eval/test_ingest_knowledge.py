"""Deterministic tests for scripts/ingest_claude_knowledge.py. No model is called.

Ensures:
* the working notes and the session log are excluded, and SYNC_EXCLUDE only adds
* an excluded file yields no note and no entries, and an old public copy is deleted
* a section with the private marker is dropped without a model call
* the claude program is called without tools, from an empty directory
* the choice between the API and the claude program follows SYNC_LLM and the key
* both ways share the parsing, the safety check and the cache
"""

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ingest_claude_knowledge.py"

STUB = r'''#!/usr/bin/env python3
"""Stand in for the claude program: records how it was called, prints a fixed reply."""
import json, os, sys
log = os.environ["STUB_LOG"]
prompt = sys.stdin.read()
with open(log, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                        "cwd_listing": os.listdir("."), "prompt": prompt}) + "\n")
body = prompt.split("--- SECTION START ---\n", 1)[1].split("\n--- SECTION END ---", 1)[0]
entries = ""
if "Extract entries: YES" in prompt and "FAILS" in body:
    entries = json.dumps([{"id": "Stub Failure", "symptom": "it FAILS", "cause": "a cause",
                           "fix": "a fix", "scope": "universal"}])
print("<note>\n" + body + "\n</note>\n<entries>\n" + entries + "\n</entries>")
'''


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """A private notes folder, a fake repository and a stub claude program."""
    notes = tmp_path / "private_notes"
    write(notes / "gotchas.md", "# Gotchas\n\n## First\nThe fit FAILS with ABORT. Fix: set KEY.\n\n## Second\nA plain remark.\n")
    write(notes / "pippin.md", "# Pippin\nA topic note.\n")
    write(notes / "active_work.md", "# Active work\nSECRETPLAN and who waits for whom. It FAILS.\n")
    write(notes / "sessions_log.md", "# Sessions\nSECRETPLAN again.\n")
    repo = tmp_path / "repo"
    write(repo / "knowledge" / "entries.yaml", yaml.safe_dump(
        [{"id": "curated", "symptom": "s", "cause": "c", "fix": "f", "scope": "universal",
          "status": "verified", "source": "hand"}], sort_keys=False))
    # Copies that an older run published.
    write(repo / "knowledge" / "notes" / "active_work.md", "old public copy\n")
    write(repo / "knowledge" / "notes" / "sessions_log.md", "old public copy\n")
    stub = write(tmp_path / "bin" / "claude", STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "stub_calls.jsonl"
    env = {
        "SNANA_KNOWLEDGE_DIR": str(notes),
        "SNANA_SKILL_FILES": str(tmp_path / "no_such_skill" / "SKILL.md"),
        "SYNC_REPO_ROOT": str(repo),
        "SYNC_CACHE_DIR": str(tmp_path / "cache"),
        "SYNC_SCRUB_TERMS": str(write(tmp_path / "scrub.txt", "blockedword\n")),
        "SYNC_CLAUDE_BIN": str(stub),
        "SYNC_LLM": "claude-cli",
        "SYNC_RETRY_WAIT": "0",
        "STUB_LOG": str(log),
    }
    for k in ("SYNC_EXCLUDE", "SYNC_RULES", "SYNC_MODEL", "SYNC_CACHE_MODELS", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return {"notes": notes, "repo": repo, "log": log, "tmp": tmp_path}


def load():
    """Import the script afresh, so that it reads the environment of this test."""
    spec = importlib.util.spec_from_file_location("ingest_claude_knowledge_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(monkeypatch, *argv):
    mod = load()
    monkeypatch.setattr(sys, "argv", ["ingest_claude_knowledge.py", *argv])
    return mod, mod.main()


def calls(sandbox):
    if not sandbox["log"].exists():
        return []
    return [json.loads(line) for line in sandbox["log"].read_text().splitlines()]


# ----------------------------------------------------------------- exclusion list


def test_working_notes_and_session_log_are_always_excluded(sandbox):
    mod = load()
    assert mod.ALWAYS_EXCLUDED == ("active_work.md", "sessions_log.md")
    assert mod.is_excluded("active_work.md") and mod.is_excluded("sessions_log.md")
    assert mod.is_excluded("Active_Work.md")
    assert not mod.is_excluded("gotchas.md")
    assert [n for n, _ in mod.source_files()] == ["gotchas", "pippin"]


def test_sync_exclude_adds_and_cannot_remove(sandbox, monkeypatch):
    monkeypatch.setenv("SYNC_EXCLUDE", "pippin, extra_file.md:third")
    mod = load()
    assert mod.excluded_names() == {
        "active_work.md", "sessions_log.md", "pippin.md", "extra_file.md", "third.md"}
    assert [n for n, _ in mod.source_files()] == ["gotchas"]
    # No value of the setting takes the two fixed names away.
    for value in ("", "none", "!active_work.md", "-sessions_log.md"):
        monkeypatch.setenv("SYNC_EXCLUDE", value)
        assert {"active_work.md", "sessions_log.md"} <= load().excluded_names()


def test_excluded_files_give_no_note_no_entries_and_old_copies_go(sandbox, monkeypatch):
    mod, status = run(monkeypatch)
    assert status == 0
    notes_out = sandbox["repo"] / "knowledge" / "notes"
    assert sorted(p.name for p in notes_out.glob("*.md")) == ["gotchas.md", "pippin.md"]
    entries = yaml.safe_load((sandbox["repo"] / "knowledge" / "entries.yaml").read_text())
    assert [e["id"] for e in entries] == ["curated", "stub-failure"]
    assert entries[1]["source"].startswith("snana-knowledge/gotchas.md")
    assert entries[1]["status"] == "unverified"
    # Nothing of the excluded files reached the model or the outputs.
    sent = "".join(c["prompt"] for c in calls(sandbox))
    assert "SECRETPLAN" not in sent and "active_work" not in sent
    everything = "".join(p.read_text() for p in (sandbox["repo"] / "knowledge").rglob("*") if p.is_file())
    assert "SECRETPLAN" not in everything and "old public copy" not in everything


def test_dry_run_lists_no_excluded_file_and_changes_nothing(sandbox, monkeypatch, capsys):
    _, status = run(monkeypatch, "--dry-run")
    out = capsys.readouterr().out
    assert status == 0 and "active_work" not in out and "sessions_log" not in out
    assert "2 files excluded by rule" in out
    assert calls(sandbox) == []
    assert (sandbox["repo"] / "knowledge" / "notes" / "active_work.md").exists()


def test_private_marker_drops_the_section_without_a_call(sandbox, monkeypatch):
    with open(sandbox["notes"] / "pippin.md", "a") as f:
        f.write("\n## Mixed\n<!-- sync: private -->\nA lesson next to MARKEDPRIVATE material.\n")
    run(monkeypatch)
    assert "MARKEDPRIVATE" not in "".join(c["prompt"] for c in calls(sandbox))
    text = (sandbox["repo"] / "knowledge" / "notes" / "pippin.md").read_text()
    assert "MARKEDPRIVATE" not in text and "A topic note." in text


def test_private_rules_file(sandbox, monkeypatch, capsys):
    with open(sandbox["notes"] / "pippin.md", "a") as f:
        f.write("\n## Front desk build fails\nInternal tooling.\n"
                "\n## A lesson\nVerified in a run of PROJECTX. It FAILS.\n"
                "\n## Mixed\nA lesson and the budget of PROJECTX: DROPWORD.\n"
                "\n## Leak\nThis names RULEBLOCKED.\n")
    write(sandbox["notes"] / "Plans.md", "# Plans\nEXCLUDEDBYRULE.\n")
    write(sandbox["notes"] / "sync_rules.txt",
          "# private rules\nexclude-file: plans.md\ndrop-heading: front desk\n"
          "drop-text: dropword\nreplace: \\bPROJECTX\\b => a private analysis\nblock: ruleblocked\n")
    mod, status = run(monkeypatch)
    assert status == 0
    sent = "".join(c["prompt"] for c in calls(sandbox))
    for word in ("EXCLUDEDBYRULE", "Internal tooling", "DROPWORD"):
        assert word not in sent
    out_dir = sandbox["repo"] / "knowledge" / "notes"
    assert not (out_dir / "plans.md").exists() and not (out_dir / "sync_rules.md").exists()
    text = (out_dir / "pippin.md").read_text()
    assert "Verified in a run of a private analysis." in text
    assert "PROJECTX" not in text and "RULEBLOCKED" not in text
    out = capsys.readouterr().out
    assert "Sections dropped as private (marker or rule in the notes folder): 2" in out
    assert "Sections withheld by the safety check: 1" in out
    # The summary is public: it counts the file named by a private rule, without its name.
    assert "`active_work.md`, `sessions_log.md` and 1 more named by private settings (3 present" in out
    assert "plans" not in out.lower()


def test_replacement_rule_reaches_the_entries(sandbox, monkeypatch):
    with open(sandbox["notes"] / "gotchas.md", "a") as f:
        f.write("\n## Third\nIt FAILS in PROJECTX.\n")
    write(sandbox["notes"] / "sync_rules.txt", "replace: \\bFAILS\\b => stops\n")
    run(monkeypatch)
    entries = yaml.safe_load((sandbox["repo"] / "knowledge" / "entries.yaml").read_text())
    assert [e["symptom"] for e in entries if e["id"].startswith("stub")] == ["it stops", "it stops"]


@pytest.mark.parametrize("bad", ["drop-heading: (unclosed", "replace: no arrow", "unknown-kind: x", "no colon here"])
def test_broken_rule_stops_the_run_before_any_call(sandbox, monkeypatch, capsys, bad):
    write(sandbox["notes"] / "sync_rules.txt", bad + "\n")
    with pytest.raises(SystemExit) as stop:
        run(monkeypatch)
    assert "sync_rules.txt line 1" in str(stop.value) and bad not in str(stop.value)
    assert calls(sandbox) == []
    assert (sandbox["repo"] / "knowledge" / "notes" / "active_work.md").exists()


# ----------------------------------------------------------------- the claude program


def test_claude_program_runs_without_tools_from_an_empty_directory(sandbox, monkeypatch):
    mod, _ = run(monkeypatch)
    made = calls(sandbox)
    assert len(made) == 4  # two sections of each of the two files
    for c in made:
        argv = c["argv"]
        assert argv[0] == "-p"
        assert argv[argv.index("--tools") + 1] == ""
        assert "--safe-mode" in argv and "--strict-mcp-config" in argv
        assert "--no-session-persistence" in argv
        assert argv[argv.index("--system-prompt") + 1] == mod.SYSTEM_PROMPT
        assert argv[argv.index("--model") + 1] == mod.MODEL
        assert argv[argv.index("--output-format") + 1] == "text"
        assert c["cwd_listing"] == []
        assert not Path(c["cwd"]).exists()  # the temporary directory is gone
        assert Path(c["cwd"]).resolve() != sandbox["repo"].resolve()


def test_second_run_uses_the_cache(sandbox, monkeypatch):
    run(monkeypatch)
    first = len(calls(sandbox))
    run(monkeypatch)
    assert len(calls(sandbox)) == first
    # Only a changed section costs a call.
    with open(sandbox["notes"] / "pippin.md", "a") as f:
        f.write("\n## New\nOne more remark.\n")
    run(monkeypatch)
    assert len(calls(sandbox)) == first + 1


def test_cache_of_another_model_is_accepted_when_named(sandbox, monkeypatch):
    run(monkeypatch)
    first = len(calls(sandbox))
    old_model = load().MODEL
    monkeypatch.setenv("SYNC_MODEL", "some-other-model")
    monkeypatch.setenv("SYNC_CACHE_MODELS", old_model)
    run(monkeypatch)
    assert len(calls(sandbox)) == first
    monkeypatch.delenv("SYNC_CACHE_MODELS")
    run(monkeypatch)
    assert len(calls(sandbox)) == 2 * first
    assert calls(sandbox)[-1]["argv"][calls(sandbox)[-1]["argv"].index("--model") + 1] == "some-other-model"


def test_safety_check_applies_to_the_claude_program_too(sandbox, monkeypatch, capsys):
    with open(sandbox["notes"] / "pippin.md", "a") as f:
        f.write("\n## Leak\nThis names blockedword.\n\n## Mail\nWrite to someone@example.org.\n")
    run(monkeypatch)
    text = (sandbox["repo"] / "knowledge" / "notes" / "pippin.md").read_text()
    assert "blockedword" not in text and "example.org" not in text
    out = capsys.readouterr().out
    assert "Sections withheld by the safety check: 2" in out
    assert "blockedword" not in out  # the report never echoes a term


def test_failing_program_leaves_the_section_out(sandbox, monkeypatch, capsys):
    bad = write(sandbox["tmp"] / "bin" / "claude_bad", "#!/bin/sh\nexit 7\n")
    bad.chmod(bad.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("SYNC_CLAUDE_BIN", str(bad))
    _, status = run(monkeypatch)
    assert status == 0
    assert "Sections that failed (left out, retried next run): 4" in capsys.readouterr().out
    assert not list((sandbox["repo"] / "knowledge" / "notes").glob("*.md"))


def test_missing_program_is_an_error_before_any_change(sandbox, monkeypatch):
    monkeypatch.setenv("SYNC_CLAUDE_BIN", str(sandbox["tmp"] / "bin" / "not_there"))
    _, status = run(monkeypatch)
    assert status == 2
    assert (sandbox["repo"] / "knowledge" / "notes" / "active_work.md").exists()


# ----------------------------------------------------------------- choice of the way


def test_llm_choice(sandbox, monkeypatch):
    assert load().llm_mode() == "claude-cli"
    monkeypatch.setenv("SYNC_LLM", "api")
    assert load().llm_mode() == "api"
    monkeypatch.setenv("SYNC_LLM", "something-else")
    with pytest.raises(SystemExit):
        load().llm_mode()
    # Unset: the program when no key is in the environment.
    monkeypatch.delenv("SYNC_LLM")
    assert load().llm_mode() == "claude-cli"
    # Unset with a key: the API, but only where the package is installed.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    has_package = importlib.util.find_spec("anthropic") is not None
    assert load().llm_mode() == ("api" if has_package else "claude-cli")


def test_api_way_shares_parsing_and_cache(sandbox, monkeypatch):
    monkeypatch.setenv("SYNC_LLM", "api")
    mod = load()
    asked = []

    def fake_api(user):
        asked.append(user)
        return '<note>\nclean\n</note>\n<entries>\n[{"id": "x", "symptom": "s", "cause": "c", "fix": "f", "scope": "delta"}]\n</entries>'

    monkeypatch.setattr(mod, "ask_api", fake_api)
    monkeypatch.setattr(sys, "argv", ["ingest_claude_knowledge.py"])
    assert mod.main() == 0
    assert len(asked) == 4 and calls(sandbox) == []
    assert mod.main() == 0 and len(asked) == 4  # cached
    # The cache made through the API serves the claude program as well.
    monkeypatch.setenv("SYNC_LLM", "claude-cli")
    run(monkeypatch)
    assert calls(sandbox) == []


def test_parse_reply(sandbox):
    mod = load()
    reply = '<note>\n# T\ntext\n</note>\n<entries>\n```json\n[{"id": "a"}, 3]\n```\n</entries>'
    assert mod.parse_reply(reply, True) == {"note": "# T\ntext", "entries": [{"id": "a"}]}
    assert mod.parse_reply(reply, False) == {"note": "# T\ntext", "entries": []}
    assert mod.parse_reply("<note></note><entries></entries>", True) == {"note": "", "entries": []}
    with pytest.raises(ValueError):
        mod.parse_reply("no blocks here", True)
