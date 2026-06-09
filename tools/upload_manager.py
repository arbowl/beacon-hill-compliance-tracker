"""Manual upload manager — upload committee JSON files to the remote server.

Usage:
    python tools/upload_manager.py
    python tools/upload_manager.py --date 2026/06/01
    python tools/upload_manager.py --committees J10,J13,J14
    python tools/upload_manager.py --skip J12
    python tools/upload_manager.py --no-cache --dry-run

Flags:
    --date YYYY/MM/DD     Snapshot date to upload (default: latest)
    --committees A,B,...  Committees to upload (default: all found in dir)
    --skip A,B,...        Committees to skip
    --no-cache            Skip cache upload
    --yes                 Skip confirmation prompt
    --dry-run             Print what would be sent without actually sending
"""

from __future__ import annotations

import sys
from argparse import ArgumentParser
from os import getenv
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from components.sender import IngestClient
from components.utils import Cache, get_latest_output_dir


def _make_client(dry_run: bool) -> IngestClient:
    return IngestClient(
        base_url="https://beacon-hill-tracker.onrender.com/",
        signing_key_id=getenv("SIGNING_ID", ""),
        signing_key_secret=getenv("SIGNING_SECRET", ""),
    )


def _resolve_dir(date_str: str | None) -> Path | None:
    if date_str:
        p = Path("out") / date_str
        if not p.exists():
            print(f"[ERROR] Directory not found: {p}")
            return None
        return p
    return get_latest_output_dir()


def _find_committees(directory: Path) -> list[str]:
    """Return sorted committee IDs for all basic_*.json files in directory."""
    ids = []
    for f in sorted(directory.glob("basic_*.json")):
        stem = f.stem  # e.g. "basic_J12"
        committee_id = stem.removeprefix("basic_")
        if committee_id:
            ids.append(committee_id)
    return ids


def _status_line(committee: str, result: dict) -> str:
    results = result.get("results", [])
    if not results:
        return f"  [{committee}] No response"
    r = results[0]
    if r.get("dry_run"):
        return f"  [{committee}] DRY RUN — payload preview logged"
    ok = r.get("ok", False)
    status = r.get("status", "?")
    body = r.get("body", r.get("text", ""))
    tag = "OK  " if ok else "FAIL"
    msg = ""
    if isinstance(body, dict):
        msg = body.get("message", "")
    elif isinstance(body, str):
        msg = body[:120]
    return f"  [{committee}] {tag} ({status}){f'  {msg}' if msg else ''}"


def main() -> None:
    load_dotenv()

    parser = ArgumentParser(description="Manual server upload manager")
    parser.add_argument("--date", metavar="YYYY/MM/DD", help="Snapshot date to upload")
    parser.add_argument(
        "--committees",
        metavar="IDs",
        help="Comma-separated committee IDs to upload",
    )
    parser.add_argument(
        "--skip",
        metavar="IDs",
        help="Comma-separated committee IDs to skip",
    )
    parser.add_argument("--no-cache", action="store_true", help="Skip cache upload")
    parser.add_argument(
        "--yes", "-y", action="store_true", help="Skip confirmation prompt"
    )
    parser.add_argument("--dry-run", action="store_true", help="Simulate without sending")
    args = parser.parse_args()

    directory = _resolve_dir(args.date)
    if directory is None:
        print("[ERROR] No output directory found.")
        sys.exit(1)

    print(f"Snapshot directory: {directory}")

    all_available = _find_committees(directory)
    if not all_available:
        print("[ERROR] No basic_*.json files found in that directory.")
        sys.exit(1)

    skip_set: set[str] = set()
    if args.skip:
        skip_set = {s.strip().upper() for s in args.skip.split(",")}

    if args.committees:
        requested = [c.strip().upper() for c in args.committees.split(",")]
        missing = [c for c in requested if c not in all_available]
        if missing:
            print(f"[WARN] Requested committees not found in directory: {', '.join(missing)}")
        committees = [c for c in requested if c in all_available and c not in skip_set]
    else:
        committees = [c for c in all_available if c not in skip_set]

    if not committees:
        print("[ERROR] No committees to upload after applying filters.")
        sys.exit(1)

    print(f"\nCommittees to upload ({len(committees)}): {', '.join(committees)}")
    if skip_set:
        print(f"Skipping: {', '.join(sorted(skip_set))}")
    if args.no_cache:
        print("Cache upload: skipped")
    if args.dry_run:
        print("Mode: DRY RUN")

    if not args.yes and not args.dry_run:
        answer = input("\nProceed? (y/n): ").strip().lower()
        if answer not in ("y", "yes"):
            print("Aborted.")
            sys.exit(0)

    client = _make_client(args.dry_run)

    results: dict[str, bool] = {}

    # Cache upload
    if not args.no_cache:
        print("\n--- Cache ---")
        try:
            cache = Cache(auto_save=False)
            r = client.upload_cache_data(cache.to_dict(), dry_run=args.dry_run)
            cache_results = r.get("results", [])
            ok = cache_results[0].get("ok", False) if cache_results else False
            tag = "OK" if (ok or args.dry_run) else "FAIL"
            print(f"  [cache] {tag}")
            if not ok and not args.dry_run and cache_results:
                body = cache_results[0].get("body", "")
                if isinstance(body, dict):
                    print(f"          {body.get('message', body)}")
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"  [cache] ERROR — {e}")

    # Committee uploads
    print(f"\n--- Committees ({len(committees)}) ---")
    for committee in committees:
        json_path = directory / f"basic_{committee}.json"
        if not json_path.exists():
            print(f"  [{committee}] SKIP — file not found: {json_path}")
            results[committee] = False
            continue
        try:
            r = client.upload_file(str(json_path), kind="basic", dry_run=args.dry_run)
            line = _status_line(committee, r)
            print(line)
            r_list = r.get("results", [])
            results[committee] = bool(r_list and r_list[0].get("ok", False))
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"  [{committee}] ERROR — {e}")
            results[committee] = False

    # Summary
    ok_list = [c for c, v in results.items() if v]
    fail_list = [c for c, v in results.items() if not v]
    print(f"\n--- Summary ---")
    print(f"  OK   ({len(ok_list)}): {', '.join(ok_list) or '—'}")
    if fail_list:
        print(f"  FAIL ({len(fail_list)}): {', '.join(fail_list)}")
        retry_cmd = f"python tools/upload_manager.py --date {args.date or str(directory).removeprefix('out/')} --committees {','.join(fail_list)}"
        print(f"\nRetry failed:")
        print(f"  {retry_cmd}")
    else:
        print("  All uploads succeeded.")

    if args.dry_run:
        print("\n(Dry run — nothing was sent.)")


if __name__ == "__main__":
    main()
