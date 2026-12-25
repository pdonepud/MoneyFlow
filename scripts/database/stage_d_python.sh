#!/usr/bin/env bash
# Install the approved Noble AMD64 runtime under the disposable job root.
# No maintainer scripts, privileged mounts, system installs or host interpreter.
set -euo pipefail
umask 077
scripts=$(cd "$(dirname "$0")" && pwd -P)
root=$1
[[ "$(realpath "$root")" == "$root" && "$(stat -c '%a:%u' "$root")" == "700:$(id -u)" ]]
prefix="$root/python"
mkdir -m 700 -- "$prefix"
snapshot=https://snapshot.ubuntu.com/ubuntu/20261223T000000Z
while read -r hash file; do
  curl --proto '=https' --tlsv1.2 -fsSL --retry 3 "$snapshot/$file" -o "$prefix/package.deb"
  printf '%s  %s\n' "$hash" "$prefix/package.deb" | sha256sum --check --status
  dpkg-deb -x "$prefix/package.deb" "$prefix"
  rm -- "$prefix/package.deb"
done < "$scripts/stage_d_python.lock"

bin="$prefix/usr/bin"
stdlib="$prefix/usr/lib/python3.12"
libs="$prefix/usr/lib/x86_64-linux-gnu"
loader="$libs/ld-linux-x86-64.so.2"
# Debian normally links its site customization to /etc. This private runtime
# does not load distribution or user site hooks. The development linker stub
# is unused (the interpreter is not linked against libpython).
rm -f -- "$stdlib/sitecustomize.py" "$stdlib/config-3.12-x86_64-linux-gnu/libpython3.12.so"
find "$stdlib" "$libs" -type l -print0 > "$prefix/links"
while IFS= read -r -d '' link; do
  [[ "$(realpath -e "$link")" == "$prefix/"* ]]
done < "$prefix/links"
rm -- "$prefix/links"

# Verify actual ELF resolution for the executable and every extension, before
# starting CPython. A dependency found through the host loader's default
# search directories is a preparation failure.
for elf in "$bin/python3.12" "$stdlib"/lib-dynload/*.so; do
  resolved=$("$loader" --inhibit-cache --library-path "$libs" --list "$elf")
  awk -v libs="$libs/" '
    $1 == "statically" && $2 == "linked" && NF == 2 {found++; next}
    /=>/ { if (index($3,libs) != 1) exit 1; found++ ; next }
    $1 ~ /^linux-vdso[.]so/ {next}
    index($1,libs) == 1 {next}
    {exit 1}
    END {if (!found) exit 1}
  ' <<< "$resolved"
done

# Keep the ELF unchanged. argv[0] identifies the launcher so venv symlinks
# and subprocesses using sys.executable re-enter the same private loader.
mv -- "$bin/python3.12" "$bin/python3.12.elf"
# The launcher can inherit a phase handoff. Only Bash builtins precede exec;
# no path-resolution helper receives that environment.
{
  printf '%s\n' '#!/bin/bash -p' 'set -eu'
  printf '%s\n' '[[ ! -s /etc/ld.so.preload && -z ${LD_PRELOAD:-} && -z ${LD_AUDIT:-} && -z ${LD_LIBRARY_PATH:-} ]]'
  printf 'export OPENSSL_MODULES=%q\n' "$libs/ossl-modules"
  printf 'exec %q --inhibit-cache --library-path %q --argv0 "$0" %q "$@"\n' "$loader" "$libs" "$bin/python3.12.elf"
} > "$bin/python3.12"
chmod 700 "$bin/python3.12"
ln -s python3.12 "$bin/python3"
