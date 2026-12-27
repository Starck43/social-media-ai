"""No Docker, PostgreSQL, network or developer checkout used in these checks."""

from __future__ import annotations

import hashlib
import io
import json
from base64 import urlsafe_b64decode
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
PROXY_CONTAINER = "9" * 64
PROXY_IMAGE = "sha256:" + "f" * 64
PG = {"db": "c" * 64, "redis": "d" * 64, "volume": PROJECT + "_pgdata", "system": "123456"}
URL = "https://test.example.invalid"


class RoutingTest(TestCase):
    def setUp(self):
        self.cli = SimpleNamespace(state_dir=Path("/unused"), port=18080, public_url=URL)
        self.cmd = Mock(endpoint="unix:///var/run/docker.sock")
        self.instance = installer.Install(self.cli, self.cmd, "e" * 40, "engine")
        self.instance.compose = Mock()
        def compose(state, *args, **kw):
            if args[0] == "ps":
                return PROXY_CONTAINER if args[-1] == "proxy" else CONTAINER
            return None

        self.instance.compose.side_effect = compose
        self.instance.target = Mock(return_value=(PG, {"marker": True, "tables": 151}))
        self.instance.owner_state = Mock(return_value="present")
        self.state = {"project": PROJECT, "image": IMAGE, "proxy_image": PROXY_IMAGE, "target": PG}

        def docker(*args):
            if args[0] == "ps":
                return ""
            tail = args[-2]
            proxy = args[-1] == PROXY_CONTAINER
            if "com.docker.compose.project" in tail:
                return f"{PROJECT} proxy {PROXY_IMAGE}" if proxy else f"{PROJECT} api {IMAGE}"
            if ".State.Health" in tail:
                return "healthy"
            if tail == "{{json .NetworkSettings.Networks}}":
                networks = [PROJECT + "_default"] + ([PROJECT + "_edge"] if proxy else [])
                return json.dumps(dict.fromkeys(networks))
            if tail == "{{json .NetworkSettings.Ports}}":
                return ('{"8080/tcp":[{"HostIp":"127.0.0.1","HostPort":"18080"}]}'
                        if proxy else '{"8000/tcp":null}')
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
        start_order = [step[-1] for step in self.steps() if step[0] == "up"]
        self.assertEqual(start_order, ["api", "proxy"])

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

    def test_exact_forward_initial_marker_is_required(self):
        probe = Mock(return_value={"revisions": [installer.EXPECTED_INITIAL_REVISION], "owners": 1, "accounts": 1})
        self.instance.probe = probe
        self.assertEqual(installer.Install.owner_state(self.instance, PG), "present")
        probe.return_value["revisions"] = ["baseline_0191"]
        with self.assertRaisesRegex(installer.Refusal, "no adoption"):
            installer.Install.owner_state(self.instance, PG)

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
            **self.state, "version": 2, "tag": PROJECT + ":local", "proxy_tag": PROJECT + ":proxy",
            "commit": "e" * 40,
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

    def test_compose_publishes_only_the_two_network_relay(self):
        spec = installer.compose_spec(PROJECT + ":local", PROJECT + ":proxy", 18080, URL)
        self.assertEqual(set(spec["services"]), {"api", "db", "redis", "proxy"})
        self.assertTrue(spec["networks"]["default"]["internal"])
        relay = spec["services"]["proxy"]
        self.assertEqual(relay["ports"], ["127.0.0.1:18080:8080"])
        self.assertEqual(relay["networks"], ["default", "edge"])
        self.assertNotIn("environment", relay)
        for service in ("api", "db", "redis"):
            self.assertNotIn("networks", spec["services"][service])
            self.assertNotIn("ports", spec["services"][service])
        self.assertEqual(spec["services"]["api"]["environment"]["SCHEDULER_ENABLED"], "false")

    def test_private_pii_keys_are_independent_and_exact_saved_config_is_resumed(self):
        spec = installer.compose_spec(PROJECT + ":local", PROJECT + ":proxy", 18080, URL)
        env = spec["services"]["api"]["environment"]
        keys = {urlsafe_b64decode(env[name]) for name in ("CREDENTIALS_KEY", "PII_ENCRYPTION_KEYS", "PII_INDEX_KEY")}
        self.assertEqual({len(key) for key in keys}, {32})
        self.assertEqual(len(keys), 3)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            instance = installer.Install(
                SimpleNamespace(state_dir=root, port=18080, public_url=URL), self.cmd, "e" * 40, "engine"
            )
            signature = installer.put_json(instance.config, spec)
            state = {
                **self.state, "version": 2, "tag": PROJECT + ":local", "proxy_tag": PROJECT + ":proxy",
                "commit": "e" * 40, "engine": "engine", "endpoint": self.cmd.endpoint,
                "url": URL, "port": 18080, "complete": False, "config": signature,
            }
            installer.put_json(instance.journal, state)
            before = instance.config.read_bytes()
            self.assertEqual(instance.resume(), state)
            self.assertEqual(instance.config.read_bytes(), before)
            for key in ("PII_ENCRYPTION_KEYS", "PII_INDEX_KEY"):
                self.assertNotIn(env[key], instance.journal.read_text())

    def test_compose_zero_exit_does_not_accept_a_nonhealthy_http_container(self):
        original = self.cmd.docker.side_effect
        for container, service, status in (
            (CONTAINER, "api", "starting"),
            (PROXY_CONTAINER, "proxy", "unhealthy"),
            (PROXY_CONTAINER, "proxy", "missing"),
        ):
            with self.subTest(service=service, status=status):
                def docker(*args):
                    if args[-1] == container and ".State.Health" in args[-2]:
                        return status
                    return original(*args)

                self.cmd.docker.side_effect = docker
                self.instance.compose.reset_mock()
                with patch.object(installer.http.client, "HTTPConnection") as conn:
                    with self.assertRaisesRegex(installer.Refusal, f"The {service} container did not become healthy"):
                        self.instance.apply(self.state)
                    conn.assert_not_called()
                self.assertNotIn("complete", self.state)
                starts = [call for call in self.instance.compose.call_args_list if call.args[1] == "up"]
                self.assertEqual([call.args[-1] for call in starts], ["api"] if service == "api" else ["api", "proxy"])
                for call in starts:
                    self.assertIn(str(installer.HEALTH_WAIT_SECONDS), call.args)
                    self.assertEqual(call.kwargs["timeout"], installer.COMPOSE_PROCESS_TIMEOUT_SECONDS)

    def test_local_healthchecks_are_bounded_and_ignore_ambient_proxy_settings(self):
        spec = installer.compose_spec(PROJECT + ":local", PROJECT + ":proxy", 18080, URL)
        api = spec["services"]["api"]["healthcheck"]["test"]
        relay = spec["services"]["proxy"]["healthcheck"]["test"]
        self.assertIn("HTTPConnection('127.0.0.1', 8000, timeout=3)", api[-1])
        self.assertIn("status != 200", api[-1])
        self.assertEqual(relay[2:6], ["-Y", "off", "-T", "3"])
        self.assertEqual(relay[-1], "http://127.0.0.1:8080/readyz")

    def test_proxy_missing_loopback_binding_refuses_before_any_host_request(self):
        original = self.cmd.docker.side_effect

        def docker(*args):
            if args[-2:-1] == ("{{json .NetworkSettings.Ports}}",) and args[-1] == PROXY_CONTAINER:
                return '{"8080/tcp":null}'
            return original(*args)

        self.cmd.docker.side_effect = docker
        with patch.object(installer.http.client, "HTTPConnection") as conn:
            with self.assertRaisesRegex(installer.Refusal, "effective port bindings"):
                self.instance.apply(self.state)
            conn.assert_not_called()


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
            root = Path(directory).resolve() / "checkout"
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
