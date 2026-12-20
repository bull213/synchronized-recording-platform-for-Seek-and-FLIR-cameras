import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import pytest

from ultramic_studio.recorder.group_thermal_plot import (
    DEFAULT_PLOT_SETTINGS, _mouse_profile, _read_trace, align_mouse_data,
    compute_group_analysis, create_group_plot, draw_group_figure, load_mouse_csv,
    one_second_grid, parse_time_str,
)
from test_laptop_layout import window


def write_seek(path, *, start_ns, frames, calibrated=True, step_ns=1_000_000_000):
    with path.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        for index, frame in enumerate(frames):
            stamp = start_ns + index * step_ns
            metadata = [f'width={frame.shape[1]}', f'height={frame.shape[0]}',
                        f'timestamp_utc_ns={stamp}']
            if calibrated:
                metadata += ['temperature_units=C', 'calibration=test',
                             'calibration_scale=1', 'calibration_offset_c=0']
            writer.writerow(metadata)
            writer.writerows(frame)
        return


def config(**updates):
    result = dict(DEFAULT_PLOT_SETTINGS)
    result['ROI_SIZE_PIXELS'] = 1
    result.update(updates)
    return result


def test_calibrated_csv_is_not_calibrated_twice(tmp_path):
    path = tmp_path / 'mouse.csv'
    write_seek(path, start_ns=1_800_000_000_000_000_000,
               frames=[np.full((3, 3), 30.0), np.full((3, 3), 31.0)])
    trace = _read_trace(path, config())
    np.testing.assert_allclose(trace.temperatures_c, [30, 31])
    assert trace.elapsed_s.tolist() == [0, 1]


def test_legacy_raw_csv_uses_configured_calibration(tmp_path):
    path = tmp_path / 'raw.csv'
    write_seek(path, start_ns=1_800_000_000_000_000_000,
               frames=[np.full((3, 3), 20.0), np.full((3, 3), 21.0)], calibrated=False)
    trace = _read_trace(path, config())
    np.testing.assert_allclose(trace.temperatures_c, [0.84247 * 20 + 4.7243,
                                                       0.84247 * 21 + 4.7243])


def test_group_plot_bins_different_sampling_grids_and_durations(tmp_path):
    start = 1_800_000_000_000_000_000
    a, b = tmp_path / 'a.csv', tmp_path / 'b.csv'
    frames = [np.full((3, 3), 30.0) for _ in range(600)]
    write_seek(a, start_ns=start, frames=frames)
    write_seek(b, start_ns=start + 1_000_000_000, frames=frames, step_ns=2_000_000_000)
    cfg = config(OUTPUT_DIR=str(tmp_path), BIN_MINUTES=1, PLOT_HOURS=1,
                 MIN_SAMPLES_PER_MINUTE=30, MINUTE_COVERAGE_FRACTION=.8)
    groups = {'WT': ['a.csv', 'b.csv']}
    output = create_group_plot(tmp_path, groups, settings=cfg)
    assert output.is_file()
    traces = [_read_trace(a, cfg), _read_trace(b, cfg)]
    first = _mouse_profile(traces[0], cfg)['profile']
    second = _mouse_profile(traces[1], cfg)['profile']
    assert np.isfinite(first[:10]).all() and np.isnan(first[10:]).all()
    assert np.isfinite(second[:20]).all() and np.isnan(second[20:]).all()


def test_recordings_same_local_clock_time_on_different_dates_pass_check(tmp_path):
    from ultramic_studio.recorder.group_thermal_plot import _validate_start_phases, MouseTrace

    local = ZoneInfo('Asia/Jerusalem')
    starts = [datetime(2026, 1, 1, 19, 0, tzinfo=local), datetime(2026, 1, 3, 19, 20, tzinfo=local)]
    traces = [MouseTrace(f'mouse-{i}.csv', np.array([i, i + 1]), np.array([0., 1.]),
                         np.array([30., 31.]), stamp.astimezone(timezone.utc))
              for i, stamp in enumerate(starts)]
    _validate_start_phases({'WT': traces}, config(MAX_START_TIME_DIFF_MINUTES=30))


def test_recordings_outside_clock_phase_tolerance_are_rejected():
    from ultramic_studio.recorder.group_thermal_plot import _validate_start_phases, MouseTrace

    local = ZoneInfo('Asia/Jerusalem')
    starts = [datetime(2026, 1, 1, 19, 0, tzinfo=local), datetime(2026, 1, 1, 20, 1, tzinfo=local)]
    traces = [MouseTrace(f'mouse-{i}.csv', np.array([i, i + 1]), np.array([0., 1.]),
                         np.array([30., 31.]), stamp.astimezone(timezone.utc))
              for i, stamp in enumerate(starts)]
    with pytest.raises(ValueError, match='local clock phases differ'):
        _validate_start_phases({'WT': traces}, config(MAX_START_TIME_DIFF_MINUTES=60))


