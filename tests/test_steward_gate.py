"""管家网关：按仓库内的 policy.yaml 判定，对临时实例真实写盘。"""
import json
import shutil
import tempfile
import unittest

from module.api.config_service import ROOT, ConfigService
from module.steward import ConfigChange
from module.steward.gate import Steward, at_path
from tests.test_api import fixture

INSTANCE = 'testpilot'


class StewardGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixture(temp.name)
        (root / 'config/steward').mkdir()
        shutil.copyfile(ROOT / 'config/steward/policy.yaml', root / 'config/steward/policy.yaml')
        self.configs = ConfigService(root)
        self.steward = Steward(root)
        self.steward.azurlane_services = lambda: (self.configs, None)
        self.audit = root / 'log/steward/audit.jsonl'

    def value(self, path):
        return at_path(self.configs.get(INSTANCE)['values'], path)

    def change(self, path, new):
        return ConfigChange('azurlane', path, self.value(path), new)

    def revision(self):
        return self.configs.get(INSTANCE)['revision']

    def test_gem_spending_rejects_whole_request_with_reason(self):
        cube = 'always_use' if self.value('Research.Research.UseCube') != 'always_use' else 'do_not_use'
        before = self.value('Research.Research.UseCube')
        result = self.steward.submit('azurlane', INSTANCE, [
            self.change('Research.Research.UseCube', cube),
            self.change('ShopFrequent.GeneralShop.UseGems', True),
        ], revision=self.revision())
        self.assertEqual('denied', result['state'])
        self.assertTrue(any('ShopFrequent.GeneralShop.UseGems' in reason for reason in result['reasons']))
        self.assertEqual(before, self.value('Research.Research.UseCube'))

    def test_free_patch_applies_and_appends_audit_line(self):
        cube = 'always_use' if self.value('Research.Research.UseCube') != 'always_use' else 'do_not_use'
        result = self.steward.submit('azurlane', INSTANCE, [self.change('Research.Research.UseCube', cube)],
                                     revision=self.revision())
        self.assertEqual('applied', result['state'])
        self.assertEqual(cube, self.value('Research.Research.UseCube'))
        record = json.loads(self.audit.read_text(encoding='utf-8').splitlines()[-1])
        self.assertEqual('applied', record['event'])
        self.assertEqual(['Research.Research.UseCube'], [item['path'] for item in record['changes']])

    def test_ask_patch_stays_pending_until_approved_once(self):
        before = self.value('General.Retirement.RetireMode')
        mode = 'enhance' if before != 'enhance' else 'old_retire'
        result = self.steward.submit('azurlane', INSTANCE, [self.change('General.Retirement.RetireMode', mode)],
                                     revision=self.revision())
        self.assertEqual('pending', result['state'])
        self.assertLessEqual(len(result['operation_id']), 56)
        self.assertEqual(before, self.value('General.Retirement.RetireMode'))
        self.assertEqual([result['operation_id']], [op.operation_id for op in self.steward.list_pending()])

        approved = self.steward.decide_pending(result['operation_id'], 'andrew', approve=True)
        self.assertIn('status', approved)
        self.assertEqual(mode, self.value('General.Retirement.RetireMode'))
        self.assertIn('error', self.steward.decide_pending(result['operation_id'], 'andrew', approve=True))
        self.assertEqual([], self.steward.list_pending())

    def test_steward_mcp_get_and_patch_config_matches_v1622_schema(self):
        from module.mcp.steward import StewardTools
        from module.mcp.tools import Tools

        steward_tools = StewardTools(Tools(self.configs, None), steward=self.steward)
        names = {tool.name for tool in steward_tools.definitions()}
        self.assertIn('azurpilot_search_config', names)
        self.assertIn('azurpilot_okm_status', names)
        self.assertIn('azurpilot_okm_run_queue', names)
        self.assertNotIn('azurpilot_search_tasks', names)
        self.assertNotIn('azurpilot_get_task_schema', names)

        from module.api.protocol import ConfigChange as ApiConfigChange
        secret = 'provider: custom\ntoken: super-secret-value'
        self.configs.patch(INSTANCE, self.revision(), [
            ApiConfigChange(path='Alas.Error.OnePushConfig', value=secret),
        ])
        single = steward_tools.tool_get_config({'instance': INSTANCE, 'path': 'Alas.Error.OnePushConfig'})
        self.assertEqual('***', single.payload['argument']['value'])
        self.assertNotIn('super-secret-value', single.summary)

        grouped = steward_tools.tool_get_config({'instance': INSTANCE, 'task': 'Alas'})
        self.assertEqual('***', grouped.payload['groups']['Error']['arguments']['OnePushConfig']['value'])

        cube = 'always_use' if self.value('Research.Research.UseCube') != 'always_use' else 'do_not_use'
        patched = steward_tools.tool_patch_config({
            'instance': INSTANCE,
            'changes': {'Research.Research.UseCube': cube},
        })
        self.assertEqual('success', patched.payload['status'])
        self.assertEqual(cube, self.value('Research.Research.UseCube'))

    def test_steward_app_rejects_mcp_root_route_as_not_found(self):
        from starlette.testclient import TestClient
        from module.mcp.server_sse import create_steward_app
        from module.mcp.steward import StewardTools
        from module.mcp.tools import Tools

        client = TestClient(create_steward_app(StewardTools(Tools(self.configs, None), steward=self.steward)))
        self.assertEqual(404, client.get('/').status_code)
        self.assertEqual(404, client.post('/').status_code)

    def test_tailnet_devices_use_streamable_http_without_token(self):
        import os
        from unittest.mock import patch
        from starlette.testclient import TestClient
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
        from module.mcp.server_sse import create_app

        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        accept = {'Accept': 'application/json, text/event-stream'}
        app = ProxyHeadersMiddleware(create_app(self.configs, None, manage_runtime=False))
        client = TestClient(app, base_url='https://pc.example.ts.net:18453', client=('127.0.0.1', 50000))

        def post(path='/steward/', client=client, **headers):
            return client.post(path, json=body, headers={**accept, **headers})

        with patch.dict(os.environ, {'AZURPILOT_STEWARD_TOKEN': 'token'}):
            for path in ('/steward', '/steward/'):
                names = [tool['name'] for tool in post(path, **{'X-Forwarded-For': '100.119.56.5'}).json()['result']['tools']]
                self.assertIn('azurpilot_steward_tell', names)
            self.assertEqual(200, post(Authorization='Bearer token').status_code)
            self.assertEqual(401, post().status_code)
            for forwarded in ('8.8.8.8', '100.119.56.5, 8.8.8.8', 'x'):
                self.assertEqual(401, post(**{'X-Forwarded-For': forwarded}).status_code)
            self.assertEqual(401, post(**{'X-Forwarded-For': '100.119.56.5', 'Origin': 'https://example.com'}).status_code)
            for faked in ({'Host': 'evil.com:25548'}, {'X-AzurPilot-Remote-Access': '1'}):
                headers = {'X-Forwarded-For': '100.119.56.5', **faked}
                self.assertEqual(401, post(**headers).status_code)
                self.assertEqual(401, client.get('/steward/sse', headers=headers).status_code)
            outside = TestClient(app, base_url='https://pc.example.ts.net', client=('192.168.1.5', 50000))
            self.assertEqual(401, post(client=outside, **{'X-Forwarded-For': '100.119.56.5'}).status_code)
            self.assertEqual(405, client.get('/steward/').status_code)


if __name__ == '__main__':
    unittest.main()
