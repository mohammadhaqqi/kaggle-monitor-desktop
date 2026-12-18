# -*- mode: python ; coding: utf-8 -*-
# One single .exe (no _internal folder).
#   py -3.11 -m PyInstaller --noconfirm "Kaggle Monitor onefile.spec"
# Set KM_WITH_ACCOUNTS=1 to pack ../accounts/account-01 and account-02 inside the exe
# (anyone who has that exe has those tokens).
import os
from PyInstaller.utils.hooks import collect_all

with_accounts = os.environ.get("KM_WITH_ACCOUNTS") == "1"
datas, binaries, hiddenimports = [('../kaggle_monitor.ico', '.')], [], ['kaggle_monitor']
for pkg in ('kaggle', 'kagglesdk'):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass
if with_accounts:
    for n in ('account-01', 'account-02'):
        datas.append((f'../accounts/{n}/access_token', f'accounts/{n}'))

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
    excludes=['matplotlib', 'numpy', 'pandas', 'IPython', 'notebook', 'pkg_resources', 'setuptools'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Kaggle Monitor (with accounts 1-2)' if with_accounts else 'Kaggle Monitor',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['../kaggle_monitor.ico'],
)
