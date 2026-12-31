import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj

from unittest.mock import patch

from admin.services import delivery_mapping as mapping
from admin.services import twitch_pool as pool
from FunPayAPI.types import LotFields


class FakeFunPay:
    """Minimal FunPay native-stock simulator backed by real LotFields parsing."""

    def __init__(self, offer_id: int = 48673312, lines=None, auto_delivery: bool = True):
        self.offer_id = offer_id
        self.server_lines = list(lines or [])
        self.auto_delivery = auto_delivery
        self.active = True
        self.db_amount_override = None
        self.save_mode = 'ok'  # ok | timeout_applied | timeout_not_applied
        self.saves = []
        self.orders = {}
        self.sales_shortcuts = []

    def get_lot_fields(self, offer_id: int) -> LotFields:
        fields = {
            'offer_id': str(offer_id), 'node_id': '736', 'csrf_token': 'csrf',
            'price': '0.1', 'amount': str(len(self.server_lines)),
            'fields[summary][en]': 'Twitch 1000', 'fields[summary][ru]': 'Twitch 1000',
            'fields[desc][en]': 'Desc EN', 'fields[desc][ru]': 'Desc RU',
            'fields[payment_msg][en]': 'Pay EN', 'fields[payment_msg][ru]': 'Pay RU',
            'secrets': '\n'.join(self.server_lines),
        }
        if self.auto_delivery:
            fields['auto_delivery'] = 'on'
        if self.active:
            fields['active'] = 'on'
        db_amount = self.db_amount_override if self.db_amount_override is not None else len(self.server_lines)
        return LotFields(offer_id, fields, db_amount=db_amount)

    def save_lot(self, lf: LotFields, locale: str = 'en') -> None:
        payload = dict(lf.renew_fields().fields)
        self.saves.append(payload)
        apply = lambda: self._apply(payload)
        if self.save_mode == 'timeout_applied':
            apply()
            raise TimeoutError('timed out after apply')
        if self.save_mode == 'timeout_not_applied':
            raise TimeoutError('timed out before apply')
        apply()

    def _apply(self, payload: dict) -> None:
        raw = payload.get('secrets') or ''
        self.server_lines = [l for l in raw.split('\n') if l]
        self.active = payload.get('active') == 'on'

    def get_sales(self, **kwargs):
        return None, self.sales_shortcuts, 'en', {}

    def get_orders_by_ids(self, *ids, include_details=True, locale='en'):
        if not 1 <= len(ids) <= 10:
            raise ValueError('order_ids must contain 1–10 items')
        return {i: self.orders[i] for i in ids if i in self.orders}

    def get_order(self, order_id, **kwargs):
        return self.orders[order_id]


class TwitchNativeStockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for module, name, value in ((pool, 'DB_PATH', root / 'pool.db'), (mapping, 'API_CFG', root / 'api.cfg'),
                                    (mapping, 'AUTO_CFG', root / 'auto.cfg'), (mapping, 'PRODUCTS', root / 'products')):
            p = patch.object(module, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.native_offer_id = 48673312
        self.id = pool.configure(7, 'Twitch Native 1000', 'smmcost', '55', 100, 2, True,
                                 native_offer_id=self.native_offer_id, native_sync=True)
        self.creds = ['u1:pass1', 'u2:pass2', 'u3:pass3', 'u4:pass4']
        pool.import_accounts(self.id, '\n'.join(self.creds))

    def seed_reserve(self, creds):
        creds = list(creds)
        with pool.database() as db:
            for c in creds:
                db.execute("UPDATE accounts SET state='exported' WHERE pool=? AND username=?", (self.id, c.split(':')[0]))
        path = pool.stock_path(self.row())
        existing = [l for l in path.read_text().splitlines() if l.strip()] if path.exists() else []
        pool._atomic_stock_write(path, existing + [c for c in creds if c not in existing])

    def row(self):
        return pool.pools(7)[0]

    def states(self):
        with pool.database() as db:
            return {r['credential']: r['state'] for r in db.execute('SELECT credential,state FROM accounts').fetchall()}

    def test_model_b_maintains_reserve_and_native_targets_separately(self):
        self.seed_reserve(self.creds[:2])
        fp = FakeFunPay(lines=[])

        pool.sync_native_stock(fp, self.row())
        self.assertEqual(fp.server_lines, self.creds[:2])
        self.assertEqual(self.row()['ready'], 0)
        self.assertEqual(self.states()[self.creds[0]], 'native_stock')

        # Next cycle replenishes the local reserve by boosting queued accounts, without pushing extra to FunPay.
        sent = []
        def send(provider, params):
            sent.append(params)
            if params['action'] == 'services':
                value = [{'service': 55, 'name': 'Twitch Followers', 'category': 'Twitch', 'type': 'Default', 'min': '10', 'max': '1000'}]
            elif params['action'] == 'add':
                value = {'order': len([x for x in sent if x['action'] == 'add'])}
            else:
                value = {'status': 'Completed'}
            return Obj(status_code=200, json=lambda value=value: value)

        def due():
            with pool.database() as db:
                db.execute('UPDATE accounts SET next_check=0')

        pool.cycle(7, send, funpay_account=fp)
        due()
        pool.cycle(7, send, funpay_account=fp)  # boosts complete -> reserve refilled
        pool.cycle(7, send, funpay_account=fp)  # steady state

        self.assertEqual(fp.server_lines, self.creds[:2])
        self.assertEqual(len(fp.saves), 1)
        self.assertEqual(self.row()['ready'], 2)
        self.assertEqual(len([x for x in sent if x.get('action') == 'add']), 2)

    def test_sale_on_funpay_takes_from_reserve_marks_sold_and_boosts_replacement(self):
        self.seed_reserve(self.creds[:4])
        # Push 2 into FunPay native stock first (minimum=2).
        fp = FakeFunPay(lines=[])
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(fp.server_lines, self.creds[:2])

        # Refill local reserve up to 2 again (like pool would after boosts complete).
        self.seed_reserve([self.creds[2]])  # reserve has u3; pool would also boost a 4th
        # Simulate a FunPay sale: u1 line consumed by FunPay and delivered to buyer.
        fp.server_lines.remove(self.creds[0])
        fp.orders['ord1'] = Obj(order_secrets=[self.creds[0]])
        fp.sales_shortcuts = [Obj(id='ord1')]

        pool.cycle(7, self._send_mock(), funpay_account=fp)
        # u3 moved from reserve to FunPay so native stays at 2 lines: u2 + u3.
        self.assertEqual(fp.server_lines, [self.creds[1], self.creds[2]])
        st = self.states()
        self.assertEqual(st[self.creds[0]], 'sold')
        self.assertEqual(st[self.creds[2]], 'native_stock')
        self.assertEqual(st[self.creds[1]], 'native_stock')

        # Even after more cycles, the sold u1 credential never reappears on FunPay or in reserve.
        for _ in range(3):
            pool.cycle(7, self._send_mock(), funpay_account=fp)
        self.assertNotIn(self.creds[0], fp.server_lines)
        self.assertNotIn(self.creds[0].split(':')[0] + ':', pool.stock_path(self.row()).read_text())

    def _send_mock(self):
        def send(provider, params):
            value = [{'service': 55, 'name': 'Twitch', 'category': 'Twitch', 'type': 'Default', 'min': '10', 'max': '1000'}] if params['action'] == 'services' else {'status': 'In progress'}
            return Obj(status_code=200, json=lambda value=value: value)
        return send

    def test_existing_manual_lines_count_toward_minimum_and_amount_field_synced(self):
        pool.configure(7, 'Twitch Native 1000', 'smmcost', '55', 100, 3, True,
                       native_offer_id=self.native_offer_id, native_sync=True)
        self.seed_reserve(self.creds)
        manual = ['manualA:x', 'manualB:y']
        fp = FakeFunPay(lines=list(manual))
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(len(fp.server_lines), 3)
        self.assertEqual(fp.server_lines[:2], manual)
        payload = fp.saves[-1]
        self.assertEqual(int(payload['amount']), 3)
        self.assertEqual(payload['active'], 'on')
        self.assertEqual(payload['auto_delivery'], 'on')
        self.assertEqual(payload['fields[summary][en]'], 'Twitch 1000')
        # No further saves once at minimum.
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(len(fp.saves), 1)

    def test_reactivates_sold_out_offer_with_db_amount_zero(self):
        self.seed_reserve(self.creds[:2])
        fp = FakeFunPay(lines=[], auto_delivery=True)
        fp.active = False  # sold out offers report active=False and db_amount=0
        pool.sync_native_stock(fp, self.row())
        self.assertTrue(fp.active)
        self.assertEqual(fp.server_lines, self.creds[:2])

    def test_recently_delivered_secret_is_never_pushed_from_reserve(self):
        # u1 was somehow already delivered in an order while still marked exported locally (stale DB).
        self.seed_reserve(self.creds[:2])
        fp = FakeFunPay(lines=['other1:p'])
        fp.orders['ordX'] = Obj(order_secrets=[self.creds[0]])
        fp.sales_shortcuts = [Obj(id='ordX')]
        pool.sync_native_stock(fp, self.row())
        self.assertNotIn(self.creds[0], fp.server_lines)
        self.assertIn(self.creds[1], fp.server_lines)

    def test_timeout_after_apply_verified_no_duplicates_or_loss(self):
        self.seed_reserve(self.creds[:2])
        fp = FakeFunPay(lines=[])
        fp.save_mode = 'timeout_applied'
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(fp.server_lines, self.creds[:2])
        self.assertEqual(self.states()[self.creds[0]], 'native_stock')
        self.assertEqual(self.row()['ready'], 0)
        self.assertEqual(self.row()['last_error'], '')
        # Retry after ambiguous save must not duplicate lines.
        fp.save_mode = 'ok'
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(fp.server_lines.count(self.creds[0]), 1)
        self.assertEqual(len(fp.saves), 1)

    def test_timeout_before_apply_returns_accounts_to_reserve(self):
        self.seed_reserve(self.creds[:2])
        fp = FakeFunPay(lines=[])
        fp.save_mode = 'timeout_not_applied'
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(fp.server_lines, [])
        self.assertEqual(self.row()['ready'], 2)
        self.assertEqual(self.states()[self.creds[0]], 'exported')
        self.assertEqual(self.row()['last_error'], '')

    def test_crash_in_pushing_native_recovers_from_server_state(self):
        self.seed_reserve(self.creds[:2])
        with pool.database() as db:
            db.execute("UPDATE accounts SET state='pushing_native' WHERE username='u1'")
            db.execute("UPDATE accounts SET state='pushing_native' WHERE username='u2'")
        pool._remove_from_local_file(self.row(), {self.creds[0], self.creds[1]})
        # u2 made it onto FunPay before crash; u1 did not.
        fp = FakeFunPay(lines=[self.creds[1], 'extra:1'])
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(self.states()[self.creds[1]], 'native_stock')
        self.assertEqual(self.states()[self.creds[0]], 'exported')
        self.assertIn(self.creds[0], pool.stock_path(self.row()).read_text())
        self.assertEqual(fp.server_lines.count(self.creds[1]), 1)

    def test_auto_delivery_off_sets_clear_error_keeps_reserve_and_recovers(self):
        self.seed_reserve(self.creds[:2])
        fp = FakeFunPay(lines=[], auto_delivery=False)
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(self.row()['last_error'], 'native_auto')
        self.assertEqual(self.row()['ready'], 2)
        self.assertEqual(fp.server_lines, [])
        fp.auto_delivery = True
        pool.sync_native_stock(fp, self.row())
        self.assertEqual(self.row()['last_error'], '')
        self.assertEqual(fp.server_lines, self.creds[:2])

    def test_configure_validation_and_disable_auto_delivery_config(self):
        with self.assertRaisesRegex(ValueError, 'tp_invalid'):
            pool.configure(7, 'Twitch Other', 'smmcost', '55', 100, 2, True, native_offer_id=0, native_sync=True)
        _, auto = mapping.read_configs()
        self.assertEqual(auto['Twitch Native 1000']['disableAutoDelivery'], '1')
        pool.configure(7, 'Twitch Native 1000', 'smmcost', '55', 100, 2, True, native_offer_id=0, native_sync=False)
        _, auto = mapping.read_configs()
        self.assertEqual(auto['Twitch Native 1000']['disableAutoDelivery'], '0')

    def test_existing_db_without_native_columns_migrates_cleanly(self):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(pool.DB_PATH)) as db, db:
            db.execute('DROP TABLE pools')
            db.execute('CREATE TABLE pools (id INTEGER PRIMARY KEY, account INTEGER NOT NULL, title TEXT UNIQUE NOT NULL, '
                       'provider TEXT NOT NULL, service TEXT NOT NULL, quantity INTEGER NOT NULL, minimum INTEGER NOT NULL, '
                       'enabled INTEGER NOT NULL DEFAULT 0, filename TEXT NOT NULL, last_error TEXT NOT NULL DEFAULT \'\', '
                       'notified_error TEXT NOT NULL DEFAULT \'\')')
        with pool.database() as db:
            cols = {r[1] for r in db.execute('PRAGMA table_info(pools)').fetchall()}
        self.assertIn('native_offer_id', cols)
        self.assertIn('native_sync', cols)


if __name__ == '__main__':
    unittest.main()
