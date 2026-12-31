"""Replenish prepared Twitch accounts without blocking buyer delivery handlers."""
from __future__ import annotations

import logging
from html import escape
from threading import Event, Thread
from typing import TYPE_CHECKING

from admin.services import twitch_pool as pool
from locales.localizer import Localizer

if TYPE_CHECKING:
    from cardinal import Cardinal

NAME = 'Twitch Account Replenishment'
VERSION = '1.0.0'
DESCRIPTION = 'Prepare uploaded Twitch accounts through an SMM panel and replenish delivery stock.'
CREDITS = 'Cardinal'
UUID = '82a4f51d-5806-4bdd-b646-a467af03e169'
SETTINGS_PAGE = False
BIND_TO_DELETE = None
logger = logging.getLogger('FPC.twitch_pool')
_wake = Event()
_worker: Thread | None = None


def notify_errors(cardinal: Cardinal) -> None:
    if cardinal.telegram is None:
        return
    from tg_bot.utils import NotificationTypes
    for item in pool.pools(cardinal.account.id):
        if not item['last_error'] or item['last_error'] == item['notified_error']:
            continue
        text = Localizer().translate('tp_alert', escape(item['title']),
            Localizer().translate('tp_error_'+item['last_error']))
        cardinal.telegram.send_notification(text, notification_type=NotificationTypes.important_announcement)
        with pool.database() as db:
            db.execute('UPDATE pools SET notified_error=? WHERE id=? AND last_error=?',
                       (item['last_error'], item['id'], item['last_error']))


def wake_after_delivery(cardinal: Cardinal, event) -> None:
    if getattr(event, 'delivered', False):
        _wake.set()


def wake_after_order(cardinal: Cardinal, event) -> None:
    """FunPay native sales skip local delivery, so wake on new orders to refill native stock fast."""
    _wake.set()


def start(cardinal: Cardinal) -> None:
    global _worker
    if _worker is not None and _worker.is_alive():
        return
    def loop() -> None:
        while True:
            try:
                plugin = cardinal.plugins.get(UUID)
                if plugin is not None and plugin.enabled:
                    pool.cycle(cardinal.account.id, funpay_account=cardinal.account)
                    notify_errors(cardinal)
            except Exception as exc:
                logger.warning('Twitch replenishment cycle deferred (%s).', type(exc).__name__)
            _wake.wait(30)
            _wake.clear()
    _worker = Thread(target=loop, name='twitch-replenishment', daemon=True)
    _worker.start()


BIND_TO_POST_INIT = [start]
BIND_TO_POST_DELIVERY = [wake_after_delivery]
BIND_TO_NEW_ORDER = [wake_after_order]
