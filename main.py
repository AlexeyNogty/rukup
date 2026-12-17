import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, FileResponse
from starlette.middleware.gzip import GZipMiddleware
import rules as R

ROOT = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR", ROOT / "data"))
DATA.mkdir(parents=True, exist_ok=True)
TEST = os.environ.get("NODE_ENV") == "test"
DB = sqlite3.connect(DATA / "rukup.db", isolation_level=None)
DB.row_factory = sqlite3.Row
DB.executescript((ROOT / "schema.sql").read_text(encoding="utf-8-sig"))
WORKS = json.loads((ROOT / "works.json").read_text(encoding="utf-8-sig"))
WORK_BY_ID = {w["id"]: w for w in WORKS}
ICE = [{"urls": "stun:stun.l.google.com:19302"}]
if os.environ.get("TURN_URL"):
    ICE.append(
        {
            "urls": os.environ["TURN_URL"],
            "username": os.environ.get("TURN_USER", ""),
            "credential": os.environ.get("TURN_PASS", ""),
        }
    )
shift = 0
connections = defaultdict(set)
hands = {}
calls = {}
invites = {}
routes = {}
hits = defaultdict(deque)
login_fails = defaultdict(deque)
presence_task = None
SECURITY = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'wasm-unsafe-eval' https://cdn.jsdelivr.net blob:; worker-src 'self' blob:; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self' ws: wss: https://cdn.jsdelivr.net https://files.pythonhosted.org https://pypi.org; frame-src *; frame-ancestors 'self'; base-uri 'self'; form-action 'self'",
}
if os.environ.get("PUBLIC") == "1":
    SECURITY["Strict-Transport-Security"] = "max-age=31536000"


def now():
    return int(time.time() * 1000) + shift


class ApiError(Exception):
    def __init__(self, message, status=400):
        self.message = message
        self.status = status


def bad(message, status=400):
    raise ApiError(message, status)


def one(sql, *args):
    row = DB.execute(sql, args).fetchone()
    return dict(row) if row is not None else None


def all_rows(sql, *args):
    return [dict(row) for row in DB.execute(sql, args).fetchall()]


def run(sql, *args):
    return DB.execute(sql, args)


@contextmanager
def tx():
    DB.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        DB.rollback()
        raise
    else:
        DB.commit()


def clean(value, size):
    return str(value if value is not None else "").replace("\0", "").strip()[:size]


def number(value, default=0):
    try:
        n = float(value)
        return n if n == n and abs(n) != float("inf") else default
    except (TypeError, ValueError):
        return default


def integer(value, default=0):
    value = number(value, default)
    return int(value) if value == int(value) else default


def safe_json(value, default):
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def hash_password(password):
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=64)
    return f"scrypt${salt.hex()}${key.hex()}"


def check_password(password, stored):
    try:
        _, salt, key = stored.split("$")
        actual = hashlib.scrypt(
            str(password).encode(),
            salt=bytes.fromhex(salt),
            n=16384,
            r=8,
            p=1,
            dklen=64,
        )
        return hmac.compare_digest(actual, bytes.fromhex(key))
    except (ValueError, TypeError):
        return False


def new_session(uid):
    token = secrets.token_urlsafe(32)
    run("INSERT INTO sessions VALUES (?,?,?)", sha(token), uid, now())
    return token


def lookup_session(token):
    if not isinstance(token, str) or not token or len(token) > 200:
        return None
    return one(
        "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.created>? AND u.blocked=0",
        sha(token),
        now() - 30 * 86400000,
    )


def seed_admins(reset=False):
    lines = []
    for login in ("admin1", "admin2"):
        existing = one("SELECT id FROM users WHERE login=?", login)
        env = os.environ.get(login.upper() + "_PASSWORD")
        if existing and not reset and not env:
            continue
        password = env if env and len(env) >= 8 else secrets.token_urlsafe(9)
        hashed = hash_password(password)
        if existing:
            run("UPDATE users SET pass=? WHERE id=?", hashed, existing["id"])
            if reset or not env:
                run("DELETE FROM sessions WHERE user_id=?", existing["id"])
        else:
            run(
                "INSERT INTO users (login,name,pass,role,is_admin,created) VALUES (?,?,?,'admin',1,?)",
                login,
                "Админ " + login[-1],
                hashed,
                now(),
            )
        if not env:
            lines.append(f"{login}  {password}")
    if lines:
        (DATA / "admins.txt").write_text(
            "Пароли админов «РукUP»\n" + "\n".join(lines) + "\n", encoding="utf-8"
        )


def get_user(uid):
    user = one("SELECT * FROM users WHERE id=?", integer(uid))
    if not user:
        bad("Пользователь не найден", 404)
    return user


def grade_of(user):
    return R.grade_now(user["grade"], user["grade_at"], now())


def tutor_stats(uid):
    marks = all_rows("SELECT score10,weight FROM tutor_marks WHERE tutor_id=?", uid)
    lessons = one("SELECT COUNT(*) n FROM lessons WHERE tutor_id=? AND counted=1", uid)[
        "n"
    ]
    rating = R.tutor_rating(marks)
    return dict(
        rating=rating,
        marks=len(marks),
        lessons=lessons,
        ceiling=R.price_ceiling(rating, lessons),
        free=lessons < 5 or rating is None,
    )


def student_stats(uid):
    values = [
        row["value"]
        for row in all_rows(
            "SELECT value FROM student_records WHERE student_id=? ORDER BY id", uid
        )
    ]
    lessons = one(
        "SELECT COUNT(*) n FROM lessons WHERE student_id=? AND counted=1", uid
    )["n"]
    return dict(
        rating=R.student_rating(values, 30),
        personal=R.student_rating(values),
        lessons=lessons,
    )


def subjects_of(user):
    return safe_json(user["subjects"], [])


def card(user):
    uid = user["id"]
    base = dict(
        id=uid,
        name=user["name"],
        role=user["role"],
        admin=bool(user["is_admin"]),
        online=bool(connections.get(uid)),
        busy=uid in calls,
    )
    if user["role"] == "tutor":
        stats = tutor_stats(uid)
        base.update(
            stats,
            subjects=subjects_of(user),
            about=user["about"],
            price=min(user["price"], stats["ceiling"]),
        )
    if user["role"] == "student":
        stats = student_stats(uid)
        base.update(
            grade=grade_of(user),
            gradeLabel=R.grade_label(grade_of(user)),
            rating=stats["rating"],
            lessons=stats["lessons"],
            about=user["about"],
            goal=user["goal"],
        )
    return base


def self_view(user):
    result = card(user)
    result.update(login=user["login"], balance=user["balance"], created=user["created"])
    if user["role"] == "student":
        result["personal"] = student_stats(user["id"])["personal"]
    if user["role"] == "tutor":
        result["ownPrice"] = user["price"]
    return result


def is_fav(a, b):
    return bool(one("SELECT 1 FROM fav WHERE user_id=? AND target_id=?", a, b))


def mutual(a, b):
    return is_fav(a, b) and is_fav(b, a)


