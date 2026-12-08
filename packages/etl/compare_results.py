"""
compare_results.py - What loading a new results.csv would change in production.

Compares production's results (from `echo.py export-prod`) against a freshly
built results.csv, row by row on (geo_id, geo_level, year, indicator_id):

    added      in the new file only        -> the load inserts them
    changed    in both, different value    -> the load overwrites them
    unchanged  in both, same value         -> the load rewrites them as-is
    removed    in production only          -> the load LEAVES THEM IN PLACE

load_data_to_db.py upserts and never deletes, so 'removed' is the column that
decides whether an upsert is enough. If it is not zero, those production rows
survive the load; delete them first if they should go.

    cd packages/etl
    python3 compare_results.py prod_export/results.csv clean_output_national/results.csv
    python3 compare_results.py OLD NEW --out results_comparison/ --samples 50

Values are compared as numbers when both sides parse, so '35327' and '35327.0'
count as the same. Both files are 2.5 GB, so each is split by indicator into a
temporary folder first and compared one indicator at a time; expect it to take
a while and to need about as much free disk as the two files together.

Writes to --out:
    summary.csv   counts per indicator, geo_level and year
    samples.csv   example rows for every non-zero added/changed/removed count
Reads only; never touches a database.
"""
import argparse
import os
import shutil
import sys
import tempfile

import numpy as np
import pandas as pd

KEY = ['geo_id', 'geo_level', 'year', 'indicator_id']
COLUMNS = KEY + ['value']
CHUNK = 1_000_000
CATEGORIES = ['added', 'changed', 'unchanged', 'removed']


def split_by_indicator(path, side, work_dir, file_ids):
    """Write path's rows into one CSV per indicator; return {indicator: rows}."""
    header = list(pd.read_csv(path, nrows=0).columns)
    missing = set(COLUMNS) - set(header)
    if missing:
        sys.exit(f"{path} is missing column(s) {sorted(missing)}; expected {COLUMNS}")

    print(f"Splitting {path} by indicator...")
    counts, read = {}, 0
    # dtype=str and keep_default_na=False keep every value exactly as written:
    # no '01001' -> 1001, no 'NA' -> NaN.
    for chunk in pd.read_csv(path, usecols=COLUMNS, dtype=str,
                             keep_default_na=False, chunksize=CHUNK):
        for indicator, rows in chunk.groupby('indicator_id', sort=False):
            # Indicator names contain '/', '%', '$' ... so files are numbered.
            n = file_ids.setdefault(indicator, len(file_ids))
            part = os.path.join(work_dir, f"{side}_{n}.csv")
            rows.to_csv(part, mode='a', index=False, header=not os.path.exists(part))
            counts[indicator] = counts.get(indicator, 0) + len(rows)
        read += len(chunk)
        print(f"  {read:>12,} rows read", end='\r', flush=True)
    print(f"  {read:>12,} rows, {len(counts)} indicators")
    return counts


def read_part(work_dir, side, n):
    part = os.path.join(work_dir, f"{side}_{n}.csv")
    if not os.path.exists(part):
        return pd.DataFrame(columns=COLUMNS)
    return pd.read_csv(part, dtype=str, keep_default_na=False)


def same_value(old, new, tolerance):
    """True where old and new hold the same value, numerically if both parse."""
    old_num = pd.to_numeric(old, errors='coerce')
    new_num = pd.to_numeric(new, errors='coerce')
    both_numeric = old_num.notna() & new_num.notna()
    close = np.isclose(old_num.fillna(0), new_num.fillna(0), rtol=tolerance, atol=0)
    return np.where(both_numeric, close, old.str.strip() == new.str.strip())


