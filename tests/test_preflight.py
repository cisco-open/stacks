import json
import shutil

from stacks.cmd import preinit, preflight
from stacks.cmd.base import BaseSourceError
from test_base_source import ConsumerFixture


class PreflightTests(ConsumerFixture):
    def test_disallowed_plain_scopes_preserve_output_and_identify_the_file(self):
        preinit(self.ctx)
        expected = self.snapshot()
        for path in [self.env / "env.tfvars", self.env / "eu" / "region.tfvars", self.root / "stacks" / "global.tfvars", self.root / "environments" / "other" / "env.tfvars"]:
            with self.subTest(path=path):
                original = path.read_text() if path.exists() else None
                try:
                    self.write(path, 'stacks_base_source = "FAKE_VALUE_NOT_FOR_DIAGNOSTICS"\n')
                    with self.assertRaises(BaseSourceError) as failure:
                        preinit(self.ctx)
                    self.assertIn(str(path.relative_to(self.root)), str(failure.exception))
                    self.assertNotIn("FAKE_VALUE_NOT_FOR_DIAGNOSTICS", str(failure.exception))
                    self.assertEqual(self.snapshot(), expected)
                finally:
                    if original is None:
                        path.unlink()
                    else:
                        path.write_text(original)

    def test_wrong_scope_is_rejected_even_when_a_layer_overrides_it(self):
        self.select(str(self.external_base()))
        self.write(self.root / "stacks" / "global.tfvars", 'stacks_base_source = "overridden"\n')
        with self.assertRaisesRegex(BaseSourceError, "global.tfvars"):
            preinit(self.ctx)
        self.assertFalse(self.ctx.work_dir.exists())

    def test_plain_stack_files_follow_existing_alphabetical_order(self):
        earlier = self.external_base("earlier")
        selected = self.external_base("selected")
        self.write(earlier / "main.tf", 'locals { message = "wrong source" }\n')
        self.write(self.stack / "a.tfvars", f"stacks_base_source = {json.dumps(str(earlier))}\n")
        self.write(self.stack / "z.tfvars", f"stacks_base_source = {json.dumps(str(selected))}\n")
        preinit(self.ctx)
        self.assertIn('message = "layer"', (self.ctx.work_dir / "base_main.tf").read_text())

    def test_literal_selector_is_rejected_before_any_template_executes(self):
        self.write(self.layer / "layer.tfvars.jinja", 'value = "{{ output(\'example\', stack=\'other\') }}"\nstacks_base_source = "unused"\n')
        with self.assertRaises(BaseSourceError) as failure:
            preinit(self.ctx)
        self.assertIn("layer.tfvars.jinja:2", str(failure.exception))
        self.assertFalse(self.ctx.work_dir.exists())
        self.command.assert_not_called()

    def test_variable_templates_in_every_input_scope_are_checked(self):
        preinit(self.ctx)
        expected = self.snapshot()
        for path in [self.root / "stacks" / "options.tfvars.jinja", self.stack / "options.tfvars.jinja", self.layer / "options.tfvars.jinja", self.base / "options.tfvars.jinja"]:
            with self.subTest(path=path):
                try:
                    self.write(path, '{% if true %}\nstacks_base_source = "unused"\n{% endif %}\n')
                    with self.assertRaisesRegex(BaseSourceError, "options.tfvars.jinja:2"):
                        preinit(self.ctx)
                    self.assertEqual(self.snapshot(), expected)
                finally:
                    path.unlink()

    def test_repeating_the_plain_selector_in_a_template_is_also_wrong_location(self):
        external = self.external_base()
        self.select(str(external))
        self.write(self.layer / "layer.tfvars.jinja", f"stacks_base_source = {json.dumps(str(external))}\n")
        with self.assertRaisesRegex(BaseSourceError, "layer.tfvars.jinja"):
            preinit(self.ctx)
        self.assertFalse(self.ctx.work_dir.exists())

    def test_template_mentions_in_comments_strings_heredocs_and_nested_keys_are_rejected(self):
        preinit(self.ctx)
        expected = self.snapshot()
        for text, line in [
            ('# stacks_base_source = "comment"\n', 1),
            ('// stacks_base_source = "comment"\n', 1),
            ('/*\nstacks_base_source = "comment"\n*/\n', 2),
            ('{# stacks_base_source = "Jinja comment" #}\n', 1),
            ('note = "stacks_base_source = an example"\n', 1),
            ('nested = { stacks_base_source = "consumer data" }\n', 1),
            ('document = <<-EXAMPLE\nstacks_base_source = "documentation"\nEXAMPLE\n', 2),
            ('other_stacks_base_source_value = "substring"\n', 1),
        ]:
            with self.subTest(text=text):
                self.write(self.layer / "layer.tfvars.jinja", text)
                with self.assertRaises(BaseSourceError) as failure:
                    preinit(self.ctx)
                self.assertIn(f"layer.tfvars.jinja:{line}", str(failure.exception))
                self.assertIn("including comments and examples", str(failure.exception))
                self.assertEqual(self.snapshot(), expected)
        self.command.assert_not_called()

    def test_comment_mentions_are_rejected_before_inline_jinja_runs(self):
        self.write(self.layer / "layer.tfvars.jinja", '/* {{ var.message }}\nstacks_base_source = "comment"\n*/\nmessage = "valid"\n')
        with self.assertRaisesRegex(BaseSourceError, "layer.tfvars.jinja:2"):
            preinit(self.ctx)
        self.assertFalse(self.ctx.work_dir.exists())
        self.command.assert_not_called()

    def test_setting_name_with_intervening_comments_is_rejected(self):
        self.write(self.layer / "layer.tfvars.jinja", 'stacks_base_source /* comment */ = "unused"\n')
        with self.assertRaisesRegex(BaseSourceError, "layer.tfvars.jinja:1"):
            preinit(self.ctx)

    def test_plain_variables_can_still_contain_nested_keys_and_example_text(self):
        self.write(self.layer / "layer.tfvars", 'nested = { stacks_base_source = "consumer data" }\nnote = "stacks_base_source is an example"\n')
        preinit(self.ctx)
        self.assertEqual(self.variables()["nested"]["stacks_base_source"], "consumer data")
        self.assertEqual(self.variables()["note"], "stacks_base_source is an example")

    def test_root_terraform_template_can_mention_the_setting(self):
        self.write(self.base / "main.tf", 'locals { note = "stacks_base_source"\n consumer = "{{ var.stacks_stack }}" }\n')
        preinit(self.ctx)
        code = (self.ctx.work_dir / "base_main.tf").read_text()
        self.assertIn('note = "stacks_base_source"', code)
        self.assertIn('consumer = "network"', code)

    def test_jinja_syntax_errors_are_detected_before_output_cleanup(self):
        preinit(self.ctx)
        expected = self.snapshot()
        for path in [self.root / "stacks" / "common.tf", self.stack / "options.tfvars.jinja", self.layer / "options.tfvars.jinja", self.base / "main.tf"]:
            with self.subTest(path=path):
                original = path.read_text() if path.exists() else None
                try:
                    self.write(path, "{% if true %}\n")
                    with self.assertRaisesRegex(BaseSourceError, "Invalid Jinja syntax"):
                        preinit(self.ctx)
                    self.assertEqual(self.snapshot(), expected)
                finally:
                    if original is None:
                        path.unlink()
                    else:
                        path.write_text(original)

    def test_syntax_checks_do_not_execute_lookup_helpers(self):
        self.write(self.layer / "layer.tfvars.jinja", 'example = "{{ output(\'example\', stack=\'other\') }}"\n')
        with preflight.check(self.ctx):
            pass
        self.command.assert_not_called()
        self.assertFalse(self.ctx.work_dir.exists())

    def test_dynamically_generated_selector_is_checked_when_rendered_config_is_read(self):
        self.write(self.layer / "layer.tfvars.jinja", '{{ "stacks_base_" ~ "source" }} = "unused"\n')
        with preflight.check(self.ctx):
            pass
        self.assertFalse(self.ctx.work_dir.exists())
        with self.assertRaises(BaseSourceError) as failure:
            preinit(self.ctx)
        self.assertIn("stacks.out/layer_layer.tfvars.jinja", str(failure.exception))
        self.assertFalse(self.ctx.variables_file.exists())

    def test_missing_conventional_base_does_not_remove_previous_output(self):
        preinit(self.ctx)
        expected = self.snapshot()
        shutil.rmtree(self.base)
        with self.assertRaisesRegex(BaseSourceError, "conventional stack base"):
            preinit(self.ctx)
        self.assertEqual(self.snapshot(), expected)

    def test_ignored_layer_code_and_hidden_base_variable_templates_stay_ignored(self):
        self.write(self.layer / "unused.tf", "{% if true %}\n")
        self.write(self.base / ".unused.tfvars.jinja", "{% if true %}\n")
        preinit(self.ctx)
        self.assertFalse((self.ctx.work_dir / "unused.tf").exists())
        self.assertEqual((self.ctx.work_dir / ".unused.tfvars.jinja").read_text(), "{% if true %}\n")

    def test_consumer_variables_keep_their_existing_scope_freedom(self):
        self.write(self.env / "env.tfvars", 'consumer_setting = "environment"\n')
        self.write(self.layer / "layer.tfvars.jinja", 'consumer_setting = "{{ var.consumer_setting }}-rendered"\n')
        preinit(self.ctx)
        self.assertEqual(self.variables()["consumer_setting"], "environment-rendered")
        self.assertEqual(self.variables()["stacks_environments"]["staging"]["consumer_setting"], "environment")
