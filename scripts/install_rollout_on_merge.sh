#!/usr/bin/env bash
#
# install_rollout_on_merge.sh — make merging a template change DEPLOY it.
#
# Merging deploys nothing here: the 30 bootstrapped projects hold plain file
# copies, and scripts/rollout_cursor_hooks.py is a command someone has to
# remember. Three times in twelve days (2026-11-19, -20, -24) a hook fix sat on
# master while every checkout ran the version it replaced. Nothing noticed,
# because nothing was watching.
#
# This installs a post-merge hook in THIS repository, so a pull or merge that
# actually changes templates/ runs the rollout at once. It is deliberately
# narrow: default branch only, template changes only, never fails the merge.
#
# Usage:
#   scripts/install_rollout_on_merge.sh [--root ~/code] [--dry-run] [--uninstall]
#
# --dry-run installs a hook that REPORTS what is behind instead of writing, for
# anyone who wants the warning without the unattended write.
#
# Logs to ~/.arango-shared-memory/rollout.log.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOOK_DIR="$(cd "$REPO_ROOT" && git rev-parse --git-path hooks)"
case "$HOOK_DIR" in /*) ;; *) HOOK_DIR="$REPO_ROOT/$HOOK_DIR";; esac
HOOK="$HOOK_DIR/post-merge"
MARKER="# managed by arango-shared-memory scripts/install_rollout_on_merge.sh"

ROOT="$HOME/code"
MODE="--apply"
UNINSTALL=0

while [ $# -gt 0 ]; do
  case "$1" in
    --root)      ROOT="${2:-}"; shift 2;;
    --dry-run)   MODE="--check"; shift;;
    --uninstall) UNINSTALL=1; shift;;
    -h|--help)   sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0;;
    *) echo "error: unknown argument: $1" >&2; exit 1;;
  esac
done

if [ "$UNINSTALL" = 1 ]; then
  if [ -f "$HOOK" ] && grep -qF "$MARKER" "$HOOK"; then
    rm -f "$HOOK"; echo "removed $HOOK"
  else
    echo "nothing to remove (no hook of ours at $HOOK)"
  fi
  exit 0
fi

# Never clobber someone else's hook silently. Ours is replaced in place.
if [ -f "$HOOK" ] && ! grep -qF "$MARKER" "$HOOK"; then
  BACKUP="$HOOK.pre-shared-memory.$(date +%Y%m%d_%H%M%S)"
  cp -p "$HOOK" "$BACKUP"
  echo "existing post-merge hook backed up to $BACKUP" >&2
fi

mkdir -p "$HOOK_DIR"
cat > "$HOOK" <<HOOKBODY
#!/usr/bin/env bash
$MARKER
#
# Runs the rollout when a merge actually changed what gets rolled out. Exits 0
# on every path: a deploy step that can fail a merge is worse than a stale copy.

LOG="\$HOME/.arango-shared-memory/rollout.log"
mkdir -p "\$(dirname "\$LOG")" 2>/dev/null || exit 0
say() { printf '%s %s\n' "\$(date -u +%Y-%m-%dT%H:%M:%SZ)" "\$1" >> "\$LOG"; }

REPO="$REPO_ROOT"
ROOT="$ROOT"
MODE="$MODE"

# Default branch only. A feature branch's templates must never reach 30 projects.
BRANCH=\$(git -C "\$REPO" rev-parse --abbrev-ref HEAD 2>/dev/null) || exit 0
DEFAULT=\$(git -C "\$REPO" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null \\
          | sed 's#^origin/##')
[ -n "\$DEFAULT" ] || DEFAULT=master
[ "\$BRANCH" = "\$DEFAULT" ] || exit 0

# Only when this merge touched what the rollout ships. ORIG_HEAD is set by merge;
# without it we cannot tell what changed, so we do nothing rather than guess.
git -C "\$REPO" rev-parse --verify -q ORIG_HEAD >/dev/null 2>&1 || exit 0
CHANGED=\$(git -C "\$REPO" diff --name-only ORIG_HEAD HEAD 2>/dev/null \\
          | grep -E '^(templates/|scripts/rollout_cursor_hooks\.py\$)' || true)
[ -n "\$CHANGED" ] || exit 0

say "post-merge: \$BRANCH \$(git -C "\$REPO" rev-parse --short ORIG_HEAD)..\$(git -C "\$REPO" rev-parse --short HEAD) touched the templates; running \$MODE"
OUT=\$(python3 "\$REPO/scripts/rollout_cursor_hooks.py" --root "\$ROOT" \$MODE 2>&1)
printf '%s\n' "\$OUT" >> "\$LOG"
printf '%s\n' "\$OUT" | tail -1
exit 0
HOOKBODY

chmod +x "$HOOK"
echo "installed $HOOK"
echo "  mode:      $MODE  (--dry-run installs --check instead)"
echo "  scan root: $ROOT"
echo "  log:       $HOME/.arango-shared-memory/rollout.log"
echo "  removes with: scripts/install_rollout_on_merge.sh --uninstall"
