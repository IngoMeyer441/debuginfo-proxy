#!/usr/bin/env python3

"""A simple proxy debuginfo server for Manjaro Linux."""

import argparse
import http.server
import logging
import os
import re
import shutil
import socket
import socketserver
import sys
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum, auto
from io import TextIOWrapper
from pathlib import Path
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


DEFAULT_PORT = 10081
DEFAULT_DEBUG_INFO_LIST_URL = (
    "https://raw.githubusercontent.com/IngoMeyer441/arch-debuginfo-archive/refs/heads/master/debug_info_list.txt"
)
DEFAULT_UPSTREAM_SERVER = "https://debuginfod.archlinux.org/"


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


class SystemdTCPServer(socketserver.TCPServer):
    """A TCP server which uses systemd's socket activation protocol.

    It uses a fallback server address if a systemd socket is not available.
    """

    def __init__(
        self, server_address_fallback: tuple[str, int], handler: type[http.server.BaseHTTPRequestHandler]
    ) -> None:
        """Initialize a new systemd TCP server. Use a systemd socket if available.

        :param server_address_fallback: tuple of (host, port) if no systemd socket is available
        :param handler: class for handling HTTP requests
        """
        if "LISTEN_FDS" in os.environ:
            systemd_socket = socket.fromfd(3, socket.AF_INET, socket.SOCK_STREAM)
            super().__init__(systemd_socket.getsockname(), handler, bind_and_activate=False)
            self.address_family = systemd_socket.family
            self.socket_type = systemd_socket.type
            self.socket = systemd_socket
            logger.info("Serving on systemd socket")
        else:
            self.allow_reuse_address = True
            super().__init__(server_address_fallback, handler)
            logger.info("Serving on port %d", self.server_address[1])


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    """Request handler class which proxies HTTP requests to the correct debuginfod location."""

    available_debug_infos: dict[str, DebugInfo] = {}
    debuginfo_path_re = re.compile(r"/buildid/([^/]+)/debuginfo")
    upstream_server: str = DEFAULT_UPSTREAM_SERVER

    @classmethod
    def set_available_debug_infos(cls, available_debug_infos: dict[str, DebugInfo]) -> None:
        """Set available debug infos for the next request."""
        cls.available_debug_infos = available_debug_infos

    @classmethod
    def set_upstream_server(cls, upstream_server: str) -> None:
        """Set upstream server for the next request."""
        cls.upstream_server = upstream_server

    def do_GET(self) -> None:
        """Process an incoming HTTP GET request."""

        def send_file_from_origin(buildid: str) -> None:
            logger.info('Sending file from origin with buildid "%s"', buildid)
            return proxy_file(self.available_debug_infos[buildid].url)

        def send_file_from_upstream(url_path: str) -> None:
            logger.info('Sending upstream file "%s"', url_path)
            url = urljoin(self.upstream_server, url_path)
            return proxy_file(url)

        def proxy_file(url: str) -> None:
            """Open a connection to the given URL and proxy the response to the client."""
            try:
                with urlopen(url) as resp:
                    self.send_response(resp.status)
                    for key, value in resp.getheaders():
                        if key.lower() not in ("transfer-encoding", "connection"):
                            self.send_header(key, value)
                    self.end_headers()
                    shutil.copyfileobj(resp, self.wfile)
            except HTTPError as e:
                self.send_error(e.code, e.reason)
            except OSError as e:
                self.send_error(502, f"Upstream error: {e}")

        parsed_url = urlparse(self.path)
        path_match = self.debuginfo_path_re.match(parsed_url.path)
        if path_match:
            buildid = path_match.group(1)
            if buildid in self.available_debug_infos:
                send_file_from_origin(buildid)
                return
        send_file_from_upstream(parsed_url.path)


def get_argumentparser() -> argparse.ArgumentParser:
    """Get the argument parser of the command line interface.

    :return: The argument parser
    """
    parser = argparse.ArgumentParser(
        description=dedent("""\
            %(prog)s is a simple proxy debuginfo server for Manjaro Linux. It fetches debuginfo files from a GitHub
            archive repository if available and otherwise from the upstream Arch server.
            Set the environment variable `DEBUGINFOD_URLS` to `http://localhost:10081` to use this server."""),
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
        "-p",
        "--port",
        action="store",
        default=DEFAULT_PORT,
        dest="port",
        type=int,
        help=f'port the debuginfo server should listen on (default: "{DEFAULT_PORT}")',
    )
    parser.add_argument(
        "-u",
        "--upstream",
        action="store",
        default=DEFAULT_UPSTREAM_SERVER,
        dest="upstream_server",
        help=f'URL of the upstream debuginfo server (default: "{DEFAULT_UPSTREAM_SERVER}")',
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


def run_server(args: argparse.Namespace) -> None:
    """Start the proxy server and block until the server is stopped."""
    logger.info("Getting the list of available debuginfo files...")
    with urlopen(args.debug_info_list_url) as resp:
        text_resp = TextIOWrapper(resp, encoding="utf-8")
        buildid_to_debuginfo = parse_build_id_list(text_resp)
    ProxyHandler.set_available_debug_infos(buildid_to_debuginfo)
    ProxyHandler.set_upstream_server(args.upstream_server)
    logger.info("Finished")
    with SystemdTCPServer(("", args.port), ProxyHandler) as httpd:
        httpd.serve_forever()


def main() -> None:
    """Run the main entry point."""
    args = parse_arguments()
    if args.print_version:
        print(f"{Path(sys.argv[0]).name}, version {__version__}")
        sys.exit(0)
    setup_stderr_logging(args.verbosity_level)
    run_server(args)


if __name__ == "__main__":
    main()
