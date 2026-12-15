"""Authenticated PVE requests execute helper arguments under Perl taint mode."""
import re
import os
import json
import tempfile
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PerlHelperTests(unittest.TestCase):
    def test_ha_and_replication_helper_arguments_are_validated_and_untainted(self):
        for filename, call in (
            ('backend/PVE/HA/Resources/Docker.pm', "helper({node=>$ARGV[1]},'enroll',$ARGV[0],$ARGV[1]);"),
            ('backend/PVE/BetterDocker/Replication.pm', "helper($ARGV[1],'prepare',$ARGV[0],$ARGV[1],'--lock-fd',3);"),
        ):
            source = (ROOT / filename).read_text()
            helper = re.search(r'^sub helper \{.*?^\}', source, re.M | re.S).group()
            program = r'''
use strict; use warnings; use Scalar::Util;
package PVE::INotify; sub nodename { 'pve' }
package PVE::Tools;
sub run_command {
 die 'tainted helper command' if grep { Scalar::Util::tainted($_) } @{$_[0]};
 $main::executed++;
}
package main;
our $executed=0; my $helper='/usr/local/lib/betterdocker/replica.py';
''' + helper + call + "die 'helper not executed' unless $executed;"
            with self.subTest(filename=filename):
                subprocess.run(['perl', '-T', '-e', program, 'a' * 32, 'pve'], check=True)
                failed = subprocess.run(['perl', '-T', '-e', program, 'unsafe; argument', 'pve'], capture_output=True, text=True)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn('Invalid DCT helper argument', failed.stderr)

    def test_replication_guest_class_implements_the_methods_pve_replicate_calls(self):
        source = (ROOT / 'backend/PVE/BetterDocker/Replication.pm').read_text()
        subs = ''.join(re.search(r'^sub ' + name + r' \{.*?$', source, re.M).group() + '\n'
                       for name in ('__snapshot_check_running', '__snapshot_check_freeze_needed'))
        program = 'use strict; use warnings; package Guest;\n' + subs + r'''
package main;
for my $case (['running', 1], ['partial', 1], ['stopped', 0], [undef, 0]) {
 my $conf = { status => $case->[0] };
 my $running = Guest->__snapshot_check_running(100, $conf);
 my ($freeze_running, $freeze_needed) = Guest->__snapshot_check_freeze_needed(100, $conf, 0);
 die "unexpected running state" unless $running == $case->[1] && $freeze_running == $case->[1] && $freeze_needed == $case->[1];
}
'''
        subprocess.run(['perl', '-e', program], check=True)
    def test_replicated_volumes_include_every_managed_data_disk(self):
        source = (ROOT / 'backend/PVE/BetterDocker/Replication.pm').read_text()
        sub = re.search(r'^sub get_replicatable_volumes \{.*?^\}', source, re.M | re.S).group()
        program = r'''
use strict; use warnings;
package PVE::Storage;
sub parse_volume_id { my ($sid, $name) = split(/:/, $_[0], 2); return ($sid, $name); }
sub parse_volname { my ($owner) = $_[1] =~ /vm-([0-9]+)-disk/; return (undef, undef, $owner, undef, undef, 0, 'raw'); }
sub storage_config { return { type => 'zfspool' }; }
sub volume_has_feature { return 1; }
package Guest;
sub helper { die "unexpected helper call"; }
''' + sub + r'''
package main;
my $conf = { node => 'pve', replication => { volid => 'zfs:vm-100-disk-1', volumes => ['zfs:vm-100-disk-0', 'zfs:vm-100-disk-2'] } };
my $volumes = Guest->get_replicatable_volumes({}, 100, $conf, 0);
print join(',', sort keys %$volumes);
'''
        result = subprocess.run(['perl', '-e', program], check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout, 'zfs:vm-100-disk-0,zfs:vm-100-disk-1,zfs:vm-100-disk-2')
    def test_replication_status_schema_accepts_docker_guests(self):
        source = (ROOT / 'backend/PVE/BetterDocker/Replication.pm').read_text()
        hook = re.search(r'^sub hook_api \{.*?^\}', source, re.M | re.S).group()
        program = r'''
use strict; use warnings;
package PVE::API2::Replication;
our $lookup_guest_class = sub { 'native' };
my $vmtype = { enum => ['qemu', 'lxc'] };
my $methods = {
 status => { returns => { type => 'array', items => { properties => { vmtype => $vmtype } } } },
 job_status => { returns => { type => 'object', properties => { vmtype => $vmtype } } },
};
sub map_method_by_name { $methods->{$_[1]} }
package main;
my $api_installed = 0;
''' + hook + r'''
hook_api(); hook_api();
die "docker missing: @{$vmtype->{enum}}" unless join(',', @{$vmtype->{enum}}) eq 'qemu,lxc,docker';
die 'docker not resolved' unless $PVE::API2::Replication::lookup_guest_class->('docker') eq 'main';
'''
        subprocess.run(['perl', '-e', program], check=True)
    def test_guest_lookup_uses_canonical_metadata_instead_of_inventory(self):
        source = (ROOT / 'backend/PVE/API2/BetterDocker.pm').read_text()
        functions = []
        for name in ('worker_id', 'read_guest', 'task_id', 'request_context'):
            match = re.search(r'^sub ' + name + r' \{.*?^\}', source, re.M | re.S)
            if match:
                functions.append(match.group().replace('/etc/pve/betterdocker/', '$directory/'))
            elif name != 'read_guest':
                self.fail('Missing native helper: ' + name)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ('a' * 32 + '.json')
            path.write_text(json.dumps({'id': 'a' * 32, 'node': 'pve', 'vmid': 123, 'runtime_mode': 'rootless'}))
            program = r"""
use strict;use warnings;use JSON::PP qw(decode_json);use Scalar::Util;use Errno qw(ENOENT);
package JSON;sub new { JSON::PP->new }
package main;
my $directory=shift @ARGV;$directory =~ /\A([A-Za-z0-9_\/.-]+)\z/ or die; $directory=$1;
sub PVE::Cluster::get_config {
 $_[0] =~ /\Abetterdocker\/([0-9a-f]{32}\.json)\z/ or die 'Invalid IPC path';
 open(my $fh,'<',"$directory/$1") or do { return undef if $! == ENOENT; die $!; };
 local $/;return <$fh>;
}
our $inventory_reads=0;sub summaries { $inventory_reads++; [] }
FUNCTIONS
my $id=$ARGV[0];my $vmid=task_id($id,'pve');
die 'Wrong guest ID' unless $vmid==123;
die 'Tainted worker ID' if Scalar::Util::tainted($vmid);
my $context=decode_json(request_context($id,'pve'));
die 'Wrong ownership context' unless $context->{id} eq $id && $context->{node} eq 'pve' && $context->{vmid}==123 && $context->{runtime_mode} eq 'rootless';
die 'Global inventory used for a known guest' if $inventory_reads;
print 'PASS';
""".replace('FUNCTIONS', '\n'.join(functions))
            result = subprocess.run(['perl', '-T', '-e', program, folder, 'a' * 32], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, 'PASS')
            for metadata in (
                {'id': 'b' * 32, 'node': 'pve', 'vmid': 123},
                {'id': 'a' * 32, 'node': 'other', 'vmid': 123},
                [],
            ):
                with self.subTest(metadata=metadata):
                    path.write_text(json.dumps(metadata))
                    rejected = subprocess.run(['perl', '-T', '-e', program, folder, 'a' * 32], capture_output=True, text=True)
                    self.assertNotEqual(rejected.returncode, 0)
            path.unlink()
            missing = subprocess.run(['perl', '-T', '-e', program, folder, 'a' * 32], capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn('Docker project does not exist', missing.stderr)

    def test_metadata_read_errors_are_not_reported_as_missing_ownership(self):
        source = (ROOT / 'backend/PVE/API2/BetterDocker.pm').read_text()
        function = re.search(r'^sub read_guest \{.*?^\}', source, re.M | re.S).group()
        function = function.replace('/etc/pve/betterdocker/', '$directory/')
        with tempfile.TemporaryDirectory() as folder:
            os.chmod(folder, 0o755)
            path = Path(folder) / ('a' * 32 + '.json')
            path.write_text(json.dumps({'id': 'a' * 32, 'node': 'pve', 'vmid': 123}))
            path.chmod(0)
            program = r"""
use strict;use warnings;use JSON::PP qw(decode_json);use Errno qw(ENOENT);
my $directory=shift @ARGV;
$directory =~ /\A([A-Za-z0-9_\/.-]+)\z/ or die; $directory=$1;
sub PVE::Cluster::get_config {
 $_[0] =~ /\Abetterdocker\/([0-9a-f]{32}\.json)\z/ or die 'Invalid IPC path';
 open(my $fh,'<',"$directory/$1") or die $!;
 local $/;return <$fh>;
}
FUNCTION
print defined(read_guest($ARGV[0],'pve')) ? 'FOUND' : 'MISSING';
""".replace('FUNCTION', function)
            identity = dict(user=65534, group=65534, extra_groups=[]) if os.geteuid() == 0 else {}
            try:
                result = subprocess.run(['perl', '-T', '-e', program, folder, 'a' * 32],
                                        capture_output=True, text=True, **identity)
                self.assertNotEqual(result.returncode, 0, 'Unreadable metadata was treated as absent')
                self.assertIn('Cannot read DCT metadata', result.stderr)
            finally:
                path.chmod(0o600)

    def test_storage_bridge_frees_a_copy_the_cluster_assigns_to_another_node(self):
        source = (ROOT / 'scripts/storage.pl').read_text()
        block = re.search(r'^my \$public = .*?^die "Wrong node\\n"[^\n]*$', source, re.M | re.S).group()
        program = r'''
use strict; use warnings; use JSON::PP qw(decode_json);
package PVE::Cluster; sub get_config { '{"node":"new","vmid":100}' }
package PVE::INotify; sub nodename { 'old' }
package main;
sub decode_json { JSON::PP::decode_json(@_) }
sub read_json { { node => $main::local_node, vmid => 100 } }
our $local_node = 'new';
my ($metadata, $base, $id, $p) = ('/etc/pve/betterdocker', '/unused', 'a' x 32, { action => shift @ARGV });
my $info;
BLOCK
print 'PASS';
'''.replace('BLOCK', block)
        for action, expected in (('free', 0), ('free-check', 0), ('inspect', 1)):
            with self.subTest(action=action):
                result = subprocess.run(['perl', '-e', program, action], capture_output=True, text=True)
                if expected:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('Wrong node', result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
    def test_cluster_ipc_preserves_ownership_checks_and_real_absence(self):
        source = (ROOT / 'backend/PVE/API2/BetterDocker.pm').read_text()
        function = re.search(r'^sub read_guest \{.*?^\}', source, re.M | re.S).group()
        function = function.replace('/etc/pve/betterdocker/', '$directory/')
        with tempfile.TemporaryDirectory() as folder:
            program = r'''
use strict;use warnings;use JSON::PP qw(decode_json);use Errno qw(ENOENT);
package PVE::Cluster;
sub get_config {
 die 'Unexpected IPC path' unless $_[0] eq 'betterdocker/'.('a' x 32).'.json';
 return $main::content;
}
package main;
my $directory=shift @ARGV;
$directory =~ /\A([A-Za-z0-9_\/.-]+)\z/ or die; $directory=$1;
our $content='{"id":"'.('a' x 32).'","node":"pve","vmid":123}';
FUNCTION
die 'Existing metadata missing' unless read_guest('a' x 32,'pve')->{vmid}==123;
die 'Wrong node authorized' if defined(read_guest('a' x 32,'other'));
$content='{"id":"'.('b' x 32).'","node":"pve","vmid":123}';
die 'Wrong guest authorized' if defined(read_guest('a' x 32,'pve'));
$content=undef;
die 'Missing metadata authorized' if defined(read_guest('a' x 32,'pve'));
print 'PASS';
'''.replace('FUNCTION', function)
            result = subprocess.run(['perl', '-T', '-e', program, folder], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, 'PASS')
    def test_health_probe_failure_is_retried_and_never_fatal(self):
        source = (ROOT / 'backend/PVE/HA/Resources/Docker.pm').read_text()
        sub = re.search(r'^sub check_running \{.*?^\}', source, re.M | re.S).group()
        program = r'''
use strict; use warnings;
package PVE::Tools;
our ($calls, $failures, $output) = (0, 0, 'true');
sub run_command { my ($cmd, %o) = @_; $calls++; if ($calls <= $failures) { $o{errfunc}->("probe broke") if $o{errfunc}; die "exit code 1\n"; } $o{outfunc}->($output); }
package Env; sub nodename { 'pve' } sub log { push @main::logs, [@_[1, 2]]; }
package Guest; use JSON::PP qw(decode_json); sub config { { id => 'a' x 32, node => 'pve' } }
''' + sub + r'''
package main;
our @logs;
sub probe { ($PVE::Tools::calls, $PVE::Tools::failures, $PVE::Tools::output, @logs) = (0, @_, ()); return Guest->check_running(bless({}, 'Env'), 100); }
print join(',', probe(2, 'true'), $PVE::Tools::calls, scalar(@logs)), ';';
print join(',', probe(0, 'false'), $PVE::Tools::calls, scalar(@logs)), ';';
print join(',', probe(0, ''), $PVE::Tools::calls, scalar(@logs)), ';';
print join(',', probe(99, 'true'), $PVE::Tools::calls, scalar(@logs), $logs[0][0], $logs[0][1] =~ /probe broke/ ? 'detail' : 'none');
'''
        result = subprocess.run(['perl', '-e', program], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '1,3,0;0,1,0;1,3,1;1,3,1,warning,detail')
