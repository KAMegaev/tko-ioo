import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[1] / "setup-websites-mac.py"
spec = importlib.util.spec_from_file_location("setup_websites_mac", MODULE)
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class CoordinatorTests(unittest.TestCase):
    def test_public_checks_use_new_ip_without_changing_dns(self):
        calls = []
        def fetch(args):
            calls.append(args)
            if "acme-challenge" in args[-1]:
                return b"megaev-webroot-ok"
            if args[-1].endswith("/politika-persdan"):
                return b"fixture-policy"
            if args[-1].endswith("/healthz"):
                return b'{"status":"ok"}'
            return b"<!doctype html><title>fixture</title>"
        output = io.StringIO()
        with mock.patch("subprocess.check_output", side_effect=fetch), \
             mock.patch("pathlib.Path.read_bytes", return_value=b"fixture-policy"), \
             mock.patch("pathlib.Path.read_text", return_value="ssh-ed25519 AAAAFIXTURE comment"), \
             contextlib.redirect_stdout(output):
            exec(compile(setup.PUBLIC_CHECK, "public-check", "exec"), {})
        self.assertEqual(len(calls), 8)
        for args in calls:
            self.assertIn("--resolve", args)
            self.assertTrue(args[args.index("--resolve") + 1].endswith((":443:45.32.102.241", ":80:45.32.102.241")))
            self.assertNotIn("--insecure", args)
            self.assertNotIn("-k", args)
        report = json.loads(output.getvalue())
        self.assertTrue(report["old_known_host"].startswith("185.200.179.49 ssh-ed25519 "))

    def test_policy_mismatch_stops_readiness_check(self):
        def fetch(args):
            return b"megaev-webroot-ok" if "acme-challenge" in args[-1] else b"wrong-policy"
        with mock.patch("subprocess.check_output", side_effect=fetch), \
             mock.patch("pathlib.Path.read_bytes", return_value=b"original-policy"):
            with self.assertRaisesRegex(SystemExit, "отличается"):
                exec(compile(setup.PUBLIC_CHECK, "public-check", "exec"), {})

    def test_ai_keys_are_passed_only_in_environment_and_not_printed(self):
        output = io.StringIO()
        with mock.patch("pathlib.Path.read_text", return_value='OPENAI_API_KEY="fixture-secret-not-for-logs"\nOPENAI_MODEL=gpt-4.1-mini\n'), \
             mock.patch("subprocess.run") as run, contextlib.redirect_stdout(output):
            exec(compile(setup.AI_CHECK, "ai-check", "exec"), {})
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["OPENAI_API_KEY"], "fixture-secret-not-for-logs")
            self.assertNotIn("fixture-secret", " ".join(call.args[0]))
        self.assertNotIn("fixture-secret", output.getvalue())


if __name__ == "__main__":
    unittest.main()
