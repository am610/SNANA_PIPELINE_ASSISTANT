#!/bin/bash
# Periodic job (scrontab, every 10 days) or by hand at the end of a session, on any
# machine: ingest the maintainer's Claude Code SNANA knowledge into this repo and
# open or update ONE pull request for review.
# Nothing is ever pushed to main; the maintainer merges the pull request by hand.
#
# Settings (environment, all optional):
#   REPO          clone to work in        (default: the clone containing this script)
#   SYNC_PYTHON   python with pyyaml (and anthropic for the API way); default: the
#                 .venv of the clone when it exists, else python3 or python on PATH
#   SYNC_LLM      api | claude-cli        (default: api when a key is set, else claude-cli)
#   SYNC_ENV      settings file, sourced when readable. The API way needs it (or the
#                 environment) to give ANTHROPIC_API_KEY; the claude-cli way needs no
#                 key and uses the login of the claude program. May also set
#                 SYNC_MODEL, SYNC_CACHE_MODELS, SYNC_EXCLUDE. Mode 600.
#   SNANA_KNOWLEDGE_DIR  notes folder     (default: ~/.claude/snana-knowledge)
set -eo pipefail

# The whole run is one function, so bash has read it all before the checkout below
# can swap this file for the copy on main.
main() {
REPO=${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}
SYNC_ENV=${SYNC_ENV:-$HOME/.config/snana-assistant/sync.env}
LOGDIR=${SYNC_CACHE_DIR:-$HOME/.cache/snana-assistant-sync}/logs
BRANCH=auto/snana-knowledge-sync
STAMP=$(date +%Y%m%d_%H%M%S)
REPORT=$LOGDIR/report_$STAMP.md
mkdir -p "$LOGDIR"
exec > >(tee -a "$LOGDIR/run_$STAMP.log") 2>&1
echo "== auto_knowledge_pr.sh start $(date)  repo=$REPO"

# Drop logs older than 120 days.
find "$LOGDIR" -maxdepth 1 -type f -mtime +120 -delete 2>/dev/null || true

if [ -r "$SYNC_ENV" ]; then set -a; . "$SYNC_ENV"; set +a; fi

# Python: the setting, else the .venv of the clone, else whatever PATH offers.
if [ -z "$SYNC_PYTHON" ]; then
    if [ -x "$REPO/.venv/bin/python" ]; then
        SYNC_PYTHON=$REPO/.venv/bin/python
    else
        SYNC_PYTHON=$(command -v python3 || command -v python || true)
    fi
fi
[ -n "$SYNC_PYTHON" ] && [ -x "$SYNC_PYTHON" ] || { echo "ERROR: python not found: ${SYNC_PYTHON:-none on PATH} (set SYNC_PYTHON)"; exit 2; }
export PYTHONNOUSERSITE=1
unset PYTHONPATH
"$SYNC_PYTHON" -c "import yaml" 2>/dev/null || { echo "ERROR: $SYNC_PYTHON has no pyyaml (set SYNC_PYTHON)"; exit 2; }

# Which way to ask the model. The key is required only for the API way.
case "${SYNC_LLM:-}" in
    api|claude-cli) ;;
    "") if [ -n "${ANTHROPIC_API_KEY:-}" ] && "$SYNC_PYTHON" -c "import anthropic" 2>/dev/null; then SYNC_LLM=api; else SYNC_LLM=claude-cli; fi ;;
    *) echo "ERROR: SYNC_LLM must be api or claude-cli, not $SYNC_LLM"; exit 2 ;;
esac
export SYNC_LLM
if [ "$SYNC_LLM" = api ]; then
    [ -n "${ANTHROPIC_API_KEY:-}" ] || { echo "ERROR: SYNC_LLM=api needs ANTHROPIC_API_KEY (in $SYNC_ENV or the environment)"; exit 2; }
else
    command -v "${SYNC_CLAUDE_BIN:-claude}" >/dev/null || { echo "ERROR: program not found: ${SYNC_CLAUDE_BIN:-claude} (install and log in, or use SYNC_LLM=api)"; exit 2; }
fi
echo "python=$SYNC_PYTHON  llm=$SYNC_LLM"

# Bring the notes up to date first when their folder is a git checkout. A failed
# pull (no network, local edits) is reported and the run goes on with what is there.
NOTES=${SNANA_KNOWLEDGE_DIR:-$HOME/.claude/snana-knowledge}
if [ -d "$NOTES" ] && git -C "$NOTES" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git -C "$NOTES" pull -q --ff-only || echo "WARNING: git pull of the notes failed; using the local copy."
fi

cd "$REPO"
if [ -n "$(git status --porcelain)" ]; then
    echo "ERROR: $REPO has uncommitted changes; refusing to touch it."
    git status --short
    exit 3
fi
START_REF=$(git rev-parse --abbrev-ref HEAD)
# On exit return to the starting branch; if that is main, fast forward it so the
# installed Claude Code skill (symlinked into this clone) picks up merged changes.
finish() {
    git checkout -q "$START_REF" 2>/dev/null || true
    [ "$START_REF" = main ] && git merge -q --ff-only origin/main 2>/dev/null || true
}
trap finish EXIT

git fetch -q origin
git checkout -q -B "$BRANCH" origin/main

"$SYNC_PYTHON" scripts/ingest_claude_knowledge.py --report "$REPORT"
"$SYNC_PYTHON" scripts/sync_package_data.py
"$SYNC_PYTHON" scripts/sync_agent_skill.py

# The knowledge base must still load.
PYTHONPATH=src "$SYNC_PYTHON" -c "from snana_assistant.knowledge import KnowledgeBase as K; print(len(K.load('knowledge/entries.yaml').entries), 'entries load OK')"

git add -A knowledge src/snana_assistant/data skill integrations
if git diff --cached --quiet; then
    echo "No changes relative to origin/main; nothing to propose."
    exit 0
fi
git commit -q -m "Auto sync: SNANA knowledge from Claude Code notes ($(date +%Y-%m-%d))"
git push -q -f origin "$BRANCH"

BODY=$LOGDIR/pr_body_$STAMP.md
{
    echo "Automated sync of the maintainer's Claude Code SNANA notes (\`scripts/auto_knowledge_pr.sh\`, run $(date +%Y-%m-%d))."
    echo
    echo "The branch is rebuilt from \`main\` on every run, so this pull request always shows the current state."
    echo
    echo "### Summary"
    cat "$REPORT"
    echo
    echo "### Never published"
    echo "The working notes and the session log (\`active_work.md\`, \`sessions_log.md\`) are excluded by a rule in \`scripts/ingest_claude_knowledge.py\`; a section that holds the marker \`<!-- sync: private -->\` or meets a rule of the private rules file in the notes folder is dropped as well."
    echo
    echo "### Review before merging (this repository is public)"
    echo "* Skim \`knowledge/notes/\` for unpublished results, private names, or anything you do not want public."
    echo "* New entries in \`knowledge/entries.yaml\` are \`status: unverified\`; promote with \`snana-assistant promote <id>\`."
    echo "* If this conflicts with the weekly ingest pull request, merge that one first; the next run rebuilds this one."
} > "$BODY"

if [ -n "$(gh pr list --head "$BRANCH" --state open --json number --jq '.[0].number')" ]; then
    gh pr edit "$BRANCH" --body-file "$BODY"
    echo "Updated existing pull request."
else
    gh pr create --base main --head "$BRANCH" \
        --title "Auto sync: SNANA knowledge from Claude Code notes" --body-file "$BODY"
fi
echo "== done $(date)"
}
main "$@"; exit $?
