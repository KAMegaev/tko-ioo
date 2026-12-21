import contextlib
import importlib.util
import io
import json
from pathlib import Path
import platform
import stat
import subprocess
import tempfile
import unittest

MODULE = Path(__file__).resolve().parents[1] / "install-websites.py"
spec = importlib.util.spec_from_file_location("install_websites", MODULE)
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)


class Runner:
    def __init__(self, occupied=False):
        self.calls = []
        self.occupied = occupied
        self.tls_failures = 0

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == "getent":
            return subprocess.CompletedProcess(args, 2, stdout="", stderr="")
        if args[0] == "ss":
            return subprocess.CompletedProcess(args, 0, stdout=":443" if self.occupied else "", stderr="")
        if args[0] == "curl":
            if self.tls_failures:
                self.tls_failures -= 1
                return subprocess.CompletedProcess(args, 60, stdout=b"", stderr=b"certificate not ready")
            url = args[-1]
            if url.endswith("/politika-persdan"):
                body = b"fixture-policy"
            elif url.endswith("runtime-config.js"):
                body = b'globalThis.TKO_RUNTIME=Object.freeze({"serverMode":true});'
            elif url.endswith("/api/config"):
                body = b'{"aiReady":true,"processing":"local"}'
            else:
                body = b'{"status":"ok"}'
            return subprocess.CompletedProcess(args, 0, stdout=body, stderr=b"")
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")


