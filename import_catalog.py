#!/usr/bin/env python3
"""CLI wrapper over local_catalog.import_dump_file.

Examples:
    ./venv/bin/python import_catalog.py /mnt/HDD_WD/archivia/dumps/*.zst --formats pdf,epub,mobi --langs en,es
    ./venv/bin/python import_catalog.py --stats
"""
import argparse
import os
import sys

import config
import local_catalog


def _parse_csv(value, transform):
    if not value:
        return None
    parts = {transform(p) for p in str(value).split(",") if p.strip()}
    return parts or None


def _human_size(num_bytes) -> str:
    return local_catalog._human_size(num_bytes)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Import Anna's Archive AAC metadata dumps (.jsonl / .jsonl.gz / .jsonl.zst) into the local catalog."
    )
    parser.add_argument("files", nargs="*", help="Dump file(s) to import")
    parser.add_argument("--db", default=config.CATALOG_DB, help=f"Catalog DB path (default: {config.CATALOG_DB})")
    parser.add_argument("--formats", default=None, help="Comma-separated extensions to keep, e.g. pdf,epub,mobi")
    parser.add_argument("--langs", default=None, help="Comma-separated languages to keep, e.g. en,es")
    parser.add_argument("--batch-size", type=int, default=5000, help="Rows per transaction batch (default: 5000)")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N records per file (testing)")
    parser.add_argument("--stats", action="store_true", help="Print catalog stats and exit")
    args = parser.parse_args(argv)

    db_path = args.db or config.CATALOG_DB

    if args.stats:
        stats = local_catalog.get_catalog_stats(db_path=db_path)
        if not stats.get("exists"):
            print(f"Catalog DB: {stats.get('path')} (not imported yet)")
        else:
            print(
                f"Catalog DB: {stats.get('path')} — "
                f"{int(stats.get('books') or 0):,} books, "
                f"{int(stats.get('isbns') or 0):,} ISBNs "
                f"({_human_size(stats.get('size_bytes') or 0)})"
            )
        return 0

    if not args.files:
        parser.error("no dump files given (or use --stats)")

    formats = _parse_csv(args.formats, lambda p: p.strip().upper().lstrip("."))
    languages = _parse_csv(args.langs, lambda p: p.strip().lower())

    total_seen = 0
    total_imported = 0
    total_skipped = 0
    for path in args.files:
        print(f"Importing {path} ...", flush=True)
        result = local_catalog.import_dump_file(
            path,
            db_path=db_path,
            formats=formats,
            languages=languages,
            batch_size=args.batch_size,
            limit=args.limit,
        )
        total_seen += int(result.get("seen") or 0)
        total_imported += int(result.get("imported") or 0)
        total_skipped += int(result.get("skipped") or 0)
        print(
            f"  {os.path.basename(str(path))}: seen={result.get('seen')}, "
            f"imported={result.get('imported')}, skipped={result.get('skipped')}",
            flush=True,
        )

    stats = local_catalog.get_catalog_stats(db_path=db_path)
    print(
        f"Done: seen={total_seen}, imported={total_imported}, skipped={total_skipped}. "
        f"Catalog: {int(stats.get('books') or 0):,} books "
        f"({_human_size(stats.get('size_bytes') or 0)}) at {stats.get('path')}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
