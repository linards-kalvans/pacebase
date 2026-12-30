import json
import re
from pathlib import Path


def test_inventory_matches_pinned_get_routes():
    root = Path(__file__).parents[2]
    markdown = (root / "docs/garmin-api-coverage.md").read_text()
    inventory = json.loads((root / "docs/garmin-api-coverage.json").read_text())["routes"]
    routes = set(re.findall(r"^\| `(/[^\x60]+)` \|", markdown, re.MULTILINE))
    assert len(routes) == len(inventory) == 28
    assert routes == {entry["route"] for entry in inventory}
    for entry in inventory:
        if entry["request_scope"] == "disabled":
            assert entry["exclusion_reason"] and not entry["mcp"]
        else:
            assert (root / entry["fixture"]).is_file()
            assert all(value for key, value in entry.items() if key != "exclusion_reason")
