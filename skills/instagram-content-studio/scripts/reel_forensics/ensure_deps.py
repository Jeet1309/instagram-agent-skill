#!/usr/bin/env python3
"""Auto-installing dependency helper for the Reel Template Forensics module.

Every script in this module calls ensure(...) before importing cv2 / numpy / PIL.

Rules implemented here:
  * fixed allowlist only, never sudo, never a package outside the allowlist;
  * `python -m pip install --quiet <pkg>`, retried once with
    `--break-system-packages` when pip refuses (PEP 668 environments);
  * one printed line per installed package;
  * optional packages degrade gracefully (caller gets a downgrade note);
  * if the registry is unreachable for a REQUIRED package, print one clear
    line and stop instead of continuing with tools missing.
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from typing import Dict, Iterable, List, Sequence

# package name -> import name
CORE: Dict[str, str] = {
    "opencv-python-headless": "cv2",
    "numpy": "numpy",
    "Pillow": "PIL",
    "imageio-ffmpeg": "imageio_ffmpeg",
}
OPTIONAL: Dict[str, str] = {
    "librosa": "librosa",
    "pytesseract": "pytesseract",
    "mediapipe": "mediapipe",
}
ALLOWLIST: Dict[str, str] = {**CORE, **OPTIONAL}

# Install specs may constrain a version; the allowlisted NAME is what callers use.
INSTALL_SPECS: Dict[str, str] = {
    "opencv-python-headless": "opencv-python-headless<5",
}

_NETWORK_MARKERS = (
    "no matching distribution",
    "could not find a version",
    "network is unreachable",
    "temporary failure in name resolution",
    "getaddrinfo failed",
    "proxyerror",
    "connectionerror",
    "connection aborted",
    "connection reset",
    "read timed out",
    "cannot connect",
    "failed to establish a new connection",
    "ssl",
    "newconnectionerror",
    "errno 11001",
    "winerror 10061",
    "winerror 10054",
)


def _log(msg: str) -> None:
    print(f"[forensics] {msg}", flush=True)


def _version(pkg: str) -> str:
    try:
        mod = importlib.import_module(ALLOWLIST[pkg])
        return str(getattr(mod, "__version__", "") or getattr(mod, "version", "") or "installed")
    except Exception:
        return "installed"


def has(pkg: str) -> bool:
    """True when the allowlisted package can be imported."""
    if pkg not in ALLOWLIST:
        raise ValueError(f"package outside the fixed allowlist: {pkg!r}")
    try:
        importlib.import_module(ALLOWLIST[pkg])
        return True
    except Exception:
        return False


def _pip(args: Sequence[str]) -> subprocess.CompletedProcess:
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--quiet",
        "--disable-pip-version-check",
        "--no-input",
        *args,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=1800)


def _looks_network(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(marker in low for marker in _NETWORK_MARKERS)


def _install_one(pkg: str) -> tuple[bool, str]:
    ok = _pip([INSTALL_SPECS.get(pkg, pkg)])
    if ok.returncode == 0:
        importlib.invalidate_caches()
        return True, ok.stderr or ""

    # PEP 668 / externally-managed environment: retry once, still without sudo.
    refused = "externally-managed" in (ok.stderr or "").lower() or "--break-system-packages" in (ok.stderr or "")
    if refused:
        ok2 = _pip(["--break-system-packages", INSTALL_SPECS.get(pkg, pkg)])
        if ok2.returncode == 0:
            importlib.invalidate_caches()
            return True, ok2.stderr or ""
        return False, (ok.stderr or "") + "\n" + (ok2.stderr or "")
    return False, ok.stderr or ""


def ensure(
    packages: Iterable[str] = tuple(CORE),
    optional: bool = False,
) -> Dict[str, List[str]]:
    """Import (installing if needed) the requested allowlisted packages.

    Returns {"installed": [...], "unavailable": [...], "downgrades": [...]}.
    Optional packages never raise; required packages stop the process when
    they cannot be installed and the registry looks unreachable.
    """
    requested = list(dict.fromkeys(packages))
    unknown = [p for p in requested if p not in ALLOWLIST]
    if unknown:
        raise ValueError(
            "refusing to install non-allowlisted package(s): "
            + ", ".join(unknown)
            + ". Allowed: "
            + ", ".join(sorted(ALLOWLIST))
        )

    report = {"installed": [], "unavailable": [], "downgrades": []}
    missing = [p for p in requested if not has(p)]

    for pkg in missing:
        ok, err = _install_one(pkg)
        if ok and has(pkg):
            report["installed"].append(pkg)
            _log(f"installed {pkg} {_version(pkg)}")
            continue

        if optional or pkg in OPTIONAL:
            report["unavailable"].append(pkg)
            report["downgrades"].append(f"{pkg} unavailable; using the documented fallback")
            _log(f"could not install optional {pkg}; continuing with fallback")
            continue

        if _looks_network(err):
            _log(
                "package registry unreachable; cannot install "
                f"{pkg}. Stopping instead of continuing with tools missing."
            )
            raise SystemExit(2)

        _log(f"could not install required {pkg}. Stopping.")
        tail = (err or "").strip().splitlines()
        if tail:
            _log("pip said: " + tail[-1][:400])
        raise SystemExit(2)

    return report


def ensure_ffmpeg() -> str:
    """Return an ffmpeg executable: system first, bundled imageio-ffmpeg second."""
    ensure(["imageio-ffmpeg"])
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            _log("system ffmpeg not found; using the binary bundled with imageio-ffmpeg")
            return exe
    except Exception:
        pass
    _log("no usable ffmpeg binary found. Stopping.")
    raise SystemExit(2)


def ffprobe_path() -> str | None:
    """System ffprobe if present. imageio-ffmpeg does not bundle ffprobe."""
    return shutil.which("ffprobe")


def doctor() -> int:
    """Print a short dependency report. Never installs unless run normally."""
    ensure(tuple(CORE))
    rows = []
    for pkg, mod in ALLOWLIST.items():
        rows.append((pkg, mod, "yes" if has(pkg) else "no"))
    print("package                 module                available")
    for pkg, mod, ok in rows:
        print(f"{pkg:<23} {mod:<21} {ok}")
    print(f"ffmpeg                  {ensure_ffmpeg()}")
    probe = ffprobe_path()
    print(f"ffprobe                 {probe or 'missing (ffmpeg probing fallback)'}")
    return 0


if __name__ == "__main__":
    if "--break-system-packages" in sys.argv:
        # Users sometimes pass through; ignore and explain.
        _log("this helper decides install flags itself; ignoring extra pip flags")
    raise SystemExit(doctor())
