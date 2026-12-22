# 🖥️ Remote Diagnostics · RPC и потоковый вывод

> Live logs, диагностические команды и console output через RPC и volatile-канал `out`.

[← Документация](README.md) · [RPC](mqtt-rpc-protocol.md) · [Удалённые сеансы](remote-input-protocol.md) · [Методы](method-codes-reference.md)

## 🧭 Архитектура

```mermaid
flowchart LR
    B["Браузер / доверенный gateway"] <-->|"WebSocket"| C["LEO4 Core"]
    C -->|"RPC 7000 / 7001 / 7002"| D["Агент устройства"]
    D -->|"dev/SN/out"| C
    D -->|"dev/SN/res"| C
```

Команды используют `tsk/req/rsp/res/cmt`. `out` передаёт chunks и не заменяет финальный RES. Поток не сохраняется как DeviceEvent, не участвует в event dedup и не получает EVA.

## 📡 Методы и параметры

Task payload содержит только `dt`. `7000/7001` требуют один объект; `7002` допускает один адресный объект или пустой массив для отмены текущей монопольной команды.

| Метод | Назначение | Поля `dt[0]` |
| :--- | :--- | :--- |
| `7000` | Start/stop output stream | `action`, `session_id`, `stream`; параметры start: `level`, `ttl_sec`, `max_rate_bps`, `topic` |
| `7001` | Diagnostic Exec | `session_id`, `command_id`, `args`, `ttl_sec`, `max_output_bytes`, `topic`; console: `command_line`, `shell` |
| `7002` | Cancel | `session_id`, необязательный `reason`; либо `{"dt":[]}` |

```json
{
  "dt": [
    {
      "session_id": "8baf0d49-3e35-4210-87a8-111111111111",
      "command_id": "system_info",
      "args": {},
      "ttl_sec": 60,
      "max_output_bytes": 1048576,
      "topic": "dev/<SN>/out"
    }
  ]
}
```

Подставьте фактический SN. `session_id` диагностики отличается от task UUID. Неизвестные поля запрещены. Для Exec: session TTL `1..3600` секунд, command line до 4096 символов, output limit не менее 1 байта.

Backend знает predefined command IDs и raw aliases, включая `raw_cmd/raw_command`. Текущий console-контракт допускает `command_line` и `shell`; разрешение конкретного действия определяет агент. [Перечень backend IDs](../app-service/core/diagnostics/commands.py).

Пустой 7002 получает `payload_required=false` в TSK. Адресный Cancel и Exec ждут RSP. Финальный RES содержит metadata и transport `status_code/result_uid`, большой вывод идёт через `out`.

## 📦 Output envelope

```json
{
  "v": 1,
  "session_id": "8baf0d49-3e35-4210-87a8-111111111111",
  "seq": 1,
  "ts": "2026-10-09T08:00:00Z",
  "kind": "stdout",
  "stream": "stdout",
  "encoding": "utf-8",
  "data": "diagnostic output",
  "eof": false,
  "exit_code": null,
  "truncated": false
}
```

`seq` — неотрицательный номер chunk. `kind`: log/stdout/stderr/status/result/error; encoding: utf-8/base64. EOF и exit code сообщают о завершении, truncated — об ограничении вывода. Legacy envelope без kind адаптируется по stream/eof/exit_code. Маршрутизация использует routing SN + session_id; без активной сессии chunk не доставляется браузеру.

Для l4con отсчёт начинается с 1. Агент с первым номером 0 также поддерживается.
При разрыве последовательности app1 ждёт недостающие номера до 80 мс, включая случай,
когда EOF опередил вывод. Непрерывный поток идёт сразу. При потере фрагмента
браузер увидит исходный разрыв, поздние и повторные фрагменты отбрасываются.
Буфер переупорядочения и очередь отправки вместе ограничены 128 сообщениями.
Повторно запускать команду для восстановления вывода нельзя.

