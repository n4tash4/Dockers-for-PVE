"""Network model contracts and preservation of independently assigned ports."""
import copy
import ipaddress
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from dctlib import endpoints
from dctlib.endpoint_controls import render

ID = 'ab' * 16


class EndpointsTests(unittest.TestCase):
    def test_routing_refresh_keeps_other_guests_policy_rules(self):
        from dctlib import projects as w
        from dctlib import endpoint_network
        other = [{'priority': 10000, 'src': '192.168.20.23', 'table': '100010'},
                 {'priority': 10001, 'src': 'all', 'fwmark': '100010', 'table': '100010'}]
        own = [{'priority': 10000, 'src': '192.168.21.5', 'table': '100009'},
               {'priority': 10001, 'src': 'all', 'fwmark': '100009', 'table': '100009'}]
        rules = {4: copy.deepcopy(other + own), 6: []}
        def ip_rule(command, **_):
            if not command[1].startswith('-'):
                return None
            version = int(command[1][1:])
            if command[2:4] != ['rule', 'del'] and command[2:4] != ['rule', 'add']:
                return None
            fields = dict(zip(command[4::2], command[5::2]))
            selectors = {'priority': int(fields['priority']), 'table': fields.get('table', fields.get('lookup'))}
            if 'suppress_prefixlength' in fields:
                # iproute2 takes suppress_prefixlength but reports suppress_prefixlen in JSON
                selectors['suppress_prefixlen'] = int(fields['suppress_prefixlength'])
            if 'from' in fields:
                selectors['src'] = fields['from']
            if 'fwmark' in fields:
                selectors['fwmark'] = fields['fwmark']
            matches = [rule for rule in rules[version]
                       if all(value is None or str(rule.get(key)) == str(value) for key, value in selectors.items())]
            if command[3] == 'del':
                # ip rule del removes the first rule that matches only the given selectors.
                if not matches:
                    raise subprocess.CalledProcessError(2, command)
                rules[version].remove(matches[0])
            else:
                if matches:
                    raise subprocess.CalledProcessError(2, command)
                rules[version].append(dict(selectors, src=selectors.get('src', 'all')))
        info = {'id': 'cd' * 16, 'net': 'net0', 'bridge': 'vmbr0', 'interface': 'bdcdcdcdcdcdcd', 'cidr': '192.168.21.5/24', 'gw': '192.168.21.1'}
        with patch.object(endpoint_network, 'route_table', return_value=100009), \
                patch.object(w, 'bridge_addresses', return_value=([], [ipaddress.IPv4Network('192.168.21.0/24')])), \
                patch.object(w, 'capture', side_effect=lambda command: json.dumps(rules[int(command[1][1:])])), \
                patch.object(w, 'run', side_effect=ip_rule):
            endpoint_network.routing(info)
        self.assertEqual([rule for rule in rules[4] if rule['table'] == '100010'], other)
        self.assertEqual(len([rule for rule in rules[4] if rule['table'] == '100009']), 2)
    def policy_rules_fixture(self, rules, info, **kwargs):
        from dctlib import projects as w
        from dctlib import endpoint_network
        def ip_rule(command, **_):
            if command[2:4] not in (['rule', 'del'], ['rule', 'add']):
                return None
            version = int(command[1][1:])
            fields = dict(zip(command[4::2], command[5::2]))
            selectors = {'priority': int(fields['priority']), 'table': fields.get('table', fields.get('lookup'))}
            if 'suppress_prefixlength' in fields:
                # iproute2 takes suppress_prefixlength but reports suppress_prefixlen in JSON
                selectors['suppress_prefixlen'] = int(fields['suppress_prefixlength'])
            if 'from' in fields:
                selectors['src'] = fields['from']
            if 'fwmark' in fields:
                selectors['fwmark'] = fields['fwmark']
            matches = [rule for rule in rules[version] if all(str(rule.get(key)) == str(value) for key, value in selectors.items())]
            if command[3] == 'del':
                rules[version].remove(matches[0])
            else:
                if matches:
                    raise subprocess.CalledProcessError(2, command)
                rules[version].append(dict(selectors, src=selectors.get('src', 'all')))
        with patch.object(endpoint_network, 'route_table', return_value=100010), \
                patch.object(w, 'bridge_addresses', return_value=([], [])), \
                patch.object(Path, 'is_dir', return_value=True), \
                patch.object(w, 'capture', side_effect=lambda command: json.dumps(rules[int(command[1][1:])])), \
                patch.object(w, 'run', side_effect=ip_rule):
            endpoint_network.routing(info, **kwargs)
    def test_policy_rules_precede_endpoint_rules_and_are_shared(self):
        info = {'id': ID, 'net': 'net0', 'bridge': 'vx21', 'interface': 'bdX', 'cidr': '10.21.0.5/24', 'gw': '10.21.0.1'}
        rules = {4: [], 6: []}
        self.policy_rules_fixture(rules, info)
        self.policy_rules_fixture(rules, info)
        got = sorted((rule['priority'], rule['table'], rule.get('suppress_prefixlen'), rule.get('src'), rule.get('fwmark')) for rule in rules[4])
        self.assertEqual(got, [(9998, 'local', None, 'all', None), (9999, 'main', 0, 'all', None),
                               (10000, '100010', None, '10.21.0.5', None), (10001, '100010', None, 'all', '100010')])
        self.assertEqual(rules[6], [])
    def test_existing_shared_rules_are_not_added_again(self):
        info = {'id': ID, 'net': 'net0', 'bridge': 'vx21', 'interface': 'bdX', 'cidr': '10.21.0.5/24', 'gw': '10.21.0.1'}
        rules = {4: [{'priority': 9998, 'src': 'all', 'table': 'local'},
                     {'priority': 9999, 'src': 'all', 'table': 'main', 'suppress_prefixlen': 0}], 6: []}
        self.policy_rules_fixture(rules, info)
        self.assertEqual(sorted(rule['priority'] for rule in rules[4]), [9998, 9999, 10000, 10001])
    def test_shared_policy_rules_removed_with_last_endpoint_only(self):
        info = {'id': ID, 'net': 'net0', 'bridge': 'vx21', 'interface': 'bdX', 'cidr': '10.21.0.5/24', 'gw': '10.21.0.1'}
        other = [{'priority': 10000, 'src': '10.21.0.9', 'table': '100011'},
                 {'priority': 10001, 'src': 'all', 'fwmark': '100011', 'table': '100011'}]
        rules = {4: copy.deepcopy(other), 6: []}
        self.policy_rules_fixture(rules, info)
        self.policy_rules_fixture(rules, info, remove=True)
        self.assertEqual([rule for rule in rules[4] if rule['table'] == '100010'], [])
        self.assertEqual([rule['priority'] for rule in rules[4] if rule['table'] in ('local', 'main')], [9998, 9999])
        self.assertEqual([rule for rule in rules[4] if rule['table'] == '100011'], other)
        rules[4] = [{'priority': 9998, 'src': 'all', 'table': 'local'}, {'priority': 9999, 'src': 'all', 'table': 'main', 'suppress_prefixlen': 0}]
        self.policy_rules_fixture(rules, info)
        self.policy_rules_fixture(rules, info, remove=True)
        self.assertEqual(rules[4], [])
    def test_extra_interface_route_in_main_table(self):
        from dctlib import projects as w
        from dctlib import endpoint_network
        info = {'id': ID, 'net': 'net4', 'interface': 'bbX', 'cidr': '192.168.24.251/24'}
        route = ['ip', 'route', 'replace', '192.168.24.0/24', 'dev', 'bbX', 'src', '192.168.24.251', 'metric', '100011']
        for _ in range(2):
            calls = []
            with patch.object(endpoint_network, 'route_table', return_value=100011), \
                    patch.object(w, 'capture', return_value='[]'), \
                    patch.object(w, 'run', side_effect=lambda command, **_: calls.append(command)):
                endpoint_network.routing(info)
            self.assertEqual(calls.count(route), 1)
            self.assertFalse([c for c in calls if c[2:4] == ['rule', 'add']])
        calls = []
        with patch.object(endpoint_network, 'route_table', return_value=100011), \
                patch.object(w, 'capture', return_value='[]'), \
                patch.object(w, 'run', side_effect=lambda command, **_: calls.append(command)):
            endpoint_network.routing(dict(info, gw='192.168.24.1'))
            self.assertIn(route, calls)
            self.assertTrue([c for c in calls if c[2:4] == ['rule', 'add']])
            calls.clear()
            endpoint_network.routing(info, remove=True)
        self.assertIn(['ip', 'route', 'del', '192.168.24.0/24', 'dev', 'bbX', 'metric', '100011'], calls)
        self.assertNotIn(route, calls)
    def test_net0_gets_no_main_table_route(self):
        from dctlib import projects as w
        from dctlib import endpoint_network
        info = {'id': ID, 'net': 'net0', 'interface': 'bdX', 'cidr': '192.168.20.23/24'}
        calls = []
        with patch.object(endpoint_network, 'route_table', return_value=100010), \
                patch.object(w, 'capture', return_value='[]'), \
                patch.object(w, 'run', side_effect=lambda command, **_: calls.append(command)):
            endpoint_network.routing(info)
        self.assertFalse([c for c in calls if c[1:3] == ['route', 'replace']])
        self.assertIn(['ip', 'route', 'del', '192.168.20.0/24', 'dev', 'bdX', 'metric', '100010'], calls)

    def sdn_preflight(self, bridge_exists=True, **endpoint):
        from dctlib import projects as w
        from dctlib import endpoint_network
        links = [{'ifname': 'vx21', 'mtu': 1500, 'linkinfo': {}}]
        value = {'bridge': 'vx21', 'ipv4mode': 'static', 'cidr': '10.21.0.5/24'} | endpoint
        with patch.object(w, 'capture', side_effect=lambda command: json.dumps(links) if 'link' in command else '[]'), \
                patch.object(w, 'summaries', return_value=[]), patch.object(w, 'check_sdn_bridge'), \
                patch.object(w, 'trusted_management', return_value=True), \
                patch.object(Path, 'is_dir', return_value=bridge_exists), \
                patch.object(endpoint_network.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            endpoint_network.preflight({'interfaces': {'net0': value}})
    def test_untagged_bridge_without_host_subnet_accepts_gateway(self):
        self.sdn_preflight(gw='10.21.0.1')
    def test_untagged_bridge_without_host_subnet_requires_gateway(self):
        with self.assertRaisesRegex(ValueError, 'no host IPv4 subnet'):
            self.sdn_preflight()
    def test_non_bridge_is_still_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Select a Linux bridge'):
            self.sdn_preflight(bridge_exists=False, gw='10.21.0.1')
    def test_untagged_bridge_with_host_subnet_still_must_match(self):
        from dctlib import projects as w
        from dctlib import endpoint_network
        host = [{'ifname': 'vmbr0', 'addr_info': [{'local': '192.0.2.28', 'prefixlen': 24}]}]
        links = [{'ifname': 'vmbr0', 'mtu': 1500, 'linkinfo': {}}]
        def capture(command):
            return json.dumps(links if 'link' in command else host if command[2:4] == ['-4', 'address'] else [])
        with patch.object(w, 'capture', side_effect=capture), patch.object(w, 'summaries', return_value=[]), \
                patch.object(w, 'check_sdn_bridge'), patch.object(w, 'trusted_management', return_value=True), \
                patch.object(Path, 'is_dir', return_value=True), \
                patch.object(endpoint_network.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            with self.assertRaisesRegex(ValueError, 'connected bridge subnet'):
                endpoint_network.preflight({'interfaces': {'net0': {'bridge': 'vmbr0', 'ipv4mode': 'static', 'cidr': '10.21.0.5/24'}}})
            endpoint_network.preflight({'interfaces': {'net0': {'bridge': 'vmbr0', 'ipv4mode': 'static', 'cidr': '192.0.2.50/24'}}})
    def test_net0_with_host_subnet_and_gateway_keeps_host_route(self):
        from dctlib import projects as w
        from dctlib import endpoint_network
        info = {'id': ID, 'net': 'net0', 'bridge': 'vmbr0', 'interface': 'bdX', 'cidr': '192.168.20.23/24', 'gw': '192.168.20.1'}
        calls = []
        with patch.object(endpoint_network, 'route_table', return_value=100010), \
                patch.object(w, 'bridge_addresses', return_value=([], [ipaddress.IPv4Network('192.168.20.0/24')])), \
                patch.object(w, 'capture', return_value='[]'), \
                patch.object(w, 'run', side_effect=lambda command, **_: calls.append(command)):
            endpoint_network.routing(info)
        self.assertFalse([c for c in calls if c[1:3] == ['route', 'replace']])
    def test_net0_without_host_subnet_gets_main_table_route(self):
        from dctlib import projects as w
        from dctlib import endpoint_network
        info = {'id': ID, 'net': 'net0', 'bridge': 'vx21', 'interface': 'bdX', 'cidr': '10.21.0.5/24', 'gw': '10.21.0.1'}
        calls = []
        with patch.object(endpoint_network, 'route_table', return_value=100010), \
                patch.object(Path, 'is_dir', return_value=True), \
                patch.object(w, 'capture', return_value='[]'), \
                patch.object(w, 'run', side_effect=lambda command, **_: calls.append(command)):
            endpoint_network.routing(info)
        self.assertIn(['ip', 'route', 'replace', '10.21.0.0/24', 'dev', 'bdX', 'src', '10.21.0.5', 'metric', '100010'], calls)
        self.assertIn(['ip', '-4', 'route', 'replace', 'default', 'via', '10.21.0.1', 'dev', 'bdX', 'table', '100010'], calls)
        self.assertIn(['ip', '-4', 'rule', 'add', 'priority', '10000', 'from', '10.21.0.5', 'table', '100010'], calls)

    def bridge_fixture(self, present):
        from dctlib import projects as w
        calls = []
        def capture(command):
            if command[:3] == ['bridge', '-j', 'vlan']:
                return json.dumps([{'ifname': 'vmbr0', 'vlans': [{'vlan': 1, 'vlanEnd': 3}] + [{'vlan': v} for v in sorted(present)]}])
            return '[]'
        def run(command, **_):
            calls.append(command)
            if command[:3] == ['bridge', 'vlan', 'add']:
                present.add(int(command[6]))
            if command[:3] == ['bridge', 'vlan', 'del']:
                present.discard(int(command[6]))
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        root = Path(folder.name) / 'projects'; root.mkdir()
        return calls, root, patch.object(w, 'ROOT', root), patch.object(w, 'capture', side_effect=capture), patch.object(w, 'run', side_effect=run)

    def test_bridge_vid_added_recorded_and_released_by_last_owner(self):
        from dctlib import endpoint_network as n
        present = set()
        calls, root, *patches = self.bridge_fixture(present)
        add = ['bridge', 'vlan', 'add', 'dev', 'vmbr0', 'vid', '24', 'self']
        delete = ['bridge', 'vlan', 'del', 'dev', 'vmbr0', 'vid', '24', 'self']
        with patches[0], patches[1], patches[2]:
            n.ensure_bridge_vid('vmbr0', 24, 'a:net1')
            n.ensure_bridge_vid('vmbr0', 24, 'a:net1')
            n.ensure_bridge_vid('vmbr0', 24, 'b:net1')
            self.assertEqual(calls.count(add), 1)
            self.assertEqual(json.loads((root.parent / 'bridge-vlans.json').read_text()), {'vmbr0:24': ['a:net1', 'b:net1']})
            n.release_bridge_vid('vmbr0', 24, 'a:net1')
            self.assertNotIn(delete, calls)
            n.release_bridge_vid('vmbr0', 24, 'b:net1')
            self.assertEqual(calls.count(delete), 1)
            present.discard(24)
            n.ensure_bridge_vid('vmbr0', 24, 'a:net1')
            present.discard(24)  # dropped by ifreload
            n.ensure_bridge_vid('vmbr0', 24, 'a:net1')
            self.assertEqual(calls.count(add), 3)

    def test_host_owned_bridge_vid_is_never_added_or_deleted(self):
        from dctlib import endpoint_network as n
        calls, root, *patches = self.bridge_fixture({100})
        with patches[0], patches[1], patches[2]:
            n.ensure_bridge_vid('vmbr0', 100, 'a:net3')
            n.release_bridge_vid('vmbr0', 100, 'a:net3')
        self.assertFalse([c for c in calls if c[:2] == ['bridge', 'vlan']])
        self.assertFalse((root.parent / 'bridge-vlans.json').exists())

    def test_ensure_link_tagged_sets_vid_and_arp_ignore(self):
        from dctlib import projects as w
        from dctlib import endpoint_network as n
        info = {'id': ID, 'net': 'net4', 'bridge': 'vmbr0', 'tag': 24, 'interface': 'bbX', 'owner': 'o', 'hwaddr': 'aa:bb:cc:dd:ee:ff'}
        shared = [{'ifname': 'vlan100', 'link': 'vmbr0', 'linkinfo': {'info_kind': 'vlan', 'info_data': {'id': 100}}}]
        for tag, links, parent in ((24, [], 'bbXv4'), (100, shared, 'vlan100')):
            calls = []
            with patch.object(w, 'capture', side_effect=lambda c: json.dumps(links)), \
                    patch.object(w, 'run', side_effect=lambda c, **_: calls.append(c)), \
                    patch.object(n, 'ensure_bridge_vid') as vid:
                self.assertEqual(n.ensure_link(dict(info, tag=tag, interface='bbX')), parent)
            vid.assert_called_once_with('vmbr0', tag, ID + ':net4')
            self.assertIn(['sysctl', '-q', '-w', 'net.ipv4.conf.' + parent + '.arp_ignore=1'], calls)

    def test_remove_releases_bridge_vid(self):
        from dctlib import projects as w
        from dctlib import endpoint_network as n
        endpoint = {'id': ID, 'net': 'net4', 'bridge': 'vmbr0', 'tag': 24, 'interface': 'bbX', 'owner': 'o', 'ipv4mode': 'static'}
        with patch.object(n.model, 'resolved', return_value={'net4': endpoint}), patch.object(n, 'routing'), \
                patch.object(n, 'release_bridge_vid') as release, patch.object(w, 'run'), patch.object(w, 'capture', return_value='[]'):
            n.remove({'id': ID})
        release.assert_called_once_with('vmbr0', 24, ID + ':net4')

    def test_addressless_refresh_does_not_recreate_instances(self):
        from dctlib import projects as w
        from dctlib.endpoint_network import sync
        for ipv6 in ({}, {'net0': {'cidr6': 'fd00::2/64', 'gw6': 'fe80::1'}}):
            with self.subTest(ipv6=ipv6), tempfile.TemporaryDirectory() as folder:
                info = {'id': ID, 'address': '', 'endpoint_addresses': {}, 'endpoint_ipv6': ipv6,
                        'interfaces': {'net0': {'ipv4mode': 'none', 'ipv6mode': 'static' if ipv6 else 'none'}}}
                directory = Path(folder) / ID; directory.mkdir()
                with patch.object(w, 'ROOT', Path(folder)), patch.object(w, 'active_network_instances', return_value=['active']), \
                     patch.object(w, 'ensure_address'), patch.object(w, 'stop_network_instances') as stop, \
                     patch.object(w, 'reconcile_network_runtime') as recreate:
                    self.assertTrue(sync(info))
                    stop.assert_not_called()
                    recreate.assert_not_called()

    def configuration(self):
        return {'net0': {'bridge': 'vmbr0', 'cidr': '192.0.2.10/24'},
                'net1': {'bridge': 'vmbr1', 'cidr': '198.51.100.10/24', 'cidr6': '2001:db8:1::10/64', 'ipv6mode': 'static', 'ports': 'web:8080/tcp'}}

    def test_preserves_assignment_and_deduplicates_previous_dual_stack(self):
        info = {'id': ID, 'interfaces': endpoints.validate(self.configuration())}
        config = {'services': {'web': {'ports': [{'published': '8080', 'target': 80}, {'published': '8080', 'target': 80}]},
                               'api': {'ports': [{'published': '9000', 'target': 90}]}}}
        endpoints.bind_runtime(config, info)
        self.assertEqual([p['host_ip'] for p in config['services']['web']['ports']], ['198.51.100.10', '2001:db8:1::10'])
        self.assertEqual(config['services']['api']['ports'][0]['host_ip'], '192.0.2.10')
        first = copy.deepcopy(config)
        endpoints.bind_runtime(config, info)
        self.assertEqual(config, first)
        self.assertEqual(len(endpoints.port_bindings(config['services']['web']['ports'])['80/tcp']), 2)

    def test_address_and_gateway_boundaries(self):
        for edit in ({'cidr': '192.0.2.10/24'}, {'gw': '203.0.113.1'}, {'cidr6': '::1/128'}, {'rate': 'nan'}, {'tag': 4095}, {'mtu': 1200}, {'ports': 'web:8080/tcp,web:8080/tcp'}):
            value = self.configuration(); value['net1'].update(edit)
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                endpoints.validate(value)

    def test_unassigned_port_rejected(self):
        with self.assertRaisesRegex(ValueError, 'assigned published port'):
            endpoints.bind_runtime({'services': {'app': {'ports': []}}}, {'id': ID, 'interfaces': endpoints.validate(self.configuration())})

    def test_disconnect_and_rate_cover_both_families_and_directions(self):
        value = self.configuration(); value['net0']['rate'] = 2; value['net1']['link_down'] = 1
        rules = render([{'id': ID, 'interfaces': endpoints.validate(value)}])
        self.assertIn('ip6 daddr 2001:db8:1::10 drop', rules)
        self.assertIn('ip6 saddr 2001:db8:1::10 drop', rules)
        self.assertIn('ip daddr 192.0.2.10 jump rate_in_0', rules)
        self.assertIn('chain rate_in_0 { limit rate over 2097152 bytes/second', rules)
        self.assertIn('ip saddr 192.0.2.10 jump rate_out_0', rules)

    def test_ipv6_host_exceptions_are_limited_to_published_sockets(self):
        from dctlib.endpoint_controls import host_exceptions
        bindings = [('tcp', 8080, '10.240.0.2', 80, '2001:db8::10')] * 2
        self.assertEqual(host_exceptions(bindings), ['-A BD6-PUBLISHED -d 2001:db8::10/128 -p tcp -m tcp --dport 8080 -j ACCEPT'])
        self.assertEqual(host_exceptions([]), [])

    def test_legacy_net0_is_retained(self):
        info = {'id': ID, 'bridge': 'vmbr0', 'cidr': '192.0.2.10/24', 'hwaddr': '02:00:00:00:00:99'}
        self.assertEqual(endpoints.resolved(info)['net0']['hwaddr'], info['hwaddr'])
        self.assertEqual(endpoints.resolved(info)['net0']['interface'], 'bd' + ID[:12])

    def test_generated_secondary_macs_cannot_copy_the_net0_last_octet(self):
        identifier = 'ab' * 4 + '01' + 'cd' * 11
        values = {'net0': {'bridge': 'vmbr0'}, 'net1': {'bridge': 'vmbr0'}}
        concrete = endpoints.assign_macs(values, identifier)
        self.assertNotEqual(concrete['net0']['hwaddr'], concrete['net1']['hwaddr'])
        self.assertEqual(endpoints.assign_macs(concrete, identifier), concrete)
        self.assertEqual(values['net0'], {'bridge': 'vmbr0'})

    def test_ipv6_lease_files_participate_in_network_recovery(self):
        from dctlib.endpoint_network import re_dhcp_file
        for name in ('dhclient-net0-v6.conf', 'dhclient-net0-v6.leases', '.ipv6-net0.json'):
            self.assertTrue(re_dhcp_file(name))
        self.assertFalse(re_dhcp_file('compose.runtime.json'))

    def test_ipv6_only_runtime_rebind_does_not_require_an_ipv4_address(self):
        from dctlib import projects as w
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder) / ID; directory.mkdir()
            metadata = Path(folder) / 'metadata'; metadata.mkdir()
            config = {'services': {'app': {'ports': [{'published': '8080', 'target': 80}]}}}
            w.write_json(directory / 'compose.runtime.json', config)
            info = {'id': ID, 'address': '', 'interfaces': endpoints.validate({'net0': {
                'bridge': 'vmbr0', 'ipv4mode': 'none', 'ipv6mode': 'static', 'cidr6': 'fd00::2/64'}})}
            w.write_json(metadata / (ID + '.json'), info)
            with patch.object(w, 'METADATA', metadata):
                w.rebind_runtime(directory, '')
            saved = json.loads((directory / 'compose.runtime.json').read_text())
            self.assertEqual(saved['services']['app']['ports'][0]['host_ip'], 'fd00::2')
