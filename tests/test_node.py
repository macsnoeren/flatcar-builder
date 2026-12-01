"""Phases 3–5: the scripts that run ON the node, against a scratch root.

Every node script takes ROOT as a prefix for the paths it touches, and calls
docker, docker-compose and systemctl through PATH, so here they run as an
ordinary user with the stand-ins in tests/stubs/.
"""

import os
import stat
import subprocess
import tarfile
import time

from builder import NODE_DIR

import yaml

from .helpers import STUBS, Scratch
from .test_bundle import Base, stack_node

WATCH = NODE_DIR / "rootfs/opt/bin/watch-install.sh"
POLICY = NODE_DIR / "lib/disable-auto-updates.sh"
UPDATE_UNITS = ["update-engine.service", "locksmithd.service", "systemd-sysupdate.service",
                "systemd-sysupdate.timer", "systemd-sysupdate-reboot.service", "systemd-sysupdate-reboot.timer"]
SYSUPDATE_UNITS = UPDATE_UNITS[2:]


def states(**changes):
    """STUB_UNIT_STATES for a node that is in the "on" state, with changes (unit name, '_' for '-' and '.')."""
    st = {"update-engine.service": "enabled:active", "locksmithd.service": "enabled:active"}
    st.update({u: "masked:inactive" for u in SYSUPDATE_UNITS})
    for k, v in changes.items():
        st[next(u for u in UPDATE_UNITS if u.replace("-", "_").replace(".", "_") == k)] = v
    return " ".join(f"{u}={v}" for u, v in st.items())


GOOD_ON = states()
WINDOW = {"FLATCAR_REBOOT_WINDOW_START": "Sun 04:00", "FLATCAR_REBOOT_WINDOW_LENGTH": "1h"}


def lines_starting(log, prefix):
    return [l for l in log.splitlines() if l.startswith(prefix)]
HEALTH = NODE_DIR / "rootfs/opt/bin/health-check.sh"


class NodeBase(Base):
    def setUp(self):
        super().setUp()
        self.stack()
        self.root = self.tmp / "root"
        (self.root / "etc/flatcar-builder").mkdir(parents=True)
        (self.root / "etc/flatcar-builder/node.env").write_text("NODE_NAME='test-node'\nHOSTNAME='test-node'\n")

    def bundle(self, *args):
        before = set(self.bundles())
        self.assertBuilds(*args)
        tar = (set(self.bundles()) - before).pop()
        return self.extract(tar)

    def install(self, bundle, *args, check=True, **env):
        self.log.write_text("")
        return self.run_script(bundle / "install.sh", *args, root=self.root, check=check, **env)


