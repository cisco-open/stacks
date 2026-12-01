import glob
import pathlib
import re

import jinja2

from .. import helpers
from . import base


# Inspect literal HCL attributes without interpreting Jinja or treating examples
# in comments, strings, heredocs, or nested objects as engine configuration.
_HCL_TOKENS = re.compile(
    r'(?P<ignored>\#[^\n]*|//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'
    r'<<-?(?P<label>[A-Za-z_][\w-]*)[ \t]*\n.*?^[ \t]*(?P=label)[ \t]*(?=\n|$))'
    r'|(?P<name>[^\W\d][\w-]*)|(?P<punctuation>[{}=])',
    re.MULTILINE | re.DOTALL,
)
_SOURCE_LOCATION = f"{base.STACKS_BASE_SOURCE_KEY} must not be defined here; use a plain .tfvars file in the stack or layer directory"


def _error(ctx, path, message, line=None):
    label = path.relative_to(ctx.root_dir) if path.is_relative_to(ctx.root_dir) else path.name
    return base.BaseSourceError(f"{message} ({label}{f':{line}' if line else ''})")


def read_variables(ctx, rendered=False):
    """Read the existing scope order, retaining file provenance for validation."""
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
                        raise _error(ctx, path, _SOURCE_LOCATION)
                    variables = helpers.merge(variables, file_variables)
    if rendered:
        # Source selection is engine metadata, rather than a Terraform input.
        variables.pop(base.STACKS_BASE_SOURCE_KEY, None)
    return helpers.decrypt(variables)


def _source_assignment(text):
    depth = 0
    previous = None
    for token in _HCL_TOKENS.finditer(text):
        value = token.group()
        if token.group("ignored") is not None:
            if not value.startswith(("#", "//", "/*")):
                previous = None
        elif token.group("name") is not None:
            previous = (value, token.start())
        else:
            if value == "=" and depth == 0 and previous and previous[0] == base.STACKS_BASE_SOURCE_KEY:
                return text.count("\n", 0, previous[1]) + 1
            depth = max(0, depth + (1 if value == "{" else -1 if value == "}" else 0))
            previous = None
    return None


def _check_template(ctx, path, environment, variable_template=False):
    try:
        text = path.read_text()
        environment.parse(text)
        if variable_template:
            chunks = []
            current_line = 1
            for line, kind, value in environment.lex(text):
                chunks.append("\n" * max(0, line - current_line))
                chunks.append(value if kind == "data" else re.sub(r"[^\n]", " ", value))
                current_line = line + value.count("\n")
            line = _source_assignment("".join(chunks))
            if line is not None:
                raise _error(ctx, path, _SOURCE_LOCATION, line)
    except jinja2.TemplateSyntaxError as error:
        raise _error(ctx, path, "Invalid Jinja syntax", error.lineno) from None
    except OSError:
        raise _error(ctx, path, "Cannot read template") from None


def _check_destinations(ctx, source):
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
            raise base.BaseSourceError("External base content conflicts with consumer code or another base destination")
        destinations.add(name)


def check(ctx):
    """Validate inputs before output cleanup, copying, or template execution.

    Only known engine controls have placement rules. This is not a schema for
    consumer Terraform variables, whose existing scope/merge behavior is retained.
    """
    environments = {}
    for directory in ctx.envs_dir.iterdir():
        path = directory.joinpath("env.tfvars")
        if directory.is_dir() and path.is_file():
            environment_variables = helpers.hcl2_read([path], should_decrypt=False)
            if base.STACKS_BASE_SOURCE_KEY in environment_variables:
                raise _error(ctx, path, f"{base.STACKS_BASE_SOURCE_KEY} must not be defined in an environment's env.tfvars; use a plain .tfvars file in the stack or layer directory")
            environments[directory.name] = helpers.decrypt(environment_variables, must_decrypt=False)

    variables = read_variables(ctx)
    source = base.resolve_base(ctx, variables)
    if not source.path.is_dir():
        raise base.BaseSourceError("The conventional stack base directory does not exist")
    _check_destinations(ctx, source)

    environment = jinja2.Environment()
    for directory, root_terraform, prefixed_templates in [(ctx.stacks_dir, True, True), (ctx.stack_dir, False, True), (ctx.path, False, True), (source.path, True, False)]:
        for path in directory.iterdir():
            variable_template = path.match("*.tfvars.jinja") and (prefixed_templates or not path.name.startswith("."))
            if path.is_file() and (variable_template or root_terraform and path.match("*.tf")):
                _check_template(ctx, path, environment, variable_template=variable_template)

    variables.pop(base.STACKS_BASE_SOURCE_KEY, None)
    return variables, environments, source
