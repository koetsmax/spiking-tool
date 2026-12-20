# -*- mode: python ; coding: utf-8 -*-
import os

from PyInstaller.utils.hooks import collect_data_files

block_cipher = None

# Paths are relative to this file, so the build works on any machine and on GitHub Actions
# (.github/workflows/build-client.yml).
ROOT = SPECPATH

datas = [
    (os.path.join(ROOT, 'afk', 'v2', 'anti-afk-v2.exe'), 'anti-afk-v2.exe'),
    (os.path.join(ROOT, 'update.ps1'), 'update.ps1'),
]
# vgamepad loads ViGEmClient.dll from its own package folder; without it the "guide" way of
# accepting an invite (sot/invite_accept.py) cannot create its controller.
try:
    datas += collect_data_files('vgamepad', includes=['**/*.dll'])
except Exception as error:
    print(f'client.spec: vgamepad files not collected ({error})')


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