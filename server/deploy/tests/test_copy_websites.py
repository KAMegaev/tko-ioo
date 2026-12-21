import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

MODULE = Path(__file__).resolve().parents[1] / "copy-websites.py"
spec = importlib.util.spec_from_file_location("copy_websites", MODULE)
copy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(copy)


class CopyTests(unittest.TestCase):
    def bundle(self, dangerous=None):
        metadata = {"architecture": "x86_64", "node": "v22.test", "services": {},
                    "renewal": {}, "nginx_files": ["/etc/nginx/conf.d/ioo.conf"]}
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, content in {
                "migration-metadata.json": json.dumps(metadata).encode(),
                "etc/tko-ioo.env": b"OPENAI_API_KEY=fixture-secret-do-not-print\n",
                "etc/letsencrypt/archive/ioo.megaev.ru/fullchain1.pem": b"fixture-certificate",
            }.items():
                item = tarfile.TarInfo(name)
                item.size = len(content)
                item.mode = 0o600
                archive.addfile(item, io.BytesIO(content))
            link = tarfile.TarInfo("etc/letsencrypt/live/ioo.megaev.ru/fullchain.pem")
            link.type = tarfile.SYMTYPE
            link.linkname = "../../archive/ioo.megaev.ru/fullchain1.pem"
            archive.addfile(link)
            if dangerous == "traversal":
                item = tarfile.TarInfo("../../escaped")
                item.size = 6
                archive.addfile(item, io.BytesIO(b"unsafe"))
            elif dangerous == "symlink":
                item = tarfile.TarInfo("outside-link")
                item.type = tarfile.SYMTYPE
                item.linkname = "/etc/passwd"
                archive.addfile(item)
        return output.getvalue()

    def run_import(self, payload, bad_digest=False):
        temporary = tempfile.TemporaryDirectory(prefix="tko-copy-test-")
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        digest = "0" * 64 if bad_digest else hashlib.sha256(payload).hexdigest()
        program = copy.IMPORT.replace("/root/megaev-import.XXXXXX", str(base / "megaev-import.XXXXXX"))
        program = program.replace('test "$(id -u)" = 0', ":")
        program = program.replace("__DIGEST__", digest)
        result = subprocess.run(["bash", "-c", program], input=payload, capture_output=True)
        stage = next(base.glob("megaev-import.*"))
        return result, stage, base

    def test_staging_keeps_keys_private_and_preserves_certificate_links(self):
        result, stage, _ = self.run_import(self.bundle())
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o700)
        key = stage / "files/etc/tko-ioo.env"
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
        self.assertIn(b"fixture-secret", key.read_bytes())
        cert = stage / "files/etc/letsencrypt/live/ioo.megaev.ru/fullchain.pem"
        self.assertTrue(cert.is_symlink())
        self.assertEqual(cert.read_bytes(), b"fixture-certificate")
        self.assertFalse((stage / "payload.tar.gz").exists())
        self.assertNotIn(b"fixture-secret", result.stdout + result.stderr)

    def test_bad_checksum_does_not_extract_settings(self):
        result, stage, _ = self.run_import(self.bundle(), bad_digest=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((stage / "files").exists())
        self.assertNotIn(b"fixture-secret", result.stdout + result.stderr)

    def test_traversal_is_rejected(self):
        result, _, base = self.run_import(self.bundle("traversal"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((base / "escaped").exists())
        self.assertNotIn(b"fixture-secret", result.stdout + result.stderr)

    def test_absolute_symlink_is_rejected(self):
        result, stage, _ = self.run_import(self.bundle("symlink"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((stage / "files/outside-link").exists())
        self.assertNotIn(b"fixture-secret", result.stdout + result.stderr)

    def test_export_shell_parses_and_private_root_gate_stays_in_production(self):
        for program in [copy.EXPORT, copy.IMPORT]:
            result = subprocess.run(["bash", "-n"], input=program.encode(), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertIn('test "$(id -u)" = 0', program)

    def test_existing_keys_and_strict_host_checking_are_used(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            (home / ".ssh").mkdir()
            for name in ["training-bot-firstvds-ed25519", "training-bot-known_hosts"]:
                (home / ".ssh" / name).write_text("fixture")
            helper = home / "Parallels/Gateway Administration"
            helper.mkdir(parents=True)
            (helper / "manage.py").write_text(
                'SERVER=["ssh","-i","/fixture/key","root@45.32.102.241"]\n'
                'GATEWAY=["ssh","gateway"]\n')
            old_path = sys.path.copy()
            old_module = sys.modules.pop("manage", None)
            try:
                source, target = copy.ssh_commands(home)
                self.assertIn("root@185.200.179.49", source)
                self.assertEqual(target[-1], "root@45.32.102.241")
                self.assertIn("StrictHostKeyChecking=yes", source)
                self.assertIn("StrictHostKeyChecking=yes", target)
                self.assertTrue(any(value.startswith("ProxyCommand=") for value in target))
                sys.modules["manage"].SERVER[-1] = "root@wrong.example"
                with self.assertRaises(SystemExit):
                    copy.ssh_commands(home)
            finally:
                sys.path[:] = old_path
                sys.modules.pop("manage", None)
                if old_module is not None:
                    sys.modules["manage"] = old_module


if __name__ == "__main__":
    unittest.main()
