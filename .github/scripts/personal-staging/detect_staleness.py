"""Detect staging composition regressions from consecutive merge reports."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _entry_key(entry: dict[str, Any]) -> int | str:
    """Unique identity for both PR entries and ``branch:`` extra entries."""
    pr = entry.get("pr")
    if pr is not None:
        return pr
    return f"branch:{entry.get('branch', '')}"


def compare_reports(
    previous: dict[str, Any], current: dict[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """Return new regression edges and the current skipped-pin level."""
    previously_applied = {_entry_key(entry): entry for entry in previous.get("applied", [])}
    previously_seen = {
        _entry_key(entry)
        for section in ("applied", "skipped")
        for entry in previous.get(section, [])
    }

    regressions = []
    new_pins = []
    skipped_pins = []
    for entry in current.get("skipped", []):
        key = _entry_key(entry)
        pr = entry.get("pr")
        is_extra = entry.get("source") in ("extra", "extra-branch")
        if is_extra:
            skipped_pins.append(entry)
        if key in previously_applied:
            regressions.append(
                {
                    "pr": pr,
                    "previous_rerere_paths": previously_applied[key].get("rerere_paths", []),
                    "current": entry,
                }
            )
        if is_extra and key not in previously_seen:
            new_pins.append({"pr": pr, "current": entry})

    return {"regressions": regressions, "new_pins": new_pins, "skipped_pins": skipped_pins}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("previous", type=Path)
    parser.add_argument("current", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    result = compare_reports(
        json.loads(args.previous.read_text()),
        json.loads(args.current.read_text()),
    )
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered)
    else:
        print(rendered, end="")


if __name__ == "__main__":
    main()
