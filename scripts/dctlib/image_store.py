"""Content-addressed Docker image store on the replication state volume.

Unchanged blobs are never rewritten, so a ZFS incremental send carries only new layers.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tarfile
import threading

BLOB = re.compile(r'blobs/sha256/([0-9a-f]{64})')
INDEXES = ('index.json', 'manifest.json', 'oci-layout', 'repositories')
MAX_INDEX = 32 * 1024 * 1024


def receive(stream, directory):
    blobs = directory / 'blobs' / 'sha256'
    blobs.mkdir(parents=True, exist_ok=True, mode=0o700)
    names, indexes = set(), {}
    with tarfile.open(fileobj=stream, mode='r|') as archive:
        for member in archive:
            name = member.name.removeprefix('./').rstrip('/')
            if member.isdir() and name in ('', 'blobs', 'blobs/sha256'):
                continue
            if not member.isfile():
                raise ValueError('Unsupported Docker image archive member')
            match = BLOB.fullmatch(name)
            if match:
                names.add(name)
                target = directory / name
                if target.exists():
                    continue
                partial = blobs / ('.' + match[1] + '.partial')
                digest = hashlib.sha256()
                with archive.extractfile(member) as source, partial.open('wb') as output:
                    for chunk in iter(lambda: source.read(1024 * 1024), b''):
                        digest.update(chunk)
                        output.write(chunk)
                if digest.hexdigest() != match[1]:
                    partial.unlink()
                    raise ValueError('Docker image blob digest mismatch')
                os.chmod(partial, 0o600)
                partial.replace(target)
            elif name in INDEXES and member.size <= MAX_INDEX:
                indexes[name] = archive.extractfile(member).read()
            else:
                raise ValueError('Unsupported Docker image archive member')
    if 'index.json' not in indexes:
        raise ValueError('Docker image archive has no index')
    for name in INDEXES:
        path = directory / name
        if name in indexes:
            partial = directory / ('.' + name + '.partial')
            partial.write_bytes(indexes[name])
            os.chmod(partial, 0o600)
            partial.replace(path)
        else:
            path.unlink(missing_ok=True)
    for path in blobs.iterdir():
        if 'blobs/sha256/' + path.name not in names:
            path.unlink()


def store(images, directory):
    """Stream `docker image save` into the store and return the archive digest.
    The save rebuilds every layer even for unchanged images, so an identical image set skips it.
    """
    from . import projects as w
    from .secure_io import atomic_text, read_json
    directory = Path(directory)
    identities = w.capture(['docker', 'image', 'inspect', '--format', '{{.Id}}', *images]).split()
    recorded = directory / 'images.key'
    wanted = sorted(map(list, zip(images, identities)))
    previous = read_json(recorded) if recorded.is_file() else {}
    if previous.get('images') == wanted:
        return previous['digest']
    recorded.unlink(missing_ok=True)
    receive_saved(images, directory)
    value = digest(directory)
    atomic_text(recorded, json.dumps({'images': wanted, 'digest': value}))
    return value
def receive_saved(images, directory):
    from . import projects as w
    read_fd, write_fd = os.pipe()
    failure = []
    def consume():
        try:
            with os.fdopen(read_fd, 'rb') as stream:
                receive(stream, directory)
        except BaseException as error:
            failure.append(error)
    reader = threading.Thread(target=consume)
    reader.start()
    try:
        with os.fdopen(write_fd, 'wb') as output:
            w.run(['docker', 'image', 'save', *images], stdout=output, text=False, timeout=86400)
    except BaseException:
        reader.join()
        if failure:
            raise failure[0] from None
        raise
    reader.join()
    if failure:
        raise failure[0]


def entries(directory):
    directory = Path(directory)
    blobs = sorted(path.name for path in (directory / 'blobs' / 'sha256').iterdir() if BLOB.fullmatch('blobs/sha256/' + path.name))
    yield 'blobs', None
    yield 'blobs/sha256', None
    for name in blobs:
        yield 'blobs/sha256/' + name, directory / 'blobs' / 'sha256' / name
    for name in INDEXES:
        if (directory / name).is_file():
            yield name, directory / name


def archive(directory, output):
    """Write a byte-identical Docker image archive for identical store contents."""
    with tarfile.open(fileobj=output, mode='w|', format=tarfile.USTAR_FORMAT) as result:
        for name, path in entries(directory):
            member = tarfile.TarInfo(name)
            member.mtime = 0
            if path is None:
                member.type, member.mode = tarfile.DIRTYPE, 0o755
                result.addfile(member)
                continue
            member.mode, member.size = 0o644, path.stat().st_size
            with path.open('rb') as source:
                result.addfile(member, source)


class _Digest(io.RawIOBase):
    def __init__(self):
        self.value = hashlib.sha256()

    def writable(self):
        return True

    def write(self, data):
        self.value.update(data)
        return len(data)


def digest(directory):
    target = _Digest()
    archive(directory, target)
    return target.value.hexdigest()
