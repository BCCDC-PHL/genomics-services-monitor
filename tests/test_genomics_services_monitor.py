"""
Tests for the genomics-services-monitor script.

Run from the top of the repo with:

    python -m unittest discover tests
"""

import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT_PATH = os.path.join(os.path.dirname(__file__), '..', 'genomics-services-monitor')


def load_script():
    """The script has no .py extension, so it's loaded by path."""
    loader = importlib.machinery.SourceFileLoader('genomics_services_monitor', SCRIPT_PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


gsm = load_script()


class ParseLogLinesTest(unittest.TestCase):

    def test_valid_lines(self):
        entries, failures = gsm.parse_log_lines([
            '{"timestamp": "t1", "level": "INFO", "message": {"event_type": "a"}}',
            '',
            '{"timestamp": "t2", "level": "INFO", "message": {"event_type": "b"}}',
        ])
        self.assertEqual(['t1', 't2'], [e['timestamp'] for e in entries])
        self.assertEqual([], failures)

    def test_traceback_attached_to_previous_entry(self):
        entries, failures = gsm.parse_log_lines([
            '{"timestamp": "t1", "level": "INFO", "message": {"event_type": "a"}}',
            '{"timestamp": "t2", "level": "ERROR", "message": {"event_type": "failed"}}',
            'Traceback (most recent call last):',
            '  File "core.py", line 10, in run',
            '    1 / 0',
            'ZeroDivisionError: division by zero',
            '{"timestamp": "t3", "level": "INFO", "message": {"event_type": "c"}}',
        ])
        self.assertEqual(3, len(entries))
        self.assertNotIn('exception', entries[0])
        self.assertEqual(
            'Traceback (most recent call last):\n'
            '  File "core.py", line 10, in run\n'
            '    1 / 0\n'
            'ZeroDivisionError: division by zero',
            entries[1]['exception'])
        self.assertNotIn('exception', entries[2])
        self.assertEqual([], failures)

    def test_chained_traceback_keeps_blank_lines(self):
        entries, _ = gsm.parse_log_lines([
            '{"timestamp": "t1", "level": "ERROR", "message": {"event_type": "failed"}}',
            'Traceback (most recent call last):',
            'KeyError: 1',
            '',
            'During handling of the above exception, another exception occurred:',
            '',
            'Traceback (most recent call last):',
            'ValueError: 2',
            '',
        ])
        self.assertEqual(
            'Traceback (most recent call last):\nKeyError: 1\n\n'
            'During handling of the above exception, another exception occurred:\n\n'
            'Traceback (most recent call last):\nValueError: 2',
            entries[0]['exception'])

    def test_appends_to_existing_exception(self):
        entries, _ = gsm.parse_log_lines([
            '{"timestamp": "t1", "level": "ERROR", "message": {}, "exception": "first"}',
            'second',
        ])
        self.assertEqual('first\nsecond', entries[0]['exception'])

    def test_continuation_with_no_entry_is_a_failure(self):
        entries, failures = gsm.parse_log_lines([
            '    1 / 0',
            'ZeroDivisionError: division by zero',
            '{"timestamp": "t1", "level": "INFO", "message": {}}',
        ])
        self.assertEqual(1, len(entries))
        self.assertNotIn('exception', entries[0])
        self.assertEqual(2, len(failures))

    def test_invalid_json_is_a_failure(self):
        entries, failures = gsm.parse_log_lines([
            '{"timestamp": "t1", "level": "INFO", "message": plain text}',
            '{"timestamp": "t2", "level": "INFO", "message": {}}',
        ])
        self.assertEqual(['t2'], [e['timestamp'] for e in entries])
        self.assertEqual(1, len(failures))
        self.assertIn('plain text', failures[0][0])

    def test_traceback_after_invalid_entry_goes_to_last_valid_entry(self):
        # Documents current behaviour: the invalid entry is dropped, so its
        # traceback attaches to the entry before it.
        entries, failures = gsm.parse_log_lines([
            '{"timestamp": "t1", "level": "INFO", "message": {}}',
            '{"timestamp": "t2", "level": "ERROR", "message": broken}',
            'Traceback (most recent call last):',
        ])
        self.assertEqual(1, len(entries))
        self.assertEqual(1, len(failures))

    def test_old_formatter_fixups(self):
        entries, failures = gsm.parse_log_lines([
            '{"timestamp": "t1", "level": "INFO", "module", "core", "function_name": "f", "line_num", 3, "message": {}}',
        ])
        self.assertEqual([], failures)
        self.assertEqual('core', entries[0]['module'])
        self.assertEqual(3, entries[0]['line_num'])

    def test_non_object_json_is_a_failure(self):
        _, failures = gsm.parse_log_lines(['{"a": 1} trailing'])
        self.assertEqual(1, len(failures))


class WriteJsonAtomicTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, 'services.json')

    def tearDown(self):
        self.dir.cleanup()

    def test_writes_json_and_leaves_no_temp_files(self):
        gsm.write_json_atomic(self.path, [{'a': 1}])
        with open(self.path) as f:
            self.assertEqual([{'a': 1}], json.load(f))
        self.assertEqual(['services.json'], os.listdir(self.dir.name))

    def test_new_file_gets_normal_permissions(self):
        umask = os.umask(0o022)
        try:
            gsm.write_json_atomic(self.path, [])
        finally:
            os.umask(umask)
        self.assertEqual(0o644, stat.S_IMODE(os.stat(self.path).st_mode))

    def test_keeps_permissions_of_replaced_file(self):
        gsm.write_json_atomic(self.path, [])
        os.chmod(self.path, 0o640)
        gsm.write_json_atomic(self.path, [1])
        self.assertEqual(0o640, stat.S_IMODE(os.stat(self.path).st_mode))

    def test_failed_write_leaves_old_file_and_no_temp_files(self):
        gsm.write_json_atomic(self.path, ['old'])
        with self.assertRaises(TypeError):
            gsm.write_json_atomic(self.path, [object()])
        with open(self.path) as f:
            self.assertEqual(['old'], json.load(f))
        self.assertEqual(['services.json'], os.listdir(self.dir.name))


