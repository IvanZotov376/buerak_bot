import os
import re
import time
import html
import requests
from hashlib import md5
from datetime import date, datetime, timedelta
from collections import defaultdict

from dotenv import load_dotenv

import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.keyboard import VkKeyboard, VkKeyboardColor


load_dotenv()

VK_GROUP_TOKEN = os.getenv("VK_GROUP_TOKEN")
GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))

SGO_URL = os.getenv("SGO_URL", "https://sgo.volganet.ru/").rstrip("/")
DEFAULT_SCHOOL = os.getenv("SGO_SCHOOL", "МКОУ школа №1 г.Серафимовича")

# Важно: бот больше не использует netschoolapi. Все данные берутся напрямую
# через WebAPI СГО: /webapi/logindata, /webapi/auth/getdata,
# /webapi/login, /webapi/student/diary/init, /webapi/student/diary.

USERS = {}
USER_STATES = {}
SESSION_CACHE = {}
DIARY_CACHE = {}

WEEKDAYS_RU = {
    0: "ПОНЕДЕЛЬНИК",
    1: "ВТОРНИК",
    2: "СРЕДА",
    3: "ЧЕТВЕРГ",
    4: "ПЯТНИЦА",
    5: "СУББОТА",
    6: "ВОСКРЕСЕНЬЕ",
}

SCHOOL_ALIASES = [
    DEFAULT_SCHOOL,
    "МКОУ школа №1 г.Серафимовича",
    "МКОУ школа №1 г. Серафимовича",
    "МБОУ школа №1 г.Серафимовича",
    "МБОУ школа №1 г. Серафимовича",
    "МБОУ Средняя школа №1 г.Серафимовича",
    "МБОУ СШ №1 г.Серафимовича",
]


class SGOError(Exception):
    pass


def main_keyboard(is_logged_in=False):
    keyboard = VkKeyboard(one_time=False)

    if not is_logged_in:
        keyboard.add_button("Войти", color=VkKeyboardColor.PRIMARY)
    else:
        keyboard.add_button("Сегодня", color=VkKeyboardColor.PRIMARY)
        keyboard.add_button("Завтра", color=VkKeyboardColor.PRIMARY)

        keyboard.add_line()
        keyboard.add_button("Неделя", color=VkKeyboardColor.PRIMARY)
        keyboard.add_button("Успеваемость", color=VkKeyboardColor.PRIMARY)

        keyboard.add_line()
        keyboard.add_button("Выйти", color=VkKeyboardColor.NEGATIVE)

    return keyboard.get_keyboard()


def send(vk, peer_id, text, user_id=None):
    vk.messages.send(
        peer_id=peer_id,
        message=(text or "")[:4000],
        random_id=0,
        keyboard=main_keyboard(user_id in USERS)
    )


def clean_text(value):
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def first_nonempty(*values):
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and value.strip() == "":
            continue
        return value
    return ""


def deep_get(obj, *path):
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return ""
        cur = cur.get(key)
    return cur


def normalize_date(value):
    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    if isinstance(value, str):
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(value[:19], fmt).date()
            except Exception:
                pass

    return None


def fmt_date(value):
    d = normalize_date(value)
    return d.isoformat() if d else str(value)


def sgo_headers(at_token="", referer="/app/student/diary"):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": SGO_URL + referer,
        "X-Requested-With": "XMLHttpRequest",
    }
    if at_token:
        headers["at"] = at_token
    return headers


def sgo_request_json(session, method, path, *, at_token="", params=None, data=None, json_body=None, timeout=20, retries=1):
    url = SGO_URL + "/webapi/" + path.lstrip("/")
    last_error = None

    for attempt in range(retries + 1):
        try:
            response = session.request(
                method,
                url,
                params=params or {},
                data=data,
                json=json_body,
                headers=sgo_headers(at_token),
                verify=False,
                timeout=timeout,
            )

            if response.status_code >= 400:
                raise SGOError(f"{method} /webapi/{path}: HTTP {response.status_code}: {response.text[:200]}")

            if not response.text.strip():
                return {}

            return response.json()
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(1.2)
                continue
            raise last_error


