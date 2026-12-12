// GENERATED FILE — do not edit.
// source: contract/jscalendar.schema.json
// JSON Schema 是运行时契约；本文件只提供编译期类型镜像。

export interface Event {
  "@type": "Event";
  uid: string;
  start: LocalOrUtc;
  timeZone?: string;
  duration?: Duration;
  title?: string;
  description?: string;
  status?: "confirmed" | "cancelled" | "tentative";
  privacy?: "public" | "private" | "secret";
  created?: Utc;
  updated?: Utc;
  recurrenceRules?: RecurrenceRule[];
  alerts?: Alert[];
  alertOverrides?: Record<string, unknown>;
  recurrenceOverrides?: Record<string, unknown>;
  // x-rtc: 命名细则由 code/rtc_jscalendar.py 在运行时校验。
  [key: string]: unknown;
}

export type LocalOrUtc = string;

export type Utc = string;

export type Duration = string;

export interface Alert {
  action: "display";
  trigger: Duration;
  relatedTo?: "start" | "end";
  [key: string]: unknown;
}

export interface PartialEvent {
  start?: LocalOrUtc;
  timeZone?: string;
  duration?: Duration;
  title?: string;
  status?: "confirmed" | "cancelled" | "tentative";
  alerts?: Alert[];
  [key: string]: unknown;
}

export interface RecurrenceRule {
  frequency: "yearly" | "monthly" | "weekly" | "daily" | "hourly" | "minutely" | "secondly";
  interval?: number;
  count?: number;
  until?: LocalOrUtc;
  byDay?: string[];
  byMonthDay?: number[];
  byMonth?: number[];
  [key: string]: unknown;
}