class ServiceStatusTest(unittest.TestCase):

    def test_failed_status_keeps_last_known_status(self):
        previous = [{'service_name': 'foo', 'service_id': 'foo.service', 'account': 'a',
                     'active_state': 'active', 'timestamp_checked': '2026-01-01 12:00:00'}]
        status = gsm.failed_service_status('foo', previous, 'Failed to connect to bus')
        self.assertEqual('active', status['active_state'])
        self.assertEqual('2026-01-01 12:00:00', status['timestamp_checked'])
        self.assertEqual('Failed to connect to bus', status['check_error'])
        self.assertIn('timestamp_check_failed', status)
        self.assertNotIn('check_error', previous[0])

    def test_failed_status_for_new_service(self):
        with mock.patch.object(gsm, 'current_account', return_value='a'):
            status = gsm.failed_service_status('bar.service', [], 'boom')
        self.assertEqual({'service_name': 'bar', 'service_id': 'bar.service', 'account': 'a',
                          'active_state': 'unknown', 'check_error': 'boom'},
                         {k: v for k, v in status.items() if k != 'timestamp_check_failed'})

    def test_successful_check_clears_error(self):
        previous = {'service_id': 'foo.service', 'active_state': 'unknown',
                    'check_error': 'boom', 'timestamp_check_failed': 't0'}
        current = {'service_id': 'foo.service', 'active_state': 'active', 'timestamp_checked': 't1'}
        status = gsm.update_service_status(previous, current)
        self.assertNotIn('check_error', status)
        self.assertNotIn('timestamp_check_failed', status)
        self.assertEqual('t1', status['timestamp_last_active'])

    def test_current_account_falls_back_without_a_terminal(self):
        with mock.patch.object(gsm.os, 'getlogin', side_effect=OSError(25, 'Inappropriate ioctl for device')), \
             mock.patch.object(gsm.getpass, 'getuser', return_value='svc'):
            self.assertEqual('svc', gsm.current_account())


def fake_stat(pid, comm, utime, stime, cutime, cstime, threads):
    """A /proc/<pid>/stat line; fields after the name are numbered from 3."""
    fields = ['S', '1', '1', '1', '0', '-1', '0', '0', '0', '0', '0',
              str(utime), str(stime), str(cutime), str(cstime), '20', '0', str(threads)]
    return f"{pid} ({comm}) " + ' '.join(fields) + ' 0 0\n'


class ResourceUsageTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.proc = os.path.join(self.dir.name, 'proc')
        self.cgroup_root = os.path.join(self.dir.name, 'cgroup')
        self.control_group = '/user.slice/user-1000.slice/user@1000.service/auto-cpo.service'
        service_cgroup = self.cgroup_root + self.control_group
        os.makedirs(os.path.join(service_cgroup, 'sub'))
        with open(os.path.join(service_cgroup, 'cgroup.procs'), 'w') as f:
            f.write('100\n101\n999\n')  # 999 has exited
        with open(os.path.join(service_cgroup, 'sub', 'cgroup.procs'), 'w') as f:
            f.write('102\n')
        ticks = gsm.CLOCK_TICKS_PER_SECOND
        # (pid, name, cpu seconds (utime, stime, cutime, cstime), threads, Pss kB or None, VmRSS kB)
        processes = [
            (100, 'python', (1, 1, 2, 0), 1, 4000, 8000),
            (101, 'java (nextflow) main', (10, 0, 0, 0), 40, 1000000, 1100000),
            (102, 'bash', (0, 0, 0, 0), 1, None, 3000),  # smaps_rollup not readable
        ]
        for pid, comm, cpu, threads, pss, rss in processes:
            d = os.path.join(self.proc, str(pid))
            os.makedirs(d)
            with open(os.path.join(d, 'stat'), 'w') as f:
                f.write(fake_stat(pid, comm, *(c * ticks for c in cpu), threads))
            with open(os.path.join(d, 'status'), 'w') as f:
                f.write(f"Name:\t{comm}\nVmRSS:\t{rss} kB\n")
            if pss is not None:
                with open(os.path.join(d, 'smaps_rollup'), 'w') as f:
                    f.write(f"00-ff ---p 0 00:00 0 [rollup]\nRss: {rss} kB\nPss: {pss} kB\n")

    def tearDown(self):
        self.dir.cleanup()

    def collect(self, properties):
        real_open = open

        def fake_open(path, *args, **kwargs):
            # A smaps_rollup we can't read, as for another user's process.
            if str(path).endswith('/102/smaps_rollup'):
                raise PermissionError(13, 'Permission denied')
            return real_open(path, *args, **kwargs)

        with mock.patch('builtins.open', side_effect=fake_open):
            return gsm.collect_resource_usage(properties, proc_root=self.proc, cgroup_roots=[self.cgroup_root])

    def test_parse_systemd_uint(self):
        self.assertEqual(5, gsm.parse_systemd_uint('5'))
        self.assertIsNone(gsm.parse_systemd_uint('[not set]'))
        self.assertIsNone(gsm.parse_systemd_uint('18446744073709551615'))
        self.assertIsNone(gsm.parse_systemd_uint(None))

    def test_from_proc_on_cgroups_v1(self):
        usage = self.collect({'MemoryCurrent': '[not set]', 'CPUUsageNSec': '[not set]',
                              'ControlGroup': self.control_group})
        self.assertEqual('procfs', usage['metrics_source'])
        self.assertEqual(3, usage['num_processes'])
        self.assertEqual(42, usage['tasks'])
        # PSS for 100 and 101, VmRSS for 102 (smaps_rollup unreadable)
        self.assertEqual((4000 + 1000000 + 3000) * 1024, usage['memory_bytes'])
        # CPU includes waited-for children (cutime)
        self.assertEqual(14 * 1_000_000_000, usage['cpu_usage_nsec'])
        self.assertIsNone(usage['cpu_percent'])
        self.assertIsNotNone(usage['metrics_sample_time'])

    def test_from_systemd_when_available(self):
        usage = self.collect({'MemoryCurrent': '2048', 'CPUUsageNSec': '5000', 'TasksCurrent': '7',
                              'ControlGroup': self.control_group})
        self.assertEqual({'memory_bytes': 2048, 'cpu_usage_nsec': 5000, 'tasks': 7,
                          'metrics_source': 'systemd', 'num_processes': None},
                         {k: usage[k] for k in ['memory_bytes', 'cpu_usage_nsec', 'tasks',
                                                'metrics_source', 'num_processes']})

    def test_not_running(self):
        self.assertEqual(gsm.no_resource_usage(), self.collect({'ControlGroup': ''}))
        self.assertEqual(gsm.no_resource_usage(), self.collect({'ControlGroup': '/no/such.service'}))

    def test_cpu_percent(self):
        previous = {'cpu_usage_nsec': 10_000_000_000, 'metrics_sample_time': 1000.0,
                    'main_pid': 100, 'metrics_source': 'procfs'}
        current = {'cpu_usage_nsec': 40_000_000_000, 'metrics_sample_time': 1060.0,
                   'main_pid': 100, 'metrics_source': 'procfs'}
        self.assertEqual(50.0, gsm.cpu_percent(previous, current))
        self.assertEqual(250.0, gsm.cpu_percent(previous, dict(current, cpu_usage_nsec=160_000_000_000)))
        with self.subTest('restarted'):
            self.assertIsNone(gsm.cpu_percent(previous, dict(current, main_pid=200)))
        with self.subTest('counter went down'):
            self.assertIsNone(gsm.cpu_percent(previous, dict(current, cpu_usage_nsec=1)))
        with self.subTest('no previous sample'):
            self.assertIsNone(gsm.cpu_percent({}, current))
            self.assertIsNone(gsm.cpu_percent(dict(previous, cpu_usage_nsec=None), current))
        with self.subTest('source changed'):
            self.assertIsNone(gsm.cpu_percent(previous, dict(current, metrics_source='systemd')))


class HistoryTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, 'svc_metrics.jsonl')
        self.now = gsm.datetime.datetime(2026, 1, 2, 12, 0, 0)

    def tearDown(self):
        self.dir.cleanup()

    def ts(self, hours_ago):
        return (self.now - gsm.datetime.timedelta(hours=hours_ago)).strftime(gsm.TIMESTAMP_FORMAT)

    def write_lines(self, text):
        with open(self.path, 'w') as f:
            f.write(text)

    def lines(self):
        with open(self.path) as f:
            return f.read().splitlines()

    def test_appends_one_line_per_sample(self):
        gsm.append_history(self.path, {'timestamp': self.ts(1), 'v': 1}, self.now, 24 * 3600)
        gsm.append_history(self.path, {'timestamp': self.ts(0), 'v': 2}, self.now, 24 * 3600)
        self.assertEqual([json.dumps({'timestamp': self.ts(1), 'v': 1}, separators=(',', ':')),
                          json.dumps({'timestamp': self.ts(0), 'v': 2}, separators=(',', ':'))],
                         self.lines())

    def test_same_timestamp_isnt_recorded_twice(self):
        gsm.append_history(self.path, {'timestamp': self.ts(0), 'v': 1}, self.now, 3600)
        gsm.append_history(self.path, {'timestamp': self.ts(0), 'v': 2}, self.now, 3600)
        self.assertEqual([{'timestamp': self.ts(0), 'v': 1}], gsm.read_history(self.path))

    def test_old_samples_kept_until_an_hour_past_the_window(self):
        # 24-hour window: a 24.5-hour-old sample stays until it's over 25 hours old.
        self.write_lines(json.dumps({'timestamp': self.ts(24.5)}) + '\n' + json.dumps({'timestamp': self.ts(23)}) + '\n')
        gsm.append_history(self.path, {'timestamp': self.ts(0)}, self.now, 24 * 3600)
        self.assertEqual(3, len(gsm.read_history(self.path)))

    def test_compacts_when_oldest_is_over_an_hour_past_the_window(self):
        self.write_lines(json.dumps({'timestamp': self.ts(25.5)}) + '\n' + json.dumps({'timestamp': self.ts(24.2)}) + '\n'
                         + json.dumps({'timestamp': self.ts(23)}) + '\n')
        gsm.append_history(self.path, {'timestamp': self.ts(0)}, self.now, 24 * 3600)
        self.assertEqual([self.ts(23), self.ts(0)], [s['timestamp'] for s in gsm.read_history(self.path)])
        self.assertEqual(['svc_metrics.jsonl'], os.listdir(self.dir.name))

    def test_recovers_from_a_line_cut_short(self):
        self.write_lines(json.dumps({'timestamp': self.ts(1)}) + '\n{"timestamp": "2026-01-')
        gsm.append_history(self.path, {'timestamp': self.ts(0)}, self.now, 24 * 3600)
        self.assertEqual([self.ts(1), self.ts(0)], [s['timestamp'] for s in gsm.read_history(self.path)])
        self.assertEqual(json.dumps({'timestamp': self.ts(0)}, separators=(',', ':')), self.lines()[-1])

    def test_unreadable_first_line_is_compacted_away(self):
        self.write_lines('garbage\n' + json.dumps({'timestamp': self.ts(1)}) + '\n')
        gsm.append_history(self.path, {'timestamp': self.ts(0)}, self.now, 24 * 3600)
        self.assertEqual(2, len(self.lines()))

    def test_read_last_sample_reads_only_the_end(self):
        self.write_lines(''.join(json.dumps({'timestamp': self.ts(0), 'i': i}) + '\n' for i in range(2000)))
        self.assertEqual(1999, gsm.read_last_sample(self.path, chunk_size=200)['i'])
        self.assertIsNone(gsm.read_last_sample(os.path.join(self.dir.name, 'missing.jsonl')))

    def test_migrates_json_history(self):
        json_path = os.path.join(self.dir.name, 'svc_metrics.json')
        with open(json_path, 'w') as f:
            json.dump([{'timestamp': self.ts(1)}, {'timestamp': self.ts(0)}], f)
        with mock.patch('builtins.print'):
            gsm.migrate_json_history(json_path, self.path)
        self.assertFalse(os.path.exists(json_path))
        self.assertEqual([self.ts(1), self.ts(0)], [s['timestamp'] for s in gsm.read_history(self.path)])
        with self.subTest('nothing to do once migrated'):
            gsm.migrate_json_history(json_path, self.path)

    def test_migration_leaves_an_existing_jsonl_history_alone(self):
        json_path = os.path.join(self.dir.name, 'svc_metrics.json')
        with open(json_path, 'w') as f:
            json.dump([{'timestamp': self.ts(1)}], f)
        self.write_lines(json.dumps({'timestamp': self.ts(0)}) + '\n')
        gsm.migrate_json_history(json_path, self.path)
        self.assertEqual([self.ts(0)], [s['timestamp'] for s in gsm.read_history(self.path)])

    def test_service_history_sample(self):
        status = {'timestamp_checked': 't', 'memory_bytes': 5, 'cpu_percent': 1.5, 'tasks': 3,
                  'main_pid': 9, 'metrics_sample_time': 100.0}
        self.assertEqual({'timestamp': 't', 'memory_bytes': 5, 'cpu_percent': 1.5, 'tasks': 3, 'main_pid': 9},
                         gsm.service_history_sample(status))
        with self.subTest('not running'):
            self.assertIsNone(gsm.service_history_sample(dict(status, metrics_sample_time=None)))
        with self.subTest('check failed: figures are from an earlier check'):
            self.assertIsNone(gsm.service_history_sample(dict(status, check_error='boom')))


class HostMetricsTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.proc = os.path.join(self.dir.name, 'proc')
        os.makedirs(self.proc)
        with open(os.path.join(self.proc, 'meminfo'), 'w') as f:
            f.write('MemTotal:       65536000 kB\nMemFree:  1000 kB\nMemAvailable:   32768000 kB\n'
                    'SwapTotal:       8192000 kB\nSwapFree:        8000000 kB\nHugePages_Total:       0\n')
        with open(os.path.join(self.proc, 'loadavg'), 'w') as f:
            f.write('3.50 2.25 1.00 2/1758 41042\n')
        self.write_stat(user=100, system=50, idle=800, iowait=50)
        self.path = os.path.join(self.dir.name, 'host_metrics.jsonl')

    def tearDown(self):
        self.dir.cleanup()

    def write_stat(self, user, system, idle, iowait):
        with open(os.path.join(self.proc, 'stat'), 'w') as f:
            f.write(f"cpu  {user} 0 {system} {idle} {iowait} 0 0 0 0 0\ncpu0 1 2 3 4 5 6 7 8 9 10\n")

    def test_read_host_metrics(self):
        m = gsm.read_host_metrics(self.proc)
        self.assertEqual(65536000 * 1024, m['memory_total_bytes'])
        self.assertEqual(32768000 * 1024, m['memory_available_bytes'])
        self.assertEqual(8000000 * 1024, m['swap_free_bytes'])
        self.assertEqual((3.5, 2.25, 1.0), (m['load_1'], m['load_5'], m['load_15']))
        self.assertEqual(150, m['cpu_busy_ticks'])
        self.assertEqual(1000, m['cpu_total_ticks'])

    def test_cpu_percent_from_successive_samples(self):
        t0 = gsm.datetime.datetime(2026, 1, 2, 12, 0, 0)
        gsm.record_host_metrics(self.path, t0, 3600, self.proc)
        self.assertIsNone(gsm.read_last_sample(self.path)['cpu_percent'])
        # 100 more ticks, 25 of them busy
        self.write_stat(user=120, system=55, idle=870, iowait=55)
        gsm.record_host_metrics(self.path, t0 + gsm.datetime.timedelta(minutes=1), 3600, self.proc)
        self.assertEqual(2, len(gsm.read_history(self.path)))
        self.assertEqual(25.0, gsm.read_last_sample(self.path)['cpu_percent'])

    def test_host_cpu_percent_edge_cases(self):
        self.assertIsNone(gsm.host_cpu_percent(None, {'cpu_busy_ticks': 1, 'cpu_total_ticks': 2}))
        self.assertIsNone(gsm.host_cpu_percent({'cpu_busy_ticks': 1, 'cpu_total_ticks': 2},
                                               {'cpu_busy_ticks': 1, 'cpu_total_ticks': 2}))
        self.assertIsNone(gsm.host_cpu_percent({}, {'cpu_busy_ticks': 1, 'cpu_total_ticks': 2}))


