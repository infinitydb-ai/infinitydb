"""Build a platform wheel with the compiled Rust engine bundled inside.

The binding is a C ABI shared library loaded through ``ctypes``, so the wheel
does not depend on a Python ABI: one ``libinfinity_engine`` per OS/architecture
is tagged ``py3-none-<platform>`` and works on every Python >= 3.10.

    python scripts/build_wheel.py [--out dist] [--no-cargo]
        [--platform-tag manylinux_2_28_x86_64] [--lib-path path/to/lib]

The script uses only the standard library (``zipfile`` + ``tomllib``). By
default it emits the host tag (``linux_<arch>`` on Linux). CI passes
``--platform-tag`` with the tag of the build container or runner, for example
``manylinux_2_28_x86_64`` inside ``quay.io/pypa/manylinux_2_28_x86_64``,
``macosx_11_0_arm64`` on an arm64 Mac and ``win_amd64`` on Windows. PyPI
rejects the plain ``linux_<arch>`` tag, so a Linux wheel needs the manylinux
tag of the container it was built in (see ``.github/workflows/release-wheels.yml``).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[1]
CRATE = ROOT / "rust" / "infinity-engine"

_LIB_BY_SYSTEM = {
    "linux": "libinfinity_engine.so",
    "darwin": "libinfinity_engine.dylib",
    "win32": "infinity_engine.dll",
}


def wheel_platform_tag(sys_platform: str | None = None, system: str | None = None) -> str:
    """Map ``sysconfig.get_platform()`` to a wheel platform tag."""
    plat = sys_platform or sysconfig.get_platform()
    sys_name = system or sys.platform
    if sys_name.startswith("linux"):
        arch = plat.split("-", 1)[1] if "-" in plat else plat
        return f"linux_{arch}"
    if sys_name == "darwin":
        return plat.replace("-", "_").replace(".", "_")
    if sys_name.startswith("win"):
        arch = plat.split("-", 1)[1] if "-" in plat else plat
        return "win_amd64" if arch == "amd64" else f"win_{arch}"
    raise ValueError(f"unsupported platform: {plat!r}")


def native_library_name(system: str | None = None) -> str:
    sys_name = system or sys.platform
    for prefix, name in _LIB_BY_SYSTEM.items():
        if sys_name.startswith(prefix):
            return name
    raise ValueError(f"unsupported platform: {sys_name!r}")


def _normalise_dist(name: str) -> str:
    return name.replace("-", "_").replace(".", "_")


def _project_metadata() -> dict:
    with open(ROOT / "pyproject.toml", "rb") as handle:
        return tomllib.load(handle)


def _find_or_build_library(run_cargo: bool) -> Path:
    target = CRATE / "target" / "release"
    lib_name = native_library_name()
    candidate = target / lib_name
    if run_cargo or not candidate.is_file():
        if not shutil.which("cargo"):
            raise SystemExit(
                f"{candidate} is missing and cargo is not on PATH; build the crate first "
                "(cargo build --release in rust/infinity-engine)"
            )
        subprocess.run(["cargo", "build", "--release"], cwd=CRATE, check=True)
    if not candidate.is_file():
        raise SystemExit(f"expected native library at {candidate} after build")
    return candidate


def _hash_bytes(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    return "sha256=" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_wheel(
    out_dir: Path,
    *,
    run_cargo: bool = True,
    platform_tag: str | None = None,
    library: Path | None = None,
) -> Path:
    meta = _project_metadata()["project"]
    name = meta["name"]
    version = meta["version"]
    requires_python = meta.get("requires-python", ">=3.10")
    scripts: dict[str, str] = meta.get("scripts", {})
    platform_tag = platform_tag or wheel_platform_tag()
    lib_name = native_library_name()
    if library is None:
        library = _find_or_build_library(run_cargo)
    elif not library.is_file():
        raise SystemExit(f"native library not found at {library}")

    dist = _normalise_dist(name)
    dist_info = f"{dist}-{version}.dist-info"
    wheel_name = f"{dist}-{version}-py3-none-{platform_tag}.whl"
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / wheel_name

    package_src = ROOT / "infinitydb"
    files: list[tuple[str, bytes]] = []
    for path in sorted(package_src.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(package_src)
        if "__pycache__" in rel.parts or path.suffix == ".pyc" or "_native" in rel.parts:
            continue
        files.append((f"infinitydb/{rel.as_posix()}", path.read_bytes()))
    files.append((f"infinitydb/_native/{lib_name}", library.read_bytes()))

    metadata = "\n".join(
        [
            "Metadata-Version: 2.1",
            f"Name: {name}",
            f"Version: {version}",
            f"Summary: {meta.get('description', '')}",
            f"Requires-Python: {requires_python}",
            f"License: {meta.get('license', '')}",
            "Description-Content-Type: text/markdown",
            "",
        ]
    ).encode("utf-8")
    readme = ROOT / meta.get("readme", "README.md")
    if readme.is_file():
        metadata += readme.read_bytes()
    wheel_meta = "\n".join(
        [
            "Wheel-Version: 1.0",
            "Generator: infinitydb-build-wheel (1.0)",
            "Root-Is-Purelib: false",
            f"Tag: py3-none-{platform_tag}",
            "",
        ]
    ).encode("utf-8")
    entry_points_text = (
        "[console_scripts]\n"
        + "".join(
            f"{script} = {target}\n" for script, target in sorted(scripts.items())
        )
        if scripts
        else ""
    )
    entry_points = entry_points_text.encode("utf-8")
    files.extend(
        [
            (f"{dist_info}/METADATA", metadata),
            (f"{dist_info}/WHEEL", wheel_meta),
            (f"{dist_info}/entry_points.txt", entry_points),
        ]
    )

    record_lines: list[str] = []
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for arcname, data in files:
            archive.writestr(arcname, data)
            record_lines.append(f"{arcname},{_hash_bytes(data)},{len(data)}")
        record_path = f"{dist_info}/RECORD"
        record_lines.append(f"{record_path},,")
        archive.writestr(record_path, "\n".join(record_lines) + "\n")
    return wheel_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(ROOT / "dist"))
    parser.add_argument(
        "--no-cargo",
        action="store_true",
        help="use the existing release library; fail if it is missing",
    )
    parser.add_argument(
        "--platform-tag",
        default=None,
        help="override the wheel platform tag (e.g. manylinux_2_28_x86_64)",
    )
    parser.add_argument(
        "--lib-path",
        default=None,
        help="path to the built engine library to bundle (skips cargo)",
    )
    args = parser.parse_args()
    wheel = build_wheel(
        Path(args.out),
        run_cargo=not args.no_cargo,
        platform_tag=args.platform_tag,
        library=Path(args.lib_path) if args.lib_path else None,
    )
    print(wheel)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