async def send_to(uid, message):
    for ws in tuple(connections.get(uid, ())):
        try:
            await ws.send_json(message)
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass


def allowed(key, maximum, window):
    timestamps = hits[key]
    t = time.monotonic() * 1000
    while timestamps and timestamps[0] <= t - window:
        timestamps.popleft()
    if len(timestamps) >= maximum:
        return False
    timestamps.append(t)
    return True


def route(
    method,
    path,
    auth=False,
    optional=False,
    role=None,
    admin=False,
    need_role=False,
    rate=None,
    big=False,
):
    def decorate(fn):
        routes[method, path] = (fn, auth, optional, role, admin, need_role, rate, big)
        return fn

    return decorate


@route("GET", "/config")
async def config(c):
    return dict(
        name="РукUP", subjects=R.SUBJECTS, ice=ICE, workMinutes=90, topupMax=10000
    )


@route("POST", "/register", rate=("register", 1000 if TEST else 20, 3600000))
async def register(c):
    login, name, password, password2 = [
        c.body.get(k) for k in ("login", "name", "password", "password2")
    ]
    if not R.valid_login(login):
        bad("Логин: 3–24 символа, латинские буквы, цифры, точка, дефис, подчёркивание")
    if not R.valid_name(name):
        bad("Имя: от 2 до 40 символов")
    if not R.valid_password(password):
        bad("Пароль: не короче 6 символов")
    if password != password2:
        bad("Пароли не совпадают")
    hashed = await asyncio.to_thread(hash_password, password)
    try:
        uid = run(
            "INSERT INTO users (login,name,pass,created) VALUES (?,?,?,?)",
            login,
            clean(name, 40),
            hashed,
            now(),
        ).lastrowid
    except sqlite3.IntegrityError:
        bad("Такой логин уже занят", 409)
    return dict(token=new_session(uid), user=self_view(get_user(uid)))


@route("POST", "/login", rate=("login", 1000 if TEST else 30, 600000))
async def login(c):
    name = clean(c.body.get("login"), 40)
    key = name.lower(), c.ip
    fails = login_fails[key]
    t = time.monotonic()
    while fails and fails[0] <= t - 600:
        fails.popleft()
    if len(fails) >= 8:
        bad("Слишком много неудачных попыток. Попробуйте через 10 минут", 429)
    user = one("SELECT * FROM users WHERE login=?", name)
    ok = await asyncio.to_thread(
        check_password,
        c.body.get("password", ""),
        user["pass"] if user else "scrypt$" + "00" * 16 + "$" + "00" * 64,
    )
    if not user or not ok:
        fails.append(t)
        bad("Неверный логин или пароль", 401)
    if user["blocked"]:
        bad("Аккаунт заблокирован администратором", 403)
    login_fails.pop(key, None)
    return dict(token=new_session(user["id"]), user=self_view(user))


@route("POST", "/logout", auth=True)
async def logout(c):
    run("DELETE FROM sessions WHERE token=?", sha(c.token))
    return {"ok": True}


@route("GET", "/me", auth=True)
async def me(c):
    return {"user": self_view(c.user)}


def chosen_subjects(value):
    return (
        list(dict.fromkeys(x for x in value if isinstance(x, str) and x in R.SUBJECTS))
        if isinstance(value, list)
        else []
    )


@route("POST", "/role", auth=True)
async def set_role(c):
    if c.user["role"]:
        bad("Роль уже выбрана", 409)
    role = c.body.get("role")
    uid = c.uid
    if role == "student":
        grade = integer(c.body.get("grade"))
        if grade not in range(7, 12):
            bad("Выберите класс с 7 по 11")
        with tx():
            run(
                "UPDATE users SET role='student',grade=?,grade_at=?,balance=? WHERE id=?",
                grade,
                now(),
                R.START_BALANCE,
                uid,
            )
            run(
                "INSERT INTO txs (user_id,amount,kind,note,ts) VALUES (?,?,'start','Стартовый баланс',?)",
                uid,
                R.START_BALANCE,
                now(),
            )
    elif role == "tutor":
        subjects = chosen_subjects(c.body.get("subjects"))
        if not subjects:
            bad("Отметьте хотя бы один предмет")
        run(
            "UPDATE users SET role='tutor',subjects=? WHERE id=?",
            json.dumps(subjects),
            uid,
        )
    else:
        bad("Выберите роль")
    return {"user": self_view(get_user(uid))}


@route("POST", "/password", auth=True, rate=("password", 10, 600000))
async def password(c):
    if not await asyncio.to_thread(
        check_password, c.body.get("old", ""), c.user["pass"]
    ):
        bad("Текущий пароль неверный", 403)
    if not R.valid_password(c.body.get("password")):
        bad("Пароль: не короче 6 символов")
    hashed = await asyncio.to_thread(hash_password, c.body["password"])
    run("UPDATE users SET pass=? WHERE id=?", hashed, c.uid)
    run("DELETE FROM sessions WHERE user_id=? AND token<>?", c.uid, sha(c.token))
    return {"ok": True}


@route("POST", "/profile", auth=True, need_role=True)
async def update_profile(c):
    about = clean(c.body.get("about"), 200)
    name = c.body.get("name")
    if "name" in c.body and not R.valid_name(name):
        bad("Имя: от 2 до 40 символов")
    if c.user["role"] == "tutor":
        subjects = chosen_subjects(c.body.get("subjects"))
        if not subjects:
            bad("Отметьте хотя бы один предмет")
        price = max(
            0,
            min(tutor_stats(c.uid)["ceiling"], R.rounded(number(c.body.get("price")))),
        )
        run(
            "UPDATE users SET about=?,subjects=?,price=? WHERE id=?",
            about,
            json.dumps(subjects),
            price,
            c.uid,
        )
    else:
        goal = c.body.get("goal")
        run(
            "UPDATE users SET about=?,goal=? WHERE id=?",
            about,
            goal if goal in ("", "ОГЭ", "ЕГЭ", "Олимпиады", "Учёба") else "",
            c.uid,
        )
    if name is not None:
        run("UPDATE users SET name=? WHERE id=?", clean(name, 40), c.uid)
    push_presence()
    return {"user": self_view(get_user(c.uid))}


def tutor_sort(user):
    return (
        user["rating"] is None,
        -(user["rating"] or 0),
        -user["lessons"],
        user["name"],
    )


def mark_fav(user, viewer):
    user["fav"] = is_fav(viewer, user["id"])
    user["mutual"] = user["fav"] and is_fav(user["id"], viewer)
    return user


@route("GET", "/users", optional=True, rate=("users", 240, 60000))
async def users(c):
    q = clean(c.query.get("q"), 40).lower()
    result = [
        card(u)
        for u in all_rows("SELECT * FROM users WHERE role IS NOT NULL AND blocked=0")
        if q in u["name"].lower()
    ]
    if c.user:
        result = [mark_fav(u, c.uid) for u in result]
    return dict(
        users=sorted(
            result, key=lambda u: (not u["admin"], not u["online"], u["name"])
        )[:500],
        online=len(connections),
    )