class ScanTest(unittest.TestCase):
    """scan() with systemctl and the logs stubbed out."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = self.dir.name
        self.good_log = os.path.join(d, 'good.log')
        with open(self.good_log, 'w') as f:
            f.write('{"timestamp": "t1", "level": "ERROR", "message": {"event_type": "x"}}\n'
                    'Traceback (most recent call last):\n'
                    'ValueError: boom\n')
        self.services_list = os.path.join(d, 'services.csv')
        with open(self.services_list, 'w') as f:
            f.write('service_name,log_path\n'
                    f'good,{self.good_log}\n'
                    'broken,\n'
                    'also-good,\n')
        self.outdir = os.path.join(d, 'out')
        os.makedirs(self.outdir)
        self.status_path = os.path.join(self.outdir, 'analysis_services.json')
        gsm.write_json_atomic(self.status_path, [])
        self.args = mock.Mock(services_list=self.services_list,
                              service_status_outdir=self.outdir,
                              service_status_prefix='analysis',
                              scan_interval_seconds=60,
                              metrics_history_hours=24,
                              host_metrics=False)

    def tearDown(self):
        self.dir.cleanup()

    def fake_check_service(self, service_name):
        if service_name == 'broken':
            raise subprocess.CalledProcessError(1, ['systemctl'], stderr='Failed to connect to bus\n')
        return {'service_name': service_name, 'service_id': f'{service_name}.service', 'account': 'a',
                'active_state': 'active', 'sub_state': 'running',
                'timestamp_started': '2026-01-01 00:00:00', 'timestamp_checked': '2026-01-01 12:00:00'}

    def test_one_failing_service_doesnt_stop_the_scan(self):
        with mock.patch.object(gsm, 'check_service', side_effect=self.fake_check_service), \
             mock.patch.object(gsm, 'current_account', return_value='a'), \
             mock.patch('builtins.print'):
            gsm.scan(self.args, self.status_path)

        with open(self.status_path) as f:
            statuses = {s['service_name']: s for s in json.load(f)}
        self.assertEqual({'good', 'broken', 'also-good'}, set(statuses))
        self.assertEqual('Failed to connect to bus', statuses['broken']['check_error'])
        self.assertEqual('unknown', statuses['broken']['active_state'])
        self.assertNotIn('check_error', statuses['good'])

        self.assertFalse(os.path.exists(os.path.join(self.outdir, 'metrics', 'analysis', 'host_metrics.jsonl')))

        with open(os.path.join(self.outdir, 'logs', 'analysis', 'good_log.json')) as f:
            log = json.load(f)
        self.assertEqual('Traceback (most recent call last):\nValueError: boom', log[0]['exception'])


if __name__ == '__main__':
    unittest.main()
