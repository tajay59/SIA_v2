"""The release's own regular work must not look like people's changes to the loader. Made-up data only.

identity-svc asks the sign-in service about every entry it has not asked about for 24 hours, and notes the time on
the entry (`suite.checkedAt`). Right after a load that is every entry.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrate"))
import load_rs0 as lr
from test_load_rs0 import Stand, back, converted, go, look, manifest, there  # noqa: F401

CHECKED = {"checkedAt": datetime(2027, 1, 1, tzinfo=UTC)}


def loaded_and_checked(converted: Path, manifest: lr.Manifest) -> Stand:  # noqa: F811
    db = Stand(manifest)
    assert go(db, converted) == lr.OK
    for i in range(manifest.parts["accounts"].count):
        db.change("accounts", i, suite=CHECKED)
    return db


def test_the_account_check_is_not_a_change(converted: Path, manifest: lr.Manifest) -> None:  # noqa: F811
    db = loaded_and_checked(converted, manifest)
    assert look(db, manifest)[0] == lr.OK
    assert back(db, manifest) == lr.OK
    assert sum(there(db).values()) == 0


def test_a_real_change_beside_it_is_still_found(converted: Path, manifest: lr.Manifest) -> None:  # noqa: F811
    db = loaded_and_checked(converted, manifest)
    db.change("accounts", 0, suite=CHECKED, status="SUSPENDED")
    assert look(db, manifest)[0] == lr.DIFFERENT
    with pytest.raises(lr.Stop):
        back(db, manifest)