@route("GET", "/tutors", optional=True, rate=("tutors", 240, 60000))
async def tutors(c):
    subject = c.query.get("subject")
    result = [
        card(u)
        for u in all_rows("SELECT * FROM users WHERE role='tutor' AND blocked=0")
        if u["id"] in connections and (not subject or subject in subjects_of(u))
    ]
    if c.user:
        result = [mark_fav(u, c.uid) for u in result]
    return {"tutors": sorted(result, key=tutor_sort)}


@route("GET", "/leaders", rate=("leaders", 120, 60000))
async def leaders(c):
    subject = c.query.get("subject")
    tutors = [
        card(u)
        for u in all_rows("SELECT * FROM users WHERE role='tutor' AND blocked=0")
        if not subject or subject in subjects_of(u)
    ]
    students = [
        card(u)
        for u in all_rows("SELECT * FROM users WHERE role='student' AND blocked=0")
    ]
    students = [u for u in students if u["rating"] is not None]
    return {
        "tutors": sorted(tutors, key=tutor_sort)[:100],
        "students": sorted(
            students, key=lambda u: (-u["rating"], -u["lessons"], u["name"])
        )[:100],
    }


@route("POST", "/favorite", auth=True, need_role=True)
async def favorite(c):
    target = get_user(c.body.get("id"))
    if target["id"] == c.uid:
        bad("Нельзя добавить себя")
    on = bool(c.body.get("on"))
    if on:
        run("INSERT OR IGNORE INTO fav VALUES (?,?)", c.uid, target["id"])
    else:
        run("DELETE FROM fav WHERE user_id=? AND target_id=?", c.uid, target["id"])
    m = mutual(c.uid, target["id"])
    await send_to(
        target["id"],
        dict(t="fav", **{"from": c.uid}, name=c.user["name"], on=on, mutual=m),
    )
    return dict(fav=on, mutual=m)


@route("GET", "/friends", auth=True, need_role=True)
async def friends(c):
    rows = all_rows(
        "SELECT u.* FROM fav f1 JOIN fav f2 ON f2.user_id=f1.target_id AND f2.target_id=f1.user_id JOIN users u ON u.id=f1.target_id WHERE f1.user_id=? AND u.blocked=0",
        c.uid,
    )
    result = []
    for u in rows:
        last = one(
            "SELECT text,kind,ts,from_id FROM messages WHERE a=? AND b=? ORDER BY id DESC LIMIT 1",
            *sorted((c.uid, u["id"])),
        )
        result.append(dict(card(u), last=last))
    return dict(friends=sorted(result, key=lambda u: -(u["last"] or {}).get("ts", 0)))


def offer_view(o):
    return (
        {
            **{k: o[k] for k in ("id", "at", "minutes", "price", "subject", "status")},
            "tutorId": o["tutor_id"],
            "studentId": o["student_id"],
        }
        if o
        else {}
    )


def message_view(m):
    result = {**{k: m[k] for k in ("id", "kind", "text", "ts")}, "from": m["from_id"]}
    if m["kind"] == "offer" and m["ref"]:
        result["offer"] = offer_view(one("SELECT * FROM offers WHERE id=?", m["ref"]))
    return result


@route("GET", "/messages", auth=True, need_role=True)
async def messages(c):
    target = get_user(c.query.get("with"))
    if not mutual(c.uid, target["id"]):
        bad("Чат доступен после взаимного добавления в избранное", 403)
    rows = all_rows(
        "SELECT * FROM (SELECT * FROM messages WHERE a=? AND b=? ORDER BY id DESC LIMIT 200) ORDER BY id",
        *sorted((c.uid, target["id"])),
    )
    return {"messages": [message_view(m) for m in rows]}


@route("GET", "/profile", optional=True, rate=("profile", 240, 60000))
async def profile(c):
    u = get_user(c.query.get("id"))
    if u["blocked"]:
        bad("Пользователь не найден", 404)
    result = {"user": dict(card(u), created=u["created"])}
    if c.user:
        mark_fav(result["user"], c.uid)
    if (
        u["role"] == "student"
        and c.user
        and (
            c.uid == u["id"]
            or c.user["role"] == "tutor"
            or c.user["is_admin"]
            or mutual(c.uid, u["id"])
        )
    ):
        uid = u["id"]
        done = all_rows(
            "SELECT work_id,score,submitted FROM attempts WHERE user_id=? AND submitted IS NOT NULL ORDER BY submitted",
            uid,
        )
        tutor_works = all_rows(
            "SELECT t.title,t.grade,t.minutes,u.name tutor FROM tworks t JOIN users u ON u.id=t.tutor_id WHERE t.student_id=? AND t.status='graded' ORDER BY t.id",
            uid,
        )
        strong = defaultdict(list)
        works = []
        for d in done:
            w = WORK_BY_ID.get(d["work_id"], {})
            if w:
                strong[w["subject"]].append(d["score"])
            works.append(
                dict(
                    title=w.get("title", d["work_id"]),
                    subject=w.get("subject", ""),
                    score=d["score"],
                    ts=d["submitted"],
                )
            )
        lessons = student_stats(uid)["lessons"]
        badges = [
            label
            for condition, label in [
                (lessons >= 1, "Первое занятие"),
                (lessons >= 10, "10 занятий"),
                (len(done) >= 1, "Первая работа"),
                (len(done) >= 5, "5 работ"),
                (any(d["score"] >= 7 for d in done), "Максимум за работу"),
            ]
            if condition
        ]
        averages = {s: sum(v) / len(v) for s, v in strong.items()}
        result["portfolio"] = dict(
            works=works,
            tutorWorks=tutor_works,
            strong=sorted(
                [s for s, v in averages.items() if v >= 4], key=lambda s: -averages[s]
            ),
            badges=badges,
        )
    return result


def can_rate(lesson, user):
    if user["id"] == lesson["student_id"] and not lesson["s_rated"]:
        scale = R.tutor_scale(lesson["minutes"])
        previous = one(
            "SELECT weight FROM tutor_marks WHERE tutor_id=? AND student_id=?",
            lesson["tutor_id"],
            lesson["student_id"],
        )
        if (
            scale
            and not (lesson["kind"] == "lesson" and not lesson["counted"])
            and not (previous and previous["weight"] >= scale["weight"])
        ):
            return {"max": scale["max"]}
    if (
        user["id"] == lesson["tutor_id"]
        and not lesson["t_rated"]
        and lesson["kind"] == "lesson"
        and lesson["counted"]
    ):
        return {"max": 5}


@route("GET", "/history", auth=True, need_role=True)
async def history(c):
    col, other = (
        ("tutor_id", "student_id")
        if c.user["role"] == "tutor"
        else ("student_id", "tutor_id")
    )
    rows = all_rows(
        f"SELECT l.*,u.name peer FROM lessons l LEFT JOIN users u ON u.id=l.{other} WHERE l.{col}=? ORDER BY l.id DESC LIMIT 100",
        c.uid,
    )
    return {
        "lessons": [
            dict(
                {
                    k: l[k]
                    for k in ("id", "subject", "started", "minutes", "kind", "cost")
                },
                peer=l["peer"] or "Удалён",
                counted=bool(l["counted"]),
                canRate=can_rate(l, c.user),
            )
            for l in rows
        ]
    }


