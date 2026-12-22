"""Version and build number for the PyInstaller specs.

Build number = number of git commits, so it goes up by itself and identifies the
exact code. "+" means the build included uncommitted changes.
"""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          check=True).stdout.strip()


def build_number() -> tuple[int, str]:
    try:
        num = int(_git("rev-list", "--count", "HEAD"))
        return num, f"{num}{'+' if _git('status', '--porcelain') else ''}"
    except (OSError, subprocess.CalledProcessError):
        return 0, "unknown"   # not a git checkout


def stamp(package: str, product: str):
    """Write <package>/_build.py for the app to read, and return
    (version_info, path of that file). Delete the file once the build is done."""
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo,
        VarStruct, VSVersionInfo)

    num, build = build_number()
    init = (ROOT / package / "__init__.py").read_text(encoding="utf-8")
    version = re.search(r'__version__ = "([^"]+)"', init).group(1)

    build_file = ROOT / package / "_build.py"   # git-ignored
    build_file.write_text(f"BUILD = {build!r}\n", encoding="utf-8")

    # Shown in Windows under Properties > Details.
    nums = tuple(int(n) for n in version.split(".")) + (num,)
    text = f"{version} (build {build})"
    info = VSVersionInfo(
        ffi=FixedFileInfo(filevers=nums, prodvers=nums),
        kids=[
            StringFileInfo([StringTable("040904B0", [
                StringStruct("FileDescription", product),
                StringStruct("ProductName", product),
                StringStruct("FileVersion", text),
                StringStruct("ProductVersion", text),
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )
    return info, build_file