def school_candidates():
    result = []
    for item in SCHOOL_ALIASES:
        item = clean_text(item)
        if item and item not in result:
            result.append(item)
    return result


def sgo_find_school_id(session):
    last_error = None

    for school in school_candidates():
        try:
            data = sgo_request_json(
                session,
                "GET",
                "schools/search",
                params={"name": school},
                timeout=12,
                retries=1,
            )

            if isinstance(data, list) and data:
                for item in data:
                    short = clean_text(item.get("shortName"))
                    full = clean_text(item.get("name"))
                    if short == school or full == school or school.lower() in (short.lower(), full.lower()):
                        return item.get("id"), short or full or school

                item = data[0]
                return item.get("id"), clean_text(item.get("shortName") or item.get("name") or school)
        except Exception as exc:
            last_error = exc

    raise SGOError(f"Школа не найдена в СГО: {last_error}")


def sgo_login(login, password):
    cache_key = (login, password, DEFAULT_SCHOOL)
    cached = SESSION_CACHE.get(cache_key)

    # Переиспользуем сессию до 20 минут, чтобы не выполнять полный вход при каждой команде.
    if cached and time.time() - cached.get("created_at", 0) < 20 * 60:
        return cached

    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

    try:
        session.get(SGO_URL + "/webapi/logindata", headers=sgo_headers(), verify=False, timeout=15)
        auth_data = session.post(SGO_URL + "/webapi/auth/getdata", headers=sgo_headers(), verify=False, timeout=15)
    except Exception as exc:
        raise SGOError(f"СГО не отвечает на этапе авторизации: {exc}")

    if auth_data.status_code >= 400:
        raise SGOError(f"СГО не отдал auth/getdata: HTTP {auth_data.status_code}")

    meta = auth_data.json() or {}
    salt = str(meta.pop("salt", "") or "")
    if not salt:
        raise SGOError("СГО не вернул salt для авторизации")

    try:
        encoded = md5(password.encode("windows-1251")).hexdigest().encode()
    except Exception:
        encoded = md5(password.encode()).hexdigest().encode()

    pw2 = md5(salt.encode() + encoded).hexdigest()
    pw = pw2[:len(password)]

    scid, actual_school = sgo_find_school_id(session)
    payload = {
        "loginType": 1,
        "scid": scid,
        "un": login,
        "pw": pw,
        "pw2": pw2,
        **meta,
    }

    try:
        response = session.post(SGO_URL + "/webapi/login", data=payload, headers=sgo_headers(), verify=False, timeout=20)
    except Exception as exc:
        raise SGOError(f"СГО не отвечает на вход: {exc}")

    if response.status_code == 409:
        try:
            message = response.json().get("message") or "СГО отклонил логин или пароль"
        except Exception:
            message = "СГО отклонил логин или пароль"
        raise SGOError(message)

    if response.status_code >= 400:
        raise SGOError(f"СГО не выполнил вход: HTTP {response.status_code}: {response.text[:200]}")

    auth = response.json() or {}
    at_token = auth.get("at") or auth.get("accessToken") or ""
    if not at_token:
        raise SGOError(auth.get("message") or "СГО не вернул at-токен")

    session.headers.update({"at": at_token})

    result = {
        "session": session,
        "at": at_token,
        "school": actual_school,
        "created_at": time.time(),
        "context": None,
    }
    SESSION_CACHE[cache_key] = result
    return result


def sgo_logout(login, password):
    cache_key = (login, password, DEFAULT_SCHOOL)
    cached = SESSION_CACHE.pop(cache_key, None)
    if not cached:
        return
    try:
        cached["session"].post(SGO_URL + "/webapi/auth/logout", headers=sgo_headers(cached.get("at") or ""), verify=False, timeout=8)
    except Exception:
        pass


