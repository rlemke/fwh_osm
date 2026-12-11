"""Each extract -> publish pair shares one scratch volume (`with Colocate`).

PublishExtracts uploads the LOCAL tree ExtractRegions just wrote. Run anywhere
else, it found an empty `out` and the us-states tier came back ~36% refreshed
with every step green. The Colocate group pins the publish to the runner volume
the extract wrote to, and re-runs the pair if that host is lost in between.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from facetwork.emitter import emit_dict
from facetwork.parser import parse
from facetwork.validator import validate

FFL = (
    Path(__file__).resolve().parents[3]
    / "src/osm_geocoder/handlers/planet/ffl/osmplanet.ffl"
)

WORKFLOWS = [
    "BuildPlanetExtracts",
    "BuildAdminExtracts",
    "BuildRegionExtracts",
    "RefreshContinents",
    "RefreshChain",
]


def _workflows() -> dict[str, dict]:
    found: dict[str, dict] = {}

    def walk(o: object) -> None:
        if isinstance(o, dict):
            if o.get("type") == "WorkflowDecl":
                found[o["name"]] = o
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(emit_dict(parse(FFL.read_text())))
    return found


def _group(step: dict) -> str | None:
    for m in step["call"].get("mixins") or []:
        if m["target"] == "Colocate":
            return m["args"][0]["value"]["value"]
    return None


@pytest.mark.parametrize("name", WORKFLOWS)
def test_extract_and_publish_share_a_group(name: str) -> None:
    steps = {s["name"]: s for s in _workflows()[name]["body"]["steps"]}
    assert _group(steps["extract"]) == "tree"
    assert _group(steps["pub"]) == "tree"


def test_the_publish_on_the_planet_host_keeps_its_dataset_floor() -> None:
    """The group says "the extract's volume"; the floor still says "a runner
    that can see the planet tree". Both stay."""
    for name in ("RefreshContinents", "RefreshChain"):
        pub = {s["name"]: s for s in _workflows()[name]["body"]["steps"]}["pub"]
        targets = [m["target"] for m in pub["call"]["mixins"]]
        assert "Requires" in targets, name


def test_the_groups_validate_and_stamp_the_feature() -> None:
    program = parse(FFL.read_text())
    result = validate(program)
    errors = [e for e in result.errors if str(getattr(e, "rule_id", "")).startswith("COLOCATE")]
    assert errors == []
    assert "colocate" in emit_dict(program).get("features", [])
