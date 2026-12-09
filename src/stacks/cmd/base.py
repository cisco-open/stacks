import pathlib
import shutil
from dataclasses import dataclass

import click

from .. import helpers


STACKS_BASE_SOURCE_KEY = "stacks_base_source"
RESERVED_NAMES = {".git", ".terraform", ".terraformrc", ".terraform.lock.hcl", "stacks.tf.json", "zzz.auto.tfvars.json", "terraform.tfstate", "terraform.tfstate.backup"}


class BaseSourceError(click.ClickException, ValueError):
    """Show a short CLI error message; callers can also catch it as ValueError."""


@dataclass(frozen=True)
class BaseSource:
    path: pathlib.Path
    external: bool = False
    revision: str | None = None


def resolve_base(ctx, variables):
    """Use the local path in stacks_base_source, or the stack's base/ when unset."""
    if STACKS_BASE_SOURCE_KEY not in variables:
        return BaseSource(ctx.base_dir)

    value = variables[STACKS_BASE_SOURCE_KEY]
    if not isinstance(value, str) or not value.strip():
        raise BaseSourceError(
            f"{STACKS_BASE_SOURCE_KEY} must be a nonempty directory path.\n\n"
            "Set it to a local directory in a plain .tfvars file in the stack or layer directory."
        )
    if value.startswith(("git::", "https://", "http://", "ssh://", "git@", "file://")):
        raise BaseSourceError(
            f"{STACKS_BASE_SOURCE_KEY} requires a local path or an explicit Git source.\n\n"
            "Use git::<repository>//<directory>?ref=<revision> for a Git base."
        )

    try:
        path = pathlib.Path(value)
        if not path.is_absolute():
            path = ctx.path.joinpath(path)
        path = path.resolve(strict=True)
        work_dir = ctx.work_dir.resolve()
        if not path.is_dir():
            raise OSError()
    except (OSError, RuntimeError, ValueError):
        # Do not print stacks_base_source or the filesystem error: either may contain credentials.
        raise BaseSourceError(
            f"Cannot open the base directory selected by {STACKS_BASE_SOURCE_KEY}.\n\n"
            "Check that the path points to an existing, readable directory.\n"
            "Relative paths are resolved from the consuming layer directory."
        ) from None

    if path.is_relative_to(work_dir) or work_dir.is_relative_to(path):
        raise BaseSourceError(
            "The selected base overlaps the output directory.\n\n"
            "Keep the base and output directories separate; neither may contain the other."
        )
    if ctx.work_dir.is_symlink():
        raise BaseSourceError(
            "The output directory is a symbolic link.\n\n"
            "Use a regular output directory when selecting an external base."
        )

    try:
        for item in path.rglob("*"):
            if item.is_symlink() or not (item.is_file() or item.is_dir()):
                raise BaseSourceError(
                    "The external base contains symbolic links or special files.\n\n"
                    "Use regular files and directories only; replace symbolic links with copies of their targets."
                )
        for item in path.iterdir():
            if item.name in RESERVED_NAMES or item.name.endswith(".tfvars.jinja") and item.name.startswith(("common_", "stack_", "layer_")):
                raise BaseSourceError(
                    "The external base contains reserved output or configuration names.\n\n"
                    "Select a directory containing only base code and support files.\n"
                    "Exclude Git/Terraform metadata, state files, generated Stacks files,\n"
                    "and variable templates prefixed with common_, stack_, or layer_."
                )
    except OSError:
        raise BaseSourceError(
            "Cannot read files in the external base directory.\n\n"
            "Check read and directory access permissions for the base and its contents."
        ) from None

    return BaseSource(path, external=True)


def copy_base(ctx, source):
    """Copy the base's Terraform files, modules and assets into the output folder.

    Add base_ to root .tf filenames; preserve other filenames and subdirectories.
    """
    for item in source.path.iterdir():
        destination = ctx.work_dir.joinpath(item.name)
        if item.is_dir():
            shutil.copytree(item, destination, dirs_exist_ok=True)
        elif item.is_file() and not item.match("*.tf"):
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, destination)
    helpers.copy_files(source.path, ctx.work_dir, include=["*.tf"], prefix="base_")
