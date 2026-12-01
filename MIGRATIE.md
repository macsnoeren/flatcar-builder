# Migrating a node to Flatcar's automatic updates

How to switch a node of an existing flatcar-builder deployment from "OS updates only through an os bundle" to Flatcar's own automatic updates, and back.

> **This needs a builder that has the option**: the first release whose `DEPLOYMENT.md` has the section "Flatcar's own updates". That section is the reference for the key; this file is the checklist for switching a node that is already running. Until the VM checks in section 2 are done, try it on a test node first.

## In short

No reinstall. Bump the builder, add one key to `node.yml`, ship any bundle. Within about an hour the node downloads the current release of its channel and reboots into it. From then on it follows the channel the way any Flatcar machine does.

## 1. Does this node qualify?

The option is for nodes that can **reach Flatcar's update server**. `build.sh --check` refuses it on a node that:

- is the receiving end (`to`) of a diode link, or
- has no interface that can carry a default route (no `mode: dhcp|dhcp4|dhcp6` and no `gateways` on a non-diode interface).

Passing that check is necessary but not sufficient: a firewall can still block the node. Before you start, check from the node itself that outbound HTTPS to Flatcar works:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' https://public.update.flatcar-linux.net/v1/update/
```

Any HTTP status means the server is reachable. A timeout or a DNS error means it is not: fix the network first, or leave the option off.

## 2. Before you start

- [ ] **The builder version has the option.** The submodule (or checkout) of `flatcar-builder` is on a commit whose `DEPLOYMENT.md` documents `flatcar_updates`, and `build.sh --check` accepts the key. An older builder refuses it as an unknown key.
- [ ] **The VM checks are done.** Both are still open for this option:
  - after an automatic update and reboot, the new A/B partition **stays**. update-engine marks the boot successful, and the node does not fall back at the next reboot;
  - without `reboot_window`, locksmithd reboots **as soon as** the update is staged (its default on a node without etcd).
- [ ] **A reboot soon after the bundle is acceptable.** A node that has been masked for a while is usually behind its channel. Plan the upload for a moment when one reboot, and the stack coming back after it, does no harm.
- [ ] **The node comes back by itself after a reboot.** Check that `compose-stack.service` brings everything up and that nothing depends on a step done by hand after boot. Every automatic update from now on relies on this.

## 3. Steps

1. **Bump the builder** in the deployment repository and commit the new pin:

   ```sh
   git -C flatcar-builder fetch && git -C flatcar-builder checkout <version>
   git add flatcar-builder && git commit -m "Bump flatcar-builder to <version> for the automatic-update option"
   ```

   Nodes that do not set the option are unaffected. A missing flag reads as "off", and their bundles stay what they are today.

2. **Switch the node on** in `nodes/<name>/node.yml`:

   ```yaml
   flatcar_updates:
     automatic: true
   ```

   Leave out `reboot_window` to keep Flatcar's default, which is to reboot as soon as an update is downloaded. Add it only if the node must never reboot outside a fixed window.

3. **Check:** `build.sh --check`. A refusal names the reason (diode receiver, no route).

4. **Build any bundle.** An app bundle with a single app is enough. Every bundle runs the script that applies the update settings (`disable-auto-updates.sh`), with the node's setting from `bundle.env`, so the bundle does not have to touch anything else.

5. **Upload it** at the moment you chose in section 2.

## 4. Verify on the node

Right after the bundle:

```sh
systemctl is-enabled update-engine locksmithd   # enabled (not "masked")
systemctl is-active  update-engine locksmithd   # active
cat /etc/flatcar/update.conf                    # GROUP=<channel>, and no SERVER=disabled / REBOOT_STRATEGY=off
systemctl is-enabled systemd-sysupdate.timer    # still masked: out of scope
update_engine_client -status                    # UPDATE_STATUS_IDLE, CHECKING_FOR_UPDATE, DOWNLOADING, ...
```

The install log (`/var/log/install.log`) has these lines, and no `WARNING`:

```
[install] locksmithd stopped until this install is done
[install] automatic Flatcar updates are on, as configured
[install] done
[install] locksmithd started again
```

For the full report, run the policy script from the extracted bundle. It reads the setting from the `bundle.env` next to it. The extraction in `/opt/deploy/work/` stays only as long as the bundle's `.tar` is in `/opt/deploy`, so run it soon after the install:

```sh
sudo bash /opt/deploy/work/<bundle>/lib/disable-auto-updates.sh --verify-only
```

Within about an hour, if the node is behind its channel:

```sh
update_engine_client -status                    # UPDATE_STATUS_UPDATED_NEED_REBOOT, then the node reboots
journalctl -u update-engine -u locksmithd -b -1 # the previous boot: the download and the reboot
grep VERSION_ID /etc/os-release                 # the new version, after the reboot
```

Check the stack after that first reboot the same way you would after an os bundle.

## 5. What changes for the deployment

- **`flatcar.version` in `deployment.yml`** is, for this node, only the version it was installed with (USB). The running version is whatever the channel last delivered.
- **os bundles** to this node install only a version newer than the one running. An older target is skipped, so an os bundle cannot downgrade a node that has already moved ahead. For this node you no longer need os bundles at all.
- **The channel** still comes from `flatcar.channel`, and the builder writes it as `GROUP=`. To move a node to another channel, change it in `deployment.yml` and ship a bundle.
- **Bundle installs are protected.** locksmithd is stopped while a bundle installs and started again afterwards, so a staged update never reboots the node halfway through an install. The update then waits until the bundle is done.
- **A deployment can mix both kinds of node.** The setting is per node.

## 6. Going back

Set `automatic: false`, or remove the key, and ship any bundle. It masks `update-engine` and `locksmithd` again, removes any `LOCKSMITHD_REBOOT_WINDOW_*` lines and writes `SERVER=disabled` and `REBOOT_STRATEGY=off`. The node stays on the version it has reached. Bring `flatcar.version` in `deployment.yml` in line with it before the next os bundle, or that bundle will try to install the older version.

An update that is already staged but not yet booted stays on the inactive partition and is booted at the next reboot, whatever the cause of that reboot. Flatcar does not undo it on its own.

## 7. When something goes wrong

| Symptom | Likely cause |
|---|---|
| `update-engine` still `masked` after the bundle | The node's bundle came from a builder without the option, or `install.sh` stopped before step 2. Read `/var/log/install.log`, and run `--verify-only` as in section 4. |
| The install log says `WARNING: automatic Flatcar updates are configured on, but the update units are not in that state` | One of the two units is masked or missing, or a `systemd-sysupdate` unit is enabled. `--verify-only` (section 4) shows which. |
| `update_engine_client -status` keeps reporting errors | No route to the update server, or a firewall or DNS problem. Run the `curl` check of section 1 again. |
| The node reboots at an unexpected moment | That is the default: it reboots as soon as an update is staged. Add a `reboot_window` if that is a problem. |
| After the update the node falls back to the old version at the next reboot | The boot was not marked successful. This is the first VM check of section 2. Switch the option off until that is understood. |
| A new Flatcar release breaks the stack | Roll back to the other partition. Flatcar's manual rollback: `sudo cgpt prioritize "$(cgpt find -t flatcar-usr \| grep -v "$(rootdev -s /usr)")"`, then reboot. Switch the option off (section 6) first, or the node updates again within the hour. |
