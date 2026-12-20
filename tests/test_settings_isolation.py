"""Tests must never write the recorder's real preferences (the Windows registry on lab PCs)."""
from pathlib import Path

from PySide6 import QtCore

from ultramic_studio.settings import app_settings

PACKAGE = Path(__file__).resolve().parents[1] / 'ultramic_studio'


def test_application_settings_are_redirected_to_a_test_file(tmp_path):
    for application in ('CombinedRecorder', 'Recorder', 'GroupThermalPlot'):
        settings = app_settings(application)
        assert settings.format() == QtCore.QSettings.Format.IniFormat
        assert Path(settings.fileName()).is_relative_to(tmp_path)


def test_the_app_keeps_its_existing_registry_key():
    """Outside tests the default format is native: the HKCU\\Software\\UltramicStudio key used so far."""
    QtCore.QSettings.setDefaultFormat(QtCore.QSettings.Format.NativeFormat)
    try:
        assert (app_settings('CombinedRecorder').fileName() ==
                QtCore.QSettings('UltramicStudio', 'CombinedRecorder').fileName())
    finally:
        QtCore.QSettings.setDefaultFormat(QtCore.QSettings.Format.IniFormat)


def test_no_module_bypasses_the_redirectable_settings():
    # QSettings(organization, application) always uses the registry, whatever the default format.
    offenders = [path.relative_to(PACKAGE).as_posix() for path in PACKAGE.rglob('*.py')
                 if any(f'QSettings({quote}UltramicStudio' in path.read_text(encoding='utf-8') for quote in '"\'')]
    assert offenders == []
