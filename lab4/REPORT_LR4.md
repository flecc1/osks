# ЛР4. Методы доступа к моноканалу. Вариант 2

## 1 Описание выполненной части работы

В составе бригады мной реализованы эмуляция коллизий, окно коллизий, передача данных через COM-порт и отправка признака результата каждой попытки. Доработаны методы отправки сообщений, эмуляции ошибок и проверки принятых кадров.

Язык программирования — Python 3. Среда программирования — **[указать использованную IDE или редактор]**. Для работы с COM-портом использовалась библиотека `pyserial`, для отображения состояния и отсчёта времени — `tkinter`.

## 1.1 Фрагменты кода программы

В изменённых методах ЛР3 многоточием обозначены прежние участки кода. Новые функции ЛР4 приведены полностью. Между методами многоточие обозначает пропущенные части класса `SerialApp`.

### Параметры алгоритма

```python
# Отдельные коды для результата, начала кадра и экранирования.
# Все значения помещаются даже в 5 информационных битов.
TX_OK = 0x01
TX_COLLISION = 0x02
TX_SYNC = 0x03
TX_ESCAPE = 0x04
CONTROL_BYTES = (TX_OK, TX_COLLISION, TX_SYNC, TX_ESCAPE)

# По варианту 2 при каждой проверке канал занят с вероятностью 20 %.
CHANNEL_BUSY_PROBABILITY = 0.20

# По варианту 2 коллизия возможна в 30 % начатых попыток
# передачи отдельного байта. Занятость канала попыткой не считается.
COLLISION_PROBABILITY = 0.30

# На распространение сигнала в одну сторону условно отведено 100 мс.
# Путь туда и обратно занимает 2 * 100 = 200 мс.
# При таком окне пользователь успевает заметить задержку в окне состояния.
COLLISION_WINDOW_MS = 200

# Один слот равен 210 мс. Запас 10 мс выбран, чтобы слот был
# немного длиннее окна коллизий.
SLOT_TIME_MS = COLLISION_WINDOW_MS + 10

# Предел в 16 попыток исключает бесконечные повторы одного байта
# при последовательных коллизиях.
MAX_ATTEMPTS = 16

# После 10 коллизий диапазон задержки перестаёт расти.
# Максимальное число вариантов задержки равно 2**10 = 1024.
MAX_BACKOFF_EXPONENT = 10
```

### Изменения в методах лабораторной работы № 3

**Постановка сообщения в очередь — `write_characters`.** В ЛР3 метод сам записывал байты кадра в порт. В ЛР4 передача может задержаться из-за коллизий. Если пользователь нажмёт Enter ещё раз, следующая строка дождётся своей очереди. Это исключает перемешивание байтов двух сообщений.

```python
class SerialApp:
    ...

    def write_characters(self, text):
        ...
        try:
            ...
            mask = (1 << bits) - 1
            # Сохраняем кадры, разрядность порта, текст и состояние
            # обоих флажков в момент нажатия Enter.
            self.send_queue.put((build_frames(data, mask), bits, text,
                                 self.access_emulation.get(),
                                 self.error_emulation.get()))
            # Запускаем отправку, только если передатчик свободен.
            if not self.transmitting:
                self.start_next_message()
            return True
        except (OSError, serial.SerialException, serial.SerialTimeoutException) as error:
            ...

    ...
```

**Выбор режима эмуляции ошибок — `apply_error_emulation`.** В ЛР3 метод считывал положение флажка при подготовке кадра. В ЛР4 через параметр `enabled` передаётся значение, сохранённое вместе со строкой. Даже если пользователь переключит флажок во время ожидания, для этой строки сохранится выбранный режим.

```python
    def apply_error_emulation(self, frame, bits, enabled=None):
        # None означает, что режим при вызове не указан.
        # В этом случае используем текущее положение флажка Errors.
        if enabled is None:
            enabled = self.error_emulation.get()
        # Явное False сохраняет запрет эмуляции для этой строки.
        if enabled:
            wire, shown, error = emulate_error(frame, bits)
        else:
            ...
        ...
        return wire

    ...
```

Эмуляция ошибки выполняется при подготовке кадра один раз. При повторной попытке после коллизии передатчик берёт тот же байт из уже подготовленного кадра.

**Проверка принятого кадра — `handle_frame`.** Если передача оборвалась в конце кадра, первые байты следующего флага могут занять место недостающих байтов. Тогда полученная длина совпадёт с ожидаемой. Чтобы выявить такой обрыв, после проверки длины я добавил проверку поля `Reserved`.

