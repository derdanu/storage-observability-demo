from collections import Counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scenarios import ARCHIVE, CAPACITY_WAVES, DOWNLOADS, INGEST, SCRATCH, Simulator, payload, verify, wave_phase


class Storage:
    def __init__(self):
        self.blobs = {name: {} for name in (ARCHIVE, DOWNLOADS, INGEST)}
        self.files, self.rows = {}, {}
        self.messages = []
        self.calls = Counter()

    def blob_put(self, container, path, data, seed=False):
        self.calls['blob_put'] += 1
        if not seed or path not in self.blobs[container]:
            self.blobs[container][path] = data

    def blob_get(self, container, path):
        self.calls[f'get:{container}'] += 1
        return self.blobs[container][path]

    def blob_list(self, *_):
        self.calls['blob_list'] += 1

    def blob_delete(self, container, path):
        self.calls['blob_delete'] += 1
        self.blobs[container].pop(path, None)

    def scratch_create(self):
        self.calls['scratch_create'] += 1
        self.blobs.setdefault(SCRATCH, {})

    def scratch_delete(self):
        self.calls['scratch_delete'] += 1
        self.blobs.pop(SCRATCH, None)

    def queue_depth(self):
        return len(self.messages)

    def queue_peek(self):
        self.calls['queue_peek'] += 1

    def queue_send(self, data):
        self.calls['queue_send'] += 1
        self.messages.append(SimpleNamespace(content=data))

    def queue_receive(self, count):
        self.calls['queue_receive'] += 1
        return self.messages[:count]

    def queue_delete(self, message):
        self.calls['queue_delete'] += 1
        self.messages.remove(message)

    def table_upsert(self, row, job, status):
        self.calls[f'table_{status}'] += 1
        self.rows[row] = {'JobId': job, 'Status': status}

    def table_get(self, row):
        self.calls['table_get'] += 1
        return self.rows.get(row)

    def table_delete(self, row):
        if self.rows.pop(row, None) is not None:
            self.calls['table_deleted_existing'] += 1

    def file_put(self, path, data):
        self.calls['file_put'] += 1
        self.files[path] = data

    def file_get(self, path):
        self.calls['file_get'] += 1
        return self.files[path]

    def file_list(self):
        self.calls['file_list'] += 1

    def file_delete(self, path):
        if self.files.pop(path, None) is not None:
            self.calls['file_deleted_existing'] += 1


def run(_name, scenario, *args):
    scenario(*args)
    return True


