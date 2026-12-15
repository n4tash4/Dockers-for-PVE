"""HA recovery runs the real pve-ha-manager recovery path and prefers the newest replica where native rules allow it."""
from pathlib import Path
import subprocess
import unittest
ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = ROOT / 'tests/fixtures/pve-ha-manager-5.2.5'
PROGRAM = r'''
use strict; use warnings;
require "''' + str(UPSTREAM / 'stubs.pl') + r'''";
use lib "''' + str(UPSTREAM) + r'''", "''' + str(ROOT / 'backend') + r'''";
require PVE::HA::Manager;
require PVE::HA::Usage::Static;
require PVE::HA::Resources::Docker;
package Env;
sub new { return bless { stolen => [] }, shift }
sub log {}
sub parse_sid { my ($e, $sid) = @_; my ($t, $i) = split /:/, $sid; return (undef, $t, $i) }
sub steal_service { my ($e, $sid, $from, $to) = @_; push @{$e->{stolen}}, $to }
sub get_static_node_stats { return { map { $_ => { maxcpu => 8, maxmem => 16 } } qw(n1 n2 n3) } }
package main;
my $docker = 'PVE::HA::Resources::Docker';
sub recover {
    my (%a) = @_;
    my $sid = $a{sid} // 'docker:105';
    my $env = Env->new;
    my %stats = ('docker:105' => { usage => { maxcpu => 2, maxmem => 8 } }, 'docker:200' => { usage => { maxcpu => 2, maxmem => 12 } });
    my $usage = $a{static} ? PVE::HA::Usage::Static->new($env, \%stats) : PVE::HA::Usage::Basic->new($env, {});
    $usage->add_node($_) for @{ $a{online} // [qw(n1 n2 n3)] };
    my $ss = { $sid => { state => $a{state} // 'recovery', node => 'n0', uid => 'u' }, %{ $a{others} // {} } };
    $usage->add_service_usage($_, $ss->{$_}) for sort keys %$ss;
    my $self = { haenv => $env, ss => $ss, ms => {}, ns => {}, online_node_usage => $usage, compiled_rules => $a{rules} // {} };
    no warnings qw(redefine once);
    *PVE::HA::Resources::Docker::config = sub { die "no inventory\n" if $a{broken}; return { replication => { targets => $a{targets} } } };
    PVE::HA::Manager::next_state_recovery($self, $sid, { state => 'started' }, $ss->{$sid}, undef);
    return $env->{stolen}->[0] // 'none';
}
sub choose {
    my (%a) = @_;
    my $env = Env->new;
    my $usage = PVE::HA::Usage::Basic->new($env, {});
    $usage->add_node($_) for qw(n1 n2 n3);
    my $ss = { $a{sid} => { state => $a{state}, node => $a{node}, uid => 'u' } };
    no warnings qw(redefine once);
    *PVE::HA::Resources::Docker::config = sub { return { replication => { targets => $a{targets} } } };
    return PVE::HA::Manager::select_service_node({}, $usage, $a{sid}, { state => 'started' }, $ss, 'best-score');
}
$docker->hook if $ENV{WITH_HOOK};
''' 
def run(scenarios, hook=True):
    result = subprocess.run(['perl', '-e', PROGRAM + scenarios], capture_output=True, text=True,
                            env={'WITH_HOOK': '1' if hook else '', 'PATH': '/usr/bin:/bin'})
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.split()
def targets(**syncs):
    return '{' + ', '.join(f"{node} => {{ last_sync => {value} }}" for node, value in syncs.items()) + '}'
def pick(arguments, hook=True):
    return run(f'print recover({arguments}), "\\n";', hook)[0]
ALLOW_N1_N2 = "{ 'node-affinity' => { 'docker:105' => { nodes => { n1 => { priority => 0 }, n2 => { priority => 0 } } } } }"
BUSY_N1 = "{ 'docker:200' => { state => 'started', node => 'n1', uid => 'u' } }"
BUSY_N3 = "{ 'docker:200' => { state => 'started', node => 'n3', uid => 'u' } }"
class HAPlacementTests(unittest.TestCase):
    def test_native_recovery_ignores_replica_age_without_the_hook(self):
        self.assertEqual(pick(f"targets => {targets(n1=100, n2=200, n3=300)}", hook=False), 'n1')
    def test_recovery_goes_to_the_freshest_replica(self):
        self.assertEqual(pick(f"targets => {targets(n1=100, n2=200, n3=300)}"), 'n3')
    def test_basic_scheduler_ignores_node_load_like_native(self):
        self.assertEqual(pick(f"targets => {targets(n1=100, n2=200, n3=300)}, others => {BUSY_N3}"), 'n3')
    def test_node_affinity_rules_limit_the_choice(self):
        self.assertEqual(pick(f"targets => {targets(n1=100, n2=200, n3=300)}, rules => {ALLOW_N1_N2}"), 'n2')
    def test_offline_node_is_skipped(self):
        self.assertEqual(pick(f"targets => {targets(n1=100, n2=200, n3=300)}, online => [qw(n1 n2)]"), 'n2')
    def test_static_scheduler_skips_a_node_without_room(self):
        self.assertEqual(pick(f"static => 1, targets => {targets(n1=100, n2=200, n3=300)}, others => {BUSY_N3}"), 'n2')
    def test_static_scheduler_uses_the_freshest_node_with_room(self):
        self.assertEqual(pick(f"static => 1, targets => {targets(n1=100, n2=200, n3=300)}"), 'n3')
    def test_missing_replica_metadata_keeps_the_native_node(self):
        self.assertEqual(pick("broken => 1"), 'n1')
        self.assertEqual(pick("targets => undef"), 'n1')
        self.assertEqual(pick("targets => {}"), 'n1')
    def test_nodes_without_a_sync_time_keep_the_native_node(self):
        self.assertEqual(pick("targets => { n3 => {} }"), 'n1')
    def test_only_replica_nodes_are_considered(self):
        self.assertEqual(pick(f"targets => {targets(n2=200)}"), 'n2')
    def test_ineligible_fresh_node_falls_back_to_the_native_node(self):
        self.assertEqual(pick(f"targets => {targets(n3=300)}, rules => {ALLOW_N1_N2}"), 'n1')
    def test_a_tie_keeps_the_native_node(self):
        self.assertEqual(pick(f"targets => {targets(n1=300, n2=300, n3=100)}"), 'n1')
        self.assertEqual(pick(f"targets => {targets(n2=300, n3=300)}, others => {BUSY_N1}"), 'n2')
    def test_a_tie_without_the_native_node_picks_the_first_by_name(self):
        self.assertEqual(pick(f"targets => {targets(n2=300, n3=300)}"), 'n2')
    def test_other_resource_types_and_states_are_untouched(self):
        fresh = targets(n3=300)
        for sid, state in (('vm:105', 'recovery'), ('docker:105', 'started')):
            program = f"print choose(sid => '{sid}', state => '{state}', node => 'n2', targets => {fresh}), \"\\n\";"
            self.assertEqual(run(program, hook=True)[0], run(program, hook=False)[0])
if __name__ == '__main__':
    unittest.main()