```python
    def handle_frame(self, frame):
        ...
        if data_len > MAX_DATA_LEN:
            ...
        elif len(frame) != expected_len:
            ...
        elif any(frame[-RESERVED_LEN:]):
            # По формату ЛР3 последние 8 байтов равны нулю.
            # Если хотя бы один байт ненулевой, отклоняем кадр.
            self.received_events.put((
                "frame_error", "Incomplete or damaged frame: invalid reserved bytes",
            ))
        else:
            # Кадр прошёл проверку. Далее проверяем данные кодом Хэмминга.
            ...

    ...
```

### Новые функции ЛР4

Функция `encode_attempt` объявлена вне класса. Остальные четыре метода входят в класс `SerialApp`. В каждой попытке сначала отправляется значение байта, затем отдельным вызовом передаётся результат. Приёмник временно хранит значение до получения результата.

**Экранирование данных перед записью в порт — `encode_attempt`.**

```python
def encode_attempt(byte, bits):
    """Экранируем управляющие значения после применения маски UART."""
    byte &= (1 << bits) - 1
    if byte in CONTROL_BYTES:
        # 0x11..0x14 помещаются даже в 5 бит.
        return bytes((TX_ESCAPE, byte + 0x10))
    return bytes((byte,))
```

**Передача байта и запуск окна коллизий — `begin_attempt`.**

```python
    def begin_attempt(self):
        # Метка начала кадра отправляется один раз, даже при повторе байта 0.
        data = encode_attempt(self.tx_wire[self.tx_byte_index], self.tx_bits)
        if self.tx_byte_index == 0 and self.tx_attempt == 0:
            data = bytes([TX_SYNC]) + data
        # Передаём данные до запуска окна коллизий.
        if not self.write_port(data):
            return
        if not self.tx_access:
            self.commit_byte()
            return
        self.access_status(
            f"byte {self.tx_byte_index}, attempt {self.tx_attempt + 1}; "
            f"collision window {COLLISION_WINDOW_MS} ms"
        )
        # Байт уже отправлен. Приёмник ждёт решения до конца окна.
        self.schedule_transmission(COLLISION_WINDOW_MS, self.detect_collision)
```

**Определение результата и обработка коллизии — `detect_collision`.**

```python
    def detect_collision(self):
        # Число ниже 0,30 означает коллизию. Иначе попытка успешна.
        if random.random() >= COLLISION_PROBABILITY:
            self.commit_byte()
            return
        # Приёмник отбросит временный байт. Индекс сохраняем для повтора.
        if not self.write_port(bytes([TX_COLLISION])):
            return
        self.tx_attempt += 1
        self.status_text.configure(state="normal")
        self.status_text.insert("7.end", "* ")
        self.status_text.see("7.end")
        self.status_text.configure(state="disabled")
        if self.tx_attempt >= MAX_ATTEMPTS:
            self.fail_transmission(f"{MAX_ATTEMPTS} collisions for one byte; frame aborted")
            return
        self.backoff()
```

**Запись данных и служебных признаков в COM-порт — `write_port`.**

```python
    def write_port(self, data):
        try:
            port = self.serial_port
            if port is None or not port.is_open:
                raise serial.SerialException("COM port closed")
            if port.bytesize != self.tx_bits:
                raise serial.SerialException("Data bits changed during transmission")
            # Экранирование и метка начала могут удлинить запись.
            written = port.write(data)
            if written != len(data):
                raise serial.SerialTimeoutException("Incomplete write")
        except (OSError, serial.SerialException) as error:
            self.fail_transmission(str(error))
            return False
        return True
```

**Подтверждение успешной попытки — `commit_byte`.**

```python
    def commit_byte(self):
        # Только после доставки признака успеха драйверу меняем индекс.
        if not self.write_port(bytes([TX_OK])):
            return
        self.tx_byte_index += 1
        self.tx_attempt = 0  # коллизии относятся к отдельному байту
        self.schedule_transmission(0, self.sense_channel)
```

Например, при двух коллизиях на букве B через порт последовательно проходят пары `42 02`, `42 02`, `42 01` (в шестнадцатеричном виде). Приёмник отбрасывает первые две попытки и добавляет в кадр одну B. В окне состояния передатчика появляются две звёздочки.
