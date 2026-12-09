import io
import json
import logging
import os
import pathlib
import subprocess
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from urllib.parse import quote

import git
from click.testing import CliRunner

from stacks import helpers
from stacks.cmd import Context, preflight, preinit
from stacks.cmd import base, git_source
from stacks.filters import lookup
from stacks.main import cli
from test_base_source import ConsumerFixture


class GitBaseTests(ConsumerFixture):
    def setUp(self):
        super().setUp()
        self.repository_path = self.directory / "repository"
        self.repository = git.Repo.init(self.repository_path, initial_branch="main")
        self.addCleanup(self.repository.close)
        with self.repository.config_writer() as config:
            config.set_value("commit", "gpgsign", False)
            config.set_value("tag", "gpgsign", False)
            config.set_value("core", "hooksPath", "/dev/null")
        self.base_directory = "stacks/library/base"
        self.git_base = self.repository_path / self.base_directory
        self.write(self.git_base / "main.tf", self.main_code("first"))
        self.write(self.git_base / "only-first.txt", "first revision only\n")
        self.write(self.git_base / "assets" / "marker.txt", "asset from Git\n")
        self.write(self.git_base / "modules" / "child" / "main.tf", 'locals { untouched = "{{ var.child_is_not_rendered }}" }\n')
        self.write(self.repository_path / "common.tf", 'locals { remote_common_must_not_be_imported = true }\n')
        self.first = self.commit("first base")
        self.repository.create_tag("v1.0.0", self.first)
        self.repository.create_head("feature/first", self.first)
        self.write(self.git_base / "main.tf", self.main_code("second"))
        (self.git_base / "only-first.txt").unlink()
        self.second = self.commit("second base")

    def main_code(self, marker):
        return (
            'locals {\n  message = "{{ var.message }}"\n'
            f'  revision_marker = "{marker}"\n'
            '  consumer = "{{ var.stacks_stack }}:{{ var.stacks_layer }}"\n}\n'
            'module "child" { source = "./modules/child" }\n'
        )

    def commit(self, message):
        self.repository.git.add("--all")
        actor = git.Actor("Stacks fixture", "stacks-fixture@example.invalid")
        return self.repository.index.commit(message, author=actor, committer=actor, skip_hooks=True).hexsha

    def source(self, ref=None, directory=None, repository=None):
        return f"git::{repository or self.repository_path}//{self.base_directory if directory is None else directory}?ref={quote(ref or self.first, safe='')}"

    def test_git_and_equivalent_local_directory_produce_identical_output(self):
        self.select(str(self.git_base))
        self.write(self.layer / "layer.tfvars.jinja", 'message = "{{ var.message }}-rendered"\n')
        preinit(self.ctx)
        expected = self.snapshot()
        self.select(self.source(self.second))
        preinit(self.ctx)
        self.assertEqual(self.snapshot(), expected)
        code = (self.ctx.work_dir / "base_main.tf").read_text()
        self.assertIn('message = "layer-rendered"', code)
        self.assertIn('consumer = "network:staging@eu_blue"', code)
        self.assertNotIn("stacks_base_source", self.ctx.variables_file.read_text())
        self.assertNotIn("stacks_base_source", self.ctx.universe_file.read_text())
        self.assertEqual((self.ctx.work_dir / "modules" / "child" / "main.tf").read_bytes(), (self.git_base / "modules" / "child" / "main.tf").read_bytes())
        self.assertEqual((self.ctx.work_dir / "assets" / "marker.txt").read_text(), "asset from Git\n")
        self.assertFalse((self.ctx.work_dir / "base_common.tf").exists())

    def test_commits_tags_and_non_default_branches_resolve_to_exact_commits(self):
        for ref, expected in [(self.first, self.first), ("v1.0.0", self.first), ("main", self.second), ("feature/first", self.first), ("refs/heads/feature/first", self.first), ("refs/tags/v1.0.0", self.first)]:
            with self.subTest(ref=ref):
                self.select(self.source(ref))
                with preflight.check(self.ctx) as (_, _, selected):
                    self.assertEqual(selected.revision, expected)
                    self.assertTrue(selected.path.is_dir())
                    temporary_path = selected.path
                self.assertFalse(temporary_path.exists())

    def test_pinned_revision_ignores_dirty_and_untracked_source_files(self):
        self.write(self.git_base / "main.tf", self.main_code("dirty"))
        self.write(self.git_base / "untracked.txt", "not committed")
        expected_status = self.repository.git.status("--porcelain")
        self.select(self.source(self.first))
        preinit(self.ctx)
        self.assertIn('revision_marker = "first"', (self.ctx.work_dir / "base_main.tf").read_text())
        self.assertFalse((self.ctx.work_dir / "untracked.txt").exists())
        self.assertEqual(self.repository.git.status("--porcelain"), expected_status)
        self.assertEqual(self.repository.head.commit.hexsha, self.second)
        self.assertIn('revision_marker = "dirty"', (self.git_base / "main.tf").read_text())

    def test_git_root_jinja_keeps_strict_undefined_behavior(self):
        self.write(self.git_base / "main.tf", 'locals { missing = "{{ var.not_defined }}" }\n')
        self.select(self.source(self.commit("undefined root variable")))
        with self.assertRaisesRegex(Exception, "not_defined"):
            preinit(self.ctx)
        self.assertIn("{{ var.not_defined }}", (self.git_base / "main.tf").read_text())

    def test_git_revision_and_local_transitions_remove_stale_files_and_keep_metadata(self):
        metadata = self.ctx.work_dir / ".terraform" / "retained"
        self.write(metadata, "retained Terraform metadata")
        self.select(self.source(self.first))
        preinit(self.ctx)
        self.assertTrue((self.ctx.work_dir / "only-first.txt").is_file())
        self.select(self.source(self.second))
        preinit(self.ctx)
        self.assertFalse((self.ctx.work_dir / "only-first.txt").exists())
        self.write(self.layer / "layer.tfvars", 'message = "layer"\n')
        preinit(self.ctx)
        self.assertFalse((self.ctx.work_dir / "assets").exists())
        self.assertFalse((self.ctx.work_dir / "modules").exists())
        self.assertEqual(metadata.read_text(), "retained Terraform metadata")

    def test_repository_root_is_supported_without_copying_git_metadata(self):
        self.write(self.repository_path / "main.tf", 'locals { root = "{{ var.message }}" }\n')
        revision = self.commit("root base")
        self.select(self.source(revision, directory="."))
        preinit(self.ctx)
        self.assertIn('root = "layer"', (self.ctx.work_dir / "base_main.tf").read_text())
        self.assertFalse((self.ctx.work_dir / ".git").exists())
        self.assertTrue((self.repository_path / ".git").is_dir())

    def test_relative_repository_uses_consumer_layer_with_alternate_output(self):
        relative = os.path.relpath(self.repository_path, self.layer)
        self.select(self.source(repository=relative))
        ctx = Context(path=self.layer, out=self.directory / "alternate" / "output")
        cwd = pathlib.Path.cwd()
        preinit(ctx)
        self.assertIn('revision_marker = "first"', (ctx.work_dir / "base_main.tf").read_text())
        self.assertEqual(pathlib.Path.cwd(), cwd)
        self.assertEqual(ctx.root_dir, self.root)

    def test_invalid_source_syntax_is_rejected_before_clone(self):
        marker = "FAKE_CREDENTIAL_MARKER"
        invalid = [
            "git::https://example.invalid/repo.git",
            "git::https://example.invalid/repo.git?ref=main",
            "git::https://example.invalid/repo.git//base",
            "git::https://example.invalid/repo.git//base?ref=",
            "git::https://example.invalid/repo.git//base?ref=main&ref=other",
            "git::https://example.invalid/repo.git//base?ref=main&extra=value",
            self.source(directory="../outside"),
            self.source(directory="%2e%2e/outside"),
            self.source(directory="/outside"),
            self.source(directory="base\\outside"),
            self.source(ref="--help"),
            self.source(repository="--upload-pack=unsafe"),
            self.source(ref="main\nunsafe"),
            self.source(repository=f"https://user:{marker}@example.invalid/repo.git"),
            self.source(repository=f"https://{marker}@example.invalid/repo.git"),
            self.source(repository=f"ssh://git:{marker}@example.invalid/repo.git"),
            self.source(repository=f"https://example.invalid/repo.git#{marker}"),
            self.source(repository="ext://example.invalid/repo"),
        ]
        with mock.patch.object(git.Repo, "clone_from") as clone:
            for value in invalid:
                with self.subTest(value=value):
                    self.select(value)
                    with self.assertRaises(base.BaseSourceError) as failure:
                        preinit(self.ctx)
                    self.assertNotIn(marker, str(failure.exception))
            clone.assert_not_called()
        self.assertFalse(self.ctx.work_dir.exists())

    def test_missing_source_ref_and_directory_preserve_output_and_clean_up(self):
        preinit(self.ctx)
        expected = self.snapshot()
        acquisition_root = self.directory / "acquisitions"
        acquisition_root.mkdir()
        temporary_directory = tempfile.TemporaryDirectory
        with mock.patch.object(git_source.tempfile, "TemporaryDirectory", side_effect=lambda **kwargs: temporary_directory(dir=acquisition_root, **kwargs)):
            for value in [self.source(ref="does-not-exist"), self.source(directory="missing"), self.source(directory=self.base_directory + "/main.tf"), self.source(repository=self.directory / "missing")]:
                with self.subTest(value=value):
                    self.select(value)
                    with self.assertRaises(base.BaseSourceError):
                        preinit(self.ctx)
                    self.assertEqual(self.snapshot(), expected)
                    self.assertEqual(list(acquisition_root.iterdir()), [])

    def test_git_template_preflight_failure_preserves_output_and_cleans_up(self):
        preinit(self.ctx)
        expected = self.snapshot()
        self.write(self.git_base / "main.tf", "{% if true %}\n")
        self.select(self.source(self.commit("invalid Jinja")))
        acquisition_root = self.directory / "acquisitions"
        acquisition_root.mkdir()
        temporary_directory = tempfile.TemporaryDirectory
        with mock.patch.object(git_source.tempfile, "TemporaryDirectory", side_effect=lambda **kwargs: temporary_directory(dir=acquisition_root, **kwargs)):
            with self.assertRaisesRegex(base.BaseSourceError, "Invalid Jinja syntax"):
                preinit(self.ctx)
        self.assertEqual(self.snapshot(), expected)
        self.assertEqual(list(acquisition_root.iterdir()), [])

    def test_git_bases_retain_symlink_and_reserved_name_checks(self):
        for name in [".terraform", "linked.tf"]:
            with self.subTest(name=name):
                path = self.git_base / name
                if name == "linked.tf":
                    path.symlink_to(self.base / "main.tf")
                else:
                    self.write(path, "reserved")
                self.select(self.source(self.commit("invalid base entry")))
                with self.assertRaises(base.BaseSourceError):
                    preinit(self.ctx)
                path.unlink()
        self.assertFalse(self.ctx.work_dir.exists())

    def test_independent_concurrent_renders_do_not_exchange_revisions(self):
        other_layer = self.stack / "layers" / "staging@eu_green"
        self.select(self.source(self.first))
        self.select(self.source(self.second), layer=other_layer)
        other = Context(path=other_layer, out=other_layer / "stacks.out")
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(preinit, ctx) for ctx in (self.ctx, other)]
            for future in futures:
                future.result()
        self.assertIn('revision_marker = "first"', (self.ctx.work_dir / "base_main.tf").read_text())
        self.assertIn('revision_marker = "second"', (other.work_dir / "base_main.tf").read_text())

    def test_headless_lookups_use_the_other_layers_git_base(self):
        other_layer = self.root / "stacks" / "other" / "layers" / "staging@eu_blue"
        self.select(self.source(self.first), layer=other_layer)
        with mock.patch.object(base, "copy_base", wraps=base.copy_base) as copied:
            with mock.patch.object(helpers, "run_command", return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps("synthetic output"))):
                self.assertEqual(lookup.output(self.ctx, "example", stack="other", subenvironment="eu", instance="blue"), "synthetic output")
            with mock.patch.object(helpers, "run_command", return_value=subprocess.CompletedProcess([], 0, stdout='resource "synthetic" "example" { value = "ok" }')):
                self.assertEqual(lookup.resource(self.ctx, "synthetic.example", stack="other", subenvironment="eu", instance="blue"), {"value": "ok"})
        self.assertEqual(copied.call_count, 2)
        for call in copied.call_args_list:
            ctx, selected = call.args
            self.assertEqual(ctx.stack, "other")
            self.assertEqual(selected.revision, self.first)
            self.assertFalse(selected.path.exists())

    def test_https_ssh_and_scp_sources_use_git_authentication_without_network_in_tests(self):
        clone_from = git.Repo.clone_from
        for url in ["https://example.invalid/team/bases.git", "ssh://git@example.invalid/team/bases.git", "git@example.invalid:team/bases.git"]:
            with self.subTest(url=url):
                self.select(self.source(repository=url))
                with mock.patch.object(git.Repo, "clone_from", side_effect=lambda source, destination, **kwargs: clone_from(self.repository_path, destination, **kwargs)) as clone:
                    preinit(self.ctx)
                self.assertEqual(clone.call_args.args[0], url)
                self.assertEqual(clone.call_args.kwargs["env"], {"GIT_TERMINAL_PROMPT": "0"})
                self.assertTrue(clone.call_args.kwargs["no_checkout"])

    def test_file_uri_uses_actual_git_transport(self):
        self.select(self.source(repository=self.repository_path.as_uri()))
        preinit(self.ctx)
        self.assertIn('revision_marker = "first"', (self.ctx.work_dir / "base_main.tf").read_text())

    def test_authentication_errors_are_redacted_in_cli_output_and_logs(self):
        marker = "FAKE_CREDENTIAL_MARKER"
        self.select(self.source(repository="https://example.invalid/team/bases.git"))
        failure = git.GitCommandError(f"git clone {marker}", 128, stderr=f"authentication failed {marker}")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger("git")
        logger.addHandler(handler)
        try:
            with mock.patch.object(git.Repo, "clone_from", side_effect=failure), mock.patch("stacks.main.cmd.Context", return_value=self.ctx):
                result = CliRunner().invoke(cli, ["render", "--init", "never"])
            self.assertEqual(result.exit_code, 1)
            self.assertIn("Error: Cannot acquire the Git base", result.output)
            self.assertNotIn(marker, result.output + stream.getvalue())
            self.assertNotIn(marker, "".join(traceback.format_exception(result.exception)))
            self.assertNotIn("Traceback", result.output)
            self.assertFalse(self.ctx.work_dir.exists())
        finally:
            logger.removeHandler(handler)

    def test_misplaced_selector_is_rejected_before_clone(self):
        self.write(self.env / "env.tfvars", f"stacks_base_source = {json.dumps(self.source())}\n")
        with mock.patch.object(git.Repo, "clone_from") as clone:
            with self.assertRaises(base.BaseSourceError):
                preinit(self.ctx)
            clone.assert_not_called()

    def test_local_repository_path_errors_are_redacted_before_clone(self):
        marker = "FAKE_CREDENTIAL_MARKER"
        path = self.directory / marker
        path.symlink_to(path)
        self.select(self.source(repository=path))
        with mock.patch.object(git.Repo, "clone_from") as clone:
            with self.assertRaises(base.BaseSourceError) as failure:
                preinit(self.ctx)
            clone.assert_not_called()
        self.assertNotIn(marker, "".join(traceback.format_exception(failure.exception)))

    def test_temporary_directory_errors_are_redacted_and_preserve_output(self):
        preinit(self.ctx)
        expected = self.snapshot()
        self.select(self.source())
        with mock.patch.object(git_source.tempfile, "TemporaryDirectory", side_effect=PermissionError("FAKE_CREDENTIAL_MARKER")):
            with self.assertRaises(base.BaseSourceError) as failure:
                preinit(self.ctx)
        self.assertIn("Cannot create a temporary Git checkout", str(failure.exception))
        self.assertNotIn("FAKE_CREDENTIAL_MARKER", "".join(traceback.format_exception(failure.exception)))
        self.assertEqual(self.snapshot(), expected)

    def test_copy_failure_still_cleans_up_the_git_checkout(self):
        self.select(self.source())
        acquisition_root = self.directory / "acquisitions"
        acquisition_root.mkdir()
        temporary_directory = tempfile.TemporaryDirectory
        with mock.patch.object(git_source.tempfile, "TemporaryDirectory", side_effect=lambda **kwargs: temporary_directory(dir=acquisition_root, **kwargs)):
            with mock.patch.object(base, "copy_base", side_effect=OSError("synthetic copy failure")):
                with self.assertRaisesRegex(OSError, "synthetic copy failure"):
                    preinit(self.ctx)
        self.assertEqual(list(acquisition_root.iterdir()), [])

    def test_git_submodules_are_rejected_without_fetching_them(self):
        path = self.base_directory + "/modules/linked"
        self.repository.git.update_index("--add", "--cacheinfo", f"160000,{self.first},{path}")
        actor = git.Actor("Stacks fixture", "stacks-fixture@example.invalid")
        revision = self.repository.index.commit("Git submodule", author=actor, committer=actor, skip_hooks=True).hexsha
        self.select(self.source(revision))
        with self.assertRaisesRegex(base.BaseSourceError, "Git submodule acquisition is not supported"):
            preinit(self.ctx)
