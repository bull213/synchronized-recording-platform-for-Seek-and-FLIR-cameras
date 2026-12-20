"""Recorder dialog for selecting CSV groups and thermal plot settings."""
from __future__ import annotations

import json
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PySide6 import QtCore, QtWidgets as W

from ultramic_studio.recorder.group_thermal_plot import DEFAULT_PLOT_SETTINGS, parse_exclusions, parse_time_str
from ultramic_studio.settings import app_settings

# Genotype labels typed in the Cage ROI tool that mean the same group
GENOTYPE_ALIASES = {
    'd': 'Dravet', 'dr': 'Dravet', 'drv': 'Dravet', 'dravet': 'Dravet',
    'wt': 'WT', 'wildtype': 'WT', 'wild type': 'WT', 'wild-type': 'WT',
}


def normalize_genotype(label: str) -> str:
    label = (label or '').strip()
    return GENOTYPE_ALIASES.get(label.lower(), label) or 'WT'


class GroupThermalPlotDialog(W.QDialog):
    """Edit and persist multi-mouse plot settings without editing Python files."""

    SETTINGS_KEY = 'group_plot/config'

    def __init__(self, parent, preferences, initial_dir):
        super().__init__(parent)
        self.preferences = preferences or app_settings('GroupThermalPlot')
        self.result_data = None
        self._last_imported_roi_folder = None
        self._last_imported_cages = []
        self.setWindowTitle('Multi-mouse thermal plot settings')
        self.setMinimumWidth(760)

        saved = self.preferences.value(self.SETTINGS_KEY, '', type=str)
        try:
            data = json.loads(saved) if saved else {}
        except (TypeError, json.JSONDecodeError):
            data = {}

        self.groups = data.get('groups', {})
        self.input_dir = W.QLineEdit(data.get('input_dir', str(initial_dir)))
        self.output_dir = W.QLineEdit(data.get('output_dir', ''))
        self.output_name = W.QLineEdit(data.get('output_filename', DEFAULT_PLOT_SETTINGS['OUTPUT_FILENAME']))

        layout = W.QVBoxLayout(self)

        # File location header
        form = W.QFormLayout()
        layout.addLayout(form)
        form.addRow('Default data folder', self._directory_row(self.input_dir, 'Select default data folder'))

        # Data mode selector
        mode_box = W.QHBoxLayout()
        mode_label = W.QLabel('Data source:')
        mode_label.setStyleSheet('font-weight: bold;')
        self.mode_timeseries = W.QRadioButton('Pre-extracted timeseries (temperature_timeseries.csv — 1 file per mouse, instant)')
        self.mode_pixels = W.QRadioButton('Raw pixel chunks (pixels/part_*.npz — custom hotspot extraction)')
        self.mode_timeseries.setChecked(True)
        mode_box.addWidget(mode_label)
        mode_box.addWidget(self.mode_timeseries)
        mode_box.addWidget(self.mode_pixels)
        mode_box.addStretch(1)
        layout.addLayout(mode_box)

        # Group table
        table_label = W.QLabel('Groups and single-mouse thermal files (CSV or NPZ):')
        table_label.setStyleSheet('font-weight: bold; margin-top: 6px;')
        layout.addWidget(table_label)

        self.table = W.QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(['Group / genotype', 'Thermal files / folders (1 mouse per entry; separate with ;)'])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 160)
        self.table.setMinimumHeight(150)
        layout.addWidget(self.table)

        group_buttons = W.QHBoxLayout()
        import_roi = W.QPushButton('Import Cage ROI export…')
        import_roi.setStyleSheet('font-weight: bold; background-color: #243447; color: #4c9aff; padding: 4px 10px;')
        add_group = W.QPushButton('Add group')
        remove_group = W.QPushButton('Remove selected group')
        add_files = W.QPushButton('Add files to group…')
        add_folder = W.QPushButton('Add folder to group…')
        group_buttons.addWidget(import_roi)
        group_buttons.addWidget(add_group)
        group_buttons.addWidget(remove_group)
        group_buttons.addWidget(add_files)
        group_buttons.addWidget(add_folder)
        group_buttons.addStretch(1)
        layout.addLayout(group_buttons)

        import_roi.setToolTip('Add every mouse of a Cage ROI export (or an experiment folder that contains one) '
                              'to the groups named by its genotypes. Can be repeated for exports in other locations.')
        add_files.setToolTip('Add single-mouse CSV/NPZ files from any location to the selected group.')
        add_folder.setToolTip('Add a mouse folder, a Cage ROI export folder or an experiment folder from any location '
                              '(including network paths) to the selected group. All mice found inside are added.')
        import_roi.clicked.connect(lambda: self.import_cage_roi_folder())
        add_group.clicked.connect(lambda: self._add_group())
        remove_group.clicked.connect(self._remove_group)
        add_files.clicked.connect(self._choose_files)
        add_folder.clicked.connect(self._choose_folder)
        self.mode_timeseries.toggled.connect(self._apply_mode_to_table)

        init_path = Path(initial_dir) if initial_dir else None
        if init_path and ((init_path / 'roi_config.json').is_file() or (init_path / 'manifest.json').is_file()):
            self.import_cage_roi_folder(init_path, mode='replace')
        else:
            for name, files in self.groups.items():
                self._add_group(name, files)
            if self.table.rowCount() == 0:
                self._add_group('WT')
                self._add_group('Dravet')

        # Analysis options
        options_label = W.QLabel('Analysis and lighting parameters:')
        options_label.setStyleSheet('font-weight: bold; margin-top: 10px;')
        layout.addWidget(options_label)

        options = W.QFormLayout()
        layout.addLayout(options)
        self.controls = {}

        # Start Time (Time 0 clock alignment)
        saved_start = data.get('START_TIME', data.get('start_time', '07:00'))
        st = parse_time_str(saved_start)  # None means "align to recording start"
        start_from_recording = st is None
        if st is None:
            st = parse_time_str(DEFAULT_PLOT_SETTINGS['START_TIME'])
        self.start_time = W.QTimeEdit(QtCore.QTime(st.hour, st.minute))
        self.start_time.setDisplayFormat('HH:mm')
        self.start_time.setToolTip('Reference clock time (e.g. 05:00 or 07:00). All mice align with Time 0 at this clock time.')
        self.start_from_recording = W.QCheckBox('Align to recording start')
        self.start_from_recording.setToolTip('Time 0 is the first frame of each recording instead of a fixed clock time.')
        self.start_from_recording.toggled.connect(lambda checked: self.start_time.setEnabled(not checked))
        self.start_from_recording.setChecked(start_from_recording)
        self.start_time.setEnabled(not start_from_recording)
        start_box = W.QHBoxLayout()
        start_box.addWidget(self.start_time)
        start_box.addSpacing(16)
        start_box.addWidget(self.start_from_recording)
        start_box.addStretch(1)
        options.addRow('Start time (Time 0 clock)', start_box)
        self.controls['start_time'] = self.start_time
        self.controls['start_from_recording'] = self.start_from_recording

        # Time Window (e.g. 24h, 48h, etc.)
        saved_win = int(data.get('TIME_WINDOW_HOURS', data.get('plot_hours', 24)))
        self.time_window = W.QSpinBox()
        self.time_window.setRange(1, 336)
        self.time_window.setValue(saved_win)
        self.time_window.setSuffix(' hours')
        self.time_window.setToolTip('Duration of analysis window (e.g. 24h, 48h, etc.).')
        options.addRow('Time window', self.time_window)
        self.controls['time_window'] = self.time_window
        self.controls['plot_hours'] = self.time_window

        # Light-Dark Cycle
        cycle_box = W.QHBoxLayout()
        saved_on = data.get('LIGHTS_ON_TIME', f"{data.get('lights_on', 7):02d}:00")
        on_t = parse_time_str(saved_on) or parse_time_str(DEFAULT_PLOT_SETTINGS['LIGHTS_ON_TIME'])
        self.lights_on = W.QTimeEdit(QtCore.QTime(on_t.hour, on_t.minute))
        self.lights_on.setDisplayFormat('HH:mm')
        self.lights_on.setToolTip('Clock time when lights turn ON in the animal facility.')

        saved_off = data.get('LIGHTS_OFF_TIME', f"{data.get('lights_off', 19):02d}:00")
        off_t = parse_time_str(saved_off) or parse_time_str(DEFAULT_PLOT_SETTINGS['LIGHTS_OFF_TIME'])
        self.lights_off = W.QTimeEdit(QtCore.QTime(off_t.hour, off_t.minute))
        self.lights_off.setDisplayFormat('HH:mm')
        self.lights_off.setToolTip('Clock time when lights turn OFF in the animal facility.')

        cycle_box.addWidget(W.QLabel('Lights ON:'))
        cycle_box.addWidget(self.lights_on)
        cycle_box.addSpacing(16)
        cycle_box.addWidget(W.QLabel('Lights OFF:'))
        cycle_box.addWidget(self.lights_off)
        cycle_box.addStretch(1)
        options.addRow('Light–dark cycle', cycle_box)
        self.controls['lights_on'] = self.lights_on
        self.controls['lights_off'] = self.lights_off

        # Facility Timezone
        self._add_line(options, 'timezone', 'Facility timezone (IANA)', data.get('timezone', DEFAULT_PLOT_SETTINGS['TIMEZONE']))

        # Elapsed time bin
        self._add_spin(options, 'bin_minutes', 'Elapsed-time bin (minutes)', 1, 1440, 30, data)

        # Sampling match toggle
        self.match_common = W.QCheckBox('Match 1-second sampling across all mice (equal observation opportunity)')
        self.match_common.setChecked(bool(data.get('MATCH_COMMON_SUPPORT', True)))
        options.addRow('', self.match_common)
        self.controls['match_common'] = self.match_common

        # Room-temperature correction
        self.subtract_floor = W.QCheckBox('Subtract cage-floor temperature (remove room-temperature swings)')
        self.subtract_floor.setToolTip(
            'Plots each mouse as its warmest pixel minus the average of its cage area.\n'
            'The camera reads fur, which follows the room: if the room is colder at night, '
            'mice look colder at night too.\nNeeds Cage ROI exports (temperature_timeseries.csv).')
        self.subtract_floor.setChecked(bool(data.get('SUBTRACT_CAGE_FLOOR', False)))
        options.addRow('', self.subtract_floor)
        self.controls['subtract_floor'] = self.subtract_floor

        # Excluded periods (unusable data, e.g. mouse removed from its cage or on a heating pad)
        self.exclusions = W.QPlainTextEdit()
        self.exclusions.setPlaceholderText(
            'One per line:  mouse, from, to   (local time YYYY-MM-DD HH:MM; "end" = until the recording ends)\n'
            'e.g.  D_02, 2026-11-11 15:15, end\n'
            '      4415, 2026-11-25 10:00, 2026-11-25 14:00')
        self.exclusions.setToolTip('Data of that mouse in that period is ignored. The mouse can be given by its '
                                   'mouse ID or its mouse folder name. Lines starting with # are ignored.')
        self.exclusions.setFixedHeight(84)
        saved_excl = data.get('EXCLUDE_PERIODS') or []
        if isinstance(saved_excl, str):
            saved_excl = saved_excl.splitlines()
        self.exclusions.setPlainText('\n'.join(
            r if isinstance(r, str) else f"{r.get('mouse', '')}, {r.get('start') or 'start'}, {r.get('end') or 'end'}"
            for r in saved_excl))
        options.addRow('Excluded periods', self.exclusions)
        self.controls['exclusions'] = self.exclusions

        # Output options (PNG only)
        out_label = W.QLabel('Output figure settings (PNG):')
        out_label.setStyleSheet('font-weight: bold; margin-top: 10px;')
        layout.addWidget(out_label)

        out_form = W.QFormLayout()
        layout.addLayout(out_form)
        out_form.addRow('PNG output folder (blank = default)', self._directory_row(self.output_dir, 'Select PNG output folder', allow_blank=True))
        out_form.addRow('PNG filename', self.output_name)

        buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok | W.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _directory_row(self, edit, title, allow_blank=False):
        row = W.QWidget()
        box = W.QHBoxLayout(row)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(edit, 1)
        button = W.QPushButton('Browse…')
        box.addWidget(button)

        def browse():
            start = edit.text() or str(Path(self.input_dir.text() or Path.cwd()))
            selected = W.QFileDialog.getExistingDirectory(self, title, start)
            if selected:
                edit.setText(selected)
        button.clicked.connect(browse)
        return row

    def _add_group(self, name='', files=None):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, W.QTableWidgetItem(str(name)))
        self.table.setItem(row, 1, W.QTableWidgetItem('; '.join(files or [])))

    def _remove_group(self):
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)

    # ------------------------------------------------------------------
    # Group entries: files and folders may come from any location
    # ------------------------------------------------------------------

    def _store_path(self, path: Path | str) -> str:
        """Return the table entry for a path: relative to the default data folder if inside it, else absolute."""
        p_res = Path(path).resolve()
        text = self.input_dir.text().strip()
        if text:
            try:
                return p_res.relative_to(Path(text).resolve()).as_posix()
            except (ValueError, OSError):
                pass
        return str(p_res)

    def _entry_path(self, entry: str) -> Path:
        """Resolve a table entry back to a filesystem path."""
        path = Path(entry)
        if not path.is_absolute():
            path = Path(self.input_dir.text().strip() or Path.cwd()) / path
        return path

    @staticmethod
    def _is_mouse_dir(path: Path) -> bool:
        return path.is_dir() and ((path / 'temperature_timeseries.csv').is_file() or (path / 'pixels').is_dir())

    @classmethod
    def _find_mouse_dirs(cls, folder: Path) -> list[Path]:
        """Mouse folders in `folder`: itself, its children, or its grandchildren (experiment → ROI run → mice)."""
        folder = Path(folder)
        if folder.name == 'pixels' and cls._is_mouse_dir(folder.parent):
            return [folder.parent]
        if cls._is_mouse_dir(folder):
            return [folder]
        try:
            children = sorted(p for p in folder.iterdir() if p.is_dir())
        except OSError:
            return []
        mice = [p for p in children if cls._is_mouse_dir(p)]
        if mice:
            return mice
        found = []
        for child in children:
            try:
                found.extend(sorted(p for p in child.iterdir() if cls._is_mouse_dir(p)))
            except OSError:
                continue
        return found

    def _mouse_target(self, mouse_dir: Path) -> Path:
        """Pick the file/folder to load for a mouse according to the data-source mode."""
        use_pixels = hasattr(self, 'mode_pixels') and self.mode_pixels.isChecked()
        if use_pixels and (mouse_dir / 'pixels').is_dir():
            return mouse_dir / 'pixels'
        if (mouse_dir / 'temperature_timeseries.csv').is_file():
            return mouse_dir / 'temperature_timeseries.csv'
        return mouse_dir

    def _row_entries(self, row: int) -> list[str]:
        item = self.table.item(row, 1)
        return [f.strip() for f in (item.text() if item else '').split(';') if f.strip()]

    def _append_entries(self, row: int, entries: list[str]):
        current = self._row_entries(row)
        for entry in entries:
            if entry not in current:
                current.append(entry)
        self.table.item(row, 1).setText('; '.join(current))

    def _choose_files(self):
        row = self.table.currentRow()
        if row < 0:
            W.QMessageBox.information(self, 'Add files', 'Select a group row first.')
            return
        start_folder = self.input_dir.text() or str(Path.cwd())
        paths, _ = W.QFileDialog.getOpenFileNames(
            self, 'Select one or more single-mouse thermal files', start_folder,
            'Thermal files (*.csv *.npz);;NumPy archives (*.npz);;CSV files (*.csv);;All files (*.*)')
        if paths:
            self._append_entries(row, [self._store_path(p) for p in paths])

    def _choose_folder(self):
        row = self.table.currentRow()
        if row < 0:
            W.QMessageBox.information(self, 'Add folder', 'Select a group row first.')
            return
        start_folder = self.input_dir.text() or str(Path.cwd())
        folder = W.QFileDialog.getExistingDirectory(
            self, 'Select a mouse folder, Cage ROI export folder or experiment folder', start_folder)
        if folder:
            self.add_folder_to_group(row, folder)

    def add_folder_to_group(self, row: int, folder: Path | str) -> int:
        """Add every mouse found in `folder` to the group in `row`. Returns the number of mice added."""
        folder = Path(folder)
        mice = self._find_mouse_dirs(folder)
        if not mice:
            # e.g. experiment folder → recording folder → roi_* export → mouse folders
            for run in self._find_roi_runs(folder):
                mice.extend(self._find_mouse_dirs(run))
        if mice:
            entries = [self._store_path(self._mouse_target(m)) for m in mice]
        elif folder.is_dir() and (any(folder.glob('*.npz')) or any(folder.glob('*.csv'))):
            entries = [self._store_path(folder)]  # a folder of NPZ chunks or a single-mouse folder
        else:
            W.QMessageBox.warning(self, 'No mice found',
                                  f'No mouse folders (with temperature_timeseries.csv or pixels/) found in:\n{folder}')
            return 0
        self._append_entries(row, entries)
        return len(entries)

    @staticmethod
    def _find_roi_runs(folder: Path, depth: int = 2) -> list[Path]:
        """Cage ROI export folders: `folder` itself, or subfolders up to `depth` levels down
        (experiment folder → recording folder → roi_* export)."""
        def is_run(p):
            return (p / 'roi_config.json').is_file() or (p / 'manifest.json').is_file()
        if is_run(folder):
            return [folder]
        level, found = [folder], []
        for _ in range(depth):
            nxt = []
            for parent in level:
                try:
                    children = sorted(p for p in parent.iterdir() if p.is_dir())
                except OSError:
                    continue
                for child in children:
                    if child.name in ('pixels', 'video_parts'):
                        continue
                    (found if is_run(child) else nxt).append(child)
            if found:
                return found
            level = nxt
        return found

    @classmethod
    def _cages_for_run(cls, run_path: Path) -> list[dict]:
        """Return [{'mouse_dir': Path, 'genotype': str}] for a Cage ROI export, matched to folders on disk."""
        cages = []
        for name, getter in (('roi_config.json', lambda d: d.get('cages', [])),
                             ('manifest.json', lambda d: d.get('config', {}).get('cages', []))):
            path = run_path / name
            if cages or not path.is_file():
                continue
            try:
                cages = getter(json.loads(path.read_text(encoding='utf-8'))) or []
            except Exception:
                cages = []

        on_disk = cls._find_mouse_dirs(run_path) if run_path.is_dir() else []
        result, used = [], set()
        for c in cages:
            mouse_dir = run_path / str(c.get('mouse_id', ''))
            if c.get('mouse_id') and cls._is_mouse_dir(mouse_dir):
                result.append({'mouse_dir': mouse_dir, 'genotype': (c.get('genotype') or 'WT').strip() or 'WT'})
                used.add(mouse_dir)

        # Mouse folders that do not match a configured cage (e.g. renamed after export)
        leftovers = [m for m in on_disk if m not in used]
        if leftovers:
            genotypes = {(c.get('genotype') or '').strip() for c in cages} - {''}
            only = genotypes.pop() if len(genotypes) == 1 else None
            for m in leftovers:
                genotype = only or ('WT' if 'wt' in m.name.lower() else 'Dravet')
                result.append({'mouse_dir': m, 'genotype': genotype})
        return result

    def _table_has_entries(self) -> bool:
        return any(self._row_entries(r) for r in range(self.table.rowCount()))

    def import_cage_roi_folder(self, folder: Path | str | None = None, mode: str = 'ask'):
        """Import mice from Cage ROI export(s). mode: 'ask' (if the table has entries), 'add' or 'replace'."""
        if not folder:
            start = self.input_dir.text() or str(Path.cwd())
            folder = W.QFileDialog.getExistingDirectory(self, 'Select Cage ROI export or experiment folder', start)
            if not folder:
                return
        folder = Path(folder).resolve()
        runs = self._find_roi_runs(folder) or [folder]

        mice = []
        for run_path in runs:
            mice.extend(self._cages_for_run(run_path))
        if not mice:
            W.QMessageBox.warning(self, 'Invalid ROI run',
                                  f'No mouse folders found in {folder}.\n'
                                  'Select a run folder containing roi_config.json or mouse folders.')
            return

        if mode == 'ask':
            mode = 'replace'
            if self._table_has_entries():
                box = W.QMessageBox(self)
                box.setWindowTitle('Import Cage ROI export')
                box.setText(f'Found {len(mice)} mice in {folder.name}.\n\n'
                            'Add them to the groups already in the table (to combine data from several '
                            'experiments or locations), or replace the table?')
                add_btn = box.addButton('Add to table', W.QMessageBox.ButtonRole.AcceptRole)
                replace_btn = box.addButton('Replace table', W.QMessageBox.ButtonRole.DestructiveRole)
                box.addButton(W.QMessageBox.StandardButton.Cancel)
                box.exec()
                clicked = box.clickedButton()
                if clicked is add_btn:
                    mode = 'add'
                elif clicked is not replace_btn:
                    return

        if mode == 'replace':
            self.table.setRowCount(0)
            self.input_dir.setText(str(runs[0] if len(runs) == 1 else folder))
        self._last_imported_roi_folder = runs[0]

        rows = {self.table.item(r, 0).text().strip(): r for r in range(self.table.rowCount())}
        for m in mice:
            genotype = normalize_genotype(m['genotype'])
            if genotype not in rows:
                self._add_group(genotype)
                rows[genotype] = self.table.rowCount() - 1
            self._append_entries(rows[genotype], [self._store_path(self._mouse_target(m['mouse_dir']))])

    def _apply_mode_to_table(self):
        """Switch every mouse entry between temperature_timeseries.csv and pixels/ to match the data-source mode."""
        use_pixels = self.mode_pixels.isChecked()
        for row in range(self.table.rowCount()):
            updated = []
            for entry in self._row_entries(row):
                path = self._entry_path(entry)
                if path.name == 'temperature_timeseries.csv':
                    mouse_dir = path.parent
                elif path.name == 'pixels':
                    mouse_dir = path.parent
                elif self._is_mouse_dir(path):
                    mouse_dir = path
                else:
                    updated.append(entry)
                    continue
                if use_pixels and (mouse_dir / 'pixels').is_dir():
                    target = mouse_dir / 'pixels'
                elif not use_pixels and (mouse_dir / 'temperature_timeseries.csv').is_file():
                    target = mouse_dir / 'temperature_timeseries.csv'
                else:
                    updated.append(entry)
                    continue
                updated.append(self._store_path(target))
            self.table.item(row, 1).setText('; '.join(updated))

    def _add_spin(self, form, key, label, minimum, maximum, default, saved):
        control = W.QSpinBox()
        control.setRange(minimum, maximum)
        control.setValue(int(saved.get(key, default)))
        form.addRow(label, control)
        self.controls[key] = control

    def _add_line(self, form, key, label, value):
        control = W.QLineEdit(str(value))
        form.addRow(label, control)
        self.controls[key] = control

    def _accept(self):
        groups = {}
        for row in range(self.table.rowCount()):
            name = self.table.item(row, 0).text().strip()
            filenames = [f.strip() for f in self.table.item(row, 1).text().split(';') if f.strip()]
            if not name or not filenames:
                continue
            if name in groups:
                W.QMessageBox.warning(self, 'Invalid groups', f'Duplicate group name: {name}')
                return
            groups[name] = filenames
        if not groups:
            W.QMessageBox.warning(self, 'Invalid groups', 'Add at least one group with single-mouse thermal files (CSV or NPZ).')
            return

        tz_str = self.controls['timezone'].text().strip()
        try:
            ZoneInfo(tz_str)
        except (ZoneInfoNotFoundError, ValueError):
            W.QMessageBox.warning(self, 'Invalid timezone', 'Enter a valid IANA timezone, such as Asia/Jerusalem.')
            return

        filename = self.output_name.text().strip()
        if not filename:
            W.QMessageBox.warning(self, 'Invalid filename', 'Enter a PNG filename.')
            return
        if not filename.lower().endswith('.png'):
            filename += '.png'

        exclusion_lines = [line.strip() for line in self.exclusions.toPlainText().splitlines()
                           if line.strip() and not line.strip().startswith('#')]
        try:
            parse_exclusions(exclusion_lines, tz_str)
        except ValueError as exc:
            W.QMessageBox.warning(self, 'Invalid excluded period', str(exc))
            return

        if self.start_from_recording.isChecked():
            start_time_str = 'recording'
        else:
            start_time_str = self.start_time.time().toString('HH:mm')
        on_time_str = self.lights_on.time().toString('HH:mm')
        off_time_str = self.lights_off.time().toString('HH:mm')
        win_hours = self.time_window.value()

        settings = {
            'START_TIME': start_time_str,
            'TIME_WINDOW_HOURS': win_hours,
            'PLOT_HOURS': win_hours,
            'LIGHTS_ON_TIME': on_time_str,
            'LIGHTS_OFF_TIME': off_time_str,
            'LIGHTS_ON_HOUR': self.lights_on.time().hour(),
            'LIGHTS_OFF_HOUR': self.lights_off.time().hour(),
            'TIMEZONE': tz_str,
            'BIN_MINUTES': self.controls['bin_minutes'].value(),
            'MATCH_COMMON_SUPPORT': self.match_common.isChecked(),
            'SUBTRACT_CAGE_FLOOR': self.subtract_floor.isChecked(),
            'EXCLUDE_PERIODS': exclusion_lines,
            'OUTPUT_DIR': self.output_dir.text().strip() or None,
            'OUTPUT_FILENAME': filename,
            'DPI': DEFAULT_PLOT_SETTINGS['DPI'],
            'VALID_TEMPERATURE_C': DEFAULT_PLOT_SETTINGS['VALID_TEMPERATURE_C'],
            'LEGACY_CALIBRATION': DEFAULT_PLOT_SETTINGS['LEGACY_CALIBRATION'],
            # Retain legacy keys for older test harnesses
            'max_start_minutes': 60,
            'roi_size': 7,
            'plot_hours': win_hours,
            'lights_on': self.lights_on.time().hour(),
            'lights_off': self.lights_off.time().hour(),
            'timezone': tz_str,
            'output_filename': filename,
        }

        self.result_data = {
            'input_dir': self.input_dir.text().strip(),
            'groups': groups,
            **settings,
        }
        self.preferences.setValue(self.SETTINGS_KEY, json.dumps(self.result_data))
        self.accept()
