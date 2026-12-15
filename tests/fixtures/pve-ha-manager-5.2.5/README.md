Verbatim copies of pve-ha-manager 5.2.5 (AGPL-3.0-or-later, Proxmox Server Solutions GmbH) from a Proxmox VE 9 node:
`PVE/HA/Manager.pm`, `Usage.pm`, `HashTools.pm`, `Usage/Basic.pm`, `Usage/Static.pm`, `Rules/NodeAffinity.pm`, `Rules/ResourceAffinity.pm`, `Rules/Helpers.pm`.

`stubs.pl` replaces the rest of the Proxmox Perl stack and the Rust static scheduler.
Used only by `tests/test_ha_placement.py`.