def test_group_plot_exports_png_for_aligned_group(tmp_path):
    start = 1_800_000_000_000_000_000
    a, b = tmp_path / 'a.csv', tmp_path / 'b.csv'
    frames_a = [np.full((3, 3), 30.0 + (index % 2)) for index in range(60)]
    frames_b = [np.full((3, 3), 34.0 + (index % 2)) for index in range(60)]
    write_seek(a, start_ns=start, frames=frames_a)
    write_seek(b, start_ns=start + 2_000_000_000, frames=frames_b)
    cfg = config(OUTPUT_DIR=str(tmp_path), OUTPUT_FILENAME='group.png',
                 MAX_START_TIME_DIFF_MINUTES=60, BIN_MINUTES=1, PLOT_HOURS=1)
    output = create_group_plot(tmp_path, {'WT': ['a.csv', 'b.csv']}, settings=cfg)
    assert output.name == 'group.png'
    assert output.read_bytes().startswith(b'\x89PNG\r\n\x1a\n')


def test_profile_uses_recording_local_clock_for_light_dark_summary(tmp_path):
    start = datetime(2026, 1, 1, 6, 30, tzinfo=ZoneInfo('Asia/Jerusalem'))
    start_ns = int(start.timestamp() * 1e9)
    frames = ([np.full((3, 3), 30.0) for _ in range(1800)]
              + [np.full((3, 3), 32.0) for _ in range(1800)])
    path = tmp_path / 'phase.csv'
    write_seek(path, start_ns=start_ns, frames=frames)
    cfg = config(BIN_MINUTES=1, PLOT_HOURS=1)
    profile = _mouse_profile(_read_trace(path, cfg), cfg)
    assert profile['dark_minus_light'] == pytest.approx(-2.0)


def test_plot_action_is_available_without_camera_dependency(window):
    from PySide6 import QtGui

    _, recorder = window
    actions = recorder.findChildren(QtGui.QAction)
    plot_action = next(action for action in actions if action.text() == 'Multi-mouse thermal plot…')
    assert plot_action.isEnabled()


def test_plot_dialog_saves_group_and_settings(tmp_path):
    from PySide6 import QtCore, QtWidgets
    from ultramic_studio.recorder.group_thermal_dialog import GroupThermalPlotDialog

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    preferences = QtCore.QSettings(str(tmp_path / 'settings.ini'), QtCore.QSettings.Format.IniFormat)
    dialog = GroupThermalPlotDialog(None, preferences, tmp_path)
    dialog.table.item(0, 0).setText('WT')
    dialog.table.item(0, 1).setText('mouse-a.csv; mouse-b.csv')
    dialog._accept()
    assert dialog.result_data['groups'] == {'WT': ['mouse-a.csv', 'mouse-b.csv']}
    assert preferences.value(dialog.SETTINGS_KEY)
    dialog.close()
    app.processEvents()


def test_load_mouse_csv_various_schemas(tmp_path):
    # Schema 1: timestamp_utc_iso and roi_max_c with mouse_id
    p1 = tmp_path / 'm1.csv'
    p1.write_text('timestamp_utc_iso,roi_max_c,mouse_id\n2026-11-03T05:00:00Z,27.5,WT_01\n2026-11-03T05:00:01Z,27.8,WT_01\n')
    df1 = load_mouse_csv(p1)
    assert len(df1) == 2
    assert df1['mouse_id'].iloc[0] == 'WT_01'
    np.testing.assert_allclose(df1['temperature_c'], [27.5, 27.8])

    # Schema 2: timestamp_utc_ns and temperature_c
    p2 = tmp_path / 'm2.csv'
    p2.write_text('timestamp_utc_ns,temperature_c\n1793682000000000000,31.2\n1793682001000000000,31.4\n')
    df2 = load_mouse_csv(p2)
    assert len(df2) == 2
    assert df2['mouse_id'].iloc[0] == 'm2'
    np.testing.assert_allclose(df2['temperature_c'], [31.2, 31.4])

    # Schema 3: generic time and temp_c
    p3 = tmp_path / 'm3.csv'
    p3.write_text('time,temp_c\n2026-10-21 14:00:00,29.1\n2026-10-21 14:00:01,29.2\n')
    df3 = load_mouse_csv(p3)
    assert len(df3) == 2
    np.testing.assert_allclose(df3['temperature_c'], [29.1, 29.2])


def test_start_time_alignment_5am(tmp_path):
    # Create timestamps starting on Nov 2 at 18:00 Israel time (16:00 UTC) through Nov 4 08:00
    times = pd.date_range('2026-11-02 18:00:00+02:00', '2026-11-04 08:00:00+02:00', freq='1s')
    temps = np.full(len(times), 30.0)
    df = pd.DataFrame({'datetime_utc': times.tz_convert('UTC'), 'temperature_c': temps, 'mouse_id': 'm1'})

    sec, temp, start_ts = align_mouse_data(df, start_time='05:00', window_hours=24, timezone_name='Asia/Jerusalem')
    assert start_ts == pd.Timestamp('2026-11-03 05:00:00+02:00')
    assert len(sec) == 86400
    assert sec[0] == 0.0
    assert sec[-1] == 86399.0


