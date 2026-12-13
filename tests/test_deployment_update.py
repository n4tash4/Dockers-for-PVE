"""Deployment edits reject unsafe changes and hand accepted ones to the transactional swap."""
import contextlib
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from test_worker import worker
from dctlib import deployment
ID = 'cd' * 16
DIGEST = 'f' * 64
PREVIOUS = {'name': 'demo', 'mode': 'compose', 'compose': 'services: {web: {image: busybox:1}}', 'environment': 'A=1\n',
    'bridge': 'vmbr0', 'address': '192.0.2.10/24', 'ipv4mode': 'static', 'vmid': 105}
class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ID).mkdir()
        self.state = 'exited'
        self.existing = {'vmid': 105, 'bridge': 'vmbr0', 'name': 'demo', 'address': '192.0.2.10/24', 'deployment': copy.deepcopy(PREVIOUS)}
        self.applied = []
        @contextlib.contextmanager
        def unlimited():
            yield
        patches = [patch('dctlib.operation_capacity.reserve', unlimited), patch.object(worker, 'LOCK', self.root / 'node.lock'),
            patch.object(worker, 'ROOT', self.root), patch.object(worker, 'detail', side_effect=lambda *_: self.existing),
            patch.object(worker, 'container_records', side_effect=lambda _: [{'id': '1' * 64, 'service': 'web', 'state': self.state}]),
            patch.object(worker, 'load_pending', return_value={}), patch.object(worker, 'load_pending_network', return_value={}),
            patch.object(worker, 'prepare', return_value={'prepared': True}), patch.object(worker, 'check_protected_layout'),
            patch.object(worker, 'compose_base', return_value=['docker', '--project-directory', 'x']),
            patch.object(worker, 'capture', return_value='{}'), patch.object(worker, 'refresh'),
            patch.object(deployment, 'read_json', return_value={'services': {}}),
            patch.object(deployment, 'compose_values', return_value={'services': {}}),
            patch('dctlib.deployment_edit.apply', side_effect=lambda *args: self.applied.append(args))]
        for item in patches:
            item.start(); self.addCleanup(item.stop)
        patch.object(worker, 'assert_configuration_digest', side_effect=self.check_digest).start()
        self.addCleanup(patch.stopall)
    def check_digest(self, identifier, node, digest):
        if digest and digest != DIGEST:
            raise ValueError('checksum mismatch (file change by other user?)')
    def edit(self, **changes):
        return deployment.update(ID, 'pve', dict(copy.deepcopy(PREVIOUS), **changes), DIGEST)
    def test_new_compose_and_env_reach_the_transactional_swap(self):
        self.edit(compose='services: {web: {image: busybox:1, command: [sleep, "9"]}}', environment='A=2\nB=3\n')
        self.assertEqual(len(self.applied), 1)
        data = self.applied[0][1]
        self.assertIn('sleep', data['compose'])
        self.assertEqual(data['environment'], 'A=2\nB=3\n')
    def test_running_project_is_rejected_before_any_change(self):
        self.state = 'running'
        with self.assertRaisesRegex(ValueError, 'Stop the affected service or DCT'):
            self.edit(environment='A=2\n')
        self.assertEqual(self.applied, [])
    def test_stale_digest_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            deployment.update(ID, 'pve', copy.deepcopy(PREVIOUS), '0' * 64)
        self.assertEqual(self.applied, [])
    def test_name_bridge_address_and_vmid_cannot_change(self):
        for changes, message in ((dict(name='other'), 'Network settings cannot be changed'), (dict(bridge='vmbr1'), 'Network settings cannot be changed'),
                (dict(address='192.0.2.11/24'), 'project IP cannot be changed'), (dict(vmid=106), 'DCT ID cannot be changed')):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                self.edit(**changes)
        self.assertEqual(self.applied, [])
    def test_pending_changes_block_the_edit(self):
        with patch.object(worker, 'load_pending', return_value={'web': {'read_only': True}}), self.assertRaisesRegex(ValueError, 'Apply or revert pending'):
            self.edit(environment='A=2\n')
        self.assertEqual(self.applied, [])
if __name__ == '__main__':
    unittest.main()
