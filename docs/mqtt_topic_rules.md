# 🗺️ MQTT · Карта топиков

### Запуск регистрации камеры по запросу

Для media 3 и камеры 1.4 агент main_app может опубликовать в gauge 84 поле
`450.cameras[].enrollment_wake_v1` с каноническим boot UUID4. Только для такого
агента подготовка нового дескриптора помещает в outbox одно сообщение
`camera_enrollment_wake_v1` на `srv/{SN}/ctl` с QoS 1, без retain, TTL 2 с.
Поля сообщения — type, sn, boot_id, issuer_epoch и command_id (descriptor_revision).
Correlation Data равна command_id. Агент игнорирует дубликат, отвергает чужой
boot и не прерывает готовность или активный поток. Он отправляет обычный hello
0.5 со свежим enrollment_id и соответствующей Correlation Data на `dev/{SN}/ctl`.
Offer должен совпасть с descriptor_revision и issuer_epoch. Подготовка ждёт
зафиксированный proof до 2,5 с. Сигнал не разрешает START и не заменяет readiness.
Без поля сохраняется прежняя регистрация по инициативе агента.


> `dev/<SN>/<action>` — от устройства; `srv/<SN>/<action>` — к устройству. SN соответствует CN сертификата.

[← Документация](README.md) · [RPC](mqtt-rpc-protocol.md) · [События](event-protocol-mqtt.md)

## 📡 Основной обмен

| От устройства | К устройству | Назначение |
| :--- | :--- | :--- |
| `dev/<SN>/req` | `srv/<SN>/rsp` | Выборка задачи и передача полного конверта параметров |
| `dev/<SN>/ack` | `srv/<SN>/tsk` | ACK анонса; ACK необязателен, TSK публикуется сервером |
| `dev/<SN>/res` | `srv/<SN>/cmt` | Результат и подтверждение его сохранения |
| `dev/<SN>/evt` | `srv/<SN>/eva` | Событие и прикладное подтверждение при подходящих headers |

MQTT topic `dev/a3b1234567c10221d290825/req` соответствует AMQP routing key `dev.a3b1234567c10221d290825.req`. Не добавляйте начальный `/`. Используйте фактический SN сертификата и согласованные ACL, а не фиксированную длину из примера.

## 🛠️ Обслуживание и управление

| Топик | Назначение | Контракт |
| :--- | :--- | :--- |
| `dev/<SN>/out` | Volatile вывод логов, stdout/stderr диагностики | [Remote Diagnostics](remote-diagnostics-protocol.md) |
| `srv/<SN>/ctl` | Команды удалённого ввода и control plane | [Remote Input](remote-input-protocol.md) |
| `dev/<SN>/ctl` | Presence и ACK/NACK агента | [Remote Input](remote-input-protocol.md) |
| `srv/<SN>/fmc` | L4FM v2: навигация и подтверждённая остановка | [Файловый менеджер](file-manager-v2.md) |
| `dev/<SN>/fmr` | Ограниченный по размеру коррелированный ответ L4FM | [Файловый менеджер](file-manager-v2.md) |

`out` — поток без истории DeviceEvent. Управление диагностикой остаётся в RPC. `ctl` имеет собственные lease/TTL/ACK правила; presence может быть retained, команды сервера — без retain. `fmc/fmr` — отдельное исключение для L4FM v2, без retain: файлы и S3 URL через эти топики не передаются.

Camera quality1.0 reuses `srv/<SN>/ctl` set and `dev/<SN>/ctl` source reports,
QoS1/no retain, main_app connection. The original initiating writer is checked
in HTTP; camera boot/issuer/stream and monotonic deadlines remain separate from
desktop UTC commands. No new RPC/event is introduced. See
[runtime quality](runtime-quality-camera-candidate.md).

## 🔐 Идентичность и ограничения

Используйте только топики своего SN. Идентичность задаётся сертификатом и маршрутизацией брокера; SN в payload не заменяет transport identity. MQTT client ID совпадает с SN.

У разных planes разные гарантии доставки, сроки и корреляция. Не переносите правила `ctl` или `fmc/fmr` на RPC. Суффиксы `app/svc` не описывают публичный RPC-контракт.

[Channel Probe](channel-probe.md) работает на существующих `req/rsp/evt/eva` с обязательным marker `iot_probe=1`; новые топики для него не вводятся.

**Реализация:** [конфигурация](../app-service/core/config.py) · [подписчики](../app-service/core/topologys/fs_queues.py) · [публикация RPC](../app-service/core/services/device_task_processing.py). Сверено с `master` на 09.10.2026.
