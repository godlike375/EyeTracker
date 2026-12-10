from typing import Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QLocale, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from new_settings import AppSettings, BoundCheckBox, BoundLineEdit, ObservableValue
from view.i18n import tr


COMBO_OPTIONS: Dict[str, List[Tuple[object, str]]] = {
    'rotate_degree': [(0, '0°'), (90, '90°'), (180, '180°'), (270, '270°')],
    'language': [('ru', 'Русский (ru)'), ('en', 'English (en)')],
    'baud_rate': [
        (9600, '9600'),
        (19200, '19200'),
        (38400, '38400'),
        (57600, '57600'),
        (115200, '115200'),
    ],
    'yolo_imgsz': [(320, '320'), (480, '480'), (640, '640')],
}

COLOR_KEYS = ('paint_color_r', 'paint_color_g', 'paint_color_b')


class BoundSpinBox(QSpinBox):
    def __init__(self, observable: ObservableValue[int], parent: QWidget = None):
        super().__init__(parent)
        self.observable = observable
        self.updating = False
        min_v = int(observable.min) if observable.min is not None else -10**9
        max_v = int(observable.max) if observable.max is not None else 10**9
        self.setRange(min_v, max_v)
        self.setMinimumWidth(120)
        observable.register_callback(self.update_from_model)
        self.valueChanged.connect(self.on_change)
        self.update_from_model(observable.value)

    def update_from_model(self, value):
        if self.updating or value is None:
            return
        self.updating = True
        try:
            self.setValue(int(value))
        finally:
            self.updating = False

    def on_change(self, value: int):
        if not self.updating:
            self.observable.set_value(int(value))


class BoundDoubleSpinBox(QDoubleSpinBox):
    def __init__(self, observable: ObservableValue[float], parent: QWidget = None):
        super().__init__(parent)
        self.observable = observable
        self.updating = False
        self.setLocale(QLocale(QLocale.Language.English, QLocale.Country.UnitedStates))
        min_v = float(observable.min) if observable.min is not None else -1e9
        max_v = float(observable.max) if observable.max is not None else 1e9
        self.setRange(min_v, max_v)
        self.setDecimals(2)
        span = max_v - min_v
        self.setSingleStep(0.05 if span <= 2.0 else 0.1)
        self.setMinimumWidth(120)
        observable.register_callback(self.update_from_model)
        self.valueChanged.connect(self.on_change)
        self.update_from_model(observable.value)

    def update_from_model(self, value):
        if self.updating or value is None:
            return
        self.updating = True
        try:
            self.setValue(float(value))
        finally:
            self.updating = False

    def on_change(self, value: float):
        if not self.updating:
            self.observable.set_value(round(float(value), 4))


class BoundComboBox(QComboBox):
    def __init__(self, observable: ObservableValue, options: List[Tuple[object, str]],
                 parent: QWidget = None):
        super().__init__(parent)
        self.observable = observable
        self.updating = False
        self.setMinimumWidth(150)
        for data, label in options:
            self.addItem(label, data)
        observable.register_callback(self.update_from_model)
        self.currentIndexChanged.connect(self.on_change)
        self.update_from_model(observable.value)

    def update_from_model(self, value):
        if self.updating:
            return
        self.updating = True
        try:
            idx = self.findData(value)
            if idx < 0 and value is not None:
                self.addItem(str(value), value)
                idx = self.count() - 1
            if idx >= 0:
                self.setCurrentIndex(idx)
        finally:
            self.updating = False

    def on_change(self, index: int):
        if not self.updating and index >= 0:
            self.observable.set_value(self.itemData(index))


