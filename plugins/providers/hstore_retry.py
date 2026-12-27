"""Track HStore attempts by order without storing purchased credentials."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path('storage/cache/hstore_attempts.sqlite3')


@contextmanager
def database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    try:
        with db:
            db.execute('''CREATE TABLE IF NOT EXISTS attempts (
                account INTEGER, order_id TEXT, product INTEGER, quantity INTEGER,
                state TEXT NOT NULL, PRIMARY KEY(account, order_id))''')
            yield db
    finally:
        db.close()


def claim(account, order_id, product, quantity, retry=False):
    with database() as db:
        if retry:
            return db.execute('''UPDATE attempts SET state='in_progress'
                WHERE account=? AND order_id=? AND product=? AND quantity=?
                AND state='insufficient_balance' ''',
                (account, order_id, product, quantity)).rowcount == 1
        return db.execute("INSERT OR IGNORE INTO attempts VALUES (?,?,?,?,'in_progress')",
                          (account, order_id, product, quantity)).rowcount == 1


def state(account, order_id):
    with database() as db:
        row = db.execute('SELECT state FROM attempts WHERE account=? AND order_id=?',
                         (account, order_id)).fetchone()
        return row[0] if row else None


def finish(account, order_id, result):
    with database() as db:
        db.execute("UPDATE attempts SET state=? WHERE account=? AND order_id=? AND state='in_progress'",
                   (result, account, order_id))


def fetch_items(request, order_id, product, quantity, retry):
    """Only a documented rejection is retryable; ambiguous purchases need review."""
    external_id = f'funpay-{order_id}'

    def lookup():
        return request('GET', '/api/v1/orders/lookup', query=f'external_order_id={external_id}')

    if retry:
        response = lookup()
        if response is None:
            return 'insufficient_balance', None
        if response.status_code != 404:
            return 'review', None
    response = request('POST', '/api/v1/orders',
                       body={'product_id': product, 'quantity': quantity, 'external_order_id': external_id},
                       idempotency_key=f'idem-funpay-{order_id}')
    if response is None or response.status_code == 409:
        response = lookup()
    if response is None:
        return 'review', None
    try:
        data = response.json()
        if response.status_code == 402 and data.get('error', {}).get('code') == 'insufficient_balance':
            return 'insufficient_balance', None
        if response.status_code in (200, 201):
            records = data.get('data', {}).get('delivery', {}).get('items')
            if (isinstance(records, list) and len(records) == quantity
                    and all(isinstance(item, str) and item.strip() for item in records)):
                return 'in_progress', records
    except (TypeError, ValueError, AttributeError):
        pass
    return 'review', None
