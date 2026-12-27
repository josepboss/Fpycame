import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch
from admin.services import offer_stock as stock
from admin.services.offer_import import Product
from plugins.offer_stock_monitor import notify_long_disabled


class LongDisabledTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.p=patch.object(stock,'DB_PATH',Path(self.tmp.name)/'stock.db');self.p.start()
        self.account=Mock(id=7)
        self.cardinal=Obj(account=self.account,telegram=Obj(send_notification=Mock()))
        self.product=Product(1358,'https://hstora.com/en/product/1358-example','Offer <test>','Details','1',0)
        stock.save_mapping(7,1259,self.product.to_dict(),self.product.title,1234)
        self.now=40*86400
    def tearDown(self):
        self.p.stop();self.tmp.cleanup()
    def seed(self,days=16,error='',state='inactive'):
        with stock.database() as db:
            db.execute('UPDATE mappings SET state=?,last_stock=0,checked=?,out_of_stock_since=?,last_error=?',
                       (state,self.now,self.now-days*86400,error))
    def notify(self):
        with patch.object(stock.time,'time',return_value=self.now):notify_long_disabled(self.cardinal)
    def test_alert_once_per_interval_and_escaped_title(self):
        self.seed();self.notify();self.notify()
        self.cardinal.telegram.send_notification.assert_called_once()
        text=self.cardinal.telegram.send_notification.call_args.args[0]
        self.assertIn('Offer &lt;test&gt;',text)
        self.assertIn('offer=1234',text)
        self.assertIn('/imports',text)
    def test_not_due_failed_check_and_removed_do_not_alert(self):
        for days,error,state in [(14,'','inactive'),(16,'TimeoutError','inactive'),(16,'','removed')]:
            self.seed(days,error,state);self.notify()
        self.cardinal.telegram.send_notification.assert_not_called()
    def test_successful_zero_checks_start_and_preserve_timestamp(self):
        self.account.get_lot_fields.return_value=Obj(lot_id=1234,fields={'node_id':'1259','active':''})
        with patch.object(stock,'fetch_live_stock',return_value=0),patch.object(stock.time,'time',return_value=100):stock.check_stock(self.account)
        with patch.object(stock,'fetch_live_stock',return_value=0),patch.object(stock.time,'time',return_value=200):stock.check_stock(self.account)
        self.assertEqual(stock.mappings(7)[0]['out_of_stock_since'],100)
    def test_restock_resets_timer_even_if_funpay_request_fails(self):
        self.seed()
        with stock.database() as db:db.execute('UPDATE mappings SET auto_paused=1,out_of_stock_notified=1')
        self.account.get_lot_fields.side_effect=TimeoutError()
        with patch.object(stock,'fetch_live_stock',return_value=10):stock.check_stock(self.account)
        row=stock.mappings(7)[0]
        self.assertIsNone(row['out_of_stock_since']);self.assertIsNone(row['out_of_stock_notified'])
    def test_missing_telegram_does_not_consume_alert(self):
        self.seed();self.cardinal.telegram=None;self.notify()
        self.assertIsNone(stock.mappings(7)[0]['out_of_stock_notified'])
    def test_republish_resets_out_of_stock_interval(self):
        self.seed();self.notify()
        stock.save_mapping(7,1259,self.product.to_dict(),self.product.title,5678)
        self.assertIsNone(stock.mappings(7)[0]['out_of_stock_since'])
        self.assertIsNone(stock.mappings(7)[0]['out_of_stock_notified'])
