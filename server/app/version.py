"""Single source of truth for the API version.

Bump this when the HTTP contract changes, then tag the release with the same number.
The health endpoint reports it so an operator can answer "what is running?" without
reading the image tag.
"""
from __future__ import annotations

API_VERSION = "0.1.0"
