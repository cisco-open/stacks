import pathlib
import re
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

import git

from . import base


@dataclass(frozen=True)
class GitSource:
    repository: str
    directory: pathlib.PurePosixPath
    ref: str


def parse_source(ctx, value):
    """Split git::<repository>//<directory>?ref=<revision> and check it before cloning."""
    location, query_separator, query = value.removeprefix("git::").partition("?")
    scheme_end = location.find("://")
    directory_separator = location.find("//", scheme_end + 3 if scheme_end >= 0 else 0)
    try:
        parameters = parse_qs(query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        parameters = {}
    if not query_separator or directory_separator <= 0 or set(parameters) != {"ref"} or len(parameters["ref"]) != 1 or not parameters["ref"][0].strip():
        raise base.BaseSourceError("Invalid Git base source.\n\nUse git::<repository>//<directory>?ref=<commit-tag-or-branch>.")

    repository = location[:directory_separator]
    directory_value = unquote(location[directory_separator + 2:])
    directory = pathlib.PurePosixPath(directory_value)
    ref = parameters["ref"][0]
    if not directory_value or directory.is_absolute() or ".." in directory.parts or "\\" in directory_value:
        raise base.BaseSourceError("Invalid Git base directory.\n\nUse a repository-relative directory after //, without parent traversal; use . for the repository root.")
    if repository.startswith("-") or ref.startswith("-") or any(ord(character) < 32 or ord(character) == 127 for character in repository + directory_value + ref):
        raise base.BaseSourceError("Invalid Git base source.\n\nUse a repository, directory and revision without control characters or option prefixes.")

    if "://" in repository:
        try:
            url = urlsplit(repository)
            valid = url.scheme in {"https", "http", "ssh", "git", "file"} and not url.query and not url.fragment
            credentials = url.password is not None or url.scheme in {"https", "http", "git", "file"} and url.username is not None
            valid = valid and (url.scheme == "file" or bool(url.hostname))
        except ValueError:
            valid, credentials = False, False
        if not valid or credentials:
            raise base.BaseSourceError("Invalid Git repository URL.\n\nUse HTTPS, SSH or a local Git repository, with authentication supplied by Git's credential helper or SSH agent.")
    elif re.match(r"(?:[^/@:\s]+@)?(?:\[[^\]]+\]|[^/:\s]+):[^:]", repository):
        # Accept SSH addresses such as git@example.com:team/bases.git without ssh://.
        pass
    else:
        try:
            repository = str(ctx.path.joinpath(repository).resolve())
        except (OSError, RuntimeError, ValueError):
            raise base.BaseSourceError("Cannot resolve the local Git repository path.\n\nCheck the repository path; relative paths are resolved from the consuming layer directory.") from None
    return GitSource(repository, directory, ref)


def _resolve_revision(repository, ref):
    candidates = [ref]
    if ref.startswith("refs/heads/"):
        candidates.append("refs/remotes/origin/" + ref.removeprefix("refs/heads/"))
    elif not ref.startswith("refs/"):
        candidates.append("refs/remotes/origin/" + ref)
    for candidate in candidates:
        try:
            return repository.git.rev_parse("--verify", "--end-of-options", f"{candidate}^{{commit}}")
        except git.GitCommandError:
            continue
    raise base.BaseSourceError("Cannot resolve the Git base revision.\n\nCheck that the requested commit, tag or branch exists in the repository.")


def _checkout(source, destination):
    try:
        with git.Repo.clone_from(source.repository, destination, no_checkout=True, env={"GIT_TERMINAL_PROMPT": "0"}) as repository:
            revision = _resolve_revision(repository, source.ref)
            tree = repository.tree(revision)
            try:
                for part in source.directory.parts:
                    tree = tree[part]
            except (KeyError, TypeError):
                tree = None
            if tree is None or tree.type != "tree":
                raise base.BaseSourceError("The Git revision does not contain the selected base directory.\n\nCheck the directory after //; it is relative to the repository root.")
            if any(item.type == "submodule" for item in tree.traverse()):
                raise base.BaseSourceError("The selected Git base contains Git submodules.\n\nInclude the required files directly in the base; Git submodule acquisition is not supported.")
            repository.git.checkout("--detach", revision)
            return revision
    except base.BaseSourceError:
        raise
    except (git.GitError, OSError, ValueError):
        # Do not print Git's command or error text: it may include passwords or tokens.
        raise base.BaseSourceError("Cannot acquire the Git base.\n\nCheck the repository address, network access and Git authentication.") from None


@contextmanager
def acquire_base(ctx, variables):
    """Use a local base directory or check out a Git revision in a temporary folder.

    Exiting with acquire_base(...) deletes the temporary Git checkout. preinit
    copies the base's Terraform files, modules and assets into its output
    folder before that block ends.
    """
    value = variables.get(base.STACKS_BASE_SOURCE_KEY)
    if not isinstance(value, str) or not value.startswith("git::"):
        yield base.resolve_base(ctx, variables)
        return

    source = parse_source(ctx, value)
    try:
        temporary_directory = tempfile.TemporaryDirectory(prefix="stacks-git-base-")
    except OSError:
        raise base.BaseSourceError("Cannot create a temporary Git checkout.\n\nCheck access permissions and available space in the system temporary directory.") from None
    with temporary_directory as temporary:
        checkout = pathlib.Path(temporary).resolve().joinpath("repository")
        revision = _checkout(source, checkout)
        try:
            # Delete .git from the temporary clone so it is not copied into stacks.out.
            shutil.rmtree(checkout.joinpath(".git"))
        except OSError:
            raise base.BaseSourceError("Cannot prepare the Git base snapshot.\n\nCheck access permissions for the system temporary directory.") from None
        selected = checkout.joinpath(*source.directory.parts)
        local = base.resolve_base(ctx, {base.STACKS_BASE_SOURCE_KEY: str(selected)})
        yield base.BaseSource(local.path, external=True, revision=revision)