def add_tx(uid, amount, kind, note):
    run("UPDATE users SET balance=balance+? WHERE id=?", amount, uid)
    run(
        "INSERT INTO txs (user_id,amount,kind,note,ts) VALUES (?,?,?,?,?)",
        uid,
        amount,
        kind,
        note,
        now(),
    )


@route("GET", "/wallet", auth=True, need_role=True)
async def wallet(c):
    return dict(
        balance=get_user(c.uid)["balance"],
        txs=all_rows(
            "SELECT amount,kind,note,ts FROM txs WHERE user_id=? ORDER BY id DESC LIMIT 100",
            c.uid,
        ),
    )


@route("POST", "/wallet/topup", auth=True, role="student", rate=("topup", 30, 3600000))
async def topup(c):
    amount = R.rounded(number(c.body.get("amount")))
    if not 1 <= amount <= R.TOPUP_MAX:
        bad("Сумма от 1 до 10000 ₽")
    with tx():
        add_tx(c.uid, amount, "topup", "Пополнение (учебный кошелёк)")
    return {"balance": get_user(c.uid)["balance"]}


@route("POST", "/wallet/withdraw", auth=True, role="tutor")
async def withdraw(c):
    amount = R.rounded(number(c.body.get("amount")))
    if amount < 1:
        bad("Укажите сумму")
    with tx():
        if get_user(c.uid)["balance"] < amount:
            bad("Недостаточно средств")
        add_tx(c.uid, -amount, "withdraw", "Вывод (учебный кошелёк)")
    return {"balance": get_user(c.uid)["balance"]}


async def store_message(sender, target, kind, text, ref=None):
    a, b = sorted((sender, target))
    mid = run(
        "INSERT INTO messages (a,b,from_id,kind,text,ref,ts) VALUES (?,?,?,?,?,?,?)",
        a,
        b,
        sender,
        kind,
        text,
        ref,
        now(),
    ).lastrowid
    msg = message_view(one("SELECT * FROM messages WHERE id=?", mid))
    await send_to(target, {"t": "chat", "with": sender, "msg": msg})
    await send_to(sender, {"t": "chat", "with": target, "msg": msg})


@route("POST", "/offer", auth=True, role="tutor", rate=("offer", 60, 3600000))
async def offer(c):
    student = get_user(c.body.get("studentId"))
    if student["role"] != "student" or not mutual(c.uid, student["id"]):
        bad("Заявку можно отправить только ученику из взаимного избранного", 403)
    at = integer(c.body.get("at"))
    minutes = R.rounded(number(c.body.get("minutes")))
    if not now() - 60000 < at < now() + 60 * 86400000:
        bad("Укажите дату и время в будущем")
    if not 20 <= minutes <= 300:
        bad("Длительность от 20 минут до 5 часов")
    ceiling = tutor_stats(c.uid)["ceiling"]
    price = R.rounded(number(c.body.get("price")))
    if not 0 <= price <= ceiling:
        bad(f"Цена за час не выше {ceiling} ₽")
    subject = c.body.get("subject")
    if subject not in R.SUBJECTS:
        subject = (subjects_of(c.user) or [""])[0]
    oid = run(
        "INSERT INTO offers (tutor_id,student_id,at,minutes,price,subject,created) VALUES (?,?,?,?,?,?,?)",
        c.uid,
        student["id"],
        at,
        minutes,
        price,
        subject,
        now(),
    ).lastrowid
    await store_message(c.uid, student["id"], "offer", "Заявка на занятие", oid)
    return {"offer": offer_view(one("SELECT * FROM offers WHERE id=?", oid))}


@route("POST", "/offer/reply", auth=True, role="student")
async def offer_reply(c):
    o = one("SELECT * FROM offers WHERE id=?", integer(c.body.get("id")))
    if not o or o["student_id"] != c.uid:
        bad("Заявка не найдена", 404)
    if o["status"] != "open":
        bad("Заявка уже неактуальна", 409)
    if now() - o["created"] > 86400000:
        run("UPDATE offers SET status='expired' WHERE id=?", o["id"])
        bad("Заявка сгорела: на неё не ответили за 24 часа", 409)
    status = "accepted" if c.body.get("accept") else "declined"
    run("UPDATE offers SET status=? WHERE id=?", status, o["id"])
    await store_message(
        c.uid,
        o["tutor_id"],
        "text",
        "Заявка принята" if status == "accepted" else "Заявка отклонена",
    )
    for uid in (c.uid, o["tutor_id"]):
        await send_to(uid, dict(t="offer", id=o["id"], status=status))
    return {"status": status}


async def sweep_offers():
    t = now()
    for o in all_rows(
        "SELECT * FROM offers WHERE status='open' AND created<?", t - 86400000
    ):
        run("UPDATE offers SET status='expired' WHERE id=?", o["id"])
        for uid in (o["tutor_id"], o["student_id"]):
            await send_to(uid, dict(t="offer", id=o["id"], status="expired"))
    for o in all_rows(
        "SELECT * FROM offers WHERE status='accepted' AND reminded=0 AND at<=? AND at>?",
        t + 600000,
        t - 60000,
    ):
        run("UPDATE offers SET reminded=1 WHERE id=?", o["id"])
        for uid, peer in (
            (o["tutor_id"], o["student_id"]),
            (o["student_id"], o["tutor_id"]),
        ):
            u = one("SELECT name FROM users WHERE id=?", peer)
            await send_to(
                uid, dict(t="remind", offer=offer_view(o), peer=u["name"] if u else "")
            )


def work_head(w):
    return dict(
        {k: w[k] for k in ("id", "grade", "subject", "title")},
        tasks=len(w["tasks"]),
        minutes=90,
        max=sum(t["pts"] for t in w["tasks"]),
    )


async def finish_attempt(a):
    w = WORK_BY_ID.get(a["work_id"])
    score, detail = (
        R.work_score(w["tasks"], safe_json(a["answers"], [])) if w else (0, [])
    )
    with tx():
        updated = run(
            "UPDATE attempts SET submitted=?,score=?,detail=? WHERE id=? AND submitted IS NULL",
            min(now(), a["deadline"]),
            score,
            json.dumps(detail),
            a["id"],
        )
        if updated.rowcount:
            run(
                "INSERT INTO student_records (student_id,kind,value,ref,ts) VALUES (?,'work',?,?,?)",
                a["user_id"],
                score,
                a["id"],
                now(),
            )
    if updated.rowcount:
        await send_to(
            a["user_id"], dict(t="work-done", workId=a["work_id"], score=score)
        )
    return one("SELECT * FROM attempts WHERE id=?", a["id"])


