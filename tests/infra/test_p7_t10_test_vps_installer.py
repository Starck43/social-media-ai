"""No Docker, PostgreSQL, network or developer checkout used in these checks."""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts.ops import install_test_vps as installer

PROJECT = "social-ai-test-0123456789abcdef"
IMAGE = "sha256:" + "a" * 64
CONTAINER = "b" * 64
PG = {"db": "c" * 64, "redis": "d" * 64, "volume": PROJECT + "_pgdata", "system": "123456"}
URL = "https://test.example.invalid"


class RoutingTest(TestCase):
    def setUp(self):
        self.cli = SimpleNamespace(state_dir=Path("/unused"), port=18080, public_url=URL)
        self.cmd = Mock(endpoint="unix:///var/run/docker.sock")
        self.instance = installer.Install(self.cli, self.cmd, "e" * 40, "engine")
        self.instance.compose = Mock()
        self.instance.compose.side_effect = lambda state, *args, **kw: CONTAINER if args[0] == "ps" else None
        self.instance.target = Mock(return_value=(PG, {"marker": True, "tables": 151}))
        self.instance.owner_state = Mock(return_value="present")
        self.state = {"project": PROJECT, "image": IMAGE, "target": PG}

        def docker(*args):
            if args[0] == "ps":
                return ""
            tail = args[-2]
            if tail == "{{.Image}}":
                return IMAGE
            if tail == "{{json .NetworkSettings.Ports}}":
                return '{"8000/tcp":[{"HostIp":"127.0.0.1","HostPort":"18080"}]}'
            raise AssertionError(args)

        self.cmd.docker.side_effect = docker

    def steps(self):
        return [call.args[1:] for call in self.instance.compose.call_args_list]

    def apply_with_fake_ready(self):
        with patch.object(installer, "put_json"), patch.object(installer.http.client, "HTTPConnection") as connection:
            connection.return_value.getresponse.return_value.status = 200
            self.instance.apply(self.state)

    def test_fresh_initial_then_one_owner_and_api(self):
        self.instance.target.side_effect = [
            (PG, {"marker": False, "tables": 0}),
            (PG, {"marker": True, "tables": 151}),
            (PG, {"marker": True, "tables": 151}),
        ]
        self.instance.owner_state.side_effect = ["empty", "present"]
        self.apply_with_fake_ready()
        self.assertIn(("run", "--rm", "--no-deps", "-T", "api", *installer.INITIAL), self.steps())
        owner = ("run", "--rm", "--no-deps", "api", "python", "-m", "scripts.setup.first_install")
        self.assertEqual(self.steps().count(owner), 1)
        self.assertTrue(self.state["complete"])

    def test_resume_after_schema_commit_skips_initial(self):
        self.instance.owner_state.side_effect = ["empty", "present"]
        self.apply_with_fake_ready()
        self.assertFalse(any("alembic" in step for step in self.steps()))
        self.assertEqual(sum("scripts.setup.first_install" in step for step in self.steps()), 1)

    def test_resume_after_owner_commit_never_repeats_owner_or_initial(self):
        self.apply_with_fake_ready()
        self.assertFalse(any(step[0] == "run" for step in self.steps()))

    def test_live_oneoff_refuses_before_second_owner_or_migration(self):
        self.cmd.docker.side_effect = None
        self.cmd.docker.return_value = "True\n"
        with self.assertRaisesRegex(installer.Refusal, "previous one-off"):
            self.instance.apply(self.state)
        self.instance.target.assert_not_called()
        self.assertEqual(self.steps(), [])

    def test_no_marker_on_nonempty_db_refuses_before_migration(self):
        self.instance.target.return_value = (PG, {"marker": False, "tables": 1})
        with self.assertRaisesRegex(installer.Refusal, "Non-empty database"):
            self.instance.apply(self.state)
        self.assertEqual(self.steps(), [])

    def test_unknown_or_historical_marker_refuses(self):
        self.instance.owner_state = installer.Install.owner_state.__get__(self.instance)
        self.instance.probe = Mock(return_value={"revisions": ["0191"], "owners": 1, "accounts": 1})
        with self.assertRaisesRegex(installer.Refusal, "no adoption"):
            self.instance.apply(self.state)
        self.assertEqual(self.steps(), [])

    def test_resume_refuses_drift_in_record_config_digest_or_target(self):
        self.instance.cli.resume = True
        config = b"synthetic"
        state = {
            **self.state, "version": 1, "tag": PROJECT + ":local", "commit": "e" * 40,
            "engine": "engine", "endpoint": self.cmd.endpoint, "url": URL, "port": 18080,
            "complete": False, "config": hashlib.sha256(config).hexdigest(),
        }
        for key, value in [
            ("engine", "other"), ("commit", "changed"), ("target", None), ("port", 18081),
            ("endpoint", "changed"), ("complete", True), ("config", "changed"), ("url", "changed"),
        ]:
            with self.subTest(key=key), patch.object(installer, "private"), \
                    patch.object(Path, "read_text", return_value=json.dumps({**state, key: value})), \
                    patch.object(Path, "read_bytes", return_value=config):
                with self.assertRaises(installer.Refusal):
                    self.instance.resume()
        self.instance.compose.side_effect = None
        self.instance.compose.side_effect = [PG["db"], PG["redis"]]
        self.cmd.docker.side_effect = [
            f"{PROJECT} db healthy", f"{PROJECT} redis healthy",
            json.dumps([{"Type": "volume", "Name": PG["volume"], "Destination": "/var/lib/postgresql/data"}]),
        ]
        self.instance.probe = Mock(return_value={"db": "test_install", "major": 16, "system": "9876"})
        with self.assertRaisesRegex(installer.Refusal, "target changed"):
            installer.Install.target(self.instance, self.state)

    def test_dry_run_never_writes_directories_or_checks_runtime_boot(self):
        commands = Mock()
        commands.head.return_value = "e" * 40
        commands.engine.return_value = "engine"
        with patch.object(installer, "Commands", return_value=commands), patch.object(Path, "mkdir") as mkdir, \
                patch.object(installer, "Install") as install, redirect_stdout(io.StringIO()):
            self.assertEqual(installer.main(["--public-url", URL, "--dry-run"]), 0)
        mkdir.assert_not_called()
        install.assert_not_called()
        commands.docker.assert_not_called()

    def test_compose_has_only_loopback_http_and_no_runtime_or_db_ports(self):
        spec = installer.compose_spec(PROJECT + ":local", 18080, URL)
        self.assertEqual(set(spec["services"]), {"api", "db", "redis"})
        self.assertTrue(spec["networks"]["default"]["internal"])
        self.assertEqual(spec["services"]["api"]["ports"], ["127.0.0.1:18080:8000"])
        self.assertEqual(spec["services"]["api"]["environment"]["SCHEDULER_ENABLED"], "false")
        self.assertNotIn("ports", spec["services"]["db"])
        self.assertNotIn("ports", spec["services"]["redis"])


