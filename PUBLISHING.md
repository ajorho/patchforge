# Publishing this repository to GitHub

A step-by-step runbook. Three paths — pick one:

| Path | Needs | Time | Best for |
|---|---|---|---|
| **A. Web upload** | only a browser | 5 min | publishing once, no tooling |
| **B. `publish.sh`** | `git` + `gh` | 3 min | the recommended path; repeatable |
| **C. Plain git + token** | `git` + a personal access token | 5 min | when `gh` cannot be installed |

All three produce the same repository. Path B is recommended because it sets the commit
identity correctly, verifies the remote afterwards, and can be re-run to push later changes.

---

## 0. What you are uploading

| | |
|---|---|
| Files | **70** (well under GitHub's 100-file web-upload limit) |
| Size | about **190 KB** compressed |
| Archive | `patchforge-repo.tar.gz` — checksum shipped as `patchforge-repo.tar.gz.sha256` |
| Contents | README, LICENSE, CHANGELOG, CONTRIBUTING, SECURITY, TESTING, `publish.sh`, `.github/workflows/ci.yml`, `docs/` (10 files), `agent/`, `deploy/`, `scripts/`, `server/`, `ui/`, `docker-compose.yml` |
| Excluded | `.env`, `*.db`, `data/`, `.venv/`, `__pycache__`, any `.pem`/`.key` — the archive is safe to publish as-is |

Get the archive one of two ways:

- from this chat: click the file card for `patchforge-repo.tar.gz` to download it
- on the PatchForge host: `/opt/hermes/workspace/patchforge-repo.tar.gz`

Verify before you start:

```bash
# Linux / macOS — compare with the value printed next to the archive
sha256sum -c patchforge-repo.tar.gz.sha256
# Windows PowerShell
Get-FileHash patchforge-repo.tar.gz -Algorithm SHA256
```

If you only have the archive, `sha256sum patchforge-repo.tar.gz` and compare the value with the
one shown beside the download.

Extract it:

```bash
tar xzf patchforge-repo.tar.gz     # creates ./patchforge/
```

On Windows 10/11, `tar` exists in PowerShell. Alternatively right-click → *Extract All*.

---

## Path A — GitHub web UI (no terminal)

### A1. Create the empty repository

1. Sign in at <https://github.com>.
2. Top-right **`+`** → **New repository**.
3. **Repository name**: `patchforge`
4. **Description**: `Centralised Linux patch management with a package repository and cache plane`
5. **Visibility**: `Private` (switch to public later, deliberately)
6. Leave **Add a README file**, **Add .gitignore** and **Choose a license** **unchecked** — the
   repository already contains all three, and letting GitHub create them causes a conflict on
   the first upload.
7. Click **Create repository**.

You land on an empty repository page that shows *"Quick setup — if you've done this kind of thing
before"*.

### A2. Upload the files

1. On that page click the link **uploading an existing file**
   (or go to `https://github.com/<you>/patchforge/upload/main`).
2. Open the extracted `patchforge` folder in your file manager.
3. Select **everything inside it** (`Ctrl+A` / `Cmd+A`) — the *contents*, not the folder itself.
   Uploading the folder puts everything under `patchforge/` and the README stops rendering on the
   repository home page.
4. Drag the selection into the browser drop zone that says **Drag files here to add them to your
   repository**.
5. Wait for the file list to finish filling. You should see about 70 entries.
6. Commit message: `feat: initial release (API 0.1.0, agent 0.2.4)`
7. Click **Commit changes**.

The repository now shows the rendered README.

### A3. Check the three hidden paths (browsers often skip them)

Some operating systems hide dot-files from drag-and-drop. On the repository page confirm these
exist; if any is missing, create it with **Add file → Create new file** and paste the content
(the archive has the exact text at the same path):

| Path | Note |
|---|---|
| `.gitignore` | type `.gitignore` as the filename |
| `.env.example` | type `.env.example` as the filename |
| `.github/workflows/ci.yml` | typing the slashes creates the folders; this is what makes CI run |

Without `.gitignore` the repository is fine but future local commits may add secrets or databases.
Without `ci.yml` nothing breaks — the **Actions** tab just stays empty.

### A4. Done — go to [After publishing](#after-publishing)

---

## Path B — `publish.sh` (recommended)

### B1. Install the two tools

| OS | Command |
|---|---|
| Windows | `winget install --id Git.Git -e` then `winget install --id GitHub.cli -e`, then open a **new** terminal |
| macOS | `brew install git gh` |
| Ubuntu / Debian | see the block below |

```bash
sudo apt-get install -y curl gnupg
sudo curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
  -o /usr/share/keyrings/githubcli-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] \
https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list
sudo apt-get update && sudo apt-get install -y gh
```

Check both answered:

```bash
git --version
gh --version
```

### B2. Run it

```bash
tar xzf patchforge-repo.tar.gz
cd patchforge
bash publish.sh
```

What happens, in order:

1. **Safety check** — aborts if the tree contains `.env`, `*.db`, `*.pem`, `*.key`
   (extract a fresh copy if you hit this; do not publish your live server directory).
2. **Auth** — if you are not signed in to `gh`, it prints a **one-time code** and opens
   <https://github.com/login/device>. Paste the code, approve, return to the terminal.
3. `gh auth setup-git` — installs the credential helper. Skipping this is why a plain `git push`
   later fails with *"could not read Username for 'https://github.com'"*.
4. **Identity** — sets commit author to `<id>+<login>@users.noreply.github.com`, so your real
   email never appears in public history.
5. **Commit** — `git init -b main`, stage everything, one commit.
6. **Create + push** — `gh repo create patchforge --private --source=. --remote=origin --push`,
   then adds the topics.
7. **Verify** — prints the remote's name, visibility and default branch, then counts tracked
   files and fails if a secret-looking file slipped in.

Expected tail of the output:

```
==> publishing as <login> (id 1234567)
==> committed
✓ Created repository <login>/patchforge on GitHub
repo: patchforge
visibility: PRIVATE
default branch: main
url: https://github.com/<login>/patchforge

Tracked files: 70
==> done
```

### B3. Make it public (only when you mean it)

```bash
VISIBILITY=public bash publish.sh
```

Different name? `REPO_NAME=patchforge-lab bash publish.sh`.

---

## Path C — plain git with a personal access token

Use this when `gh` is blocked by policy.

### C1. Create a fine-grained token

1. <https://github.com/settings/tokens?type=beta> → **Generate new token**
2. Token name: `patchforge-push`, Expiration: 30 days
3. **Repository access**: *All repositories* (or *Only select repositories* once the repo exists)
4. **Permissions** → *Repository permissions*:
   - **Contents**: Read and write
   - **Metadata**: Read-only (selected automatically)
5. **Generate token** and copy it — it is shown once.

### C2. Push

```bash
tar xzf patchforge-repo.tar.gz
cd patchforge

git init -b main
git config user.name  "Your Name"
git config user.email "<id>+<login>@users.noreply.github.com"   # Settings → Emails shows this address
git add -A
git commit -m "feat: initial release (API 0.1.0, agent 0.2.4)"
git remote add origin https://github.com/<login>/patchforge.git
git push -u origin main
```

Create the empty repository on github.com first (Path A1, without any initialised files).
When git asks for a **password**, paste the **token**, not your account password. Do not put the
token in the remote URL — it would be stored in `.git/config` in plain text.

Revoke the token at the same settings page once the push is done, or set a 30-day expiry and let
it lapse.

---

## After publishing

### Verify

| Check | Where |
|---|---|
| README renders with the architecture diagram | repository home page |
| 70 files, `docs/` has 10 entries | file listing |
| `.github/workflows/ci.yml` present, **Actions** tab shows a green `ci` run | Actions |
| Description + topics visible in the sidebar | ⚙ next to *About* |
| No `.env` or `*.db` in the file list | file listing — this is the one to check twice |

### Tag the release

1. Repository → **Releases** → **Draft a new release**
2. **Choose a tag** → type `v0.1.0` → *Create new tag on publish*
3. Title: `v0.1.0 — initial release`
4. Description: copy the `0.1.0` section of `CHANGELOG.md`
5. **Publish release**

### Optional: browsable docs with Pages

1. **Settings → Pages**
2. *Build and deployment* → Source: **Deploy from a branch**
3. Branch: `main`, folder: `/docs` → **Save**
4. After a minute the docs are at `https://<login>.github.io/patchforge/`

GitHub renders the markdown with its default theme; internal `.md` links resolve because the
filenames match.

---

## Updating the documentation later

**In the browser:** open the file → pencil icon → edit → *Commit changes*. Fine for a typo.

**With git (Path B/C tree):**

```bash
git pull
# edit files
git add -A
git commit -m "docs: clarify the cache cutover"
git push
```

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `gh: command not found` | CLI not installed | Path B1, or use Path A |
| `could not read Username for 'https://github.com'` | credential helper missing | `gh auth setup-git` |
| `!! refusing to publish, these files exist: server/pf.db` | you ran it inside the live server directory | extract the tarball to a clean folder and run it there |
| `remote: Repository not found` | name taken, or you are not signed in as the owner | `REPO_NAME=patchforge-2 bash publish.sh`, or `gh auth login` again |
| README shows as plain text | it was uploaded inside a `patchforge/` subfolder | move contents to the repository root (web: edit each path, or re-upload) |
| Upload button missing files | browser skipped dot-files | create `.gitignore`, `.env.example`, `.github/workflows/ci.yml` by hand (A3) |
| Actions says *workflow not found* | `.github/workflows/ci.yml` absent | add it via A3 |
| `Updates were rejected because the remote contains work you do not have` | repository initialised with a README on GitHub | `git pull --rebase origin main` then push |
| Push asks for a password and the token is rejected | 2FA accounts require a token, not a password | Path C1: use the token as the password |