def attempt_view(a, w):
    done = a["submitted"] is not None
    detail = safe_json(a["detail"], [])
    tasks = []
    for i, t in enumerate(w["tasks"]):
        item = dict(q=t["q"], pts=t["pts"])
        if done:
            item.update(
                ok=bool(detail[i]), answer=str(t["a"]).split("|")[0], sol=t["sol"]
            )
        tasks.append(item)
    return dict(
        work=work_head(w),
        started=a["started"],
        deadline=a["deadline"],
        now=now(),
        submitted=a["submitted"],
        score=a["score"],
        answers=safe_json(a["answers"], []),
        tasks=tasks,
    )


@route("GET", "/works", auth=True, need_role=True)
async def works(c):
    if c.user["role"] != "student":
        return dict(
            works=[dict(work_head(w), state="view") for w in WORKS], viewer=True
        )
    grade = grade_of(c.user)
    if grade >= 12:
        return dict(works=[], graduate=True)
    mine = {
        a["work_id"]: a
        for a in all_rows("SELECT * FROM attempts WHERE user_id=?", c.uid)
    }
    result = []
    for w in WORKS:
        if w["grade"] != grade:
            continue
        a = mine.get(w["id"])
        if a and a["submitted"] is None and now() >= a["deadline"]:
            a = await finish_attempt(a)
        result.append(
            dict(
                work_head(w),
                state="new"
                if not a
                else "done"
                if a["submitted"] is not None
                else "going",
                score=a["score"] if a else None,
                deadline=a["deadline"] if a else None,
            )
        )
    return dict(grade=grade, works=result)


async def my_attempt(c, create=False):
    w = WORK_BY_ID.get(str(c.body.get("id", c.query.get("id"))))
    if not w:
        bad("Работа не найдена", 404)
    if c.user["role"] != "student":
        bad("Работы выполняют только ученики", 403)
    if w["grade"] != grade_of(c.user):
        bad("Эта работа для другого класса", 403)
    a = one("SELECT * FROM attempts WHERE user_id=? AND work_id=?", c.uid, w["id"])
    if not a and create:
        t = now()
        run(
            "INSERT OR IGNORE INTO attempts (user_id,work_id,started,deadline) VALUES (?,?,?,?)",
            c.uid,
            w["id"],
            t,
            t + 90 * 60000,
        )
        a = one("SELECT * FROM attempts WHERE user_id=? AND work_id=?", c.uid, w["id"])
    if not a:
        bad("Работа ещё не начата", 409)
    if a["submitted"] is None and now() >= a["deadline"]:
        a = await finish_attempt(a)
    return a, w


@route("POST", "/work/start", auth=True, need_role=True)
async def start_work(c):
    return attempt_view(*(await my_attempt(c, True)))


@route("GET", "/work", auth=True, need_role=True)
async def get_work(c):
    return attempt_view(*(await my_attempt(c)))


def answers_for(c, w):
    answers = c.body.get("answers")
    return (
        [clean(x, 100) for x in answers[: len(w["tasks"])]]
        if isinstance(answers, list)
        else []
    )


@route("POST", "/work/save", auth=True, need_role=True, rate=("wsave", 600, 60000))
async def save_work(c):
    a, w = await my_attempt(c)
    if a["submitted"] is not None:
        return attempt_view(a, w)
    run(
        "UPDATE attempts SET answers=? WHERE id=?",
        json.dumps(answers_for(c, w)),
        a["id"],
    )
    return dict(saved=True, now=now(), deadline=a["deadline"])


@route("POST", "/work/submit", auth=True, need_role=True)
async def submit_work(c):
    a, w = await my_attempt(c)
    if a["submitted"] is None:
        if isinstance(c.body.get("answers"), list):
            run(
                "UPDATE attempts SET answers=? WHERE id=?",
                json.dumps(answers_for(c, w)),
                a["id"],
            )
        a = await finish_attempt(one("SELECT * FROM attempts WHERE id=?", a["id"]))
    return attempt_view(a, w)


def twork_view(t, me):
    tutor = one("SELECT name FROM users WHERE id=?", t["tutor_id"])
    student = one("SELECT name FROM users WHERE id=?", t["student_id"])
    result = dict(
        {
            k: t[k]
            for k in (
                "id",
                "title",
                "minutes",
                "status",
                "started",
                "deadline",
                "grade",
                "created",
            )
        },
        now=now(),
        tutor=tutor["name"] if tutor else "Удалён",
        student=student["name"] if student else "Удалён",
        studentId=t["student_id"],
    )
    if me == t["tutor_id"] or t["status"] != "assigned":
        result["body"] = t["body"]
    if t["status"] in ("submitted", "graded") or me == t["student_id"]:
        result.update(answer=t["answer"], attach=t["attach"])
    return result


async def close_twork(t):
    run("UPDATE tworks SET status='submitted' WHERE id=? AND status='started'", t["id"])
    for uid in (t["tutor_id"], t["student_id"]):
        await send_to(uid, dict(t="twork", id=t["id"]))


@route("GET", "/tworks", auth=True, need_role=True)
async def tworks(c):
    col = "tutor_id" if c.user["role"] == "tutor" else "student_id"
    rows = all_rows(f"SELECT * FROM tworks WHERE {col}=? ORDER BY id DESC", c.uid)
    for t in rows:
        if t["status"] == "started" and now() >= t["deadline"]:
            await close_twork(t)
            t["status"] = "submitted"
    return {"works": [twork_view(t, c.uid) for t in rows]}


@route("POST", "/twork/create", auth=True, role="tutor", rate=("twork", 30, 3600000))
async def create_twork(c):
    st = get_user(c.body.get("studentId"))
    if st["role"] != "student" or not mutual(c.uid, st["id"]):
        bad("Работу можно создать только для ученика из взаимного избранного", 403)
    if one("SELECT COUNT(*) n FROM tworks WHERE student_id=?", st["id"])["n"] >= 5:
        bad("У ученика уже 5 работ от репетиторов — это максимум", 409)
    title = clean(c.body.get("title"), 80)
    body = clean(c.body.get("body"), 8000)
    minutes = R.rounded(number(c.body.get("minutes")))
    if len(title) < 2 or len(body) < 5:
        bad("Заполните название и задания")
    if not 20 <= minutes <= 300:
        bad("Время на работу: от 20 минут до 5 часов")
    tid = run(
        "INSERT INTO tworks (tutor_id,student_id,title,body,minutes,created) VALUES (?,?,?,?,?,?)",
        c.uid,
        st["id"],
        title,
        body,
        minutes,
        now(),
    ).lastrowid
    await send_to(
        st["id"], {"t": "twork", "id": tid, "title": title, "from": c.user["name"]}
    )
    return {"id": tid}


def tw_of(c, role):
    t = one("SELECT * FROM tworks WHERE id=?", integer(c.body.get("id")))
    if not t or t[role] != c.uid:
        bad("Работа не найдена", 404)
    return t


