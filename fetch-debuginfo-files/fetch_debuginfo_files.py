#!/usr/bin/env python3

"""Fetch debug info files from Arch Linux's debuginfod server and store them in a Git repository."""

import argparse
import http.client
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import Enum, auto
from io import TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from typing import IO
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import urlopen

with suppress(ImportError):
    from yacl import setup_colored_stderr_logging

__author__ = "Ingo Meyer"
__email__ = "IJ_M@gmx.de"
__copyright__ = "Copyright © 2026 Ingo Meyer. All rights reserved."
__license__ = "MIT"
__version_info__ = (0, 1, 0)
__version__ = ".".join(map(str, __version_info__))

logger = logging.getLogger(__name__)


PACKAGE_URL_TEMPLATE = "https://archlinux.org/packages/core/x86_64/{package_name}/download/"
DEFAULT_DEBUG_INFO_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/IngoMeyer441/arch-debuginfo-archive/buildid-{buildid}/debuginfo"
)
DEFAULT_DEBUG_INFO_LIST_URL = (
    "https://raw.githubusercontent.com/IngoMeyer441/arch-debuginfo-archive/refs/heads/master/debug_info_list.txt"
)
DEFAULT_DEBUG_INFO_GIT_URL = "ssh://git@github.com/IngoMeyer441/arch-debuginfo-archive.git"
DEFAULT_DEBUG_INFO_UPSTREAM_SERVER = "https://debuginfod.archlinux.org/"


@dataclass
class DebugInfo:
    """Represents all attributes of a debuginfo file."""

    build_id: str
    url: str
    package_name: str | None
    file_path: str | None
    version: str | None


class Verbosity(Enum):
    """Valid verbosity levels."""

    QUIET = auto()
    ERROR = auto()
    WARN = auto()
    VERBOSE = auto()
    DEBUG = auto()


def parse_build_id_list(f: IO[str]) -> dict[str, DebugInfo]:
    """Parse a list of available debug info build ids from a given file-like object.

    The file must contain blocks consisting of lines of key:value pairs, like this:

    .. code-block:: text

        PackageName: glibc
        FilePath: /usr/lib/ld-linux-x86-64.so.2
        BuildID: 00533e02b9fd7c40dde8cbc3b1bd4d71848cfb40
        Version: 2.43+r22+g8362e8ce10b2-1
        URL: https://raw.githubusercontent.com/IngoMeyer441/arch-debuginfo-archive/buildid-00533e02/debuginfo

        PackageName: glibc
        FilePath: /usr/lib/ld-linux-x86-64.so.2
        BuildID: 8f271b1884fa6225b5ac96a6bcb7326a5f1f25ec
        Version: 2.43+r22+g8362e8ce10b2-2
        URL: https://raw.githubusercontent.com/IngoMeyer441/arch-debuginfo-archive/buildid-8f271b18/debuginfo


    Blocks must be separated by at least one empty line. Keys are case insensitive. Only `BuildID` and `URL` are
    required, `PackageName`, `FilePath`, and `Version` are optional.

    :param f: File-like object containing the package list
    :return: dictionary mapping build ids to debug info objects
    """
    buildid_to_debuginfo: dict[str, DebugInfo] = {}
    block_key_value_pairs: dict[str, str] = {}
    while True:
        line = f.readline()
        if not line.strip():
            if "buildid" in block_key_value_pairs and "url" in block_key_value_pairs:
                buildid = block_key_value_pairs["buildid"]
                url = block_key_value_pairs["url"]
                package_name = block_key_value_pairs.get("packagename")
                file_path = block_key_value_pairs.get("filepath")
                version = block_key_value_pairs.get("version")
                buildid_to_debuginfo[buildid] = DebugInfo(
                    build_id=buildid,
                    url=url,
                    package_name=package_name,
                    file_path=file_path,
                    version=version,
                )
            if not line:
                break
            block_key_value_pairs = {}
            continue
        key, value = line.strip().split(":", 1)
        block_key_value_pairs[key.strip().lower()] = value.strip()

    return buildid_to_debuginfo


@contextmanager
def https_connection(host: str) -> Generator[http.client.HTTPSConnection]:
    """Return an HTTPS connection which can be handled by a `with` statement."""
    connection = http.client.HTTPSConnection(host)
    try:
        yield connection
    finally:
        connection.close()


