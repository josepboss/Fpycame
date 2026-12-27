"""Monitor imported supplier products in Cardinal's existing background process."""
from __future__ import annotations

import logging
import time
from html import escape
from threading import Thread
from time import sleep
from typing import TYPE_CHECKING

from admin.services.offer_stock import check_stock, migrate_publications, sync_metadata, database, action_lock
from locales.localizer import Localizer

if TYPE_CHECKING:
    from cardinal import Cardinal

NAME = "Imported Offer Stock Monitor"
VERSION = "1.0.0"
DESCRIPTION = "Sync supplier stock, titles, and prices while preserving delivery mappings."
CREDITS = "Cardinal"
UUID = "80921053-5ce8-4c4f-b782-80dff7af45c4"
SETTINGS_PAGE = False
BIND_TO_DELETE = None
logger = logging.getLogger("FPC.offer_stock")
_worker: Thread | None = None


def notify_long_disabled(cardinal: Cardinal) -> None:
    """Notify once per verified zero-stock interval; never delete automatically."""
    if cardinal.telegram is None:
        return
    now=time.time()
    with database() as db:
        candidates=db.execute("""SELECT * FROM mappings WHERE account=? AND state='inactive'
            AND last_stock=0 AND out_of_stock_since<=? AND out_of_stock_notified IS NULL
            AND checked>=? AND (last_error='' OR last_error LIKE 'Metadata:%')""",
            (cardinal.account.id,now-15*86400,now-300)).fetchall()
    from tg_bot.utils import NotificationTypes
    for candidate in candidates:
        identity=tuple(candidate[k] for k in ('account','node','product','provider'))
        with action_lock(*identity):
            with database() as db:
                claimed=db.execute("""UPDATE mappings SET out_of_stock_notified=?
                    WHERE account=? AND node=? AND product=? AND provider=? AND state='inactive'
                    AND last_stock=0 AND out_of_stock_since<=? AND out_of_stock_notified IS NULL
                    AND checked>=? AND (last_error='' OR last_error LIKE 'Metadata:%')""",
                    (now,*identity,now-15*86400,now-300)).rowcount
            if not claimed:
                continue
            text=Localizer().translate('oi_long_disabled_alert').format(
                escape(candidate['title']),escape(candidate['provider']),candidate['product'],
                int((now-candidate['out_of_stock_since'])//86400),
                escape(candidate['source_url'],quote=True),candidate['node'],candidate['offer_id'])
            try:
                cardinal.telegram.send_notification(text,notification_type=NotificationTypes.important_announcement)
            except Exception as exc:
                with database() as db:
                    db.execute('UPDATE mappings SET out_of_stock_notified=NULL WHERE account=? AND node=? AND product=? AND provider=? AND out_of_stock_notified=?',(*identity,now))
                logger.warning('Long-disabled offer notification deferred (%s).',type(exc).__name__)


def start_monitor(cardinal: Cardinal) -> None:
    global _worker
    if _worker is not None and _worker.is_alive():
        return

    def loop() -> None:
        while True:
            plugin = cardinal.plugins.get(UUID)
            if plugin is not None and plugin.enabled:
                try:
                    migrate_publications(cardinal.account.id)
                except Exception as exc:
                    logger.warning("Stock mapping migration failed (%s).", type(exc).__name__)
                try:
                    check_stock(cardinal.account)
                    notify_long_disabled(cardinal)
                    sync_metadata(cardinal.account, cardinal)
                except Exception as exc:
                    logger.warning("Stock monitor cycle failed (%s).", type(exc).__name__)
            sleep(60)

    _worker = Thread(target=loop, name="offer-stock-monitor", daemon=True)
    _worker.start()


BIND_TO_POST_INIT = [start_monitor]
