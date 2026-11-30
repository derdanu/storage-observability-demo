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
elif args[:3] == ['acr', 'repository', 'show']:
    print(os.environ['MOCK_DIGEST'])
else:
    print('{}')
'''


class DeployTest(unittest.TestCase):
    def deploy(self, digest):
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            az = work / 'az'
            az.write_text(MOCK_AZ)
            az.chmod(0o755)
            calls = work / 'calls.jsonl'
            env = dict(os.environ, PATH=f'{work}:{os.environ["PATH"]}', MOCK_CALLS=str(calls), MOCK_DIGEST=digest,
                       DEMO_INTERVAL_SECONDS='90')
            result = subprocess.run(['bash', 'scripts/deploy.sh', 'sub', 'demo', 'eastus', 'viewer'],
                                    cwd=ROOT, env=env, text=True, capture_output=True, check=False)
            return result, [json.loads(line) for line in calls.read_text().splitlines()]

    def test_deploy_passes_foundation_outputs_and_digest(self):
        result, calls = self.deploy(DIGEST)
        self.assertEqual(result.returncode, 0, result.stderr)
        foundation, worker = [call for call in calls if call[:3] == ['deployment', 'group', 'create']]
        for args in (foundation, worker):
            self.assertLess(calls.index([*args[:2], 'what-if', *args[3:-4], '--no-pretty-print']), calls.index(args))
        self.assertIn('viewerPrincipalId=viewer', foundation)
        for parameter in ('imageRepository=storage-simulator', f'imageDigest={DIGEST}', 'queueEndpoint=https://queue',
                          'tableEndpoint=https://table', 'fileEndpoint=https://file', 'blobEndpoint=https://blob',
                          'intervalSeconds=90'):
            self.assertIn(parameter, worker)
        self.assertIn('/providers/Microsoft.Insights/components/insights', result.stdout)

    def test_missing_digest_stops_before_worker_deploy(self):
        result, calls = self.deploy('not-a-digest')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('valid image digest', result.stderr)
        self.assertTrue(all('infra/worker.bicep' not in call or call[:2] == ['bicep', 'build'] for call in calls))


if __name__ == '__main__':
    unittest.main()
