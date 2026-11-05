import queue
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

import serial
from serial.tools import list_ports

# Однобайтовая кодировка: 1 символ = 1 байт, т.е. данные действительно
# передаются "посимвольно" как сырой поток. (UTF-8 не подходит: кириллица
# занимает 2 байта, а при Data bits < 8 старшие биты байта теряются.)
ENCODING = "cp1251"


# =====================================================================
# ЛР2. Пакетная передача данных (вариант 2, группа 450501)
# Всё, что ниже до класса AppendOnlyText, - НОВЫЙ код ЛР2.
# =====================================================================

# Флаг начала кадра - восемь символов: "45050" + последняя цифра номера
# группы (1) + "-" + номер варианта (2)  ->  "450501-2".
GROUP_LAST_DIGIT = "1"
VARIANT_NUMBER = "2"
FLAG = ("45050" + GROUP_LAST_DIGIT + "-" + VARIANT_NUMBER).encode(ENCODING)

# Вариант 2: максимальная длина кадра (все поля, после стаффинга) - 200 байт.
MAX_FRAME_LEN = 200

# ---- Структура кадра (порядок полей на линии - слева направо) --------
#
#   | Flag | DestAddr | SrcAddr | DataLen |   Data    | Reserved |
#   |<--------------- заголовок ---------->|  данные   | концевик |
#      8 Б      1 Б       1 Б       1 Б     1...179 Б     10 Б
#
# Шесть полей: флаг, данные, три служебных (DestAddr, SrcAddr, DataLen) и
# десять зарезервированных байтов в конце. В кадре есть ВСЕ поля.
#
# Flag     - флаг начала кадра "450501-2": по нему приёмник находит начало.
# DestAddr - адрес станции-получателя (1 байт), пока 0. Пример использования:
#            0x01 - ПК-1, 0x02 - ПК-2; станция, чей адрес не совпал,
#            игнорирует кадр (а 0xFF можно сделать широковещательным).
# SrcAddr  - адрес станции-отправителя (1 байт), пока 0. Пример
#            использования: приёмник по нему понимает, от кого пришло
#            сообщение, и может подписать его в окне вывода или ответить.
# DataLen  - длина поля Data в байтах (до стаффинга), 1 байт (0...255).
#            Используется: приёмник по нему понимает, где кончается кадр.
# Data     - полезная нагрузка: порция введённой строки (1...179 байт).
# Reserved - 10 зарезервированных байтов, пока 0. Пример использования:
#            контрольная сумма CRC-16 (проверка целостности кадра), номер
#            кадра в сообщении и признак последнего кадра (для сборки
#            фрагментов), версия протокола, приоритет.
DEST_LEN = 1
SRC_LEN = 1
DATA_LEN_LEN = 1
RESERVED_LEN = 10
# Названия полей (язык интерфейса - английский). Без пробелов внутри,
# т.к. в окне состояния поля разделяются пробелами.
FIELD_NAMES = ("Flag", "DestAddr", "SrcAddr", "DataLen", "Data", "Reserved")

HEAD_LEN = DEST_LEN + SRC_LEN + DATA_LEN_LEN  # поля между флагом и данными
TAIL_LEN = RESERVED_LEN                 # поля после данных
# Максимум данных в одном кадре без учёта стаффинга: 200 - 8 - 3 - 10 = 179
MAX_DATA_LEN = MAX_FRAME_LEN - len(FLAG) - HEAD_LEN - TAIL_LEN


FLAG_PREFIX = FLAG[:-1]
STUFF_BYTE = 0x1B

def stuff_bytes(payload, mask):

    prefix = [b & mask for b in FLAG_PREFIX]
    n = len(prefix)
    out = bytearray()
    src_to_out = []
    hits = set()
    inserted = set()
    tail = []
    for i, byte in enumerate(payload):
        src_to_out.append(len(out))
        out.append(byte)
        tail.append(byte & mask)
        tail = tail[-n:]
        if tail == prefix:
            hits.update(range(i - n + 1, i + 1))
            inserted.add(len(out))
            out.append(STUFF_BYTE)
            tail = []
    return bytes(out), src_to_out, hits, inserted


