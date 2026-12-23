# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['src\\league_cast_assist\\app.py'],
    pathex=[],
    binaries=[],
    datas=[('megaphone-icon.png', '.'), ('dist/updater.exe', '.'), ('src/league_cast_assist/music/seed/music.db', '.'), ('src/league_cast_assist/telestrator/pages', 'league_cast_assist/telestrator/pages'), ('src/league_cast_assist/threeview/pages', 'league_cast_assist/threeview/pages')],
    hiddenimports=['keyring.backends.Windows'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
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
    name='LeagueCastAssist',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='build\\version_info_main.txt',
    icon=['megaphone-icon.ico'],
)
