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
                              scan_interval_seconds=60)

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

        with open(os.path.join(self.outdir, 'logs', 'analysis', 'good_log.json')) as f:
            log = json.load(f)
        self.assertEqual('Traceback (most recent call last):\nValueError: boom', log[0]['exception'])


if __name__ == '__main__':
    unittest.main()
