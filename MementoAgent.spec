# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('assets', 'assets'),
        ('monitoring/coupe_2pouces/Cx2Stat64.dll', 'monitoring/coupe_2pouces'),
        # v1.0.28.30 : DLL de statut des DS-RX1 (Printer Status API). Cx2Stat64
        # ne sait pas lire une RX1 et segfault dessus (MB-50, v1.0.28.9).
        ('monitoring/coupe_2pouces/CyStat64.dll', 'monitoring/coupe_2pouces'),
    ],
    hiddenimports=[
        'auth', 'auth.lock_screen',
        'setup', 'setup.setup_window', 'setup.install_page', 'setup.progress_page', 'setup.config_page', 'setup.styles',
        'settings', 'settings.config', 'settings.settings_widget', 'settings.widgets', 'settings.worker',
        'alertes', 'alertes.alertes_widget', 'alertes.data', 'alertes.filters', 'alertes.filter_bar', 'alertes.stats', 'alertes.stat_cards', 'alertes.table',
        'monitoring', 'monitoring.engine', 'monitoring.emmento', 'monitoring.drive_backup', 'monitoring.cashinterface', 'monitoring.printer_standby', 'monitoring.dslrbooth_config', 'monitoring.pending_queue', 'monitoring.dnp_lock', 'monitoring.dnp_dll', 'process_env', 'monitoring.code_pool', 'monitoring.kapsule_watcher', 'monitoring.kapsule_emmento_watcher', 'monitoring.photo_app', 'monitoring.kapsule_printer',
        'monitoring.collectors', 'monitoring.collectors.heartbeat', 'monitoring.collectors.printer', 'monitoring.collectors.system',
        'monitoring.alertes', 'monitoring.alertes.alertes_monitor', 'monitoring.alertes.constants',
        'monitoring.coupe_2pouces', 'monitoring.coupe_2pouces.coupe', 'monitoring.coupe_2pouces.activer_coupe_2pouces', 'monitoring.coupe_2pouces.desactiver_coupe_2pouces',
        'dashboard', 'paths', 'version', 'supabase_client', 'TPE', 'ui_components', 'activity_logger', 'user_session', 'touch_scroll', 'rupture_screen',
        'alertes.activity_table',
        'overlay', 'overlay.config', 'overlay.manager', 'overlay.window', 'overlay.bar', 'overlay.detector',
        'overlay.presets', 'overlay.presets.memento', 'overlay.presets.gaming', 'overlay.presets.festif', 'overlay.presets.minimal', 'overlay.presets.pixel',
        'overlay.renderers', 'overlay.renderers.memento', 'overlay.renderers.gaming', 'overlay.renderers.festif', 'overlay.renderers.minimal', 'overlay.renderers.pixel',
        'settings.overlays.animation', 'settings.overlays.animation.overlay', 'settings.overlays.animation.preview', 'settings.overlays.animation.color_row', 'settings.overlays.animation.color_picker_dialog',
        'settings.sections.animation_impression',
        'monitoring.printer_counter',
        'monitoring.led_strip',
        'settings.sections.led',
        # PyQt5 sous-modules — doivent etre explicites. PyInstaller inclut
        # QtCore/QtGui/QtWidgets automatiquement mais rate QtSvg (observe prod
        # O divin Bethune 30/10 : ModuleNotFoundError 'PyQt5.QtSvg' quand
        # rupture_screen.py charge l'icone cadenas -> 248 crashs en boucle en
        # 4h22 a cause du re-raise 1.5s de v1.0.28.17), QtNetwork (QLocalServer),
        # QtPrintSupport (QPrintDialog eventuel).
        'PyQt5.QtCore', 'PyQt5.QtGui', 'PyQt5.QtWidgets',
        'PyQt5.QtSvg', 'PyQt5.QtNetwork', 'PyQt5.QtPrintSupport',
        'serial', 'serial.tools', 'serial.tools.list_ports',
        'google.auth', 'google.oauth2', 'google.oauth2.service_account',
        'googleapiclient', 'googleapiclient.discovery',
        'win32print', 'win32api', 'pywintypes', 'win32timezone',
    ],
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
    name='MementoAgent',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[
        'Qt5Core.dll',
        'Qt5Gui.dll',
        'Qt5Widgets.dll',
        'Qt5Svg.dll',
        'Qt5Network.dll',
        'Qt5DBus.dll',
        'Qt5WebSockets.dll',
        'Qt5Quick.dll',
        'Qt5Qml.dll',
    ],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/logo.ico',
)
