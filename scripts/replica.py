#!/usr/bin/env python3
"""Native PVE replication of DCT disks plus a small state volume with metadata and images."""
import argparse
import json
import os
import re
from pathlib import Path
import shutil
import tempfile
import uuid
import transfer

from dctlib import projects as worker
import guest_state as state


def record(identifier):
    path = worker.ROOT / worker.project_id(identifier) / 'replication.json'
    return state.read(path) if path.exists() else {}


def ensure(identifier, node, lock_fd=None):
    with state.operation(identifier, 'replication-configure', lock_fd), worker.locked(identifier):
        info = worker.detail(identifier, node)
        info.pop('deployment', None)
        directory = worker.ROOT / identifier
        volume = record(identifier)
        disk = worker.storage_config(identifier)
        from dctlib.disks import records
        managed = [disk, *records(disk).values()] if disk.get('volid') else []
        if not managed or any(item.get('type') != 'zfspool' for item in managed):
            raise ValueError('DCT replication requires managed ZFS data disks')
        if not volume:
            volume = dict(worker.pve_storage(identifier, 'allocate', storage=disk['storage'], size_mib=256),
                          node=node, vmid=info['vmid'], initialized=False)
            state.write(directory / 'replication.json', volume)
            (directory / 'allocated-volume.json').unlink()
        if not volume.get('initialized'):
            worker.run(['mkfs.ext4', '-q', '-m', '0', worker.pve_storage(identifier, 'inspect', volid=volume['volid'])['path']])
        volume.pop('path', None)
        volumes = [item['volid'] for item in managed]
        if volume.get('volumes') != volumes:
            # A checkpoint that lacks any of these disks cannot recover the guest.
            volume['targets'] = {}
        volume.update(node=node, vmid=info['vmid'], initialized=True, volumes=volumes)
        state.write(directory / 'replication.json', volume)
        # Each cluster metadata write rereads every guest ID reservation.
        if info.get('replication') != volume:
            info['replication'] = volume
            worker.write_json(worker.METADATA / (identifier + '.json'), info)
        return volume


def mount_volume(volid, point, readonly=False):
    program = ('use PVE::Storage; my $c=PVE::Storage::config(); '
               'my($s)=PVE::Storage::parse_volume_id($ARGV[0]); '
               'die "ZFS required\\n" unless PVE::Storage::storage_config($c,$s)->{type} eq "zfspool"; '
               'PVE::Storage::activate_volumes($c,[$ARGV[0]]); print scalar(PVE::Storage::path($c,$ARGV[0]));')
    path = worker.capture(['perl', '-e', program, volid]).strip()
    point.mkdir(mode=0o700, parents=True)
    worker.run(['mount', '-o', 'ro,noload,nodev,nosuid' if readonly else 'nodev,nosuid', path, str(point)])


def frozen_points(identifier):
    from dctlib.disks import records, source
    return [worker.ROOT / identifier / 'storage-data', *[source(identifier, key) for key in records(worker.storage_config(identifier))]]


def freeze(identifier, node, lock_fd=None):
    """Freeze every managed filesystem so the pvesr snapshots share one clean point."""
    with state.operation(identifier, 'replication', lock_fd):
        frozen = []
        try:
            for point in frozen_points(worker.project_id(identifier)):
                if os.path.ismount(point):
                    worker.run(['fsfreeze', '-f', str(point)], capture_output=True)
                    frozen.append(point)
        except BaseException:
            for point in frozen:
                worker.run(['fsfreeze', '-u', str(point)], check=False, capture_output=True)
            raise


def thaw(identifier, node, lock_fd=None):
    with state.operation(identifier, 'replication', lock_fd):
        for point in frozen_points(worker.project_id(identifier)):
            if os.path.ismount(point):
                worker.run(['fsfreeze', '-u', str(point)], check=False, capture_output=True)


def grow(identifier, node, volume, size):
    with worker.locked(identifier):
        # A resize that timed out may still have grown the zvol, so finish the filesystem grow instead of resizing again.
        inspected = worker.pve_storage(identifier, 'inspect', volid=volume['volid'])
        if inspected['size_mib'] < size:
            inspected = worker.pve_storage(identifier, 'resize', volid=volume['volid'], size_mib=size)
        size = max(size, inspected['size_mib'])
        check = worker.run(['e2fsck', '-fp', inspected['path']], check=False, capture_output=True)
        if check.returncode not in (0, 1):
            raise ValueError('Replication state filesystem check failed')
        worker.run(['resize2fs', inspected['path']], capture_output=True)
        volume.update(size_mib=size)
        state.write(worker.ROOT / identifier / 'replication.json', volume)
        info = worker.detail(identifier, node); info.pop('deployment', None); info['replication'] = volume
        worker.write_json(worker.METADATA / (identifier + '.json'), info)


