"""The rootless daemon may start after boot-time refresh and start requests."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from test_worker import worker
import runtime
ROOTLESS = runtime.Runtime(mode='rootless', account='dct', uid=997, gid=997, home='/home/dct', socket='/run/user/997/docker.sock')
ROOTFUL = runtime.Runtime()
def result(code):
    return subprocess.CompletedProcess(['docker'], code, '', '')
class RootlessBootTests(unittest.TestCase):
    def test_refresh_waits_until_the_daemon_is_ready(self):
        calls = [result(1), result(1), result(0)]
        with patch.object(worker.node_runtime, 'load', return_value=ROOTLESS), patch.object(worker, 'run', side_effect=calls) as docker, \
                patch.object(worker.time, 'sleep') as sleep, patch.object(worker, 'summaries', return_value=[]), \
                patch.object(worker, 'capture', return_value=''), patch.object(worker, 'ROOT', Path(tempfile.mkdtemp()) / 'projects'):
            worker.refresh('pve')
        self.assertEqual(docker.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
    def test_refresh_reports_a_daemon_that_never_becomes_ready(self):
        with patch.object(worker.node_runtime, 'load', return_value=ROOTLESS), patch.object(worker, 'run', return_value=result(1)) as docker, \
                patch.object(worker.time, 'sleep') as sleep, patch.object(worker, 'summaries') as summaries:
            with self.assertRaisesRegex(ValueError, 'did not become ready'):
                worker.refresh('pve')
        self.assertEqual(docker.call_count, 60)
        self.assertEqual(sleep.call_count, 59)
        summaries.assert_not_called()
    def test_start_waits_for_the_daemon_but_stop_does_not(self):
        with patch.object(worker.node_runtime, 'load', return_value=ROOTLESS), patch.object(worker, 'run', return_value=result(1)), \
                patch.object(worker.time, 'sleep'):
            with self.assertRaisesRegex(ValueError, 'did not become ready'):
                worker.action('a' * 32, 'pve', 'start')
            with patch.object(worker, 'locked', side_effect=RuntimeError('reached lock')):
                with self.assertRaisesRegex(RuntimeError, 'reached lock'):
                    worker.action('a' * 32, 'pve', 'stop')
    def test_rootful_runtime_never_probes_or_sleeps(self):
        with patch.object(worker.node_runtime, 'load', return_value=ROOTFUL), patch.object(worker, 'run') as docker, \
                patch.object(worker.time, 'sleep') as sleep:
            worker.wait_for_daemon()
        docker.assert_not_called()
        sleep.assert_not_called()
if __name__ == '__main__':
    unittest.main()
