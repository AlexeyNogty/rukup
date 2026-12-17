import math
import re
from datetime import datetime

SUBJECTS = [
    "Информатика",
    "Математика",
    "Физика",
    "Химия",
    "Биология",
    "Русский язык",
    "Литература",
    "Обществознание",
    "История",
    "Английский язык",
    "Китайский язык",
    "Французский язык",
    "Немецкий язык",
]
FEE = 0.02
FREE_LESSONS = 5
START_BALANCE = 5000
TOPUP_MAX = 10000
WORK_MINUTES = 90


def rounded(value):
    return math.floor(value + 0.5)


def school_year(timestamp):
    date = datetime.fromtimestamp(timestamp / 1000)
    return date.year if date.month >= 9 else date.year - 1


def grade_now(grade, set_at, timestamp):
    return (
        min(12, grade + max(0, school_year(timestamp) - school_year(set_at)))
        if grade
        else None
    )


def grade_label(grade):
    return "выпускник" if grade and grade >= 12 else f"{grade} класс" if grade else ""


def call_kind(minutes):
    return "short" if minutes < 2 else "help" if minutes < 20 else "lesson"


def tutor_scale(minutes):
    if minutes < 2:
        return None
    if minutes < 20:
        return {"max": 5, "weight": 0.5}
    return {"max": 7, "weight": 1} if minutes < 60 else {"max": 10, "weight": 1.5}


def tutor_rating(marks):
    weight = sum(m["weight"] for m in marks)
    return (
        rounded(sum(m["score10"] * m["weight"] for m in marks) / weight * 10) / 10
        if weight
        else None
    )


def price_ceiling(rating, lessons):
    if rating is None or lessons < FREE_LESSONS:
        return 0
    return next(
        price
        for maximum, price in [(3, 300), (5, 500), (7, 800), (9, 1200), (11, 2000)]
        if rating < maximum
    )


def lesson_cost(minutes, price):
    cost = rounded(minutes * price / 60) if minutes >= 60 and price else 0
    fee = rounded(cost * FEE)
    return cost, fee, cost - fee


def student_rating(values, last=None):
    values = values[-last:] if last else values
    return rounded(sum(values) / len(values) * 10) / 10 if values else None


def pick_hands(hands, tutor_id, limit=30):
    hands = sorted(hands, key=lambda h: h["since"])
    if len(hands) <= limit:
        return hands
    count = limit * 2 // 3
    first, rest = hands[:count], hands[count:]
    seed = (tutor_id * 2654435761) & 0xFFFFFFFF
    for i in range(len(rest) - 1, 0, -1):
        seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
        j = seed * (i + 1) // 2**32
        rest[i], rest[j] = rest[j], rest[i]
    return first + rest[: limit - count]


def normalize(value):
    value = str(value if value is not None else "").lower().replace("ё", "е")
    return re.sub(
        r"[.;]+$", "", re.sub(r"\s+", " ", re.sub("[−–—]", "-", value)).strip()
    )


def as_number(value):
    value = normalize(value).replace(" ", "").replace(",", ".")
    if re.fullmatch(r"[+-]?\d+(\.\d+)?", value):
        return float(value)
    fraction = re.fullmatch(r"([+-]?\d+)/(\d+)", value)
    if fraction and int(fraction[2]):
        return int(fraction[1]) / int(fraction[2])


def is_correct(answer, given):
    given = normalize(given)
    if not given:
        return False
    number = as_number(given)
    for option in str(answer).split("|"):
        exact = as_number(option)
        if exact is not None and number is not None:
            if abs(exact - number) <= 1e-6 * max(1, abs(exact)):
                return True
        elif normalize(option).replace(" ", "") == given.replace(" ", ""):
            return True
    return False


def work_score(tasks, answers):
    detail = [
        is_correct(t["a"], answers[index] if index < len(answers) else "")
        for index, t in enumerate(tasks)
    ]
    return sum(task["pts"] for task, correct in zip(tasks, detail) if correct), detail


def valid_login(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"[a-zA-Z0-9_.-]{3,24}", value) is not None
    )


def valid_name(value):
    return isinstance(value, str) and 2 <= len(value.strip()) <= 40


def valid_password(value):
    return isinstance(value, str) and 6 <= len(value) <= 100
