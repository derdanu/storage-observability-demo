import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DIGEST = 'sha256:' + 'a' * 64
MOCK_AZ = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ['MOCK_CALLS'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
if args[:3] == ['deployment', 'group', 'create'] and 'storage-observability-foundation' in args:
    output = dict(storageAccountId='/subscriptions/sub/resourceGroups/demo/providers/Microsoft.Storage/storageAccounts/test',
                  workspaceId='workspace-id', registryName='testacr', registryLoginServer='testacr.azurecr.io',
                  identityId='identity-id', identityClientId='client-id', environmentId='env-id',
                  applicationInsightsName='insights', blobEndpoint='https://blob', fileEndpoint='https://file',
                  queueEndpoint='https://queue', tableEndpoint='https://table')
    print(json.dumps({key: {'value': value} for key, value in output.items()}))
elif args[:2] == ['group', 'exists']:
    print(os.environ['MOCK_GROUP_EXISTS'])
elif args[:2] == ['resource', 'list']:
    print(os.environ['MOCK_OTHER_WORKER'])
elif args[:3] == ['acr', 'repository', 'show']:
    print(os.environ['MOCK_DIGEST'])
else:
    print('{}')
'''


class DeployTest(unittest.TestCase):
    def deploy(self, digest, compute='', other_worker='', group_exists='false', wave_schedule=''):
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            az = work / 'az'
            az.write_text(MOCK_AZ)
            az.chmod(0o755)
            calls = work / 'calls.jsonl'
            env = dict(os.environ, PATH=f'{work}:{os.environ["PATH"]}', MOCK_CALLS=str(calls), MOCK_DIGEST=digest,
                       DEMO_INTERVAL_SECONDS='90', DEMO_COMPUTE=compute, MOCK_OTHER_WORKER=other_worker,
                       MOCK_GROUP_EXISTS=group_exists, DEMO_WAVE_SCHEDULE=wave_schedule)
            result = subprocess.run(['bash', 'scripts/deploy.sh', 'sub', 'demo', 'eastus', 'viewer'],
                                    cwd=ROOT, env=env, text=True, capture_output=True, check=False)
            return result, [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    def test_deploy_passes_foundation_outputs_and_digest(self):
        result, calls = self.deploy(DIGEST)
        self.assertEqual(result.returncode, 0, result.stderr)
        foundation, worker = [call for call in calls if call[:3] == ['deployment', 'group', 'create']]
        for args in (foundation, worker):
            self.assertLess(calls.index([*args[:2], 'what-if', *args[3:-4], '--no-pretty-print']), calls.index(args))
        self.assertIn('viewerPrincipalId=viewer', foundation)
        self.assertIn('deployContainerApps=true', foundation)
        self.assertIn('infra/worker.bicep', worker)
        self.assertIn('environmentId=env-id', worker)
        self.assertIn('waveSchedule=fixed', worker)
        for parameter in ('imageRepository=storage-simulator', f'imageDigest={DIGEST}', 'queueEndpoint=https://queue',
                          'tableEndpoint=https://table', 'fileEndpoint=https://file', 'blobEndpoint=https://blob',
                          'intervalSeconds=90'):
            self.assertIn(parameter, worker)
        self.assertIn('/providers/Microsoft.Insights/components/insights', result.stdout)

    def test_aci_uses_same_storage_and_skips_container_apps_environment(self):
        result, calls = self.deploy(DIGEST, compute='aci', group_exists='true')
        self.assertEqual(result.returncode, 0, result.stderr)
        foundation, worker = [call for call in calls if call[:3] == ['deployment', 'group', 'create']]
        self.assertIn('deployContainerApps=false', foundation)
        self.assertIn('infra/worker-aci.bicep', worker)
        self.assertIn(f'imageDigest={DIGEST}', worker)
        self.assertIn('identityId=identity-id', worker)
        self.assertIn('blobEndpoint=https://blob', worker)
        self.assertFalse(any(arg.startswith('environmentId=') for arg in worker))
        self.assertTrue(any('Microsoft.App/containerApps' in call for call in calls))

    def test_shuffled_schedule_is_passed_to_both_worker_templates(self):
        for compute in ('aca', 'aci'):
            with self.subTest(compute=compute):
                result, calls = self.deploy(DIGEST, compute=compute, wave_schedule='shuffled')
                self.assertEqual(result.returncode, 0, result.stderr)
                _, worker = [call for call in calls if call[:3] == ['deployment', 'group', 'create']]
                self.assertIn('waveSchedule=shuffled', worker)

    def test_invalid_wave_schedule_does_not_call_azure(self):
        result, calls = self.deploy(DIGEST, wave_schedule='invalid')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Invalid DEMO_WAVE_SCHEDULE', result.stderr)
        self.assertEqual(calls, [])

    def test_printed_verification_block_is_copy_pasteable(self):
        for compute in ('aca', 'aci'):
            with self.subTest(compute=compute):
                result, _ = self.deploy(DIGEST, compute=compute)
                self.assertEqual(result.returncode, 0, result.stderr)
                block = result.stdout[result.stdout.index('STORAGE_ACCOUNT_ID='):]
                # Stub Python so the printed command is executed without calling Azure.
                verification = subprocess.run(
                    ['bash', '-eu', '-c', 'python3() { printf "%s\\n" "$@"; }\n' + block],
                    text=True, capture_output=True, check=True)
                self.assertEqual(verification.stdout.splitlines(), [
                    'scripts/verify.py',
                    '/subscriptions/sub/resourceGroups/demo/providers/Microsoft.Storage/storageAccounts/test',
                    '--workspace-id', 'workspace-id', '--application-insights-id',
                    '/subscriptions/sub/resourceGroups/demo/providers/Microsoft.Insights/components/insights',
                ])

    def test_opposite_worker_prevents_writes(self):
        for compute, existing in (('aci', 'Microsoft.App/containerApps'),
                                  ('aca', 'Microsoft.ContainerInstance/containerGroups')):
            with self.subTest(compute=compute):
                result, calls = self.deploy(DIGEST, compute, '/old-worker', 'true')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('opposite compute worker', result.stderr)
                self.assertTrue(any(existing in call for call in calls))
                self.assertFalse(any(call[:2] in (['group', 'create'], ['acr', 'build']) for call in calls))

    def test_invalid_compute_does_not_call_azure(self):
        result, calls = self.deploy(DIGEST, compute='typo')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(calls, [])

    def test_missing_digest_stops_before_worker_deploy(self):
        result, calls = self.deploy('not-a-digest')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('valid image digest', result.stderr)
        self.assertTrue(all('infra/worker.bicep' not in call or call[:2] == ['bicep', 'build'] for call in calls))


if __name__ == '__main__':
    unittest.main()