@route("POST", "/twork/start", auth=True, role="student")
async def start_twork(c):
    t = tw_of(c, "student_id")
    if t["status"] == "assigned":
        start = now()
        run(
            "UPDATE tworks SET status='started',started=?,deadline=? WHERE id=?",
            start,
            start + t["minutes"] * 60000,
            t["id"],
        )
    return {"work": twork_view(one("SELECT * FROM tworks WHERE id=?", t["id"]), c.uid)}


@route("POST", "/twork/submit", auth=True, role="student", big=True)
async def submit_twork(c):
    t = tw_of(c, "student_id")
    if t["status"] != "started":
        bad("Работа не начата или уже сдана", 409)
    attach = str(c.body.get("attach") or "")
    if attach and (
        len(attach) > 2800000
        or not re.fullmatch(
            r"data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+", attach
        )
    ):
        bad("Вложение: картинка PNG, JPEG или WebP до 2 МБ")
    late = now() > t["deadline"] + 15000
    run(
        "UPDATE tworks SET status='submitted',answer=?,attach=? WHERE id=?",
        t["answer"] if late else clean(c.body.get("answer"), 20000),
        t["attach"] if late else attach,
        t["id"],
    )
    await send_to(
        t["tutor_id"],
        {
            "t": "twork",
            "id": t["id"],
            "title": t["title"],
            "from": c.user["name"],
            "submitted": True,
        },
    )
    return dict(ok=True, late=late)


@route("POST", "/twork/draft", auth=True, role="student", rate=("twdraft", 600, 60000))
async def draft_twork(c):
    t = tw_of(c, "student_id")
    if t["status"] == "started" and now() <= t["deadline"]:
        run(
            "UPDATE tworks SET answer=? WHERE id=?",
            clean(c.body.get("answer"), 20000),
            t["id"],
        )
    return {"ok": True}


@route("POST", "/twork/grade", auth=True, role="tutor")
async def grade_twork(c):
    t = tw_of(c, "tutor_id")
    if t["status"] == "started" and now() >= t["deadline"]:
        await close_twork(t)
        t["status"] = "submitted"
    if t["status"] != "submitted":
        bad("Работа ещё не сдана или уже оценена", 409)
    g = integer(c.body.get("grade"))
    if not 1 <= g <= 5:
        bad("Оценка от 1 до 5")
    run("UPDATE tworks SET status='graded',grade=? WHERE id=?", g, t["id"])
    await send_to(
        t["student_id"], dict(t="twork", id=t["id"], title=t["title"], graded=g)
    )
    return {"ok": True}


@route("POST", "/rate", auth=True, need_role=True)
async def rate(c):
    l = one("SELECT * FROM lessons WHERE id=?", integer(c.body.get("lessonId")))
    if not l or c.uid not in (l["tutor_id"], l["student_id"]):
        bad("Занятие не найдено", 404)
    can = can_rate(l, c.user)
    if not can:
        bad("Это занятие оценить нельзя", 409)
    score = integer(c.body.get("score"))
    if not 1 <= score <= can["max"]:
        bad(f"Оценка от 1 до {can['max']}")
    with tx():
        if c.uid == l["student_id"]:
            sc = R.tutor_scale(l["minutes"])
            run(
                "INSERT INTO tutor_marks VALUES (?,?,?,?,?) ON CONFLICT (tutor_id,student_id) DO UPDATE SET score10=excluded.score10,weight=excluded.weight,ts=excluded.ts",
                l["tutor_id"],
                l["student_id"],
                score / sc["max"] * 10,
                sc["weight"],
                now(),
            )
            run("UPDATE lessons SET s_rated=1 WHERE id=?", l["id"])
        else:
            run(
                "INSERT INTO student_records (student_id,kind,value,ref,ts) VALUES (?,'lesson',?,?,?)",
                l["student_id"],
                score,
                l["id"],
                now(),
            )
            run("UPDATE lessons SET t_rated=1 WHERE id=?", l["id"])
    push_presence()
    return {"ok": True}


@route("GET", "/frame-check", auth=True, rate=("frame", 60, 60000))
async def frame_check(c):
    from frame_check import check_embeddable

    return await asyncio.to_thread(check_embeddable, clean(c.query.get("url"), 500))


@route("GET", "/admin/users", auth=True, admin=True)
async def admin_users(c):
    return {
        "users": [
            dict(
                card(u),
                login=u["login"],
                blocked=bool(u["blocked"]),
                balance=u["balance"],
                created=u["created"],
            )
            for u in all_rows("SELECT * FROM users ORDER BY id")
        ]
    }


async def kick(uid):
    run("DELETE FROM sessions WHERE user_id=?", uid)
    for ws in tuple(connections.get(uid, ())):
        await ws.close(code=4001, reason="blocked")


@route("POST", "/admin/user", auth=True, admin=True)
async def admin_user(c):
    u = get_user(c.body.get("id"))
    uid = u["id"]
    if u["is_admin"]:
        bad("Админов менять нельзя", 403)
    action = c.body.get("action")
    if action == "grade":
        g = integer(c.body.get("value"))
        if u["role"] != "student" or not 7 <= g <= 12:
            bad("Класс 7–11 или 12 (выпускник), только для учеников")
        run("UPDATE users SET grade=?,grade_at=? WHERE id=?", g, now(), uid)
    elif action == "resetpw":
        password = secrets.token_urlsafe(9)
        hashed = await asyncio.to_thread(hash_password, password)
        run("UPDATE users SET pass=? WHERE id=?", hashed, uid)
        await kick(uid)
        return dict(ok=True, password=password)
    elif action in ("block", "unblock"):
        run("UPDATE users SET blocked=? WHERE id=?", int(action == "block"), uid)
        if action == "block":
            await kick(uid)
    elif action == "delete":
        await kick(uid)
        with tx():
            run("DELETE FROM users WHERE id=?", uid)
            run("DELETE FROM messages WHERE a=? OR b=?", uid, uid)
        push_presence()
    else:
        bad("Неизвестное действие")
    return {"ok": True}


@route("GET", "/admin/source", auth=True, admin=True)
async def admin_source(c):
    files = sorted(
        p.relative_to(ROOT).as_posix()
        for p in ROOT.iterdir()
        if p.is_file() and p.suffix in (".py", ".md", ".sql", ".json", ".txt", ".yaml")
    )
    files += sorted(
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "public").rglob("*")
        if p.is_file() and p.suffix in (".html", ".css", ".js", ".svg")
    )
    file = c.query.get("file")
    if not file:
        return {"files": files}
    if file not in files:
        bad("Файл не найден", 404)
    return dict(file=file, text=(ROOT / file).read_text(encoding="utf-8-sig")[:400000])


def free_tutors(subject):
    count = 0
    for uid in connections:
        if uid in calls:
            continue
        u = one("SELECT * FROM users WHERE id=? AND blocked=0", uid)
        if u and u["role"] == "tutor" and subject in subjects_of(u):
            count += 1
    return count


