# PyInstaller spec for ScreenSense.
# Build with:   pyinstaller ScreenSense.spec --clean
# Output:       dist/ScreenSense.exe  (single-file, ~40-60 MB)
# -*- mode: python ; coding: utf-8 -*-

import os
import re
import subprocess
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

# Build number = number of commits, so it goes up by itself and identifies the
# exact code. "+" means the build included uncommitted changes.
def _git(*args):
    return subprocess.run(['git', *args], capture_output=True, text=True, check=True).stdout.strip()

try:
    BUILD_NUM = int(_git('rev-list', '--count', 'HEAD'))
    BUILD = f"{BUILD_NUM}{'+' if _git('status', '--porcelain') else ''}"
except (OSError, subprocess.CalledProcessError):
    BUILD_NUM, BUILD = 0, 'unknown'   # not a git checkout

with open('screensense/__init__.py', encoding='utf-8') as f:
    VERSION = re.search(r'__version__ = "([^"]+)"', f.read()).group(1)

BUILD_FILE = 'screensense/_build.py'   # git-ignored, removed again below
with open(BUILD_FILE, 'w', encoding='utf-8') as f:
    f.write(f'BUILD = {BUILD!r}\n')

# Shown in Windows under Properties > Details.
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo)
_nums = tuple(int(n) for n in VERSION.split('.')) + (BUILD_NUM,)
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=_nums, prodvers=_nums),
    kids=[
        StringFileInfo([StringTable('040904B0', [
            StringStruct('FileDescription', 'ScreenSense'),
            StringStruct('ProductName', 'ScreenSense'),
            StringStruct('FileVersion', f'{VERSION} (build {BUILD})'),
            StringStruct('ProductVersion', f'{VERSION} (build {BUILD})'),
        ])]),
        VarFileInfo([VarStruct('Translation', [0x0409, 1200])]),
    ],
)

# Use icon.ico if it exists, otherwise build without one.
ICON_PATH = 'icon.ico' if os.path.exists('icon.ico') else None

# Collect all submodules of the screensense package so PyInstaller bundles
# the whole package and its relative-import structure correctly.
hiddenimports = collect_submodules('screensense')

a = Analysis(
    ['run_screensense.py'],   # standalone entry point (uses absolute imports)
    pathex=['.'],              # current dir contains the screensense/ package
    binaries=[],
    # OCR models and config. Without these OCR silently finds no text, so quiz
    # highlights and auto-suggest do nothing.
    datas=collect_data_files('rapidocr_onnxruntime'),
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Trim PySide6 bulk we don't need — saves ~80 MB.
        'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets',
        'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets',
        'PySide6.QtNetwork', 'PySide6.QtQml', 'PySide6.QtQuick',
        'PySide6.Qt3DCore', 'PySide6.QtCharts', 'PySide6.QtDataVisualization',
        'PySide6.QtPdf', 'PySide6.QtPdfWidgets',
        'tkinter',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz, a.scripts, a.binaries, a.zipfiles, a.datas, [],
    name='ScreenSense',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=['vcruntime140.dll', 'python3.dll'],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON_PATH,
    version=version_info,
)

os.remove(BUILD_FILE)
