import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_config import fixture

from llm_service_manager.client_env import block, pull_host, update_rc
from llm_service_manager.config import Error


class ClientEnvTests(unittest.TestCase):
    def test_update_source_and_restore_without_overwriting_other_shell_lines(self):
        c = fixture()
        with tempfile.TemporaryDirectory() as directory:
            rc = Path(directory) / ".bashrc"
            rc.write_bytes(b"# existing")
            initial = update_rc(rc, "plan", block(c))
            update_rc(rc, "apply", initial)
            c["settings"]["host"]["value"] = "127.0.0.2"
            c["settings"]["port"]["value"] = 56000
            changed = update_rc(rc, "plan", block(c))
            update_rc(rc, "apply", changed)
            update_rc(rc, "apply", changed)
            actual = subprocess.check_output(
                [
                    "bash",
                    "-c",
                    'source "$1"; echo "$OLLAMA_HOST $STRATA_URL"',
                    "bash",
                    str(rc),
                ],
                text=True,
            )
            self.assertEqual(actual.strip(), "127.0.0.2:56000 http://127.0.0.2:56000")
            self.assertEqual(rc.read_bytes().count(b"# >>> llmsm >>>"), 1)
            with rc.open("ab") as stream:
                stream.write(b"# later\n")
            update_rc(rc, "restore", changed)
            update_rc(rc, "restore", initial)
            self.assertEqual(rc.read_bytes(), b"# existing\n# later\n")

    def test_creation_rollback_and_incomplete_markers(self):
        with tempfile.TemporaryDirectory() as directory:
            rc = Path(directory) / ".bashrc"
            plan = update_rc(rc, "plan", block(fixture()))
            update_rc(rc, "apply", plan)
            update_rc(rc, "restore", plan)
            self.assertFalse(rc.exists())
            rc.write_text("# >>> llmsm >>>\n")
            with self.assertRaises(Error):
                update_rc(rc, "plan", block(fixture()))

    def test_first_pull_only_falls_back_before_managed_ollama(self):
        with patch(
            "llm_service_manager.client_env.is_ollama",
            side_effect=lambda addr: addr == "127.0.0.1:11434",
        ):
            self.assertEqual(pull_host(fixture(), False), "127.0.0.1:11434")
            with self.assertRaises(Error):
                pull_host(fixture(), True)
