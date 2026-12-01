import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from stacks import helpers
from stacks.cmd import Context, preinit, render, terraform
from stacks.cmd import base
from stacks.filters import lookup


class ConsumerFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="stacks-base-test-")
        self.addCleanup(temporary.cleanup)
        self.directory = pathlib.Path(temporary.name)
        self.root = self.directory / "consumer"
        self.stack = self.root / "stacks" / "network"
        self.layer = self.stack / "layers" / "staging@eu_blue"
        self.base = self.stack / "base"
        self.env = self.root / "environments" / "staging"
        self.layer.mkdir(parents=True)
        (self.env / "eu").mkdir(parents=True)
        self.write(self.env / "env.tfvars", 'message = "environment"\nenable_feature = true\n')
        self.write(self.layer / "layer.tfvars", 'message = "layer"\n')
        self.write(self.root / "stacks" / "common.tf", 'terraform {\n  backend "local" {\n    path = "synthetic.tfstate"\n  }\n}\n')
        self.write(self.base / "main.tf", 'locals {\n  message = "{{ var.message }}"\n  stack = "{{ var.stacks_stack }}"\n  environment = "{{ var.stacks_environment }}"\n}\n')
        self.ctx = Context(path=self.layer, out=self.layer / "stacks.out")
        command_patch = mock.patch.object(helpers, "run_command", side_effect=AssertionError("Unexpected external command in synthetic test"))
        self.command = command_patch.start()
        self.addCleanup(command_patch.stop)

    def write(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def external_base(self, name="external"):
        target = self.directory / name
        shutil.copytree(self.base, target)
        return target

    def select(self, value, layer=None):
        self.write((layer or self.layer) / "layer.tfvars", f'message = "layer"\nstacks_base_source = {json.dumps(value)}\n')

    def snapshot(self, path=None):
        path = path or self.ctx.work_dir
        return {str(item.relative_to(path)): item.read_bytes() for item in path.rglob("*") if item.is_file()}

    def variables(self):
        return json.loads(self.ctx.variables_file.read_text())


class BaseSourceTests(ConsumerFixture):
    def test_default_base_retains_output_and_identity(self):
        original = (self.base / "main.tf").read_bytes()
        preinit(self.ctx)
        self.assertEqual(set(self.snapshot()), {"common_common.tf", "base_main.tf", "stacks.tf.json", "zzz.auto.tfvars.json"})
        self.assertEqual((self.ctx.work_dir / "base_main.tf").read_text(), 'locals {\n  message = "layer"\n  stack = "network"\n  environment = "staging"\n}')
        self.assertEqual(self.variables()["stacks_subenvironment"], "eu")
        self.assertEqual(self.variables()["stacks_instance"], "blue")
        self.assertEqual((self.base / "main.tf").read_bytes(), original)

    def test_external_base_matches_equivalent_default_base(self):
        external = self.external_base()
        preinit(self.ctx)
        expected = self.snapshot()
        self.select(str(external))
        preinit(self.ctx)
        self.assertEqual(self.snapshot(), expected)
        self.assertEqual(self.ctx.base_dir, self.base)
        self.assertIn("{{ var.message }}", (external / "main.tf").read_text())

    def test_external_base_does_not_require_conventional_base(self):
        external = self.external_base()
        shutil.rmtree(self.base)
        self.select(str(external))
        preinit(self.ctx)
        self.assertTrue((self.ctx.work_dir / "base_main.tf").is_file())

    def test_relative_source_uses_layer_path_with_alternate_outputs(self):
        external = self.external_base()
        self.select(os.path.relpath(external, self.layer))
        cwd = pathlib.Path.cwd()
        for output in [self.layer / "stacks.out.old", self.layer / "stacks.out.new", self.directory / "other" / "output"]:
            with self.subTest(output=output):
                ctx = Context(path=self.layer, out=output)
                preinit(ctx)
                self.assertIn('message = "layer"', (output / "base_main.tf").read_text())
                self.assertEqual(ctx.root_dir, self.root)
                self.assertEqual(pathlib.Path.cwd(), cwd)

    def test_external_root_jinja_uses_final_consumer_variables(self):
        external = self.external_base()
        self.select(str(external))
        self.write(self.layer / "layer.tfvars.jinja", 'message = "{{ var.message }}-rendered"\n')
        preinit(self.ctx)
        self.assertIn('message = "layer-rendered"', (self.ctx.work_dir / "base_main.tf").read_text())

    def test_external_root_jinja_remains_strict(self):
        external = self.external_base()
        self.select(str(external))
        self.write(external / "main.tf", 'locals { missing = "{{ var.not_defined }}" }\n')
        with self.assertRaisesRegex(Exception, "not_defined"):
            preinit(self.ctx)
        self.assertIn("{{ var.not_defined }}", (external / "main.tf").read_text())

    def test_plain_rendered_and_predefined_precedence(self):
        external = self.external_base()
        scopes = [
            (self.env / "env.tfvars", "environment"),
            (self.env / "eu" / "region.tfvars", "subenvironment"),
            (self.root / "stacks" / "common.tfvars", "common"),
            (self.root / "stacks" / "common.tfvars.jinja", "common_template"),
            (self.stack / "stack.tfvars", "stack"),
            (self.stack / "stack.tfvars.jinja", "stack_template"),
            (self.layer / "layer.tfvars", "layer"),
            (self.layer / "layer.tfvars.jinja", "layer_template"),
        ]
        for path, name in scopes:
            self.write(path, f'message = "{name}"\ntrace = ["{name}"]\nsettings_override = {{ {name} = true }}\nstacks_stack = "forged"\n')
        with (self.layer / "layer.tfvars").open("a") as stream:
            stream.write(f"stacks_base_source = {json.dumps(str(external))}\n")
        preinit(self.ctx)
        variables = self.variables()
        self.assertEqual(variables["message"], "layer_template")
        self.assertEqual(variables["trace"], [name for _, name in scopes])
        self.assertEqual(variables["settings_override"], {"layer_template": True})
        self.assertEqual(variables["stacks_stack"], "network")
        self.assertEqual(variables["stacks_subenvironment"], "eu")

    def test_plain_source_selection_follows_consumer_precedence(self):
        external = self.external_base()
        other = self.external_base("other")
        self.write(other / "main.tf", 'locals { message = "wrong base" }\n')
        self.write(self.stack / "stack.tfvars", f"stacks_base_source = {json.dumps(str(other))}\n")
        self.select(str(external))
        preinit(self.ctx)
        self.assertIn('message = "layer"', (self.ctx.work_dir / "base_main.tf").read_text())

    def test_templates_cannot_introduce_source_selection(self):
        external = self.external_base()
        for value in [str(external), None]:
            with self.subTest(value=value):
                self.write(self.layer / "layer.tfvars.jinja", f"stacks_base_source = {json.dumps(value)}\n")
                with self.assertRaisesRegex(base.BaseSourceError, r"plain.*\.tfvars"):
                    preinit(self.ctx)

    def test_templates_cannot_change_source_selection(self):
        self.select(str(self.external_base()))
        self.write(self.layer / "layer.tfvars.jinja", f"stacks_base_source = {json.dumps(str(self.external_base('other')))}\n")
        with self.assertRaisesRegex(base.BaseSourceError, r"plain.*\.tfvars"):
            preinit(self.ctx)

    def test_source_selector_is_not_a_terraform_variable(self):
        external = self.external_base()
        self.write(self.stack / "stack.tfvars", f"stacks_base_source = {json.dumps(str(external))}\n")
        preinit(self.ctx)
        self.assertNotIn("stacks_base_source", self.variables())
        self.assertNotIn("stacks_base_source", self.variables()["stacks_environments"]["staging"])
        self.assertNotIn("stacks_base_source", self.ctx.universe_file.read_text())
        self.assertNotIn(str(external), self.ctx.variables_file.read_text())

    def test_assets_and_local_modules_keep_layout_without_nested_jinja(self):
        external = self.external_base()
        self.select(str(external))
        self.write(external / "main.tf", '{% if var.enable_feature %}\nmodule "feature" { source = "./modules/feature" }\n{% endif %}\n')
        nested = 'locals { untouched = "{{ var.nested_is_not_rendered }}" }\n'
        self.write(external / "modules" / "feature" / "main.tf", nested)
        self.write(external / "assets" / "user-data.tftpl", "synthetic asset\n")
        preinit(self.ctx)
        self.assertIn('source = "./modules/feature"', (self.ctx.work_dir / "base_main.tf").read_text())
        self.assertEqual((self.ctx.work_dir / "modules" / "feature" / "main.tf").read_text(), nested)
        self.assertEqual((self.ctx.work_dir / "assets" / "user-data.tftpl").read_text(), "synthetic asset\n")

    def test_source_transitions_remove_stale_files_and_preserve_metadata(self):
        external = self.external_base()
        other = self.external_base("other")
        self.write(external / "only-a.tf", 'locals { source_a = true }\n')
        self.write(other / "only-b.tf", 'locals { source_b = true }\n')
        metadata = {".terraform/synthetic": b"retained", ".terraformrc": b"synthetic rc", ".terraform.lock.hcl": b"synthetic lock"}
        for name, value in metadata.items():
            target = self.ctx.work_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(value)
        for source, present, absent in [(external, "base_only-a.tf", "base_only-b.tf"), (other, "base_only-b.tf", "base_only-a.tf")]:
            self.select(str(source))
            preinit(self.ctx)
            self.assertTrue((self.ctx.work_dir / present).exists())
            self.assertFalse((self.ctx.work_dir / absent).exists())
        self.write(self.layer / "layer.tfvars", 'message = "layer"\n')
        preinit(self.ctx)
        self.assertFalse((self.ctx.work_dir / "base_only-b.tf").exists())
        for name, value in metadata.items():
            self.assertEqual((self.ctx.work_dir / name).read_bytes(), value)

    def test_invalid_explicit_sources_fail_without_fallback_or_credentials(self):
        marker = "FAKE_CREDENTIAL_MARKER"
        for value in [None, True, 17, [], "", "   ", str(self.directory / "missing"), str(self.base / "main.tf"), f"https://user:{marker}@invalid.example/repo", "git::example/repo//base?ref=abc"]:
            with self.subTest(value=value):
                self.select(value)
                with self.assertRaises(base.BaseSourceError) as failure:
                    preinit(self.ctx)
                self.assertNotIn(marker, str(failure.exception))
                self.assertFalse(self.ctx.variables_file.exists())
                self.assertFalse((self.ctx.work_dir / "base_main.tf").exists())

    def test_reserved_source_names_are_rejected_before_output_cleanup(self):
        for name in [".git", ".terraform", ".terraformrc", ".terraform.lock.hcl", "stacks.tf.json", "zzz.auto.tfvars.json", "terraform.tfstate", "common_vars.tfvars.jinja", "stack_vars.tfvars.jinja", "layer_vars.tfvars.jinja"]:
            with self.subTest(name=name):
                external = self.external_base(name.replace(".", "-") + "-source")
                self.write(external / name, "reserved\n")
                self.select(str(external))
                sentinel = self.ctx.work_dir / "previous-output.tf"
                self.write(sentinel, "unchanged")
                with self.assertRaisesRegex(base.BaseSourceError, "reserved"):
                    preinit(self.ctx)
                self.assertEqual(sentinel.read_text(), "unchanged")

    def test_symlinks_inside_external_bases_are_rejected(self):
        external = self.external_base()
        self.select(str(external))
        (external / "linked.tf").symlink_to(self.base / "main.tf")
        with self.assertRaisesRegex(base.BaseSourceError, "symbolic links"):
            preinit(self.ctx)

    def test_output_and_source_must_not_overlap(self):
        for source in [self.layer, self.ctx.work_dir, self.ctx.work_dir / "nested"]:
            with self.subTest(source=source):
                source.mkdir(parents=True, exist_ok=True)
                self.select(str(source))
                with self.assertRaisesRegex(base.BaseSourceError, "overlap"):
                    preinit(self.ctx)
                self.assertTrue(source.is_dir())

    def test_symlink_output_is_rejected(self):
        external = self.external_base()
        self.select(str(external))
        target = self.directory / "other-output"
        target.mkdir()
        self.ctx.work_dir.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(base.BaseSourceError, "symbolic link"):
            preinit(self.ctx)

    def test_external_base_cannot_overwrite_consumer_common_code(self):
        external = self.external_base()
        self.select(str(external))
        (external / "common_common.tf").mkdir()
        self.write(self.ctx.work_dir / "previous-output.tf", "unchanged")
        with self.assertRaisesRegex(base.BaseSourceError, "conflicts"):
            preinit(self.ctx)
        self.assertEqual((self.ctx.work_dir / "previous-output.tf").read_text(), "unchanged")
        self.assertFalse((self.ctx.work_dir / "common_common.tf").exists())

    def test_prefixed_base_destinations_must_not_collide(self):
        external = self.external_base()
        self.select(str(external))
        (external / "base_main.tf").mkdir()
        with self.assertRaisesRegex(base.BaseSourceError, "conflicts"):
            preinit(self.ctx)

    def test_headless_output_and_resource_resolve_the_other_layers_base(self):
        external = self.external_base()
        other_layer = self.root / "stacks" / "other" / "layers" / "staging@eu_blue"
        self.select(os.path.relpath(external, other_layer), layer=other_layer)
        with mock.patch.object(base, "copy_base", wraps=base.copy_base) as copied:
            with mock.patch.object(helpers, "run_command", return_value=subprocess.CompletedProcess([], 0, stdout='"synthetic output"')) as command:
                self.assertEqual(lookup.output(self.ctx, "example", stack="other", subenvironment="eu", instance="blue"), "synthetic output")
                self.assertEqual(command.call_args_list[0].args[-1], "init")
                self.assertEqual(command.call_args_list[1].args[-3:], ("output", "-json", "example"))
            with mock.patch.object(helpers, "run_command", return_value=subprocess.CompletedProcess([], 0, stdout='resource "synthetic" "example" { value = "ok" }')):
                self.assertEqual(lookup.resource(self.ctx, "synthetic.example", stack="other", subenvironment="eu", instance="blue"), {"value": "ok"})
        self.assertEqual(copied.call_count, 2)
        for call in copied.call_args_list:
            remote_ctx, source = call.args
            self.assertEqual(remote_ctx.path, other_layer)
            self.assertEqual(remote_ctx.stack, "other")
            self.assertEqual(source.path, external.resolve())

    def test_render_and_terraform_wrappers_use_selected_base(self):
        self.select(str(self.external_base()))
        render(self.ctx, init="never")
        self.command.assert_not_called()
        with mock.patch.object(helpers, "run_command") as command:
            terraform(self.ctx, init="never", args=["validate"])
            self.assertEqual(command.call_args.args[-1], "validate")
        self.assertTrue((self.ctx.work_dir / "base_main.tf").is_file())

    def test_cli_starts_from_consumer_directory_in_a_fresh_process(self):
        result = subprocess.run([sys.executable, "-c", 'from stacks.main import cli; cli(["--help"])'], cwd=self.layer, capture_output=True, text=True, check=True)
        self.assertIn("render", result.stdout)


if __name__ == "__main__":
    unittest.main()