class Frame:
    """Один кадр: что было до стаффинга, что стало после, и байты линии."""

    def __init__(self, before, after, wire, data_len):
        self.before = before      # [(bytes, marked_idx_set)] x 5 (без Reserved)
        self.after = after        # то же после стаффинга
        self.wire = wire          # байты, реально уходящие в линию
        self.data_len = data_len  # длина поля Data (без стаффинга)


def build_frame(data, mask):
    """Собрать кадр с данными data и записать его длину в DataLen."""
    fields = [
        FLAG,
        bytes(DEST_LEN),      # DestAddr  - пока 0
        bytes(SRC_LEN),       # SrcAddr   - пока 0
        len(data).to_bytes(DATA_LEN_LEN, "big"),  # DataLen
        data,                 # Data      - реальные данные
        bytes(RESERVED_LEN),  # Reserved  - всегда 0
    ]
    # Стаффингу подвергается всё после флага (сам флаг не трогаем).
    payload = b"".join(fields[1:])
    out, src_to_out, hits, inserted = stuff_bytes(payload, mask)

    before = [(FLAG, set())]
    after = [(FLAG, set())]
    offset = 0
    for field in fields[1:]:
        start, end = offset, offset + len(field)
        offset = end
        out_start = src_to_out[start] if start < len(payload) else len(out)
        out_end = src_to_out[end] if end < len(payload) else len(out)
        before.append((
            field,
            {i - start for i in hits if start <= i < end},
        ))
        after.append((
            out[out_start:out_end],
            {i - out_start for i in inserted if out_start <= i < out_end},
        ))
    # Reserved (последнее поле) на экран не выводится.
    return Frame(before[:5], after[:5], FLAG + out, len(data))


def build_frames(data, mask):
    """Разбить сообщение на кадры так, чтобы каждый был <= MAX_FRAME_LEN."""
    frames = []
    pos = 0
    # При Data bits < 8 UART отбрасывает старшие биты, в том числе у DataLen,
    # поэтому длина данных кадра не должна превышать mask (31 при 5 битах).
    limit = min(MAX_DATA_LEN, mask)
    while pos < len(data):
        size = min(limit, len(data) - pos)
        while True:
            frame = build_frame(data[pos:pos + size], mask)
            # Стаффинг может удлинить кадр - тогда уменьшаем порцию данных.
            if len(frame.wire) <= MAX_FRAME_LEN or size == 1:
                break
            size -= 1
        frames.append(frame)
        pos += size
    return frames


