"""Saved window preferences, redirectable so tests and tools never touch the real ones."""
from __future__ import annotations

from PySide6 import QtCore

ORGANIZATION = 'UltramicStudio'


def app_settings(application: str) -> QtCore.QSettings:
    """Preferences for one window, stored in QSettings.defaultFormat().

    In the app that is the native format: HKCU\\Software\\UltramicStudio\\<application>
    on Windows. QSettings(organization, application) would always use that key,
    so every window must come through here for redirect_settings() to work.
    """
    return QtCore.QSettings(QtCore.QSettings.defaultFormat(), QtCore.QSettings.Scope.UserScope,
                            ORGANIZATION, application)


def redirect_settings(folder) -> None:
    """Keep app_settings() in INI files under `folder` (tests, soak and screenshot scripts)."""
    QtCore.QSettings.setDefaultFormat(QtCore.QSettings.Format.IniFormat)
    for scope in (QtCore.QSettings.Scope.UserScope, QtCore.QSettings.Scope.SystemScope):
        QtCore.QSettings.setPath(QtCore.QSettings.Format.IniFormat, scope, str(folder))