class BuildCertificateTest(TestCase):
    def test_absent_ca_leaves_public_pkgs_route_unchanged(self):
        self.assertIsNone(installer.trusted_build_ca(None))
        command = object.__new__(installer.Commands)
        command.env = {}
        command.docker = Mock()
        command.image = Mock(return_value=IMAGE)
        with patch.object(installer.subprocess, "run"):
            self.assertEqual(command.build("e" * 40, PROJECT + ":local", None), IMAGE)
        self.assertNotIn("--secret", command.docker.call_args.args)

    def test_ca_is_a_build_secret_only(self):
        command = object.__new__(installer.Commands)
        command.env = {}
        command.docker = Mock()
        command.image = Mock(return_value=IMAGE)
        ca = Path("/outside/trusted.pem")
        with patch.object(installer.subprocess, "run"):
            self.assertEqual(command.build("e" * 40, PROJECT + ":local", ca), IMAGE)
        args = command.docker.call_args.args
        self.assertEqual(args[args.index("--secret") + 1], "id=test_vps_build_ca,src=/outside/trusted.pem")
        self.assertNotIn("--build-arg", args)

    def test_rejects_inside_checkout_or_noncertificate_entries(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "checkout"
            root.mkdir()
            inside = root / "certificate.pem"
            inside.write_text("synthetic")
            outside = Path(directory) / "bundle.pem"
            outside.write_text("-----BEGIN PRIVATE KEY-----\ninvalid\n-----END PRIVATE KEY-----\n")
            with patch.object(installer, "ROOT", root):
                with self.assertRaisesRegex(installer.Refusal, "outside the checkout"):
                    installer.trusted_build_ca(inside)
                with self.assertRaisesRegex(installer.Refusal, "certificates only"):
                    installer.trusted_build_ca(outside)