async def broadcast_state():
    global presence_task
    await asyncio.sleep(0.15)
    presence_task = None
    all_hands = [
        dict(h, id=uid)
        for uid, h in hands.items()
        if uid in connections and uid not in calls
    ]
    for uid in list(connections):
        u = one("SELECT * FROM users WHERE id=? AND blocked=0", uid)
        if not u:
            continue
        msg = dict(t="state", online=len(connections))
        if u["role"] == "student":
            h = hands.get(uid)
            msg["hand"] = (
                dict(
                    h,
                    hands=sum(x["subject"] == h["subject"] for x in all_hands),
                    tutors=free_tutors(h["subject"]),
                )
                if h
                else None
            )
        elif u["role"] == "tutor":
            selected = R.pick_hands(
                [h for h in all_hands if h["subject"] in subjects_of(u)], uid
            )
            result = []
            for h in selected:
                student = one("SELECT * FROM users WHERE id=?", h["id"])
                if student:
                    info = card(student)
                    result.append(
                        {
                            **h,
                            **{
                                k: info[k]
                                for k in ("name", "gradeLabel", "rating", "lessons")
                            },
                        }
                    )
            msg["hands"] = result
        await send_to(uid, msg)


def push_presence():
    global presence_task
    if not presence_task or presence_task.done():
        presence_task = asyncio.create_task(broadcast_state())


async def clear_invite(student, reason, notify=True):
    inv = invites.pop(student, None)
    if not inv:
        return
    if inv["timer"] is not asyncio.current_task():
        inv["timer"].cancel()
    if notify:
        await send_to(inv["from"], dict(t="invite-result", ok=False, reason=reason))
        await send_to(inv["to"], {"t": "invite-cancel"})


async def expire_invite(student):
    await asyncio.sleep(60)
    await clear_invite(student, "Нет ответа за 60 секунд")


async def invite(me, m):
    target = one("SELECT * FROM users WHERE id=? AND blocked=0", integer(m.get("to")))
    uid = me["id"]

    async def fail(reason):
        await send_to(uid, dict(t="invite-result", ok=False, reason=reason))

    if not target:
        return await fail("Пользователь не найден")
    other = target["id"]
    if uid in calls:
        return await fail("Вы уже на занятии")
    if other not in connections:
        return await fail("Собеседник не в сети")
    if other in calls:
        return await fail("Собеседник сейчас на другом занятии")
    offer = None
    if m.get("offerId"):
        offer = one("SELECT * FROM offers WHERE id=?", integer(m.get("offerId")))
        if (
            not offer
            or offer["status"] != "accepted"
            or set((uid, other)) != set((offer["tutor_id"], offer["student_id"]))
        ):
            return await fail("Заявка не найдена или не принята")
        tutor, student, subject = (
            offer["tutor_id"],
            offer["student_id"],
            offer["subject"],
        )
    else:
        if me["role"] != "tutor" or target["role"] != "student":
            return await fail("Начать занятие может только репетитор")
        h = hands.get(other)
        if not h:
            return await fail("Ученик уже опустил руку")
        if h["subject"] not in subjects_of(me):
            return await fail("Это не ваш предмет")
        tutor, student, subject = uid, other, h["subject"]
    if student in invites:
        return await fail("Ученика уже приглашает другой репетитор")
    inv = {
        "from": uid,
        "to": other,
        "tutor": tutor,
        "student": student,
        "subject": subject,
        "offerId": offer["id"] if offer else None,
        "comment": clean(m.get("comment"), 200),
    }
    inv["timer"] = asyncio.create_task(expire_invite(student))
    invites[student] = inv
    await send_to(
        other,
        {
            "t": "invite",
            "from": card(me),
            "subject": subject,
            "comment": inv["comment"],
            "offer": offer_view(offer) if offer else None,
            "ms": 60000,
        },
    )
    await send_to(uid, dict(t="invite-sent", to=other, name=target["name"]))


async def invite_reply(me, m):
    uid = me["id"]
    inv = next((v for v in invites.values() if v["to"] == uid), None)
    if not inv:
        return
    student = inv["student"]
    if not m.get("accept"):
        return await clear_invite(student, "Приглашение отклонено")
    await clear_invite(student, "", False)
    if inv["tutor"] in calls or student in calls or inv["from"] not in connections:
        await send_to(uid, {"t": "invite-cancel"})
        await send_to(
            inv["from"],
            dict(t="invite-result", ok=False, reason="Занятие не удалось начать"),
        )
        return
    await start_call(inv)


async def start_call(inv):
    tutor, student = get_user(inv["tutor"]), get_user(inv["student"])
    stats = tutor_stats(tutor["id"])
    offer = (
        one("SELECT * FROM offers WHERE id=?", inv["offerId"])
        if inv["offerId"]
        else None
    )
    price = (
        0
        if stats["free"]
        else min(stats["ceiling"], offer["price"] if offer else tutor["price"])
    )
    call = dict(
        id=secrets.token_hex(8),
        tutor=tutor["id"],
        student=student["id"],
        subject=inv["subject"],
        started=now(),
        price=price,
        offerId=inv["offerId"],
    )
    calls[tutor["id"]] = calls[student["id"]] = call
    hands.pop(student["id"], None)
    if offer:
        run("UPDATE offers SET status='done' WHERE id=?", offer["id"])
    base = dict(
        t="call-start",
        callId=call["id"],
        subject=call["subject"],
        price=price,
        free=stats["free"],
        started=call["started"],
        ice=ICE,
    )
    for uid, polite in ((inv["from"], False), (inv["to"], True)):
        await send_to(
            uid,
            dict(
                base, peer=card(student if uid == tutor["id"] else tutor), polite=polite
            ),
        )
    push_presence()


