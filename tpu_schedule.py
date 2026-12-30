"""Уведомления о парах из iCal-файла rasp.tpu.ru -> ntfy (iOS).

Переменные окружения:
  NTFY_TOPIC   имя темы в ntfy (длинное и случайное)
  ICS_URL      ссылка на .ics, либо
  ICS_FILE     путь к локальному .ics (для тестов)
  FAKE_TODAY   YYYY-MM-DD (для тестов)
  FAKE_NOW     YYYY-MM-DD HH:MM (для тестов режима reminder)
  DRY_RUN=1    только напечатать, ничего не отправлять и не сохранять
  MODE         morning (по умолчанию) | evening | reminder | check
"""
import json
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from icalendar import Calendar

TZ = ZoneInfo("Asia/Tomsk")
PAIR_NO = {"08:30": 1, "10:25": 2, "12:40": 3, "14:35": 4, "16:30": 5, "18:25": 6}
LONG_BLOCK_HOURS = 3  # событие длиннее считаем «блоком» (военная подготовка)

CONFIG_PATH = "config.json"


def load_config():
    if not os.path.exists(CONFIG_PATH):
        return [], []
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = json.load(f)
    exclude = data.get("exclude", [])
    exclude_slots = [tuple(item) for item in data.get("exclude_slots", [])]
    return exclude, exclude_slots


EXCLUDE, EXCLUDE_SLOTS = load_config()
WARN_DAYS_BEFORE_END = 3

SNAPSHOT_PATH = "schedule_snapshot.json"
SNAPSHOT_DAYS = 14          # на сколько дней вперёд следим за изменениями
REMINDER_MINUTES = 45       # за сколько минут напоминать о паре (если перед ней есть окно)
REMINDER_WINDOW = (35, 55)  # допуск на задержку запуска (минуты)
NEXT_PAIR_WINDOW = (0, 10)  # допуск на задержку для пары, идущей сразу за предыдущей

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def load_calendar():
    if os.getenv("ICS_FILE"):
        raw = open(os.environ["ICS_FILE"], "rb").read()
    else:
        r = requests.get(os.environ["ICS_URL"], timeout=30)
        r.raise_for_status()
        raw = r.content
    return Calendar.from_ical(raw)


def title_of(e):
    s = str(e.get("SUMMARY", "")).strip()
    if not s:
        s = str(e.get("DESCRIPTION", "")).split("\n")[0].strip() or "Занятие"
    return s.replace('\\"', '"')  # на сайте кавычки в названии экранированы обратным слэшем


def get_events(cal, day):
    out = []
    for e in cal.walk("VEVENT"):
        start = e["DTSTART"].dt
        if not isinstance(start, datetime):
            continue
        start = start.astimezone(TZ)
        if start.date() != day:
            continue
        end = e["DTEND"].dt.astimezone(TZ)
        title = title_of(e)
        if any(x.lower() in title.lower() for x in EXCLUDE):
            continue
        if any(start.weekday() == wd and f"{start:%H:%M}" == hm
               and x.lower() in title.lower() for wd, hm, x in EXCLUDE_SLOTS):
            continue
        out.append({
            "start": start, "end": end,
            "title": title,
            "room": str(e.get("LOCATION", "")).strip(),
        })
    return sorted(out, key=lambda x: x["start"])


def last_date(cal):
    dates = [e["DTSTART"].dt.astimezone(TZ).date()
             for e in cal.walk("VEVENT") if isinstance(e["DTSTART"].dt, datetime)]
    return max(dates) if dates else None


def short_room(room):
    import re
    m = re.search(r"к\.\s*(\S+?),\s*ауд\.\s*(\S+)", room)
    return f"{m.group(1)}-{m.group(2)}" if m else room


def plural_pairs(n):
    if n % 10 == 1 and n != 11:
        return "пара"
    if n % 10 in (2, 3, 4) and n not in (12, 13, 14):
        return "пары"
    return "пар"


