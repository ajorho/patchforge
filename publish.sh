#!/usr/bin/env bash
# Publish this tree as a new GitHub repository.
#
#   bash publish.sh                     # private repo named patchforge
#   VISIBILITY=public bash publish.sh   # only when you mean it
#   REPO_NAME=patchforge-lab bash publish.sh
#
# It refuses to run if a secret-bearing file is present, sets the commit identity to
# your GitHub noreply address, creates the repo and pushes main.
set -euo pipefail

REPO_NAME="${REPO_NAME:-patchforge}"
VISIBILITY="${VISIBILITY:-private}"
DESCRIPTION="Centralised Linux patch management with a package repository and cache plane"
TOPICS="patch-management,linux,apt-rpm,self-hosted,fastapi,docker,devops,security"

die() { printf '!! %s\n' "$*" >&2; exit 1; }

command -v git >/dev/null 2>&1 || die "git is required"

if ! command -v gh >/dev/null 2>&1; then
  cat <<'MSG'
!! gh (GitHub CLI) is required to create the repository.

   Debian / Ubuntu:
     sudo apt-get install -y curl gnupg
     sudo curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
       -o /usr/share/keyrings/githubcli-archive-keyring.gpg
     echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] \
https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list
     sudo apt-get update && sudo apt-get install -y gh

   macOS:  brew install gh
   Windows: winget install --id GitHub.cli
MSG
  exit 1
fi

# --- safety: never publish secrets or runtime data --------------------------
forbidden=$(find . -maxdepth 2 \( -name ".env" -o -name "*.db" -o -name "*.db-wal" \
  -o -name ".dev-secret" -o -name "*.pem" -o -name "*.key" \) -not -path "./.git/*" | head -5)
if [ -n "$forbidden" ]; then
  printf '!! refusing to publish, these files exist:\n%s\n' "$forbidden"
  printf '   remove or gitignore them first\n'
  exit 1
fi

# --- auth ------------------------------------------------------------------
if ! gh auth status >/dev/null 2>&1; then
  gh auth login --hostname github.com --git-protocol https --web < /dev/null
fi

# Pushing anything under .github/workflows/ needs the `workflow` scope, which the
# default gh login does not request. Without this check the push is rejected
# server-side *after* everything else succeeded, which reads like a permissions bug.
if [ -f .github/workflows/ci.yml ]; then
  if ! gh auth status 2>&1 | grep -q "workflow"; then
    cat <<'MSG'
!! the GitHub token lacks the "workflow" scope.
   GitHub refuses to let a token create or update .github/workflows/* without it.

   Fix, then re-run this script:
     gh auth refresh -h github.com -s workflow
MSG
    exit 1
  fi
fi
gh auth setup-git          # a plain `git push` fails later without this

ID=$(gh api user --jq .id)
LOGIN=$(gh api user --jq .login)
printf '==> publishing as %s (id %s)\n' "$LOGIN" "$ID"

# --- repo ------------------------------------------------------------------
if [ ! -d .git ]; then
  git init -b main >/dev/null
fi
git config user.email "${ID}+${LOGIN}@users.noreply.github.com"
git config user.name "$LOGIN"

git add -A
if git diff --cached --quiet; then
  echo "==> nothing new to commit"
else
  git commit -q -m "feat: initial release (API 0.1.0, agent 0.2.4)"
  echo "==> committed"
fi

if git remote get-url origin >/dev/null 2>&1; then
  echo "==> origin already configured: $(git remote get-url origin)"
  git push -u origin main
else
  gh repo create "$REPO_NAME" "--$VISIBILITY" --source=. --remote=origin --push \
    --description "$DESCRIPTION"
fi

gh repo edit "$LOGIN/$REPO_NAME" --add-topic "$TOPICS" >/dev/null 2>&1 || true

# --- verify the remote, not the local tree ---------------------------------
echo
gh repo view "$LOGIN/$REPO_NAME" --json name,visibility,defaultBranchRef,url \
  --jq '"repo: \(.name)\nvisibility: \(.visibility)\ndefault branch: \(.defaultBranchRef.name)\nurl: \(.url)"'

echo
echo "Tracked files:" "$(git ls-files | wc -l)"
git ls-files | grep -E "(^|/)(\.env|.*\.db|.*\.pem|.*\.key)$" && die "secret file tracked!" || true
echo "==> done"