def head(url: str) -> tuple[int, dict[str, str]]:
    """Send a HEAD request to the given URL and return the response status and headers."""
    parsed_url = urlparse(url)
    if parsed_url.scheme != "https":
        raise ValueError(f"Unsupported scheme {parsed_url.scheme}")
    # Use the low level `http.client` since `urllib.request` doesn't support to deactivate redirects in a simple way
    with https_connection(parsed_url.netloc) as connection:
        connection.request("HEAD", parsed_url.path)
        response = connection.getresponse()
        return response.status, dict(response.headers.items())


class Git:
    """A simple wrapper around the `git` command. The constructor takes default arguments for the `run` method."""

    def __init__(self, repo_path: Path | str | None = None, ssh_command: str | None = None):
        """Construct a new Git command runner. The constructor arguments are defaults for the `run` method.

        :param repo_path: The path of the Git directory, defaults to None
        :param ssh_command: Custom ssh command to be used by `git`, defaults to None
        """
        self._repo_path = repo_path
        self._ssh_command = ssh_command

    @property
    def repo_path(self) -> Path:
        """Return the path to the git repository."""
        return Path(self._repo_path if self._repo_path is not None else ".")

    def run(self, cmd: str | list[str], cwd: Path | str | None = None, ssh_command: str | None = None) -> str:
        """Run a git command as separate process.

        :param cmd: The git command to run (like `git cmd` on the command line)
        :param cwd: The working directory, defaults to the repository path
        :param ssh_command: Custom ssh command to be used by `git`, defaults to None
        :return: The git command output (stdout)
        """
        if isinstance(cmd, str):
            cmd = shlex.split(cmd)
        if cwd is None:
            cwd = self._repo_path
        if ssh_command is None:
            ssh_command = self._ssh_command
        env = os.environ.copy()
        if ssh_command:
            env["GIT_SSH_COMMAND"] = ssh_command
            logger.debug('Using SSH command: "%s"', ssh_command)
        logger.debug('Running git command: "%s"', " ".join(cmd))
        completed_process = subprocess.run(
            ["git", *cmd],
            check=True,
            capture_output=True,
            text=True,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
        )
        return completed_process.stdout


def extract_buildids_from_package(package_url: str) -> set[tuple[str, str]]:
    """Extract all build ids from all elf files in the given package.

    :param package_url: URL to a pacman package
    :return: set of tuples (file path, build id)
    """
    paths_and_buildids: set[tuple[str, str]] = set()
    with TemporaryDirectory() as tmpdir_str:
        tmpdir = Path(tmpdir_str)
        with urlopen(package_url) as response, tarfile.open(fileobj=response, mode="r|zst") as tar:
            tar.extractall(tmpdir, filter="data")
        for dirpath, _, filenames in tmpdir.walk(follow_symlinks=False):
            for filename in filenames:
                if (dirpath / filename).is_symlink():
                    continue
                completed_process = subprocess.run(
                    ["readelf", "-n", str(dirpath / filename)], check=False, capture_output=True, text=True
                )
                if completed_process.returncode != 0:
                    continue
                for line in completed_process.stdout.splitlines():
                    line = line.strip()
                    if not line.startswith("Build ID:"):
                        continue
                    logger.info(
                        'Found build id "%s" in "%s"',
                        line.split(":", 1)[1].strip(),
                        dirpath.relative_to(tmpdir) / filename,
                    )
                    paths_and_buildids.add(
                        (f"/{dirpath.relative_to(tmpdir) / filename}", line.split(":", 1)[1].strip())
                    )
    return paths_and_buildids


def add_buildid_to_git(buildid: str, git: Git, upstream_server: str, main_branch: str) -> None:
    """Create an orphan commit for the given build id by fetching the debuginfo file and create a tag for it."""
    git.run(["switch", "--orphan", "tmp"])
    with (
        urlopen(urljoin(upstream_server, f"buildid/{buildid}/debuginfo")) as resp,
        (git.repo_path / "debuginfo").open("wb") as f,
    ):
        logger.info('Downloading debuginfo file with build id "%s"', buildid)
        shutil.copyfileobj(resp, f)
    git.run(["add", "debuginfo"])
    git.run(["commit", "-m", f"Add debuginfo file with build id {buildid}"])
    git.run(["tag", "-a", f"buildid-{buildid}", "-m", buildid])
    git.run(["switch", main_branch])
    git.run(["branch", "-D", "tmp"])
    logger.info('Added debuginfo file with build id "%s" to Git', buildid)