def sgo_current_student_from_init(init_json):
    if not isinstance(init_json, dict):
        return {}

    students = init_json.get("students") or []
    current_id = str(init_json.get("currentStudentId") or init_json.get("studentId") or "")

    if isinstance(students, dict):
        return students.get(current_id) or (next(iter(students.values())) if students else {}) or {}

    if isinstance(students, list):
        for student in students:
            if str(student.get("studentId") or student.get("id") or "") == current_id:
                return student
        return students[0] if students else {}

    return {}


def sgo_student_context(client):
    if client.get("context"):
        return client["context"]

    init_json = sgo_request_json(client["session"], "GET", "student/diary/init", at_token=client["at"], timeout=18, retries=1)
    student = sgo_current_student_from_init(init_json)

    student_id = str(first_nonempty(
        student.get("studentId"),
        student.get("id"),
        init_json.get("studentId"),
        init_json.get("currentStudentId"),
        "",
    )).strip()

    year_id = str(first_nonempty(init_json.get("yearId"), init_json.get("currentYearId"), init_json.get("eduYearId"), "")).strip()
    if not year_id:
        try:
            year = sgo_request_json(client["session"], "GET", "years/current", at_token=client["at"], timeout=12, retries=1)
            year_id = str(year.get("id") or "") if isinstance(year, dict) else ""
        except Exception:
            year_id = ""

    context = {
        "init": init_json,
        "student": student,
        "student_id": student_id,
        "year_id": year_id,
    }
    client["context"] = context
    return context


