"""Manual maintenance commands; importing this module never initializes SQLite."""
import argparse
import json
import sys

from app.services.backup import BackupError, create_backup, restore_backup, validate_backup


def main(argv=None):
    parser = argparse.ArgumentParser(description="Back up or restore Salon Tropica data")
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup")
    backup.add_argument("--directory", help="Backup parent directory (default: project-root backups)")
    verify = commands.add_parser("verify")
    verify.add_argument("backup_set")
    restore = commands.add_parser("restore")
    restore.add_argument("backup_set")
    restore.add_argument("--offline", action="store_true", help="Confirm every application/importer/client is stopped")
    restore.add_argument("--confirm", help="Type RESTORE to confirm replacement")
    restore.add_argument("--safety-directory", help="Parent directory for the pre-restore safety set")
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            print(create_backup(args.directory))
        elif args.command == "verify":
            print(json.dumps(validate_backup(args.backup_set), indent=2))
        else:
            print(json.dumps(restore_backup(args.backup_set, confirm=args.confirm, offline=args.offline,
                                           safety_directory=args.safety_directory), indent=2))
        return 0
    except (BackupError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
