"""Reject interpreter, ABI or import-path drift before using the production SDK."""
from pathlib import Path
import sys
import sysconfig


def require(condition):
    if not condition:
        raise SystemExit("Private Python verification failed")


def verify(root, sdk_installed):
    prefix = root / "python/usr"
    sdk = root / "sdk"
    stdlib = prefix / "lib/python3.12"
    site = sdk / "lib/python3.12/site-packages"
    launcher = prefix / "bin/python3.12"
    require(sys.flags.isolated and sys.flags.no_user_site)
    require(sys.version_info[:3] == (3, 12, 3))
    require(sysconfig.get_config_var("SOABI") == "cpython-312-x86_64-linux-gnu")
    require(sys.executable == str(sdk / "bin/python"))
    require(Path(sys.executable).resolve(strict=True) == launcher)
    require(Path(sys._base_executable).resolve(strict=True) == launcher)
    require(Path(sys.prefix) == Path(sys.exec_prefix) == sdk)
    require(Path(sys.base_prefix) == Path(sys.base_exec_prefix) == prefix)
    require(list(map(Path, sys.path)) == [
        prefix / "lib/python312.zip", stdlib, stdlib / "lib-dynload", site,
    ])
    require(Path(sysconfig.get_path("stdlib")) == stdlib)
    require(Path(sysconfig.get_path("platlib")) == site)

    # Exercise extension loading, TLS and the standard library used by pip and
    # the producer. DT_NEEDED resolution for *every* extension is checked at install.
    import _ssl
    import ssl
    import sqlite3
    import venv
    import zipfile
    for module in (_ssl, ssl, sqlite3, venv, zipfile):
        require(Path(module.__file__).resolve(strict=True).is_relative_to(stdlib))
    if sdk_installed:
        import boto3
        import botocore
        import dateutil
        import jmespath
        import s3transfer
        import six
        import urllib3
        for module in (boto3, botocore, dateutil, jmespath, s3transfer, six, urllib3):
            require(Path(module.__file__).resolve(strict=True).is_relative_to(site))

    mapped = set()
    for line in Path("/proc/self/maps").read_text().splitlines():
        fields = line.split(maxsplit=5)
        if "x" in fields[1] and len(fields) == 6 and fields[5].startswith("/"):
            mapped.add(Path(fields[5]).resolve(strict=True))
    require(prefix / "bin/python3.12.elf" in mapped)
    require(prefix / "lib/x86_64-linux-gnu/ld-linux-x86-64.so.2" in mapped)
    require(all(path.is_relative_to(prefix) for path in mapped))


if __name__ == "__main__":
    require(len(sys.argv) == 3 and sys.argv[2] in ("base", "sdk"))
    verify(Path(sys.argv[1]), sys.argv[2] == "sdk")
