import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from plugins import native_stock as alerts


class StockAlerts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for key in ('CONFIG', 'DB'):
            p = patch.object(alerts, key, Path(folder.name)/key)
            p.start()
            self.addCleanup(p.stop)
        alerts.save_settings(True, 1)
        self.lot = Obj(id=75, auto=True, active=True, amount=5, description='X <&>',
                       subcategory=Obj(id=736, type=Obj(name='COMMON')))
        self.account = Mock(id=7)
        self.account.get_user.return_value.get_lots.return_value = [self.lot]
        self.account.get_my_subcategory_lots.return_value = [self.lot]
        self.bot = Obj(account=self.account, telegram=Mock())
        self.send = self.bot.telegram.send_notification
        self.send.return_value = True

    def test_threshold_persists_and_rearms(self):
        for amount in (5, 1, 1, 0, 2, 1):
            self.lot.amount = amount
            alerts.check(self.bot)
        self.assertEqual(self.send.call_count, 2)
        text = self.send.call_args.args[0]
        self.assertIn('X &lt;&amp;&gt;', text)
        self.assertIn('offer=75', text)
        self.assertIn('<b>1</b>', text)

    def test_native_only_and_no_historical_inactive(self):
        self.account.get_my_subcategory_lots.return_value.extend([
            Obj(id=1, auto=False, active=True, amount=0),
            Obj(id=2, auto=True, active=False, amount=0),
            Obj(id=3, auto=True, active=True, amount=None)])
        alerts.check(self.bot)
        self.send.assert_not_called()

    def test_skips_threshold_and_disappears_from_profile(self):
        alerts.check(self.bot)
        self.account.get_user.return_value.get_lots.return_value = []
        self.lot.active = False
        self.lot.amount = 0
        alerts.check(self.bot)
        alerts.check(self.bot)
        self.send.assert_called_once()

    def test_no_send_on_fetch_error_and_retry_telegram(self):
        self.lot.amount = 1
        self.account.get_my_subcategory_lots.side_effect = TimeoutError
        alerts.check(self.bot)
        self.send.assert_not_called()
        self.account.get_my_subcategory_lots.side_effect = None
        self.send.side_effect = [False, True]
        for _ in range(3):
            alerts.check(self.bot)
        self.assertEqual(self.send.call_count, 2)

    def test_settings(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from admin.routes import settings
        app = FastAPI()
        app.include_router(settings.router, prefix='/settings')
        with patch.object(settings, 'validate_csrf_token', return_value=True):
            client = TestClient(app)
            def save(**data):
                return client.post('/settings/native-stock', data=data, follow_redirects=False)
            self.assertEqual(save(threshold=0).status_code,403)
            self.assertIn('invalid',save(threshold=-1,csrf_token='ok').headers['location'])
            save(threshold=0,csrf_token='ok')
            alerts.check(self.bot)
            self.account.get_user.assert_not_called()
            save(threshold=0,csrf_token='ok',enabled='true')
            self.assertEqual(alerts.settings(),dict(enabled=True, threshold=0))