class FullApp(NodeBase):
    def setUp(self):
        super().setUp()
        # What an earlier stack left behind.
        (self.root / "etc/api/conf.d").mkdir(parents=True)
        (self.root / "etc/api/conf.d/old.conf").write_text("stale\n")
        (self.root / "etc/api/notes.txt").write_text("keep\n")
        (self.root / "etc/db/password").mkdir(parents=True)              # a bind mount made this a directory
        (self.root / "opt/images").mkdir(parents=True)
        (self.root / "opt/images/gone_1.tar").write_text("old\n")
        self.x = self.bundle("--mode", "app")
        self.r = self.install(self.x)

    def test_files_land(self):
        self.assertEqual((self.root / "opt/compose/compose.d/20-db.yml").read_text(),
                         (self.dep / "nodes/test-node/compose.d/20-db.yml").read_text())
        self.assertTrue((self.root / "opt/compose/compose.yml").is_file())
        self.assertTrue((self.root / "etc/systemd/system/compose-stack.service").is_file())
        self.assertTrue(os.access(self.root / "opt/bin/watch-install.sh", os.X_OK))

    def test_replace_dir_is_emptied_first(self):
        self.assertFalse((self.root / "etc/api/conf.d/old.conf").exists())
        self.assertTrue((self.root / "etc/api/conf.d/a.conf").is_file())

    def test_other_files_stay(self):
        self.assertEqual((self.root / "etc/api/notes.txt").read_text(), "keep\n")

    def test_directories_get_their_mode(self):
        self.assertEqual(stat.S_IMODE((self.root / "var/lib/db").stat().st_mode), 0o700)
        self.assertTrue((self.root / "opt/deploy").is_dir())

    def test_secret_replaces_the_bind_mount_directory(self):
        p = self.root / "etc/db/password"
        self.assertTrue(p.is_file())
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertIn("etc/db/password", self.r.stdout)
        self.assertNotIn("SECRET-DB", self.r.stdout)

    def test_unused_image_tar_goes(self):
        self.assertFalse((self.root / "opt/images/gone_1.tar").exists())
        self.assertTrue((self.root / "opt/images/postgres_15.tar").exists())

    def test_order_on_the_node(self):
        log = self.stub_log().splitlines()
        load = next(i for i, l in enumerate(log) if l.startswith("docker load"))
        reload_ = log.index("systemctl daemon-reload")
        up = next(i for i, l in enumerate(log) if l.startswith("docker-compose") and " up -d " in l)
        self.assertLess(load, up)
        self.assertLess(reload_, up)
        self.assertIn("systemctl enable compose-stack.service", log)
        self.assertTrue(log[up].endswith("up -d --remove-orphans"), log[up])

    def test_no_reboot(self):
        self.assertNotIn("systemctl reboot", self.stub_log())

    def test_hook_ran(self):
        self.assertIn("hook ran", self.r.stdout)

    def test_app_records(self):
        import json
        rec = json.loads((self.root / "var/lib/flatcar-builder/apps/db.json").read_text())
        self.assertEqual(rec["images"], ["postgres:15"])
        self.assertTrue(rec["bundle"].startswith("test-node-app-"))
        self.assertTrue((self.root / "var/lib/flatcar-builder/last-bundle.json").is_file())

    def test_log_file(self):
        log = (self.root / "var/log/install.log").read_text()
        self.assertIn("[install] bundle test-node-app-", log)
        self.assertIn("[install] done", log)

    def test_auto_updates_off(self):
        self.assertIn("SERVER=disabled", (self.root / "etc/flatcar/update.conf").read_text())


