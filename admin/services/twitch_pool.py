"""Durable Twitch preparation queue; credentials never leave Cardinal for SMM calls."""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

import requests
from plugins.providers import smm

from admin.services import delivery_mapping as mapping
from Utils.delivery_tools import stock_delivery_lock
from plugins.providers.base import get_credentials

DB_PATH = Path('storage/cache/twitch_pool.sqlite3')
logger = logging.getLogger('FPC.twitch_pool')


@contextmanager
def database() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(DB_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    os.chmod(DB_PATH, 0o600)
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute('''CREATE TABLE IF NOT EXISTS pools (
                id INTEGER PRIMARY KEY, account INTEGER NOT NULL, title TEXT UNIQUE NOT NULL,
                provider TEXT NOT NULL, service TEXT NOT NULL, quantity INTEGER NOT NULL,
                minimum INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
                filename TEXT NOT NULL, last_error TEXT NOT NULL DEFAULT '',
                notified_error TEXT NOT NULL DEFAULT '')''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(pools)').fetchall()}
            for name, ddl in (('native_offer_id', 'INTEGER NOT NULL DEFAULT 0'),
                              ('native_sync', 'INTEGER NOT NULL DEFAULT 0')):
                if name not in columns:
                    try:
                        db.execute(f'ALTER TABLE pools ADD COLUMN {name} {ddl}')
                    except sqlite3.OperationalError:
                        pass
            db.execute('''CREATE TABLE IF NOT EXISTS native_sold_lines (
                line TEXT PRIMARY KEY, added_at REAL NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY, pool INTEGER NOT NULL, username TEXT COLLATE NOCASE UNIQUE NOT NULL,
                credential TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
                provider TEXT, service TEXT, quantity INTEGER, supplier_order TEXT,
                next_check REAL NOT NULL DEFAULT 0)''')
            yield db
    finally:
        db.close()


def request(provider: str, params: dict) -> requests.Response | None:
    credentials = get_credentials(provider)
    key = next((v.get('api_key') for v in credentials if v.get('api_key')), '')
    if not key or provider not in smm.panels():
        return None
    try:
        return smm.post(smm.panels()[provider], {**params, 'key': key}, (10, 30))
    except requests.RequestException:
        return None


def stock_path(pool: dict) -> Path:
    filename = pool['filename']
    if not filename or Path(filename).name != filename or '\\' in filename:
        raise ValueError('tp_mapping_error')
    return mapping.PRODUCTS / filename


def mapping_valid(pool: dict) -> bool:
    api, auto = mapping.read_configs()
    title = pool['title']
    return (title in api and title in auto and api[title].get('provider') == 'twitch_pool'
            and api[title].get('product_id') == str(pool['id'])
            and api[title].getboolean('enabled', fallback=False)
            and not auto[title].getboolean('disable', fallback=False)
            and auto[title].get('productsFileName') == pool['filename'])


def ready_count(pool: dict) -> int:
    with stock_delivery_lock(pool['filename']):
        path = stock_path(pool)
        return sum(bool(line.strip()) for line in path.read_text(encoding='utf-8').splitlines()) if path.exists() else 0


def configure(account: int, title: str, provider: str, service: str,
              quantity: int, minimum: int, enabled: bool,
              native_offer_id: int = 0, native_sync: bool = False) -> int:
    title, service = title.strip(), service.strip()
    native_offer_id = int(native_offer_id or 0)
    if (provider not in smm.panels() or not re.fullmatch(r'[1-9][0-9]{0,9}', service)
            or not 1 <= quantity <= 1000000 or not 1 <= minimum <= 100
            or native_offer_id < 0 or (native_sync and native_offer_id <= 0)
            or not title or len(title) > 200 or any(ord(c) < 32 for c in title)):
        raise ValueError('tp_invalid')
    api, auto = mapping.read_configs()
    with database() as db:
        existing = db.execute('SELECT * FROM pools WHERE title=?', (title,)).fetchone()
        if existing and existing['account'] != account:
            raise ValueError('tp_mapping_error')
        if title in api and (api[title].get('provider') != 'twitch_pool' or
                             not existing or api[title].get('product_id') != str(existing['id'])):
            raise ValueError('tp_mapping_error')
        if title in auto and auto[title].get('productsFileName'):
            filename = auto[title]['productsFileName']
            if any(s != title and auto[s].get('productsFileName') == filename for s in auto):
                raise ValueError('tp_mapping_error')
        db.execute('''INSERT INTO pools(account,title,provider,service,quantity,minimum,enabled,filename,native_offer_id,native_sync)
            VALUES(?,?,?,?,?,?,?,'',?,?) ON CONFLICT(title) DO UPDATE SET
            provider=excluded.provider,service=excluded.service,quantity=excluded.quantity,
            minimum=excluded.minimum,enabled=excluded.enabled,last_error='',notified_error='',
            native_offer_id=excluded.native_offer_id,native_sync=excluded.native_sync''',
            (account, title, provider, service, quantity, minimum, int(enabled), native_offer_id, int(native_sync)))
        pool_id = db.execute('SELECT id FROM pools WHERE title=?', (title,)).fetchone()[0]
        mapping.save_delivery_mapping(title, 'twitch_pool', str(pool_id), True, delivery_format='')
        _, auto_cfg = mapping.read_configs()
        auto_cfg[title]['disableAutoDelivery'] = '1' if native_sync else '0'
        mapping.atomic_write(auto_cfg, mapping.AUTO_CFG)
        _, current = mapping.read_configs()
        db.execute('UPDATE pools SET filename=? WHERE id=?', (current[title]['productsFileName'], pool_id))
    return pool_id


def import_accounts(pool_id: int, text: str) -> int:
    records = []
    names = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        pieces = line.split(':')
        if (len(pieces) not in (2, 3) or not re.fullmatch(r'[A-Za-z0-9_]{1,25}', pieces[0])
                or not all(pieces) or len(line) > 4096 or any(ord(c) < 32 for c in line)):
            raise ValueError('tp_accounts_invalid')
        if pieces[0].casefold() in names:
            raise ValueError('tp_duplicate')
        names.add(pieces[0].casefold())
        records.append((pool_id, pieces[0], line))
    if not 1 <= len(records) <= 10000:
        raise ValueError('tp_accounts_invalid')
    for item in pools():
        path = stock_path(item)
        with stock_delivery_lock(item['filename']):
            if path.exists() and any(line.split(':', 1)[0].casefold() in names for line in path.read_text(encoding='utf-8').splitlines() if line.strip()):
                raise ValueError('tp_duplicate')
    try:
        with database() as db:
            if not db.execute('SELECT id FROM pools WHERE id=?', (pool_id,)).fetchone():
                raise ValueError('tp_invalid')
            db.executemany('INSERT INTO accounts(pool,username,credential) VALUES(?,?,?)', records)
            db.execute("UPDATE pools SET last_error='',notified_error='' WHERE id=? AND last_error='empty'", (pool_id,))
    except sqlite3.IntegrityError:
        raise ValueError('tp_duplicate') from None
    return len(records)


def ready_inventory(pool: dict) -> list[dict]:
    """Expose full credentials of accounts still present in the delivery file."""
    with stock_delivery_lock(pool['filename']):
        path = stock_path(pool)
        if not path.exists():
            return []
        names = {line.partition(':')[0].casefold(): line for line in path.read_text(encoding='utf-8').splitlines()
                 if ':' in line}
        with database() as db:
            rows = []
            for row in db.execute(
                    "SELECT id,username,credential,state FROM accounts WHERE pool=? AND state IN ('exported','retiring') ORDER BY id",
                    (pool['id'],)):
                if row['username'].casefold() in names:
                    item = dict(row)
                    item['credential'] = names[row['username'].casefold()]
                    rows.append(item)
            return rows


def request_removal(pool_id: int, account_id: int) -> None:
    request_removals(pool_id, [account_id])


def request_removals(pool_id: int, account_ids: list[int]) -> None:
    selected = set(account_ids)
    if not selected or len(selected) != len(account_ids):
        raise ValueError('tp_stale')
    with database() as db:
        row = db.execute('SELECT * FROM pools WHERE id=?', (pool_id,)).fetchone()
    if not row or not mapping_valid(row):
        raise ValueError('tp_mapping_error')
    available = {item['id'] for item in ready_inventory(row) if item['state'] == 'exported'}
    if not selected <= available:
        raise ValueError('tp_stale')
    with database() as db:
        changed = db.executemany(
            "UPDATE accounts SET state='retiring' WHERE pool=? AND id=? AND state='exported'",
            [(pool_id, item_id) for item_id in selected])
        # A concurrent request taking even one row invalidates the whole selection.
        if changed.rowcount != len(selected):
            raise ValueError('tp_stale')


def remove_requested(pool: dict) -> None:
    # File mutations run only in Cardinal, where the delivery lock is shared.
    with database() as db:
        rows = db.execute("SELECT id,credential FROM accounts WHERE pool=? AND state='retiring'",
                          (pool['id'],)).fetchall()
    if not rows:
        return
    with stock_delivery_lock(pool['filename']):
        path = stock_path(pool)
        lines = path.read_text(encoding='utf-8').splitlines(keepends=True)
        targets = {row['credential'] for row in rows}
        kept = [line for line in lines if line.rstrip('\r\n') not in targets]
        if len(kept) != len(lines):
            fd, name = tempfile.mkstemp(dir=path.parent, prefix='.twitch-stock-')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    stream.writelines(kept)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, path)
            finally:
                Path(name).unlink(missing_ok=True)
        with database() as db:
            db.executemany("UPDATE accounts SET state='removed' WHERE id=? AND state='retiring'",
                           [(row['id'],) for row in rows])


def pools(account: int | None = None) -> list[dict]:
    with database() as db:
        rows = db.execute('SELECT * FROM pools' + (' WHERE account=?' if account is not None else '') + ' ORDER BY id',
                          (account,) if account is not None else ()).fetchall()
        result = []
        for row in rows:
            pool = dict(row)
            pool['counts'] = dict(db.execute('SELECT state,COUNT(*) FROM accounts WHERE pool=? GROUP BY state', (row['id'],)).fetchall())
            pool['ready'] = ready_count(pool)
            pool['jobs'] = [dict(job) for job in db.execute("SELECT id,username,state,supplier_order,provider,service,quantity FROM accounts WHERE pool=? AND state NOT IN ('queued','exported','invalid','retiring','removed','native_stock','sold') ORDER BY state IN ('partial','canceled') DESC,id", (row['id'],))]
            pool['native_deployed'] = pool['counts'].get('native_stock', 0)
            result.append(pool)
        return result


def set_error(pool_id: int, error: str) -> None:
    with database() as db:
        db.execute('UPDATE pools SET last_error=? WHERE id=?', (error, pool_id))


def service_available(pool: dict, send: Callable) -> bool:
    response = send(pool['provider'], {'action': 'services'})
    if response is None or response.status_code != 200:
        return False
    try:
        services = response.json()
        if not isinstance(services, list):
            return False
        item = next((v for v in services if str(v.get('service')) == pool['service']), None)
        return bool(item and str(item.get('type')).casefold() == 'default'
                    and 'twitch' in (str(item.get('name')) + ' ' + str(item.get('category'))).casefold()
                    and int(item['min']) <= pool['quantity'] <= int(item['max']))
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def publish_completed(pool: dict) -> None:
    if not mapping_valid(pool):
        return
    with stock_delivery_lock(pool['filename']):
        with database() as db:
            rows = db.execute("SELECT * FROM accounts WHERE pool=? AND state='completed'", (pool['id'],)).fetchall()
        for row in rows:
            with database() as db:
                if db.execute("UPDATE accounts SET state='publishing' WHERE id=? AND state='completed'", (row['id'],)).rowcount != 1:
                    continue
            # Persist publishing first: a crash leaves a reviewable record, never
            # an automatic second append after an account may already have sold.
            path = stock_path(pool)
            path.parent.mkdir(parents=True, exist_ok=True)
            before = path.read_text(encoding='utf-8') if path.exists() else ''
            if any(line.split(':', 1)[0].casefold() == row['username'].casefold() for line in before.splitlines() if line.strip()):
                set_error(pool['id'], 'review')
                continue
            fd, name = tempfile.mkstemp(dir=path.parent, prefix='.twitch-stock-')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    stream.write(before.rstrip('\n') + ('\n' if before.strip() else '') + row['credential'] + '\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, path)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
            with database() as db:
                db.execute("UPDATE accounts SET state='exported' WHERE id=? AND state='publishing'", (row['id'],))


def review_account(pool_id: int, job_id: int, order: str, original_provider: str,
                   action: str, provider: str = '', service: str = '', quantity: int = 0,
                   send: Callable | None = None) -> None:
    """Resolve a specific terminal attempt once, even on duplicate form submissions."""
    send = send or request
    with database() as db:
        pool = db.execute("SELECT * FROM pools WHERE id=?", (pool_id,)).fetchone()
        job = db.execute("SELECT * FROM accounts WHERE id=? AND pool=?", (job_id, pool_id)).fetchone()
    if (not pool or not job or job['state'] not in ('partial', 'canceled')
            or job['supplier_order'] != order or job['provider'] != original_provider
            or action not in ('invalid', 'complete', 'retry')):
        raise ValueError('tp_stale')
    if action != 'invalid' and not mapping_valid(pool):
        raise ValueError('tp_mapping_error')
    if action == 'retry':
        if (not pool['enabled'] or provider not in smm.panels() or not 1 <= quantity <= 1000000
                or not re.fullmatch(r'[1-9][0-9]{0,9}', service)
                or not service_available(dict(provider=provider, service=service, quantity=quantity), send)):
            raise ValueError('tp_retry_invalid')
    state = {'invalid': 'invalid', 'complete': 'completed', 'retry': 'retrying'}[action]
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if action == 'retry' and not db.execute('SELECT enabled FROM pools WHERE id=?', (pool_id,)).fetchone()[0]:
            raise ValueError('tp_retry_invalid')
        changed = db.execute("""UPDATE accounts SET state=? WHERE id=? AND pool=? AND state=?
            AND supplier_order=? AND provider=?""", (state, job_id, pool_id, job['state'], order, original_provider))
        if not changed.rowcount:
            raise ValueError('tp_stale')
    # Only Cardinal writes the stock file, using the same lock as buyer delivery.
    if action != 'retry':
        return
    try:
        response = send(provider, {'action': 'add', 'service': service, 'quantity': quantity,
                                   'link': 'https://www.twitch.tv/' + job['username']})
        data = response.json() if response is not None and response.status_code == 200 else None
    except Exception:
        data = None
    if isinstance(data, dict) and data.get('error') and not data.get('order'):
        with database() as db:
            db.execute("UPDATE accounts SET state=? WHERE id=? AND state='retrying'", (job['state'], job_id))
        raise ValueError('tp_retry_rejected')
    new_order = str(data.get('order', '')) if isinstance(data, dict) else ''
    accepted = bool(re.fullmatch('[1-9][0-9]*', new_order))
    with database() as db:
        db.execute("""UPDATE accounts SET state=?, provider=?, service=?, quantity=?, supplier_order=?,
                      next_check=? WHERE id=? AND state='retrying'""",
                   ('pending' if accepted else 'review', provider, service, quantity,
                    new_order if accepted else None, time.time()+60, job_id))
    if not accepted:
        raise ValueError('tp_error_review')


def _atomic_stock_write(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.twitch-stock-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(''.join(line + '\n' for line in lines))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _file_credentials(pool: dict) -> set[str]:
    with stock_delivery_lock(pool['filename']):
        path = stock_path(pool)
        lines = path.read_text(encoding='utf-8').splitlines() if path.exists() else []
        return {line.strip() for line in lines if line.strip()}


def _remove_from_local_file(pool: dict, credentials: set[str]) -> None:
    if not credentials:
        return
    with stock_delivery_lock(pool['filename']):
        path = stock_path(pool)
        lines = [line for line in (path.read_text(encoding='utf-8').splitlines() if path.exists() else [])
                 if line.strip() and line.strip() not in credentials]
        _atomic_stock_write(path, lines)


def _restore_to_local_file(pool: dict, rows: list[dict]) -> None:
    if not rows:
        return
    credentials = [row['credential'] for row in rows]
    with database() as db:
        sold = {r[0] for r in db.execute('SELECT line FROM native_sold_lines WHERE line IN (%s)' %
                                         ','.join('?' * len(credentials)), credentials).fetchall()}
        sold_users = {r[0].split(':', 1)[0].casefold() for r in sold}
    with stock_delivery_lock(pool['filename']):
        path = stock_path(pool)
        lines = [line for line in (path.read_text(encoding='utf-8').splitlines() if path.exists() else []) if line.strip()]
        present_users = {line.split(':', 1)[0].casefold() for line in lines}
        for row in rows:
            cred = row['credential']
            username = row['username'].casefold()
            if cred in sold or username in sold_users:
                with database() as db:
                    db.execute("UPDATE accounts SET state='sold' WHERE id=? AND pool=? AND state='pushing_native'",
                               (row['id'], pool['id']))
                continue
            if username not in present_users and cred not in lines:
                lines.append(cred)
                present_users.add(username)
            with database() as db:
                db.execute("UPDATE accounts SET state='exported' WHERE id=? AND pool=? AND state='pushing_native'",
                           (row['id'], pool['id']))
        _atomic_stock_write(path, lines)


def record_order_secrets(orders: dict) -> None:
    lines = set()
    for order in (orders or {}).values():
        for secret in (getattr(order, 'order_secrets', None) or []):
            value = str(secret or '').strip()
            if value:
                lines.add(value)
    if lines:
        with database() as db:
            db.executemany('INSERT OR IGNORE INTO native_sold_lines(line,added_at) VALUES(?,?)',
                           [(line, time.time()) for line in lines])


def refresh_sold_lines(account) -> None:
    """Cache exact FunPay-delivered secret lines from recent orders to avoid re-listing."""
    _, sales, _, _ = account.get_sales(include_paid=True, include_closed=True, locale='en')
    ids = [s.id for s in sales[:20] if getattr(s, 'id', None)]
    # FunPayAPI get_orders_by_ids accepts at most 10 order IDs per runner request.
    for start in range(0, len(ids), 10):
        chunk = ids[start:start + 10]
        record_order_secrets(account.get_orders_by_ids(*chunk, include_details=True, locale='en'))


def _sold_set(credentials: list[str]) -> set[str]:
    if not credentials:
        return set()
    with database() as db:
        return {r[0] for r in db.execute('SELECT line FROM native_sold_lines WHERE line IN (%s)' %
                                         ','.join('?' * len(credentials)), credentials).fetchall()}


def sync_native_stock(account, pool: dict) -> None:
    """Model B: keep pool.minimum lines in FunPay native stock while keeping minimum local reserve.

    Existing manual lines in FunPay `secrets` count toward minimum and are never removed by us.
    Pool accounts placed into FunPay stock become 'native_stock' and are never returned to reserve;
    once absent from FunPay stock they become 'sold' and can never be listed again.
    """
    offer_id = int(pool.get('native_offer_id') or 0)
    if not pool.get('native_sync') or offer_id <= 0:
        return
    try:
        lf = account.get_lot_fields(offer_id)
        if not lf.auto_delivery:
            if pool.get('last_error') != 'native_auto':
                set_error(pool['id'], 'native_auto')
            return
        server_lines = [line.strip() for line in lf.secrets if line and line.strip()]
        server_set = set(server_lines)

        # Recover any interrupted previous push before normal reconciliation.
        with database() as db:
            pushing = [dict(r) for r in db.execute(
                "SELECT id,username,credential FROM accounts WHERE pool=? AND state='pushing_native'",
                (pool['id'],)).fetchall()]
            native_rows = [dict(r) for r in db.execute(
                "SELECT id,username,credential FROM accounts WHERE pool=? AND state='native_stock'",
                (pool['id'],)).fetchall()]
        if pushing:
            present_ids = [r['id'] for r in pushing if r['credential'] in server_set]
            absent_rows = [r for r in pushing if r['credential'] not in server_set]
            if present_ids:
                with database() as db:
                    db.executemany("UPDATE accounts SET state='native_stock' WHERE id=? AND pool=? AND state='pushing_native'",
                                   [(i, pool['id']) for i in present_ids])
            _restore_to_local_file(pool, absent_rows)
        missing_native = [r for r in native_rows if r['credential'] not in server_set]
        if missing_native:
            _remove_from_local_file(pool, {r['credential'] for r in missing_native})
            ids = [r['id'] for r in missing_native]
            with database() as db:
                db.executemany("UPDATE accounts SET state='sold' WHERE id=? AND pool=? AND state='native_stock'",
                               [(i, pool['id']) for i in ids])

        if pool.get('last_error') == 'native_auto':
            with database() as db:
                db.execute("UPDATE pools SET last_error='' WHERE id=? AND last_error='native_auto'", (pool['id'],))

        deficit = pool['minimum'] - len(server_lines)
        if deficit <= 0:
            return

        # Refresh exact sold secrets best-effort so a sold line never gets pushed back.
        try:
            refresh_sold_lines(account)
        except Exception as exc:
            logger.warning('Native sold-line refresh deferred (%s).', type(exc).__name__)

        in_file = _file_credentials(pool)
        with database() as db:
            candidates = [dict(r) for r in db.execute(
                "SELECT id,username,credential FROM accounts WHERE pool=? AND state='exported' ORDER BY id",
                (pool['id'],)).fetchall()]
        sold_set = _sold_set([r['credential'] for r in candidates])
        chosen = []
        for row in candidates:
            if row['credential'] not in in_file or row['credential'] in server_set or row['credential'] in sold_set:
                continue
            with database() as db:
                changed = db.execute("UPDATE accounts SET state='pushing_native' WHERE id=? AND pool=? AND state='exported'",
                                     (row['id'], pool['id'])).rowcount
            if changed:
                chosen.append(row)
            if len(chosen) >= deficit:
                break
        if not chosen:
            return

        _remove_from_local_file(pool, {r['credential'] for r in chosen})
        additions = [r['credential'] for r in chosen
                     if r['credential'] not in server_set and r['credential'] not in _sold_set([r['credential'] for r in chosen])]
        final_lines = list(server_lines) + additions
        try:
            lf.secrets = final_lines
            lf.amount = len(final_lines)
            lf.auto_delivery = True
            # Sold-out native lots report active=False when their stock hits zero;
            # reactivate empty-stock offers we just refilled, while respecting a
            # manual pause made while stock is still present.
            lf.active = bool(lf.active or not server_lines)
            account.save_lot(lf, locale='en')
        except Exception as exc:
            logger.warning('Native stock save needs verification (%s).', type(exc).__name__)

        # Verify on the server regardless of whether save_lot raised or timed out.
        after = account.get_lot_fields(offer_id)
        after_lines = {line.strip() for line in after.secrets if line and line.strip()}
        pushed_ids = [r['id'] for r in chosen if r['credential'] in after_lines]
        unpushed = [r for r in chosen if r['credential'] not in after_lines]
        if pushed_ids:
            with database() as db:
                db.executemany("UPDATE accounts SET state='native_stock' WHERE id=? AND pool=? AND state='pushing_native'",
                               [(i, pool['id']) for i in pushed_ids])
        _restore_to_local_file(pool, unpushed)
        logger.info('Native stock sync for offer %s: pushed %d accounts, native target %d.',
                    offer_id, len(pushed_ids), pool['minimum'])
    except Exception as exc:
        # Never poison SMM pool last_error for transient FunPay read errors; retry next cycle.
        logger.warning('Native stock sync deferred for offer %s (%s).', offer_id, type(exc).__name__)


def cycle(account: int, send: Callable | None = None, funpay_account=None) -> None:
    send = send or request
    for pool in pools(account):
        try:
            if not mapping_valid(pool):
                set_error(pool['id'], 'mapping')
                continue
            remove_requested(pool)
            with database() as db:
                jobs = db.execute("SELECT * FROM accounts WHERE pool=? AND (state='pending' OR (state='review' AND supplier_order IS NOT NULL)) AND next_check<=?", (pool['id'], time.time())).fetchall()
            for job in jobs:
                with database() as db:
                    claimed = db.execute("UPDATE accounts SET next_check=? WHERE id=? AND state=? AND supplier_order=? AND next_check<=?", (time.time()+60, job['id'], job['state'], job['supplier_order'], time.time())).rowcount
                if not claimed:
                    continue
                response = send(job['provider'], {'action': 'status', 'order': job['supplier_order']})
                if response is None or response.status_code != 200:
                    continue
                try:
                    status = str(response.json().get('status', '')).casefold().strip()
                except (ValueError, TypeError, AttributeError):
                    continue
                target = {'completed': 'completed', 'partial': 'partial', 'cancelled': 'canceled',
                          'canceled': 'canceled', 'failed': 'review', 'error': 'review'}.get(status)
                if target:
                    with database() as db:
                        db.execute("UPDATE accounts SET state=? WHERE id=? AND state=? AND supplier_order=? AND provider=?",
                                   (target, job['id'], job['state'], job['supplier_order'], job['provider']))
            publish_completed(pool)
            if funpay_account is not None and pool.get('native_sync') and pool.get('native_offer_id'):
                sync_native_stock(funpay_account, pool)
            with database() as db:
                db.execute('BEGIN IMMEDIATE')
                uncertain = db.execute("SELECT COUNT(*) FROM accounts WHERE pool=? AND state IN ('creating','publishing','review')", (pool['id'],)).fetchone()[0]
                if uncertain:
                    db.execute("UPDATE pools SET last_error='review' WHERE id=? AND last_error IN ('','worker','review')", (pool['id'],))
                    continue
                # Release legacy pool-wide holds only after all ambiguous outcomes are resolved.
                db.execute("UPDATE pools SET last_error='',notified_error='' WHERE id=? AND last_error='review'", (pool['id'],))
                current = db.execute('SELECT * FROM pools WHERE id=?', (pool['id'],)).fetchone()
            if not current['enabled'] or current['last_error']:
                continue
            # A few preparations per cycle, counting pending jobs toward the floor.
            for _ in range(3):
                with stock_delivery_lock(pool['filename']):
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        current = db.execute('SELECT enabled,last_error FROM pools WHERE id=?', (pool['id'],)).fetchone()
                        if not current['enabled'] or current['last_error']:
                            break
                        reserved = db.execute("SELECT COUNT(*) FROM accounts WHERE pool=? AND state IN ('creating','pending','completed','publishing','review','retrying')", (pool['id'],)).fetchone()[0]
                        if ready_count(pool)+reserved >= pool['minimum']:
                            break
                        row = db.execute("SELECT id,username FROM accounts WHERE pool=? AND state='queued' ORDER BY id LIMIT 1", (pool['id'],)).fetchone()
                        if not row:
                            set_low = True
                        else:
                            set_low = False
                    if set_low:
                        set_error(pool['id'], 'empty')
                        break
                    if not service_available(pool, send):
                        set_error(pool['id'], 'service')
                        break
                    with database() as db:
                        db.execute('BEGIN IMMEDIATE')
                        latest = db.execute('SELECT * FROM pools WHERE id=?', (pool['id'],)).fetchone()
                        reserved = db.execute("SELECT COUNT(*) FROM accounts WHERE pool=? AND state IN ('creating','pending','completed','publishing','review','retrying')", (pool['id'],)).fetchone()[0]
                        if (not latest['enabled'] or latest['last_error'] or
                                any(latest[k] != pool[k] for k in ('provider','service','quantity','minimum')) or
                                ready_count(pool)+reserved >= latest['minimum']):
                            break
                        claimed = db.execute("UPDATE accounts SET state='creating',provider=?,service=?,quantity=? WHERE id=? AND state='queued'", (pool['provider'], pool['service'], pool['quantity'], row['id'])).rowcount
                    if not claimed:
                        continue
                # Only a username-derived public URL is sent to the SMM provider.
                response = send(pool['provider'], {'action': 'add', 'service': pool['service'],
                                'link': 'https://www.twitch.tv/'+row['username'], 'quantity': pool['quantity']})
                try:
                    data = response.json() if response is not None and response.status_code == 200 else None
                except ValueError:
                    data = None
                if isinstance(data, dict) and data.get('error'):
                    with database() as db:
                        db.execute("UPDATE accounts SET state='queued' WHERE id=? AND state='creating'", (row['id'],))
                    set_error(pool['id'], 'rejected')
                    break
                order = data.get('order') if isinstance(data, dict) else None
                if not isinstance(order, bool) and str(order or '').isdigit() and int(order) > 0:
                    with database() as db:
                        db.execute("UPDATE accounts SET state='pending',supplier_order=?,next_check=? WHERE id=? AND state='creating'", (str(order), time.time()+60, row['id']))
                else:
                    with database() as db:
                        db.execute("UPDATE accounts SET state='review' WHERE id=? AND state='creating'", (row['id'],))
                    set_error(pool['id'], 'review')
                    break
        except Exception:
            # No raw provider payloads or credential-bearing exceptions in logs/UI.
            set_error(pool['id'], 'worker')