async def finish_call(call, reason):
    tutor, student = call["tutor"], call["student"]
    if calls.get(tutor) is not call:
        return
    ended = now()
    minutes = max(0, (ended - call["started"]) // 60000)
    kind = R.call_kind(minutes)
    lid = None
    cost = 0
    counted = False
    if kind != "short":
        with tx():
            if kind == "lesson":
                counted = (
                    one(
                        "SELECT COUNT(*) n FROM lessons WHERE tutor_id=? AND student_id=? AND counted=1 AND ended>?",
                        tutor,
                        student,
                        ended - 86400000,
                    )["n"]
                    < 4
                )
            price, _, _ = R.lesson_cost(minutes, call["price"])
            balance = one("SELECT balance FROM users WHERE id=?", student)
            cost = min(price, max(0, balance["balance"] if balance else 0))
            fee = R.rounded(cost * R.FEE)
            if cost:
                add_tx(student, -cost, "lesson", f"Занятие {minutes} мин")
                add_tx(
                    tutor,
                    cost - fee,
                    "lesson",
                    f"Занятие {minutes} мин, комиссия {fee} ₽",
                )
            lid = run(
                "INSERT INTO lessons (tutor_id,student_id,subject,started,ended,minutes,kind,price,cost,fee,counted) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                tutor,
                student,
                call["subject"],
                call["started"],
                ended,
                minutes,
                kind,
                call["price"],
                cost,
                fee,
                int(counted),
            ).lastrowid
    calls.pop(tutor, None)
    calls.pop(student, None)
    lesson = one("SELECT * FROM lessons WHERE id=?", lid) if lid else None
    for uid, other in ((tutor, student), (student, tutor)):
        u = one("SELECT * FROM users WHERE id=?", uid)
        peer = one("SELECT name FROM users WHERE id=?", other)
        await send_to(
            uid,
            dict(
                t="call-end",
                reason=reason,
                summary=dict(
                    lessonId=lid,
                    minutes=minutes,
                    kind=kind,
                    cost=cost,
                    counted=counted,
                    rate=can_rate(lesson, u) if lesson and u else None,
                    peer=peer["name"] if peer else "",
                ),
            ),
        )
    push_presence()


async def on_message(u, m, ws):
    uid = u["id"]
    kind = m.get("t")
    if (
        kind == "hand"
        and u["role"] == "student"
        and uid not in calls
        and m.get("subject") in R.SUBJECTS
    ):
        hands[uid] = dict(
            subject=m["subject"], topic=clean(m.get("topic"), 120), since=now()
        )
        push_presence()
    elif kind == "unhand":
        hands.pop(uid, None)
        await clear_invite(uid, "Ученик опустил руку")
        push_presence()
    elif kind == "invite":
        await invite(u, m)
    elif kind == "invite-reply":
        await invite_reply(u, m)
    elif kind == "invite-cancel":
        for student, inv in list(invites.items()):
            if inv["from"] == uid:
                await clear_invite(student, "", False)
                await send_to(inv["to"], {"t": "invite-cancel"})
    elif kind == "hangup" and uid in calls:
        await finish_call(calls[uid], "Занятие завершено")
    elif kind == "chat":
        text = clean(m.get("text"), 2000)
        target = integer(m.get("to"))
        if text and mutual(uid, target):
            await store_message(uid, target, "text", text)
    elif kind in ("rtc", "callmsg", "board", "code") and uid in calls:
        call = calls[uid]
        other = call["student"] if call["tutor"] == uid else call["tutor"]
        await send_to(other, {"t": kind, "data": m.get("data"), "from": uid})
    elif kind == "ping":
        await ws.send_json({"t": "pong"})


async def sweep():
    for a in all_rows(
        "SELECT * FROM attempts WHERE submitted IS NULL AND deadline<=?", now()
    ):
        await finish_attempt(a)
    for t in all_rows(
        "SELECT * FROM tworks WHERE status='started' AND deadline<=?", now()
    ):
        await close_twork(t)
    await sweep_offers()


async def background():
    while True:
        await asyncio.sleep(20)
        await sweep()
        run("DELETE FROM sessions WHERE created<?", now() - 30 * 86400000)
        for key, times in list(hits.items()):
            if not times or time.monotonic() * 1000 - times[-1] > 3600000:
                hits.pop(key, None)


@asynccontextmanager
async def lifespan(app):
    seed_admins()
    task = asyncio.create_task(background())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.update(SECURITY)
    return response


if TEST:

    @route("POST", "/test/shift")
    async def test_shift(c):
        global shift
        shift += integer(c.body.get("ms"))
        await sweep()
        return dict(now=now())


@app.api_route("/api/{path:path}", methods=["GET", "POST"])
async def api(path: str, request: Request):
    try:
        entry = routes.get((request.method, "/" + path))
        if not entry:
            bad("Не найдено", 404)
        fn, auth, optional, role, admin, need_role, rate, big = entry
        ip = request.client.host if request.client else ""
        if rate and not allowed((rate[0], ip), rate[1], rate[2]):
            bad("Слишком много запросов, попробуйте позже", 429)
        body = {}
        if request.method == "POST":
            limit = 3200000 if big else 100000
            chunks = bytearray()
            async for chunk in request.stream():
                chunks.extend(chunk)
                if len(chunks) > limit:
                    bad("Слишком большой запрос", 413)
            if chunks:
                try:
                    body = json.loads(chunks)
                except (ValueError, TypeError):
                    bad("Некорректный запрос")
                if not isinstance(body, dict):
                    bad("Некорректный запрос")
        token = (
            request.headers.get("authorization", "").removeprefix("Bearer ")
            if request.headers.get("authorization", "").startswith("Bearer ")
            else ""
        )
        u = lookup_session(token) if auth or optional else None
        if auth and not u:
            bad("Нужно войти", 401)
        if u and ((admin and not u["is_admin"]) or (role and u["role"] != role)):
            bad("Недоступно для вашей роли", 403)
        if u and need_role and not u["role"]:
            bad("Сначала выберите роль", 409)
        c = SimpleNamespace(
            user=u,
            uid=u["id"] if u else None,
            body=body,
            query=request.query_params,
            token=token,
            ip=ip,
        )
        return JSONResponse(await fn(c), headers={"Cache-Control": "no-store"})
    except ApiError as e:
        return JSONResponse(
            {"error": e.message},
            status_code=e.status,
            headers={"Cache-Control": "no-store"},
        )


@app.websocket("/ws")
async def websocket(ws: WebSocket):
    uid = None
    await ws.accept()
    try:
        first = await asyncio.wait_for(ws.receive_json(), 10)
        u = (
            lookup_session(first.get("token"))
            if isinstance(first, dict) and first.get("t") == "auth"
            else None
        )
        if not u:
            await ws.close(code=4001, reason="auth")
            return
        uid = u["id"]
        connections[uid].add(ws)
        await ws.send_json(dict(t="ready", inCall=uid in calls))
        push_presence()
        while True:
            raw = await ws.receive_text()
            if len(raw.encode()) > 256 * 1024 or not allowed(
                ("socket", id(ws)), 600, 10000
            ):
                await ws.close(code=4008, reason="flood")
                break
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            u = one("SELECT * FROM users WHERE id=? AND blocked=0", uid)
            if not u:
                await ws.close(code=4001, reason="blocked")
                break
            await on_message(u, m, ws)
    except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError, ValueError):
        pass
    finally:
        if uid is not None:
            connections[uid].discard(ws)
            if not connections[uid]:
                connections.pop(uid, None)
                if uid in calls:
                    await finish_call(calls[uid], "Собеседник вышел из сети")
                for student, inv in list(invites.items()):
                    if uid in (inv["from"], inv["to"]):
                        await clear_invite(student, "Собеседник вышел из сети")
            push_presence()


@app.api_route("/{path:path}", methods=["GET", "HEAD"])
async def static(path: str):
    if "\0" in path:
        return JSONResponse({"error": "Не найдено"}, 404)
    public = ROOT / "public"
    file = (public / (path or "index.html")).resolve()
    if not file.is_relative_to(public.resolve()) or not file.is_file():
        return JSONResponse({"error": "Не найдено"}, 404)
    return FileResponse(file, headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    import sys
    import uvicorn

    if "--reset-admins" in sys.argv:
        seed_admins(True)
    else:
        cert = ROOT / "certs" / "cert.pem"
        key = ROOT / "certs" / "key.pem"
        tls = (
            {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}
            if cert.is_file() and key.is_file()
            else {}
        )
        uvicorn.run(
            app,
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "3000")),
            **tls,
        )
