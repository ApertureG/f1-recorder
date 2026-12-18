import configparser
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import deploy


class ServiceTests(unittest.TestCase):
    def test_generated_services_and_uninstall(self):
        with tempfile.TemporaryDirectory() as workspace:
            home = Path(workspace) / 'my %u $HOME & "家"'
            config = home / "my private config.json"
            home.mkdir()
            with patch.dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config")), \
                    patch.object(deploy, "run") as commands:
                mac = plistlib.loads(deploy.service_text("macos", config).encode())
                unit = configparser.ConfigParser(interpolation=None)
                unit.read_string(deploy.service_text("linux", config))
                args = shlex.split(unit["Service"]["ExecStart"])
                self.assertTrue(args[0].startswith(":/"))
                self.assertEqual([a.replace("%%", "%") for a in args[1:]], mac["ProgramArguments"][1:])
                self.assertEqual(mac["ProgramArguments"][-3:], ["--config", str(config), "run"])
                self.assertEqual(unit["Install"]["WantedBy"], "default.target")
                self.assertEqual(list(home.iterdir()), [])
                deploy.linux("install", config)
                unit_file = home / ".config/systemd/user/f1-recorder.service"
                self.assertTrue(unit_file.exists())
                self.assertEqual(unit_file.stat().st_mode & 0o777, 0o600)
                commands.assert_called_with("systemctl", "--user", "restart", "f1-recorder.service")
                deploy.linux("uninstall", config)
                self.assertFalse(unit_file.exists())
                with patch.object(deploy.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
                    deploy.macos("install", config)
                plist_file = home / "Library/LaunchAgents/local.f1-recorder.plist"
                self.assertEqual(plistlib.loads(plist_file.read_bytes()), mac)
                with patch.object(deploy.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
                    deploy.macos("uninstall", config)
                self.assertFalse(plist_file.exists())
                self.assertEqual(commands.call_args.args[1], "bootout")

    def test_macos_reinstall_waits_for_bootout_before_bootstrap(self):
        with tempfile.TemporaryDirectory() as workspace:
            home = Path(workspace)
            config = home / "config.json"
            prints = [
                subprocess.CompletedProcess([], 0),  # initial loaded check
                subprocess.CompletedProcess([], 0),  # still unloading after bootout
                subprocess.CompletedProcess([], 1),  # unloaded
            ]
            with patch.dict(os.environ, HOME=str(home)), \
                    patch.object(deploy, "run") as commands, \
                    patch.object(deploy.subprocess, "run", side_effect=prints) as probe, \
                    patch.object(deploy.time, "sleep") as sleep:
                deploy.macos("install", config)
            self.assertEqual(probe.call_count, 3)
            sleep.assert_called_once()
            self.assertEqual([c.args[1] for c in commands.call_args_list], ["bootout", "enable", "bootstrap"])
