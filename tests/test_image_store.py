"""The replicated image store rewrites only new blobs and rebuilds an identical archive."""
import hashlib
import io
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from test_worker import worker
from dctlib import image_store


def saved(*blobs, index=b'{"manifests": []}'):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w') as archive:
        for name, data in [*(('blobs/sha256/' + hashlib.sha256(blob).hexdigest(), blob) for blob in blobs), ('index.json', index)]:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


def docker(archive):
    def run(command, **kwargs):
        assert command[:3] == ['docker', 'image', 'save']
        try:
            kwargs['stdout'].write(archive)
        except BrokenPipeError:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)
    return run


def identity(value):
    return patch.object(worker, 'capture', return_value='sha256:' + value * 64 + '\n')
class ImageStoreTests(unittest.TestCase):
    def test_unchanged_blobs_are_kept_and_unreferenced_blobs_pruned(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary) / 'images'
            base, old, new = b'base layer', b'old writable layer', b'new writable layer'
            with identity('1'), patch.object(worker, 'run', side_effect=docker(saved(base, old))):
                image_store.store(['image'], store)
            kept = store / 'blobs/sha256' / hashlib.sha256(base).hexdigest()
            before = kept.stat().st_ino
            with identity('2'), patch.object(worker, 'run', side_effect=docker(saved(base, new))):
                image_store.store(['image'], store)
            self.assertEqual(kept.stat().st_ino, before)
            self.assertEqual(sorted(path.name for path in (store / 'blobs/sha256').iterdir()),
                             sorted(hashlib.sha256(blob).hexdigest() for blob in (base, new)))

    def test_rebuilt_archive_matches_the_recorded_digest_and_loads_every_blob(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary) / 'images'
            with identity('1'), patch.object(worker, 'run', side_effect=docker(saved(b'one', b'two'))):
                recorded = image_store.store(['image'], store)
            first, second = io.BytesIO(), io.BytesIO()
            image_store.archive(store, first)
            image_store.archive(store, second)
            self.assertEqual(first.getvalue(), second.getvalue())
            self.assertEqual(image_store.digest(store), hashlib.sha256(first.getvalue()).hexdigest())
            self.assertEqual(recorded, image_store.digest(store))
            with tarfile.open(fileobj=io.BytesIO(first.getvalue())) as archive:
                names = archive.getnames()
            self.assertIn('index.json', names)
            self.assertIn('blobs/sha256/' + hashlib.sha256(b'two').hexdigest(), names)

    def test_corrupt_blob_is_rejected_and_not_stored(self):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode='w') as archive:
            member = tarfile.TarInfo('blobs/sha256/' + hashlib.sha256(b'expected').hexdigest())
            member.size = len(b'tampered')
            archive.addfile(member, io.BytesIO(b'tampered'))
        with tempfile.TemporaryDirectory() as temporary, identity('1'), \
                patch.object(worker, 'run', side_effect=docker(output.getvalue())):
            store = Path(temporary) / 'images'
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                image_store.store(['image'], store)
            self.assertEqual(list((store / 'blobs/sha256').iterdir()), [])
            self.assertFalse((store / 'images.key').exists())
    def test_unchanged_image_set_is_not_saved_again(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Path(temporary) / 'images'
            with identity('1'), patch.object(worker, 'run', side_effect=docker(saved(b'layer'))):
                first = image_store.store(['image'], store)
            with identity('1'), patch.object(worker, 'run') as run:
                self.assertEqual(image_store.store(['image'], store), first)
            run.assert_not_called()
            with identity('2'), patch.object(worker, 'run', side_effect=docker(saved(b'changed'))) as run:
                self.assertNotEqual(image_store.store(['image'], store), first)
            run.assert_called_once()


if __name__ == '__main__':
    unittest.main()
