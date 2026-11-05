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

        self.status_text = tk.Text(
            status_frame, height=3, wrap=tk.WORD, state="disabled"
        )
        self.status_text.pack(fill=tk.X)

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

            # Data is deliberately written one character (one byte) at a time.
            for byte in data:
                written = serial_port.write(bytes([byte]))
                if written != 1:
                    raise serial.SerialTimeoutException("Incomplete write")
                self.chars_sent += 1
            self.update_debug(f"Sent: {text!r}")
            return True
        except (OSError, serial.SerialException, serial.SerialTimeoutException) as error:
            self.received_events.put(("error", f"Send error: {error}"))
            return False

    def read_serial(self, serial_port):
        while self.running and serial_port.is_open:
            try:
                data = serial_port.read(serial_port.in_waiting or 1)
                for byte in data:
                    try:
                        text = bytes([byte]).decode(ENCODING)
                    except UnicodeDecodeError:
                        self.received_events.put(
                            ("decode_error", f"Decode error: invalid byte 0x{byte:02x}")
                        )
                        text = "?"
                    self.received_events.put(("data", text))
            except (OSError, serial.SerialException) as error:
                if self.running and self.serial_port is serial_port:
                    self.received_events.put(("error", f"Receive error: {error}"))
                break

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
            elif event_type == "decode_error":
                self.update_debug(value)
                self.show_error_once_per_line(value)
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
        self.status_text.delete("1.0", tk.END)
        self.status_text.insert(tk.END, message)
        self.status_text.configure(state="disabled")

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
    root.minsize(400, 500)
    root.mainloop()