class WorkloadTest(unittest.TestCase):
    def setUp(self):
        self.storage = Storage()
        self.sim = Simulator(self.storage)
        self.sim.seed()

    def test_seed_is_stable_and_profiles_differ(self):
        self.sim.seed()
        blobs = self.storage.blobs
        self.assertEqual({name: len(items) for name, items in blobs.items()}, {INGEST: 32, DOWNLOADS: 12, ARCHIVE: 4})
        self.assertGreater(sum(map(len, blobs[ARCHIVE].values())), sum(map(len, blobs[INGEST].values())))

    def test_realistic_end_to_end_and_stable_containers(self):
        for tick in range(70):
            self.sim.run_tick(tick, run)
        self.assertEqual(set(self.storage.blobs), {INGEST, DOWNLOADS, ARCHIVE})
        self.assertEqual(self.storage.calls['scratch_create'], 2)
        self.assertEqual(self.storage.calls['scratch_delete'], 2)
        for key in ('queue_send', 'queue_peek', 'queue_receive', 'queue_delete', 'table_queued', 'table_processing',
                    'table_get', 'table_completed', 'table_deleted_existing', 'file_put', 'file_get', 'file_list',
                    'file_deleted_existing', 'blob_list', 'blob_delete'):
            with self.subTest(key=key):
                self.assertGreater(self.storage.calls[key], 0)
        self.assertEqual(self.storage.queue_depth(), 0)

    def test_burst_and_queue_guard(self):
        self.sim.run_tick(9, run)
        reads = self.storage.calls[f'get:{DOWNLOADS}']
        self.sim.run_tick(10, run)
        self.assertGreater(self.storage.calls[f'get:{DOWNLOADS}'] - reads, reads)
        sends = self.storage.calls['queue_send']
        self.sim.enqueue(11, True, 32)
        self.assertEqual(self.storage.calls['queue_send'], sends)

    def test_cleanup_of_scratch_on_failure(self):
        with patch.object(self.storage, 'blob_get', side_effect=ValueError('bad download')):
            with self.assertRaises(ValueError):
                self.sim.scratch(60, False)
        self.assertNotIn(SCRATCH, self.storage.blobs)
        self.assertIn(INGEST, self.storage.blobs)

    def test_rotating_slots_bounded_over_restarts(self):
        # Cheap fake payloads let this exercise multiple slot wraps.
        with patch('scenarios.payload', side_effect=lambda size, label: label.encode()):
            self.storage = Storage()
            for restart in range(2):
                sim = Simulator(self.storage)
                sim.seed()
                for tick in range(restart * 425, (restart + 1) * 425):
                    sim.run_tick(tick, run)
        for name, maximum in ((INGEST, 32 + 96 * 4 + 240), (DOWNLOADS, 12 + 8 + 160), (ARCHIVE, 4 + 48 * 2 + 120)):
            self.assertLessEqual(len(self.storage.blobs[name]), maximum)
        self.assertLessEqual(len(self.storage.rows), 256 * 2)
        self.assertLessEqual(len(self.storage.files), 256 * 2)

    def settle_wave(self, sim, container, tick):
        for elapsed in range(6):
            sim.capacity_wave(container, tick + elapsed)

    @patch('scenarios.payload', side_effect=lambda size, _: range(size))
    def test_hourly_wave_has_rises_and_falls_in_both_count_and_bytes(self, _payload):
        series = {name: [] for name in (INGEST, DOWNLOADS, ARCHIVE)}
        for hour in range(13):
            for name in series:
                self.settle_wave(self.sim, name, hour * 60)
                data = [blob for path, blob in self.storage.blobs[name].items() if path.startswith('capacity-wave/')]
                series[name].append((len(data), sum(map(len, data))))
        for name, limit, peak_mib in ((INGEST, 240, 120), (DOWNLOADS, 160, 120), (ARCHIVE, 120, 360)):
            with self.subTest(container=name):
                values = series[name]
                self.assertEqual(values[0], values[-1])
                self.assertEqual(max(n for n, _ in values), limit)
                self.assertEqual(max(size for _, size in values), peak_mib * 1024**2)
                for index in (0, 1):
                    changes = [b[index] - a[index] for a, b in zip(values, values[1:])]
                    self.assertTrue(any(change > 0 for change in changes))
                    self.assertTrue(any(change < 0 for change in changes))
        peaks = {name: max(range(12), key=lambda hour: values[hour][0]) for name, values in series.items()}
        self.assertEqual(len(set(peaks.values())), 3)
        self.assertLessEqual(max(sum(values[h][1] for values in series.values()) for h in range(13)), 600 * 1024**2)

    @patch('scenarios.payload', side_effect=lambda size, _: range(size))
    def test_wave_reconciles_after_restart_and_leaves_existing_blobs_alone(self, _payload):
        self.settle_wave(self.sim, INGEST, 6 * 60)
        restarted = Simulator(self.storage)
        self.settle_wave(restarted, INGEST, 12 * 60)
        self.assertEqual(len(self.storage.blobs[INGEST]), 32 + 40)
        counts = self.storage.calls.copy()
        restarted.capacity_wave(INGEST, 12 * 60 + 6)
        self.assertEqual(self.storage.calls, counts)

    @patch('scenarios.payload', side_effect=lambda size, _: range(size))
    def test_wave_limits_operations_per_tick(self, _payload):
        for tick in range(6 * 60, 6 * 60 + 7):
            before = self.storage.calls['blob_put']
            self.sim.capacity_wave(INGEST, tick)
            self.assertEqual(self.storage.calls['blob_put'] - before, 40 if tick < 366 else 0)
        self.assertEqual(len(self.storage.blobs[INGEST]), 32 + 240)

    def test_wave_phase_schedule_is_bounded_and_varied(self):
        patterns = {}
        for container, (offset, _) in CAPACITY_WAVES.items():
            patterns[container] = set()
            for cycle in range(41000, 41012):
                hours = range(cycle * 12 - offset, (cycle + 1) * 12 - offset)
                self.assertEqual([wave_phase(container, h, 'fixed') for h in hours],
                                 [phase for phase in range(4) for _ in range(3)])
                shuffled = [wave_phase(container, h, 'shuffled') for h in hours]
                self.assertEqual(shuffled, sorted(shuffled))
                lengths = tuple(shuffled.count(phase) for phase in range(4))
                self.assertTrue(all(2 <= length <= 4 for length in lengths))
                patterns[container].add(lengths)
            self.assertGreater(len(patterns[container]), 1)
        self.assertNotEqual(patterns[INGEST], patterns[ARCHIVE])

    @patch('scenarios.payload', side_effect=lambda size, _: range(size))
    def test_shuffled_schedule_reconciles_same_target_after_restart(self, _payload):
        hour = next(h for h in range(41000 * 12, 41000 * 12 + 48)
                    if wave_phase(INGEST, h, 'fixed') != wave_phase(INGEST, h, 'shuffled'))
        simulator = Simulator(self.storage, wave_schedule='shuffled')
        target, kib = CAPACITY_WAVES[INGEST][1][wave_phase(INGEST, hour, 'shuffled')]
        for worker in (simulator, Simulator(self.storage, wave_schedule='shuffled')):
            self.settle_wave(worker, INGEST, hour * 60)
            blobs = [data for path, data in self.storage.blobs[INGEST].items() if path.startswith('capacity-wave/')]
            self.assertEqual((len(blobs), sum(map(len, blobs))), (target, target * kib * 1024))
        with self.assertRaisesRegex(ValueError, 'wave_schedule'):
            Simulator(self.storage, wave_schedule='invalid')

    def test_bad_checksum_and_invalid_bounds(self):
        self.assertEqual(len(payload(64, 'demo')), 64)
        with self.assertRaises(ValueError):
            verify(b'sample', 'bad-hash')
        for args in ((1, 32), (60, 0), (600, 32)):
            with self.assertRaises(ValueError):
                Simulator(self.storage, *args)


if __name__ == '__main__':
    unittest.main()
