"""Deterministic resource bounds; the adapter owns Azure SDK calls."""
from datetime import datetime, timezone
from hashlib import sha256
import json
from uuid import uuid4

INGEST = 'demo-ingest'
DOWNLOADS = 'demo-downloads'
ARCHIVE = 'demo-archive'
SCRATCH = 'demo-scratch'
QUEUE = 'demo-jobs'
TABLE = 'DemoJobStatus'
SHARE = 'demo-reports'
PARTITION = 'demo'
SEEDS = ((INGEST, 32, 16 * 1024), (DOWNLOADS, 12, 256 * 1024), (ARCHIVE, 4, 2 * 1024 * 1024))


# Three-hour UTC phases are long enough to show on hourly platform metrics.
# Each profile is (phase offset in hours, ((blob count, KiB per blob), ...)).
WAVE_OPS_PER_CONTAINER_PER_TICK = 40
CAPACITY_WAVES = {
    INGEST: (0, ((40, 128), (120, 256), (240, 512), (80, 256))),
    DOWNLOADS: (1, ((30, 256), (80, 512), (160, 768), (50, 512))),
    ARCHIVE: (2, ((20, 1024), (60, 2048), (120, 3072), (40, 2048))),
}


# Four phases per cycle, each 2–4 hours, totaling exactly 12 hours.
SHUFFLED_PHASE_HOURS = tuple(
    (a, b, c, 12 - a - b - c)
    for a in range(2, 5) for b in range(2, 5) for c in range(2, 5)
    if 2 <= 12 - a - b - c <= 4 and (a, b, c) != (3, 3, 3)
)


def wave_phase(container, utc_hour, schedule):
    offset, _ = CAPACITY_WAVES[container]
    cycle, hour = divmod(utc_hour + offset, 12)
    if schedule == 'fixed':
        return hour // 3
    # Derive timings from UTC and a stable seed, not process-local RNG state.
    digest = sha256(f'blob-wave-v1:{container}:{cycle}'.encode()).digest()
    lengths = SHUFFLED_PHASE_HOURS[int.from_bytes(digest[:8], 'big') % len(SHUFFLED_PHASE_HOURS)]
    for phase, duration in enumerate(lengths):
        if hour < duration:
            return phase
        hour -= duration
    raise AssertionError('wave durations must cover the entire cycle')


