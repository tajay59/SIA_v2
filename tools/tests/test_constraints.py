"""`constraints.txt` holds the Python packages of the images: used everywhere, exact, and nothing we ask for missing."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OURS = {"cimh-common"}


def plain(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def held() -> dict[str, str]:
    lines = [x for x in (ROOT / "constraints.txt").read_text().splitlines() if x and not x.startswith("#")]
    assert [x for x in lines if not re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][A-Za-z0-9.]*", x)] == []
    return {plain(x.split("==")[0]): x.split("==")[1] for x in lines}


PROJECTS = [ROOT / "packages/py-common", *sorted(p.parent for p in ROOT.glob("services/*/Dockerfile"))]


@pytest.mark.parametrize("project", PROJECTS, ids=lambda p: p.name)
def test_every_package_a_service_asks_for_is_held(project: Path) -> None:
    wanted = tomllib.loads((project / "pyproject.toml").read_text())["project"]["dependencies"]
    names = {plain(re.split(r"[\[<>=!~; ]", w)[0]) for w in wanted}
    assert names - OURS - held().keys() == set()


@pytest.mark.parametrize("dockerfile", sorted(ROOT.glob("services/*/Dockerfile")), ids=lambda p: p.parent.name)
def test_every_image_is_built_with_it(dockerfile: Path) -> None:
    text = dockerfile.read_text()
    assert "COPY constraints.txt ./" in text
    installs = re.findall(r"pip install .*", text)
    assert installs
    assert all(" -c constraints.txt " in x for x in installs)