def compare_indicator(old, new, tolerance):
    """Classify every key in old/new; returns (merged frame, duplicate counts)."""
    dupes = {'old': int(old.duplicated(KEY).sum()), 'new': int(new.duplicated(KEY).sum())}
    # The loader keeps one row per key, so compare one row per key.
    old = old.drop_duplicates(KEY, keep='last')
    new = new.drop_duplicates(KEY, keep='last')

    merged = old.merge(new, on=KEY, how='outer', suffixes=('_old', '_new'), indicator=True)
    status = pd.Series('unchanged', index=merged.index)
    status[merged['_merge'] == 'right_only'] = 'added'
    status[merged['_merge'] == 'left_only'] = 'removed'
    both = merged['_merge'] == 'both'
    differs = ~same_value(merged.loc[both, 'value_old'], merged.loc[both, 'value_new'], tolerance)
    status[both[both].index[differs]] = 'changed'
    merged['status'] = status
    return merged.drop(columns='_merge'), dupes


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('old', help="production's results.csv (from echo.py export-prod)")
    parser.add_argument('new', help="the freshly built results.csv")
    parser.add_argument('--out', default='results_comparison',
                        help="folder for summary.csv and samples.csv (default: %(default)s)")
    parser.add_argument('--samples', type=int, default=20,
                        help="example rows per indicator and category (default: %(default)s)")
    parser.add_argument('--tolerance', type=float, default=1e-9,
                        help="relative difference below which numbers count as equal")
    parser.add_argument('--work-dir', help="where to put the temporary split files "
                                           "(default: the system temp folder)")
    args = parser.parse_args()

    for path in (args.old, args.new):
        if not os.path.exists(path):
            sys.exit(f"{path} not found")
    os.makedirs(args.out, exist_ok=True)

    work_dir = tempfile.mkdtemp(prefix='compare_results_', dir=args.work_dir)
    try:
        file_ids = {}
        split_by_indicator(args.old, 'old', work_dir, file_ids)
        split_by_indicator(args.new, 'new', work_dir, file_ids)

        print("Comparing indicator by indicator...")
        summaries, samples, totals = [], [], []
        for indicator, n in sorted(file_ids.items()):
            merged, dupes = compare_indicator(read_part(work_dir, 'old', n),
                                              read_part(work_dir, 'new', n), args.tolerance)

            by_group = (merged.groupby(['geo_level', 'year', 'status']).size()
                        .unstack(fill_value=0).reindex(columns=CATEGORIES, fill_value=0)
                        .reset_index())
            by_group.insert(0, 'indicator_id', indicator)
            summaries.append(by_group)

            for status in ('added', 'changed', 'removed'):
                rows = merged[merged['status'] == status]
                if len(rows):
                    samples.append(rows.head(args.samples))

            counts = merged['status'].value_counts()
            totals.append({'indicator_id': indicator,
                           **{c: int(counts.get(c, 0)) for c in CATEGORIES},
                           'dupes_old': dupes['old'], 'dupes_new': dupes['new']})
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    summary = pd.concat(summaries, ignore_index=True)
    summary.to_csv(os.path.join(args.out, 'summary.csv'), index=False)
    sample_cols = KEY + ['value_old', 'value_new', 'status']
    (pd.concat(samples, ignore_index=True)[sample_cols] if samples
     else pd.DataFrame(columns=sample_cols)).to_csv(os.path.join(args.out, 'samples.csv'),
                                                    index=False)

    report(pd.DataFrame(totals), args.out)


def report(totals, out_dir):
    pd.set_option('display.width', 200)
    pd.set_option('display.max_rows', None)
    pd.set_option('display.max_colwidth', 50)
    print()
    print(totals.set_index('indicator_id')[CATEGORIES].to_string())
    print()

    sums = totals[CATEGORIES].sum()
    print("Total:  " + "   ".join(f"{c} {sums[c]:,}" for c in CATEGORIES))

    gone = totals[(totals['removed'] > 0) & (totals[['added', 'changed', 'unchanged']].sum(axis=1) == 0)]
    if len(gone):
        print(f"\nIn production but not produced at all by the new file ({len(gone)}):")
        for name in gone['indicator_id']:
            print(f"  {name}")
    fresh = totals[(totals['added'] > 0) & (totals[['changed', 'unchanged', 'removed']].sum(axis=1) == 0)]
    if len(fresh):
        print(f"\nNew indicators, not in production yet ({len(fresh)}):")
        for name in fresh['indicator_id']:
            print(f"  {name}")
        print("  Each needs an entry in indicator_config.py (echo.py sync-indicators).")
    dupes = totals[(totals['dupes_old'] > 0) | (totals['dupes_new'] > 0)]
    if len(dupes):
        print("\nDuplicate keys (only the last of each is compared, as the loader keeps):")
        print(dupes.set_index('indicator_id')[['dupes_old', 'dupes_new']].to_string())

    print()
    if sums['removed']:
        print(f"An upsert is NOT a full swap: {sums['removed']:,} production row(s) are not in the "
              "new file and would stay after load_data_to_db.py. Delete them first if they should go.")
    else:
        print("An upsert is enough: every production row is in the new file.")
    print(f"Details: {os.path.join(out_dir, 'summary.csv')} (by indicator, level, year), "
          f"{os.path.join(out_dir, 'samples.csv')} (example rows)")


if __name__ == '__main__':
    main()
