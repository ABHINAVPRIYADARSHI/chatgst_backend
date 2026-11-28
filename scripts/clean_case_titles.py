"""Clean trailing duplicate numbers like '(4)' and stenographer artifacts from case_law titles."""
import argparse
import json
import re
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv
load_dotenv(BACKEND_DIR / ".env")

from sqlalchemy import text
from app.db import SessionLocal
from app.models import CaseLaw

TRAILING_NUM_RX = re.compile(r"\s*\(\d+\)\s*$")
STENO_PREFIX_RX = re.compile(r"^[A-Za-z]+(\s+[A-Za-z]+)?\s+Ct\.?\s*\d+\s+", re.I)


def clean_title(title: str) -> str:
    if not title:
        return ""
    # Strip stenographer/courtroom prefix like "sayandeep Ct 3 "
    t = STENO_PREFIX_RX.sub("", title)
    # Strip trailing numbers in parens like " (4)"
    t = TRAILING_NUM_RX.sub("", t)
    return t.strip()


def clean_db(dry_run: bool = False):
    print("Connecting to database...")
    db = SessionLocal()
    try:
        rows = db.query(CaseLaw.id, CaseLaw.title).all()
        to_update = []
        for r_id, title in rows:
            cleaned = clean_title(title)
            if cleaned != title:
                to_update.append((r_id, title, cleaned))

        print(f"Found {len(to_update)} cases out of {len(rows)} with titles requiring clean-up.")

        if to_update:
            print("\nSamples (first 10):")
            for r_id, orig, cleaned in to_update[:10]:
                print(f"  [ID {r_id}] {orig}\n        -> {cleaned}")

        if dry_run:
            print("\nDry run mode enabled. No changes committed to the database.")
            return len(to_update)

        if to_update:
            print(f"\nUpdating {len(to_update)} rows in case_law table...")
            for r_id, orig, cleaned in to_update:
                db.execute(
                    text("UPDATE case_law SET title = :new_title WHERE id = :id"),
                    {"new_title": cleaned, "id": r_id}
                )
            db.commit()
            print("Successfully updated database records.")

        return len(to_update)
    finally:
        db.close()


def clean_seed_file(dry_run: bool = False):
    seed_path = BACKEND_DIR / "scripts" / "extracted_all.json"
    if not seed_path.exists():
        return 0

    with open(seed_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    case_items = data.get("CASE_ITEMS", {})
    count = 0
    for court, items in case_items.items():
        for item in items:
            orig = item.get("title", "")
            cleaned = clean_title(orig)
            if cleaned != orig:
                count += 1
                if not dry_run:
                    item["title"] = cleaned

    if not dry_run and count > 0:
        with open(seed_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        print(f"Updated {count} case titles in {seed_path.name}")
    elif dry_run:
        print(f"Seed file would update {count} case titles.")

    return count


def main():
    parser = argparse.ArgumentParser(description="Clean case titles in database and seed data.")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without committing")
    args = parser.parse_args()

    print(f"--- Case Law Title Clean-up (dry_run={args.dry_run}) ---")
    clean_db(dry_run=args.dry_run)
    clean_seed_file(dry_run=args.dry_run)
    print("Done!")


if __name__ == "__main__":
    main()
