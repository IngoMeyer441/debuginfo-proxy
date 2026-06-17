# Debuginfod proxy for Manjaro Linux

## Motivation

As an Arch derivative, Manjaro uses the Arch debuginfod server <https://debuginfod.archlinux.org/> to retrieve debug
symbols for system packages. But since (stable) Manjaro is behind Arch, the debug symbols provided by the Arch
debuginfod server are often newer and don't match Manjaro's package versions anymore. This is a particular problem for
`glibc` because debugging tools like Valgrind cannot work at all if `glibc` debugging symbols are missing.

Since Manjaro does not host a custom central debuginfod server, the idea of this project is to provide a local
debuginfod proxy which fetches debuginfo from two sources:

- A GitHub repository which acts as an archive for Arch debuginfo files and
- from Arch's upstream server if no match could be found in the archive.

Currently, the [archive](https://github.com/IngoMeyer441/arch-debuginfo-archive) only hosts debuginfo files for the
glibc package since this the minimum requirement to run debugging tools like Valgrind at all. However, on request, it
would also be possible to add other packages as well.

## Installation and usage

- Create and install the Manjaro package:

  ```bash
  git clone https://github.com/IngoMeyer441/debuginfo-proxy
  cd debuginfo-proxy/packaging/debuginfo-proxy
  makepkg -si
  ```

- Enable and start the systemd socket:

  ```bash
  sudo systemctl enable --now debuginfo-proxy.socket
  ```

- Add the line

  ```bash
  export DEBUGINFOD_URLS="http://localhost:10081/"
  ```

  to one of your shell startup files (usually `~/.zshrc`).

- Open a fresh shell, start a debugging tool like Valgrind and check if the `debuginfo-proxy` service was activated and
  served debug info files:

  ```bash
  rm -rf ~/.cache/debuginfod_client
  valgrind /usr/bin/true
  systemctl status debuginfo-proxy.service
  ```
