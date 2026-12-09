import glob
import pathlib
from contextlib import contextmanager

import jinja2

from .. import helpers
from . import base
from . import git_source


def _error(ctx, path, message, line=None):
    label = path.relative_to(ctx.root_dir) if path.is_relative_to(ctx.root_dir) else path.name
    if line is not None:
        label = f"{label}:{line}"
    return base.BaseSourceError(f"{message}\n\nFile: {label}")


def read_variables(ctx, rendered=False):
    """Merge and decrypt environment, subenvironment, shared, stack and layer variables.

    Check each file for stacks_base_source before a later file can override it.
    With rendered=True, also read the rendered common_, stack_ and layer_
    variable templates from the output folder.
    """
    patterns = [
        ctx.env_dir.joinpath("env.tfvars"),
        ctx.subenv_dir.joinpath("*.tfvars") if ctx.subenv_dir else None,
        ctx.stacks_dir.joinpath("*.tfvars"),
        ctx.work_dir.joinpath("common_*.tfvars.jinja") if rendered else None,
        ctx.stack_dir.joinpath("*.tfvars"),
        ctx.work_dir.joinpath("stack_*.tfvars.jinja") if rendered else None,
        ctx.path.joinpath("*.tfvars"),
        ctx.work_dir.joinpath("layer_*.tfvars.jinja") if rendered else None,
    ]
    variables = {}
    for pattern in patterns:
        if pattern is not None:
            for name in sorted(glob.glob(str(pattern))):
                path = pathlib.Path(name)
                if path.is_file():
                    file_variables = helpers.hcl2_read([path], should_decrypt=False)
                    if base.STACKS_BASE_SOURCE_KEY in file_variables and (path.parent not in (ctx.stack_dir, ctx.path) or path.suffix != ".tfvars"):
                        raise _error(
                            ctx,
                            path,
                            f"{base.STACKS_BASE_SOURCE_KEY} cannot be defined in this file.\n\n"
                            "Move the setting to a plain .tfvars file directly in the stack or layer directory.",
                        )
                    variables = helpers.merge(variables, file_variables)
    if rendered:
        # Exclude stacks_base_source from the variables passed to Terraform.
        variables.pop(base.STACKS_BASE_SOURCE_KEY, None)
    return helpers.decrypt(variables)


def _check_template(ctx, path, environment, variable_template=False):
    """Check Jinja syntax and look for stacks_base_source in .tfvars.jinja files."""
    try:
        text = path.read_text()
        # Ask Jinja2 to catch errors such as a missing {% endif %}.
        environment.parse(text)
        if variable_template and base.STACKS_BASE_SOURCE_KEY in text:
            line = text.count("\n", 0, text.index(base.STACKS_BASE_SOURCE_KEY)) + 1
            raise _error(
                ctx,
                path,
                f"{base.STACKS_BASE_SOURCE_KEY} must not appear in a .tfvars.jinja file.\n\n"
                "Remove this text from the template, including comments and examples.\n"
                "Define the setting in a plain .tfvars file in the stack or layer directory.",
                line,
            )
    except jinja2.TemplateSyntaxError as error:
        raise _error(ctx, path, "Invalid Jinja syntax.\n\nCheck for missing or mismatched Jinja tags and braces.", error.lineno) from None
    except OSError:
        raise _error(ctx, path, "Cannot read template.\n\nCheck that the file exists and that you have permission to read it.") from None


def _check_destinations(ctx, source):
    """Reject base files or directories that would share an output name.
    """
    if not source.external:
        return
    destinations = set()
    for directory, patterns, prefix in [
        (ctx.stacks_dir, ["*.tf", "*.tfvars.jinja"], "common_"),
        (ctx.stack_dir, ["*.tfvars.jinja"], "stack_"),
        (ctx.path, ["*.tfvars.jinja"], "layer_"),
    ]:
        destinations.update(prefix + item.name for item in directory.iterdir() if item.is_file() and any(item.match(pattern) for pattern in patterns))
    for item in source.path.iterdir():
        name = f"base_{item.name}" if item.is_file() and item.match("*.tf") else item.name
        if name in destinations:
            raise base.BaseSourceError(
                "The external base conflicts with another file or directory in the generated output.\n\n"
                "Rename the conflicting base entry so each input has a unique output name.\n"
                "Root Terraform files receive the base_ prefix; support files and directories keep their names."
            )
        destinations.add(name)


@contextmanager
def check(ctx):
    """Reject missing base directories, conflicting output filenames and invalid Jinja syntax.
    """
    environments = {}
    for directory in ctx.envs_dir.iterdir():
        path = directory.joinpath("env.tfvars")
        if directory.is_dir() and path.is_file():
            environment_variables = helpers.hcl2_read([path], should_decrypt=False)
            if base.STACKS_BASE_SOURCE_KEY in environment_variables:
                raise _error(
                    ctx,
                    path,
                    f"{base.STACKS_BASE_SOURCE_KEY} cannot be defined in an environment's env.tfvars.\n\n"
                    "Move the setting to a plain .tfvars file directly in the stack or layer directory.",
                )
            environments[directory.name] = helpers.decrypt(environment_variables, must_decrypt=False)

    variables = read_variables(ctx)
    with git_source.acquire_base(ctx, variables) as source:
        if not source.path.is_dir():
            raise base.BaseSourceError(
                "The conventional stack base directory does not exist.\n\n"
                f"Create the stack's base directory, or set {base.STACKS_BASE_SOURCE_KEY} in a plain stack or layer .tfvars file."
            )
        _check_destinations(ctx, source)

        environment = jinja2.Environment()
        for directory, root_terraform, prefixed_templates in [(ctx.stacks_dir, True, True), (ctx.stack_dir, False, True), (ctx.path, False, True), (source.path, True, False)]:
            for path in directory.iterdir():
                variable_template = path.match("*.tfvars.jinja") and (prefixed_templates or not path.name.startswith("."))
                if path.is_file() and (variable_template or root_terraform and path.match("*.tf")):
                    _check_template(ctx, path, environment, variable_template=variable_template)

        variables.pop(base.STACKS_BASE_SOURCE_KEY, None)
        yield variables, environments, source
