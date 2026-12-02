"""Always-on Azure SDK worker; no web listener or storage credentials."""
import logging
import os
import signal
from threading import Event
from time import monotonic

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.data.tables import TableClient
from azure.identity import ManagedIdentityCredential
from azure.monitor.opentelemetry import configure_azure_monitor
from azure.storage.blob import BlobServiceClient
from azure.storage.fileshare import ShareClient
from azure.storage.queue import QueueClient
from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind

from scenarios import PARTITION, QUEUE, SCRATCH, SHARE, TABLE, Simulator

log = logging.getLogger('storage-demo')


def endpoint(service):
    value = os.environ[f'STORAGE_{service}_URL']
    if not value.startswith('https://') or '?' in value or '#' in value:
        raise ValueError(f'STORAGE_{service}_URL must be an HTTPS account endpoint without credentials')
    return value


class AzureStorage:
    def __init__(self, credential, meter, tracer):
        options = dict(credential=credential, connection_timeout=5, read_timeout=12,
                       retry_total=2, retry_backoff_factor=1, retry_backoff_max=5)
        self.blobs = BlobServiceClient(endpoint('BLOB'), retry_initial_backoff=1,
                                       retry_increment_base=1, **options)
        self.queue = QueueClient(endpoint('QUEUE'), QUEUE, retry_initial_backoff=1,
                                 retry_increment_base=1, **options)
        self.table = TableClient(endpoint('TABLE'), TABLE, **options)
        self.share = ShareClient(endpoint('FILE'), SHARE, token_intent='backup',
                                 retry_initial_backoff=1, retry_increment_base=1, **options)
        self.operations = meter.create_counter('demo.storage.operations')
        self.latency = meter.create_histogram('demo.storage.duration', unit='ms')
        self.transfer = meter.create_counter('demo.storage.bytes', unit='By')
        self.tracer = tracer

    def call(self, service, operation, call, *, container=None, size=0, expected=(), default=None):
        attrs = {'storage.service': service, 'storage.operation': operation}
        if container:
            attrs['storage.container'] = container
        start = monotonic()
        outcome = 'ok'
        try:
            with self.tracer.start_as_current_span(f'{service}.{operation}', kind=SpanKind.CLIENT, attributes=attrs) as span:
                try:
                    response = call()
                except expected:
                    outcome = 'expected'
                    span.set_attribute('storage.result', outcome)
                    return default
                span.set_attribute('storage.result', outcome)
                transferred = len(response) if isinstance(response, bytes) else size
                if transferred:
                    self.transfer.add(transferred, attrs)
                return response
        except Exception:
            outcome = 'error'
            raise
        finally:
            dims = {**attrs, 'storage.result': outcome}
            self.operations.add(1, dims)
            self.latency.record(1000 * (monotonic() - start), dims)

    def blob(self, container, path):
        return self.blobs.get_blob_client(container, path)

    def blob_put(self, container, path, data, seed=False):
        return self.call('blob', 'upload', lambda: self.blob(container, path).upload_blob(data, overwrite=not seed),
                         container=container, size=len(data), expected=(ResourceExistsError,) if seed else ())

    def blob_get(self, container, path):
        return self.call('blob', 'download', lambda: self.blob(container, path).download_blob().readall(), container=container)

    def blob_list(self, container, prefix):
        return self.call('blob', 'list', lambda: list(next(self.blobs.get_container_client(container).list_blobs(
            name_starts_with=prefix, results_per_page=16).by_page(), ())), container=container)

    def blob_delete(self, container, path):
        return self.call('blob', 'delete', lambda: self.blob(container, path).delete_blob(),
                         container=container, expected=(ResourceNotFoundError,))

    def scratch_create(self):
        owner = {'owner': 'storageobservabilitydemo'}

        def create_or_check():
            try:
                self.blobs.create_container(SCRATCH, metadata=owner)
            except ResourceExistsError:
                props = self.blobs.get_container_client(SCRATCH).get_container_properties()
                if props.metadata.get('owner') != owner['owner']:
                    raise ValueError('refusing to use a scratch container not owned by this demo') from None

        self.call('blob', 'create-container', create_or_check, container=SCRATCH)

    def scratch_delete(self):
        self.call('blob', 'delete-container', lambda: self.blobs.delete_container(SCRATCH),
                  container=SCRATCH, expected=(ResourceNotFoundError,))

    def queue_depth(self):
        return self.call('queue', 'depth', lambda: self.queue.get_queue_properties().approximate_message_count)

    def queue_peek(self):
        return self.call('queue', 'peek', lambda: self.queue.peek_messages(max_messages=2))

    def queue_send(self, data):
        # Avoid replaying an uncertain non-idempotent enqueue after a lost response.
        return self.call('queue', 'send', lambda: self.queue.send_message(data, time_to_live=900, retry_total=0))

    def queue_receive(self, count):
        return self.call('queue', 'receive', lambda: list(self.queue.receive_messages(
            messages_per_page=count, max_messages=count, visibility_timeout=90)))

    def queue_delete(self, message):
        return self.call('queue', 'delete', lambda: self.queue.delete_message(message), expected=(ResourceNotFoundError,))

    def table_upsert(self, row, job, status):
        return self.call('table', f'upsert-{status}', lambda: self.table.upsert_entity(
            {'PartitionKey': PARTITION, 'RowKey': row, 'JobId': job, 'Status': status}))

    def table_get(self, row):
        return self.call('table', 'read', lambda: self.table.get_entity(PARTITION, row), expected=(ResourceNotFoundError,))

    def table_delete(self, row):
        return self.call('table', 'delete', lambda: self.table.delete_entity(PARTITION, row))

    def file_put(self, path, data):
        return self.call('file', 'upload', lambda: self.share.get_file_client(path).upload_file(data), size=len(data))

    def file_get(self, path):
        return self.call('file', 'download', lambda: self.share.get_file_client(path).download_file().readall())

    def file_list(self):
        return self.call('file', 'list', lambda: list(next(self.share.list_directories_and_files(results_per_page=16).by_page(), ())))

    def file_delete(self, path):
        return self.call('file', 'delete', lambda: self.share.get_file_client(path).delete_file(), expected=(ResourceNotFoundError,))