def plural_windows(n):
    if n % 10 == 1 and n != 11:
        return "окно"
    if n % 10 in (2, 3, 4) and n not in (12, 13, 14):
        return "окна"
    return "окон"


def plural_days(n):
    if n % 10 == 1 and n != 11:
        return "день"
    if n % 10 in (2, 3, 4) and n not in (12, 13, 14):
        return "дня"
    return "дней"


def count_windows(slots):
    order = list(PAIR_NO)
    used = {order.index(f"{k[0]:%H:%M}") for k in slots if f"{k[0]:%H:%M}" in order}
    if len(used) < 2:
        return 0
    return (max(used) - min(used) + 1) - len(used)


def split_blocks(events):
    """Возвращает (blocks, slots): блоки — длинные события (военная подготовка),
    slots — обычные пары, сгруппированные по времени начала/конца."""
    blocks = [e for e in events
              if (e["end"] - e["start"]).total_seconds() > LONG_BLOCK_HOURS * 3600]
    pairs = [e for e in events if e not in blocks]
    slots = defaultdict(list)
    for e in pairs:
        slots[(e["start"], e["end"])].append(e)
    return blocks, slots


WMO = {
    0: "ясно", 1: "малооблачно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "туман", 51: "морось", 53: "морось", 55: "морось",
    56: "ледяная морось", 57: "ледяная морось",
    61: "дождь", 63: "дождь", 65: "сильный дождь", 66: "ледяной дождь", 67: "ледяной дождь",
    71: "снег", 73: "снег", 75: "сильный снег", 77: "снежные зёрна",
    80: "ливень", 81: "ливень", 82: "сильный ливень", 85: "снегопад", 86: "сильный снегопад",
    95: "гроза", 96: "гроза с градом", 99: "гроза с градом",
}


def get_weather(dt):
    """Погода в Томске на час начала пары (Open-Meteo, без ключа)."""
    try:
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": 56.4977, "longitude": 84.9744,
                "hourly": "temperature_2m,precipitation_probability,weather_code",
                "timezone": "Asia/Tomsk", "forecast_days": 3,
            },
            timeout=10,
        )
        r.raise_for_status()
        h = r.json()["hourly"]
        hour = (dt + timedelta(minutes=29)).replace(minute=0, second=0, microsecond=0)
        i = h["time"].index(f"{hour:%Y-%m-%dT%H}:00")
        temp = round(h["temperature_2m"][i])
        prob = h["precipitation_probability"][i]
        code = h["weather_code"][i]
    except Exception:
        return None
    t = "0" if temp == 0 else f"{temp:+d}"
    text = f"Погода в {dt:%H:%M}: {t}°, {WMO.get(code, 'без описания')}"
    if prob is not None and prob >= 30:
        text += f", осадки {prob}%"
    return text


def build_message(events, day):
    """Утреннее сообщение. Возвращает (заголовок, текст)."""
    blocks, slots = split_blocks(events)

    if not slots:
        block_lines = list(dict.fromkeys(b["title"] for b in blocks))
        return "", "\n".join(["Сегодня пар нет 🎉"] + block_lines)

    first_key = min(slots)
    first_group = slots[first_key]
    first_names = " / ".join(dict.fromkeys(g["title"] for g in first_group))
    w = count_windows(slots)
    windows_text = f"{w} {plural_windows(w)}" if w else "окон нет"

    last_end = max(e[1] for e in slots)
    top = [
        f"{len(slots)} {plural_pairs(len(slots))}, {windows_text}, "
        f"конец в {last_end:%H:%M}",
        f"К первой: {first_key[0]:%H:%M}, {first_group[0]['room'] or 'аудитория не указана'}",
        f"Предмет: {first_names}",
    ]
    weather = get_weather(first_key[0])
    if weather:
        top.insert(2, weather)

    full = []
    for (s, _), group in sorted(slots.items()):
        no = PAIR_NO.get(f"{s:%H:%M}")
        prefix = f"{no}) " if no else ""
        uniq = list(dict.fromkeys(
            f"{g['title']} {short_room(g['room'])}".strip() for g in group))
        full.append(f"{prefix}{s:%H:%M} {' / '.join(uniq)}")

    return "", "\n".join(top + [""] + full)


