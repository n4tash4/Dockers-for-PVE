"""Network model contracts and preservation of independently assigned ports."""
import copy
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
            version = int(command[1][1:])
            if command[2:4] != ['rule', 'del'] and command[2:4] != ['rule', 'add']:
                return None
            fields = dict(zip(command[4::2], command[5::2]))
            selectors = {'priority': int(fields['priority']), 'table': fields.get('table')}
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
        info = {'id': 'cd' * 16, 'net': 'net0', 'interface': 'bdcdcdcdcdcdcd', 'cidr': '192.168.21.5/24', 'gw': '192.168.21.1'}
        with patch.object(endpoint_network, 'route_table', return_value=100009), \
                patch.object(w, 'capture', side_effect=lambda command: json.dumps(rules[int(command[1][1:])])), \
                patch.object(w, 'run', side_effect=ip_rule):
            endpoint_network.routing(info)
        self.assertEqual([rule for rule in rules[4] if rule['table'] == '100010'], other)
        self.assertEqual(len([rule for rule in rules[4] if rule['table'] == '100009']), 2)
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
