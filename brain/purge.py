"""Remove everything a dropped community source contributed to the brain's saved state.

    python -m brain.purge paydirt            # purge, then rewrite the CSVs in brain/state/
    python -m brain.purge paydirt --dry-run  # only report what would be removed

Loads the CSV state into a fresh SQLite database (as every run does), calls
community.purge_source, and writes the CSVs back. Reports from other sources are kept.
"""
from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from . import brain, community, store


def main(argv: list[str] | None = None, state: Path = store.STATE) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("source")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    with tempfile.TemporaryDirectory() as tmp:
        con = community.connect(Path(tmp) / "purge.db")     # empty db with every table,
        con.executescript(brain.SCHEMA)                      # filled only from `state`
        store.load(con, state)
        res = community.purge_source(con, a.source)
        if not a.dry_run:
            store.save(con, state)
        con.close()
    print(f"{'would remove' if a.dry_run else 'removed'} from {a.source}: {res['reports']} reports, "
          f"{res['items']} items only it reported ({res['snapshots']} snapshots, {res['predictions']} predictions)")
    return res


if __name__ == "__main__":
    main()
