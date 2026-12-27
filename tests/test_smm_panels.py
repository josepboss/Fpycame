import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from plugins.providers import smm
from admin.routes import settings


class PanelTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        keys = Path(folder.name) / 'api_keys.cfg'
        keys.write_text('[smmcost]\napi_key=existing\n')
        keys_patch = patch.object(smm, 'KEYS', keys)
        keys_patch.start()
        self.addCleanup(keys_patch.stop)

    def test_save_and_rotate(self):
        app = FastAPI()
        app.include_router(settings.router, prefix='/settings')
        client = TestClient(app)
        data = dict(domain='https://Panel.Example/api/v2/', api_key='synthetic%key')
        with patch.object(settings, 'validate_csrf_token', return_value=True), patch.object(smm, 'post') as post:
            self.assertEqual(client.post('/settings/panel', data=data).status_code, 403)
            post.assert_not_called()
            post.return_value.status_code = 200
            post.return_value.json.return_value = {'balance': 0}
            response = client.post('/settings/panel', data={**data,'csrf_token':'ok'},follow_redirects=False)
            self.assertIn('panel=saved', response.headers['location'])
            post.assert_called_once_with('panel.example', {'action':'balance','key':'synthetic%key'}, (5,12))
            self.assertEqual(smm.options()['panel.panel.example'], 'panel.example')
            post.return_value.json.return_value = {'error':'invalid'}
            with self.assertRaises(ValueError):
                smm.register('panel.example','bad')
            self.assertEqual(smm.read_keys()['panel.panel.example']['api_key'], 'synthetic%key')
            self.assertEqual(smm.read_keys()['smmcost']['api_key'], 'existing')
            post.return_value.json.return_value = {'balance':'1'}
            smm.register('reliablesmm.com','new')
            self.assertEqual(smm.read_keys()['reliablesmm']['api_key'],'new')
            self.assertNotIn('panel.reliablesmm.com', smm.panels())

    def test_domain_and_address(self):
        for value in ['localhost','https://example.org:8000','http://example.org','example.org/other','user@host.net','127.0.0.1']:
            with self.assertRaises(ValueError):
                smm.domain(value)
        with patch.object(smm.socket,'getaddrinfo',return_value=[(0,0,0,0,('127.0.0.1',443))]):
            with self.assertRaises(requests.ConnectionError):
                smm.register('host.example','key')
        with patch.object(smm.socket,'getaddrinfo',return_value=[(0,0,0,0,('8.8.8.8',443))]), patch.object(requests.Session,'post') as post:
            smm.post('host.example',{},30)
            self.assertEqual(post.call_args.args[0],'https://8.8.8.8/api/v2')
            self.assertEqual(post.call_args.kwargs['headers']['Host'],'host.example')
            self.assertFalse(post.call_args.kwargs['allow_redirects'])
