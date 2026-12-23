"""Settings every test run needs."""

from __future__ import annotations

import os

# Tests sign people in through identity-svc's own login (the stand-in). Services refuse to start without an
# explicit AUTH_MODE, so the choice is made here for the whole run.
os.environ.setdefault("AUTH_MODE", "own")
