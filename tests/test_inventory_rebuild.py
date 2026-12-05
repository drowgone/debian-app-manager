"""Regression tests without touching system package managers or user files."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from core import autostart, desktop_parser, launcher, scanner, updater


class InventoryRegressionTests(unittest.TestCase):
    def test_multiarch_owner_keeps_architecture(self):
        with patch.object(scanner.subprocess, "run", return_value=MagicMock(stdout="app:amd64: /usr/share/applications/app.desktop\n")):
            self.assertEqual(scanner.get_dpkg_owners(["/usr/share/applications/app.desktop"]),
                             {"/usr/share/applications/app.desktop": "app:amd64"})

    def test_source_identity_and_appimage_spaces(self):
        self.assertEqual(scanner._detect_source("/x.desktop", '"/home/user/My App.AppImage" %U', set(), {}, None),
                         ("appimage", "/home/user/My App.AppImage"))
        paths = ["/usr/share/applications/a.desktop", "/var/lib/snapd/desktop/applications/foo_app.desktop"]
        entries = {paths[0]: {"Name": "A", "Exec": "a"}, paths[1]: {"Name": "B", "Exec": "b"}}
        with patch.object(scanner, "find_desktop_files", return_value=paths), \
             patch.object(scanner, "parse_desktop_entry", side_effect=entries.get), \
             patch.object(scanner, "get_snap_apps", return_value=[{"name": "foo"}]), \
             patch.object(scanner, "get_flatpak_apps", return_value=[]), \
             patch.object(scanner, "get_dpkg_owners", return_value={paths[0]: "foo"}), \
             patch.object(scanner, "get_essential_packages", return_value=set()), \
             patch.object(scanner, "_get_apt_metadata", return_value={}):
            self.assertEqual({(a.source, a.identifier) for a in scanner.build_app_list()},
                             {("apt", "foo"), ("snap", "foo")})

    def test_xdg_override_and_nested_id(self):
        with tempfile.TemporaryDirectory() as root:
            user, system = Path(root, "user"), Path(root, "system")
            user.mkdir(); system.mkdir()
            (user / "foo-bar.desktop").write_text("[Desktop Entry]\nHidden=true\n")
            (system / "foo").mkdir()
            (system / "foo" / "bar.desktop").write_text("[Desktop Entry]\nName=System\n")
            self.assertEqual(desktop_parser.find_desktop_files([str(user), str(system)]), [str(user / "foo-bar.desktop")])

    def test_no_shell_exec_even_for_metacharacters(self):
        app = scanner.App(name="Example", source="manual", identifier="x", desktop_path="", icon="", exec_line='program "hello world" ; touch /tmp/sentinel %F')
        with patch.object(launcher.subprocess, "Popen") as run:
            self.assertTrue(launcher.launch_app(app)[0])
        self.assertEqual(run.call_args.args[0], ["program", "hello world", ";", "touch", "/tmp/sentinel"])
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_updates_expose_timeout_and_avoid_per_package_calls(self):
        with patch.object(updater.subprocess, "run", side_effect=subprocess.TimeoutExpired("apt", 15)):
            self.assertEqual(updater.check_apt_updates().status, "timeout")
        with patch.object(updater.subprocess, "run", return_value=MagicMock(returncode=0, stdout="foo/stable 2 amd64 [upgradable from: 1]\n")) as run:
            result = updater.check_apt_updates()
            self.assertEqual(result.updates, {"foo": "2"})
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0], ["apt-cache", "show", "--", "foo=2"])
            self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_autostart_override_preserves_keys_and_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as root:
            user, system = Path(root, "user"), Path(root, "system")
            user.mkdir(); system.mkdir()
            (system / "a.desktop").write_text("[Desktop Entry]\nName=A\nExec=a\nOnlyShowIn=GNOME;\n")
            with patch.object(autostart, "USER_AUTOSTART_DIR", str(user)), patch.object(autostart, "SYSTEM_AUTOSTART_DIR", str(system)):
                autostart._write_override_file("a.desktop", True)
                content = (user / "a.desktop").read_text()
                self.assertIn("OnlyShowIn=GNOME;", content)
                self.assertIn("Hidden=true", content)
                target = Path(root, "target"); target.write_text("safe")
                (user / "b.desktop").symlink_to(target)
                (system / "b.desktop").write_text("[Desktop Entry]\nName=B\n")
                with self.assertRaises(OSError):
                    autostart._write_override_file("b.desktop", True)
                self.assertEqual(target.read_text(), "safe")
                with self.assertRaises(ValueError):
                    autostart._write_override_file("../escape.desktop", True)

    def test_manual_metadata_is_unknown(self):
        self.assertEqual(scanner._get_manual_metadata("/any/path"), ("", "", ""))


if __name__ == "__main__":
    unittest.main()
