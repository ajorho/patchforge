"""Test bootstrap: force development settings before the app package is imported."""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("PF_ENV", "dev")
os.environ.setdefault("PF_DATABASE_URL", "sqlite:///./patchforge-test.db")
os.environ.setdefault("PF_REPO_ROOT", "./.test-repo")

# Make `import app…` resolve when pytest is run from the server/ directory or
# from the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