def add_debug_info_list_to_git(buildid_to_debuginfo: dict[str, DebugInfo], git: Git, main_branch: str) -> None:
    """Update the debug info list in the given git repository."""
    git.run(["switch", main_branch])
    with (git.repo_path / "debug_info_list.txt").open("w") as f:
        for debuginfo in sorted(buildid_to_debuginfo.values(), key=lambda d: (d.package_name, d.version, d.file_path)):
            if debuginfo.package_name:
                print(f"PackageName: {debuginfo.package_name}", file=f)
            if debuginfo.file_path:
                print(f"FilePath: {debuginfo.file_path}", file=f)
            print(f"BuildID: {debuginfo.build_id}", file=f)
            if debuginfo.version:
                print(f"Version: {debuginfo.version}", file=f)
            print(f"URL: {debuginfo.url}", file=f)
            print(file=f)
    git.run(["add", "debug_info_list.txt"])
    git.run(["commit", "-m", "Update debuginfo list for latest tags"])
    logger.info("Updated debug info list in the Git repository")


def get_argumentparser() -> argparse.ArgumentParser:
    """Get the argument parser of the command line interface.

    :return: The argument parser
    """
    parser = argparse.ArgumentParser(
        description=dedent("""\
            %(prog)s reads a list of debuginfo files from a GitHub archive repository and checks if new debuginfo files
            are available for the packages in the repository. If new debuginfo files are found, they are added to the
            repository."""),
    )
    parser.add_argument(
        "-g",
        "--git",
        action="store",
        default=DEFAULT_DEBUG_INFO_GIT_URL,
        dest="git_url",
        help=f'URL to the Git repository archive with debug info files (default: "{DEFAULT_DEBUG_INFO_GIT_URL}")',
    )
    parser.add_argument(
        "-l",
        "--debug-info-list",
        action="store",
        default=DEFAULT_DEBUG_INFO_LIST_URL,
        dest="debug_info_list_url",
        help=f'URL to the list of available debug info files (default: "{DEFAULT_DEBUG_INFO_LIST_URL}")',
    )
    parser.add_argument(
        "-s",
        "--ssh-command",
        action="store",
        default=None,
        dest="ssh_command",
        help=(
            "custom ssh command to be invoked by Git, can be used to specify extra SSH options "
            "(e.g. `ssh -i /path/to/ssh_key`)"
        ),
    )
    parser.add_argument(
        "-p",
        "--packages",
        action="store",
        dest="packages",
        nargs="*",
        help=(
            "the packages to check (if omitted, all packages referenced in "
            f'"{DEFAULT_DEBUG_INFO_LIST_URL}" are checked)'
        ),
    )
    parser.add_argument(
        "-t",
        "--url-template",
        action="store",
        default=DEFAULT_DEBUG_INFO_URL_TEMPLATE,
        dest="url_template",
        help=f'template for the URL of a debuginfo file (default: "{DEFAULT_DEBUG_INFO_URL_TEMPLATE}")',
    )
    parser.add_argument(
        "-u",
        "--upstream",
        action="store",
        default=DEFAULT_DEBUG_INFO_UPSTREAM_SERVER,
        dest="upstream_server",
        help=f'URL of the upstream debuginfo server (default: "{DEFAULT_DEBUG_INFO_UPSTREAM_SERVER}")',
    )
    parser.add_argument(
        "-V",
        "--version",
        action="store_true",
        dest="print_version",
        help="print the version number and exit",
    )
    verbosity_group = parser.add_mutually_exclusive_group()
    verbosity_group.add_argument("-q", "--quiet", action="store_true", dest="quiet", help="be quiet")
    verbosity_group.add_argument("--error", action="store_true", dest="error", help="print only error messages")
    verbosity_group.add_argument("-v", "--verbose", action="store_true", dest="verbose", help="be verbose")
    verbosity_group.add_argument("--debug", action="store_true", dest="debug", help="print debug messages")
    return parser


def parse_arguments() -> argparse.Namespace:
    """Parse the command line arguments.

    :return: The parsed command line arguments
    :raises argparse.ArgumentError: Can raise an ArgumentError if the command line arguments are invalid
    """
    parser = get_argumentparser()
    args = parser.parse_args()

    if args.print_version:
        return args

    args.verbosity_level = (
        Verbosity.QUIET
        if args.quiet
        else (
            Verbosity.ERROR
            if args.error
            else Verbosity.VERBOSE if args.verbose else Verbosity.DEBUG if args.debug else Verbosity.WARN
        )
    )

    return args


