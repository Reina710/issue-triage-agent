"""Run the immutable dev or formal study under recorded host IO services."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from m3_pilot import checksum
from study_io import stable_io


def main():
    args = list(sys.argv[1:])
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("stage", choices=["dev", "heldout"])
    stage, rest = p.parse_known_args(args)
    dest = argparse.ArgumentParser(add_help=False)
    dest.add_argument("--study-dir", type=Path, required=True)
    known, _ = dest.parse_known_args(rest)
    folder = known.study_dir
    folder.mkdir(parents=True, exist_ok=True)
    results = folder / "runs" if stage.stage == "heldout" else folder
    count = sum(
        len(list((results / m).glob("*.json")))
        for m in ("Agent", "B0", "B1", "B2", "no_code", "no_self_check", "steps4", "steps12")
    )
    record = {
        "utc": datetime.now(timezone.utc).isoformat(),
        "stage": stage.stage,
        "completed_at_entry": count,
        "io_sha256": checksum(Path(__file__).with_name("study_io.py")),
    }
    with (folder / "io-history.jsonl").open("a", encoding="utf8", newline="\n") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")
    if stage.stage == "heldout":
        from final_eval import main as run
    else:
        from m5_dev_study import main as run
    sys.argv = [sys.argv[0], *rest]
    if stage.stage == "heldout":
        run()
    else:
        with stable_io():
            run()


if __name__ == "__main__":
    main()
