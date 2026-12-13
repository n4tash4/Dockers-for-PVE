"""Returning to a fenced HA node must reclaim only its stopped enrolled copy."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from test_ha import transfer, worker, state, ID


class TransferTests(unittest.TestCase):
    def test_return_to_fenced_owner_cleans_only_enrolled_copy(self):
        for enrolled, marker in ((True, True), (False, True), (True, False)):
            with self.subTest(enrolled=enrolled, marker=marker), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / 'projects'; (root / ID).mkdir(parents=True)
                metadata = Path(temporary) / 'metadata'; metadata.mkdir()
                token = 'd' * 32
                folder = root.parent / 'transfers' / token; folder.mkdir(parents=True)
                current = {'id': ID, 'vmid': 100, 'node': 'source', 'name': 'app',
                           'migration': token, 'ha_enrolled': enrolled}
                state.write(metadata / (ID + '.json'), current)
                state.write(folder / 'state' / 'manifest.json', {'kind': 'dct-state'})
                if marker:
                    state.write(root / ID / 'ha.json', {'managed': True})
                order = []
                def clean(identifier, local):
                    self.assertEqual(local['node'], 'target')
                    self.assertEqual(state.read(worker.METADATA / (ID + '.json'))['node'], 'target')
                    order.append('clean')
                    shutil.rmtree(root / identifier)
                def restore(*args, **kwargs):
                    if (root / ID).exists():
                        raise ValueError('Restore requires a new DCT')
                    self.assertFalse((worker.METADATA / (ID + '.json')).exists())
                    order.append('restore'); (root / ID).mkdir()
                    state.write(worker.METADATA / (ID + '.json'), {'id': ID, 'vmid': 100, 'node': 'target'})
                with patch.object(worker, 'ROOT', root), patch.object(worker, 'METADATA', metadata), \
                        patch.object(transfer, 'GLOBAL_METADATA', metadata), \
                        patch.object(transfer, 'TRANSFERS', folder.parent), \
                        patch.object(worker, 'current_node', return_value='target'), patch.object(worker, 'operation'), \
                        patch.object(state, 'unpack_state'), patch.object(state, 'restore_state', side_effect=restore), \
                        patch.object(transfer, 'clean_local', side_effect=clean) as cleanup, \
                        contextlib.redirect_stdout(io.StringIO()):
                    if enrolled and marker:
                        transfer.prepare(token, ID, 'source', '')
                        self.assertEqual(order, ['clean', 'restore'])
                    else:
                        with self.assertRaisesRegex(ValueError, 'Restore requires a new DCT'):
                            transfer.prepare(token, ID, 'source', '')
                        cleanup.assert_not_called()
                    self.assertEqual(json.loads((metadata / (ID + '.json')).read_text()), current)

    def test_active_former_copy_is_not_removed(self):
        with patch.object(worker, 'container_records', return_value=[{'id': 'old', 'state': 'running'}]), \
                patch.object(worker, 'snapshot_containers', return_value=[]), patch.object(state, 'owned_mounts'), \
                patch.object(worker, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'Cannot clean an active transfer copy'):
                transfer.clean_local(ID, {'id': ID})
            run.assert_not_called()

    def test_pending_endpoint_cannot_be_silently_discarded_by_migration(self):
        with patch.object(worker, 'operation'), patch.object(worker, 'locked'), \
             patch.object(worker, 'detail', return_value={'id':ID,'node':'source'}), \
             patch.object(worker, 'assert_configuration_digest'), \
             patch.object(worker, 'load_pending_network', return_value={'mtu':1400}), \
             patch.object(worker, 'recover_guest_hook') as hooks, patch.object(transfer.state, 'write') as write:
            with self.assertRaisesRegex(ValueError, 'Apply or revert pending network'):
                transfer.migrate(ID, 'source', 'target', '')
            hooks.assert_not_called()
            write.assert_not_called()

    def test_destination_import_has_a_transfer_timeout(self):
        from unittest.mock import Mock
        with patch.object(transfer, 'ssh_command', return_value=['ssh', 'target']), patch.object(worker, 'run', return_value=Mock(stdout='{}')) as run:
            transfer.remote('target', 'prepare', 'token')
        self.assertEqual(run.call_args.kwargs['timeout'], 86400)
ANONYMOUS = '9' * 64
class RestartMigrationTests(unittest.TestCase):
    def migrate(self, info, containers=(), fail=None, images=False):
        calls = {'remote': [], 'actions': []}
        with tempfile.TemporaryDirectory() as temporary, contextlib.ExitStack() as stack:
            root, metadata = Path(temporary) / 'projects', Path(temporary) / 'metadata'
            (root / ID).mkdir(parents=True); metadata.mkdir()
            if images:
                state.write(root / ID / 'images.json', {})
            state.write(metadata / (ID + '.json'), dict(info, node='source'))
            def remote(node, *args):
                calls['remote'].append(args[0])
                return '{}' if args[0] == 'prepare' else ''
            def capture(*args, **kwargs):
                calls['capture'] = kwargs
                if fail == 'capture':
                    raise ValueError('copy failed')
                (Path(args[2])).mkdir(parents=True)
                if not kwargs['config_only']:
                    (Path(args[2]) / 'images.tar').write_bytes(b'images')
            def pack(folder, archive):
                Path(archive).write_bytes(b'state')
            for target, name, value in ((worker, 'ROOT', root), (worker, 'METADATA', metadata), (transfer, 'GLOBAL_METADATA', metadata),
                                        (transfer, 'TRANSFERS', root.parent / 'transfers')):
                stack.enter_context(patch.object(target, name, value))
            for name in ('operation', 'locked'):
                stack.enter_context(patch.object(worker, name, side_effect=lambda *a, **k: contextlib.nullcontext(type('Lock', (), {'fileno': lambda self: 3})())))
            stack.enter_context(patch.object(worker, 'detail', return_value=dict(info, node='source')))
            for name in ('assert_configuration_digest', 'recover_guest_hook', 'remove_network', 'ensure_address', 'container_records', 'run'):
                stack.enter_context(patch.object(worker, name, return_value=[]))
            stack.enter_context(patch.object(worker, 'load_pending_network', return_value={}))
            stack.enter_context(patch.object(worker, 'action', side_effect=lambda *a, **k: calls['actions'].append(a[2])))
            stack.enter_context(patch.object(worker, 'active_network_instances', return_value=[{'service': 'app', 'number': '1'}]))
            stack.enter_context(patch.object(worker, 'snapshot_containers', return_value=list(containers)))
            stack.enter_context(patch.object(worker.project_limits, 'preflight'))
            stack.enter_context(patch.object(transfer, 'check_runtime'))
            stack.enter_context(patch.object(transfer.space, 'export_size', return_value={'state_bytes': 1, 'image_bytes': 0, 'disks': []}))
            stack.enter_context(patch.object(transfer, 'destination_capacity', return_value=contextlib.nullcontext(type('Lease', (), {'update': lambda self, spec: None})())))
            stack.enter_context(patch.object(transfer.state, 'capture_state', side_effect=capture))
            stack.enter_context(patch.object(transfer.state, 'pack_state', side_effect=pack))
            stack.enter_context(patch.object(transfer.history, 'capture'))
            stack.enter_context(patch.object(transfer.history, 'cleanup_exports'))
            stack.enter_context(patch.object(transfer, 'ssh_command', return_value=['ssh']))
            stack.enter_context(patch('dctlib.transfer_io.send'))
            stack.enter_context(patch('dctlib.transfer_io.bandwidth', return_value=0))
            stack.enter_context(patch.object(worker, 'storage_config', return_value={}))
            stack.enter_context(patch.object(transfer, 'remote', side_effect=remote))
            stack.enter_context(patch.object(transfer, 'commit'))
            stack.enter_context(patch.object(transfer, 'clean_local'))
            calls['resume'] = stack.enter_context(patch.object(transfer, 'resume_instances'))
            try:
                transfer.migrate(ID, 'source', 'target', '', None, 1)
            except ValueError as error:
                calls['error'] = str(error)
        return calls
    def test_default_migration_ships_state_and_resumes(self):
        calls = self.migrate({'id': ID, 'vmid': 100})
        self.assertFalse(calls['capture']['config_only'])
        self.assertEqual(calls['remote'], ['prepare', 'finish', 'resume'])
    def test_container_restart_migration_stops_ships_config_and_starts(self):
        calls = self.migrate({'id': ID, 'vmid': 100, 'container_restart': 1})
        self.assertEqual(calls['actions'], ['shutdown'])
        self.assertTrue(calls['capture']['config_only'])
        self.assertEqual(calls['remote'], ['prepare', 'finish', 'start'])
        calls['resume'].assert_not_called()
    def test_container_restart_rejects_unshippable_state_before_shutdown(self):
        container = {'Id': '1' * 64, 'Name': '/bd-app-1', 'Mounts': [{'Type': 'volume', 'Name': ANONYMOUS, 'Destination': '/cache'}]}
        for kwargs, message in (({'containers': [container]}, 'anonymous volume /cache of bd-app-1'), ({'images': True}, 'images.json')):
            with self.subTest(message=message):
                calls = self.migrate({'id': ID, 'vmid': 100, 'container_restart': 1}, **kwargs)
                self.assertIn(message, calls['error'])
                self.assertEqual(calls['actions'], [])
                self.assertNotIn('capture', calls)
        self.assertNotIn('error', self.migrate({'id': ID, 'vmid': 100}, containers=[container], images=True))
    def test_container_restart_failure_after_stop_restarts_source(self):
        calls = self.migrate({'id': ID, 'vmid': 100, 'container_restart': 1}, fail='capture')
        self.assertEqual(calls['error'], 'copy failed')
        self.assertEqual(calls['actions'], ['shutdown'])
        self.assertEqual(calls['remote'], ['abort'])
        calls['resume'].assert_called_once_with(ID, [{'service': 'app', 'number': '1'}])
    def test_destination_pulls_images_before_reporting_ready(self):
        for restart in (True, False):
            with self.subTest(restart=restart), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / 'projects'; root.mkdir()
                metadata = Path(temporary) / 'metadata'; metadata.mkdir()
                token = 'd' * 32
                folder = root.parent / 'transfers' / token; folder.mkdir(parents=True)
                state.write(metadata / (ID + '.json'), dict({'id': ID, 'vmid': 100, 'node': 'source', 'migration': token}, **({'container_restart': 1} if restart else {})))
                state.write(folder / 'state' / 'manifest.json', dict({'kind': 'dct-state'}, **({'restart_migration': True} if restart else {})))
                def restore(*args, **kwargs):
                    state.write(worker.METADATA / (ID + '.json'), {'id': ID, 'vmid': 100, 'node': 'target'})
                def run(command, **kwargs):
                    raise ValueError('pull failed')
                with patch.object(worker, 'ROOT', root), patch.object(worker, 'METADATA', metadata), \
                        patch.object(transfer, 'GLOBAL_METADATA', metadata), patch.object(transfer, 'TRANSFERS', folder.parent), \
                        patch.object(worker, 'current_node', return_value='target'), patch.object(worker, 'operation'), \
                        patch.object(state, 'unpack_state'), patch.object(state, 'restore_state', side_effect=restore), \
                        patch.object(worker, 'run', side_effect=run) as pull, patch.object(transfer.history, 'restore'), \
                        contextlib.redirect_stdout(io.StringIO()):
                    if restart:
                        with self.assertRaisesRegex(ValueError, 'pull failed'):
                            transfer.prepare(token, ID, 'source', '')
                        self.assertEqual(pull.call_args.args[0][-1], 'pull')
                        self.assertFalse((folder / 'ready.json').exists())
                    else:
                        transfer.prepare(token, ID, 'source', '')
                        pull.assert_not_called()
    def test_recovery_after_commit_starts_restart_migration(self):
        for restart, action in ((True, 'start'), (False, 'resume')):
            with self.subTest(restart=restart), tempfile.TemporaryDirectory() as temporary:
                metadata = Path(temporary) / 'metadata'; metadata.mkdir()
                token = 'e' * 32
                folder = Path(temporary) / 'transfers' / token; folder.mkdir(parents=True)
                info = {'id': ID, 'vmid': 100, 'node': 'source'}
                state.write(folder / 'source.json', info)
                state.write(folder / 'target.json', dict({'node': 'target', 'resume': [{'service': 'app', 'number': '1'}], 'timeout': 90},
                                                         **({'restart': True} if restart else {})))
                state.write(metadata / (ID + '.json'), dict(info, node='target'))
                with patch.object(transfer, 'GLOBAL_METADATA', metadata), patch.object(transfer, 'TRANSFERS', folder.parent), \
                        patch.object(worker, 'operation_state', return_value={}), patch.object(worker, 'operation'), \
                        patch('dctlib.recovery.require_docker'), patch.object(transfer, 'private_metadata', return_value=contextlib.nullcontext()), \
                        patch.object(worker, 'write_json'), patch.object(transfer, 'clean_local'), patch.object(transfer.history, 'cleanup_exports'), \
                        patch.object(transfer, 'remote') as remote:
                    transfer.recover(token)
                self.assertEqual(remote.call_args.args[1], action)
                if restart:
                    self.assertEqual(remote.call_args.args[1:], ('start', ID, 90))
    def test_start_action_has_a_transfer_timeout(self):
        from unittest.mock import Mock
        with patch.object(transfer, 'ssh_command', return_value=['ssh', 'target']), patch.object(worker, 'run', return_value=Mock(stdout='')) as run:
            transfer.remote('target', 'start', ID, 180)
        self.assertEqual(run.call_args.kwargs['timeout'], 86400)
