"""Keep synthetic tests independent of personal settings and calibration data."""
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest


@pytest.fixture(autouse=True)
def isolated_preferences(tmp_path):
    from ultramic_studio.settings import redirect_settings

    redirect_settings(tmp_path / 'preferences')


@pytest.fixture
def example_calibration(monkeypatch):
    from seek_calibration import SEEK_CALIBRATIONS, SeekCalibration

    calibration = SeekCalibration('example-calibration', 'Synthetic test calibration', 1.2, 2.5)
    monkeypatch.setitem(SEEK_CALIBRATIONS, calibration.name, calibration)
    return calibration
