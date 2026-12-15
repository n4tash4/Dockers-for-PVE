use strict;
use warnings;
BEGIN {
    my %stub = (
        'JSON' => sub { package JSON; use base 'Exporter'; our @EXPORT_OK = qw(decode_json encode_json); sub decode_json { die 'stub' } sub encode_json { die 'stub' } },
        'Digest::MD5' => sub { package Digest::MD5; use base 'Exporter'; our @EXPORT_OK = ('md5_base64'); my $n = 0; sub md5_base64 { return 'uid' . $n++ } },
        'PVE::Tools' => sub { package PVE::Tools; sub split_list { return split /[\s,;]+/, $_[0] } },
        'PVE::Cluster' => sub { package PVE::Cluster; 1 },
        'PVE::JSONSchema' => sub { package PVE::JSONSchema; use base 'Exporter'; our @EXPORT_OK = ('get_standard_option'); sub get_standard_option { {} } },
        'PVE::HA::Groups' => sub { package PVE::HA::Groups; 1 },
        'PVE::HA::Helpers' => sub { package PVE::HA::Helpers; 1 },
        'PVE::HA::NodeStatus' => sub { package PVE::HA::NodeStatus; 1 },
        'PVE::HA::Resources' => sub { package PVE::HA::Resources; sub lookup { return 'PVE::HA::Resources::Docker' } },
        'PVE::BetterDocker::Replication' => sub { package PVE::BetterDocker::Replication; 1 },
        'PVE::BetterDocker::Backup' => sub { package PVE::BetterDocker::Backup; sub hook_inventory {} },
        'PVE::HA::Rules' => sub {
            package PVE::HA::Rules;
            our $AUTOLOAD;
            sub AUTOLOAD { return }
            sub DESTROY {}
        },
        'PVE::HA::Tools' => sub {
            package PVE::HA::Tools;
            use base 'Exporter';
            use constant { SUCCESS => 0, ERROR => 1, ETRY_AGAIN => 2, EWRONG_NODE => 3, EUNKNOWN_SERVICE_TYPE => 4, EUNKNOWN_COMMAND => 5, EINVALID_PARAMETER => 6, EUNKNOWN_SERVICE => 7, IGNORED => 8 };
            our @EXPORT_OK = qw(SUCCESS ERROR EWRONG_NODE EUNKNOWN_SERVICE_TYPE EUNKNOWN_COMMAND EINVALID_PARAMETER ETRY_AGAIN EUNKNOWN_SERVICE IGNORED);
            our %EXPORT_TAGS = (exit_codes => [@EXPORT_OK]);
            sub parse_node_priority { return ($_[0], 0) }
        },
        'PVE::RS::ResourceScheduling::Static' => sub {
            package PVE::RS::ResourceScheduling::Static;
            sub new { return bless { nodes => {}, used => {} }, shift }
            sub add_node { $_[0]->{nodes}->{$_[1]} = { maxcpu => $_[2], maxmem => $_[3] } }
            sub remove_node { delete $_[0]->{nodes}->{$_[1]} }
            sub list_nodes { return [ sort keys %{ $_[0]->{nodes} } ] }
            sub contains_node { return exists $_[0]->{nodes}->{$_[1]} }
            sub add_service { my ($s, $sid, $svc) = @_; $s->{used}->{$svc->{'current-node'}} += $svc->{stats}->{maxmem} }
            sub remove_service_usage {}
            sub score_nodes_to_start_service {
                my ($s, $usage) = @_;
                return [ map { [ $_, ($s->{nodes}->{$_}->{maxmem} - ($s->{used}->{$_} // 0)) / $s->{nodes}->{$_}->{maxmem} ] } sort keys %{ $s->{nodes} } ];
            }
        },
    );
    for my $name (keys %stub) {
        $stub{$name}->();
        (my $file = $name) =~ s{::}{/}g;
        $INC{"$file.pm"} = 1;
    }
}
1;
