# -*- coding: utf-8 -*-
"""
Бот-квалификатор «Московские партнёры»
Стек: pyTelegramBotAPI (long polling) + SQLite
Версия 1.0 — соответствует сценарию scenariy_bota_kvalifikatora_MP.md
"""

import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta

import telebot
from telebot import types

# ============================================================
# НАСТРОЙКИ — заполнить перед запуском
# ============================================================

BOT_TOKEN = "8569197779:AAH2Lm_0YqgOKgDZcYX1MzE3Hul8vjRcfHI"
MANAGER_CHAT_ID = -5214252922          # id чата менеджеров (отриц. число для группы, узнать через @getmyid_bot)
ADMIN_IDS = [286122121]               # Telegram id тех, кому доступна /stats в личке с ботом, напр. [123456789]
CHANNEL_LINK = "https://t.me/bitkogan"          # ссылка на канал
LEADMAGNET_FILE = "leadmagnet.pdf"              # PDF чек-листа рядом с bot.py (или None)
PAY_LINK_MONTH = "https://ССЫЛКА_НА_ОПЛАТУ_МЕС"
PAY_LINK_YEAR = "https://ССЫЛКА_НА_ОПЛАТУ_ГОД"
DU_TERMS_LINK = "https://ССЫЛКА_НА_УСЛОВИЯ_ДУ"

# Плейсхолдеры продукта — заполнить реальными цифрами
DU_MIN = "3 млн ₽"
DU_MGMT_FEE = "2,5% годовых"
DU_SUCCESS_FEE = "20%"
CONSULT_PRICE = "50000 ₽"
PORTFOLIO_PRICE = "от 60000 ₽"
ADVISORY_PRICE = "от [___] ₽/мес"
SUB_MONTH = "[___] ₽/мес"
SUB_YEAR = "[___] ₽/год"

DISCLAIMER = (
    "\n\n_ООО «Московские партнёры», лицензия № 045-13636-001000 от 30 июня 2011 г.. Информация не является "
    "индивидуальной инвестиционной рекомендацией. Результаты инвестирования "
    "в прошлом не определяют доходов в будущем._"
)

# Для теста цепочек можно ускорить время: 1 = боевой режим, 60 = час превращается в минуту
TIME_SPEED = 60

DB_PATH = "mp_bot.sqlite3"
AUTO_BACKUP_HOURS = 24       # раз в сколько часов слать копию базы в чат менеджеров (0 = выключить)

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="Markdown")

# ============================================================
# БАЗА ДАННЫХ
# ============================================================

