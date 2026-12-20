# -*- mode: python ; coding: utf-8 -*-
import glob
import os

block_cipher = None

# Paths are relative to this file, so the build works on any machine and on GitHub Actions
# (.github/workflows/build-client.yml).
ROOT = SPECPATH

datas = [
    (os.path.join(ROOT, 'afk', 'v2', 'anti-afk-v2.exe'), 'anti-afk-v2.exe'),
    # The client's version (spiking_tool/client_update.py, read_local_version).
    (os.path.join(ROOT, 'version'), '.'),
]

# The template pictures. The client writes them into img\ beside itself at start
# (spiking_tool/bundled_templates.py), so a build brings its templates along.
templates = sorted(glob.glob(os.path.join(ROOT, 'img', '*.png')))
if not templates:
    raise SystemExit('No template pictures found in img/. They are packed into client.exe.')
datas += [(path, 'img') for path in templates]

a = Analysis(
    ['client.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='client',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)