def build_evening(events):
    """Вечернее сообщение про завтра."""
    if not events:
        return "Пар нет 🎉"
    blocks, slots = split_blocks(events)

    lines = []
    if slots:
        w = count_windows(slots)
        windows_text = f"{w} {plural_windows(w)}" if w else "окон нет"
        first = min(slots)[0]
        lines.append(f"{len(slots)} {plural_pairs(len(slots))}, {windows_text}, "
                     f"первая в {first:%H:%M}")
        weather = get_weather(first)
        if weather:
            lines.append(weather)
    else:
        lines.append("Пар нет 🎉")
        lines += list(dict.fromkeys(b["title"] for b in blocks))
    return "\n".join(lines)


def build_weekly(cal, week_start, end_of_file):
    """Статистика следующей недели: сколько пар и выходных дней."""
    total_pairs = 0
    days_off = 0
    incomplete = False
    for i in range(7):
        d = week_start + timedelta(days=i)
        if end_of_file and d > end_of_file:
            incomplete = True
            continue
        evs = get_events(cal, d)
        _, slots = split_blocks(evs)
        total_pairs += len(slots)
        if not evs:
            days_off += 1
    week_end = week_start + timedelta(days=6)
    lines = [
        f"Неделя {week_start:%d.%m}–{week_end:%d.%m}",
        f"Пар: {total_pairs} · выходных: {days_off} {plural_days(days_off)}",
    ]
    if incomplete:
        lines.append("⚠️ Часть недели за пределами файла — обновите ICS_URL")
    return "\n".join(lines)


def snapshot_for_window(cal, start_day, days=SNAPSHOT_DAYS):
    """Слепок расписания на days дней вперёд, для отслеживания изменений."""
    result = {}
    for i in range(days):
        d = start_day + timedelta(days=i)
        evs = get_events(cal, d)
        result[d.isoformat()] = sorted(
            f"{e['start']:%H:%M}-{e['end']:%H:%M} {e['title']} {e['room']}" for e in evs)
    return result


def load_snapshot():
    if not os.path.exists(SNAPSHOT_PATH):
        return {}
    try:
        return json.load(open(SNAPSHOT_PATH, encoding="utf-8"))
    except Exception:
        return {}


def save_snapshot(data):
    json.dump(data, open(SNAPSHOT_PATH, "w", encoding="utf-8"),
               ensure_ascii=False, indent=2)


