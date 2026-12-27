"""Telegram stock alerts for offers fulfilled by FunPay itself."""
from __future__ import annotations

import configparser
import logging
import sqlite3
from contextlib import closing
from html import escape
from pathlib import Path
from threading import Thread
from time import sleep

from admin.services.delivery_mapping import atomic_write
from locales.localizer import Localizer

NAME = 'FunPay stock alerts'
VERSION = '1.0.0'
DESCRIPTION = 'Notify Telegram when built-in delivery stock runs low.'
CREDITS = 'Cardinal'
UUID = '36067acd-5b22-4bd4-8216-e96b78735fdd'
SETTINGS_PAGE = False
BIND_TO_DELETE = None
CONFIG = Path('configs/native_stock.cfg')
DB = Path('storage/cache/native_stock.sqlite3')
logger = logging.getLogger('FPC.native_stock')
_worker = None


def settings() -> dict:
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG, encoding='utf-8')
    return dict(enabled=cfg.getboolean('alerts', 'enabled', fallback=False),
                threshold=cfg.getint('alerts', 'threshold', fallback=1))


def save_settings(enabled: bool, threshold: int) -> None:
    if not 0 <= threshold <= 1_000_000:
        raise ValueError
    cfg = configparser.ConfigParser()
    cfg['alerts'] = {'enabled': str(enabled), 'threshold': str(threshold)}
    atomic_write(cfg, CONFIG)


def notify(cardinal, lot, node: int, threshold: int) -> bool:
    from tg_bot.utils import NotificationTypes
    text = Localizer().translate('ns_alert', escape((lot.description or '')[:250]),
                                 lot.amount, threshold, node, int(lot.id), int(lot.id))
    return bool(cardinal.telegram.send_notification(
        text, notification_type=NotificationTypes.important_announcement))


def check(cardinal) -> None:
    options = settings()
    if not options['enabled'] or cardinal.telegram is None:
        return
    account = cardinal.account
    threshold = options['threshold']
    DB.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(DB, isolation_level=None)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS inventory (
            seller INTEGER, offer INTEGER, node INTEGER, amount INTEGER, alerted INTEGER,
            PRIMARY KEY(seller,offer))""")
        # Sold-out offers disappear from the public profile. Revisit previously
        # stocked categories until the seller page confirms the new quantity.
        nodes = {r[0] for r in db.execute(
            'SELECT DISTINCT node FROM inventory WHERE seller=? AND (amount>0 OR alerted=0)', (account.id,))}
        try:
            lots = account.get_user(account.id, locale='en').get_lots()
            nodes.update(lot.subcategory.id for lot in lots if lot.auto and lot.subcategory
                         and lot.subcategory.type.name == 'COMMON')
        except Exception as exc:
            logger.warning('Offer discovery deferred (%s)', type(exc).__name__)
        for node in nodes:
            try:
                offers = account.get_my_subcategory_lots(node, locale='en')
            except Exception as exc:
                logger.warning('Stock check deferred for category %s (%s)', node, type(exc).__name__)
                continue
            for lot in offers:
                key = (account.id, int(lot.id))
                if not lot.auto:
                    db.execute('DELETE FROM inventory WHERE seller=? AND offer=?', key)
                    continue
                if type(lot.amount) is not int or lot.amount < 0:
                    continue
                previous = db.execute('SELECT alerted FROM inventory WHERE seller=? AND offer=?', key).fetchone()
                if not lot.active and (not previous or lot.amount > 0):
                    continue
                low = lot.amount <= threshold
                alerted = bool(low and previous and previous[0])
                db.execute('INSERT OR REPLACE INTO inventory VALUES (?,?,?,?,?)',
                           (*key, node, lot.amount, int(alerted)))
                if low and not alerted:
                    try:
                        if notify(cardinal, lot, node, threshold):
                            db.execute('UPDATE inventory SET alerted=1 WHERE seller=? AND offer=?', key)
                    except Exception as exc:
                        logger.warning('Low stock alert deferred for offer %s (%s)', lot.id, type(exc).__name__)


def start(cardinal) -> None:
    global _worker
    if _worker and _worker.is_alive():
        return

    def loop():
        while True:
            try:
                plugin = cardinal.plugins.get(UUID)
                if plugin and plugin.enabled:
                    check(cardinal)
            except Exception as exc:
                logger.warning('Native stock check deferred (%s)', type(exc).__name__)
            sleep(60)

    _worker = Thread(target=loop, name='native-stock-alerts', daemon=True)
    _worker.start()


BIND_TO_POST_INIT = [start]