## 🔌 WebSocket control plane

Текущий backend endpoint: `/api/internal/v1/diagnostics/ws/devices/{sn}`. Он скрыт из публичной OpenAPI-схемы. Browser URL, JWT validation и rewrite задаёт внешний доверенный gateway, управляемый отдельно. Браузер не должен назначать доверенные org/role/user headers.

MenuBuilder выдаёт доступ ролям 1, 3 и 5 после проверки организации и устройства. Роль 3 принимается только из явного заголовка доверенного портала с идентификатором пользователя. WS требует действующий допуск шлюза, активную аренду console, совпадение SN, организации, пользователя и сессии портала. Отдельный слот console совместим с видео того же владельца и сессии. Файловый менеджер остаётся монопольным. Продление консоли не отправляет CTL агенту экрана. Повторный cancel и отмена чужой команды не публикуют RPC.

| Browser message | Действие |
| :--- | :--- |
| `start_log` | Создать session и RPC7000 start |
| `stop_log` | RPC7000 stop |
| `exec` | Создать session и RPC7001 |
| `cancel` | RPC7002 для session |

WS возвращает output, status и error. Для подключения требуется явная аренда. Lease errors закрывают WS с 4409. Неподходящие org/device/role отклоняются до работы с сессией.

## ⏱️ Срок, остановка и доставка вывода

Консоль имеет свой слот. Владелец с той же сессией портала может одновременно держать stream или input. Отдельный view и files несовместимы с консолью. [Ownership и сроки](remote-input-protocol.md) · [Files lease](file-manager-v2.md).

После Cancel forwarder сохраняется до terminal EOF либо исходного срока session. WS отправка ограничена пятью секундами или оставшимся временем. При disconnect backend отмечает lease disconnected, отменяет локальные forwarders и закрывает диагностические сессии; grace и cleanup применяются по модели lease.

Registry использует Redis-backed metadata и локальные очереди сессий. Уже переданные chunks не являются архивом, произвольный reconnect между workers с replay не гарантируется. [Redis topology](redis/redis-integration-guide.md).

RPC-логи и история рекурсивно маскируют секретные поля, включая чувствительные command lines; delivery payload остаётся исходным.

**Реализация:** [WS](../app-service/api/internal_v1/diagnostics.py) · [схемы](../app-service/core/diagnostics/schemas.py) · [service](../app-service/core/diagnostics/service.py) · [registry](../app-service/core/diagnostics/sessions.py).


## Отправка и повторная выдача RPC консоли

При допуске к WS проверяется принадлежность SN. Транзакция чтения сразу заканчивается.
Каждая команда открывает короткую транзакцию. Один запрос PostgreSQL повторно
проверяет SN, device_id, действующую организацию и признак удаления, блокирует
привязку и создаёт задачу, тело и статус через INSERT RETURNING. Уведомление
tsk публикуется после commit. Срок в заголовке по-прежнему в минутах, но сервер
ограничивает время выдачи секундами команды.

Перед RSP для 7001 и запуска журнала 7000 с префиксом diag: проверяются
актуальная аренда и открытый маршрут этой команды. Правило одинаково для
адресного запроса и выборки из очереди. Закрытая команда даёт NOP и переходит
в EXPIRED только при незавершённом статусе. Допускаются повторные запросы
живой команды. Агент по-прежнему обязан исключать повторное выполнение.
Отмена 7002 и остановка журнала разрешены при закрытии.

Redis атомарно сверяет владельца и пересылает out. При отмене маршрут
перестаёт выдавать команду и продолжает принимать завершающий вывод.
После EOF сохраняется отметка о закрытии с прежним TTL. При переполнении
очереди отбрасывается накопленный вывод, браузер получает output_overflow,
сервер инициирует остановку. При обрыве связи доставка отмены не гарантируется,
поэтому ограничение времени в агенте остаётся обязательным.