def diff_snapshot(old, new):
    """Сравнивает только даты, присутствующие в обоих слепках (общая часть окна)."""
    blocks = []
    for key in sorted(set(old) & set(new)):
        o, n = set(old[key]), set(new[key])
        if o == n:
            continue
        d = date.fromisoformat(key)
        label = f"{d:%d.%m}, {WEEKDAYS[d.weekday()]}"
        lines = [f"📅 {label}"]
        for r in sorted(o - n):
            lines.append(f"− {r}")
        for a in sorted(n - o):
            lines.append(f"+ {a}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def notify(title, text):
    requests.post(
        "https://ntfy.sh",
        json={"topic": os.environ["NTFY_TOPIC"], "title": title, "message": text},
        timeout=20,
    ).raise_for_status()


def run_morning_or_evening(mode, cal, today):
    end_of_file = last_date(cal)
    evening = mode == "evening"
    day = today + timedelta(days=1) if evening else today

    if evening:
        title = "Расписание на завтра"
        date_line = f"Завтра, {day:%d.%m}, {WEEKDAYS[day.weekday()]}"
    else:
        title = "Расписание"
        date_line = f"{day:%d.%m}, {WEEKDAYS[day.weekday()]}"

    if end_of_file and day > end_of_file:
        body = (f"⚠️ Файл расписания закончился {end_of_file:%d.%m}. "
                "Обновите ссылку ICS_URL (экспорт «На месяц»).")
    else:
        events = get_events(cal, day)
        body = build_evening(events) if evening else build_message(events, day)[1]
        if end_of_file and (end_of_file - day).days <= WARN_DAYS_BEFORE_END:
            body += f"\n⚠️ Ссылка работает до {end_of_file:%d.%m}, скоро обновите ICS_URL"
    body = date_line + "\n" + body

    if os.getenv("DRY_RUN"):
        print(title, "\n---\n" + body, sep="")
    else:
        notify(title, body)

    # По воскресеньям вечером — ещё и статистика следующей недели
    if evening and today.weekday() == 6:
        week_start = today + timedelta(days=1)
        weekly_body = build_weekly(cal, week_start, end_of_file)
        if os.getenv("DRY_RUN"):
            print("\nСтатистика недели\n---\n" + weekly_body)
        else:
            notify("Статистика недели", weekly_body)


def run_reminder(cal, now):
    today = now.date()
    events = get_events(cal, today)
    _, slots = split_blocks(events)

    order = list(PAIR_NO)
    by_idx = {}
    for (s, e_), group in slots.items():
        t = f"{s:%H:%M}"
        if t in order:
            by_idx[order.index(t)] = ((s, e_), group)

    sent_any = False
    for idx, ((s, _), group) in sorted(by_idx.items()):
        names = " / ".join(dict.fromkeys(g["title"] for g in group))
        room = short_room(group[0]["room"]) or group[0]["room"] or "аудитория не указана"
        body = f"{names}\n{room}, начало в {s:%H:%M}"

        if idx - 1 in by_idx:
            prev_end = by_idx[idx - 1][0][1]
            mins_since_prev_end = (now - prev_end).total_seconds() / 60
            if NEXT_PAIR_WINDOW[0] <= mins_since_prev_end <= NEXT_PAIR_WINDOW[1]:
                sent_any = True
                title = "Следующая пара"
                if os.getenv("DRY_RUN"):
                    print(title, "\n---\n" + body, sep="")
                else:
                    notify(title, body)
        else:
            mins = (s - now).total_seconds() / 60
            if REMINDER_WINDOW[0] <= mins <= REMINDER_WINDOW[1]:
                sent_any = True
                title = f"Через {REMINDER_MINUTES} мин пара"
                if os.getenv("DRY_RUN"):
                    print(title, "\n---\n" + body, sep="")
                else:
                    notify(title, body)

    if os.getenv("DRY_RUN") and not sent_any:
        print("Нет пары в ближайшие 35–55 минут и ни одна пара только что не закончилась "
              "— напоминание не отправлено")


def run_check(cal, today):
    new_snap = snapshot_for_window(cal, today)
    old_snap = load_snapshot()
    diff_text = diff_snapshot(old_snap, new_snap) if old_snap else ""
    if os.getenv("DRY_RUN"):
        print("Изменения:\n" + (diff_text or "(нет)" if old_snap else "(первый запуск, база создаётся)"))
    else:
        if diff_text:
            notify("Расписание изменилось ⚠️", diff_text)
        save_snapshot(new_snap)


def main():
    mode = os.getenv("MODE", "morning")
    if os.getenv("FAKE_NOW"):
        now = datetime.strptime(os.environ["FAKE_NOW"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    else:
        now = datetime.now(TZ)
    today = date.fromisoformat(os.getenv("FAKE_TODAY")) if os.getenv("FAKE_TODAY") else now.date()

    cal = load_calendar()

    if mode == "reminder":
        run_reminder(cal, now)
    elif mode == "check":
        run_check(cal, today)
    else:
        run_morning_or_evening(mode, cal, today)


if __name__ == "__main__":
    if os.getenv("DRY_RUN"):
        main()
    else:
        try:
            main()
        except Exception as exc:
            mode = os.getenv("MODE", "morning")
            try:
                notify("⚠️ Сбой расписания",
                       f"Не удалось получить или обработать расписание (режим: {mode}).\n"
                       f"{type(exc).__name__}: {exc}")
            except Exception:
                pass
            raise
