"""Build the deb and RPM packages for the architecture this runs on.

There are two packages, so that an update of the proxy stays small:

- ``foundry-local-proxy-runtime`` holds Python and the locked dependencies.
- ``foundry-local-proxy`` holds the proxy, its command and its service. It needs
  exactly the runtime it was built with, because the proxy relies on internals
  of one LiteLLM version.

Both install into one Python prefix that nothing else on the system uses. Run it
from a clean checkout with its Git history: ``uv run packaging/build.py --nfpm PATH``.
"""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"

NAME = "foundry-local-proxy"
RUNTIME = f"{NAME}-runtime"
PREFIX = Path("/usr/lib") / NAME
PYTHON = "3.15.2"
SITE_PACKAGES = "lib/python3.15/site-packages"

# The oldest C library that the compiled dependencies accept. Every supported
# system has a newer one.
GLIBC = "2.34"

ARCHITECTURES = {"x86_64": "amd64", "aarch64": "arm64"}

# Parts of Python that only serve development, or a graphical desktop.
UNUSED = (
    "include",
    "share",
    "lib/pkgconfig",
    "lib/python3.15/ensurepip",
    "lib/python3.15/idlelib",
    "lib/python3.15/test",
    "lib/python3.15/tkinter",
    "lib/python3.15/turtledemo",
    f"{SITE_PACKAGES}/pip",
)
UNUSED_PATTERNS = (
    "lib/libtcl*",
    "lib/libtk*",
    "lib/tcl*",
    "lib/tk*",
    "lib/itcl*",
    "lib/thread*",
    "lib/python3.15/config-3.15-*",
    "lib/python3.15/lib-dynload/_tkinter*",
    f"{SITE_PACKAGES}/pip-*",
)

# Never distribute these, whatever a dependency asks for.
FORBIDDEN = ("litellm_enterprise",)


