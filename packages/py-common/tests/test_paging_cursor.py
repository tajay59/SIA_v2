"""A cursor holds one plain value and an id; anything else answers 422."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from cimh_common.errors import ProblemError
from cimh_common.paging import after_cursor, decode_cursor, encode_cursor


def made(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps([value, "X1"]).encode()).decode().rstrip("=")


@pytest.mark.parametrize("value", [{"$ne": None}, {"$regex": "^a"}, {"name": "x"}, ["a"], {"$dt": {"$gt": ""}}])
def test_an_object_or_list_in_a_cursor_is_refused(value: Any) -> None:
    with pytest.raises(ProblemError) as err:
        after_cursor("name", made(value))
    assert err.value.status == 422


@pytest.mark.parametrize("value", ["Rain gauge", 4, 1.5, None, datetime(2026, 12, 28, tzinfo=UTC)])
def test_our_own_cursors_still_work(value: Any) -> None:
    assert decode_cursor(encode_cursor(value, "X1")) == (value, "X1")
