import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from FunPayAPI.account import Account


class SalesPageFormatTests(unittest.TestCase):
    def parse(self, options):
        account=Account('test-key',locale='en')
        account._Account__initiated=True
        account.username='seller'
        account.id=1
        account.get_subcategory=Mock(return_value='subcategory')
        html='''<body data-app-data='{"locale":"en","csrf-token":"test"}'>
        <div class="user-link-name">seller</div><select name="game">'''+options+'</select></body>'
        account.method=Mock(return_value=SimpleNamespace(content=html.encode()))
        return account,account.get_sales(locale='en')

    def test_new_dictionary_format(self):
        account,result=self.parse('''<option value="1" data-options='{"lot-1259":"Accounts"}'>Twitter</option>''')
        self.assertEqual(result[3]['Twitter, Accounts'],'subcategory')
        account.get_subcategory.assert_called_once()

    def test_old_pair_list_format(self):
        _,result=self.parse('''<option value="1" data-data='[["lot-1259","Accounts"]]'>Twitter</option>''')
        self.assertEqual(result[3]['Twitter, Accounts'],'subcategory')

    def test_plain_option_without_categories_is_ignored(self):
        _,result=self.parse('<option value="1">Twitter</option>')
        self.assertEqual(result[3],{})
