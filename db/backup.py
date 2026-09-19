"""Copy a consistent SQLite snapshot without overwriting an existing database."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def copy_database(source: Path, destination: Path):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if not source.is_file():
        raise FileNotFoundError('Source database does not exist')
    if destination.exists():
        raise FileExistsError('Destination already exists; refusing to overwrite it')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=30)) as incoming:
        tables = {row[0] for row in incoming.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'users', 'trackers', 'house_trackers', 'house_seen_ads'} <= tables:
            raise ValueError('Source is not a complete HouseRadar database')
        # Reserve the target atomically; even a concurrent invocation cannot overwrite it.
        with destination.open('xb'):
            pass
        try:
            outgoing = sqlite3.connect(destination)
            try:
                incoming.backup(outgoing)
                outgoing.execute('PRAGMA journal_mode=DELETE')
                if outgoing.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise ValueError('SQLite integrity check failed')
            finally:
                outgoing.close()
            destination.chmod(0o600)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('source', type=Path)
    cli.add_argument('destination', type=Path)
    args = cli.parse_args()
    try:
        copy_database(args.source, args.destination)
    except (OSError, ValueError, sqlite3.Error) as error:
        cli.exit(1, f'Database copy failed: {error}\n')
    print('Database snapshot copied and verified. Existing files were not overwritten.')


if __name__ == '__main__':
    main()