class BoundFilePicker(QWidget):
    def __init__(self, observable: ObservableValue[str], dialog_title: str,
                 file_filter: str, parent: QWidget = None):
        super().__init__(parent)
        self.observable = observable
        self.dialog_title = dialog_title
        self.file_filter = file_filter

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.line_edit = BoundLineEdit(observable, self)
        self.line_edit.setMinimumWidth(220)
        self.browse_btn = QPushButton(tr('set.browse'), self)
        self.browse_btn.clicked.connect(self._browse)

        layout.addWidget(self.line_edit, stretch=1)
        layout.addWidget(self.browse_btn)

    def _browse(self):
        current = self.observable.value or ''
        path, _ = QFileDialog.getOpenFileName(
            self, self.dialog_title, current, self.file_filter
        )
        if path:
            self.observable.set_value(path)


class BoundColorPicker(QWidget):
    def __init__(self, obs_r: ObservableValue[int], obs_g: ObservableValue[int],
                 obs_b: ObservableValue[int], parent: QWidget = None):
        super().__init__(parent)
        self.obs_r = obs_r
        self.obs_g = obs_g
        self.obs_b = obs_b

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.swatch = QLabel(self)
        self.swatch.setFixedSize(28, 22)
        self.swatch.setFrameShape(QFrame.Shape.Box)

        self.choose_btn = QPushButton(tr('set.choose_color'), self)
        self.choose_btn.clicked.connect(self._pick_color)

        self.rgb_label = QLabel(self)

        layout.addWidget(self.swatch)
        layout.addWidget(self.choose_btn)
        layout.addWidget(self.rgb_label)
        layout.addStretch()

        for obs in (obs_r, obs_g, obs_b):
            obs.register_callback(self._refresh)
        self._refresh()

    def _current_color(self) -> QColor:
        r = int(self.obs_r.value or 0)
        g = int(self.obs_g.value or 0)
        b = int(self.obs_b.value or 0)
        return QColor(r, g, b)

    def _refresh(self, _=None):
        color = self._current_color()
        self.swatch.setStyleSheet(
            f"background-color: rgb({color.red()}, {color.green()}, {color.blue()});"
            "border: 1px solid #666;"
        )
        self.rgb_label.setText(f"RGB({color.red()}, {color.green()}, {color.blue()})")

    def _pick_color(self):
        color = QColorDialog.getColor(self._current_color(), self, tr('set.overlay_color'))
        if color.isValid():
            self.obs_r.set_value(color.red())
            self.obs_g.set_value(color.green())
            self.obs_b.set_value(color.blue())