def payload(size, label):
    return sha256(label.encode()).digest() * (size // 32)


def verify(data, expected):
    if sha256(data).hexdigest() != expected:
        raise ValueError('download checksum mismatch')


class Simulator:
    def __init__(self, storage, interval=60, queue_cap=32, bursts=True, wave_schedule='fixed'):
        if not 15 <= interval <= 300 or not 1 <= queue_cap <= 64:
            raise ValueError('interval must be 15–300 seconds and queue cap 1–64')
        if wave_schedule not in ('fixed', 'shuffled'):
            raise ValueError('wave_schedule must be fixed or shuffled')
        self.wave_schedule = wave_schedule
        self.storage = storage
        self.interval = interval
        self.queue_cap = queue_cap
        self.bursts = bursts
        self.wave_state = {}

    def seed(self):
        for container, count, size in SEEDS:
            for i in range(count):
                name = f'seed/{i:03}.bin'
                self.storage.blob_put(container, name, payload(size, name), seed=True)

    def ingest(self, tick, burst):
        for i in range(4 if burst else 2):
            name = f'rolling/{tick % 96:03}-{i}.bin'
            data = payload((16 + 16 * i) * 1024, str(tick))
            self.storage.blob_put(INGEST, name, data)
            if i == 0:
                verify(self.storage.blob_get(INGEST, name), sha256(data).hexdigest())
        self.storage.blob_list(INGEST, 'rolling/')
        self.storage.blob_delete(INGEST, f'rolling/{(tick - 48) % 96:03}-0.bin')

    def downloads(self, tick, burst):
        for i in range(8 if burst else 3):
            name = f'seed/{(tick + i) % 12:03}.bin'
            verify(self.storage.blob_get(DOWNLOADS, name), sha256(payload(256 * 1024, name)).hexdigest())
        if tick % 5 == 0:
            name = f'rolling/{(tick // 5) % 8:03}.bin'
            self.storage.blob_put(DOWNLOADS, name, payload(512 * 1024, str(tick)))
            self.storage.blob_delete(DOWNLOADS, f'rolling/{(tick // 5 - 4) % 8:03}.bin')

    def archive(self, tick, burst):
        period = max(1, 900 // self.interval)
        if tick % period == 0:
            slot = tick // period
            for i in range(2 if burst else 1):
                name = f'rolling/{slot % 48:03}-{i}.bin'
                self.storage.blob_put(ARCHIVE, name, payload((2 + i * 2) * 1024 * 1024, str(tick)))
            self.storage.blob_delete(ARCHIVE, f'rolling/{(slot - 24) % 48:03}-0.bin')
        name = f'seed/{tick % 4:03}.bin'
        verify(self.storage.blob_get(ARCHIVE, name), sha256(payload(2 * 1024 * 1024, name)).hexdigest())

    def capacity_wave(self, container, tick):
        _, phases = CAPACITY_WAVES[container]
        phase = wave_phase(container, tick * self.interval // 3600, self.wave_schedule)
        count, kib = phases[phase]
        remaining = WAVE_OPS_PER_CONTAINER_PER_TICK
        for slot in range(max(n for n, _ in phases)):
            name = f'capacity-wave/{slot:03}.bin'
            key = (container, name)
            desired = kib * 1024 if slot < count else 0
            if self.wave_state.get(key) == desired:
                continue
            # After a failed or uncertain write/delete, retry the slot next tick.
            self.wave_state.pop(key, None)
            if desired:
                self.storage.blob_put(container, name, payload(desired, f'{container}/{name}'))
            else:
                self.storage.blob_delete(container, name)
            self.wave_state[key] = desired
            remaining -= 1
            if not remaining:
                break

    def enqueue(self, tick, burst, depth):
        for i in range(min(2 if burst else 1, max(0, self.queue_cap - depth))):
            job = {'id': uuid4().hex, 'row': f'{tick % 256:03}-{i}', 'blob': f'rolling/{tick % 96:03}-0.bin', 'ephemeral': tick % 5 == 0}
            self.storage.table_upsert(job['row'], job['id'], 'queued')
            self.storage.queue_send(json.dumps(job))

    def process(self, tick, burst):
        self.storage.queue_peek()
        for message in self.storage.queue_receive(4 if burst else 2):
            job = json.loads(message.content)
            entity = self.storage.table_get(job['row'])
            valid = entity and entity['JobId'] == job['id']
            if valid:
                self.storage.table_upsert(job['row'], job['id'], 'processing')
                data = self.storage.blob_get(INGEST, job['blob'])
                report = json.dumps({'job': job['id'], 'bytes': len(data), 'sha256': sha256(data).hexdigest()}).encode()
                path = f'report-{job["row"]}.json'
                self.storage.file_put(path, report)
                verify(self.storage.file_get(path), sha256(report).hexdigest())
                self.storage.table_upsert(job['row'], job['id'], 'completed')
            self.storage.queue_delete(message)
            if valid and job.get('ephemeral'):
                self.storage.file_delete(path)
                self.storage.table_delete(job['row'])

    def maintenance(self, tick, _burst):
        self.storage.file_list()
        for i in range(2):
            row = f'{(tick - 64) % 256:03}-{i}'
            self.storage.file_delete(f'report-{row}.json')
            self.storage.table_delete(row)

    def scratch(self, tick, _burst):
        if tick % max(1, 3600 // self.interval) != 0:
            return
        self.storage.scratch_create()
        try:
            data = payload(32 * 1024, str(tick))
            self.storage.blob_put(SCRATCH, 'probe.bin', data)
            verify(self.storage.blob_get(SCRATCH, 'probe.bin'), sha256(data).hexdigest())
            self.storage.blob_delete(SCRATCH, 'probe.bin')
        finally:
            self.storage.scratch_delete()

    def run_tick(self, tick, run):
        minute = (tick * self.interval // 60) % 60
        burst = self.bursts and 10 <= minute < 15
        ingested = run('ingest', self.ingest, tick, burst)
        if ingested:
            run('enqueue', lambda: self.enqueue(tick, burst, self.storage.queue_depth()))
        for name in ('downloads', 'archive', 'process', 'maintenance', 'scratch'):
            run(name, getattr(self, name), tick, burst)
        for container in CAPACITY_WAVES:
            run(f'capacity-wave:{container}', self.capacity_wave, container, tick)

    def tick_now(self):
        return int(datetime.now(timezone.utc).timestamp()) // self.interval