def test_48h_time_window_multi_day(tmp_path):
    # 50 hours of data to test 48-hour window
    times = pd.date_range('2026-11-02 04:00:00+02:00', '2026-11-04 10:00:00+02:00', freq='1s')
    # Day 1 light: 28C, Day 1 dark: 30C, Day 2 light: 28C, Day 2 dark: 30C
    temps = np.full(len(times), 29.0)
    p = tmp_path / 'mouse_48h.csv'
    pd.DataFrame({'timestamp_utc_iso': times.tz_convert('UTC').strftime('%Y-%m-%dT%H:%M:%SZ'),
                  'temperature_c': temps, 'mouse_id': 'WT_48h'}).to_csv(p, index=False)

    cfg = {
        'START_TIME': '05:00',
        'TIME_WINDOW_HOURS': 48,
        'LIGHTS_ON_TIME': '07:00',
        'LIGHTS_OFF_TIME': '19:00',
        'TIMEZONE': 'Asia/Jerusalem',
        'BIN_MINUTES': 30,
        'OUTPUT_DIR': str(tmp_path),
        'OUTPUT_FILENAME': 'summary_48h.png',
    }
    out_png = create_group_plot(tmp_path, {'WT': [p.name]}, settings=cfg)
    assert out_png.is_file()
    assert out_png.stat().st_size > 1000

    timeseries_csv = tmp_path / 'extracted_temperature_timeseries.csv'
    assert timeseries_csv.is_file()
    res_df = pd.read_csv(timeseries_csv)
    # 48 hours with 30-min bins = 96 bins
    assert len(res_df) == 96
    np.testing.assert_allclose(res_df['temperature_change_c'], 0.0)


def test_custom_light_dark_cycle(tmp_path):
    # Custom light cycle: Lights ON 05:00, Lights OFF 17:00
    times = pd.date_range('2026-11-03 05:00:00+02:00', '2026-11-04 05:00:00+02:00', freq='1s', inclusive='left')
    p = tmp_path / 'mouse_custom_cycle.csv'
    # First 12h: Light phase (30.0C), second 12h: Dark phase (33.0C)
    temps = np.where(times.hour.isin(range(5, 17)), 30.0, 33.0)
    pd.DataFrame({'timestamp_utc_iso': times.tz_convert('UTC').strftime('%Y-%m-%dT%H:%M:%SZ'),
                  'temperature_c': temps, 'mouse_id': 'Custom_Mouse'}).to_csv(p, index=False)

    cfg = {
        'START_TIME': '05:00',
        'TIME_WINDOW_HOURS': 24,
        'LIGHTS_ON_TIME': '05:00',
        'LIGHTS_OFF_TIME': '17:00',
        'TIMEZONE': 'Asia/Jerusalem',
        'OUTPUT_DIR': str(tmp_path),
    }
    res = compute_group_analysis(tmp_path, {'Custom': [p.name]}, settings=cfg)
    diff = res['paired'].loc['Custom', 'decrease'].iloc[0]
    # Dark (33) - Light (30) = +3.0 C
    assert diff == pytest.approx(3.0, abs=1e-4)


def test_draw_group_figure_multi_group(tmp_path):
    times = pd.date_range('2026-11-03 07:00:00+02:00', '2026-11-04 07:00:00+02:00', freq='1s', inclusive='left')
    files = {}
    for name, mean_t in [('WT', 30.0), ('Dravet', 32.0), ('KO', 34.0)]:
        p = tmp_path / f'{name}.csv'
        pd.DataFrame({'timestamp_utc_iso': times.tz_convert('UTC').strftime('%Y-%m-%dT%H:%M:%SZ'),
                      'temperature_c': np.full(len(times), mean_t), 'mouse_id': name}).to_csv(p, index=False)
        files[name] = [p]

    cfg = {
        'START_TIME': '07:00',
        'TIME_WINDOW_HOURS': 24,
        'OUTPUT_DIR': str(tmp_path),
        'OUTPUT_FILENAME': 'three_groups.png',
    }
    out_png = create_group_plot(None, files, settings=cfg)
    assert out_png.is_file()
    assert out_png.stat().st_size > 1000


def test_reproduce_moran_wt2_vs_dravet_numerical_parity():
    inputs = Path('mouse_thermal_results/02_analyses/20261104_moran_WT2_vs_Dravet_24h/analysis_inputs')
    if not (inputs / 'WT_01.csv').is_file() or not (inputs / 'Dravet_01.csv').is_file():
        pytest.skip('Analysis inputs not found')

    groups = {
        'WT': [inputs / 'WT_01.csv', inputs / 'WT_02.csv'],
        'Dravet': [inputs / 'Dravet_01.csv']
    }
    settings = {
        'START_TIME': '07:00',
        'TIME_WINDOW_HOURS': 24,
        'LIGHTS_ON_TIME': '07:00',
        'LIGHTS_OFF_TIME': '19:00',
        'TIMEZONE': 'Asia/Jerusalem',
        'MATCH_COMMON_SUPPORT': True,
        'BIN_MINUTES': 30,
    }
    results = compute_group_analysis(None, groups, settings=settings)
    contrasts = results['paired']['decrease'].groupby('genotype').mean().to_dict()

    # Exact parity with van der Vinne / Moran WT2 vs Dravet baseline
    assert contrasts['WT'] == pytest.approx(0.45638888, abs=1e-4)
    assert contrasts['Dravet'] == pytest.approx(0.66277777, abs=1e-4)
    assert results['mask'].sum() == 84350


