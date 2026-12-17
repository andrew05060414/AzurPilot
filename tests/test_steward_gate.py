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


if __name__ == '__main__':
    unittest.main()