def setup_stderr_logging(verbosity_level: Verbosity) -> None:
    """Set up the logging for stderr depending on the chose verbosity level.

    :param verbosity_level: The verbosity level to use for the logger. Quiet disables the output handlers completely.
    :raises NotImplementedError: Raises if the verbosity level is not implemented (internal error)
    """
    if verbosity_level is Verbosity.QUIET:
        logging.getLogger().handlers = []
        return
    if verbosity_level is Verbosity.WARN:
        level = logging.WARNING
    elif verbosity_level is Verbosity.VERBOSE:
        level = logging.INFO
    elif verbosity_level is Verbosity.DEBUG:
        level = logging.DEBUG
    else:
        raise NotImplementedError(f'The verbosity level "{verbosity_level}" is not implemented')
    if "setup_colored_stderr_logging" in globals():
        logging.basicConfig(level=level)
        setup_colored_stderr_logging(format_string="[%(levelname)s] %(message)s")
    else:
        logging.basicConfig(level=level, format="[%(levelname)s] %(message)s")


def update_debug_info(args: argparse.Namespace) -> None:
    """Update debug info files for all packages in the debug info repository."""
    buildid_to_debuginfo: dict[str, DebugInfo] = {}
    try:
        with urlopen(args.debug_info_list_url) as resp:
            text_resp = TextIOWrapper(resp, encoding="utf-8")
            buildid_to_debuginfo = parse_build_id_list(text_resp)
    except HTTPError:
        if args.packages is None:
            logger.error('Could not fetch debug-info list from "%s"', args.debug_info_list_url)
            raise
        logger.warning(
            'Could not fetch debug info list from "%s" but packages specified, continuing...', args.debug_info_list_url
        )
    packages_to_check = (
        {v.package_name for v in buildid_to_debuginfo.values() if v.package_name}
        if args.packages is None
        else set(args.packages)
    )
    package_version_re = re.compile(r".*/[^-]+-(.*)-[^/]*")
    with TemporaryDirectory() as tmpdir:
        local_git_repo_path = Path(tmpdir) / "repo"
        git = Git(repo_path=local_git_repo_path, ssh_command=args.ssh_command)
        git.run(["clone", "--depth=1", args.git_url, "repo"], cwd=(local_git_repo_path / "..").resolve())
        default_ref = git.run(["symbolic-ref", "HEAD"]).strip()
        ref_match = re.match(r"refs/heads/(.*)", default_ref)
        assert ref_match is not None
        default_branch = ref_match.group(1)
        found_new_buildids = False
        for package_name in packages_to_check:
            logger.debug('Checking package "%s"', package_name)
            status, headers = head(PACKAGE_URL_TEMPLATE.format(package_name=package_name))
            package_url = headers["Location"]
            if status >= 400:
                logger.debug('Got HTTP error %d for package "%s", skipping...', package_name)
                continue
            if package_version_match := package_version_re.match(package_url):
                package_version = package_version_match.group(1)
                if any(
                    debuginfo.package_name == package_name and debuginfo.version == package_version
                    for debuginfo in buildid_to_debuginfo.values()
                ):
                    logger.debug(
                        'Package "%s" already has debuginfo for version "%s", skipping...',
                        package_name,
                        package_version,
                    )
                    continue
            paths_and_buildids = extract_buildids_from_package(package_url)
            for filepath, buildid in paths_and_buildids:
                if buildid in buildid_to_debuginfo:
                    continue
                logger.debug('Adding buildid %s for file "%s"', buildid, filepath)
                add_buildid_to_git(buildid, git, args.upstream_server, main_branch=default_branch)
                buildid_to_debuginfo[buildid] = DebugInfo(
                    build_id=buildid,
                    url=args.url_template.format(buildid=buildid),
                    package_name=package_name,
                    file_path=filepath,
                    version=package_version,
                )
                found_new_buildids = True
        if found_new_buildids:
            logger.info("Adding new debuginfo files to git repository")
            add_debug_info_list_to_git(buildid_to_debuginfo, git, default_branch)
            git.run(["push", "origin", "--tags"])
            git.run(["push", "origin", default_branch])
        else:
            logger.debug("No new debuginfo files found")


def main() -> None:
    """Run the main entry point."""
    args = parse_arguments()
    if args.print_version:
        print(f"{Path(sys.argv[0]).name}, version {__version__}")
        sys.exit(0)
    setup_stderr_logging(args.verbosity_level)
    update_debug_info(args)


if __name__ == "__main__":
    main()
