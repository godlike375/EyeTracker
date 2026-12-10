from dataclasses import dataclass
from threading import Lock
from time import time
from typing import Optional, Tuple

from serial import Serial, SerialException
from serial.tools import list_ports

from .interfaces import Notifier
from tracker.utils.logger import logger

COMMAND_SET_FILTER = '6'
COMMAND_REMOVE_FILTER = '7'
COMMAND_ENABLE_IR_LED = '8'
COMMAND_DISABLE_IR_LED = '9'

RESP_SET_FILTER = ('SetFiter', 'SetFilter')
RESP_ERROR_SET_FILTER = ('errorSettingFilter',)
RESP_REMOVE_FILTER = ('RemovedFilter',)
RESP_ERROR_REMOVE_FILTER = ('errorRemovingFilter',)
RESP_ON_IR_LED = ('OnIRLed',)
RESP_OFF_IR_LED = ('OffIRLed',)

DEFAULT_BAUD_RATE = 19200
SERIAL_TIMEOUT = 0.1
DEFAULT_COMMAND_TIMEOUT = 3.0


@dataclass
class FilterConfig:
    serial_port: int = 2
    baud_rate: int = DEFAULT_BAUD_RATE
    command_timeout: float = DEFAULT_COMMAND_TIMEOUT

    @classmethod
    def from_settings(cls, settings) -> 'FilterConfig':
        return cls(
            serial_port=int(settings.filter_serial_port),
            baud_rate=int(settings.filter_baud_rate),
        )


class FilterSerialStub:
    """Заглушка последовательного порта фильтра для режима отладки."""

    _RESPONSES = {
        COMMAND_SET_FILTER: 'SetFiter\n',
        COMMAND_REMOVE_FILTER: 'RemovedFilter\n',
        COMMAND_ENABLE_IR_LED: 'OnIRLed\n',
        COMMAND_DISABLE_IR_LED: 'OffIRLed\n',
    }

    def __init__(self):
        self._pending_response = b''

    def reset_input_buffer(self):
        self._pending_response = b''

    def write(self, data: bytes):
        cmd = data.decode('ascii', errors='ignore').strip()
        resp = self._RESPONSES.get(cmd, '')
        self._pending_response = resp.encode('ascii')

    def flush(self):
        pass

    def readline(self, **kwargs) -> bytes:
        resp = self._pending_response
        self._pending_response = b''
        return resp

    def close(self):
        pass


class CameraFilterController:
    """Контроллер съёмного фильтра видимого спектра и ИК-подсветки по USB COM-порту."""

    def __init__(self,
                 notifier: Optional[Notifier] = None,
                 config: Optional[FilterConfig] = None,
                 debug_on: bool = False,
                 port_name: Optional[str] = None):
        self._notifier = notifier
        self._config = config or FilterConfig()
        self._lock = Lock()
        self._serial = FilterSerialStub()
        self._port_name = port_name or f'COM{self._config.serial_port}'
        self._initialized = False
        self._filter_installed: Optional[bool] = None
        self._ir_led_enabled: Optional[bool] = None

        if debug_on:
            self._notify_warning('Контроллер фильтра камеры используется в режиме отладки')
            self._initialized = True
            return

        self._initialized = self._open_serial(self._port_name)

    def _open_serial(self, port_name: str) -> bool:
        try:
            available = {p.device for p in list_ports.comports()}
            if available and port_name not in available:
                self._notify_warning(
                    f'Порт фильтра {port_name} не найден среди доступных COM-портов. '
                    f'Программа продолжит работу без контроллера фильтра.'
                )
                return False
            self._serial = Serial(port_name, self._config.baud_rate, timeout=SERIAL_TIMEOUT)
            return True
        except SerialException:
            logger.exception(f'Cannot open filter serial port {port_name}')
            self._notify_warning(
                f'Не удалось открыть порт фильтра {port_name}. '
                f'Программа продолжит работу без контроллера фильтра.'
            )
            return False

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def port_name(self) -> str:
        return self._port_name

    @property
    def filter_installed(self) -> Optional[bool]:
        return self._filter_installed

    @property
    def ir_led_enabled(self) -> Optional[bool]:
        return self._ir_led_enabled

    def stop(self) -> None:
        with self._lock:
            try:
                self._serial.close()
            except Exception:
                pass

    def _send_command(
        self,
        command: str,
        expected_ok: Tuple[str, ...],
        expected_err: Tuple[str, ...] = (),
        action_label: str = '',
    ) -> bool:
        if not self._initialized:
            self._notify_warning('Контроллер фильтра камеры не подключён')
            return False

        with self._lock:
            try:
                if hasattr(self._serial, 'reset_input_buffer'):
                    self._serial.reset_input_buffer()
                payload = f'{command}\n'.encode('ascii', 'ignore')
                self._serial.write(payload)
                if hasattr(self._serial, 'flush'):
                    self._serial.flush()

                deadline = time() + self._config.command_timeout
                while time() < deadline:
                    raw = self._serial.readline()
                    if not raw:
                        continue
                    line = raw.decode('utf-8', errors='ignore').strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
                    if not line:
                        continue
                    if any(err in line for err in expected_err):
                        self._notify_error(f'{action_label or command}: ошибка ({line})')
                        return False
                    if any(ok in line for ok in expected_ok):
                        logger.debug(f'Filter controller [{command}] -> {line}')
                        return True

                self._notify_error(f'{action_label or command}: превышено время ожидания ответа')
                return False
            except SerialException as exc:
                logger.exception(f'Filter serial error on command {command}')
                self._notify_error(f'{action_label or command}: ошибка порта ({exc})')
                return False

    def set_filter(self) -> bool:
        """Устанавливает фильтр видимого спектра (команда '6', только ИК-диапазон)."""
        ok = self._send_command(
            COMMAND_SET_FILTER,
            RESP_SET_FILTER,
            RESP_ERROR_SET_FILTER,
            'Установка фильтра',
        )
        if ok:
            self._filter_installed = True
        return ok

    def remove_filter(self) -> bool:
        """Снимает фильтр видимого спектра (команда '7', виден лазер и видимый свет)."""
        ok = self._send_command(
            COMMAND_REMOVE_FILTER,
            RESP_REMOVE_FILTER,
            RESP_ERROR_REMOVE_FILTER,
            'Снятие фильтра',
        )
        if ok:
            self._filter_installed = False
        return ok

    def enable_ir_led(self) -> bool:
        """Включает ИК-подсветку (команда '8')."""
        ok = self._send_command(
            COMMAND_ENABLE_IR_LED,
            RESP_ON_IR_LED,
            action_label='Включение ИК-подсветки',
        )
        if ok:
            self._ir_led_enabled = True
        return ok

    def disable_ir_led(self) -> bool:
        """Выключает ИК-подсветку (команда '9')."""
        ok = self._send_command(
            COMMAND_DISABLE_IR_LED,
            RESP_OFF_IR_LED,
            action_label='Выключение ИК-подсветки',
        )
        if ok:
            self._ir_led_enabled = False
        return ok

    def _notify_error(self, message: str):
        logger.error(message)
        if self._notifier:
            self._notifier.show_error(message)

    def _notify_warning(self, message: str):
        logger.warning(message)
        if self._notifier:
            self._notifier.show_warning(message)
