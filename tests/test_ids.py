import json
import re
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import patch

from test_worker import worker, patcher, BASE


class GuestIDTests(unittest.TestCase):
    def test_shared_ids_migration_and_release(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            metadata, nodes = root / 'metadata', root / 'nodes'
            for kind, vmid in [('lxc', 100), ('qemu-server', 101)]:
                path = nodes / 'other-node' / kind / f'{vmid}.conf'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('')
            from dctlib import integration
            with patch.object(worker, 'METADATA', metadata), patch.object(worker, 'PVE_NODES', nodes), patch.object(integration, 'METADATA', metadata), patch.object(integration, 'nodes', return_value=['pve', 'other-node']):
                metadata.mkdir()
                integration.registration('ready', 'pve')
                integration.registration('ready', 'other-node')
                legacy = metadata / ('a' * 32 + '.json')
                legacy.write_text(json.dumps({'id': 'a' * 32, 'node': 'pve', 'name': 'web', 'address': '192.0.2.50'}))
                self.assertEqual(worker.reserve_id('a' * 32, 'pve'), 102)
                self.assertEqual(worker.reserve_id('a' * 32, 'pve'), 102)
                self.assertEqual(json.loads(legacy.read_text())['address'], '192.0.2.50')
                self.assertEqual(json.loads(legacy.read_text())['vmid'], 102)
                worker.write_json(legacy, {'id': 'a' * 32, 'node': 'pve', 'status': 'running'})
                self.assertEqual(json.loads(legacy.read_text())['vmid'], 102)
                self.assertEqual(worker.reserve_id('b' * 32, 'other-node'), 103)
                for used in (100, 101, 102, 103):
                    with self.assertRaisesRegex(ValueError, 'already in use'):
                        worker.reserve_id('c' * 32, 'pve', used)
                worker.release_id('b' * 32)
                self.assertEqual(worker.reserve_id('c' * 32, 'pve'), 103)

    def test_invalid_numeric_ids(self):
        for vmid in (True, 99, 1000000000, '101', 101.5):
            with self.subTest(vmid=vmid), self.assertRaisesRegex(ValueError, 'DCT ID'):
                worker.validate(dict(BASE, vmid=vmid))

    def test_ha_environment_patch_is_repeatable_and_reversible(self):
        source = "package PVE::HA::Env::PVE2;\nPVE::HA::Resources->init();\n\n1;\n"
        patched = patcher.transform(source, 'ha-env')
        self.assertEqual(patcher.transform(patched, 'ha-env'), patched)
        self.assertEqual(patcher.transform(patched, 'ha-env', remove=True), source)
        self.assertEqual(patcher.transform(source, 'ha-env', remove=True), source)

    def test_native_guest_check_patch_is_compatible_with_upstream(self):
        source = 'sub check_vmid_unused {\n    my ($vmid, $noerr) = @_;\n    return 1;\n}\n'
        patched = patcher.transform(source, 'vmid')
        self.assertIn('/etc/pve/betterdocker/ids/$vmid.json', patched)
        self.assertEqual(patcher.transform(patched, 'vmid'), patched)
        self.assertEqual(patcher.transform(patched, 'vmid', remove=True), source)
        with tempfile.TemporaryDirectory() as folder:
            registry = Path(folder)
            (registry / '101.json').write_text('{}')
            code = patched.replace('/etc/pve/betterdocker/ids/', str(registry) + '/')
            code += '''
die 'free ID blocked' unless check_vmid_unused(102);
die 'reserved ID reported free' if check_vmid_unused(101, 1);
eval { check_vmid_unused(101); };
die 'missing readable collision error' unless $@ =~ /DCT 101 already exists/;
'''
            subprocess.run(['perl', '-e', code], check=True)

    def test_backup_patch_loads_docker_plugin_once(self):
        source = ("my @plugins = qw();\nmy @pve_vzdump_classes = qw(PVE::VZDump::LXC);\n"
                  "sub exec_backup {\n    my $vmlist = PVE::Cluster::get_vmlist();\n}\n"
                  "sub get_included_guests {\n    my ($job) = @_;\n    my $vmlist = PVE::Cluster::get_vmlist();\n}\n"
                  "sub group {\n            if (1) {\n            } else {\n"
                  "                die \"pbs backup not implemented for plugin type 'x'\";\n            }\n}\n")
        patched = patcher.transform(source, 'vzdump')
        block = re.search(r'# BEGIN BETTERDOCKER\nrequire PVE::BetterDocker::Backup;\n.*?hook_storage\(\);\n(.*?# END BETTERDOCKER\n)', patched, re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            module = Path(tmp, 'PVE', 'VZDump', 'Docker.pm')
            module.parent.mkdir(parents=True)
            module.write_text('package PVE::VZDump::Docker;\nuse strict;\nuse warnings;\n'
                              '$main::loads++;\nsub import {}\nsub new {}\n1;\n')
            code = (f"use strict; use warnings; BEGIN {{ unshift @INC, '{tmp}'; }}\n"
                    f"our @plugins; our $loads = 0; my @pve_vzdump_classes = qw();\n{block}"
                    f"for my $plug (@pve_vzdump_classes) {{ (my $f = \"{tmp}/$plug.pm\") =~ s!::!/!g; require $f; }}\n"
                    "require PVE::VZDump::Docker;\n"
                    "die \"loaded $loads times\" unless $loads == 1;\n"
                    "die 'plugin not registered' unless \"@plugins\" eq 'PVE::VZDump::Docker';\n")
            subprocess.run(['perl', '-e', code], check=True)
    def test_backup_patch_is_reversible_and_rejects_unknown_upstream(self):
        source = ("my @pve_vzdump_classes = qw(PVE::VZDump::QemuServer PVE::VZDump::LXC);\n"
                  "sub exec_backup {\n    my $vmlist = PVE::Cluster::get_vmlist();\n}\n"
                  "sub get_included_guests {\n    my ($job) = @_;\n    my $vmlist = PVE::Cluster::get_vmlist();\n}\n"
                  "sub group {\n            if (1) {\n            } else {\n"
                  "                die \"pbs backup not implemented for plugin type 'x'\";\n            }\n}\n")
        patched = patcher.transform(source, 'vzdump')
        self.assertIn("push @plugins, 'PVE::VZDump::Docker'", patched)
        self.assertNotIn("push @pve_vzdump_classes", patched)
        self.assertEqual(patched.count('Backup::inventory($vmlist)'), 2)
        self.assertIn('host/dct-$vmid', patched)
        self.assertEqual(patcher.transform(patched, 'vzdump'), patched)
        self.assertEqual(patcher.transform(patched, 'vzdump', remove=True), source)
        with self.assertRaisesRegex(RuntimeError, 'Unsupported VZDump'):
            patcher.transform('sub get_included_guests { return {}; }', 'vzdump')
