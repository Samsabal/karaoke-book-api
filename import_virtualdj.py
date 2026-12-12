import argparse

from sqlmodel import Session

from app.db import engine, init_db
from app.services.importer import (
    import_songs,
    read_virtualdj_database,
)
from app.services.virtualdj_source import get_virtualdj_xml_path, VirtualDJSourceError
from app.services.corrections import load_corrections
from app.services.configuration import ConfigurationError


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import a VirtualDJ database.xml into karaoke.db."
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only import the first N VirtualDJ records.",
    )

    parser.add_argument(
        "--played-only",
        action="store_true",
        help="Only import songs with play_count greater than 0.",
    )

    args = parser.parse_args()

    source = get_virtualdj_xml_path()
    print(f"Reading {source}...")
    try:
        songs = read_virtualdj_database(source)
        load_corrections()  # Fail before initializing or writing SQLite.
    except (VirtualDJSourceError, ConfigurationError) as error:
        parser.exit(1, f"Error: {error}\n")

    if args.limit is not None:
        songs = songs[: args.limit]

    print(f"VirtualDJ records selected: {len(songs)}")

    if args.played_only:
        print("Filter: play_count > 0")

    init_db()

    with Session(engine) as session:
        result = import_songs(
            session=session,
            songs=songs,
            batch_size=500,
            played_only=args.played_only,
        )

    print()
    print("Import complete")
    print(f"Processed: {result['processed']}")
    print(f"Imported:  {result['imported']}")
    print(f"Skipped:   {result['skipped']}")


if __name__ == "__main__":
    main()