def run(*command: str | Path, environment: dict[str, str] | None = None) -> str:
    """Run a command, show its errors, and return what it printed."""
    result = subprocess.run(
        [str(part) for part in command],
        cwd=ROOT,
        env=os.environ | (environment or {}),
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    return result.stdout.strip()


# --- Versions -----------------------------------------------------------------


def application_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        return str(tomllib.load(stream)["project"]["version"])


def runtime_version() -> str:
    """Return LiteLLM's version and when the runtime's contents last changed.

    The time makes a later runtime a higher version, without a number that
    someone has to remember to raise.
    """
    with (ROOT / "uv.lock").open("rb") as stream:
        packages = tomllib.load(stream)["package"]
    (litellm,) = (p["version"] for p in packages if p["name"] == "litellm")

    history = run(
        *("git", "log", "--format=%H %cd", "--date=format-local:%Y%m%d%H%M"),
        *("--", "uv.lock", "packaging/build.py"),
        environment={"TZ": "UTC"},
    )
    for line in history.splitlines():
        commit, changed = line.split()
        if runtime_inputs(commit) != runtime_inputs(f"{commit}^"):
            return f"{litellm}.{changed}"
    raise SystemExit("The runtime's version needs the Git history of uv.lock.")


def runtime_inputs(commit: str) -> tuple[list[object], str]:
    """Return what decided the runtime's contents at a commit.

    The lock file also records this project's own version. Without leaving that
    out, every release would make users download the same runtime again.
    """
    lock = tomllib.loads(run("git", "show", f"{commit}:uv.lock"))
    dependencies = [p for p in lock["package"] if p["name"] != NAME]
    return dependencies, run("git", "show", f"{commit}:packaging/build.py")


# --- Contents -----------------------------------------------------------------


def stage_runtime(prefix: Path, work: Path) -> None:
    """Put Python and the locked dependencies into the prefix."""
    downloads = work / "python"
    run("uv", "python", "install", PYTHON, "--install-dir", downloads, "--no-bin")
    (installed,) = (
        path
        for path in downloads.glob(f"cpython-{PYTHON}-*")
        if path.is_dir() and not path.is_symlink()
    )
    shutil.copytree(installed, prefix, symlinks=True)

    requirements = work / "requirements.txt"
    run(
        *("uv", "export", "--quiet", "--locked", "--no-dev", "--no-emit-project"),
        *("--output-file", requirements),
    )
    install_packages(prefix, "--require-hashes", "-r", requirements)

    for name in UNUSED:
        shutil.rmtree(prefix / name, ignore_errors=True)
    for pattern in UNUSED_PATTERNS:
        for path in prefix.glob(pattern):
            shutil.rmtree(path) if path.is_dir() else path.unlink()

    keep_only_python(prefix / "bin")
    for name in FORBIDDEN:
        if any((prefix / SITE_PACKAGES).glob(f"{name}*")):
            raise SystemExit(f"{name} must not be distributed.")


def keep_only_python(directory: Path) -> None:
    """Drop the dependencies' commands, which name the build directory."""
    for path in directory.iterdir():
        if path.name not in ("python3", "python3.15"):
            path.unlink()


def stage_application(prefix: Path, runtime: Path, work: Path) -> None:
    """Put the proxy's own package into a prefix without anything else."""
    run("uv", "build", "--wheel", "--out-dir", work / "dist")
    (wheel,) = (work / "dist").glob("*.whl")

    target = prefix / SITE_PACKAGES
    run(
        *("uv", "pip", "install", "--quiet", "--no-deps", "--link-mode", "copy"),
        *("--python", runtime / "bin" / "python3", "--target", target, wheel),
    )
    shutil.rmtree(target / "bin", ignore_errors=True)
    (target / ".lock").unlink(missing_ok=True)


def install_packages(prefix: Path, *arguments: str | Path) -> None:
    run(
        *("uv", "pip", "install", "--quiet", "--link-mode", "copy"),
        *("--break-system-packages", "--python", prefix / "bin" / "python3"),
        *arguments,
    )


def clean(prefix: Path, work: Path) -> None:
    """Remove every trace of the machine that built the packages."""
    # uv records where it installed from, and when.
    for name in ("direct_url.json", "uv_cache.json"):
        for path in prefix.glob(f"{SITE_PACKAGES}/{NAME.replace('-', '_')}-*/{name}"):
            path.unlink()

    # uv writes the directory of its Python into the build settings.
    for path in prefix.glob("lib/python3.15/_sysconfigdata_*.py"):
        text = path.read_text(encoding="utf-8")
        for directory in (work / "python", prefix):
            text = re.sub(
                rf"{re.escape(str(directory))}(/cpython-[^/'\" ]+)?", str(PREFIX), text
            )
        path.write_text(text, encoding="utf-8")

    # Only root may change installed files, whatever the umask was here.
    for path in (prefix, *prefix.rglob("*")):
        if not path.is_symlink():
            path.chmod(path.stat().st_mode & ~0o022)


def refuse_build_paths(prefix: Path, work: Path) -> None:
    """Fail rather than distribute the name of a directory on this machine."""
    files = (path for path in prefix.rglob("*") if path.is_file())
    for path in files:
        if str(work).encode() in path.read_bytes():
            name = path.relative_to(prefix)
            raise SystemExit(f"{name} contains the name of the build directory.")


def compile_modules(runtime: Path, prefix: Path) -> None:
    """Compile every module, because the service cannot write next to them.

    The compiled files name the installed path, for readable error reports, and
    are used without comparing them to their sources, whose times a package
    manager may change. "-B" stops this very process from writing its own, which
    would name the build directory.
    """
    for path in prefix.rglob("__pycache__"):
        shutil.rmtree(path)
    run(
        *(runtime / "bin" / "python3", "-IB", "-m", "compileall", "-q", "-j", "0"),
        *("--invalidation-mode", "unchecked-hash"),
        *("-s", prefix, "-p", PREFIX, prefix / "lib" / "python3.15"),
    )


# --- Packages -----------------------------------------------------------------


def description(
    name: str, version: str, summary: str, depends: dict[str, list[str]]
) -> dict[str, object]:
    """Return the part of nfpm's configuration that both packages share."""
    return {
        "name": name,
        "arch": ARCHITECTURES[platform.machine()],
        "platform": "linux",
        "version": version,
        "version_schema": "none",
        "release": "1",
        "maintainer": "synapse-overload <noreply@github.com>",
        "homepage": "https://github.com/synapse-overload/litellm-foundry",
        "description": summary,
        "license": "GPL-3.0-only",
        "overrides": {
            packager: {"depends": names} for packager, names in depends.items()
        },
        "deb": {"compression": "zstd"},
        "rpm": {"compression": "zstd"},
    }


def tree(prefix: Path) -> dict[str, object]:
    return {"src": f"{prefix}/", "dst": f"{PREFIX}/", "type": "tree"}


def file(source: Path, destination: str, mode: int = 0o644) -> dict[str, object]:
    return {
        "src": str(source),
        "dst": destination,
        "file_info": {"mode": mode},
    }


def runtime_package(prefix: Path, version: str) -> dict[str, object]:
    summary = "Python and LiteLLM for the Foundry local proxy"
    depends = {"deb": [f"libc6 (>= {GLIBC})"], "rpm": [f"glibc >= {GLIBC}"]}
    return description(RUNTIME, version, summary, depends) | {
        # LiteLLM and the others carry their licenses in their own metadata.
        "license": "PSF-2.0 AND MIT AND Apache-2.0 AND others",
        "contents": [tree(prefix)],
    }


def application_package(prefix: Path, version: str, runtime: str) -> dict[str, object]:
    summary = "Local proxy for Azure AI Foundry models in Copilot CLI and Codex CLI"
    depends = {
        "deb": [
            f"{RUNTIME} (= {runtime}-1)",
            # A container gets the two small tools instead of all of systemd.
            "systemd-standalone-sysusers | systemd",
            "systemd-standalone-tmpfiles | systemd",
        ],
        "rpm": [f"{RUNTIME} = {runtime}-1", "systemd"],
    }
    units = PACKAGING / "systemd"
    scripts = {
        when: str(PACKAGING / "scripts" / f"{when}.sh")
        for when in ("postinstall", "preremove", "postremove")
    }
    return description(NAME, version, summary, depends) | {
        "scripts": scripts,
        "contents": [
            tree(prefix),
            file(PACKAGING / f"{NAME}.sh", f"/usr/bin/{NAME}", 0o755),
            file(ROOT / "LICENSE", f"/usr/share/doc/{NAME}/LICENSE"),
            file(units / f"{NAME}.service", f"/usr/lib/systemd/system/{NAME}.service"),
            file(units / f"{NAME}.sysusers", f"/usr/lib/sysusers.d/{NAME}.conf"),
            file(units / f"{NAME}.tmpfiles", f"/usr/lib/tmpfiles.d/{NAME}.conf"),
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--nfpm", type=Path, required=True, help="the nfpm program")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    output = args.out.absolute()
    output.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=output, prefix=".build-") as directory:
        work = Path(directory)
        runtime, application = work / "runtime", work / "application"

        stage_runtime(runtime, work)
        stage_application(application, runtime, work)
        for prefix in (application, runtime):
            clean(prefix, work)
            compile_modules(runtime, prefix)
            refuse_build_paths(prefix, work)

        version = runtime_version()
        for package in (
            runtime_package(runtime, version),
            application_package(application, application_version(), version),
        ):
            # nfpm reads YAML, and JSON is valid YAML.
            config = work / f"{package['name']}.yaml"
            config.write_text(json.dumps(package), encoding="utf-8")
            for packager in ("deb", "rpm"):
                print(
                    run(
                        *(args.nfpm.absolute(), "package", "--config", config),
                        *("--packager", packager, "--target", output),
                    )
                )


if __name__ == "__main__":
    main()