class FrameParser:
    """Приёмная сторона: распознавание кадров и де-стаффинг (побайтно).

    После флага граница кадра определяется DataLen, а не следующим флагом
    или паузой в линии.
    """

    def __init__(self):
        self.in_frame = False      # уже видели флаг, идёт приём кадра
        self.frame = bytearray()   # содержимое кадра после флага
        self.tail = []             # последние байты (для поиска "450501-")
        self.after_prefix = False  # только что получили "450501-"
        self.expected_len = None   # длина кадра после флага, из DataLen

    def _start_frame(self):
        self.in_frame = True
        self.frame = bytearray()
        self.tail = []
        self.after_prefix = False
        self.expected_len = None

    def _finish_frame(self):
        finished = bytes(self.frame)
        self.in_frame = False
        self.frame = bytearray()
        # tail не сбрасывается: если кадр был оборван и "доеден" началом
        # следующего флага, этот флаг всё равно будет распознан.
        self.after_prefix = False
        self.expected_len = None
        return finished

    def feed(self, byte, mask):
        """Принять байт. Вернёт завершённый кадр (bytes без флага) либо None."""
        flag = [b & mask for b in FLAG]
        prefix = flag[:-1]
        n = len(prefix)
        byte &= mask

        if self.after_prefix:
            self.after_prefix = False
            self.tail = []
            if byte == flag[-1]:
                # Флаг внутри незавершённого кадра означает рассинхронизацию:
                # отдаём неполный кадр на проверку и начинаем новый.
                finished = bytes(self.frame) if self.in_frame else None
                if self.in_frame:
                    del self.frame[-n:]
                self._start_frame()
                return finished
            if byte == STUFF_BYTE & mask:
                # Стаффинг-байт: молча удаляем (де-стаффинг).
                if self.in_frame and self.expected_len == len(self.frame):
                    return self._finish_frame()
                return None
            # Любой другой байт после "450501-" передатчик не посылает -
            # это сбой в линии; байт обрабатывается как обычный (ниже),
            # чтобы не пропустить начало следующего флага.

        if self.in_frame:
            self.frame.append(byte)
            if len(self.frame) == HEAD_LEN:
                data_len = int.from_bytes(
                    self.frame[DEST_LEN + SRC_LEN:HEAD_LEN], "big"
                )
                self.expected_len = HEAD_LEN + data_len + TAIL_LEN
                # Невозможная для данного формата длина: передаём кадр
                # обработчику сразу, чтобы он сообщил об ошибке, и ищем
                # следующий флаг.
                if data_len > MAX_DATA_LEN:
                    return self._finish_frame()
        self.tail.append(byte)
        self.tail = self.tail[-n:]
        if self.tail == prefix:
            self.after_prefix = True

        if (
            self.in_frame
            and self.expected_len is not None
            and len(self.frame) == self.expected_len
            and not self.after_prefix
        ):
            return self._finish_frame()
        return None

    def flush(self):
        """Сбросить неполный кадр; пауза в линии границей кадра не является."""
        self.in_frame = False
        self.frame = bytearray()
        self.tail = []
        self.after_prefix = False
        self.expected_len = None
        return None


def byte_to_symbol(byte):
    """Формат вывода варианта 2: символ; непечатные символы -> '?'."""
    try:
        char = bytes([byte]).decode(ENCODING)
    except UnicodeDecodeError:
        return "?"
    return char if char.isprintable() else "?"


class AppendOnlyText(scrolledtext.ScrolledText):
    """Input with a fixed end cursor and deletion within the current line."""

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self._original_command = self._w + "_original"
        self.tk.call("rename", self._w, self._original_command)
        self.tk.createcommand(self._w, self._dispatch)
        self.bind("<BackSpace>", self._backspace)
        self.bind("<Delete>", self._backspace)

    def _backspace(self, _event=None):
        # Never remove the newline separating the current input from history.
        if self.tk.call(self._original_command, "get", "end-2c", "end-1c") not in ("", "\n"):
            self.tk.call(self._original_command, "delete", "end-2c", "end-1c")
            self.tk.call(self._original_command, "mark", "set", "insert", "end-1c")
            self.tk.call(self._original_command, "see", "end")
        return "break"

    def _dispatch(self, *args):
        command = args[0]
        if command in ("delete", "replace"):
            return ""
        if command == "edit" and len(args) > 1 and args[1] in ("undo", "redo"):
            return ""
        if command == "tag" and len(args) > 2 and args[1:3] == ("add", "sel"):
            return ""
        if command == "mark" and len(args) > 2:
            if args[1:3] == ("set", "insert"):
                args = ("mark", "set", "insert", "end-1c")
            elif args[1] == "unset" and "insert" in args[2:]:
                return ""
            elif args[1:3] == ("gravity", "insert") and len(args) > 3:
                return ""
        if command == "insert":
            args = ("insert", "end-1c", *args[2:])

        result = self.tk.call(self._original_command, *args)
        if command == "insert":
            self.tk.call(self._original_command, "mark", "set", "insert", "end-1c")
            self.tk.call(self._original_command, "see", "end")
        return result

    def destroy(self):
        try:
            super().destroy()
        finally:
            self.tk.deletecommand(self._w)


