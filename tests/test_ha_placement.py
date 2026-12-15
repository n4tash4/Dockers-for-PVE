"""HA recovery prefers the node with the newest replica only where native placement allows it."""
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


def run(cases):
    source = (ROOT / 'backend/PVE/HA/Resources/Docker.pm').read_text()
    subs = ''.join(re.search(r'^sub ' + name + r' \{.*?^\}', source, re.M | re.S).group() + '\n'
                   for name in ('placement_allowed', 'recovery_node'))
    program = r'''
use strict; use warnings;
package PVE::HA::Rules::NodeAffinity;
sub get_node_affinity {
    my ($rules, $sid, $online) = @_;
    return ($online, $online) unless $rules;
    my %preferred = map { $_ => 1 } grep { $online->{$_} } @$rules;
    return (\%preferred, \%preferred);
}
package PVE::HA::Rules::ResourceAffinity;
sub get_resource_affinity { return ({}, {}); }
sub apply_negative_resource_affinity {}
sub apply_positive_resource_affinity {}
package Usage;
sub list_nodes { return @{$_[0]->{nodes}}; }
package Guest;
our $targets;
sub config { return { replication => { targets => $targets } }; }
''' + subs + r'''
package main;
''' + cases
    return subprocess.run(['perl', '-e', program], capture_output=True, text=True, check=True).stdout.split()


CASES = r'''
my $usage = bless { nodes => ['n1', 'n2', 'n3'] }, 'Usage';
my $ss = { 'docker:105' => { state => 'recovery', node => 'n0' } };
$Guest::targets = { n1 => { last_sync => 100 }, n2 => { last_sync => 200 }, n3 => { last_sync => 300 } };
print Guest::recovery_node('n1', {}, $usage, 'docker:105', $ss), "\n";
print Guest::recovery_node('n1', { 'node-affinity' => ['n1', 'n2'] }, $usage, 'docker:105', $ss), "\n";
my $static = bless { nodes => ['n1', 'n2', 'n3'],
    'node-stats' => { map { $_ => { maxcpu => 8, maxmem => 16 } } qw(n1 n2 n3) },
    'service-stats' => { 'docker:105' => { usage => { maxcpu => 2, maxmem => 8 } },
                         'docker:200' => { usage => { maxcpu => 2, maxmem => 12 } } } }, 'Usage';
my $busy = { %$ss, 'docker:200' => { state => 'started', node => 'n3' } };
print Guest::recovery_node('n1', {}, $static, 'docker:105', $busy), "\n";
print Guest::recovery_node('n1', {}, bless({ nodes => ['n1', 'n2'] }, 'Usage'), 'docker:105', $ss), "\n";
print Guest::recovery_node('n1', {}, $usage, 'docker:105', { 'docker:105' => { state => 'started', node => 'n1' } }), "\n";
print Guest::recovery_node('n1', {}, $usage, 'vm:105', $ss), "\n";
'''


class HAPlacementTests(unittest.TestCase):
    def test_recovery_prefers_the_freshest_replica_that_native_rules_allow(self):
        freshest, restricted, full, offline, not_recovery, other_type = run(CASES)
        self.assertEqual(freshest, 'n3')
        self.assertEqual(restricted, 'n2')
        self.assertEqual(full, 'n2')
        self.assertEqual(offline, 'n2')
        self.assertEqual(not_recovery, 'n1')
        self.assertEqual(other_type, 'n1')


if __name__ == '__main__':
    unittest.main()