def test_dialog_new_settings_controls(tmp_path):
    from PySide6 import QtCore, QtWidgets
    from ultramic_studio.recorder.group_thermal_dialog import GroupThermalPlotDialog

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    pref_file = tmp_path / 'settings.ini'
    preferences = QtCore.QSettings(str(pref_file), QtCore.QSettings.Format.IniFormat)

    dialog = GroupThermalPlotDialog(None, preferences, tmp_path)
    dialog.start_time.setTime(QtCore.QTime(5, 0))
    dialog.time_window.setValue(48)
    dialog.lights_on.setTime(QtCore.QTime(6, 30))
    dialog.lights_off.setTime(QtCore.QTime(18, 30))
    dialog.table.item(0, 0).setText('Mutant')
    dialog.table.item(0, 1).setText('mouse1.csv')
    dialog._accept()

    assert dialog.result_data['START_TIME'] == '05:00'
    assert dialog.result_data['TIME_WINDOW_HOURS'] == 48
    assert dialog.result_data['LIGHTS_ON_TIME'] == '06:30'
    assert dialog.result_data['LIGHTS_OFF_TIME'] == '18:30'
    assert dialog.result_data['groups'] == {'Mutant': ['mouse1.csv']}

    # Verify persistence
    dialog2 = GroupThermalPlotDialog(None, preferences, tmp_path)
    assert dialog2.start_time.time().toString('HH:mm') == '05:00'
    assert dialog2.time_window.value() == 48
    assert dialog2.lights_on.time().toString('HH:mm') == '06:30'
    assert dialog2.lights_off.time().toString('HH:mm') == '18:30'
    dialog.close()
    dialog2.close()


def _make_roi_run(run_dir, cages, folder_names=None, start_iso='2027-01-01T07:00:00Z'):
    run_dir.mkdir(parents=True)
    (run_dir / 'roi_config.json').write_text(json.dumps({'cages': cages}))
    for cage, folder in zip(cages, folder_names or [c['mouse_id'] for c in cages]):
        m_dir = run_dir / folder
        m_dir.mkdir()
        (m_dir / 'pixels').mkdir()
        start = pd.Timestamp(start_iso)
        pd.DataFrame({
            'timestamp_utc_iso': [(start + pd.Timedelta(seconds=s)).isoformat() for s in range(3)],
            'temperature_c': [30.5, 30.6, 30.7],
            'mouse_id': [cage['mouse_id']] * 3,
        }).to_csv(m_dir / 'temperature_timeseries.csv', index=False)


def test_dialog_combines_groups_from_different_locations(tmp_path):
    from PySide6 import QtWidgets
    from ultramic_studio.recorder.group_thermal_dialog import GroupThermalPlotDialog

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    wt_exp = tmp_path / 'share' / '4WT-CAGES'
    wt2_exp = tmp_path / 'share' / 'more-WT'
    dr_exp = tmp_path / 'local' / '48h-Dravet'
    wt_cages = [{'mouse_id': f'WT_0{i}', 'genotype': 'WT'} for i in (1, 2)]
    _make_roi_run(wt_exp / 'roi_a', wt_cages)
    _make_roi_run(wt2_exp / 'roi_c', wt_cages)
    # Dravet export whose mouse folders were renamed after export (config says Dravet_0x, disk has D_0x)
    _make_roi_run(dr_exp / 'roi_b', [{'mouse_id': f'Dravet_0{i}', 'genotype': 'Dravet'} for i in (1, 2)],
                  folder_names=['D_01', 'D_02'])

    dialog = GroupThermalPlotDialog(None, None, tmp_path / 'nowhere')
    dialog.input_dir.setText(str(tmp_path / 'nowhere'))
    # Import from experiment folders (parents of the roi_* export) in different locations
    dialog.import_cage_roi_folder(wt_exp, mode='replace')
    dialog.import_cage_roi_folder(dr_exp, mode='add')
    rows = {dialog.table.item(r, 0).text(): dialog._row_entries(r) for r in range(dialog.table.rowCount())}
    assert set(rows) == {'WT', 'Dravet'}
    assert len(rows['WT']) == 2 and len(rows['Dravet']) == 2
    assert all(Path(dialog._entry_path(e)).is_file() for entries in rows.values() for e in entries)
    assert any('D_01' in e for e in rows['Dravet'])

    # A second WT experiment from another folder is appended to the WT group
    wt_row = next(r for r in range(dialog.table.rowCount()) if dialog.table.item(r, 0).text() == 'WT')
    assert dialog.add_folder_to_group(wt_row, wt2_exp) == 2
    assert len(dialog._row_entries(wt_row)) == 4

    # Mode switch rewrites all entries, wherever they live
    dialog.mode_pixels.setChecked(True)
    assert all(e.endswith('pixels') for r in range(dialog.table.rowCount()) for e in dialog._row_entries(r))
    dialog.mode_timeseries.setChecked(True)

    dialog._accept()
    groups = dialog.result_data['groups']
    results = compute_group_analysis(dialog.result_data['input_dir'], groups,
                                     settings=config(START_TIME='recording', TIME_WINDOW_HOURS=1, BIN_MINUTES=1))
    animals = set(results['paired'].index.get_level_values('animal'))
    assert len(animals) == 6  # duplicate WT_01/WT_02 names made unique
    assert 'WT_01 (more-WT)' in animals
    dialog.close()
    app.processEvents()


