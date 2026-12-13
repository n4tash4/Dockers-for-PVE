# Release notes
## Unreleased
- Add **Stop, apply and start again** to Edit deployment and a `restart=1` option to `PUT /nodes/<node>/docker/<id>`. A running DCT can now have its Compose file and `.env` changed without a manual stop. The DCT starts again after the edit, including after a failed edit that rolled back.
- Add the per-DCT option `container-restart` (UI: Options, CLI: `dct set <vmid> --container-restart 1`). Migration then stops the containers, moves only the configuration and volumes, and recreates and starts the containers on the target. The default freeze-and-ship-state migration is unchanged.
- **Update images** on a DCT with `container-restart` pulls the images in one step and recreates only the services whose image changed, then starts them if the DCT was running. It takes no recovery snapshot and does not need the DCT stopped or HA removed. Nothing restarts when the images are unchanged or a pull fails, and the task log says why. Without the option, Update images is unchanged.
- Fix additional tagged interfaces (net1 and later) that were created but unreachable. Add the VLAN to the VLAN-aware bridge's own VID list, so host egress on the VLAN is not dropped, and release it again when the last interface using it is removed.
- Set `arp_ignore=1` on the VLAN device so that only the endpoint's macvlan answers ARP for its address.
- Add a main-table route for each interface's subnet, so container traffic reaches hosts on the attached VLAN instead of leaving through the host default route.

## 0.20.2 (prerelease)

- Configure the pinned release signing key automatically on first installation. The README installation command now works without a separate trust-setup step.
- Preserve existing trust files and stop with a readable error when they are incomplete, unsafe or inconsistent.

Release signatures and artifact checksums remain mandatory. The first installer download relies on GitHub HTTPS. Manual independent key verification remains available.

## 0.20.1 (prerelease)

- Add **Migrate** to the installer for conversion between rootful and rootless Docker, with prerequisite checks, explicit confirmation and recovery commands.
- Show the migration journal before guest operations so it remains available if conversion fails.
- Use the Dockers for PVE name in the installer and document migration through its menu.

Back up and stop DCTs before migration. Guests remain stopped after conversion. This is a prerelease for small, non-critical installations.

## 0.20.0 (prerelease)

The first Dockers for Proxmox VE prerelease integrates Compose projects into PVE as DCT guests, with rootful or rootless Docker, guest permissions, resource controls, networking, storage, snapshots, PBS backup/restore and cluster operations.

This is a prerelease for small, non-critical installations. Read the [requirements and security notes](README.md) and [security model](SECURITY.md) before installation. It is not recommended for production or hostile multi-tenant workloads.
