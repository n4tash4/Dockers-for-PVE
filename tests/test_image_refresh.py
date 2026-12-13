"""Updating images on a container-restart DCT pulls, then recreates only changed services."""
import contextlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from test_worker import worker
from dctlib import images
ID = 'ef' * 16
OLD = 'sha256:' + '1' * 64
NEW = 'sha256:' + '2' * 64
class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / ID
        self.project.mkdir()
        (self.project / 'compose.runtime.json').write_text(json.dumps({'services': {'web': {'image': 'nginx:1'}, 'db': {'image': 'pg:1'}}}))
        self.info = {'container_restart': 1, 'digest': 'd' * 64, 'ha_enrolled': True, 'node': 'n1'}
        self.state = 'running'
        self.pulled = {'nginx:1': NEW, 'pg:1': OLD}
        self.commands = []
        self.actions = []
        self.pull_error = None
        self.snapshots = []
        def run(command, **kwargs):
            self.commands.append(command)
            if command[:2] == ['docker', 'pull']:
                if self.pull_error:
                    raise RuntimeError(self.pull_error)
            return type('Result', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
        def inspect(image, platform=None):
            return {'Id': self.pulled.get(image, image), 'RepoDigests': []}
        containers = lambda *_, **__: [{'Id': 'c-' + n, 'Config': {'Labels': {'com.docker.compose.service': n, 'com.docker.compose.image': OLD}}, 'Image': OLD} for n in ('web', 'db')]
        patches = [patch.object(worker, 'ROOT', self.root), patch.object(worker, 'LOCK', self.root / 'node.lock'),
            patch.object(worker, 'detail', side_effect=lambda *_: self.info),
            patch.object(worker, 'assert_configuration_digest'),
            patch.object(worker, 'snapshot_containers', side_effect=containers),
            patch.object(worker, 'container_records', side_effect=lambda _: [{'id': 'c-' + n, 'service': n, 'state': self.state} for n in ('web', 'db')]),
            patch.object(worker, 'load_pending', return_value={}), patch.object(worker, 'load_pending_network', return_value={}),
            patch.object(worker, 'compose_base', return_value=['docker', 'compose']),
            patch.object(worker, 'run', side_effect=run), patch.object(worker, 'refresh'),
            patch.object(worker, 'action', side_effect=lambda *args: self.actions.append(args)),
            patch.object(worker, 'project_snapshot', side_effect=lambda *args: self.snapshots.append(args)),
            patch.object(worker, 'locked', contextlib.nullcontext),
            patch('dctlib.operation_capacity.reserve', contextlib.nullcontext),
            patch('dctlib.image_access.reference'), patch('dctlib.capacity.docker_space'),
            patch.object(images, 'inspect', side_effect=inspect)]
        for item in patches:
            item.start(); self.addCleanup(item.stop)
    def apply(self):
        images.apply(ID, 'n1', '', '', 'd' * 64)
        return json.loads((self.project / 'image-update.json').read_text())
    def recreated(self):
        return [c for c in self.commands if 'up' in c]
    def test_changed_image_is_pulled_then_only_that_service_restarts(self):
        plan = self.apply()
        self.assertEqual([c for c in self.commands if c[:2] == ['docker', 'pull']], [['docker', 'pull', 'nginx:1'], ['docker', 'pull', 'pg:1']])
        self.assertEqual(self.recreated(), [['docker', 'compose', 'up', '--no-start', '--no-deps', '--force-recreate', 'web']])
        self.assertEqual(self.actions, [(ID, 'n1', 'start')])
        self.assertEqual(plan['restarted'], ['web'])
        self.assertEqual(self.snapshots, [])
        self.assertFalse((self.project / 'images.json').exists())
    def test_unchanged_images_do_not_restart_and_say_why(self):
        self.pulled['nginx:1'] = OLD
        plan = self.apply()
        self.assertEqual(self.recreated(), [])
        self.assertEqual(self.actions, [])
        self.assertEqual(plan['restarted'], [])
        self.assertIn('unchanged', plan['reason'])
    def test_stopped_guest_is_recreated_but_not_started(self):
        self.state = 'exited'
        plan = self.apply()
        self.assertEqual(len(self.recreated()), 1)
        self.assertEqual(self.actions, [])
        self.assertIn('stays stopped', plan['reason'])
    def test_failed_pull_restarts_nothing(self):
        self.pull_error = 'registry down'
        with self.assertRaisesRegex(ValueError, 'no containers were restarted'):
            self.apply()
        self.assertEqual(self.recreated(), [])
        self.assertEqual(self.actions, [])
    def test_pinned_images_are_rejected_before_pulling(self):
        (self.project / 'images.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'Pinned images'):
            self.apply()
        self.assertEqual(self.commands, [])
    def test_preview_is_rejected_for_flagged_guest(self):
        with self.assertRaisesRegex(ValueError, 'one step'):
            images.preview(ID, 'n1', {'web': 'nginx:2'}, 'd' * 64)
        self.assertEqual(self.commands, [])
    def test_unflagged_apply_keeps_preview_and_snapshot_flow(self):
        self.info = {'digest': 'd' * 64, 'ha_enrolled': True}
        with self.assertRaisesRegex(ValueError, 'remove HA management'):
            self.apply()
        self.info = {'digest': 'd' * 64}
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.apply()
        self.assertEqual(self.commands, [])
    def test_unflagged_preview_still_pulls_and_records_plan(self):
        self.info = {'digest': 'd' * 64}
        plan = images.preview(ID, 'n1', {'web': 'nginx:1'}, 'd' * 64)
        self.assertEqual(plan['phase'], 'preview')
        self.assertTrue(plan['changes'][0]['changed'])
        self.assertEqual(self.recreated(), [])
if __name__ == '__main__':
    unittest.main()