class Refusals(NodeBase):
    def test_failing_hook_is_a_warning(self):
        self.write("nodes/test-node/hooks/api.sh", "echo failing; exit 3\n")
        x = self.bundle("--mode", "app")
        r = self.install(x)
        self.assertIn("the post-update hook of api failed", r.stdout)

    def test_dry_run_changes_nothing(self):
        x = self.bundle("--mode", "app")
        r = self.install(x, "--dry-run")
        self.assertIn("DRY RUN", r.stdout)
        self.assertFalse((self.root / "opt/compose").exists())
        self.assertEqual(self.stub_log(), "")

    def test_bundle_for_another_node(self):
        (self.root / "etc/flatcar-builder/node.env").write_text("NODE_NAME='other'\n")
        x = self.bundle("--mode", "app")
        r = self.install(x, check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("this bundle is for node test-node, this is other", r.stdout)
        self.assertFalse((self.root / "opt/compose").exists())

    def test_checksum_mismatch(self):
        x = self.bundle("--mode", "app")
        (x / "rootfs/opt/compose/compose.yml").write_text("tampered\n")
        r = self.install(x, check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("does not match its checksums", r.stdout)


class Partial(NodeBase):
    def test_app_not_installed_is_refused(self):
        x = self.bundle("--mode", "app", "--app", "db")
        r = self.install(x, check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("app db is not installed on this node", r.stdout)
        self.assertFalse((self.root / "opt/compose").exists())

    def test_update_of_one_app(self):
        self.install(self.bundle("--mode", "app"))
        web_before = (self.root / "opt/compose/compose.d/10-web.yml").read_text()
        self.write("nodes/test-node/compose.d/20-db.yml", DB_CHANGED)
        time.sleep(0.01)
        x = self.bundle("--mode", "app", "--app", "db")
        r = self.install(x)
        log = self.stub_log()
        self.assertIn("up -d --no-deps db db-init", log)
        self.assertNotIn("--remove-orphans", log)
        self.assertEqual((self.root / "opt/compose/compose.d/20-db.yml").read_text(), DB_CHANGED)
        self.assertEqual((self.root / "opt/compose/compose.d/10-web.yml").read_text(), web_before)
        self.assertTrue((self.root / "opt/compose/compose.d/30-api.yml").exists())
        self.assertTrue((self.root / "var/lib/flatcar-builder/apps/web.json").exists())
        self.assertNotIn("systemctl reboot", log)
        self.assertNotIn("systemctl enable", log)          # no platform units in a bundle of apps


DB_CHANGED = "services:\n  db:\n    image: postgres:15\n    command: [postgres, -c, max_connections=50]\n  db-init:\n    image: postgres:15\n"


class OsUpdate(NodeBase):
    def os_release(self, version):
        (self.root / "etc").mkdir(exist_ok=True)
        (self.root / "etc/os-release").write_text(f'NAME="Flatcar Container Linux by Kinvolk"\nVERSION_ID={version}\n')

    def test_other_version_is_written_and_rebooted(self):
        self.os_release("1.0.0")
        x = self.bundle("--mode", "os")
        self.install(x)
        log = self.stub_log()
        self.assertIn(f"flatcar-update --to-version 9999.0.0 --to-payload {x}/updates/flatcar_production_update.gz", log)
        self.assertIn("systemctl mask update-engine", log)
        self.assertTrue(log.rstrip().endswith("systemctl reboot"))
        self.assertNotIn(" up -d", log)         # the reboot brings the stack up

    def test_same_version_is_skipped(self):
        self.os_release("9999.0.0")
        x = self.bundle("--mode", "os")
        r = self.install(x)
        log = self.stub_log()
        self.assertNotIn("flatcar-update --to-version", log)
        self.assertNotIn("systemctl reboot", log)
        self.assertIn("already at 9999.0.0", r.stdout)
        self.assertIn(" up -d --remove-orphans", log)

    def test_failed_os_update_does_not_reboot(self):
        self.os_release("1.0.0")
        x = self.bundle("--mode", "os")
        r = self.install(x, check=False, STUB_FLATCAR_UPDATE_RC=1)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("systemctl reboot", self.stub_log())


class UpdatePolicy(Scratch):
    """lib/disable-auto-updates.sh against a scratch root."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp / "root"
        self.conf = self.root / "etc/flatcar/update.conf"

    def policy(self, *args, check=True, **env):
        self.log.write_text("")
        return self.run_script(POLICY, *args, root=self.root, check=check, **env)

    def test_off_masks_all_six(self):
        self.policy()
        log = self.stub_log().splitlines()
        for unit in UPDATE_UNITS:
            for verb in ("stop", "disable", "mask"):
                self.assertIn(f"systemctl {verb} {unit}", log)
        self.assertNotIn("unmask", self.stub_log())

    def test_off_writes_one_server_and_one_strategy(self):
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text("GROUP=beta\nSERVER=foo\nREBOOT_STRATEGY=reboot\n")
        self.policy()
        self.assertEqual(self.conf.read_text(), "GROUP=beta\nSERVER=disabled\nREBOOT_STRATEGY=off\n")

    def test_off_is_idempotent(self):
        self.policy()
        first = self.conf.read_text()
        self.policy()
        self.assertEqual(self.conf.read_text(), first)
        self.assertEqual(first.count("SERVER=disabled"), 1)

    # -- on (3.1) -------------------------------------------------------------

    def on(self, *args, **env):
        return self.policy(*args, FLATCAR_AUTO_UPDATES=1, STUB_UNIT_STATES=GOOD_ON, **env)

    def installed_off(self):
        self.conf.parent.mkdir(parents=True, exist_ok=True)
        self.conf.write_text("GROUP=stable\nSERVER=disabled\nREBOOT_STRATEGY=off\n")

    def test_on_unmasks_two_and_masks_sysupdate(self):
        self.on()
        log = self.stub_log().splitlines()
        for unit in ("update-engine.service", "locksmithd.service"):
            self.assertIn(f"systemctl unmask {unit}", log)
            self.assertIn(f"systemctl enable {unit}", log)
            self.assertNotIn(f"systemctl mask {unit}", log)
            self.assertNotIn(f"systemctl stop {unit}", log)
        for unit in SYSUPDATE_UNITS:
            self.assertIn(f"systemctl mask {unit}", log)

    def test_on_conf(self):
        self.installed_off()
        self.on()
        self.assertEqual(self.conf.read_text(), "GROUP=stable\n")

    def test_on_conf_with_window(self):
        self.installed_off()
        self.on(**WINDOW)
        self.assertEqual(self.conf.read_text(), "GROUP=stable\nLOCKSMITHD_REBOOT_WINDOW_START=Sun 04:00\n"
                                                "LOCKSMITHD_REBOOT_WINDOW_LENGTH=1h\n")

    def test_on_is_idempotent(self):
        self.installed_off()
        self.on(**WINDOW)
        first = self.conf.read_text()
        self.on(**WINDOW)
        self.assertEqual(self.conf.read_text(), first)
        # Nothing changed the second time, so nothing is restarted.
        self.assertIn("systemctl start update-engine.service", self.stub_log())
        self.assertNotIn("systemctl restart", self.stub_log())

    def test_changed_conf_restarts_both(self):
        self.installed_off()
        self.on()
        log = self.stub_log()
        self.assertIn("systemctl restart update-engine.service", log)
        self.assertIn("systemctl restart locksmithd.service", log)

    def test_hold_leaves_locksmithd_stopped(self):
        self.installed_off()
        self.on(FLATCAR_HOLD_REBOOTS=1)
        log = self.stub_log()
        self.assertIn("systemctl restart update-engine.service", log)
        self.assertNotIn("start locksmithd", log)
        self.assertIn("systemctl stop locksmithd.service", log)

    def test_switching_ends_where_a_fresh_node_starts(self):
        # off -> on (with a window) is a fresh "on" ...
        self.installed_off()
        self.on(**WINDOW)
        switched_on = self.conf.read_text()
        self.conf.write_text("GROUP=stable\n")
        self.on(**WINDOW)
        self.assertEqual(self.conf.read_text(), switched_on)
        # ... and on -> off is a fresh "off": the window lines go too.
        self.policy()
        self.assertEqual(self.conf.read_text(), "GROUP=stable\nSERVER=disabled\nREBOOT_STRATEGY=off\n")
        log = self.stub_log().splitlines()
        self.assertIn("systemctl mask update-engine.service", log)
        self.assertIn("systemctl mask locksmithd.service", log)

    def test_reads_the_bundle_env_next_to_it(self):
        # Run by hand from an extracted bundle: ../bundle.env decides.
        b = self.tmp / "bundle"
        (b / "lib").mkdir(parents=True)
        (b / "lib/disable-auto-updates.sh").write_text(POLICY.read_text())
        (b / "bundle.env").write_text("BUNDLE='x'\nFLATCAR_AUTO_UPDATES='1'\n")
        self.installed_off()
        self.log.write_text("")
        self.run_script(b / "lib/disable-auto-updates.sh", root=self.root, STUB_UNIT_STATES=GOOD_ON)
        self.assertEqual(self.conf.read_text(), "GROUP=stable\n")
        self.assertIn("systemctl unmask update-engine.service", self.stub_log())

    # -- verification (3.2) ---------------------------------------------------

    def verify(self, auto, unit_states, unit_files=""):
        env = {"STUB_UNIT_STATES": unit_states, "STUB_UNIT_FILES": unit_files}
        if auto:
            env["FLATCAR_AUTO_UPDATES"] = 1
        return self.policy("--verify-only", check=False, **env)

    FILES_ON = ("update-engine.service enabled enabled\nlocksmithd.service enabled enabled\n"
                "systemd-sysupdate.timer masked enabled\n")

    def test_verify_on_is_good(self):
        r = self.verify(True, GOOD_ON, self.FILES_ON)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("STILL ENABLED", r.stdout)
        self.assertIn("Automatic Flatcar updates are on, as configured", r.stdout)
        self.assertEqual(self.stub_log().count("systemctl mask"), 0)        # --verify-only changes nothing

    def test_verify_on_with_locksmithd_held_is_good(self):
        r = self.verify(True, states(locksmithd_service="enabled:inactive"), self.FILES_ON)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_verify_on_masked_update_engine_fails(self):
        r = self.verify(True, states(update_engine_service="masked:inactive"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("configured on, but the update units are not in that state", r.stderr)

    def test_verify_on_absent_update_engine_fails(self):
        st = " ".join(e for e in GOOD_ON.split() if not e.startswith("update-engine"))
        self.assertEqual(self.verify(True, st).returncode, 1)

    def test_verify_on_unmasked_sysupdate_fails(self):
        r = self.verify(True, states(systemd_sysupdate_timer="enabled:active"),
                        self.FILES_ON.replace("systemd-sysupdate.timer masked", "systemd-sysupdate.timer enabled"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("STILL ENABLED systemd-sysupdate.timer", r.stdout)
        self.assertNotIn("STILL ENABLED update-engine", r.stdout)

    def test_verify_off_enabled_update_engine_fails(self):
        r = self.verify(False, states(locksmithd_service="masked:inactive"), self.FILES_ON)
        self.assertEqual(r.returncode, 1)
        self.assertIn("STILL ENABLED update-engine.service", r.stdout)
        self.assertIn("still reachable", r.stderr)


class AutoUpdatesInstall(NodeBase):
    """install.sh on a node with flatcar_updates.automatic."""

    def bundle(self, *args):
        # Bundle names go by the minute: the same bundle twice in one test
        # would otherwise land on the same tar.
        for t in self.bundles():
            t.unlink()
        return super().bundle(*args)

    def switch(self, value):
        self.write("nodes/test-node/node.yml", yaml.safe_dump(stack_node(flatcar_updates=value), sort_keys=False))

    def os_release(self, version):
        (self.root / "etc/os-release").write_text(f'NAME="Flatcar Container Linux"\nVERSION_ID={version}\n')

    def install_log(self):
        return (self.root / "var/log/install.log").read_text()

    # -- 3.1 / 3.3 -----------------------------------------------------------

    def test_full_bundle_switches_on(self):
        self.switch({"automatic": True})
        self.install(self.bundle("--mode", "app"), STUB_UNIT_STATES=GOOD_ON)
        self.assertEqual((self.root / "etc/flatcar/update.conf").read_text(), "GROUP=stable\n")
        self.assertIn("systemctl unmask update-engine.service", self.stub_log())
        log = self.install_log()
        self.assertIn("[install] automatic Flatcar updates are on, as configured", log)
        self.assertNotIn("WARNING", log)

    def test_app_bundle_switches_on_and_back(self):
        # Installed with the option off, then one bundle of a single app.
        self.install(self.bundle("--mode", "app"))
        self.assertIn("SERVER=disabled", (self.root / "etc/flatcar/update.conf").read_text())
        self.switch({"automatic": True, "reboot_window": {"start": "Sun 04:00", "length": "1h"}})
        time.sleep(0.01)
        self.install(self.bundle("--mode", "app", "--app", "db"), STUB_UNIT_STATES=GOOD_ON)
        self.assertEqual((self.root / "etc/flatcar/update.conf").read_text(),
                         "GROUP=stable\nLOCKSMITHD_REBOOT_WINDOW_START=Sun 04:00\nLOCKSMITHD_REBOOT_WINDOW_LENGTH=1h\n")
        self.assertIn("systemctl unmask locksmithd.service", self.stub_log())
        self.switch({"automatic": False})
        time.sleep(0.01)
        self.install(self.bundle("--mode", "app", "--app", "db"))
        self.assertEqual((self.root / "etc/flatcar/update.conf").read_text(),
                         "GROUP=stable\nSERVER=disabled\nREBOOT_STRATEGY=off\n")
        self.assertIn("systemctl mask update-engine.service", self.stub_log().splitlines())

    def test_warning_only_when_the_units_are_wrong(self):
        self.switch({"automatic": True})
        self.install(self.bundle("--mode", "app"), STUB_UNIT_STATES=states(update_engine_service="masked:inactive"))
        log = self.install_log()
        self.assertIn("WARNING: automatic Flatcar updates are configured on, but the update units are not", log)
        self.assertNotIn("are on, as configured", log)

    def test_off_keeps_its_line(self):
        self.install(self.bundle("--mode", "app"))
        log = self.install_log()
        self.assertIn("[install] no automatic OS update or update-triggered reboot is active", log)
        self.assertNotIn("automatic Flatcar updates are on", log)

    def test_dry_run_lines(self):
        x = self.bundle("--mode", "app")
        self.assertIn("DRY RUN: would disable automatic updates, run lib/update-app.sh",
                      self.install(x, "--dry-run").stdout)
        self.switch({"automatic": True})
        time.sleep(0.01)
        x = self.bundle("--mode", "app")
        r = self.install(x, "--dry-run")
        self.assertIn("DRY RUN: would hold locksmithd, leave automatic Flatcar updates on, run lib/update-app.sh",
                      r.stdout)
        self.assertEqual(self.stub_log(), "")

    # -- 3.4 -----------------------------------------------------------------

    def test_locksmithd_is_held_during_the_install(self):
        self.switch({"automatic": True})
        self.install(self.bundle("--mode", "app"), STUB_UNIT_STATES=GOOD_ON)
        log = self.stub_log().splitlines()
        stop = log.index("systemctl stop locksmithd.service")
        start = log.index("systemctl start locksmithd.service")
        first_load = next(i for i, l in enumerate(log) if l.startswith("docker load"))
        up = next(i for i, l in enumerate(log) if l.startswith("docker-compose") and " up -d " in l)
        self.assertLess(stop, first_load)
        self.assertLess(up, start)
        # Started once, at the very end, and not by the policy script before that.
        self.assertEqual([l for l in log if "locksmithd" in l and ("start" in l or "restart" in l)],
                         ["systemctl start locksmithd.service"])
        self.assertIn("locksmithd started again", self.install_log())

    def test_locksmithd_comes_back_after_a_failed_install(self):
        self.switch({"automatic": True})
        self.os_release("1.0.0")
        r = self.install(self.bundle("--mode", "os"), check=False, STUB_UNIT_STATES=GOOD_ON, STUB_FLATCAR_UPDATE_RC=1)
        self.assertEqual(r.returncode, 1)
        log = self.stub_log().splitlines()
        update = next(i for i, l in enumerate(log) if l.startswith("flatcar-update"))
        self.assertGreater(log.index("systemctl start locksmithd.service"), update)
        self.assertNotIn("systemctl reboot", log)

    def test_os_update_reboots_without_starting_locksmithd(self):
        self.switch({"automatic": True})
        self.os_release("1.0.0")
        self.install(self.bundle("--mode", "os"), STUB_UNIT_STATES=GOOD_ON)
        log = self.stub_log()
        self.assertTrue(log.rstrip().endswith("systemctl reboot"))
        self.assertNotIn("systemctl start locksmithd", log)

    def test_off_never_holds_or_starts_locksmithd(self):
        self.install(self.bundle("--mode", "app"))
        log = self.stub_log()
        self.assertNotIn("start locksmithd", log)
        self.assertNotIn("unmask", log)
        self.assertNotIn("locksmithd", self.install_log())

    # -- 3.5 / 3.6 -----------------------------------------------------------

    def test_os_bundle_never_downgrades(self):
        self.switch({"automatic": True})
        self.os_release("9999.1.0")
        r = self.install(self.bundle("--mode", "os"), STUB_UNIT_STATES=GOOD_ON)
        log = self.stub_log()
        self.assertEqual(lines_starting(log, "flatcar-update"), [])
        self.assertNotIn("systemctl reboot", log)
        self.assertIn("Flatcar 9999.1.0 is newer than 9999.0.0; no OS update (automatic updates are on)", r.stdout)
        self.assertIn(" up -d --remove-orphans", log)

    def test_os_bundle_to_a_newer_version(self):
        self.switch({"automatic": True})
        self.os_release("9998.5.0")
        x = self.bundle("--mode", "os")
        self.install(x, STUB_UNIT_STATES=GOOD_ON)
        log = self.stub_log()
        self.assertIn("flatcar-update --to-version 9999.0.0", log)
        self.assertTrue(log.rstrip().endswith("systemctl reboot"))
        # 3.6: update-engine is meant to run; nothing masks it again.
        self.assertEqual(lines_starting(log, "systemctl mask update-engine"), [])
        self.assertEqual(lines_starting(log, "systemctl stop update-engine"), [])

    def test_off_still_installs_an_older_version(self):
        # Without the option flatcar.version is what the node runs, so a lower
        # one is a deliberate step back, as it always was.
        self.os_release("9999.1.0")
        self.install(self.bundle("--mode", "os"))
        log = self.stub_log()
        self.assertIn("flatcar-update --to-version 9999.0.0", log)
        self.assertIn("systemctl mask update-engine", log)


class Watcher(Scratch):
    def setUp(self):
        super().setUp()
        self.deploy = self.tmp / "deploy"
        self.deploy.mkdir()
        self.watch_log = self.tmp / "watch-install.log"

    def tar(self, name, script):
        src = self.tmp / f"src-{name}"
        src.mkdir()
        if script is not None:
            (src / "install.sh").write_text(script)
        with tarfile.open(self.deploy / f"{name}.tar", "w") as t:
            t.add(src, arcname=".")

    def watch(self):
        return subprocess.run(["bash", str(WATCH)], env=self.env(
            DEPLOY_DIR=self.deploy, DELAY=0, POLL_INTERVAL=0, WATCH_ONCE=1, LOG_FILE=self.watch_log, NODE_NAME="n"),
            capture_output=True, text=True, timeout=30)

    def test_approved_bundle_runs_once(self):
        ran = self.tmp / "ran"
        marker = self.deploy / "b1.tar.installed"
        self.tar("b1", f'[ -e "{marker}" ] && echo marker-was-there >> "{ran}"; echo run >> "{ran}"\n')
        (self.deploy / "b1.tar.approved").touch()
        self.watch()
        self.watch()
        self.assertEqual(ran.read_text(), "marker-was-there\nrun\n")
        self.assertIn("installed", marker.read_text())
        self.assertIn("[watch-install] installation of 'b1.tar' SUCCEEDED", self.watch_log.read_text())

    def test_unapproved_bundle_waits(self):
        self.tar("b2", "exit 0\n")
        self.watch()
        self.assertFalse((self.deploy / "b2.tar.installed").exists())

    def test_bundle_without_install_sh(self):
        self.tar("b3", None)
        (self.deploy / "b3.tar.approved").touch()
        self.watch()
        self.assertIn("FAILED: no install.sh", (self.deploy / "b3.tar.installed").read_text())

    def test_failing_install(self):
        self.tar("b4", "exit 7\n")
        (self.deploy / "b4.tar.approved").touch()
        self.watch()
        self.assertIn("FAILED: install.sh exited 7", (self.deploy / "b4.tar.installed").read_text())

    def test_pruning_keeps_three(self):
        # Their archives are still there (not yet cleared away), so only the cap applies.
        work = self.deploy / "work"
        for i in range(5):
            d = work / f"old{i}"
            d.mkdir(parents=True)
            os.utime(d, (1000 + i, 1000 + i))
            (self.deploy / f"old{i}.tar").write_text("")
        self.watch()
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["old2", "old3", "old4"])

    def test_extraction_goes_with_its_archive(self):
        work = self.deploy / "work"
        (work / "gone").mkdir(parents=True)
        (work / "gone/install.sh").write_text("big\n")
        (work / "kept").mkdir()
        (self.deploy / "kept.tar").write_text("")
        self.watch()
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["kept"])
        self.assertIn("cleaned up 1 extracted bundle(s) from", self.watch_log.read_text())

    def test_installed_bundle_is_cleared_once_its_archive_is(self):
        self.tar("b5", "exit 0\n")
        (self.deploy / "b5.tar.approved").touch()
        self.watch()
        self.assertTrue((self.deploy / "work/b5").is_dir())        # kept while the archive is there
        for f in ("b5.tar", "b5.tar.approved", "b5.tar.installed"):  # what the intake's janitor removes
            (self.deploy / f).unlink()
        self.watch()
        self.assertFalse((self.deploy / "work/b5").exists())

    def test_no_network_logging(self):
        self.assertNotIn("nc ", WATCH.read_text())
        self.assertNotIn("/dev/udp", WATCH.read_text())


class Health(Scratch):
    def check(self, ps, active=0):
        root = self.tmp / "root"
        (root / "opt/compose").mkdir(parents=True, exist_ok=True)
        (root / "opt/compose/compose.yml").write_text("name: x\n")
        return subprocess.run(["bash", str(HEALTH)], env=self.env(
            ROOT=root, DOCKER_COMPOSE=self.tmp / "dc", STUB_PS=ps, STUB_ACTIVE=active),
            capture_output=True, text=True)

    def setUp(self):
        super().setUp()
        dc = self.tmp / "dc"
        dc.write_text((STUBS / "docker-compose").read_text())
        dc.chmod(0o755)

    def test_all_running(self):
        r = self.check("web\\trunning\\t0\\ninit\\texited\\t0\\n")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_exited_container_fails(self):
        r = self.check("web\\trunning\\t0\\ndb\\texited\\t1\\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL db exited with code 1", r.stdout)

    def test_restarting_container_fails(self):
        r = self.check("web\\trestarting\\t1\\n")
        self.assertIn("FAIL web (restarting)", r.stdout)

    def test_inactive_unit_fails(self):
        r = self.check("web\\trunning\\t0\\n", active=3)
        self.assertIn("FAIL compose-stack.service is not active", r.stdout)