class SettingsDialog(QDialog):
    def __init__(self, settings: AppSettings, fields: list = None, tooltips: dict = None,
                 parent=None, sections: list = None,
                 defaults: Optional[Dict[str, object]] = None,
                 on_apply: Optional[Callable[[], None]] = None):
        super().__init__(parent)
        self.setWindowTitle(tr('file.settings').replace('&', ''))
        self.setMinimumWidth(560)
        self.setMinimumHeight(420)

        self.settings = settings
        self.defaults = defaults or {}
        self.on_apply = on_apply
        tooltips = tooltips or {}
        self.widgets: Dict[str, QWidget] = {}
        self.rows: Dict[str, Tuple[QLabel, QWidget]] = {}

        if sections is None:
            sections = [('', fields or [])]

        self._snapshot = settings.to_dict()

        root = QVBoxLayout(self)
        tabs = QTabWidget(self)

        for title, section_fields in sections:
            page = QWidget()
            form = QFormLayout(page)
            form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
            form.setHorizontalSpacing(16)
            form.setVerticalSpacing(10)

            color_added = False
            for name, label in section_fields:
                if name in COLOR_KEYS:
                    if not color_added:
                        obs_r = settings.get_setting('paint_color_r')
                        obs_g = settings.get_setting('paint_color_g')
                        obs_b = settings.get_setting('paint_color_b')
                        if obs_r and obs_g and obs_b:
                            picker = BoundColorPicker(obs_r, obs_g, obs_b, page)
                            lbl = QLabel(tr('set.overlay_color'), page)
                            tip = tooltips.get('paint_color_r')
                            if tip:
                                lbl.setToolTip(tip)
                                picker.setToolTip(tip)
                            form.addRow(lbl, picker)
                            self.widgets['paint_color'] = picker
                            self.rows['paint_color'] = (lbl, picker)
                            color_added = True
                    continue

                obs = settings.get_setting(name)
                if not obs:
                    form.addRow(QLabel(label, page), QLabel("-", page))
                    continue

                widget = self._create_widget(name, obs, page)
                tip = tooltips.get(name)
                if tip:
                    widget.setToolTip(tip)
                label_widget = QLabel(label, page)
                if tip:
                    label_widget.setToolTip(tip)
                form.addRow(label_widget, widget)
                self.widgets[name] = widget
                self.rows[name] = (label_widget, widget)

            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidget(page)
            tabs.addTab(scroll, title or tr('file.settings').replace('&', ''))

        root.addWidget(tabs)

        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        if self.on_apply is not None:
            apply_btn = button_box.addButton(tr('set.apply'), QDialogButtonBox.ButtonRole.ApplyRole)
            apply_btn.clicked.connect(self._handle_apply)
        if self.defaults:
            reset_btn = button_box.addButton(
                tr('set.restore_defaults'), QDialogButtonBox.ButtonRole.ResetRole
            )
            reset_btn.clicked.connect(self._restore_defaults)

        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        root.addWidget(button_box)

        self._connect_dependencies()
        self._update_dependencies()

    def _create_widget(self, name: str, obs: ObservableValue, parent: QWidget) -> QWidget:
        if obs.type is bool:
            return BoundCheckBox(obs, parent=parent)
        if name == 'yolo_model_path':
            return BoundFilePicker(
                obs,
                tr('set.choose_yolo_model'),
                'YOLO Models (*.pt *.onnx *.xml);;All Files (*)',
                parent=parent,
            )
        if name in COMBO_OPTIONS:
            return BoundComboBox(obs, COMBO_OPTIONS[name], parent=parent)
        if obs.type is int:
            return BoundSpinBox(obs, parent=parent)
        if obs.type is float:
            return BoundDoubleSpinBox(obs, parent=parent)
        edit = BoundLineEdit(obs, parent=parent)
        edit.setMinimumWidth(160)
        return edit

    def _set_row_enabled(self, key: str, enabled: bool):
        pair = self.rows.get(key)
        if pair:
            label, widget = pair
            label.setEnabled(enabled)
            widget.setEnabled(enabled)

    def _connect_dependencies(self):
        for key in ('use_stabilization', 'use_yolo', 'track_after_yolo',
                    'use_dark_area', 'virtual_laser'):
            obs = self.settings.get_setting(key)
            if obs:
                obs.register_callback(self._update_dependencies)

    def _update_dependencies(self, _=None):
        eis = bool(self.settings.use_stabilization)
        self._set_row_enabled('stabilization_crop', eis)
        self._set_row_enabled('stabilization_window', eis)

        yolo = bool(self.settings.use_yolo)
        for key in ('yolo_model_path', 'yolo_openvino', 'yolo_conf',
                    'yolo_imgsz', 'yolo_fit_ellipse', 'yolo_associate',
                    'track_after_yolo'):
            self._set_row_enabled(key, yolo)
        self._set_row_enabled('yolo_track_frames', yolo and bool(self.settings.track_after_yolo))

        dark = bool(self.settings.use_dark_area)
        for key in ('dark_invalidate_on_miss', 'dark_center_weight', 'dark_box_scale'):
            self._set_row_enabled(key, dark)

        virtual = bool(self.settings.virtual_laser)
        for key in ('serial_port', 'baud_rate', 'laser_debug'):
            self._set_row_enabled(key, not virtual)
        self._set_row_enabled('virtual_laser_speed', virtual)

    def _handle_apply(self):
        self._snapshot = self.settings.to_dict()
        if self.on_apply:
            self.on_apply()

    def _restore_defaults(self):
        for key, value in self.defaults.items():
            obs = self.settings.get_setting(key)
            if obs is not None:
                obs.set_value(value)

    def reject(self):
        for key, value in self._snapshot.items():
            obs = self.settings.get_setting(key)
            if obs is not None:
                obs.set_value(value)
        super().reject()
