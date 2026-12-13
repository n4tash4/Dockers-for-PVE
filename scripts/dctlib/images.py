"""Preview immutable image changes and update stopped guests with snapshot recovery."""
from .secure_io import read_json
import json
import re
import time
import uuid


from .operation_capacity import bounded


def state(directory):
    path = directory / 'image-update.json'
    return read_json(path) if path.exists() else {}


def overrides(config, directory):
    path = directory / 'images.json'
    for name, saved in (read_json(path) if path.exists() else {}).items():
        image = saved['id'] if isinstance(saved, dict) else saved
        if not isinstance(image, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
            raise ValueError('Invalid saved image override')
        if name in config['services']:
            config['services'][name]['image'] = image
            config['services'][name]['pull_policy'] = 'never'


def saved_images(directory):
    config = {'services': {}}
    overrides(config, directory)
    path = directory / 'images.json'
    return [value['id'] if isinstance(value, dict) else value for value in (read_json(path) if path.exists() else {}).values()]


def inspect(image, platform=None):
    from . import projects as w
    command = ['docker', 'image', 'inspect']
    if platform:
        command += ['--platform', platform]
    return json.loads(w.capture(command + [image]))[0]


def deployed_image(container):
    base = (container['Config'].get('Labels') or {}).get('com.docker.compose.image', '')
    return base if re.fullmatch(r'sha256:[0-9a-f]{64}', base) else container['Image']


def pulled(identifier, config, containers, changes):
    from . import projects as w
    rows = []
    for name, image in changes.items():
        if not isinstance(image, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,254}', image):
            raise ValueError('Invalid image reference')
        from .image_access import reference
        reference(image, identifier)
        service = config['services'][name]
        # Filesystem preservation changes the container image ID, while its
        # deployed base image remains the one recorded by Compose.
        old = sorted({deployed_image(c) for c in containers if c['Config']['Labels'].get('com.docker.compose.service') == name})
        if not old:
            old = [inspect(service['image'])['Id']]
        command = ['docker', 'pull']
        from .capacity import docker_space
        docker_space(256 * 1024 * 1024)
        if service.get('platform'):
            command += ['--platform', service['platform']]
        w.run(command + [image], timeout=1800, capture_output=True)
        docker_space()
        candidate = inspect(image)
        base = candidate['Id']
        if (candidate.get('Descriptor') or {}).get('mediaType', '') in (
                'application/vnd.oci.image.index.v1+json', 'application/vnd.docker.distribution.manifest.list.v2+json'):
            # containerd exposes an index ID by default; Compose records the
            # platform manifest. Compare like IDs, but pin the usable index.
            platform = service.get('platform') or '/'.join(filter(None, (candidate['Os'], candidate['Architecture'], candidate.get('Variant'))))
            base = inspect(image, platform)['Id']
        rows.append({'service': name, 'image': image, 'current': old, 'candidate': candidate['Id'],
            'candidate_base': base, 'digests': candidate.get('RepoDigests') or [], 'changed': old != [base]})
    return rows
@bounded
def preview(identifier, node, changes, digest):
    from . import projects as w
    with w.locked(identifier):
        info = w.detail(identifier, node)
        w.assert_configuration_digest(identifier, node, digest)
        if info.get('container_restart'):
            raise ValueError('Container restart DCTs update images in one step; apply the update without a preview')
        directory = w.ROOT / identifier
        config = read_json(directory / 'compose.runtime.json')
        if not isinstance(changes, dict) or not changes or set(changes) - config['services'].keys():
            raise ValueError('Select existing services to update')
        if state(directory).get('phase') == 'applying':
            raise ValueError('Roll back the recovery snapshot before preparing another update')
        containers = w.snapshot_containers(identifier, allow_running=True)
        rows = pulled(identifier, config, containers, changes)
        plan = {'token': uuid.uuid4().hex, 'digest': w.detail(identifier, node)['digest'],
                'created': int(time.time()), 'phase': 'preview', 'changes': rows,
                'containers': sorted(c['Id'] for c in containers)}
        w.write_json(directory / 'image-update.json', plan)
        return plan


def refresh(identifier, node, info):
    """Pull every service image of a container-restart DCT and recreate only the services whose image changed."""
    from . import projects as w
    directory = w.ROOT / identifier
    if info.get('template'):
        raise ValueError('A DCT template is immutable; clone it before updating images')
    if (directory / 'images.json').exists():
        raise ValueError('Pinned images (images.json) are never refreshed by a pull; remove the pin or use a snapshot-protected update on a DCT without container restart')
    if state(directory).get('phase') == 'applying':
        raise ValueError('Interrupted image update: roll back snapshot ' + state(directory)['recovery'])
    if w.load_pending(directory) or w.load_pending_network(directory):
        raise ValueError('Apply or revert pending changes before updating images')
    config = read_json(directory / 'compose.runtime.json')
    containers = w.snapshot_containers(identifier, allow_running=True)
    present = {c['Config']['Labels'].get('com.docker.compose.service') for c in containers}
    wanted = {name: service['image'] for name, service in config['services'].items() if name in present}
    plan = {'token': uuid.uuid4().hex, 'digest': info['digest'], 'created': int(time.time()), 'phase': 'refreshed',
            'changes': [], 'restarted': [], 'reason': ''}
    if not wanted:
        plan['reason'] = 'No containers exist; nothing to pull'
    else:
        try:
            plan['changes'] = pulled(identifier, config, containers, wanted)
        except Exception as error:
            raise ValueError('Image pull failed; no containers were restarted: ' + str(error)[:500]) from None
        changed = [row['service'] for row in plan['changes'] if row['changed']]
        if not changed:
            plan['reason'] = 'Images are unchanged; containers were not restarted'
        else:
            was_running = any(c['state'] in ('running', 'restarting', 'paused') for c in w.container_records(identifier))
            try:
                w.run(w.compose_base(directory, identifier) + ['up', '--no-start', '--no-deps', '--force-recreate', *changed], timeout=1800)
                (directory / 'snapshot-restored.json').unlink(missing_ok=True)
                if was_running:
                    w.action(identifier, node, 'start')
            except Exception as error:
                raise ValueError('Images were pulled but recreating ' + ', '.join(changed) + ' failed: ' + str(error)[:500]) from None
            plan['restarted'] = changed
            plan['reason'] = 'Recreated and started' if was_running else 'Recreated; the DCT stays stopped'
    w.write_json(directory / 'image-update.json', plan)
    w.refresh(node)
    print(plan['reason'] + (': ' + ', '.join(plan['restarted']) if plan['restarted'] else ''))
@bounded
def apply(identifier, node, token, recovery, digest):
    from . import projects as w
    with w.locked(identifier):
        info = w.detail(identifier, node)
        w.assert_configuration_digest(identifier, node, digest)
        if info.get('container_restart'):
            return refresh(identifier, node, info)
        if info.get('template') or info.get('ha_enrolled'):
            raise ValueError('Clone templates and remove HA management before updating images')
        directory = w.ROOT / identifier
        plan = state(directory)
        if plan.get('phase') != 'preview' or plan.get('token') != token or plan.get('digest') != info['digest']:
            raise ValueError('Image preview is stale; prepare a new preview')
        if time.time() - plan['created'] > 3600:
            raise ValueError('Image preview expired; prepare a new preview')
        records = w.container_records(identifier)
        w.require_stopped(records)
        if sorted(c['id'] for c in records) != plan['containers']:
            raise ValueError('Containers changed since preview; prepare a new preview')
        if w.load_pending(directory) or w.load_pending_network(directory):
            raise ValueError('Apply or revert pending changes before updating images')
        changes = [row for row in plan['changes'] if row['changed']]
        if not changes:
            raise ValueError('Selected images are already current')
        from . import hardening
        config = read_json(directory / 'compose.runtime.json')
        hardening.apply(config, w.node_runtime.load(), hardening.mode(directory))
        if not w.trusted_management() or hardening.mode(directory) == 'hardened':
            w.validate_delegated_config(config, identifier)
        for row in changes:
            if inspect(row['candidate'])['Id'] != row['candidate']:
                raise ValueError('Previewed image is no longer available')
        w.snapshot_name(recovery)
        w.project_snapshot(identifier, node, 'create', recovery, 'Image update recovery')
        plan.update(phase='applying', recovery=recovery)
        w.write_json(directory / 'image-update.json', plan)
        path = directory / 'images.json'
        saved = read_json(path) if path.exists() else {}
        for row in changes:
            saved[row['service']] = {'id': row['candidate'], 'reference': row['image']}
        w.write_json(path, saved)
        overrides(config, directory)
        try:
            w.write_json(directory / 'compose.runtime.json', config)
            w.run(w.compose_base(directory, identifier) + ['up', '--no-start', '--no-deps', '--force-recreate',
                *[row['service'] for row in changes]], timeout=1800)
            (directory / 'snapshot-restored.json').unlink(missing_ok=True)
        except Exception:
            # Recovery is explicit, through the existing native snapshot rollback action.
            # Keep its name durable when the worker fails or is killed.
            raise ValueError('Image update failed; roll back snapshot ' + recovery) from None
        plan['phase'] = 'complete'
        w.write_json(directory / 'image-update.json', plan)
        w.refresh(node)
        print('Images updated. DCT remains stopped. Recovery snapshot: ' + recovery)
