import type { Translator } from "./i18n";

export function describeSchedule(expression: string, t: Translator): string | undefined {
  const cron = expression.trim();
  const minutes = /^\*\/(\d+) \* \* \* \*$/.exec(cron);
  if (minutes) {
    const interval = Number(minutes[1]);
    if (interval === 1) return t("map.everyMinute");
    if (interval > 1 && interval < 60 && 60 % interval === 0) {
      return t("map.everyMinutes", { count: interval });
    }
  }

  const weekdays = /^(\d{1,2}) (\d{1,2}) \* \* 1-5$/.exec(cron);
  if (weekdays && Number(weekdays[1]) < 60 && Number(weekdays[2]) < 24) {
    const time = `${weekdays[2].padStart(2, "0")}:${weekdays[1].padStart(2, "0")}`;
    return t("map.weekdaysAt", { time });
  }
}
