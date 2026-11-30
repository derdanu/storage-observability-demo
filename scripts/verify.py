#!/usr/bin/env python3
"""Live, read-only smoke tests; uses the current Azure CLI identity."""
import argparse
import json
import subprocess
import sys

SERVICES = {'Blob': 'blob', 'File': 'file', 'Queue': 'queue', 'Table': 'table'}
CATEGORIES = {'StorageRead', 'StorageWrite', 'StorageDelete'}
CONTAINERS = {'demo-ingest', 'demo-downloads', 'demo-archive'}


def az(*args):
    return json.loads(subprocess.check_output(['az', *args, '-o', 'json', '--only-show-errors'], text=True))


def query(resource, kql):
    result = az('rest', '--method', 'post', '--resource', 'https://api.loganalytics.io',
                '--url', f'https://api.loganalytics.azure.com/v1{resource}/query',
                '--body', json.dumps({'query': kql}))
    if result.get('error'):
        raise ValueError(f'Logs returned partial results: {result["error"]}')
    return result['tables'][0]['rows']


def check(label, condition):
    if not condition:
        raise ValueError(label)
    print(f'PASS {label}')


def diagnostics(storage, workspace):
    for service, child in SERVICES.items():
        settings = az('monitor', 'diagnostic-settings', 'list', '--resource', f'{storage}/{child}Services/default')
        if isinstance(settings, dict):
            settings = settings['value']
        check(f'{service}: diagnostic categories route to workspace', any(
            (setting.get('workspaceId') or '').lower() == workspace.lower()
            and CATEGORIES <= {entry.get('category') for entry in setting['logs'] if entry['enabled']}
            for setting in settings))
        table = az('rest', '--method', 'get', '--url',
                   f'https://management.azure.com{workspace}/tables/Storage{service}Logs?api-version=2025-02-01')
        check(f'{service}: table is on Analytics plan', table['properties']['plan'] == 'Analytics')


def account_logs(storage):
    for service in SERVICES:
        rows = query(storage, f'Storage{service}Logs | where TimeGenerated > ago(2h) '
                     '| where toint(StatusCode) between (200 .. 299) | summarize Requests=count() by Category')
        check(f'{service}: account-scoped KQL returns successful reads, writes and deletes',
              CATEGORIES <= {category for category, count in rows if count})


def container_metrics(storage):
    transactions = az('monitor', 'metrics', 'list', '--resource', storage, '--metric', 'Transactions',
                      '--interval', 'PT1M', '--offset', '2h', '--aggregation', 'Total')
    check('Transactions: nonzero storage platform telemetry', any(
        (point.get('total') or 0) > 0 for metric in transactions['value']
        for ts in metric['timeseries'] for point in ts['data']))
    for metric in ('ContainerUsedSize', 'ContainerBlobCount'):
        result = az('monitor', 'metrics', 'list', '--resource', storage, '--metric', metric,
                    '--filter', "ContainerName eq '*'", '--interval', 'PT1H', '--offset', '12h', '--aggregation', 'Average')
        observed = {d['value'] for metric_result in result['value'] for ts in metric_result['timeseries']
                    if any((point.get('average') or 0) > 0 for point in ts['data'])
                    for d in ts['metadatavalues'] if d['name']['value'].lower() == 'containername'}
        check(f'{metric}: nonzero series for {", ".join(sorted(CONTAINERS))}', CONTAINERS <= observed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('storage_id', help='Storage account ARM resource ID')
    parser.add_argument('--workspace-id', help='Also verify diagnostic settings and table plans (requires config read access)')
    parser.add_argument('--metrics', action='store_true', help='Also verify hourly container metrics after they propagate')
    parser.add_argument('--application-insights-id', help='Also verify sampled dependencies and worker heartbeat')
    args = parser.parse_args()
    if args.workspace_id:
        diagnostics(args.storage_id, args.workspace_id)
    account_logs(args.storage_id)
    if args.metrics:
        container_metrics(args.storage_id)
    if args.application_insights_id:
        app = args.application_insights_id
        deps = query(app, 'AppDependencies | where TimeGenerated > ago(2h) | summarize Calls=count() by Service=tostring(Properties["storage.service"])')
        check('Application Insights: dependencies from all four services',
              set(SERVICES.values()) <= {name for name, count in deps if count})
        rows = query(app, 'AppMetrics | where TimeGenerated > ago(2h) | where Name == "demo.worker.cycles" | count')
        check('Application Insights: worker heartbeat', rows and rows[0][0] > 0)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f'FAIL: {error}')
