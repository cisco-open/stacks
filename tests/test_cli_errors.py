import os
import subprocess
import sys
from unittest import mock

from click.testing import CliRunner

from stacks.cmd import base, preflight
from stacks.main import cli
from test_base_source import ConsumerFixture


class CliErrorTests(ConsumerFixture):
    def invoke(self, args):
        with mock.patch("stacks.main.cmd.Context", return_value=self.ctx):
            return CliRunner().invoke(cli, args)

    def test_invalid_sources_offer_remedies_without_echoing_values(self):
        marker = "FAKE_CREDENTIAL_MARKER"
        for value, hint in [
            (None, "Set it to a local directory"),
            (f"https://user:{marker}@invalid.example/repo", "Use git::<repository>//<directory>?ref=<revision>"),
            (str(self.directory / marker), "Relative paths are resolved from the consuming layer directory"),
        ]:
            with self.subTest(value=value):
                self.select(value)
                result = self.invoke(["render", "--init", "never"])
                self.assertEqual(result.exit_code, 1)
                self.assertTrue(result.output.startswith("Error: "))
                self.assertIn(hint, result.output)
                self.assertNotIn("Traceback", result.output)
                self.assertNotIn(marker, result.output)
        self.command.assert_not_called()

    def test_real_cli_commands_report_missing_source_and_preserve_output(self):
        self.select(str(self.directory / "missing"))
        self.write(self.ctx.work_dir / "previous-output.tf", "unchanged")
        expected = self.snapshot()
        for args in [["preinit"], ["render", "--init", "never"], ["terraform", "--init", "never", "plan"]]:
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-c", "from stacks.main import cli; cli()", *args],
                    cwd=self.layer,
                    env={**os.environ, "STACKS_TERRAFORM_PATH": "/usr/bin/false"},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.startswith("Error: Cannot open the base directory"))
                self.assertIn("Relative paths are resolved from the consuming layer directory", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.snapshot(), expected)

    def test_placement_error_identifies_file_and_remedy(self):
        self.write(self.env / "env.tfvars", 'stacks_base_source = "FAKE_VALUE_NOT_FOR_DIAGNOSTICS"\n')
        result = self.invoke(["render", "--init", "never"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Move the setting to a plain .tfvars file", result.output)
        self.assertIn("File: environments/staging/env.tfvars", result.output)
        self.assertNotIn("FAKE_VALUE_NOT_FOR_DIAGNOSTICS", result.output)
        self.assertNotIn("Traceback", result.output)

    def test_template_syntax_error_identifies_line_and_remedy(self):
        self.write(self.base / "main.tf", "locals {\n{% if true %}\n")
        result = self.invoke(["render", "--init", "never"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Invalid Jinja syntax", result.output)
        self.assertIn("Check for missing or mismatched Jinja tags and braces", result.output)
        self.assertIn("File: stacks/network/base/main.tf:2", result.output)
        self.assertNotIn("Traceback", result.output)

    def test_unexpected_value_errors_are_not_converted_to_cli_errors(self):
        failure = ValueError("unexpected programming error")
        with mock.patch.object(preflight, "check", side_effect=failure):
            result = self.invoke(["render", "--init", "never"])
        self.assertIs(result.exception, failure)
        self.assertNotIn("Error:", result.output)

    def test_non_cli_callers_can_still_catch_value_error(self):
        self.select(str(self.directory / "missing"))
        with self.assertRaises(ValueError) as failure:
            with preflight.check(self.ctx):
                pass
        self.assertIsInstance(failure.exception, base.BaseSourceError)