def prepare(identifier, node, lock_fd=None):
    if lock_fd is None:
        with worker.operation(identifier, 'replication') as lock:
            return prepare(identifier, node, lock.fileno())
    with state.operation(identifier, 'replication', lock_fd):
        # An interrupted job can leave the disks frozen.
        thaw(identifier, node, lock_fd)
        volume = ensure(identifier, node, lock_fd)
        from dctlib import space
        images = space.image_bytes(identifier, worker.snapshot_containers(identifier, allow_running=True))
        # New blobs are written before unreferenced ones are pruned, and ext4 metadata takes about 7%.
        size = max(256, (2 * images + max(64 * 1048576, images // 4) + 1048575) // 1048576)
        if size > volume['size_mib']:
            grow(identifier, node, volume, size)
        with tempfile.TemporaryDirectory(prefix='replica-', dir=worker.ROOT.parent) as temporary:
            temporary = Path(temporary)
            point = temporary / 'mount'
            mount_volume(volume['volid'], point)
            try:
                (point / 'state.tar').unlink(missing_ok=True)
                state.capture_state(identifier, node, temporary / 'state', lock_fd=lock_fd, image_store=point / 'images')
                worker.run(['tar', '--numeric-owner', '--xattrs', '--acls', '-cf', str(point / 'state.tar.new'),
                            '-C', str(temporary / 'state'), '.'], timeout=3600)
                os.chmod(point / 'state.tar.new', 0o600)
                (point / 'state.tar.new').replace(point / 'state.tar')
                os.sync()
            finally:
                worker.run(['umount', str(point)])
        # Unmounted ext4 state is immutable throughout native ZFS snapshot/send.


def publish(identifier, node, target, jobid, timestamp, lock_fd=None):
    with state.operation(identifier, 'replication', lock_fd), worker.locked(identifier):
        info = worker.detail(identifier, node)
        info.pop('deployment', None)
        if not re.fullmatch(str(info['vmid']) + r'-[0-9]{1,9}', jobid) or target == node:
            raise ValueError('Invalid replication checkpoint identity')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*', target) or int(timestamp) <= 0:
            raise ValueError('Invalid replication checkpoint')
        volume = record(identifier)
        snap = '__replicate_' + jobid + '_' + str(int(timestamp)) + '__'
        program = 'use PVE::Storage; use JSON; my $c=PVE::Storage::config(); print encode_json(PVE::Storage::volume_snapshot_info($c,$ARGV[0])->{$ARGV[1]} // die "Replication snapshot missing\\n");'
        guids = {volid: str(json.loads(worker.capture(['perl', '-e', program, volid, snap]))['id'])
                 for volid in [volume['volid'], *volume['volumes']]}
        volume.setdefault('targets', {})[target] = {'jobid': jobid, 'last_sync': int(timestamp),
                                                   'snapshot': snap, 'guids': guids}
        state.write(worker.ROOT / identifier / 'replication.json', volume)
        info['replication'] = volume
        worker.write_json(worker.METADATA / (identifier + '.json'), info)


def cleanup(identifier, node, lock_fd=None):
    with state.operation(identifier, 'replication-cleanup', lock_fd), worker.locked(identifier):
        info = worker.detail(identifier, node)
        info.pop('deployment', None)
        program = 'use PVE::ReplicationConfig; my $c=PVE::ReplicationConfig->new(); die "Remove replication jobs first\\n" if grep {$_->{guest} == $ARGV[0]} values %{$c->{ids}};'
        worker.run(['perl', '-e', program, str(info['vmid'])])
        volume = record(identifier)
        if volume:
            worker.pve_storage(identifier, 'free', volid=volume['volid'])
            (worker.ROOT / identifier / 'replication.json').unlink()
        info.pop('replication', None)
        worker.write_json(worker.METADATA / (identifier + '.json'), info)


def recovery_source(volid, snapshot, guid):
    if not re.fullmatch(r'__replicate_[0-9]+-[0-9]+_[0-9]+__', snapshot):
        raise ValueError('A successful replication snapshot is required')
    if not re.fullmatch(r'[0-9]+', str(guid)):
        raise ValueError('A replication snapshot GUID is required')
    program = ('use PVE::Storage; use JSON; my $c=PVE::Storage::config(); '
               'my($s)=PVE::Storage::parse_volume_id($ARGV[0]); '
               'die "ZFS required\\n" unless PVE::Storage::storage_config($c,$s)->{type} eq "zfspool"; '
               'my $i=PVE::Storage::volume_snapshot_info($c,$ARGV[0])->{$ARGV[1]}; '
               'die "Successful replication checkpoint unavailable\\n" unless $i && "$i->{id}" eq $ARGV[2]; '
               'print scalar(PVE::Storage::path($c,$ARGV[0]));')
    path = worker.capture(['perl', '-e', program, volid, snapshot, str(guid)]).strip()
    if not path.startswith('/dev/zvol/') or '..' in path.split('/'):
        raise ValueError('Invalid replication ZFS device')
    return path.removeprefix('/dev/zvol/')


def checkpoint(volume, target):
    """Return the newest pvesr checkpoint on target after proving every replicated disk holds it."""
    selected = volume.get('targets', {}).get(target)
    volids = [volume['volid'], *volume.get('volumes', [])]
    if not selected or not volume.get('volumes') or sorted(selected.get('guids', {})) != sorted(volids):
        raise ValueError('No successful complete DCT replica on the recovery node')
    for volid in volids:
        recovery_source(volid, selected['snapshot'], selected['guids'][volid])
    return selected


def rollback(volume, selected):
    program = ('use PVE::Storage; my $c=PVE::Storage::config(); '
               'PVE::Storage::volume_snapshot_rollback($c,$ARGV[0],$ARGV[1]);')
    for volid in volume['volumes']:
        recovery_source(volid, selected['snapshot'], selected['guids'][volid])
        worker.run(['perl', '-e', program, volid, selected['snapshot']], timeout=600)


def synchronize(vmid, target, lock_fd):
    """Run the native job to target now, lending the held DCT operation lock to the job."""
    program = ('use PVE::ReplicationConfig; use PVE::Replication; '
               'my $job=PVE::ReplicationConfig::find_local_replication_job(PVE::ReplicationConfig->new(),$ARGV[0],$ARGV[1]) '
               '// die "No replication job to the migration target\\n"; '
               'die "The replication job to the migration target is disabled\\n" if $job->{disable}; '
               'my $now=time(); PVE::Replication::run_replication("PVE::BetterDocker::Replication",$job,$now,$now,sub { print STDERR "$_[0]\\n"; });')
    from dctlib.process import PATH
    worker.run(['perl', '-e', program, str(int(vmid)), target], pass_fds=(lock_fd,), timeout=86400,
               env={'PATH': PATH, 'HOME': '/root', 'BETTERDOCKER_REPLICATION_LOCK_FD': str(lock_fd)})


def export(volid, destination, snapshot, guid):
    destination = Path(destination)
    if destination.exists():
        raise ValueError('Export destination already exists')
    dataset = recovery_source(volid, snapshot, guid)
    clone = dataset.rsplit('/', 1)[0] + '/betterdocker-recovery-' + uuid.uuid4().hex
    journal = worker.ROOT.parent / (clone.rsplit('/', 1)[1] + '.json')
    # Keep the exact temporary dataset recorded if the process or host dies.
    state.write(journal, {'dataset': clone, 'source': dataset + '@' + snapshot})
    try:
        worker.run(['zfs', 'clone', '-o', 'readonly=on', '-o', 'volmode=dev',
                    dataset + '@' + snapshot, clone])
        # Recheck the selected source after clone creation, including a deletion race.
        recovery_source(volid, snapshot, guid)
        with tempfile.TemporaryDirectory(prefix='replica-read-', dir=worker.ROOT.parent) as temporary:
            point = Path(temporary) / 'mount'
            point.mkdir(mode=0o700)
            worker.run(['udevadm', 'settle'])
            worker.run(['mount', '-o', 'ro,noload,nodev,nosuid', '/dev/zvol/' + clone, str(point)])
            try:
                from dctlib import image_store
                with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.dct-recovery-') as output:
                    with (point / 'state.tar').open('rb') as source:
                        shutil.copyfileobj(source, output)
                    output.flush()
                    with (Path(temporary) / 'images.tar').open('wb') as images:
                        image_store.archive(point / 'images', images)
                    worker.run(['tar', '--append', '-f', output.name, '-C', temporary, 'images.tar'], timeout=86400)
                    os.fsync(output.fileno())
                    state.unpack_state(Path(output.name), Path(temporary) / 'checked')
                    os.link(output.name, destination)
            finally:
                worker.run(['umount', str(point)])
    finally:
        # A failed cleanup leaves the journal for explicit recovery.
        present = worker.run(['zfs', 'list', '-H', '-o', 'name', clone],
                             check=False, capture_output=True)
        if present.returncode == 0:
            worker.run(['zfs', 'destroy', clone])
        journal.unlink()


def main():
    if os.geteuid():
        raise SystemExit('Root required')
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('ensure', 'prepare', 'publish', 'cleanup', 'freeze', 'thaw', 'export', 'check-runtime'))
    parser.add_argument('values', nargs='+')
    parser.add_argument('--lock-fd', type=int)
    args = parser.parse_args()
    if args.action == 'check-runtime':
        transfer.check_runtime(*args.values)
    elif args.action == 'export':
        export(*args.values)
    else:
        result = globals()[args.action](*args.values, lock_fd=args.lock_fd)
        if result is not None:
            print(json.dumps(result))


if __name__ == '__main__':
    main()
