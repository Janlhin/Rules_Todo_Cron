# ICS 交换契约与 RFC 5546 安全子集（#198）

RTC 的 ICS 是**本地行程的导出格式**，不是多方日历邀请协议。只采用 RFC 5546 的身份/版本字段，不实现 iTIP 状态机。

## 允许的集合

| 字段 | 取值 | 说明 |
|---|---|---|
| `METHOD` | 只允许 `PUBLISH` | 本地发布的日历流；不发送 REQUEST / REPLY / COUNTER / CANCEL |
| `UID` | 稳定字符串 | 改期、推迟、状态迁移都不换；优先取窗口 `ocid`，旧账本退回历史算法 |
| `DTSTAMP` | UTC `YYYYMMDDTHHMMSSZ` | VCALENDAR 与 VEVENT 都写；不是用户的本地时刻 |
| `SEQUENCE` | 非负整数 | 来自窗口 `seq`；无实质变更不虚增 |

`SUMMARY` / `DTSTART` / `DTEND` / `STATUS` / `TZID` / `VTIMEZONE` 仍按 RFC 5545 与 #160/#169 的口径。`COMPLETED` 不写进 VEVENT `STATUS`，只保留在 `X-RTC-STATUS`。

## 读取口径

- 没有 `METHOD` 的旧导出文件按 `PUBLISH` 处理，保持兼容。
- 出现 `REQUEST` / `REPLY` / `COUNTER` / `CANCEL` 等非 PUBLISH 方法时明确报错，不静默当普通事件读入。
- 不解析 `ORGANIZER` / `ATTENDEE` 的多方语义；这些字段按未知属性原样保留。

## 非目标

完整 RFC 5546 iTIP、邮件 / CalDAV / WebDAV 传输、邀请回复状态机均不在范围内。多方调度属于产品级决策，见 #184 D-Base。
