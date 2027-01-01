# ICS 交换契约与 RFC 5546 安全子集（#198）

RTC 的 ICS 是**本地行程的唯一导出格式**，不是多方日历邀请协议，也不是内部真相。事件模型的唯一真相是 `state/rtc.db` 的 `events` / `event_aliases` 表里的 JSCalendar 对象（D-030，见 [time-model.md](time-model.md)、[state-rtc-db.md](state-rtc-db.md)），ICS 只是它的出口。只采用 RFC 5546 的身份/版本字段，不实现 iTIP 状态机。

## 允许的集合

| 字段 | 取值 | 说明 |
|---|---|---|
| `METHOD` | 只允许 `PUBLISH` | 本地发布的日历流；不发送 REQUEST / REPLY / COUNTER / CANCEL |
| `UID` | 稳定字符串 | 改期、推迟、状态迁移都不换；优先取窗口 `ocid`，旧账本退回历史算法 |
| `DTSTAMP` | UTC `YYYYMMDDTHHMMSSZ` | VCALENDAR 与 VEVENT 都写；不是用户的本地时刻 |
| `SEQUENCE` | 非负整数 | 来自窗口 `seq`；无实质变更不虚增 |

`SUMMARY` / `DTSTART` / `DTEND` / `STATUS` / `TZID` / `VTIMEZONE` 仍按 RFC 5545 与 #160/#169 的口径。`COMPLETED` 不写进 VEVENT `STATUS`，只保留在 `X-RTC-STATUS`。

## 单向出口

- 生成方向只有一条：JSCalendar 对象 →（`rtc_ics` 导出栈：`event_to_vevent` / `render_calendar`）→ `.ics`。命令入口只有两个：`export --ics`（事件，输出形态与退出码见 [behavior-contract.md](behavior-contract.md) §5d）与 `rtc tasks export --ics`（任务 VTODO，见 §5h）。
- **不读回**：RTC 不解析 `.ics`、不导入 `.ics`，也不把 `.ics` 当真相或缓存；写命令只落 `state/rtc.db`，不在工作区维护 `calendar/*.ics`。此前留下的 `.ics` 导出文件只是历史快照，改它不影响任何判定。
- 导出是只读的：不写回事件账本，也不改 `rules/routines.json`；没有「导出失败 / 漂移」需要用户回头手工修复真相——真相只有 `rtc.db` 一份，`.ics` 随时可按需重新导出。

## 非目标

完整 RFC 5546 iTIP、邮件 / CalDAV / WebDAV 传输、邀请回复状态机均不在范围内。多方调度属于产品级决策，见 #184 D-Base。