def _write_ts(path, start_iso, seconds, mouse_id, temp=30.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    start = pd.Timestamp(start_iso)
    stamps = start.value + np.arange(seconds, dtype=np.int64) * 1_000_000_000
    pd.DataFrame({'timestamp_utc_ns': stamps, 'temperature_c': temp, 'mouse_id': mouse_id}).to_csv(path, index=False)


def test_excluded_periods_blank_one_mouse_without_truncating_others(tmp_path):
    # Two mice, 2 h at 1 Hz from 10:00 local (08:00Z); mouse B removed from 11:00 local
    _write_ts(tmp_path / 'A' / 'temperature_timeseries.csv', '2027-01-01T08:00:00Z', 7200, 'A')
    _write_ts(tmp_path / 'B' / 'temperature_timeseries.csv', '2027-01-01T08:00:00Z', 7200, 'B', temp=31.0)
    groups = {'WT': ['A/temperature_timeseries.csv'], 'Dravet': ['B/temperature_timeseries.csv']}
    cfg = config(START_TIME='10:00', TIME_WINDOW_HOURS=2, BIN_MINUTES=30, TIMEZONE='Asia/Jerusalem',
                 EXCLUDE_PERIODS=['B, 2027-01-01 11:00, end'])
    res = compute_group_analysis(tmp_path, groups, settings=cfg)
    b = res['data'][res['data'].animal == 'B'].absolute_temperature_c.to_numpy()
    a = res['data'][res['data'].animal == 'A'].absolute_temperature_c.to_numpy()
    assert np.isfinite(b[:2]).all() and np.isnan(b[2:]).all()
    assert np.isfinite(a).all()  # common-support mask must not drop A's second hour
    assert res['excluded_log'] == ['Dravet/B: 60 min excluded']

    # Folder name works as the mouse key; a closed period in the middle
    cfg['EXCLUDE_PERIODS'] = [{'mouse': 'A', 'start': '2027-01-01 10:30', 'end': '2027-01-01 11:00'}]
    res = compute_group_analysis(tmp_path, groups, settings=cfg)
    a = res['data'][res['data'].animal == 'A'].absolute_temperature_c.to_numpy()
    assert np.isfinite(a[0]) and np.isnan(a[1]) and np.isfinite(a[2:]).all()

    cfg['EXCLUDE_PERIODS'] = ['typo, start, end']
    with pytest.warns(RuntimeWarning, match='not in any group: typo'):
        compute_group_analysis(tmp_path, groups, settings=cfg)


def test_create_group_plot_writes_settings_record(tmp_path):
    _write_ts(tmp_path / 'A' / 'temperature_timeseries.csv', '2027-01-01T08:00:00Z', 3600, 'A')
    _write_ts(tmp_path / 'B' / 'temperature_timeseries.csv', '2027-01-01T08:00:00Z', 3600, 'B')
    out = create_group_plot(tmp_path, {'WT': ['A'], 'Dravet': ['B']}, settings=config(
        START_TIME='10:00', TIME_WINDOW_HOURS=1, BIN_MINUTES=10, OUTPUT_DIR=str(tmp_path / 'fig'),
        OUTPUT_FILENAME='cmp.png', EXCLUDE_PERIODS=['B, 2027-01-01 10:30, end']))
    record = json.loads((tmp_path / 'fig' / 'cmp_settings.json').read_text())
    assert record['settings']['START_TIME'] == '10:00'
    assert record['mice']['Dravet'][0]['excluded_minutes'] == 30.0


def test_import_finds_export_two_levels_down(tmp_path):
    from PySide6 import QtWidgets
    from ultramic_studio.recorder.group_thermal_dialog import GroupThermalPlotDialog

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    exp = tmp_path / '16-11-26-3D-1WT'
    _make_roi_run(exp / 'recording_20261116_111022' / 'roi_x',
                  [{'mouse_id': 'WT', 'genotype': 'WT'}, {'mouse_id': 'D-0', 'genotype': 'D'}])
    (exp / 'recording_20261116_111022' / 'video_parts').mkdir()
    dialog = GroupThermalPlotDialog(None, None, tmp_path / 'nowhere')
    dialog.import_cage_roi_folder(exp, mode='replace')
    rows = {dialog.table.item(r, 0).text(): dialog._row_entries(r) for r in range(dialog.table.rowCount())}
    assert set(rows) == {'WT', 'Dravet'}
    dialog.table.setRowCount(0)
    dialog._add_group('All')
    assert dialog.add_folder_to_group(0, exp) == 2
    dialog.close()
    app.processEvents()


def test_import_merges_genotype_aliases(tmp_path):
    from PySide6 import QtWidgets
    from ultramic_studio.recorder.group_thermal_dialog import GroupThermalPlotDialog

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    _make_roi_run(tmp_path / 'a' / 'roi_1', [{'mouse_id': 'M1', 'genotype': 'Dravet'}])
    _make_roi_run(tmp_path / 'b' / 'roi_2', [{'mouse_id': 'M2', 'genotype': 'D'}, {'mouse_id': 'M3', 'genotype': 'wt'}])
    dialog = GroupThermalPlotDialog(None, None, tmp_path / 'nowhere')
    dialog.import_cage_roi_folder(tmp_path / 'a', mode='replace')
    dialog.import_cage_roi_folder(tmp_path / 'b', mode='add')
    rows = {dialog.table.item(r, 0).text(): dialog._row_entries(r) for r in range(dialog.table.rowCount())}
    assert set(rows) == {'Dravet', 'WT'} and len(rows['Dravet']) == 2
    dialog.exclusions.setPlainText('M2, 2027-01-01 07:00, end\n# a comment')
    dialog._accept()
    assert dialog.result_data['EXCLUDE_PERIODS'] == ['M2, 2027-01-01 07:00, end']
    dialog.exclusions.setPlainText('M2, not-a-date, end')
    dialog.result_data = None
    from unittest import mock
    with mock.patch.object(QtWidgets.QMessageBox, 'warning') as warn:
        dialog._accept()
    assert warn.called and dialog.result_data is None
    dialog.close()
    app.processEvents()


def test_recording_start_mode_warns_when_clock_times_differ(tmp_path):
    _make_roi_run(tmp_path / 'a', [{'mouse_id': 'WT_01', 'genotype': 'WT'}], start_iso='2027-01-01T07:00:00Z')
    _make_roi_run(tmp_path / 'b', [{'mouse_id': 'D_01', 'genotype': 'Dravet'}], start_iso='2027-01-05T12:00:00Z')
    groups = {'WT': [str(tmp_path / 'a' / 'WT_01')], 'Dravet': [str(tmp_path / 'b' / 'D_01')]}
    with pytest.warns(RuntimeWarning, match='different clock times'):
        compute_group_analysis(None, groups, settings=config(START_TIME='recording', TIME_WINDOW_HOURS=1, BIN_MINUTES=1))


def test_dialog_opens_with_recording_start_time(tmp_path):
    """Saved START_TIME='recording' (align to first frame) must not crash the dialog."""
    import json
    from PySide6 import QtCore, QtWidgets
    from ultramic_studio.recorder.group_thermal_dialog import GroupThermalPlotDialog

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    preferences = QtCore.QSettings(str(tmp_path / 'settings.ini'), QtCore.QSettings.Format.IniFormat)
    preferences.setValue(GroupThermalPlotDialog.SETTINGS_KEY, json.dumps({
        'groups': {'Dravet': ['D_01/temperature_timeseries.csv']},
        'START_TIME': 'recording',
        'LIGHTS_ON_TIME': '10:30',
        'LIGHTS_OFF_TIME': '22:30',
        'timezone': 'Asia/Jerusalem',
    }))

    dialog = GroupThermalPlotDialog(None, preferences, tmp_path)
    assert dialog.start_from_recording.isChecked()
    assert not dialog.start_time.isEnabled()
    dialog._accept()
    assert dialog.result_data['START_TIME'] == 'recording'

    dialog2 = GroupThermalPlotDialog(None, preferences, tmp_path)
    assert dialog2.start_from_recording.isChecked()
    dialog2.start_from_recording.setChecked(False)
    assert dialog2.start_time.isEnabled()
    dialog2._accept()
    assert dialog2.result_data['START_TIME'] == '07:00'
    dialog.close()
    dialog2.close()
    app.processEvents()


def test_load_npz_frames_matches_csv_values(tmp_path):
    start = 1_800_000_000_000_000_000
    frames = [np.full((5, 5), 30.0 + i) for i in range(6)]
    # Place a clear peak at center
    for i, f in enumerate(frames):
        f[2, 2] = 32.0 + i

    # Write seek CSV
    csv_path = tmp_path / 'mouse.csv'
    write_seek(csv_path, start_ns=start, frames=frames, step_ns=1_000_000_000)

    # Write NPZ chunks
    mouse_dir = tmp_path / 'mouse_npz'
    pixels_dir = mouse_dir / 'pixels'
    pixels_dir.mkdir(parents=True)
    np.savez(pixels_dir / 'part_000001.npz',
             pixels=np.array(frames[:3]),
             timestamp_utc_ns=np.array([start + i * 1_000_000_000 for i in range(3)], dtype=np.int64),
             source_frame_index=np.arange(3, dtype=np.int64))
    np.savez(pixels_dir / 'part_000002.npz',
             pixels=np.array(frames[3:]),
             timestamp_utc_ns=np.array([start + (i + 3) * 1_000_000_000 for i in range(3)], dtype=np.int64),
             source_frame_index=np.arange(3, 6, dtype=np.int64))

    cfg = config()
    df_csv = load_mouse_csv(csv_path, cfg)
    df_npz_part = load_mouse_csv(pixels_dir / 'part_000001.npz', cfg)
    df_npz_dir = load_mouse_csv(mouse_dir, cfg)

    # NPZ chunks should match CSV exactly
    np.testing.assert_allclose(df_csv.temperature_c, df_npz_dir.temperature_c)
    assert list(df_csv.datetime_utc) == list(df_npz_dir.datetime_utc)
    assert len(df_npz_part) == 6  # Single part detected sibling part_000002.npz
    assert df_npz_dir.mouse_id.iloc[0] == 'mouse_npz'


def test_group_plot_accepts_npz_directory(tmp_path):
    start = 1_800_000_000_000_000_000
    frames = [np.full((3, 3), 30.0) for _ in range(600)]

    # Group WT in NPZ chunks
    wt_dir = tmp_path / 'WT_mouse'
    (wt_dir / 'pixels').mkdir(parents=True)
    np.savez(wt_dir / 'pixels' / 'part_000001.npz',
             pixels=np.array(frames),
             timestamp_utc_ns=np.array([start + i * 1_000_000_000 for i in range(600)], dtype=np.int64))

    # Group Dravet in CSV
    dr_path = tmp_path / 'dr.csv'
    write_seek(dr_path, start_ns=start, frames=frames)

    cfg = config(OUTPUT_DIR=str(tmp_path), BIN_MINUTES=1, PLOT_HOURS=1,
                 MIN_SAMPLES_PER_MINUTE=30, MINUTE_COVERAGE_FRACTION=.8)
    groups = {'WT': [str(wt_dir)], 'Dravet': ['dr.csv']}
    output = create_group_plot(tmp_path, groups, settings=cfg)
    assert output.is_file()


def test_import_cage_roi_auto_populates_groups(tmp_path):
    from PySide6 import QtWidgets
    from ultramic_studio.recorder.group_thermal_dialog import GroupThermalPlotDialog

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    run_dir = tmp_path / 'roi_run'
    run_dir.mkdir()

    # Create roi_config.json
    config_data = {
        'schema_version': 1,
        'cages': [
            {'mouse_id': 'WT_01', 'genotype': 'WT', 'roi': [0, 0, 10, 10]},
            {'mouse_id': 'WT_02', 'genotype': 'WT', 'roi': [10, 0, 10, 10]},
            {'mouse_id': 'DR_01', 'genotype': 'Dravet', 'roi': [20, 0, 10, 10]},
        ]
    }
    (run_dir / 'roi_config.json').write_text(json.dumps(config_data))

    # Create dummy timeseries and pixels
    for cage in config_data['cages']:
        m_dir = run_dir / cage['mouse_id']
        m_dir.mkdir()
        (m_dir / 'pixels').mkdir()
        np.savez(m_dir / 'pixels' / 'part_000001.npz',
                 pixels=np.full((2, 5, 5), 30.0),
                 timestamp_utc_ns=np.array([1_800_000_000_000_000_000, 1_800_001_000_000_000_000], dtype=np.int64))
        df = pd.DataFrame({
            'timestamp_utc_iso': ['2027-01-01T07:00:00Z', '2027-01-01T07:00:01Z'],
            'temperature_c': [30.5, 30.6],
            'mouse_id': [cage['mouse_id'], cage['mouse_id']]
        })
        df.to_csv(m_dir / 'temperature_timeseries.csv', index=False)

    dialog = GroupThermalPlotDialog(None, None, run_dir)
    # Verify auto-import populated groups
    assert dialog.table.rowCount() == 2
    row_data = {dialog.table.item(r, 0).text(): dialog.table.item(r, 1).text() for r in range(dialog.table.rowCount())}
    assert 'WT' in row_data and 'Dravet' in row_data
    assert 'WT_01/temperature_timeseries.csv' in row_data['WT']
    assert 'WT_02/temperature_timeseries.csv' in row_data['WT']
    assert 'DR_01/temperature_timeseries.csv' in row_data['Dravet']

    # Test switching to raw pixels mode
    dialog.mode_pixels.setChecked(True)
    row_data_pixels = {dialog.table.item(r, 0).text(): dialog.table.item(r, 1).text() for r in range(dialog.table.rowCount())}
    assert 'WT_01/pixels' in row_data_pixels['WT']
    assert 'DR_01/pixels' in row_data_pixels['Dravet']

    dialog.close()
    app.processEvents()


def test_midday_start_48h_linear_alignment_marks_missing_as_nan(tmp_path):
    """Ensure multi-day or non-folded tests starting mid-day anchor to start_time on test day

    and mark unrecorded lead-in as NaN without cuts or modulo wrapping.
    """
    # Recording starts at 10:20:00 on Nov 10, 2026 local (Asia/Jerusalem is UTC+2)
    # 10:20 local = 08:20 UTC
    start_utc = pd.Timestamp('2026-11-10 08:20:00', tz='UTC')
    # 48 hours with 1-second intervals
    times = pd.date_range(start_utc, periods=48 * 3600, freq='1s')
    # Synthetic temp: constant 25.0 C, with a sharp drop at hour 32 to 18.0 C
    temps = np.full(len(times), 25.0)
    # hour 32 relative to 07:00 Nov 10 = Nov 11 15:00 local (13:00 UTC)
    drop_mask = times >= pd.Timestamp('2026-11-11 13:00:00', tz='UTC')
    temps[drop_mask] = 18.0

    csv_path = tmp_path / 'mouse_48h.csv'
    df = pd.DataFrame({
        'timestamp_utc_iso': times.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'temperature_c': temps,
        'mouse_id': 'WT_01',
    })
    df.to_csv(csv_path, index=False)

    # 1. Test align_mouse_data directly
    loaded_df = load_mouse_csv(csv_path, DEFAULT_PLOT_SETTINGS)
    sec, aligned_temps, start_ts = align_mouse_data(
        loaded_df,
        start_time='07:00',
        window_hours=48.0,
        timezone_name='Asia/Jerusalem',
    )

    # Check anchor start_ts
    assert start_ts.year == 2026
    assert start_ts.month == 11
    assert start_ts.day == 10
    assert start_ts.hour == 7
    assert start_ts.minute == 0

    # First recorded point is at 10:20:00, exactly 3h20m = 12000s after 07:00
    assert sec[0] == 12000.0
    # Times are strictly monotonic (no phase folding / cuts)
    assert np.all(np.diff(sec) > 0)
    # The drop happens at sec >= (32 * 3600)
    drop_indices = np.where(aligned_temps == 18.0)[0]
    assert sec[drop_indices[0]] == 32 * 3600

    # 2. Test one_second_grid has NaNs for the missing 0..11999 seconds
    grid = one_second_grid(sec, aligned_temps, duration=48 * 3600)
    assert len(grid) == 48 * 3600
    assert grid['temperature_c'].iloc[:12000].isna().all()
    assert not grid['temperature_c'].iloc[12000:].isna().all()

    # 3. Test full pipeline compute_group_analysis & draw_group_figure
    cfg = dict(DEFAULT_PLOT_SETTINGS)
    cfg['START_TIME'] = '07:00'
    cfg['TIME_WINDOW_HOURS'] = 48.0
    cfg['TIMEZONE'] = 'Asia/Jerusalem'
    cfg['OUTPUT_DIR'] = str(tmp_path)

    results = compute_group_analysis(
        tmp_path,
        {'WT': [csv_path]},
        settings=cfg,
    )
    fig = draw_group_figure(results)
    assert fig is not None
    # Verify the first few bins in extracted timeseries are NaN
    data_df = results['data']
    mouse_data = data_df[data_df['animal'] == 'WT_01']
    assert mouse_data['absolute_temperature_c'].iloc[:6].isna().all()
    # At hour 4 (bin index 8 for 30m bins), temperature is valid ~25.0
    assert np.isclose(mouse_data['absolute_temperature_c'].iloc[8], 25.0)
    # At hour 33 (bin index 66 for 30m bins), temperature is valid ~18.0
    assert np.isclose(mouse_data['absolute_temperature_c'].iloc[66], 18.0)



def test_time_axis_mode_hides_single_session_dates():
    from ultramic_studio.recorder.group_thermal_plot import _time_axis_mode

    def results(*time0s):
        return {'start_ts': pd.Timestamp(time0s[0]),
                'mice': {'A': [{'mouse_id': f'm{i}', 'time0': t} for i, t in enumerate(time0s)]}}

    assert _time_axis_mode(results('2026-11-26T14:05:00+02:00', '2026-11-26T14:05:00+02:00')) == 'date'
    assert _time_axis_mode(results('2026-11-26T14:05:00+02:00', '2026-11-10T14:05:00+02:00')) == 'clock'
    assert _time_axis_mode(results('2026-11-26T14:05:00+02:00', '2026-11-10T10:20:00+02:00')) == 'hours'


def test_mean_labels_do_not_overlap_when_group_means_are_close():
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from ultramic_studio.recorder.group_thermal_plot import LABEL_GAP_PT, _place_mean_labels

    fig, ax = plt.subplots()
    ax.set_ylim(-1, 1)
    _place_mean_labels(ax, {0: [(0.40, 'b'), (0.45, 'r')], 1: [(-0.35, 'b'), (-0.40, 'r')]}, 80.0)
    for x_pos in (0, 1):
        anns = [a for a in ax.texts if a.xy[0] == x_pos]
        ys = sorted(a.xy[1] * 80.0 + a.xyann[1] for a in anns)
        assert len(ys) == 2
        assert ys[1] - ys[0] >= LABEL_GAP_PT - 1e-9
    plt.close(fig)


def test_subtract_cage_floor_removes_room_swings(tmp_path):
    # Mouse 8 C above a floor that swings with the "room": corrected trace must be flat.
    start = pd.Timestamp('2027-01-01T08:00:00Z')
    n = 7200
    floor = 18.0 + np.sin(np.arange(n) / n * 2 * np.pi)
    path = tmp_path / 'M' / 'temperature_timeseries.csv'
    path.parent.mkdir()
    pd.DataFrame({'timestamp_utc_ns': start.value + np.arange(n, dtype=np.int64) * 1_000_000_000,
                  'temperature_c': floor + 8.0, 'roi_mean_c': floor, 'mouse_id': 'M'}).to_csv(path, index=False)

    raw = load_mouse_csv(path, config())
    corrected = load_mouse_csv(path, config(SUBTRACT_CAGE_FLOOR=True))
    assert raw.temperature_c.max() - raw.temperature_c.min() > 1.9
    assert np.allclose(corrected.temperature_c, 8.0)

    # Without a floor column the option must fail loudly instead of plotting raw values
    _write_ts(tmp_path / 'N' / 'temperature_timeseries.csv', '2027-01-01T08:00:00Z', 10, 'N')
    with pytest.raises(ValueError, match='Subtract cage floor'):
        load_mouse_csv(tmp_path / 'N' / 'temperature_timeseries.csv', config(SUBTRACT_CAGE_FLOOR=True))


def test_dialog_saves_subtract_cage_floor(tmp_path):
    import json
    from PySide6 import QtCore, QtWidgets
    from ultramic_studio.recorder.group_thermal_dialog import GroupThermalPlotDialog

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    preferences = QtCore.QSettings(str(tmp_path / 'settings.ini'), QtCore.QSettings.Format.IniFormat)
    preferences.setValue(GroupThermalPlotDialog.SETTINGS_KEY, json.dumps({
        'groups': {'WT': ['A/temperature_timeseries.csv']}, 'SUBTRACT_CAGE_FLOOR': True}))
    dialog = GroupThermalPlotDialog(None, preferences, tmp_path)
    assert dialog.subtract_floor.isChecked()
    dialog.subtract_floor.setChecked(False)
    dialog._accept()
    assert dialog.result_data['SUBTRACT_CAGE_FLOOR'] is False
