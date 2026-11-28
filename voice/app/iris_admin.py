import argparse
import json
import os
import secrets
from contextlib import closing
from datetime import datetime, timezone
from getpass import getpass
from pathlib import Path
import sqlite3

from db_backend import DEPARTMENTS, LEGACY_DEPARTMENTS, Database, pin_hash


def migrate(database, path):
    with closing(database.connect('ro')) as source:
        exists = source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='iris_requests'").fetchone()
        legacy_requests = exists and any(
            source.execute('SELECT 1 FROM iris_requests WHERE department=? LIMIT 1', (department,)).fetchone()
            for department in LEGACY_DEPARTMENTS
        )
        if not exists or legacy_requests:
            stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
            backup = path.with_name(f'{path.name}.backup-{stamp}-{secrets.token_hex(4)}')
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            with closing(sqlite3.connect(backup)) as target:
                source.backup(target)
                if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise RuntimeError('SQLite backup integrity check failed')
            print(f'Backup: {backup}')
    database.initialize()
    print('IRIS schema ready')


def main():
    parser = argparse.ArgumentParser(description='IRIS database and operator queue')
    parser.add_argument('--db', type=Path, default=Path(os.getenv('IRIS_DB_PATH', '/var/lib/iris/iris_demo.db')))
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('migrate')
    pin = commands.add_parser('set-pin')
    pin.add_argument('customer_id')
    queue = commands.add_parser('queue')
    queue.add_argument('--department', choices=DEPARTMENTS)
    show = commands.add_parser('show')
    show.add_argument('ticket_id')
    for action in ('claim', 'close'):
        command = commands.add_parser(action)
        command.add_argument('ticket_id')
    args = parser.parse_args()
    database = Database(args.db)
    if args.command == 'migrate':
        migrate(database, args.db)
    elif args.command == 'set-pin':
        code = getpass('Шесть цифр PIN: ')
        if len(code) != 6 or not code.isascii() or not code.isdigit():
            parser.error('Введите шесть цифр')
        salt = secrets.token_hex(16)
        with closing(database.connect('rw')) as db, db:
            db.execute('''INSERT INTO iris_verification (customer_id,salt,pin_hash) VALUES (?,?,?)
                        ON CONFLICT(customer_id) DO UPDATE SET salt=excluded.salt, pin_hash=excluded.pin_hash,
                        failures=0, locked_until=0''', (args.customer_id, salt, pin_hash(code, salt)))
    elif args.command == 'queue':
        with closing(database.connect('ro')) as db:
            rows = db.execute('''SELECT id,department,category,status,created_at FROM iris_requests
                WHERE status <> 'closed' AND (? IS NULL OR department=?) ORDER BY created_at''',
                (args.department, args.department))
            print(json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=2))
    elif args.command == 'show':
        with closing(database.connect('ro')) as db:
            row = db.execute('SELECT * FROM iris_requests WHERE id=?', (args.ticket_id,)).fetchone()
            if row is None:
                parser.error('Обращение не найдено')
            data = dict(row)
            data['card'] = json.loads(data['card'])
            data['confirmation'] = json.loads(data['confirmation'])
            print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        old, new = ('queued', 'in_progress') if args.command == 'claim' else ('in_progress', 'closed')
        if not database.transition(args.ticket_id, old, new):
            parser.error('Обращение не найдено или его статус изменился')
        print(new)


if __name__ == '__main__':
    main()
