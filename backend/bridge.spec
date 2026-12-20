# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec για το InvoiceBook bridge (ίδιο μοτίβο με το ExpVault+). Τρέχει από τον φάκελο backend/.

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = collect_data_files('reportlab')
datas += [('../database/*.sql', 'database')]     # σχήμα + migrations — βλ. database.py (_SQL_DIR)

a = Analysis(
    ['bridge.py'],
    pathex=['.'],
    binaries=[],
    datas=datas,
    # πολλά modules/βιβλιοθήκες γίνονται import μέσα σε συναρτήσεις — δηλώνονται ρητά
    hiddenimports=[
        'database', 'backup', 'presence', 'lease', 'dbsync', 'computers', 'delivery_notes', 'efk_report',
        'expvault_export', 'expvault_materials', 'nitrochem_pdf', 'sqlite3',
    ] + collect_submodules('reportlab') + collect_submodules('openpyxl') + collect_submodules('pypdf'),
    excludes=['tkinter', 'matplotlib', 'numpy', 'PyQt5', 'wx'],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='bridge', debug=False,
          strip=False, upx=False, console=True)
coll = COLLECT(exe, a.binaries, a.zipfiles, a.datas, strip=False, upx=False, name='bridge')