def main():
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(message)s')
    log.setLevel(logging.INFO)
    configure_azure_monitor(connection_string=os.environ['APPLICATIONINSIGHTS_CONNECTION_STRING'],
                            logger_name='storage-demo', sampling_ratio=0.25, disable_offline_storage=True)
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    meter = metrics.get_meter('storage-demo')
    tracer = trace.get_tracer('storage-demo')
    heartbeat = meter.create_counter('demo.worker.cycles')
    credential = ManagedIdentityCredential(client_id=os.environ['AZURE_CLIENT_ID'])
    sim = Simulator(AzureStorage(credential, meter, tracer),
                    interval=int(os.getenv('DEMO_INTERVAL_SECONDS', '60')),
                    queue_cap=int(os.getenv('DEMO_QUEUE_CAP', '32')),
                    bursts=os.getenv('DEMO_BURSTS', 'true').lower() == 'true',
                    wave_schedule=os.getenv('DEMO_WAVE_SCHEDULE', 'fixed'))

    def run(name, action, *args):
        if stop.is_set():
            return False
        try:
            action(*args)
            return True
        except Exception as exc:
            log.error('Scenario %s failed: %s (%s)', name, type(exc).__name__, getattr(exc, 'status_code', 'n/a'))
            return False

    try:
        while not stop.is_set() and not run('seed', sim.seed):
            stop.wait(30)
        log.info('Storage simulator initialized')
        last_tick = None
        while not stop.is_set():
            tick = sim.tick_now()
            if tick != last_tick:
                sim.run_tick(tick, run)
                last_tick = tick
                if not stop.is_set():
                    heartbeat.add(1)
            stop.wait(1)
    finally:
        credential.close()


if __name__ == '__main__':
    main()
