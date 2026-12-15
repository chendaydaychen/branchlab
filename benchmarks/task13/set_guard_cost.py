"""Time shared SUM thresholds with one changed row and no model delay."""
import csv
import sys

from .set_guard_checks import check, connections


def main():
    out = csv.writer(sys.stdout)
    out.writerow(["trial", "rows", "thresholds", "set_ms", "commit_ms"])
    with connections(True) as (db, _, _):
        for trial in range(3):
            for rows in (32, 256):
                for count in (1, 16, 64):
                    terms = [dict(agg="sum", where={}, column="units", op="le", limit=rows+1+i)
                             for i in range(count)]
                    times = check(db, "cost", terms, "UPDATE {s}.claims SET units=2 WHERE id=1",
                                  "COMMITTED", rows=rows)
                    out.writerow([trial, rows, count, *times])
                    sys.stdout.flush()


if __name__ == "__main__":
    main()
