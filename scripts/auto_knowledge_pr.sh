#!/bin/bash
# Periodic job (scrontab, every 10 days): ingest the maintainer's Claude Code SNANA
# knowledge into this repo and open or update ONE pull request for review.
# Nothing is ever pushed to main; the maintainer merges the pull request by hand.
#
# Settings (environment, all optional):
#   REPO          clone to work in        (default: the clone containing this script)
#   SYNC_PYTHON   python with anthropic + pyyaml
#   SYNC_ENV      file with ANTHROPIC_API_KEY (and optionally SYNC_MODEL), mode 600
set -eo pipefail

REPO=${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}
SYNC_PYTHON=${SYNC_PYTHON:-/pscratch/sd/a/ayanmitr/SNANA_PIPELINE_ASSISTANT/.venv/bin/python}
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

[ -x "$SYNC_PYTHON" ] || { echo "ERROR: python not found: $SYNC_PYTHON"; exit 2; }
[ -r "$SYNC_ENV" ] || { echo "ERROR: missing $SYNC_ENV (needs ANTHROPIC_API_KEY)"; exit 2; }
set -a; . "$SYNC_ENV"; set +a
export PYTHONNOUSERSITE=1
unset PYTHONPATH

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
