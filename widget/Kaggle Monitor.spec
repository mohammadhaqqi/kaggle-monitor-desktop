# -*- mode: python ; coding: utf-8 -*-
# Build:  py -3.11 -m PyInstaller --noconfirm "Kaggle Monitor.spec"
# Bundles the Kaggle CLI (kaggle 2.x) so the .exe needs no Python on the PC.
from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [('../kaggle_monitor.ico', '.')], [], ['kaggle_monitor']
for pkg in ('kaggle', 'kagglesdk'):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

a = Analysis(
    ['kaggle_widget.pyw'],
    pathex=['..'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # pkg_resources' startup hook fails here (missing backports) and the app doesn't use it.
    # PIL stays in: it draws the tray icon (count / ✓ / ✕ badge).
    excludes=['matplotlib', 'numpy', 'pandas', 'IPython', 'notebook', 'pkg_resources', 'setuptools'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Kaggle Monitor',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['../kaggle_monitor.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='Kaggle Monitor',
)
