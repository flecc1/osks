# ЛР4. Методы доступа к моноканалу. Вариант 2

## 1 Описание выполненной части работы

В составе бригады мной реализованы эмуляция коллизий, окно коллизий, передача байтов через COM-порт и обработка повторов. Доработаны методы отправки сообщений, эмуляции ошибок и проверки принятых кадров.

Язык программирования — Python 3. Среда программирования — **[указать использованную IDE или редактор]**. Для работы с COM-портом использовалась библиотека `pyserial`, для отображения состояния и отсчёта времени — `tkinter`.

## 1.1 Фрагменты кода программы

В изменённых методах ЛР3 многоточием обозначены прежние участки кода. Новые функции ЛР4 приведены полностью.

### Параметры алгоритма

```python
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

**Проверка принятого кадра — `handle_frame`.** Если повторы сдвинули поля, проверяем резерв и ищем конец строки. Соседние одинаковые байты позволяют предположить повтор. Выведенную таким способом строку помечаем в Debug как непроверенную. Обычный кадр проверяем кодом Хэмминга, как в ЛР3.

```python
    def handle_frame(self, frame):
        ...
        data_len = int.from_bytes(
            frame[DEST_LEN + SRC_LEN:HEAD_LEN], "big"
        )
        expected_len = HEAD_LEN + data_len + TAIL_LEN
        if data_len == 0:
            self.received_events.put(("debug", "RX: empty or shifted header discarded"))
            return
        if data_len > MAX_DATA_LEN:
            ...
        elif len(frame) > expected_len and not any(frame[-RESERVED_LEN:]):
            # Без признаков результата можно показать лишь наблюдаемую
            # строку. Не выдаём её за проверенные кодом Хэмминга данные.
            body = frame[HEAD_LEN:-TAIL_LEN]
            end = body.find(b"\n") + 1
            if (end > data_len
                    and sum(a == b for a, b in zip(body[:end], body[1:end])) >= end - data_len):
                self.received_events.put(("debug", "RX: shifted frame, unverified data with repeats"))
                self.deliver_data(body[:end])
            else:
                self.received_events.put(("debug", "RX: shifted frame discarded"))
        elif len(frame) != expected_len:
            ...
        elif any(frame[-RESERVED_LEN:]):
            # При обрыве за 1–7 байтов до конца часть следующего флага
            # может заполнить хвост. В ЛР3 все восемь байтов резерва нулевые.
            self.received_events.put((
                "frame_error", "Incomplete or damaged frame: invalid reserved bytes",
            ))
        else:
            ...
```

### Новые функции ЛР4

**Начало попытки — `begin_attempt`.** Записываем байт до запуска таймера. При отключённой эмуляции сразу переходим дальше.

```python
    def begin_attempt(self):
        # До проверки коллизии отправляем ровно один байт кадра ЛР3.
        data = self.tx_wire[self.tx_byte_index:self.tx_byte_index + 1]
        if not self.write_port(data):
            return
        if not self.tx_access:
            self.commit_byte()
            return
        self.access_status(
            f"byte {self.tx_byte_index}, attempt {self.tx_attempt + 1}; "
            f"collision window {COLLISION_WINDOW_MS} ms"
        )
        # Байт уже отправлен. Проверка коллизии выполняется после окна.
        self.schedule_transmission(COLLISION_WINDOW_MS, self.detect_collision)
```

**Обнаружение коллизии — `detect_collision`.** После окна проверяем результат. При 16-й коллизии останавливаем передачу сообщения.

```python
    def detect_collision(self):
        # Числа от 0,30 до 1 (не включая 1) означают успех.
        if random.random() >= COLLISION_PROBABILITY:
            self.commit_byte()
            return
        # Индекс остаётся прежним. Отмечаем каждую коллизию.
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

**Запись в порт — `write_port`.** Проверяем настройки и результат записи. При ошибке прерываем передачу.

```python
    def write_port(self, data):
        try:
            port = self.serial_port
            if port is None or not port.is_open:
                raise serial.SerialException("COM port closed")
            if port.bytesize != self.tx_bits:
                raise serial.SerialException("Data bits changed during transmission")
            # Проверяем, сколько байтов принял драйвер.
            written = port.write(data)
            if written != len(data):
                raise serial.SerialTimeoutException("Incomplete write")
        except (OSError, serial.SerialException) as error:
            self.fail_transmission(str(error))
            return False
        return True
```

**Переход к следующему байту — `commit_byte`.** Сбрасываем счётчик для нового байта и планируем проверку канала.

```python
    def commit_byte(self):
        # Попытка успешна, можно перейти к следующему байту.
        self.tx_byte_index += 1
        self.tx_attempt = 0  # коллизии относятся к отдельному байту
        self.schedule_transmission(0, self.sense_channel)
```