class SerialApp:
    def __init__(self, root):
        self.root = root
        self.root.title("SerialLink")

        self.serial_port = None
        self.running = True
        self.chars_sent = 0
        self.received_events = queue.Queue()
        self.selected_port = ""
        self.selected_data_bits = "8"
        self.port_locked = False
        # Ошибка приёма показывается пользователю не чаще одного раза
        # на принимаемую строку (флаг сбрасывается при приёме '\n').
        self.line_error_shown = False

        self.create_widgets()
        self.show_status("Sent: 0 characters")
        self.init_frame_status()  # ЛР2: имена полей кадра в окне состояния
        self.refresh_ports()
        self.root.after(50, self.process_received_events)
        self.root.after(500, self.update_status)

    def create_widgets(self):
        # Input window
        input_frame = ttk.Frame(self.root)
        input_frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(input_frame, text="Input window").pack(side=tk.TOP)
        self.input_text = AppendOnlyText(
            input_frame, height=6, wrap=tk.CHAR
        )
        self.input_text.pack(fill=tk.BOTH, expand=True)

        # Send a line after Enter is pressed (Variant 2 behavior)
        self.input_text.bind("<Return>", self.send_line)

        # Output window
        output_frame = ttk.Frame(self.root)
        output_frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(output_frame, text="Output window").pack(side=tk.TOP)
        self.output_text = scrolledtext.ScrolledText(
            output_frame, height=6, wrap=tk.CHAR, state="disabled"
        )
        self.output_text.pack(fill=tk.BOTH, expand=True)

        # Control window: exactly two controls — port and Data bits parameter
        control_frame = ttk.LabelFrame(
            self.root, text="Control window", padding=5
        )
        control_frame.pack(fill=tk.X, padx=5, pady=5)

        port_frame = ttk.Frame(control_frame)
        port_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Label(port_frame, text="COM port:").pack()
        self.port_value_frame = ttk.Frame(port_frame)
        self.port_value_frame.pack(fill=tk.X)
        self.port_combobox = ttk.Combobox(
            self.port_value_frame, state="readonly"
        )
        self.port_combobox.pack(fill=tk.X)
        self.port_combobox.bind(
            "<<ComboboxSelected>>", self.select_port
        )
        self.connect_button = ttk.Button(
            port_frame,
            text="Open",
            command=self.try_connect,
        )
        self.connect_button.pack(fill=tk.X, pady=(5, 0))

        parameter_frame = ttk.Frame(control_frame)
        parameter_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Label(parameter_frame, text="Data bits:").pack()

        # Data bits configuration
        data_bits_values = ("5", "6", "7", "8")
        self.parameter_combobox = ttk.Combobox(
            parameter_frame,
            values=data_bits_values,
            state="readonly",
        )
        # Set default to "8"
        self.parameter_combobox.current(data_bits_values.index("8"))
        self.parameter_combobox.pack(fill=tk.X)
        self.parameter_combobox.bind(
            "<<ComboboxSelected>>", self.select_data_bits
        )

        # Status window
        status_frame = ttk.Frame(self.root)
        status_frame.pack(fill=tk.X, pady=5)
        ttk.Label(status_frame, text="Status window").pack(side=tk.TOP)

        # ЛР2: окно состояния дополнено - стало выше, добавлена прокрутка
        # и тег подчёркивания для значений, изменённых стаффингом.
        self.status_text = tk.Text(
            status_frame, height=8, wrap=tk.CHAR, state="disabled"
        )
        status_scroll = ttk.Scrollbar(
            status_frame, command=self.status_text.yview
        )
        self.status_text.configure(yscrollcommand=status_scroll.set)
        status_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.status_text.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.status_text.tag_configure("stuffed", underline=True)

        # Optional debug window
        debug_frame = ttk.Frame(self.root)
        debug_frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(debug_frame, text="Debug window").pack(side=tk.TOP)
        self.debug_text = scrolledtext.ScrolledText(
            debug_frame, height=6, state="disabled"
        )
        self.debug_text.pack(fill=tk.BOTH, expand=True)

        for widget in (self.output_text, self.status_text, self.debug_text):
            widget.configure(takefocus=False)
            widget.bind("<FocusIn>", self.redirect_to_input)
            widget.bind("<Button-1>", self.redirect_to_input)
            widget.bind("<B1-Motion>", lambda _event: "break")
            widget.bind("<Double-Button-1>", self.redirect_to_input)
            widget.bind("<Triple-Button-1>", self.redirect_to_input)
            widget.bind("<Button-2>", self.redirect_to_input)
            widget.bind("<Button-3>", self.redirect_to_input)

        self.root.after_idle(self.input_text.focus_set)

    def redirect_to_input(self, _event=None):
        self.input_text.focus_set()
        return "break"

    def refresh_ports(self):
        ports = [port.device for port in list_ports.comports()]
        self.port_combobox["values"] = ports
        if not ports:
            self.update_debug("No COM ports found")
        else:
            # Show the first port as a suggested value.  It is only opened
            # after the user presses the Open button.
            self.port_combobox.current(0)
            self.selected_port = ports[0]

    def select_port(self, _event=None):
        value = self.port_combobox.get()
        if not value:
            return

        self.selected_port = value

    def select_data_bits(self, _event=None):
        value = self.parameter_combobox.get()
        self.selected_data_bits = value

        serial_port = self.serial_port
        if serial_port is None or not serial_port.is_open:
            return

        try:
            serial_port.bytesize = int(value)
            self.update_debug(f"Data bits: {value}")
        except (OSError, ValueError, serial.SerialException) as error:
            self.update_debug(f"Settings error: {error}")
            messagebox.showerror("SerialLink", f"Settings error: {error}")

    @staticmethod
    def replace_with_locked_value(combobox, value):
        parent = combobox.master
        combobox.destroy()
        label = tk.Label(
            parent,
            text=value,
            anchor="w",
            background="#d9d9d9",
            foreground="#666666",
            relief=tk.SUNKEN,
            borderwidth=1,
            padx=4,
        )
        label.pack(fill=tk.X)
        return label

    def try_connect(self, _event=None):
        port = self.selected_port
        parameter_value = self.selected_data_bits
        if not port or not parameter_value:
            messagebox.showerror("SerialLink", "Select a COM port first")
            return

        # UART 16550: фиксированные параметры, выбирается только Data bits.
        #   baudrate  : 9600 (фиксировано; допустимы 50...115200 и др.)
        #   bytesize  : 5 / 6 / 7 / 8  (ВЫБИРАЕТСЯ пользователем)
        #   parity    : NONE / EVEN / ODD / MARK / SPACE  -> NONE
        #   stopbits  : 1 / 1.5 / 2                       -> 1
        #   xonxoff, rtscts, dsrdtr : программное/аппаратное управление
        #               потоком (True/False)              -> все False
        settings = {
            "baudrate": 9600,
            "bytesize": int(parameter_value),
            "parity": serial.PARITY_NONE,
            "stopbits": serial.STOPBITS_ONE,
            "timeout": 0.1,
            "write_timeout": 1,
            "xonxoff": False,
            "rtscts": False,
            "dsrdtr": False,
            "inter_byte_timeout": None,
        }

        try:
            new_port = serial.Serial(port=port, **settings)
        except (OSError, ValueError, serial.SerialException) as error:
            self.update_debug(f"Connection error: {error}")
            messagebox.showerror("SerialLink", f"Connection error: {error}")
            return

        self.serial_port = new_port

        # Порт фиксируется только после УСПЕШНОГО открытия,
        # иначе при ошибке выбрать другой порт было бы нельзя.
        if not self.port_locked:
            self.port_value_label = self.replace_with_locked_value(
                self.port_combobox, port
            )
            self.port_locked = True

        # Кнопка становится неактивной (ttk не подсвечивает disabled-кнопку).
        self.connect_button.state(["disabled"])
        self.update_debug(f"Port {port} opened, data bits: {parameter_value}")

        threading.Thread(
            target=self.read_serial, args=(new_port,), daemon=True
        ).start()
        self.input_text.focus_set()

    def send_line(self, _event):
        line = self.input_text.get("insert linestart", "insert lineend") + "\n"
        self.write_characters(line)
        return None

    def write_characters(self, text):
        serial_port = self.serial_port
        if serial_port is None or not serial_port.is_open:
            messagebox.showerror(
                "SerialLink", "Open a COM port before sending"
            )
            return False

        try:
            data = text.encode(ENCODING, errors="replace")
            bits = serial_port.bytesize
            # Что не помещается в выбранную длину байта, UART отбрасывает
            # аппаратно (старшие биты). Это только отладочное сообщение.
            lost = [b for b in data if b >> bits]
            if lost:
                self.update_debug(
                    f"Warning: {len(lost)} char(s) do not fit in {bits} data bits"
                )

            # ЛР2: строка режется на кадры (<= 200 байт), в каждом кадре -
            # байт-стаффинг; в линию уходят байты кадра.
            mask = (1 << bits) - 1
            for frame in build_frames(data, mask):
                # Data is deliberately written one byte at a time.
                for byte in frame.wire:
                    written = serial_port.write(bytes([byte]))
                    if written != 1:
                        raise serial.SerialTimeoutException("Incomplete write")
                self.chars_sent += frame.data_len  # счётчик - символы данных
                self.show_frame_status(frame)
                self.update_debug(
                    f"Frame sent: {len(frame.wire)} bytes "
                    f"(data {frame.data_len}, stuffed "
                    f"{len(frame.wire) - len(FLAG) - HEAD_LEN - TAIL_LEN - frame.data_len})"
                )
            self.update_debug(f"Sent: {text!r}")
            return True
        except (OSError, serial.SerialException, serial.SerialTimeoutException) as error:
            self.received_events.put(("error", f"Send error: {error}"))
            return False

    def read_serial(self, serial_port):
        parser = FrameParser()  # ЛР2: распознавание кадров и де-стаффинг
        while self.running and serial_port.is_open:
            try:
                data = serial_port.read(serial_port.in_waiting or 1)
                mask = (1 << serial_port.bytesize) - 1
                for byte in data:
                    frame = parser.feed(byte, mask)
                    if frame is not None:
                        self.handle_frame(frame)
            except (OSError, serial.SerialException) as error:
                if self.running and self.serial_port is serial_port:
                    self.received_events.put(("error", f"Receive error: {error}"))
                break

    def handle_frame(self, frame):
        """ЛР2: проверить принятый кадр (без флага) и вывести его данные."""
        if len(frame) < HEAD_LEN + TAIL_LEN:
            self.received_events.put((
                "frame_error",
                f"Bad frame: too short ({len(frame) + len(FLAG)} bytes), dropped",
            ))
            return

        data_len = int.from_bytes(
            frame[DEST_LEN + SRC_LEN:HEAD_LEN], "big"
        )
        expected_len = HEAD_LEN + data_len + TAIL_LEN
        if data_len > MAX_DATA_LEN:
            self.received_events.put((
                "frame_error",
                f"Bad frame: DataLen {data_len} exceeds {MAX_DATA_LEN}, dropped",
            ))
        elif len(frame) != expected_len:
            self.received_events.put((
                "frame_error",
                f"Bad frame: DataLen is {data_len}, but frame has "
                f"{len(frame) - HEAD_LEN - TAIL_LEN} data byte(s), dropped",
            ))
        else:
            data = frame[HEAD_LEN:HEAD_LEN + data_len]
            self.received_events.put((
                "debug",
                f"Frame received: {len(frame) + len(FLAG)} bytes, data {len(data)}",
            ))
            self.deliver_data(data)

    def deliver_data(self, data):
        """Данные кадра - в окно вывода (посимвольно, как в ЛР1)."""
        for byte in data:
            try:
                text = bytes([byte]).decode(ENCODING)
            except UnicodeDecodeError:
                self.received_events.put(
                    ("decode_error", f"Decode error: invalid byte 0x{byte:02x}")
                )
                text = "?"
            self.received_events.put(("data", text))

    def show_error_once_per_line(self, message):
        """Показать окно ошибки не более одного раза на принимаемую строку."""
        if self.line_error_shown:
            return
        self.line_error_shown = True
        messagebox.showerror("SerialLink", message)

    def process_received_events(self):
        while True:
            try:
                event_type, value = self.received_events.get_nowait()
            except queue.Empty:
                break

            if event_type == "data":
                self.output_text.configure(state="normal")
                self.output_text.insert(tk.END, value)
                self.output_text.see(tk.END)
                self.output_text.configure(state="disabled")
                self.update_debug(f"Received: {value!r}")
                if "\n" in value:
                    # Строка закончилась — следующая ошибка снова будет показана.
                    self.line_error_shown = False
            elif event_type in ("decode_error", "frame_error"):
                self.update_debug(value)
                self.show_error_once_per_line(value)
            elif event_type == "debug":
                self.update_debug(value)
            else:
                self.update_debug(value)
                messagebox.showerror("SerialLink", value)

        if self.running:
            self.root.after(50, self.process_received_events)

    def update_status(self):
        self.show_status(f"Sent: {self.chars_sent} characters")
        if self.running:
            self.root.after(500, self.update_status)

    def show_status(self, message):
        self.status_text.configure(state="normal")
        # ЛР2: заменяется только 1-я строка, остальные (поля кадра) остаются.
        self.status_text.delete("1.0", "1.end")
        self.status_text.insert("1.0", message)
        self.status_text.configure(state="disabled")

    def init_frame_status(self):
        """ЛР2: один раз вывести названия полей кадра (строка 2)."""
        self.status_text.configure(state="normal")
        # Строки 1-4: Sent / названия полей / кадр до стаффинга / кадр после.
        # Строки 3 и 4 создаются сразу пустыми и дальше только перезаполняются.
        self.status_text.insert(tk.END, "\n" + " ".join(FIELD_NAMES) + "\n\n")
        self.status_text.configure(state="disabled")

    def show_frame_status(self, frame):
        """ЛР2: последний переданный кадр - до стаффинга (строка 3) и
        после (строка 4). Только значения полей (без Reserved): поля через
        пробел, значения через запятую, формат - символы (непечатные -> '?').
        Изменённые стаффингом значения подчёркнуты."""
        self.status_text.configure(state="normal")
        # Каждая строка очищается и заполняется отдельно (перенос строки
        # не трогаем: delete(..., END) в Tk удаляет и предыдущий перенос).
        for line_no, fields in ((3, frame.before), (4, frame.after)):
            self.status_text.delete(f"{line_no}.0", f"{line_no}.end")
            for field_no, (values, marked) in enumerate(fields):
                if field_no:
                    self.status_text.insert(f"{line_no}.end", " ")
                for i, byte in enumerate(values):
                    if i:
                        self.status_text.insert(f"{line_no}.end", ",")
                    self.status_text.insert(
                        f"{line_no}.end",
                        byte_to_symbol(byte),
                        "stuffed" if i in marked else "",
                    )
        self.status_text.configure(state="disabled")
        self.status_text.update_idletasks()

    def update_debug(self, message):
        self.debug_text.configure(state="normal")
        self.debug_text.insert(tk.END, message + "\n")
        self.debug_text.see(tk.END)
        self.debug_text.configure(state="disabled")

    def on_closing(self):
        self.running = False
        if self.serial_port is not None and self.serial_port.is_open:
            try:
                self.serial_port.close()
            except (OSError, serial.SerialException):
                pass
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = SerialApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_closing)
    root.minsize(400, 650)
    root.mainloop()