def raw_days(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("weekDays", "days", "schedule", "data", "items"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def raw_lessons(day):
    if isinstance(day, dict):
        for key in ("lessons", "lessonList", "items"):
            if isinstance(day.get(key), list):
                return day[key]
    return []


def raw_assignments(lesson):
    out = []
    if not isinstance(lesson, dict):
        return out
    for key in ("assignments", "assigns", "homeAssignments", "laAssigns"):
        value = lesson.get(key)
        if isinstance(value, list):
            out.extend(value)
    return out


def assignment_id(assign):
    if not isinstance(assign, dict):
        return ""
    return str(first_nonempty(assign.get("id"), assign.get("assignmentId"), assign.get("workId"), assign.get("laAssignId"), "") or "").strip()


def assignment_mark(assign):
    if not isinstance(assign, dict):
        return ""
    mark = assign.get("mark")
    if isinstance(mark, dict):
        return first_nonempty(mark.get("mark"), mark.get("value"), mark.get("name"), "")
    return first_nonempty(mark, assign.get("markValue"), assign.get("result"), assign.get("value"), "")


def lesson_subject(lesson):
    return clean_text(first_nonempty(
        lesson.get("subjectName"),
        lesson.get("subject"),
        lesson.get("lessonName"),
        lesson.get("name"),
        deep_get(lesson, "subject", "name"),
        deep_get(lesson, "subject", "subjectName"),
        "Предмет не указан",
    ))


def lesson_number(lesson, fallback):
    value = first_nonempty(lesson.get("number"), lesson.get("lessonNumber"), lesson.get("num"), lesson.get("order"), lesson.get("position"), fallback)
    try:
        return int(value)
    except Exception:
        return value


def lesson_time(lesson):
    start = first_nonempty(lesson.get("startTime"), lesson.get("beginTime"), deep_get(lesson, "time", "start"), deep_get(lesson, "lessonTime", "start"), "")
    end = first_nonempty(lesson.get("endTime"), lesson.get("finishTime"), deep_get(lesson, "time", "end"), deep_get(lesson, "lessonTime", "end"), "")
    if start and end:
        return f"{start} - {end}"
    return clean_text(first_nonempty(lesson.get("time"), lesson.get("lessonTime"), lesson.get("timeName"), ""))


def assignment_homework(assign):
    if not isinstance(assign, dict):
        return ""
    text = first_nonempty(
        assign.get("homework"),
        assign.get("homeWork"),
        assign.get("homeworkText"),
        assign.get("task"),
        assign.get("assignmentName"),
        assign.get("content"),
        assign.get("text"),
        assign.get("description"),
        assign.get("name"),
        "",
    )
    text = clean_text(text)
    if text == "---Не указана---":
        return ""
    return text


def parse_diary_payload(payload):
    result = []

    for day in raw_days(payload):
        if not isinstance(day, dict):
            continue

        date_text = str(first_nonempty(day.get("date"), day.get("day"), day.get("lessonDate"), "") or "")[:10]
        day_date = normalize_date(date_text)
        lessons = []

        for index, lesson in enumerate(raw_lessons(day), start=1):
            if not isinstance(lesson, dict):
                continue

            subject = lesson_subject(lesson)
            assignments = []
            marks = []
            homework = []

            for assign in raw_assignments(lesson):
                if not isinstance(assign, dict):
                    continue

                aid = assignment_id(assign)
                mark = str(assignment_mark(assign) or "").strip()
                hw = assignment_homework(assign)

                if hw and hw not in homework:
                    homework.append(hw)

                assignments.append({
                    "id": aid,
                    "mark": mark,
                    "content": hw,
                    "raw": assign,
                })

                if mark:
                    marks.append(mark)

            lessons.append({
                "number": lesson_number(lesson, index),
                "subject": subject,
                "time": lesson_time(lesson),
                "assignments": assignments,
                "marks": marks,
                "homework": homework,
                "raw": lesson,
            })

        result.append({
            "date": day_date,
            "date_text": date_text,
            "lessons": lessons,
            "raw": day,
        })

    return {"schedule": result}


def get_diary(login: str, password: str, start=None, end=None):
    start = start or date.today() - timedelta(days=date.today().weekday())
    end = end or start + timedelta(days=6)

    start_str = fmt_date(start)
    end_str = fmt_date(end)
    cache_key = (login, start_str, end_str)

    if cache_key in DIARY_CACHE:
        return DIARY_CACHE[cache_key]

    client = sgo_login(login, password)
    context = sgo_student_context(client)
    student_id = context.get("student_id")
    year_id = context.get("year_id")

    if not student_id:
        raise SGOError("СГО не вернул studentId для текущего пользователя")

    params = {
        "studentId": student_id,
        "weekStart": start_str,
        "weekEnd": end_str,
        "withLaAssigns": "true",
    }
    if year_id:
        params["yearId"] = year_id

    raw = sgo_request_json(
        client["session"],
        "GET",
        "student/diary",
        at_token=client["at"],
        params=params,
        timeout=28,
        retries=1,
    )

    diary = parse_diary_payload(raw)
    DIARY_CACHE[cache_key] = diary
    return diary


def find_day(diary, target_date):
    for day in diary.get("schedule", []):
        if normalize_date(day.get("date")) == target_date:
            return day
    return None


def get_mark_value(mark):
    if mark is None:
        return None

    text = str(mark).strip().replace(",", ".")

    if "/" in text:
        text = text.split("/")[0].strip()

    # Отбрасываем пропуски/статусы: УП, ОТ, НП и т.п.
    if not re.match(r"^[1-5](?:\.0)?$", text):
        return None

    try:
        value = float(text)
    except Exception:
        return None

    if 1 <= value <= 5:
        return value

    return None


def current_quarter_period():
    today = date.today()
    year = today.year
    school_year_start = year if today.month >= 9 else year - 1

    periods = [
        ("1 четверть", date(school_year_start, 9, 1), date(school_year_start, 10, 24)),
        ("2 четверть", date(school_year_start, 10, 25), date(school_year_start + 1, 1, 11)),
        ("3 четверть", date(school_year_start + 1, 1, 12), date(school_year_start + 1, 4, 5)),
        ("4 четверть", date(school_year_start + 1, 4, 6), date(school_year_start + 1, 5, 31)),
    ]

    for name, start, end in periods:
        if start <= today <= end:
            return name, start, end

    return periods[-1]


def week_ranges(start_date, end_date):
    cur = start_date - timedelta(days=start_date.weekday())
    while cur <= end_date:
        week_start = max(cur, start_date)
        week_end = min(cur + timedelta(days=6), end_date)
        yield week_start, week_end
        cur += timedelta(days=7)


def format_one_day_full(day):
    if not day:
        return "Данных нет."

    day_date = normalize_date(day.get("date"))
    weekday = WEEKDAYS_RU.get(day_date.weekday(), "") if day_date else ""
    day_text = day_date.strftime("%d.%m.%Y") if day_date else clean_text(day.get("date_text"))

    lines = [weekday, day_text]
    lessons = day.get("lessons") or []

    if not lessons:
        lines.append("Уроков нет.")
        return "\n".join(lines)

    for lesson in lessons:
        lines.append("")
        time_text = f" {lesson.get('time')}" if lesson.get("time") else ""
        lines.append(f"{lesson.get('number')}. {lesson.get('subject')}{time_text}")

        marks = [str(x) for x in lesson.get("marks") or [] if str(x).strip()]
        homework = [str(x) for x in lesson.get("homework") or [] if str(x).strip()]

        if marks:
            lines.append(f"Оценки: {', '.join(marks)}")

        if homework:
            lines.append(f"Домашнее задание: {'; '.join(homework)}")

    return "\n".join(lines)


def format_week(diary):
    today = date.today()
    monday = today - timedelta(days=today.weekday())

    days_text = []

    for i in range(7):
        target = monday + timedelta(days=i)
        day = find_day(diary, target)

        if day:
            days_text.append(format_one_day_full(day))
        else:
            days_text.append(
                f"{WEEKDAYS_RU[target.weekday()]}\n"
                f"{target.strftime('%d.%m.%Y')}\n"
                "Данных нет."
            )

    return "\n\n---\n\n".join(days_text)


def collect_marks_from_diary(diary, start_date, end_date, subjects):
    for day in diary.get("schedule", []):
        day_date = normalize_date(day.get("date"))

        if day_date and not (start_date <= day_date <= end_date):
            continue

        for lesson in day.get("lessons") or []:
            subject = clean_text(lesson.get("subject"))
            if not subject:
                continue

            for mark_text in lesson.get("marks") or []:
                mark = get_mark_value(mark_text)
                if mark is not None:
                    subjects[subject].append(mark)


def format_quarter_report(login, password, start_date, end_date, quarter_name):
    subjects = defaultdict(list)
    skipped_weeks = 0

    for week_start, week_end in week_ranges(start_date, end_date):
        try:
            diary = get_diary(login, password, start=week_start, end=week_end)
            collect_marks_from_diary(diary, start_date, end_date, subjects)
        except Exception as exc:
            skipped_weeks += 1
            print(f"Report week skipped {week_start}..{week_end}: {exc}")
            time.sleep(1.0)

    if not subjects:
        return (
            f"Успеваемость за {quarter_name}\n"
            f"Период: {start_date.strftime('%d.%m.%Y')} — {end_date.strftime('%d.%m.%Y')}\n\n"
            "Оценок за текущую четверть не найдено.\n"
            "Если СГО сейчас отвечает медленно, повторите запрос позже."
        )

    all_marks = []
    lines = [
        f"Успеваемость за {quarter_name}",
        f"Период: {start_date.strftime('%d.%m.%Y')} — {end_date.strftime('%d.%m.%Y')}",
        "",
    ]

    for subject in sorted(subjects.keys()):
        marks = subjects[subject]
        all_marks.extend(marks)
        avg = sum(marks) / len(marks)
        lines.append(f"{subject}: {avg:.2f}")

    total_avg = sum(all_marks) / len(all_marks)
    lines.insert(2, f"Общий средний балл: {total_avg:.2f}")

    if skipped_weeks:
        lines.append("")
        lines.append(f"Не удалось загрузить недель: {skipped_weeks}. Часть оценок может отсутствовать.")

    return "\n".join(lines)


async def handle_command(text, user_id):
    text = (text or "").strip()

    if text.lower() in ["начать", "start", "/start", "помощь", "/help"]:
        return (
            "Привет!\n"
            "Я бот для Сетевого города.\n\n"
            f"Школа по умолчанию:\n{DEFAULT_SCHOOL}\n\n"
            "Нажмите «Войти», затем введите логин и пароль отдельными сообщениями."
        )

    if text == "Войти":
        USER_STATES[user_id] = {"step": "login"}
        return "Введите логин от Сетевого города:"

    if user_id in USER_STATES:
        state = USER_STATES[user_id]

        if state["step"] == "login":
            state["login"] = text
            state["step"] = "password"
            return "Введите пароль от Сетевого города:"

        if state["step"] == "password":
            login = state["login"]
            password = text

            try:
                sgo_login(login, password)
            except Exception as exc:
                USER_STATES.pop(user_id, None)
                return (
                    "Не удалось войти в Сетевой город.\n"
                    "Проверьте логин, пароль и школу.\n\n"
                    f"Техническая ошибка: {exc}"
                )

            USERS[user_id] = {"login": login, "password": password}
            USER_STATES.pop(user_id, None)
            return "Вход выполнен. Теперь используйте кнопки ниже."

    if text == "Выйти":
        creds = USERS.pop(user_id, None)
        if creds:
            sgo_logout(creds["login"], creds["password"])
        USER_STATES.pop(user_id, None)
        return "Ваши данные удалены."

    if user_id not in USERS:
        return "Сначала нажмите кнопку «Войти»."

    creds = USERS[user_id]

    try:
        if text == "Успеваемость":
            quarter_name, start_date, end_date = current_quarter_period()
            return format_quarter_report(creds["login"], creds["password"], start_date, end_date, quarter_name)

        if text == "Неделя":
            today = date.today()
            monday = today - timedelta(days=today.weekday())
            sunday = monday + timedelta(days=6)
            diary = get_diary(creds["login"], creds["password"], start=monday, end=sunday)
            return format_week(diary)

        target = date.today()
        if text == "Завтра":
            target = target + timedelta(days=1)

        if text in ("Сегодня", "Завтра"):
            monday = target - timedelta(days=target.weekday())
            sunday = monday + timedelta(days=6)
            diary = get_diary(creds["login"], creds["password"], start=monday, end=sunday)
            day = find_day(diary, target)
            return format_one_day_full(day)

    except Exception as exc:
        return (
            "СГО временно не отдал данные.\n"
            "Повторите запрос через несколько секунд.\n\n"
            f"Техническая ошибка: {exc}"
        )

    return "Выберите действие кнопкой ниже."


def main():
    if not VK_GROUP_TOKEN:
        print("Ошибка: VK_GROUP_TOKEN не найден в .env")
        return

    if GROUP_ID <= 0:
        print("Ошибка: VK_GROUP_ID не найден или равен 0")
        return

    requests.packages.urllib3.disable_warnings()

    vk_session = vk_api.VkApi(token=VK_GROUP_TOKEN)
    vk = vk_session.get_api()
    longpoll = VkBotLongPoll(vk_session, GROUP_ID)

    print("VK bot started")
    print("School:", DEFAULT_SCHOOL)
    print("SGO:", SGO_URL)
    print("Mode: direct WebAPI without netschoolapi")

    for event in longpoll.listen():
        if event.type == VkBotEventType.MESSAGE_NEW:
            message = event.obj.message

            peer_id = message["peer_id"]
            user_id = message["from_id"]
            text = message.get("text", "")

            try:
                # Для отчёта успеваемости сначала отправляем отдельное сообщение,
                # потому что сбор оценок может занять время: бот последовательно
                # получает дневник за недели четверти из СГО.
                if text == "Успеваемость" and user_id in USERS:
                    send(
                        vk,
                        peer_id,
                        "Пожалуйста, подождите. Информация обрабатывается...",
                        user_id
                    )

                import asyncio
                answer = asyncio.run(handle_command(text, user_id))
            except Exception as exc:
                answer = f"Ошибка: {exc}"

            send(vk, peer_id, answer, user_id)


if __name__ == "__main__":
    main()
