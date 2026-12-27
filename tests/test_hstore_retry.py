import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from plugins.providers import hstore_retry as retry


class HStoreRetryTests(unittest.TestCase):
    def test_rejected_order_can_be_claimed_once_after_topup(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(retry, 'DB_PATH', Path(folder)/'test.db'):
            identity = (1, 'TEST1234')
            self.assertTrue(retry.claim(*identity, 123, 1))
            retry.finish(*identity, 'insufficient_balance')
            self.assertFalse(retry.claim(*identity, 321, 1, True))
            self.assertTrue(retry.claim(*identity, 123, 1, True))
            self.assertFalse(retry.claim(*identity, 123, 1, True))
            retry.finish(*identity, 'delivered')
            self.assertFalse(retry.claim(*identity, 123, 1, True))

    def test_existing_purchase_blocks_new_purchase(self):
        request = Mock(return_value=Mock(status_code=200))
        self.assertEqual(retry.fetch_items(request, 'TEST1234', 123, 1, True), ('review', None))
        request.assert_called_once_with('GET', '/api/v1/orders/lookup', query='external_order_id=funpay-TEST1234')

    def test_explicit_rejection_is_retryable(self):
        rejected = Mock(status_code=402)
        rejected.json.return_value = {'error': {'code': 'insufficient_balance'}}
        request = Mock(side_effect=[Mock(status_code=404), rejected])
        self.assertEqual(retry.fetch_items(request, 'TEST1234', 123, 1, True), ('insufficient_balance', None))
        self.assertEqual(request.call_args.kwargs['idempotency_key'], 'idem-funpay-TEST1234')

    def test_timeout_recovers_existing_records_without_second_purchase(self):
        found = Mock(status_code=200)
        found.json.return_value = {'data': {'delivery': {'items': ['record']}}}
        request = Mock(side_effect=[None, found])
        self.assertEqual(retry.fetch_items(request, 'TEST1234', 123, 1, False), ('in_progress', ['record']))
        self.assertEqual([call.args[0] for call in request.call_args_list], ['POST', 'GET'])
