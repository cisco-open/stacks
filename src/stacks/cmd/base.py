import pathlib
import shutil
from dataclasses import dataclass

from .. import helpers


STACKS_BASE_SOURCE_KEY = "stacks_base_source"
RESERVED_NAMES = {".git", ".terraform", ".terraformrc", ".terraform.lock.hcl", "stacks.tf.json", "zzz.auto.tfvars.json", "terraform.tfstate", "terraform.tfstate.backup"}


class BaseSourceError(ValueError):
    pass


@dataclass(frozen=True)
class BaseSource:
    path: pathlib.Path
    external: bool = False


def resolve_base(ctx, variables):
    """Select a base without changing consumer paths or the working directory."""
    if STACKS_BASE_SOURCE_KEY not in variables:
        return BaseSource(ctx.base_dir)

    value = variables[STACKS_BASE_SOURCE_KEY]
    if not isinstance(value, str) or not value.strip():
        raise BaseSourceError(f"{STACKS_BASE_SOURCE_KEY} must be a nonempty local directory path")
    if value.startswith(("git::", "https://", "http://", "ssh://", "git@", "file://")):
        raise BaseSourceError(f"{STACKS_BASE_SOURCE_KEY} currently supports local directories only")

    try:
        path = pathlib.Path(value)
        if not path.is_absolute():
            path = ctx.path.joinpath(path)
        path = path.resolve(strict=True)
        work_dir = ctx.work_dir.resolve()
        if not path.is_dir():
            raise OSError()
    except (OSError, RuntimeError, ValueError):
        # Do not echo the selector or filesystem exceptions, which may contain credentials.
        raise BaseSourceError(f"{STACKS_BASE_SOURCE_KEY} must select an existing readable directory") from None

    if path.is_relative_to(work_dir) or work_dir.is_relative_to(path):
        raise BaseSourceError(f"{STACKS_BASE_SOURCE_KEY} must not overlap the output directory")
    if ctx.work_dir.is_symlink():
        raise BaseSourceError("External bases require an output directory that is not a symbolic link")

    try:
        for item in path.rglob("*"):
            if item.is_symlink() or not (item.is_file() or item.is_dir()):
                raise BaseSourceError("External bases may contain only regular files and directories; symbolic links are unsupported")
        for item in path.iterdir():
            if item.name in RESERVED_NAMES or item.name.endswith(".tfvars.jinja") and item.name.startswith(("common_", "stack_", "layer_")):
                raise BaseSourceError("External bases must not contain reserved output or configuration names")
    except OSError:
        raise BaseSourceError("Cannot read the external base directory") from None

    return BaseSource(path, external=True)


def copy_base(ctx, source):
    """Materialize a selected base using the existing root and support-file layout."""
    for item in source.path.iterdir():
        destination = ctx.work_dir.joinpath(item.name)
        if item.is_dir():
            shutil.copytree(item, destination, dirs_exist_ok=True)
        elif item.is_file() and not item.match("*.tf"):
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, destination)
    helpers.copy_files(source.path, ctx.work_dir, include=["*.tf"], prefix="base_")
