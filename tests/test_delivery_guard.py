import configparser
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch


class DeliveryGuardTests(TestCase):
    def test_native_or_explicit_opt_out_never_consumes_stock(self):
        from handlers import deliver_product_handler
        cfg = configparser.ConfigParser()
        cfg['FunPay'] = {'autoDelivery': '1'}
        cfg['Example'] = {'disable': '0'}
        c = SimpleNamespace(MAIN_CFG=cfg, blacklist=[], run_handlers=Mock(),
                            pre_delivery_handlers=[], post_delivery_handlers=[])
        event = SimpleNamespace(config_section_name='Example', config_section_obj=cfg['Example'],
                                order=SimpleNamespace(description='Example', buyer_username='test'))
        with patch('handlers.deliver_goods') as deliver, patch('plugins.api_delivery.get_delivery_config',return_value={}):
            event.lot_shortcut = SimpleNamespace(auto=True, subcategory=SimpleNamespace(id=736))
            deliver_product_handler(c, event)
            event.lot_shortcut = None
            cfg['Example']['disableAutoDelivery'] = '1'
            deliver_product_handler(c, event)
            deliver.assert_not_called()
            c.run_handlers.assert_not_called()
            cfg['Example']['disableAutoDelivery'] = '0'
            deliver_product_handler(c, event)
            deliver.assert_called_once_with(c, event)