class InstallTests(unittest.TestCase):
    def fixture(self, occupied=False):
        temporary = tempfile.TemporaryDirectory(prefix="megaev-install-test-")
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        stage, root = base / "stage", base / "target"
        files = stage / "files"
        files.mkdir(parents=True); root.mkdir()

        def put(relative, contents, mode=0o600):
            path = files / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
            path.chmod(mode)

        services = {}
        for name, (user, working, port, host) in install.SERVICES.items():
            services[name] = {"User": user, "Group": user, "WorkingDirectory": working, "DropInPaths": ""}
            put(f"etc/systemd/system/{name}.service", f"[Service]\nUser={user}\nGroup={user}\nWorkingDirectory={working}\nEnvironmentFile=/etc/{name}.env\nExecStart=/opt/tko-node/bin/node server/index.js\n", 0o644)
            put(f"etc/{name}.env", f"OPENAI_API_KEY=fixture-secret-not-for-logs\nPUBLIC_ORIGIN=https://{host}\nPORT={port}\n")
            put(f"opt/{name}/index.html", "<!doctype html>fixture", 0o644)
            put(f"opt/{name}/server/index.js", "fixture-js", 0o644)
            put(f"opt/{name}/.git/config", "fixture-git", 0o600)
            put(f"var/lib/{name}/state.json", '{"count":17}')
        put("opt/tko-node/bin/node", "fixture-node", 0o755)
        put("var/www/megaev.ru/politika-persdan.html", "fixture-policy", 0o644)
        put("home/tko-deploy/.ssh/authorized_keys", "restrict,command=fixture ssh-ed25519 fixture-public")
        put("var/lib/mno-deploy/.ssh/authorized_keys", "restrict,command=fixture ssh-ed25519 fixture-public")
        for name in ("tko-ioo-deploy", "mno-deploy"):
            put("usr/local/sbin/" + name, "#!/bin/bash\nexit 0\n", 0o755)
            put("etc/sudoers.d/" + name, "fixture sudoers\n", 0o440)
        for host in install.HOSTS:
            for kind in ("fullchain", "privkey"):
                put(f"etc/letsencrypt/archive/{host}/{kind}1.pem", "fixture-key-material")
                link = files / f"etc/letsencrypt/live/{host}/{kind}.pem"
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(f"../../archive/{host}/{kind}1.pem")
            put(f"etc/letsencrypt/renewal/{host}.conf", "authenticator = webroot\n")
        put("etc/letsencrypt/accounts/selected/private_key.json", "fixture-acme-private")
        metadata = {"architecture": platform.machine(), "services": services,
                    "renewal": {host: {"authenticator": "webroot", "webroot_path": "/var/www/letsencrypt,"} for host in install.HOSTS}}
        put("migration-metadata.json", json.dumps(metadata))
        # The actual data-filter extraction leaves directories at umask 0077.
        for directory in files.rglob("*"):
            if directory.is_dir():
                directory.chmod(0o700)
        untouched = ["etc/wireguard/wg-parallels.conf", "usr/local/sbin/parallels-wireguard-firewall",
                     "etc/ssh/ssh_host_ed25519_key", "root/.ssh/authorized_keys"]
        for relative in untouched:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("existing-vpn-or-ssh")
        runner = Runner(occupied)
        instance = install.Installer(stage, root=root, runner=runner, sleep=lambda _: None)
        return instance, root, runner, untouched

    def test_install_preserves_vpn_ssh_keys_and_usage_and_keeps_env_private(self):
        instance, root, runner, untouched = self.fixture()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            instance.install()
        self.assertEqual(json.loads(instance.marker.read_text())["status"], "ready")
        for name in install.SERVICES:
            self.assertEqual(json.loads((root / f"var/lib/{name}/state.json").read_text())["count"], 17)
        self.assertEqual(stat.S_IMODE((root / "etc/tko-ioo.env").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((root / "etc/tko-mno.env").stat().st_mode), 0o640)
        for directory in ("opt/tko-node/bin", "opt/tko-ioo/server", "opt/tko-mno/server"):
            self.assertEqual(stat.S_IMODE((root / directory).stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((root / "opt/tko-ioo/.git").stat().st_mode), 0o700)
        for directory in ("var/www/letsencrypt", "var/www/letsencrypt/.well-known", "var/www/letsencrypt/.well-known/acme-challenge"):
            self.assertEqual(stat.S_IMODE((root / directory).stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((root / "var/www/letsencrypt/.well-known/acme-challenge/megaev-migration-check").stat().st_mode), 0o644)
        for path in untouched:
            self.assertEqual((root / path).read_text(), "existing-vpn-or-ssh")
        for host in install.HOSTS:
            self.assertEqual((root / f"etc/letsencrypt/live/{host}/privkey.pem").read_text(), "fixture-key-material")
        apt = [kwargs for args, kwargs in runner.calls if args[0] == "apt-get"]
        self.assertTrue(all(options["env"]["NEEDRESTART_MODE"] == "l" for options in apt))
        systemd = [args for args, _ in runner.calls if args[0] == "systemctl"]
        self.assertFalse(any("ssh" in " ".join(args) or "wg-quick" in " ".join(args) or "wstunnel" in " ".join(args) for args in systemd))
        self.assertNotIn("fixture-secret", output.getvalue())
        self.assertNotIn("fixture-key-material", output.getvalue())

    def test_occupied_ports_stop_before_installation(self):
        instance, _, runner, _ = self.fixture(occupied=True)
        with self.assertRaisesRegex(RuntimeError, "Порты сайтов заняты"):
            instance.install()
        self.assertFalse(instance.marker.exists())
        self.assertFalse(any(args[0] == "apt-get" for args, _ in runner.calls))

    def test_existing_files_are_not_overwritten(self):
        instance, root, _, _ = self.fixture()
        env = root / "etc/tko-ioo.env"
        env.parent.mkdir(parents=True, exist_ok=True)
        env.write_text("keep-target-env")
        with self.assertRaisesRegex(RuntimeError, "Существующий путь"):
            instance.install()
        self.assertEqual(env.read_text(), "keep-target-env")
        self.assertFalse(instance.marker.exists())

    def test_successful_install_is_not_replayed_on_rerun(self):
        instance, root, runner, _ = self.fixture()
        with contextlib.redirect_stdout(io.StringIO()):
            instance.install()
            (root / "etc/tko-ioo.env").write_text("operator-edited-env")
            runner.calls.clear()
            instance.install()
        self.assertEqual((root / "etc/tko-ioo.env").read_text(), "operator-edited-env")
        self.assertTrue(all(args[0] == "curl" for args, _ in runner.calls))

    def test_other_acme_accounts_survive_and_colliding_account_is_rejected(self):
        instance, root, _, _ = self.fixture()
        other = root / "etc/letsencrypt/accounts/other/private_key.json"
        other.parent.mkdir(parents=True)
        other.write_text("keep-other-account")
        instance.copy_accounts()
        self.assertEqual(other.read_text(), "keep-other-account")
        selected = root / "etc/letsencrypt/accounts/selected/private_key.json"
        selected.write_text("modified-target-account")
        with self.assertRaisesRegex(RuntimeError, "другими данными"):
            instance.copy_accounts()
        self.assertEqual(selected.read_text(), "modified-target-account")

    def test_missing_policy_does_not_start_installation(self):
        instance, _, runner, _ = self.fixture()
        (instance.files / "var/www/megaev.ru/politika-persdan.html").unlink()
        with self.assertRaisesRegex(RuntimeError, "страница политики"):
            instance.install()
        self.assertEqual(runner.calls, [])

    def test_delayed_nginx_reload_is_retried_with_tls_verification(self):
        instance, _, runner, _ = self.fixture()
        runner.tls_failures = 1
        with contextlib.redirect_stdout(io.StringIO()):
            instance.install()
        self.assertEqual(json.loads(instance.marker.read_text())["status"], "ready")
        curls = [args for args, _ in runner.calls if args[0] == "curl"]
        self.assertGreaterEqual(len(curls), 6)
        self.assertTrue(all("--insecure" not in args and "-k" not in args for args in curls))

    def test_persistent_tls_failure_does_not_mark_target_ready(self):
        instance, root, runner, untouched = self.fixture()
        runner.tls_failures = 99
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "HTTPS не прошёл"):
                instance.install()
        self.assertEqual(json.loads(instance.marker.read_text())["status"], "failed")
        for path in untouched:
            self.assertEqual((root / path).read_text(), "existing-vpn-or-ssh")


if __name__ == "__main__":
    unittest.main()
