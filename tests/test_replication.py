"""DCT replication must keep the last state intact and recover interrupted allocation."""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_worker import worker
from test_guest_state import state
from dctlib import space
spec = importlib.util.spec_from_file_location('replica', Path(__file__).resolve().parents[1] / 'scripts/replica.py')
replica = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {'provision': worker, 'guest_state': state}):
    spec.loader.exec_module(replica)

ID = 'a' * 32


class ReplicationTests(unittest.TestCase):
    def test_failed_format_is_retried_without_allocating_another_volume(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'projects'
            metadata = Path(temporary) / 'metadata'
            metadata.mkdir(); (root / ID).mkdir(parents=True)
            info = {'id': ID, 'vmid': 100, 'node': 'pve', 'deployment': {'environment': 'private-value'}}
            volume = {'volid': 'zfs:vm-100-disk-1', 'path': '/dev/zvol/test', 'size_mib': 256}
            with patch.object(worker, 'ROOT', root), patch.object(worker, 'METADATA', metadata), \
                    patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                    patch.object(worker, 'locked', side_effect=contextlib.nullcontext), \
                    patch.object(worker, 'detail', return_value=info), \
                    patch.object(worker, 'storage_config', return_value={'type': 'zfspool', 'storage': 'zfs', 'volid': 'zfs:vm-100-disk-0'}), \
                    patch.object(worker, 'pve_storage', return_value=dict(volume)) as storage, \
                    patch.object(worker, 'run', side_effect=ValueError('format failed')):
                # The storage bridge records allocation before returning the volume.
                (root / ID / 'allocated-volume.json').write_text('{}')
                with self.assertRaisesRegex(ValueError, 'format failed'):
                    replica.ensure(ID, 'pve', 1)
                self.assertFalse(replica.record(ID)['initialized'])
                storage.reset_mock()
                with patch.object(worker, 'run'):
                    result = replica.ensure(ID, 'pve', 1)
                self.assertTrue(result['initialized'])
                self.assertEqual(storage.call_args.args[1], 'inspect')
                self.assertEqual(result['volid'], volume['volid'])
                self.assertNotIn('private-value', (metadata / (ID + '.json')).read_text())

    def test_failed_capture_publishes_no_state_and_unmounts(self):
        import subprocess
        with tempfile.TemporaryDirectory() as temporary, patch.object(worker, 'ROOT', Path(temporary) / 'projects'), \
                patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                patch.object(replica, 'thaw'), patch.object(space, 'image_bytes', return_value=0), patch.object(worker, 'snapshot_containers'), \
                patch.object(replica, 'ensure', return_value={'volid': 'zfs:vm-100-disk-1', 'size_mib': 256}), \
                patch.object(state, 'capture_state', side_effect=ValueError('external mount')), \
                patch.object(replica, 'mount_volume', side_effect=lambda volid, point: point.mkdir()), \
                patch.object(worker, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            with self.assertRaisesRegex(ValueError, 'external mount'):
                replica.prepare(ID, 'pve', 1)
            self.assertEqual([call.args[0][0] for call in run.call_args_list], ['umount'])

    def test_sync_streams_images_into_the_volume_store_without_copying_data(self):
        import subprocess
        def tar(command, **kwargs):
            if command[0] == 'tar':
                Path(command[5]).write_bytes(b'metadata')
            return subprocess.CompletedProcess([], 0)
        with tempfile.TemporaryDirectory() as temporary, patch.object(worker, 'ROOT', Path(temporary) / 'projects'), \
                patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                patch.object(replica, 'thaw') as thaw, patch.object(space, 'image_bytes', return_value=0), patch.object(worker, 'snapshot_containers'), \
                patch.object(replica, 'ensure', return_value={'volid': 'zfs:vm-100-disk-1', 'size_mib': 256}), \
                patch.object(state, 'capture_state') as capture, \
                patch.object(replica, 'mount_volume', side_effect=lambda volid, point: point.mkdir()), \
                patch.object(worker, 'run', side_effect=tar), patch.object(os, 'sync'):
            replica.prepare(ID, 'pve', 1)
            thaw.assert_called_once_with(ID, 'pve', 1)
            store = capture.call_args.kwargs['image_store']
            self.assertEqual((store.parent.name, store.name), ('mount', 'images'))

    def test_volume_change_drops_checkpoints_and_records_every_data_disk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'projects'
            metadata = Path(temporary) / 'metadata'
            metadata.mkdir(); (root / ID).mkdir(parents=True)
            old = {'volid': 'zfs:vm-100-disk-1', 'size_mib': 256, 'initialized': True,
                   'targets': {'other': {'snapshot': '__replicate_100-0_1__', 'guid': '1'}}}
            (root / ID / 'replication.json').write_text(json.dumps(old))
            disk = {'type': 'zfspool', 'storage': 'zfs', 'volid': 'zfs:vm-100-disk-0',
                    'additional': {'mp1': {'type': 'zfspool', 'volid': 'zfs:vm-100-disk-2'}}}
            with patch.object(worker, 'ROOT', root), patch.object(worker, 'METADATA', metadata), \
                    patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                    patch.object(worker, 'locked', side_effect=contextlib.nullcontext), \
                    patch.object(worker, 'detail', return_value={'id': ID, 'vmid': 100}), \
                    patch.object(worker, 'storage_config', return_value=disk), \
                    patch.object(worker, 'pve_storage', return_value={'volid': old['volid'], 'path': '/dev/zvol/x', 'size_mib': 256}):
                result = replica.ensure(ID, 'pve', 1)
            self.assertEqual(result['volumes'], ['zfs:vm-100-disk-0', 'zfs:vm-100-disk-2'])
            self.assertEqual(result['targets'], {})

    def test_unchanged_volume_skips_storage_and_cluster_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'projects'
            metadata = Path(temporary) / 'metadata'
            metadata.mkdir(); (root / ID).mkdir(parents=True)
            volume = {'volid': 'zfs:vm-100-disk-1', 'size_mib': 256, 'node': 'pve', 'vmid': 100,
                      'initialized': True, 'volumes': ['zfs:vm-100-disk-0'], 'targets': {}}
            (root / ID / 'replication.json').write_text(json.dumps(volume))
            with patch.object(worker, 'ROOT', root), patch.object(worker, 'METADATA', metadata), \
                    patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                    patch.object(worker, 'locked', side_effect=contextlib.nullcontext), \
                    patch.object(worker, 'detail', return_value={'id': ID, 'vmid': 100, 'replication': volume}), \
                    patch.object(worker, 'storage_config', return_value={'type': 'zfspool', 'storage': 'zfs', 'volid': 'zfs:vm-100-disk-0'}), \
                    patch.object(worker, 'pve_storage') as storage:
                self.assertEqual(replica.ensure(ID, 'pve', 1), volume)
            storage.assert_not_called()
            self.assertEqual(list(metadata.iterdir()), [])
    def test_replicated_capture_tags_deployed_images_without_commit_or_pause(self):
        image = 'sha256:' + 'c' * 64
        containers = [{'Id': str(n) * 64, 'Image': image, 'State': {'Status': 'running'}, 'HostConfig': {},
                       'Config': {'Labels': {'com.docker.compose.service': 'app'}}} for n in (1, 2)]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'projects'
            (root / ID).mkdir(parents=True)
            state.write(root / ID / 'compose.runtime.json', {'services': {'app': {'deploy': {'replicas': 2}}}})
            folder = Path(temporary) / 'state'
            with patch.object(worker, 'ROOT', root), \
                    patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                    patch.object(worker, 'locked', side_effect=contextlib.nullcontext), \
                    patch('dctlib.service_recreate.recover'), \
                    patch.object(worker, 'detail', return_value={'id': ID, 'vmid': 100, 'name': 'app'}), \
                    patch.object(worker, 'recover_network_transaction'), patch.object(worker, 'recover_storage_transaction'), \
                    patch.object(worker, 'recover_snapshot_transaction'), patch.object(worker, 'recover_guest_hook'), \
                    patch.object(worker, 'snapshot_containers', return_value=containers), \
                    patch.object(state, 'owned_mounts', return_value=[]), patch.object(state, 'replicated_mounts', return_value=[]), \
                    patch.object(worker, 'storage_config', return_value={}), \
                    patch('dctlib.capacity.preserve_quota'), patch('dctlib.retention.preservation') as preservation, \
                    patch('dctlib.image_store.store', return_value='d' * 64) as store, \
                    patch.object(state, 'cleanup_capture'), patch.object(worker, 'snapshot_digest', return_value={}), \
                    patch.object(worker, 'run') as run:
                manifest = state.capture_state(ID, 'pve', folder, lock_fd=1, image_store=Path(temporary) / 'images')
            tag = 'betterdocker-export/' + ID + ':' + 'c' * 32
            self.assertEqual([call.args[0] for call in run.call_args_list], [['docker', 'image', 'tag', image, tag]] * 2)
            self.assertEqual(store.call_args.args[0], [tag])
            preservation.assert_not_called()
            self.assertEqual(manifest['mounts'], [])
            self.assertEqual({(c['SnapshotImage'], c['SnapshotTag']) for c in state.read(folder / 'containers.json')}, {(image, tag)})
            self.assertEqual(state.read(folder / 'checksums.json'), {'images.tar': 'd' * 64})
    def test_lvm_additional_disk_blocks_replication(self):
        disk = {'type': 'zfspool', 'storage': 'zfs', 'volid': 'zfs:vm-100-disk-0',
                'additional': {'mp1': {'type': 'lvmthin', 'volid': 'lvm:vm-100-disk-2'}}}
        with tempfile.TemporaryDirectory() as temporary, patch.object(worker, 'ROOT', Path(temporary) / 'projects'), \
                patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                patch.object(worker, 'locked', side_effect=contextlib.nullcontext), \
                patch.object(worker, 'detail', return_value={'id': ID}), \
                patch.object(worker, 'storage_config', return_value=disk), \
                patch.object(worker, 'pve_storage') as storage:
            with self.assertRaisesRegex(ValueError, 'managed ZFS data disks'):
                replica.ensure(ID, 'pve', 1)
            storage.assert_not_called()

    def test_checkpoint_requires_every_replicated_disk(self):
        volume = {'volid': 'zfs:vm-100-disk-1', 'volumes': ['zfs:vm-100-disk-0'],
                  'targets': {'pve': {'snapshot': '__replicate_100-0_1__', 'guids': {'zfs:vm-100-disk-1': '1'}}}}
        with patch.object(replica, 'recovery_source') as source:
            with self.assertRaisesRegex(ValueError, 'No successful complete DCT replica'):
                replica.checkpoint(volume, 'pve')
            volume['targets']['pve']['guids']['zfs:vm-100-disk-0'] = '2'
            self.assertEqual(replica.checkpoint(volume, 'pve'), volume['targets']['pve'])
            self.assertEqual(sorted(call.args[0] for call in source.call_args_list), ['zfs:vm-100-disk-0', 'zfs:vm-100-disk-1'])

    def test_freeze_failure_thaws_already_frozen_disks(self):
        import subprocess
        def freeze(command, **kwargs):
            if command[:2] == ['fsfreeze', '-f'] and command[2].endswith('mount-mp1'):
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess([], 0)
        with tempfile.TemporaryDirectory() as temporary, patch.object(worker, 'ROOT', Path(temporary) / 'projects'), \
                patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                patch.object(worker, 'storage_config', return_value={'volid': 'zfs:vm-100-disk-0', 'additional': {'mp1': {}}}), \
                patch.object(os.path, 'ismount', return_value=True), \
                patch.object(worker, 'run', side_effect=freeze) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                replica.freeze(ID, 'pve', 1)
            commands = [call.args[0][:2] + [Path(call.args[0][2]).name] for call in run.call_args_list]
            self.assertEqual(commands, [['fsfreeze', '-f', 'storage-data'], ['fsfreeze', '-f', 'mount-mp1'], ['fsfreeze', '-u', 'storage-data']])

    def prepare_with_volume_size(self, actual_mib):
        import subprocess
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'projects'
            metadata = Path(temporary) / 'metadata'
            metadata.mkdir(); (root / ID).mkdir(parents=True)
            recorded = {'volid': 'zfs:vm-100-disk-1', 'size_mib': 100}

            def storage(identifier, action, **values):
                size = values['size_mib'] if action == 'resize' else actual_mib
                return {'volid': values['volid'], 'path': '/dev/zvol/test', 'size_mib': size}
            def run_command(command, **kwargs):
                if command[0] == 'tar':
                    Path(command[5]).write_bytes(b'metadata')
                return subprocess.CompletedProcess([], 0)
            with patch.object(worker, 'ROOT', root), patch.object(worker, 'METADATA', metadata), \
                    patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                    patch.object(worker, 'locked', side_effect=contextlib.nullcontext), \
                    patch.object(worker, 'detail', return_value={'id': ID, 'vmid': 100}), \
                    patch.object(replica, 'ensure', return_value=dict(recorded)), patch.object(replica, 'thaw'), \
                    patch.object(space, 'image_bytes', return_value=1048576), patch.object(worker, 'snapshot_containers'), \
                    patch.object(state, 'capture_state'), patch.object(os, 'sync'), \
                    patch.object(replica, 'mount_volume', side_effect=lambda volid, point: point.mkdir()), \
                    patch.object(worker, 'pve_storage', side_effect=storage) as pve, \
                    patch.object(worker, 'run', side_effect=run_command) as run:
                replica.prepare(ID, 'pve', 1)
                record = replica.record(ID)
            commands = [call.args[0][0] for call in run.call_args_list]
            return [call.args[1] for call in pve.call_args_list], commands, record

    def test_grown_zvol_after_resize_timeout_finishes_filesystem_grow(self):
        actions, commands, record = self.prepare_with_volume_size(300)
        self.assertEqual(actions, ['inspect'])
        self.assertEqual(commands[:2], ['e2fsck', 'resize2fs'])
        self.assertEqual(record['size_mib'], 300)

    def test_small_zvol_is_resized_before_filesystem_grow(self):
        actions, commands, record = self.prepare_with_volume_size(200)
        self.assertEqual(actions, ['inspect', 'resize'])
        self.assertEqual(commands[:2], ['e2fsck', 'resize2fs'])
        self.assertEqual(record['size_mib'], 256)

    def test_replication_requires_zfs_before_allocating(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(worker, 'ROOT', Path(temporary) / 'projects'), \
                patch.object(state, 'operation', side_effect=lambda *a: contextlib.nullcontext()), \
                patch.object(worker, 'locked', side_effect=contextlib.nullcontext), \
                patch.object(worker, 'detail', return_value={'id': ID}), \
                patch.object(worker, 'storage_config', return_value={'type': 'lvmthin', 'volid': 'lvm:vm-100-disk-0'}), \
                patch.object(worker, 'pve_storage') as storage:
            with self.assertRaisesRegex(ValueError, 'managed ZFS'):
                replica.ensure(ID, 'pve', 1)
            storage.assert_not_called()

    def test_export_rejects_missing_checkpoint_before_creating_anything(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(worker, 'capture') as capture, \
                patch.object(worker, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'successful replication snapshot'):
                replica.export('zfs:vm-100-disk-1', Path(temporary) / 'out', 'head', '123')
            capture.assert_not_called()
            run.assert_not_called()

    def test_export_cleanup_after_corrupt_archive_uses_snapshot_clone(self):
        import subprocess
        from dctlib import image_store
        def mounted(command, **kwargs):
            if command[0] == 'mount':
                (Path(command[-1]) / 'state.tar').write_bytes(b'metadata')
            return subprocess.CompletedProcess([], 0)
        with tempfile.TemporaryDirectory() as temporary, patch.object(worker, 'ROOT', Path(temporary) / 'projects'), \
                patch.object(replica, 'recovery_source', return_value='pool/vm-100-disk-1') as source, \
                patch.object(worker, 'run', side_effect=mounted) as run, patch.object(image_store, 'archive'), \
                patch.object(state, 'unpack_state', side_effect=ValueError('corrupt archive')):
            destination = Path(temporary) / 'out'
            snap = '__replicate_100-0_123__'
            with self.assertRaisesRegex(ValueError, 'corrupt archive'):
                replica.export('zfs:vm-100-disk-1', destination, snap, '456')
            self.assertFalse(destination.exists())
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(commands[0][:2], ['zfs', 'clone'])
            self.assertIn('pool/vm-100-disk-1@' + snap, commands[0])
            self.assertEqual(commands[-1][:2], ['zfs', 'destroy'])
            self.assertEqual(list(Path(temporary).glob('*.json')), [])
            self.assertEqual(source.call_count, 2)
