import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch
from admin.services import twitch_pool as pool, delivery_mapping as mapping
from Utils.cardinal_tools import get_products
from Utils.delivery_tools import stock_delivery_lock


class TwitchPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for module, name, value in ((pool,'DB_PATH',root/'pool.db'), (mapping,'API_CFG',root/'api.cfg'),
                (mapping,'AUTO_CFG',root/'auto.cfg'), (mapping,'PRODUCTS',root/'products')):
            p=patch.object(module,name,value);p.start();self.addCleanup(p.stop)
        self.id=pool.configure(7,'Twitch 100 followers','smmcost','55',100,2,True)
        pool.import_accounts(self.id,'alice:pass-A\nbob:pass-B:token-B\ncarol:pass-C')
        self.counter=0
        self.calls=[]
        self.status='In progress'
    def send(self,provider,params):
        self.calls.append((provider,dict(params)))
        if params['action']=='services':
            value=[{'service':55,'name':'Twitch Followers','category':'Twitch','type':'Default','min':'10','max':'1000'}]
        elif params['action']=='add':
            self.counter+=1;value={'order':self.counter}
        else:value={'status':self.status}
        return Obj(status_code=200,json=lambda:value)
    def due(self):
        with pool.database() as db:db.execute('UPDATE accounts SET next_check=0')
    def row(self):return pool.pools(7)[0]
    def test_only_needed_accounts_started_and_no_credentials_sent(self):
        pool.cycle(7,self.send);pool.cycle(7,self.send)
        self.assertEqual(self.counter,2)
        self.assertEqual(self.row()['ready'],0)
        self.assertEqual(self.row()['counts']['pending'],2)
        self.assertNotIn('pass-',str(self.calls));self.assertNotIn('token-B',str(self.calls))
        self.assertIn(('smmcost',{'action':'add','service':'55','link':'https://www.twitch.tv/alice','quantity':100}),self.calls)
    def test_completed_only_then_stock_consumption_replenishes_one(self):
        pool.cycle(7,self.send);self.due();self.status='Completed'
        pool.cycle(7,self.send)
        item=self.row();path=pool.stock_path(item)
        self.assertEqual(path.read_text(),'alice:pass-A\nbob:pass-B:token-B\n')
        pool.cycle(7,self.send);self.assertEqual(self.counter,2)
        with stock_delivery_lock(item['filename']):get_products(str(path),1)
        pool.cycle(7,self.send)
        self.assertEqual(self.counter,3)
        self.assertEqual(self.row()['counts']['pending'],1)
    def test_import_is_atomic_and_duplicate_username_never_reused(self):
        with self.assertRaisesRegex(ValueError,'tp_accounts_invalid'):
            pool.import_accounts(self.id,'valid:secret\nbad:a:b:c')
        with self.assertRaisesRegex(ValueError,'tp_duplicate'):
            pool.import_accounts(self.id,'new:password\nALICE:different')
        with pool.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM accounts').fetchone()[0],3)
        self.assertEqual(pool.DB_PATH.stat().st_mode & 0o777,0o600)
    def test_ambiguous_purchase_is_never_repeated_after_next_cycle(self):
        def send(provider,params):
            if params['action']=='add':raise TimeoutError()
            return self.send(provider,params)
        pool.cycle(7,send);pool.cycle(7,self.send)
        self.assertEqual(self.counter,0)
        self.assertEqual(self.row()['counts']['creating'],1)
        self.assertEqual(self.row()['last_error'],'review')
    def test_explicit_rejection_does_not_consume_base_account_and_pauses(self):
        def send(provider,params):
            if params['action']=='add':return Obj(status_code=200,json=lambda:{'error':'Not enough funds'})
            return self.send(provider,params)
        pool.cycle(7,send);pool.cycle(7,self.send)
        self.assertEqual(self.row()['counts']['queued'],3)
        self.assertEqual(self.row()['last_error'],'rejected')
        self.assertEqual(self.counter,0)
    def test_wrong_service_and_quantity_do_not_spend(self):
        send=Mock(return_value=Obj(status_code=200,json=lambda:[{'service':55,'type':'Default','name':'Instagram','min':'10','max':'1000'}]))
        pool.cycle(7,send)
        self.assertEqual(send.call_count,1)
        self.assertEqual(send.call_args.args[1],{'action':'services'})
        self.assertEqual(self.row()['last_error'],'service')
    def test_pause_blocks_new_jobs_and_partial_never_enters_stock(self):
        pool.configure(7,'Twitch 100 followers','smmcost','55',100,2,False)
        pool.cycle(7,self.send);self.assertEqual(self.counter,0)
        pool.configure(7,'Twitch 100 followers','smmcost','55',100,2,True)
        pool.cycle(7,self.send);self.due();self.status='Partial'
        pool.cycle(7,self.send)
        self.assertEqual(self.row()['ready'],0)
        self.assertEqual(self.row()['counts']['partial'],2)
        self.assertEqual(self.row()['counts']['pending'],1)
        self.assertEqual(self.counter,3)
        self.assertEqual(self.row()['last_error'],'empty')
    def test_existing_jobs_keep_original_panel_when_configuration_changes(self):
        pool.cycle(7,self.send);self.due()
        pool.configure(7,'Twitch 100 followers','reliablesmm','77',100,2,False)
        pool.cycle(7,self.send)
        statuses=[provider for provider,p in self.calls if p['action']=='status']
        self.assertEqual(statuses,['smmcost','smmcost'])
    def test_interrupted_export_is_not_duplicated(self):
        pool.cycle(7,self.send);self.due();self.status='Completed'
        with patch.object(pool.os,'replace',side_effect=OSError()):pool.cycle(7,self.send)
        pool.cycle(7,self.send)
        self.assertEqual(self.counter,2)
        self.assertEqual(self.row()['last_error'],'review')
        self.assertEqual(self.row()['counts'].get('publishing'),1)
    def test_cannot_overwrite_existing_provider_mapping(self):
        mapping.save_delivery_mapping('Other','hstore','1358',True)
        with self.assertRaisesRegex(ValueError,'tp_mapping_error'):
            pool.configure(7,'Other','smmcost','55',100,2,True)
    def test_ui_never_returns_credentials_and_requires_csrf(self):
        from fastapi.testclient import TestClient
        from admin.main import app
        from admin.auth import get_current_user
        app.dependency_overrides[get_current_user]=lambda:'test'
        try:
            with patch('admin.routes.twitch_pool.get_csrf_token',return_value='test'):
                client=TestClient(app)
                result=client.get('/twitch/')
                self.assertEqual(result.status_code,200)
                self.assertNotIn('pass-A',result.text);self.assertNotIn('token-B',result.text)
                self.assertEqual(client.post('/twitch/accounts',data={'pool_id':self.id,'accounts':'new:secret','csrf_token':'bad'}).status_code,403)
        finally:app.dependency_overrides.clear()

    def canceled(self):
        pool.cycle(7,self.send)
        with pool.database() as db:
            db.execute("UPDATE accounts SET state='review',next_check=0 WHERE username='alice'")
            db.execute("UPDATE pools SET last_error='review'")
        self.status='Canceled'
        pool.cycle(7,self.send)
        self.assertEqual(self.row()['last_error'],'')
        self.assertEqual(self.row()['counts']['pending'],2)
        self.assertEqual(self.counter,3)
        self.assertEqual(self.row()['jobs'][0]['state'],'canceled')
        return self.id,self.row()['jobs'][0]['id'],'1','smmcost'

    def test_legacy_cancel_replaced_then_invalidated(self):
        args=self.canceled()
        pool.review_account(*args,'invalid')
        pool.cycle(7,self.send)
        self.assertEqual(self.row()['counts']['invalid'],1)
        self.assertEqual(self.counter,3)
        with self.assertRaises(ValueError):
            pool.review_account(*args,'complete')

    def test_manual_transfer_exactly_once(self):
        args=self.canceled()
        pool.review_account(*args,'complete')
        with self.assertRaises(ValueError):
            pool.review_account(*args,'complete')
        pool.cycle(7,self.send)
        pool.cycle(7,self.send)
        self.assertEqual(pool.stock_path(self.row()).read_text(),'alice:pass-A\n')

    def test_retry_override_and_double_submit(self):
        args=self.canceled()
        def send(provider,params):
            if params['action']=='services':
                return Obj(status_code=200,json=lambda:[dict(service=99,name='Twitch',type='Default',min=10,max=100)])
            return self.send(provider,params)
        pool.review_account(*args,'retry','reliablesmm','99',40,send)
        with self.assertRaises(ValueError):
            pool.review_account(*args,'retry','reliablesmm','99',40,send)
        self.assertEqual(self.counter,4)
        self.assertEqual(self.calls[-1],('reliablesmm',dict(action='add',service='99',quantity=40,link='https://www.twitch.tv/alice')))
        self.assertEqual(self.row()['provider'],'smmcost')
        self.due()
        self.status='Completed'
        pool.cycle(7,self.send)
        self.assertIn(('reliablesmm',dict(action='status',order='4')),self.calls)
        self.assertEqual(self.row()['ready'],3)

    def test_review_page_and_csrf(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from admin.routes import twitch_pool as routes
        args=self.canceled()
        app=FastAPI()
        app.include_router(routes.router,prefix='/twitch')
        client=TestClient(app)
        with patch.object(routes,'get_csrf_token',return_value='abc'),patch.object(routes,'validate_csrf_token',side_effect=lambda v:v=='abc'):
            page=client.get('/twitch/').text
            self.assertIn('/twitch/review',page)
            self.assertNotIn('pass-A',page)
            data=dict(pool_id=self.id,job_id=args[1],order='1',original_provider='smmcost',action='invalid')
            self.assertEqual(client.post('/twitch/review',data=data).status_code,403)
            client.post('/twitch/review',data=dict(data,csrf_token='abc'))
            self.assertEqual(self.row()['counts']['invalid'],1)

    def test_ready_removal_is_private_and_replaces_only_once(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from admin.routes import twitch_pool as routes
        pool.cycle(7,self.send)
        self.status='Completed'
        self.due()
        pool.cycle(7,self.send)
        app=FastAPI()
        app.include_router(routes.router,prefix='/twitch')
        client=TestClient(app)
        inventory=pool.ready_inventory(self.row())
        self.assertEqual([item['username'] for item in inventory],['alice','bob'])
        data=dict(pool_id=self.id,account_id=inventory[0]['id'])
        with patch.object(routes,'get_csrf_token',return_value='abc'),patch.object(routes,'validate_csrf_token',side_effect=lambda v:v=='abc'):
            page=client.get('/twitch/').text
            self.assertIn('alice',page)
            self.assertNotIn('pass-A',page)
            self.assertNotIn('token-B',page)
            self.assertEqual(client.post('/twitch/remove-ready',data=data).status_code,403)
            data['csrf_token']='abc'
            first=client.post('/twitch/remove-ready',data=data,follow_redirects=False)
            self.assertIn('removal=queued',first.headers['location'])
            second=client.post('/twitch/remove-ready',data=data,follow_redirects=False)
            self.assertIn('tp_stale',second.headers['location'])
        pool.cycle(7,self.send)
        pool.cycle(7,self.send)
        self.assertEqual(self.counter,3)
        self.assertEqual(pool.stock_path(self.row()).read_text(),'bob:pass-B:token-B\n')
        self.assertEqual(self.row()['counts']['removed'],1)
        self.assertEqual([r['username'] for r in pool.ready_inventory(self.row())],['bob'])
        with self.assertRaises(ValueError):
            pool.request_removal(self.id,inventory[0]['id'])

    def test_batch_used_is_atomic_and_does_not_include_new_stock(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from admin.routes import twitch_pool as routes
        pool.cycle(7,self.send)
        self.status='Completed'
        self.due()
        pool.cycle(7,self.send)
        ids=[item['id'] for item in pool.ready_inventory(self.row())]
        with self.assertRaises(ValueError):
            pool.request_removals(self.id,ids+[9999])
        self.assertNotIn('retiring',self.row()['counts'])
        app=FastAPI()
        app.include_router(routes.router,prefix='/twitch')
        with patch.object(routes,'validate_csrf_token',return_value=True):
            response=TestClient(app).post('/twitch/remove-ready',
                data={'pool_id':self.id,'account_id':ids,'csrf_token':'test'},follow_redirects=False)
        self.assertIn('removal=queued',response.headers['location'])
        self.assertEqual(self.row()['counts']['retiring'],2)
        pool.cycle(7,self.send)
        self.assertEqual(self.row()['counts']['removed'],2)
        self.due()
        pool.cycle(7,self.send)
        with self.assertRaises(ValueError):
            pool.request_removals(self.id,ids)
        self.assertEqual([item['username'] for item in pool.ready_inventory(self.row())],['carol'])