_db_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _db_lock, db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            first_name TEXT, username TEXT,
            utm_source TEXT DEFAULT '',
            utm_last TEXT DEFAULT '',
            goal INTEGER DEFAULT 0, capital INTEGER DEFAULT 0,
            exp INTEGER DEFAULT 0, fmt INTEGER DEFAULT 0,
            segment TEXT DEFAULT '', potential INTEGER DEFAULT 0,
            phone TEXT DEFAULT '', slot TEXT DEFAULT '',
            quiz_done INTEGER DEFAULT 0, quiz_step INTEGER DEFAULT 0,
            leadmagnet INTEGER DEFAULT 0,
            reactivations INTEGER DEFAULT 0,
            created_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, job TEXT, due_at TEXT, done INTEGER DEFAULT 0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS questions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, text TEXT, created_at TEXT)""")
        # миграция для базы, созданной прошлой версией
        cols = [r[1] for r in c.execute("PRAGMA table_info(users)")]
        if "utm_last" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN utm_last TEXT DEFAULT ''")
            c.execute("UPDATE users SET utm_last = utm_source")


def get_user(uid):
    with _db_lock, db() as c:
        row = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        return dict(row) if row else None


def upsert_user(uid, **kw):
    u = get_user(uid)
    with _db_lock, db() as c:
        if u is None:
            c.execute(
                "INSERT INTO users(user_id, created_at) VALUES(?,?)",
                (uid, datetime.now().isoformat()),
            )
        if kw:
            sets = ", ".join(f"{k}=?" for k in kw)
            c.execute(f"UPDATE users SET {sets} WHERE user_id=?", (*kw.values(), uid))


def touch(tg_user):
    """Дозаписывает имя/username из любого действия — не только из /start.
    Спасает профиль, если строка клиента создана нажатием кнопки."""
    if tg_user:
        upsert_user(tg_user.id,
                    first_name=tg_user.first_name or "",
                    username=tg_user.username or "")


def normalize_phone(text):
    """Возвращает телефон в международном формате или None, если это не номер.
    Срабатывает только если сообщение целиком похоже на номер (без слов)."""
    raw = (text or "").strip()
    if re.sub(r"[\d\s()+\-.]", "", raw):      # в сообщении есть буквы/слова
        return None
    digits = re.sub(r"[^\d]", "", raw)
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if len(digits) == 10 and digits[0] == "9":
        return "+7" + digits
    if 11 <= len(digits) <= 15:                 # международные: +375, +995, +7 и т.д.
        return "+" + digits
    return None


def schedule(uid, job, delay_hours):
    """Поставить отложенное действие. delay_hours — часы в боевом режиме."""
    due = datetime.now() + timedelta(hours=delay_hours / TIME_SPEED)
    with _db_lock, db() as c:
        c.execute(
            "INSERT INTO jobs(user_id, job, due_at) VALUES(?,?,?)",
            (uid, job, due.isoformat()),
        )


def cancel_jobs(uid, prefix):
    with _db_lock, db() as c:
        c.execute(
            "UPDATE jobs SET done=1 WHERE user_id=? AND job LIKE ? AND done=0",
            (uid, prefix + "%"),
        )


# ============================================================
# КЛАВИАТУРЫ
# ============================================================

def kb(rows):
    """rows: список списков (текст, callback_data)."""
    m = types.InlineKeyboardMarkup()
    for row in rows:
        m.row(*[types.InlineKeyboardButton(t, callback_data=d) for t, d in row])
    return m


def phone_kb():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    m.add(types.KeyboardButton("📞 Поделиться номером", request_contact=True))
    return m


GOAL_NAMES = {1: "сохранить капитал", 2: "приумножить", 3: "пассивный доход", 4: "второе мнение по портфелю"}
CAPITAL_NAMES = {1: "до 1 млн ₽", 2: "1–5 млн ₽", 3: "5–15 млн ₽", 4: "более 15 млн ₽"}
EXP_NAMES = {1: "начинающий", 2: "инвестирует сам", 3: "квалинвестор"}
FMT_NAMES = {1: "делегировать", 2: "сам + рекомендации", 3: "разобраться сам"}
SLOT_NAMES = {"today": "сегодня", "tom_am": "завтра до 14:00", "tom_pm": "завтра после 14:00"}

# ============================================================
# B0–B3: СТАРТ, ПРИВЕТСТВИЕ, ЛИД-МАГНИТ
# ============================================================

@bot.message_handler(commands=["start"])
def cmd_start(msg):
    uid = msg.from_user.id
    parts = msg.text.split(maxsplit=1)
    utm = parts[1].strip() if len(parts) > 1 else "direct"

    u = get_user(uid)
    upsert_user(uid, first_name=msg.from_user.first_name or "",
                username=msg.from_user.username or "")
    if u is None or not u["utm_source"]:
        upsert_user(uid, utm_source=utm, utm_last=utm)
    elif len(parts) > 1:                        # повторный заход с меткой
        upsert_user(uid, utm_last=utm)

    if u and u["segment"]:                      # повторный визит
        send_menu(uid)
        return

    bot.send_message(
        uid,
        "Здравствуйте! Это бот «Московских партнёров» — команды Евгения Когана.\n\n"
        "Помогу подобрать формат работы с капиталом: от подписки на аналитику "
        "до персонального управления. Это займёт меньше минуты — 4 коротких вопроса.\n\n"
        "А для начала — полезный материал в подарок.",
        reply_markup=kb([
            [("🎁 Забрать чек-лист", "leadmagnet")],
            [("Подобрать формат под мой капитал", "quiz_invite")],
            [("Просто посмотреть", "just_look")],
        ]),
    )


@bot.callback_query_handler(func=lambda c: c.data == "leadmagnet")
def cb_leadmagnet(call):
    uid = call.from_user.id
    touch(call.from_user)
    bot.answer_callback_query(call.id)
    upsert_user(uid, leadmagnet=1)
    text = ("Держите: *«7 вопросов, которые стоит задать управляющему, прежде чем "
            "доверить ему капитал»* — короткий чек-лист от нашей команды.\n\n"
            "Он помогает отличить профессиональное управление от красивой обёртки — "
            "независимо от того, с кем вы в итоге будете работать.")
    bot.send_message(uid, text)
    if LEADMAGNET_FILE:
        try:
            with open(LEADMAGNET_FILE, "rb") as f:
                bot.send_document(uid, f)
        except OSError:
            pass
    schedule(uid, "quiz_invite_after_lm", 0.01)   # ~30–60 сек


@bot.callback_query_handler(func=lambda c: c.data == "just_look")
def cb_just_look(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    upsert_user(uid, segment="D")
    bot.send_message(
        uid,
        f"Хорошо! Канал с ежедневной аналитикой: {CHANNEL_LINK}\n\n"
        "Если захотите подобрать продукт — команда /menu всегда здесь.",
    )
    start_nurture(uid, from_step=3)


def send_quiz_invite(uid):
    bot.send_message(
        uid,
        "Чтобы я предложил подходящий именно вам формат, ответьте на 4 вопроса. "
        "Никаких документов и обязательств — только кнопки.",
        reply_markup=kb([[("Поехали 🚀", "q_start")], [("Позже", "q_later")]]),
    )


@bot.callback_query_handler(func=lambda c: c.data == "quiz_invite")
def cb_quiz_invite(call):
    bot.answer_callback_query(call.id)
    send_quiz_invite(call.from_user.id)


@bot.callback_query_handler(func=lambda c: c.data == "q_later")
def cb_q_later(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    bot.send_message(uid, "Конечно. Напомню чуть позже — или начните сами: /menu")
    schedule(uid, "r1_remind", 1)          # R1: напоминание через час

# ============================================================
# B4–B7: КВИЗ
# ============================================================

def ask_q(uid, step):
    upsert_user(uid, quiz_step=step)
    if step == 1:
        bot.send_message(uid, "*1/4.* Какая задача для вас сейчас главная?", reply_markup=kb([
            [("Сохранить капитал", "q1:1")], [("Приумножить", "q1:2")],
            [("Пассивный доход", "q1:3")], [("Второе мнение по портфелю", "q1:4")]]))
    elif step == 2:
        bot.send_message(uid, "*2/4.* Какой объём средств вы рассматриваете для инвестирования?",
                         reply_markup=kb([
            [("До 1 млн ₽", "q2:1"), ("1–5 млн ₽", "q2:2")],
            [("5–15 млн ₽", "q2:3"), ("Более 15 млн ₽", "q2:4")]]))
    elif step == 3:
        bot.send_message(uid, "*3/4.* Как бы вы описали свой опыт на рынке?", reply_markup=kb([
            [("Только начинаю", "q3:1")],
            [("Инвестирую сам не первый год", "q3:2")],
            [("Есть статус квалинвестора", "q3:3")]]))
    elif step == 4:
        bot.send_message(uid, "*4/4.* Какой формат работы вам ближе?", reply_markup=kb([
            [("Хочу делегировать профессионалам", "q4:1")],
            [("Решаю сам, но нужны рекомендации", "q4:2")],
            [("Хочу разобраться самостоятельно", "q4:3")]]))


@bot.callback_query_handler(func=lambda c: c.data == "q_start")
def cb_q_start(call):
    bot.answer_callback_query(call.id)
    cancel_jobs(call.from_user.id, "r1")
    ask_q(call.from_user.id, 1)


@bot.callback_query_handler(func=lambda c: c.data.startswith(("q1:", "q2:", "q3:", "q4:")))
def cb_quiz_answer(call):
    uid = call.from_user.id
    touch(call.from_user)
    bot.answer_callback_query(call.id)
    q, val = call.data.split(":")
    val = int(val)
    field = {"q1": "goal", "q2": "capital", "q3": "exp", "q4": "fmt"}[q]
    upsert_user(uid, **{field: val})
    try:
        bot.edit_message_reply_markup(uid, call.message.message_id, reply_markup=None)
    except Exception:
        pass

    step = int(q[1])
    if step < 4:
        ask_q(uid, step + 1)
    else:
        upsert_user(uid, quiz_done=1)
        cancel_jobs(uid, "r1")
        run_scoring(uid)

# ============================================================
# B8: СКОРИНГ
# ============================================================

def run_scoring(uid):
    u = get_user(uid)
    cap, fmt, goal = u["capital"], u["fmt"], u["goal"]

    if cap >= 3 and fmt == 1:
        upsert_user(uid, segment="A")
        segment_a_offer(uid)
    elif cap >= 2 and fmt == 2:
        upsert_user(uid, segment="B")
        segment_b_offer(uid)
    elif cap >= 3 and fmt == 3:
        upsert_user(uid, segment="C", potential=1)   # капитал есть, хочет сам
        segment_c_offer(uid)
    elif cap == 2 and fmt == 1:
        upsert_user(uid, segment="B")
        segment_b_offer(uid)
    elif goal == 4 and cap >= 2:
        upsert_user(uid, segment="B")
        segment_b_offer(uid)
    else:
        upsert_user(uid, segment="C")
        segment_c_offer(uid)

# ============================================================
# B9: СЕГМЕНТ A — ДУ
# ============================================================

def segment_a_offer(uid):
    u = get_user(uid)
    goal_txt = GOAL_NAMES.get(u["goal"], "ваша цель")
    bot.send_message(
        uid,
        "Судя по вашим ответам, вам подойдёт *доверительное управление* — формат, "
        "при котором портфелем занимается команда управляющих «Московских партнёров» "
        "под руководством Евгения Когана.\n\n"
        "Как это устроено:\n"
        f"— персональная стратегия под вашу цель («{goal_txt}»);\n"
        f"— прозрачные комиссии: вознаграждение за управление {DU_MGMT_FEE} + "
        f"вознаграждение за результат {DU_SUCCESS_FEE} с прибыли сверх high water mark;\n"
        f"— порог входа — от {DU_MIN};\n"
        "— регулярная отчётность и личный менеджер.\n\n"
        "Предлагаю короткий звонок с менеджером — без обязательств: расскажет условия "
        "под ваш капитал и ответит на вопросы. Когда удобно?",
        reply_markup=kb([
            [("Сегодня", "slot:today")],
            [("Завтра, до 14:00", "slot:tom_am"), ("Завтра, после 14:00", "slot:tom_pm")],
            [("Сначала пришлите условия текстом", "a_terms")],
            [("Пока не готов", "a_later")],
        ]),
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("slot:"))
def cb_slot(call):
    uid = call.from_user.id
    touch(call.from_user)
    bot.answer_callback_query(call.id)
    slot = call.data.split(":")[1]
    upsert_user(uid, slot=SLOT_NAMES[slot])
    cancel_jobs(uid, "r2")
    cancel_jobs(uid, "r3")
    bot.send_message(
        uid,
        "Отлично. Оставьте номер — менеджер позвонит в выбранное время. "
        "Нажмите кнопку ниже, вводить ничего не нужно.",
        reply_markup=phone_kb(),
    )


@bot.callback_query_handler(func=lambda c: c.data == "a_terms")
def cb_a_terms(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    bot.send_message(uid, f"Условия доверительного управления: {DU_TERMS_LINK}" + DISCLAIMER)
    schedule(uid, "r2_case", 24)


@bot.callback_query_handler(func=lambda c: c.data == "a_later")
def cb_a_later(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    bot.send_message(uid, "Понимаю, решение не быстрое. Вернуться к разговору можно в любой момент: /menu")
    schedule(uid, "r2_case", 48)

# ============================================================
# B11: СЕГМЕНТ B — КОНСУЛЬТАЦИИ
# ============================================================

def segment_b_offer(uid):
    bot.send_message(
        uid,
        "Вам подойдёт формат, в котором решения остаются за вами, а экспертиза — за нами:\n\n"
        f"*Личная консультация* — 60 минут с экспертом команды: разбор вашего портфеля "
        f"и ситуации, ответы на вопросы. Стоимость: {CONSULT_PRICE}.\n\n"
        f"*Формирование портфеля* — соберём портфель под вашу цель и горизонт, "
        f"с обоснованием каждой позиции. Стоимость: {PORTFOLIO_PRICE}.\n\n"
        f"*Сопровождение* — регулярные рекомендации, сделки совершаете вы сами. {ADVISORY_PRICE}.\n\n"
        "С чего хотите начать?",
        reply_markup=kb([
            [("Записаться на консультацию", "b_pick:consult")],
            [("Хочу портфель", "b_pick:portfolio")],
            [("Подробнее о сопровождении", "b_advisory")],
            [("Пока подумаю", "b_later")],
        ]),
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("b_pick:"))
def cb_b_pick(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    product = "консультация" if call.data.endswith("consult") else "формирование портфеля"
    upsert_user(uid, slot=f"[{product}] ")
    bot.send_message(uid, "Когда удобно созвониться?", reply_markup=kb([
        [("Сегодня", "slot:today")],
        [("Завтра, до 14:00", "slot:tom_am"), ("Завтра, после 14:00", "slot:tom_pm")]]))


@bot.callback_query_handler(func=lambda c: c.data == "b_advisory")
def cb_b_advisory(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    bot.send_message(
        uid,
        "*Сопровождение* — это регулярные рекомендации по вашему портфелю: что купить, "
        "что продать, когда ребалансировать. Сделки совершаете вы сами на своём счёте, "
        "мы — рядом с экспертизой.\n\nГотовы обсудить детали с менеджером?",
        reply_markup=kb([
            [("Да, записаться", "b_pick:consult")],
            [("Пока подумаю", "b_later")]]),
    )


@bot.callback_query_handler(func=lambda c: c.data == "b_later")
def cb_b_later(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    bot.send_message(uid, "Хорошо, без спешки. Если появятся вопросы — /menu.")
    schedule(uid, "r3_review", 72)

# ============================================================
# B12: СЕГМЕНТ C — ПОДПИСКА
# ============================================================

def segment_c_offer(uid):
    bot.send_message(
        uid,
        "Оптимальный старт для вас — *подписка на закрытую аналитику* «Московских партнёров»:\n\n"
        "— инвестиционные идеи по рынкам РФ и США с обоснованием;\n"
        "— модельные портфели и их регулярный разбор;\n"
        "— макрообзоры Евгения Когана и команды;\n"
        "— ответы аналитиков на вопросы подписчиков.\n\n"
        f"Тарифы: {SUB_MONTH} или {SUB_YEAR}.",
        reply_markup=kb([
            [("Оформить на месяц", "c_pay:m"), ("Оформить на год", "c_pay:y")],
            [("Что внутри? Покажите пример", "c_demo")],
            [("Пока подумаю", "c_later")],
        ]),
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("c_pay:"))
def cb_c_pay(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    link = PAY_LINK_YEAR if call.data.endswith("y") else PAY_LINK_MONTH
    bot.send_message(uid, f"Оплата по ссылке: {link}\n\nПосле оплаты доступ придёт автоматически."
                     + DISCLAIMER)
    schedule(uid, "r4_payremind", 24)


@bot.callback_query_handler(func=lambda c: c.data == "c_demo")
def cb_c_demo(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    bot.send_message(
        uid,
        "Пример закрытого материала: [ссылка на демо-обзор]\n"
        "И пример разбора модельного портфеля: [ссылка]\n\nОформляем?",
        reply_markup=kb([
            [("Оформить на месяц", "c_pay:m"), ("Оформить на год", "c_pay:y")],
            [("Пока подумаю", "c_later")]]),
    )


@bot.callback_query_handler(func=lambda c: c.data == "c_later")
def cb_c_later(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    bot.send_message(uid, "Хорошо! Тогда буду изредка присылать полезные материалы — без навязчивости.")
    start_nurture(uid, from_step=3)

# ============================================================
# ТЕЛЕФОН (контакт) → КАРТОЧКА МЕНЕДЖЕРУ
# ============================================================

@bot.message_handler(content_types=["contact"])
def on_contact(msg):
    uid = msg.from_user.id
    touch(msg.from_user)
    phone = msg.contact.phone_number if msg.contact else ""
    upsert_user(uid, phone=phone)
    cancel_jobs(uid, "r2")
    cancel_jobs(uid, "r3")
    u = get_user(uid)
    bot.send_message(
        uid,
        f"Спасибо! Менеджер свяжется с вами {u['slot'] or 'в ближайшее время'}. "
        "Если появятся вопросы раньше — просто напишите их здесь." + DISCLAIMER,
        reply_markup=types.ReplyKeyboardRemove(),
    )
    notify_managers(uid)


def notify_managers(uid, note=""):
    if not MANAGER_CHAT_ID:
        return
    u = get_user(uid)
    card = (
        f"🔥 *Новый лид — сегмент {u['segment']}*"
        + (" (потенциал ДУ)" if u["potential"] else "") + "\n"
        f"Имя: {u['first_name']} @{u['username'] or '—'}\n"
        f"Цель: {GOAL_NAMES.get(u['goal'], '—')} · Капитал: {CAPITAL_NAMES.get(u['capital'], '—')}\n"
        f"Опыт: {EXP_NAMES.get(u['exp'], '—')} · Формат: {FMT_NAMES.get(u['fmt'], '—')}\n"
        f"Телефон: {u['phone'] or '—'} · Слот: {u['slot'] or '—'}\n"
        f"Источник: {u['utm_source'] or '—'}"
        + (f" → {u['utm_last']}" if u["utm_last"] and u["utm_last"] != u["utm_source"] else "")
        + f" · Лид-магнит: {'да' if u['leadmagnet'] else 'нет'}"
    )
    if note:
        card += f"\n{note}"
    try:
        bot.send_message(MANAGER_CHAT_ID, card)
    except Exception:
        pass

# ============================================================
# B13: ПРОГРЕВ D (14 дней)
# ============================================================

NURTURE = {
    1:  (0,    "Раз пока просто присматриваетесь — правильно. Выбор, кому доверить деньги, "
               "не терпит спешки.\n\nБлижайшие две недели буду изредка присылать материалы, "
               "которые помогают принять решение спокойно и без давления. Первый — уже завтра. "
               f"А пока — канал с ежедневной аналитикой: {CHANNEL_LINK}"),
    3:  (48,   "Кейс из практики: как команда действовала в портфелях во время рыночной "
               "коррекции — [ссылка на пост]."),
    5:  (96,   "Что такое high water mark и почему это защита клиента, а не управляющего — "
               "[ссылка на пост]."),
    8:  (168,  "Как проходит наш инвесткомитет — кружок управляющего: [ссылка на пост]."),
    11: (240,  "«Почему не сделать всё самому по вашей же аналитике» — честный ответ: "
               "[ссылка на пост]."),
    14: (312,  "Две недели пролетели. Если ситуация с капиталом стала понятнее — можем "
               "за минуту подобрать формат. Если нет — просто оставайтесь в канале, "
               "это тоже нормальный выбор."),
}


def start_nurture(uid, from_step=1):
    cancel_jobs(uid, "d")
    base_offset = NURTURE[from_step][0]
    for step, (offset, _text) in NURTURE.items():
        if step >= from_step:
            schedule(uid, f"d{step}", max(offset - base_offset, 0.01))


def nurture_kb(step):
    if step == 3:
        return kb([[("Обсудить с менеджером", "slot:today")]])
    if step in (5, 11):
        return kb([[("Подобрать формат под мой капитал", "q_start")]])
    if step == 14:
        return kb([[("Подобрать формат", "q_start")], [("Остаться читателем", "d_stay")]])
    return None


@bot.callback_query_handler(func=lambda c: c.data == "d_stay")
def cb_d_stay(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    bot.send_message(uid, f"Договорились! До встречи в канале: {CHANNEL_LINK}")

# ============================================================
# S1–S2: МЕНЮ И СВОБОДНЫЙ ТЕКСТ
# ============================================================

def send_menu(uid):
    bot.send_message(uid, "Чем могу помочь?", reply_markup=kb([
        [("Подобрать формат (квиз)", "q_start")],
        [("Условия ДУ", "menu_du")],
        [("Консультации", "menu_consult")],
        [("Подписка на аналитику", "menu_sub")],
        [("Задать вопрос", "menu_ask")],
    ]))


@bot.message_handler(commands=["menu"])
def cmd_menu(msg):
    send_menu(msg.from_user.id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("menu_"))
def cb_menu(call):
    uid = call.from_user.id
    bot.answer_callback_query(call.id)
    action = call.data.split("_", 1)[1]
    if action == "du":
        segment_a_offer(uid)
    elif action == "consult":
        segment_b_offer(uid)
    elif action == "sub":
        segment_c_offer(uid)
    elif action == "ask":
        bot.send_message(uid, "Напишите вопрос одним сообщением — передам команде.")


@bot.message_handler(commands=["backup"])
def cmd_backup(msg):
    if msg.chat.id != MANAGER_CHAT_ID and msg.from_user.id not in ADMIN_IDS:
        return
    try:
        with open(DB_PATH, "rb") as f:
            bot.send_document(msg.chat.id, f,
                              caption=f"База лидов на {datetime.now():%d.%m.%Y %H:%M}")
    except OSError:
        bot.send_message(msg.chat.id, "База пока пуста — файл не создан.")


def stats_text(field):
    title = "последнему касанию" if field == "utm_last" else "первому касанию"
    with _db_lock, db() as c:
        rows = c.execute(f"""
            SELECT {field} AS src,
                   COUNT(*) AS total,
                   SUM(quiz_done) AS quiz,
                   SUM(CASE WHEN segment='A' THEN 1 ELSE 0 END) AS seg_a,
                   SUM(CASE WHEN phone!='' THEN 1 ELSE 0 END) AS phones
            FROM users
            GROUP BY {field} ORDER BY total DESC LIMIT 25
        """).fetchall()
    lines = [f"*Воронка по {title}*",
             "`метка                | зашли| квиз|сег.A| тел.`"]
    for r in rows:
        lines.append(f"`{(r['src'] or '—')[:20]:<20} | {r['total']:>4} | "
                     f"{r['quiz'] or 0:>3} | {r['seg_a'] or 0:>3} | {r['phones'] or 0:>3}`")
    return "\n".join(lines)


def stats_kb():
    return kb([[("По первому касанию", "stats:utm_source"),
                ("По последнему", "stats:utm_last")]])


def stats_allowed(chat_id, user_id):
    return chat_id == MANAGER_CHAT_ID or user_id in ADMIN_IDS


@bot.message_handler(commands=["stats", "stats_last"])
def cmd_stats(msg):
    if not stats_allowed(msg.chat.id, msg.from_user.id):
        return
    field = "utm_last" if "last" in msg.text.lower() else "utm_source"
    bot.send_message(msg.chat.id, stats_text(field), reply_markup=stats_kb())


@bot.callback_query_handler(func=lambda c: c.data.startswith("stats:"))
def cb_stats(call):
    if not stats_allowed(call.message.chat.id, call.from_user.id):
        bot.answer_callback_query(call.id)
        return
    field = call.data.split(":")[1]
    bot.answer_callback_query(call.id)
    try:
        bot.edit_message_text(stats_text(field), call.message.chat.id,
                              call.message.message_id, reply_markup=stats_kb())
    except Exception:
        pass


@bot.message_handler(content_types=["text"])
def on_free_text(msg):
    uid = msg.from_user.id
    if msg.chat.id != uid:          # групповые чаты (включая чат менеджеров) — не обрабатываем
        return
    touch(msg.from_user)
    if msg.text.startswith("/"):
        return
    phone = normalize_phone(msg.text)
    if phone:                       # клиент прислал номер текстом, а не кнопкой
        upsert_user(uid, phone=phone)
        cancel_jobs(uid, "r2")
        cancel_jobs(uid, "r3")
        u = get_user(uid)
        bot.send_message(
            uid,
            f"Записал номер {phone}. Менеджер свяжется с вами "
            f"{u['slot'] or 'в ближайшее время'}." + DISCLAIMER,
            reply_markup=types.ReplyKeyboardRemove(),
        )
        notify_managers(uid)
        return
    with _db_lock, db() as c:
        c.execute("INSERT INTO questions(user_id, text, created_at) VALUES(?,?,?)",
                  (uid, msg.text, datetime.now().isoformat()))
    bot.send_message(uid, "Спасибо, передал вопрос команде — ответим здесь в рабочее время "
                          "(пн–пт, 10:00–19:00 мск).")
    notify_managers(uid, note=f"💬 Вопрос: {msg.text[:300]}")

# ============================================================
# ПЛАНИРОВЩИК: R1–R4 и цепочка D
# ============================================================

def execute_job(uid, job):
    u = get_user(uid)
    if not u:
        return

    if job == "quiz_invite_after_lm":
        send_quiz_invite(uid)

    elif job == "r1_remind" and not u["quiz_done"]:
        bot.send_message(uid, "Остались 3–4 коротких вопроса — закончим подбор?",
                         reply_markup=kb([[("Продолжить", "q_start")]]))
        schedule(uid, "r1_to_d", 24)

    elif job == "r1_to_d" and not u["quiz_done"]:
        upsert_user(uid, segment="D")
        start_nurture(uid, from_step=1)

    elif job == "r2_case" and not u["phone"] and u["reactivations"] < 2:
        upsert_user(uid, reactivations=u["reactivations"] + 1)
        bot.send_message(
            uid,
            "Кейс из практики управления: [ссылка на пост].\n\n"
            "Готов согласовать удобное время звонка с менеджером — когда удобно?",
            reply_markup=kb([[("Сегодня", "slot:today")],
                             [("Завтра", "slot:tom_am")],
                             [("Не сейчас", "d_stay")]]))
        schedule(uid, "r2_objection", 120)

    elif job == "r2_objection" and not u["phone"] and u["reactivations"] < 2:
        upsert_user(uid, reactivations=u["reactivations"] + 1)
        bot.send_message(uid, "«Что будет с моими деньгами, если что-то случится с компанией?» — "
                              "разобрали честно: [ссылка на пост].")

    elif job == "r3_review" and not u["phone"] and u["reactivations"] < 2:
        upsert_user(uid, reactivations=u["reactivations"] + 1)
        bot.send_message(
            uid,
            "Отзыв клиента о консультации (с его согласия, без имён): [ссылка].\n\n"
            "Если готовы — запишу на удобное время.",
            reply_markup=kb([[("Записаться", "b_pick:consult")], [("Не сейчас", "d_stay")]]))

    elif job == "r4_payremind" and u["reactivations"] < 2:
        upsert_user(uid, reactivations=u["reactivations"] + 1)
        bot.send_message(uid, f"Не получилось с оплатой? Помочь? И напомню: в годовом тарифе "
                              f"({SUB_YEAR}) выгода заметнее.",
                         reply_markup=kb([[("Оформить на год", "c_pay:y")],
                                          [("Оформить на месяц", "c_pay:m")]]))

    elif job.startswith("d") and job[1:].isdigit():
        step = int(job[1:])
        if u["phone"]:          # уже квалифицирован — прогрев не нужен
            return
        text = NURTURE[step][1]
        bot.send_message(uid, text, reply_markup=nurture_kb(step))


def scheduler_loop():
    last_backup = 0.0
    while True:
        try:
            # автобэкап базы в чат менеджеров раз в AUTO_BACKUP_HOURS
            if MANAGER_CHAT_ID and AUTO_BACKUP_HOURS and \
                    time.time() - last_backup > AUTO_BACKUP_HOURS * 3600:
                last_backup = time.time()
                try:
                    with open(DB_PATH, "rb") as f:
                        bot.send_document(
                            MANAGER_CHAT_ID, f,
                            caption=f"🗄 Автобэкап базы лидов {datetime.now():%d.%m %H:%M}. "
                                    "Сохраните файл перед обновлением бота.")
                except OSError:
                    pass
            now = datetime.now().isoformat()
            with _db_lock, db() as c:
                rows = c.execute(
                    "SELECT id, user_id, job FROM jobs WHERE done=0 AND due_at<=?", (now,)
                ).fetchall()
                for r in rows:
                    c.execute("UPDATE jobs SET done=1 WHERE id=?", (r["id"],))
            for r in rows:
                try:
                    execute_job(r["user_id"], r["job"])
                except Exception as e:
                    print("job error:", e)
        except Exception as e:
            print("scheduler error:", e)
        time.sleep(30)

# ============================================================
# ЗАПУСК
# ============================================================

def setup_bot_commands():
    """Меню команд: клиенты видят только start/menu, чат менеджеров — служебные."""
    try:
        bot.set_my_commands([
            types.BotCommand("start", "Подобрать формат работы с капиталом"),
            types.BotCommand("menu", "Главное меню: ДУ, консультации, подписка"),
        ], scope=types.BotCommandScopeAllPrivateChats())
        if MANAGER_CHAT_ID:
            bot.set_my_commands([
                types.BotCommand("stats", "Воронка по источникам"),
                types.BotCommand("stats_last", "Воронка по последнему касанию"),
                types.BotCommand("backup", "Скачать базу лидов"),
            ], scope=types.BotCommandScopeChat(MANAGER_CHAT_ID))
    except Exception as e:
        print("commands setup failed:", e)


if __name__ == "__main__":
    init_db()
    setup_bot_commands()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    print("MP bot started")
    bot.infinity_polling(skip_pending=True, timeout=30)
