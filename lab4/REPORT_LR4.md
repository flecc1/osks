# ЛР4. Методы доступа к моноканалу. Вариант 2

## 1 Описание выполненной части работы

В составе бригады мной реализованы эмуляция коллизий, окно коллизий, обработка результатов передачи и запись данных в COM-порт. Доработаны методы отправки сообщений, эмуляции ошибок и проверки принятых кадров.

Язык программирования — Python 3. Среда программирования — **[указать использованную IDE или редактор]**. Для работы с COM-портом использовалась библиотека `pyserial`, для отображения состояния и отсчёта времени — `tkinter`.

## 1.1 Фрагменты кода программы

В изменённых методах ЛР3 многоточием обозначены прежние участки кода. Три новых метода ЛР4 приведены полностью. Между методами многоточие обозначает пропущенные части класса `SerialApp`.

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

### Новые методы лабораторной работы № 4

**Начало попытки передачи байта и окно коллизий — `begin_attempt`.**

```python
    def begin_attempt(self):
        # Срез длиной один байт сохраняет формат bytes для port.write().
        # Индекс остаётся на текущем байте до успешной записи.
        self.pending_byte = self.tx_wire[self.tx_byte_index:self.tx_byte_index + 1]
        if not self.tx_access:
            # При отключённой эмуляции сразу записываем байт в порт.
            self.commit_byte()
            return

        # Счётчик хранит число предыдущих коллизий данного байта.
        # Поэтому номер первой попытки равен 0 + 1.
        self.access_status(
            f"byte {self.tx_byte_index}, attempt {self.tx_attempt + 1}; "
            f"collision window {COLLISION_WINDOW_MS} ms"
        )
        # random() выдаёт число от 0 включительно до 1 исключительно.
        # Значение меньше 0,30 означает коллизию в данной попытке.
        self.collision = random.random() < COLLISION_PROBABILITY

        # Результат обрабатываем через 200 мс. Таймер Tk позволяет
        # окну программы реагировать на действия пользователя во время ожидания.
        self.schedule_transmission(COLLISION_WINDOW_MS, self.detect_collision)
```

**Обработка результата попытки — `detect_collision`.**

```python
    def detect_collision(self):
        if not self.collision:
            self.commit_byte()
            return

        # Отменяем попытку. Исходный байт остаётся в tx_wire
        # на той же позиции, поэтому его можно передать повторно.
        self.pending_byte = None
        self.tx_attempt += 1

        # Каждой коллизии соответствует одна звёздочка с пробелом
        # в седьмой строке окна состояния.
        self.status_text.configure(state="normal")
        self.status_text.insert("7.end", "* ")
        self.status_text.see("7.end")
        self.status_text.configure(state="disabled")

        # После 16-й коллизии одного байта прекращаем передачу кадра.
        if self.tx_attempt >= MAX_ATTEMPTS:
            self.fail_transmission("16 collisions for one byte; frame aborted")
            return

        # После случайной задержки канал проверяется заново.
        self.backoff()

    ...
```

Метод `backoff` выбирает случайное целое число слотов от 0 до 2ᵏ − 1 включительно, где k = min(n, 10), а n — число коллизий текущего байта. После первой коллизии возможны задержки 0 и 210 мс. После второй — 0, 210, 420 и 630 мс. Случайный выбор уменьшает вероятность того, что станции повторят передачу одновременно.

**Запись байта в COM-порт — `commit_byte`.**

```python
    def commit_byte(self):
        try:
            # За время ожидания состояние порта могло измениться.
            port = self.serial_port
            if port is None or not port.is_open:
                raise serial.SerialException("COM port closed")
            if port.bytesize != self.tx_bits:
                raise serial.SerialException("Data bits changed during transmission")

            # Для одной успешной попытки порт должен принять ровно один байт.
            written = port.write(self.pending_byte)
            if written != 1:
                raise serial.SerialTimeoutException("Incomplete write")
        except (OSError, serial.SerialException) as error:
            self.fail_transmission(str(error))
            return

        # Запись прошла успешно. Для следующего байта по варианту 2
        # начинается отдельный отсчёт попыток.
        self.pending_byte = None
        self.tx_byte_index += 1
        self.tx_attempt = 0
        self.schedule_transmission(0, self.sense_channel)
```

Например, при передаче строки `ABC` для байта `B` могут произойти две коллизии подряд. В окне состояния появятся две звёздочки. При третьей успешной попытке программа один раз запишет `B` в порт и перейдёт к `C`. После приёма полного кадра на второй станции отобразится `ABC`.
