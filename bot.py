import asyncio
import html
import logging
import sqlite3
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    LinkPreviewOptions,
    ReplyParameters,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import api_token
from faq_data import FAQ_TREE, MEMOS
from staff_data import (
    ANSWER_TIMEOUT_SEC,
    INSTITUTES,
    OPERATORS,
    TAKE_TIMEOUT_SEC,
)

logging.basicConfig(level=logging.INFO)

bot = Bot(
    token=api_token.TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()

DB_NAME = 'students.db'
ADMIN_IDS = [871687294]

# Закреплять карточку ответственного в чате со студентом
PIN_CURATOR_CARD = True
# Канал совета старост (ссылка в карточке ответственного)
COUNCIL_URL = 'https://t.me/sovet_starost'
# Фото ответственных: файл <username>.jpg / .jpeg / .png в этой папке,
# например photos/Sovasya.jpg. Нет фото — карточка уходит текстом.
PHOTOS_DIR = Path(__file__).resolve().parent / 'photos'
_photo_file_ids: dict[str, str] = {}  # путь -> file_id Telegram, чтобы не загружать файл повторно
# Как часто проверять просроченные вопросы (сек)
EXPIRE_CHECK_INTERVAL = 30

# Роли в группе: ключ хранится в базе, значение — как показывать
ROLES = {
    'starosta': 'Староста',
    'zam': 'Заместитель старосты',
    'student': 'Студент',
}
ROLE_BUTTONS = {
    'starosta': '🎖 Староста',
    'zam': '🥈 Зам. старосты',
    'student': '🎓 Студент',
}

MSK = timezone(timedelta(hours=3))
SEP = '━━━━━━━━━━━━━━━━━━'


def now_ts() -> int:
    return int(time.time())


def fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, MSK).strftime('%d.%m %H:%M')


def is_operator(user_id: int) -> bool:
    return user_id in OPERATORS


def operator_name(op_id: int | None) -> str:
    if op_id is None:
        return '—'
    return OPERATORS.get(op_id, f'ID {op_id}')


# --- ИНСТИТУТЫ, ФАКУЛЬТЕТЫ, ОТВЕТСТВЕННЫЕ ---


def needs_faculty(inst: str) -> bool:
    return 'faculties' in INSTITUTES.get(inst, {})


def is_valid_faculty(inst: str | None, fac: str | None) -> bool:
    return (fac or '') in INSTITUTES.get(inst or '', {}).get('faculties', {})


def faculty_word(inst: str | None) -> str:
    """«факультет» или «отделение» (у ЭМИТ)."""
    return INSTITUTES.get(inst or '', {}).get('faculty_word', 'факультет')


def faculty_prompt(inst: str) -> str:
    hint = INSTITUTES[inst].get('faculty_hint')
    return f'Выберите {faculty_word(inst)}:' + (f'\n\n{hint}' if hint else '')


def get_curators(inst: str | None, fac: str | None) -> list | None:
    """Ответственные: у факультета (если заданы отдельно), иначе у института.
    None — если институт/факультет не выбран или устарел."""
    data = INSTITUTES.get(inst or '')
    if not data:
        return None
    if 'faculties' in data:
        fac_data = data['faculties'].get(fac or '')
        if not fac_data:
            return None
        return fac_data.get('curators') or data.get('curators')
    return data.get('curators')


def unit_title(inst: str | None, fac: str | None) -> str:
    data = INSTITUTES.get(inst or '', {})
    fac_data = data.get('faculties', {}).get(fac or '')
    if fac_data:
        return f"{inst} · {fac_data['title']}"
    return inst or '—'


def has_valid_unit(student: dict) -> bool:
    return get_curators(student.get('institute'), student.get('faculty')) is not None


def curator_card_text(inst: str, fac: str | None) -> str:
    curators = get_curators(inst, fac) or []
    many = len(curators) > 1
    council = f'<a href="{COUNCIL_URL}">Совета Старост</a>'
    head = (
        f'Ваши ответственные по институту от {council}'
        if many
        else f'Ваш ответственный по институту от {council}'
    )
    blocks = []
    for first, last, username, note in curators:
        name = f'{first} {last}' + (f' ({note})' if note else '')
        blocks.append(f'<b>{html.escape(name)}</b>\nTelegram: @{username}')
    return (
        f'👤 <b>{head}:</b>\n'
        f'<i>{html.escape(unit_title(inst, fac))}</i>\n\n'
        + '\n\n'.join(blocks)
        + '\n\n'
        'Если вы не нашли ответ в FAQ, быстрее всего ваш вопрос поможет решить '
        'ответственный за ваш институт! Напишите напрямую.\n\n'
        'Если решить вопрос вместе не получится — вы всегда можете оставить '
        'официальное обращение через нашего бота.'
    )


# --- БАЗА ДАННЫХ SQLITE ---


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> list[str]:
    existing = [row[1] for row in conn.execute(f'PRAGMA table_info({table})').fetchall()]
    added = []
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {ddl}')
            added.append(name)
    return added


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS students (
                user_id INTEGER PRIMARY KEY,
                level TEXT,
                institute TEXT,
                course TEXT,
                program TEXT,
                group_code TEXT,
                fio TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                topic TEXT,
                question TEXT,
                rating INTEGER,
                rating_reason TEXT
            )
        """)
        # Сообщения с карточкой вопроса у каждого оператора (чтобы удалять/обновлять)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ticket_messages (
                ticket_id INTEGER,
                operator_id INTEGER,
                message_id INTEGER,
                PRIMARY KEY (ticket_id, operator_id)
            )
        """)
        # file_id уже загруженных в Telegram файлов (памятки) — чтобы не грузить их повторно
        conn.execute("""
            CREATE TABLE IF NOT EXISTS file_cache (
                path TEXT PRIMARY KEY,
                stamp TEXT,
                file_id TEXT
            )
        """)
        # Журнал действий операторов: take / answer / release / expire / answered
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ticket_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER,
                operator_id INTEGER,
                event TEXT,
                ts INTEGER
            )
        """)

        # Автоматические миграции для базы от предыдущих версий
        _add_columns(conn, 'students', {
            'faculty': 'TEXT',
            'curator_msg_id': 'INTEGER',
            'role': 'TEXT',   # starosta / zam / student
        })
        added = _add_columns(conn, 'tickets', {
            'topic': 'TEXT DEFAULT ""',
            'status': "TEXT DEFAULT 'new'",
            'username': 'TEXT',
            'assigned_to': 'INTEGER',
            'deadline': 'INTEGER',
            'answered_by': 'INTEGER',
            'answered_at': 'INTEGER',
            'answer_text': 'TEXT',
            'created_at': 'INTEGER',
            'faq_ref': 'TEXT',   # вопрос из FAQ, после которого студент написал оператору
            'question_msg_id': 'INTEGER',   # сообщение студента с вопросом — ответ придёт reply на него
        })
        if 'status' in added:
            # Старые обращения не возвращаем в очередь: на них отвечали по старой схеме
            conn.execute("UPDATE tickets SET status = 'legacy'")


def get_student(user_id: int) -> dict | None:
    with db() as conn:
        row = conn.execute(
            'SELECT * FROM students WHERE user_id = ?', (user_id,)
        ).fetchone()
        return dict(row) if row else None


def save_student(user_id: int, data: dict):
    with db() as conn:
        conn.execute(
            """
            INSERT INTO students (user_id, level, institute, faculty, course, program, group_code, role, fio)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                level=excluded.level,
                institute=excluded.institute,
                faculty=excluded.faculty,
                course=excluded.course,
                program=excluded.program,
                group_code=excluded.group_code,
                role=excluded.role,
                fio=excluded.fio
            """,
            (
                user_id,
                data['level'],
                data['institute'],
                data.get('faculty'),
                data['course'],
                data['program'],
                data['group'],
                data.get('role'),
                data['fio'],
            ),
        )


def update_student_unit(user_id: int, inst: str, fac: str | None):
    with db() as conn:
        conn.execute(
            'UPDATE students SET institute = ?, faculty = ? WHERE user_id = ?',
            (inst, fac, user_id),
        )


def set_curator_msg(user_id: int, message_id: int):
    with db() as conn:
        conn.execute(
            'UPDATE students SET curator_msg_id = ? WHERE user_id = ?',
            (message_id, user_id),
        )


def create_ticket(
    user_id: int, username: str | None, topic: str, question: str,
    faq_ref: str | None = None, question_msg_id: int | None = None,
) -> int:
    with db() as conn:
        cursor = conn.execute(
            'INSERT INTO tickets (user_id, username, topic, question, faq_ref, question_msg_id, '
            "status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'new', ?)",
            (user_id, username, topic, question, faq_ref, question_msg_id, now_ts()),
        )
        return cursor.lastrowid


def get_ticket(ticket_id: int) -> dict | None:
    with db() as conn:
        row = conn.execute(
            'SELECT * FROM tickets WHERE ticket_id = ?', (ticket_id,)
        ).fetchone()
        return dict(row) if row else None


def save_rating(ticket_id: int, rating: int, reason: str = ''):
    if ticket_id > 0:
        with db() as conn:
            conn.execute(
                'UPDATE tickets SET rating = ?, rating_reason = ? WHERE ticket_id = ?',
                (rating, reason, ticket_id),
            )


def log_event(conn: sqlite3.Connection, ticket_id: int, op_id: int | None, event: str):
    conn.execute(
        'INSERT INTO ticket_events (ticket_id, operator_id, event, ts) VALUES (?, ?, ?, ?)',
        (ticket_id, op_id, event, now_ts()),
    )


# --- ЛОГИКА ОЧЕРЕДИ ВОПРОСОВ (только синхронные вызовы БД — гонок нет) ---

OPEN_STATUSES = ('new', 'legacy')          # вопрос свободен
HELD_STATUSES = ('in_work', 'answering')   # вопрос закреплён за оператором


def reserve_ticket(ticket_id: int, op_id: int, mode: str) -> tuple[str, dict | None]:
    """mode: 'take' (сутки) или 'answer' (час).
    Возвращает (результат, тикет): ok | own | already_own | busy | answered | not_found."""
    with db() as conn:
        row = conn.execute('SELECT * FROM tickets WHERE ticket_id = ?', (ticket_id,)).fetchone()
        if not row:
            return 'not_found', None
        t = dict(row)

        if t['status'] in OPEN_STATUSES:
            timeout = TAKE_TIMEOUT_SEC if mode == 'take' else ANSWER_TIMEOUT_SEC
            status = 'in_work' if mode == 'take' else 'answering'
            deadline = now_ts() + timeout
            cur = conn.execute(
                'UPDATE tickets SET status = ?, assigned_to = ?, deadline = ? '
                'WHERE ticket_id = ? AND status IN (?, ?)',
                (status, op_id, deadline, ticket_id, *OPEN_STATUSES),
            )
            if cur.rowcount == 0:
                return 'busy', t
            log_event(conn, ticket_id, op_id, mode)
            t.update(status=status, assigned_to=op_id, deadline=deadline)
            return 'ok', t

        if t['status'] in HELD_STATUSES and t['assigned_to'] == op_id:
            # Свой вопрос: «Ответить» просто открывает ввод ответа, срок не меняется
            return ('already_own' if mode == 'take' else 'own'), t

        if t['status'] in HELD_STATUSES:
            return 'busy', t
        return 'answered', t


def release_ticket(ticket_id: int, op_id: int, event: str = 'release') -> bool:
    with db() as conn:
        cur = conn.execute(
            "UPDATE tickets SET status = 'new', assigned_to = NULL, deadline = NULL "
            'WHERE ticket_id = ? AND assigned_to = ? AND status IN (?, ?)',
            (ticket_id, op_id, *HELD_STATUSES),
        )
        if cur.rowcount:
            log_event(conn, ticket_id, op_id, event)
        return bool(cur.rowcount)


def lock_for_answer(ticket_id: int, op_id: int) -> tuple[str, dict | None]:
    """Перед отправкой ответа: свой вопрос или свободный (если время вышло,
    но никто не успел взять — ответ всё равно принимаем)."""
    with db() as conn:
        row = conn.execute('SELECT * FROM tickets WHERE ticket_id = ?', (ticket_id,)).fetchone()
        if not row:
            return 'not_found', None
        t = dict(row)
        if t['status'] in HELD_STATUSES and t['assigned_to'] == op_id:
            return 'ok', t
        if t['status'] in OPEN_STATUSES:
            conn.execute(
                "UPDATE tickets SET status = 'answering', assigned_to = ?, deadline = ? "
                'WHERE ticket_id = ?',
                (op_id, now_ts() + ANSWER_TIMEOUT_SEC, ticket_id),
            )
            return 'ok', t
        if t['status'] in HELD_STATUSES:
            return 'busy', t
        return 'answered', t


def finish_ticket(ticket_id: int, op_id: int, answer: str, status: str = 'answered'):
    with db() as conn:
        conn.execute(
            'UPDATE tickets SET status = ?, answered_by = ?, answered_at = ?, '
            'answer_text = ?, assigned_to = NULL, deadline = NULL WHERE ticket_id = ?',
            (status, op_id, now_ts(), answer, ticket_id),
        )
        log_event(conn, ticket_id, op_id, status)


def get_ticket_messages(ticket_id: int) -> dict[int, int]:
    with db() as conn:
        rows = conn.execute(
            'SELECT operator_id, message_id FROM ticket_messages WHERE ticket_id = ?',
            (ticket_id,),
        ).fetchall()
        return {r['operator_id']: r['message_id'] for r in rows}


def set_ticket_message(ticket_id: int, op_id: int, message_id: int):
    with db() as conn:
        conn.execute(
            'INSERT OR REPLACE INTO ticket_messages (ticket_id, operator_id, message_id) '
            'VALUES (?, ?, ?)',
            (ticket_id, op_id, message_id),
        )


def drop_ticket_message(ticket_id: int, op_id: int):
    with db() as conn:
        conn.execute(
            'DELETE FROM ticket_messages WHERE ticket_id = ? AND operator_id = ?',
            (ticket_id, op_id),
        )


# --- СОСТОЯНИЯ FSM ---


class ProfileForm(StatesGroup):
    level = State()
    institute = State()
    faculty = State()
    course = State()
    program = State()
    group = State()
    role = State()
    fio = State()


class UnitForm(StatesGroup):
    """Уточнение данных для студентов, заполнивших анкету в старой версии бота."""
    institute = State()
    faculty = State()
    role = State()


class EditForm(StatesGroup):
    """Изменение данных анкеты из раздела «Мои данные»."""
    level = State()
    institute = State()
    faculty = State()
    course = State()
    role = State()
    text_value = State()   # программа / группа / ФИО


class OperatorForm(StatesGroup):
    choosing_topic = State()
    writing_question = State()


class IdeaForm(StatesGroup):
    writing_idea = State()


class FeedbackForm(StatesGroup):
    choosing_type = State()
    rate_nav = State()
    rate_missing = State()
    suggest_faq = State()
    report_bug = State()


class AdminReply(StatesGroup):
    waiting_for_answer = State()


class RatingForm(StatesGroup):
    waiting_for_reason = State()


# --- КЛАВИАТУРЫ ---


def get_main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text='🔍 Найти свой вопрос', callback_data='menu:faq'
                )
            ],
            [
                InlineKeyboardButton(
                    text='👤 Ответственный',
                    callback_data='menu:curator',
                ),
                InlineKeyboardButton(
                    text='📝 Мои данные',
                    callback_data='menu:profile',
                )
            ],
            [
                InlineKeyboardButton(
                    text='✍️ Задать вопрос оператору',
                    callback_data='menu:operator',
                )
            ],
            [
                InlineKeyboardButton(
                    text='💡 Предложить идею для академии',
                    callback_data='menu:idea',
                )
            ],
            [
                InlineKeyboardButton(
                    text='⚙️ Обратная связь по боту',
                    callback_data='menu:feedback',
                )
            ],
        ]
    )


def back_kb(target: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text='⬅️ Назад', callback_data=f'back:{target}')]
        ]
    )


def get_rating_kb(context_id: int = 0, label: str = 'Сценарий') -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f'{i} ⭐',
                    callback_data=f'rate:{context_id}:{i}:{label[:20]}',
                )
                for i in range(1, 6)
            ],
            [
                InlineKeyboardButton(
                    text='🏠 В главное меню', callback_data='back:main_menu'
                )
            ],
        ]
    )


def get_level_kb(back: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for lvl in ['Бакалавриат', 'Магистратура', 'Специалитет']:
        builder.button(text=lvl, callback_data=f'lvl:{lvl}')
    builder.adjust(1)
    if back:
        builder.row(InlineKeyboardButton(text='⬅️ Назад', callback_data=f'back:{back}'))
    return builder.as_markup()


def get_institutes_kb(back: str | None = 'prof_level') -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for inst in INSTITUTES:
        builder.button(text=inst, callback_data=f'inst:{inst}')
    builder.adjust(2)
    if back:
        builder.row(InlineKeyboardButton(text='⬅️ Назад', callback_data=f'back:{back}'))
    return builder.as_markup()


def get_roles_kb(back: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for role_id, label in ROLE_BUTTONS.items():
        builder.button(text=label, callback_data=f'role:{role_id}')
    builder.adjust(1)
    if back:
        builder.row(InlineKeyboardButton(text='⬅️ Назад', callback_data=f'back:{back}'))
    return builder.as_markup()


def get_faculties_kb(inst: str, back: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for fac_id, fac_data in INSTITUTES[inst]['faculties'].items():
        builder.button(
            text=fac_data.get('button') or fac_data['title'], callback_data=f'fac:{fac_id}'
        )
    builder.adjust(1)
    builder.row(InlineKeyboardButton(text='⬅️ Назад', callback_data=f'back:{back}'))
    return builder.as_markup()


def get_course_kb(back: str = 'prof_inst') -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for c in range(1, 6):
        builder.button(text=str(c), callback_data=f'course:{c}')
    builder.adjust(5)
    builder.row(InlineKeyboardButton(text='⬅️ Назад', callback_data=f'back:{back}'))
    return builder.as_markup()


# --- ОБЩИЙ СТАРТ И НАВИГАЦИЯ "НАЗАД" ---


@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    student = get_student(message.from_user.id)

    if not student:
        await state.set_state(ProfileForm.level)
        await message.answer(
            '👋 Здравствуйте! Это <b>«Прямая связь»</b> — единая точка входа для вопросов студентов.\n\n'
            'Для начала работы заполните актуальную анкету.\n'
            '<b>Шаг 1 из 8.</b> Выберите уровень обучения:',
            reply_markup=get_level_kb(),
        )
        return

    # Разбиваем ФИО по пробелам: [0] — Фамилия, [1] — Имя
    parts = student['fio'].split()
    first_name = parts[1] if len(parts) >= 2 else parts[0]

    if not has_valid_unit(student):
        # Анкета заполнена в старой версии бота — уточняем институт/факультет
        await state.set_state(UnitForm.institute)
        await message.answer(
            f'👋 Рады видеть вас, <b>{html.escape(first_name)}</b>!\n\n'
            'Уточните, пожалуйста, ваш институт / факультет — '
            'подскажем, кто ваш ответственный:',
            reply_markup=get_institutes_kb(back=None),
        )
        return

    if not student.get('curator_msg_id'):
        await send_curator_card(message.from_user.id, student['institute'], student['faculty'])

    if student.get('role') not in ROLES:
        # Анкета заполнена до появления ролей — спрашиваем один раз
        await state.set_state(UnitForm.role)
        await message.answer(
            f'👋 Рады видеть вас, <b>{html.escape(first_name)}</b>!\n\n'
            'Уточните, пожалуйста, вашу роль в группе:',
            reply_markup=get_roles_kb(),
        )
        return

    await message.answer(
        f'👋 Рады видеть вас, <b>{html.escape(first_name)}</b>!\n'
        'Выберите нужный раздел в меню:',
        reply_markup=get_main_menu_kb(),
    )


@dp.callback_query(UnitForm.role, F.data.startswith('role:'))
async def unit_step_role(callback: types.CallbackQuery, state: FSMContext):
    role = callback.data.split(':', 1)[1]
    if role not in ROLES:
        return await callback.answer('Выберите роль из списка', show_alert=True)
    update_student_field(callback.from_user.id, 'role', role)
    await state.clear()
    await callback.answer('Сохранено')
    await callback.message.edit_text(
        f'✅ Роль сохранена: <b>{ROLES[role]}</b>\n\n'
        '🏠 <b>Главное меню</b>\nВыберите нужное действие:',
        reply_markup=get_main_menu_kb(),
    )


def curator_photos(inst: str, fac: str | None) -> list[Path]:
    photos = []
    for _, _, username, _ in get_curators(inst, fac) or []:
        for ext in ('jpg', 'jpeg', 'png', 'JPG', 'JPEG', 'PNG'):
            path = PHOTOS_DIR / f'{username}.{ext}'
            if path.is_file():
                photos.append(path)
                break
    return photos


def _photo_input(path: Path):
    return _photo_file_ids.get(str(path)) or FSInputFile(path)


def _remember_photo(path: Path, msg: types.Message):
    if msg.photo:
        _photo_file_ids[str(path)] = msg.photo[-1].file_id


async def send_curator_card(
    user_id: int, inst: str, fac: str | None, edit: types.Message | None = None
):
    """Карточка ответственного: отдельное сообщение, которое остаётся в чате (и закрепляется).
    edit — сообщение бота (например, меню), на месте которого показать карточку."""
    text = curator_card_text(inst, fac)
    photos = curator_photos(inst, fac)
    card = None

    if photos:
        # Сообщение с фото нельзя получить из текстового — старое убираем, шлём новое
        if edit:
            try:
                await edit.delete()
            except Exception:
                try:
                    await edit.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
        try:
            if len(photos) == 1:
                card = await bot.send_photo(user_id, _photo_input(photos[0]), caption=text)
                _remember_photo(photos[0], card)
            else:
                album = await bot.send_media_group(user_id, [
                    InputMediaPhoto(media=_photo_input(p), caption=text if i == 0 else None)
                    for i, p in enumerate(photos)
                ])
                for p, m in zip(photos, album):
                    _remember_photo(p, m)
                card = album[0]
        except Exception as e:
            logging.warning(f'Не удалось отправить фото ответственного, шлём текстом: {e}')
            card = None
    elif edit:
        try:
            card = await edit.edit_text(
                text, reply_markup=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except Exception:
            card = None

    if card is None or card is True:
        card = await bot.send_message(
            user_id, text, link_preview_options=LinkPreviewOptions(is_disabled=True)
        )

    if PIN_CURATOR_CARD:
        student = get_student(user_id)
        old_id = student.get('curator_msg_id') if student else None
        try:
            if old_id and old_id != card.message_id:
                await bot.unpin_chat_message(user_id, message_id=old_id)
            await bot.pin_chat_message(user_id, card.message_id, disable_notification=True)
        except Exception as e:
            logging.warning(f'Не удалось закрепить карточку ответственного: {e}')
    set_curator_msg(user_id, card.message_id)


@dp.callback_query(F.data == 'menu:curator')
async def show_my_curator(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    student = get_student(callback.from_user.id)
    if not student:
        await state.set_state(ProfileForm.level)
        return await callback.message.edit_text(
            '⚠️ Сначала необходимо заполнить анкету. Выберите уровень обучения:',
            reply_markup=get_level_kb(),
        )
    if not has_valid_unit(student):
        await state.set_state(UnitForm.institute)
        return await callback.message.edit_text(
            'Выберите ваш институт / факультет:',
            reply_markup=get_institutes_kb(back='main_menu'),
        )
    await send_curator_card(
        callback.from_user.id, student['institute'], student['faculty'], edit=callback.message
    )
    await callback.message.answer(
        '🏠 <b>Главное меню</b>\nВыберите нужное действие:',
        reply_markup=get_main_menu_kb(),
    )


# --- КОМАНДЫ (регистрируются до обработчиков состояний, чтобы не перехватывались) ---


@dp.message(Command('stats'))
async def cmd_stats(message: types.Message):
    if not (is_operator(message.from_user.id) or message.from_user.id in ADMIN_IDS):
        return
    await message.answer(build_stats_text(message.from_user.id))


@dp.message(Command('queue'))
async def cmd_queue(message: types.Message):
    """Заново прислать оператору все свободные вопросы и его собственные."""
    op_id = message.from_user.id
    if not is_operator(op_id):
        return
    with db() as conn:
        free = [dict(r) for r in conn.execute(
            "SELECT * FROM tickets WHERE status = 'new' ORDER BY ticket_id"
        ).fetchall()]
        own = [dict(r) for r in conn.execute(
            'SELECT * FROM tickets WHERE status IN (?, ?) AND assigned_to = ? ORDER BY deadline',
            (*HELD_STATUSES, op_id),
        ).fetchall()]

    if not free and not own:
        return await message.answer('🎉 Очередь пуста: свободных вопросов нет, у вас в работе ничего нет.')

    await message.answer(f'📥 Свободных: <b>{len(free)}</b> · у вас в работе: <b>{len(own)}</b>')
    for t in own:
        prev = get_ticket_messages(t['ticket_id']).get(op_id)
        if prev:
            try:
                await bot.delete_message(op_id, prev)
            except Exception:
                pass
        await show_own_card(t)
    for t in free:
        prev = get_ticket_messages(t['ticket_id']).get(op_id)
        if prev:
            try:
                await bot.delete_message(op_id, prev)
            except Exception:
                pass
        msg = await message.answer(
            build_ticket_card(t, '🟢 <b>Свободен</b>'), reply_markup=kb_ticket_free(t['ticket_id'])
        )
        set_ticket_message(t['ticket_id'], op_id, msg.message_id)


@dp.message(Command('profile'))
async def cmd_profile(message: types.Message, state: FSMContext):
    await show_profile(message.from_user.id, state)


@dp.message(Command('myid'))
async def cmd_myid(message: types.Message):
    await message.answer(f'Ваш Telegram ID: <code>{message.from_user.id}</code>')


@dp.callback_query(F.data.startswith('back:'))
async def universal_back_handler(callback: types.CallbackQuery, state: FSMContext):
    target = callback.data.split(':', 1)[1]
    await callback.answer()

    if target == 'main_menu':
        await state.clear()
        await callback.message.edit_text(
            '🏠 <b>Главное меню</b>\nВыберите нужное действие:',
            reply_markup=get_main_menu_kb(),
        )
    elif target == 'prof_level':
        await state.set_state(ProfileForm.level)
        await callback.message.edit_text(
            '<b>Шаг 1 из 8.</b> Выберите уровень обучения:',
            reply_markup=get_level_kb(),
        )
    elif target == 'prof_inst':
        await state.set_state(ProfileForm.institute)
        await callback.message.edit_text(
            '<b>Шаг 2 из 8.</b> Выберите ваш институт:',
            reply_markup=get_institutes_kb(),
        )
    elif target == 'profile':
        await show_profile(callback.from_user.id, state, edit=callback.message)
    elif target == 'edit_inst':
        await state.set_state(EditForm.institute)
        await callback.message.edit_text(
            '🏛 Выберите ваш институт:',
            reply_markup=get_institutes_kb(back='profile'),
        )
    elif target == 'unit_inst':
        await state.set_state(UnitForm.institute)
        await callback.message.edit_text(
            'Выберите ваш институт:',
            reply_markup=get_institutes_kb(back=None),
        )
    elif target == 'prof_fac':
        inst = (await state.get_data()).get('institute')
        if not needs_faculty(inst):
            await state.set_state(ProfileForm.institute)
            return await callback.message.edit_text(
                '<b>Шаг 2 из 8.</b> Выберите ваш институт:', reply_markup=get_institutes_kb()
            )
        await state.set_state(ProfileForm.faculty)
        await callback.message.edit_text(
            f'Институт: <b>{inst}</b>\n\n<b>Шаг 3 из 8.</b> {faculty_prompt(inst)}',
            reply_markup=get_faculties_kb(inst, 'prof_inst'),
        )
    elif target == 'prof_course':
        await state.set_state(ProfileForm.course)
        has_fac = bool((await state.get_data()).get('faculty'))
        await callback.message.edit_text(
            '<b>Шаг 4 из 8.</b> Укажите курс:',
            reply_markup=get_course_kb(back='prof_fac' if has_fac else 'prof_inst'),
        )
    elif target == 'prof_program':
        await state.set_state(ProfileForm.program)
        await callback.message.edit_text(
            '<b>Шаг 5 из 8.</b> Введите название вашей образовательной программы / направления:',
            reply_markup=back_kb('prof_course'),
        )
    elif target == 'prof_role':
        await state.set_state(ProfileForm.role)
        await callback.message.edit_text(
            '<b>Шаг 7 из 8.</b> Ваша роль в группе:',
            reply_markup=get_roles_kb(back='prof_group'),
        )
    elif target == 'prof_group':
        await state.set_state(ProfileForm.group)
        await callback.message.edit_text(
            '<b>Шаг 6 из 8.</b> Введите код/номер вашей группы (например: <code>ЭБ-24-01</code>):',
            reply_markup=back_kb('prof_program'),
        )
    elif target == 'faq_cats':
        await show_faq_categories(callback.message, state)
    elif target.startswith('faq_sub:'):
        cat_id = target.split(':', 1)[1]
        await render_faq_subcategories(callback.message, cat_id)
    elif target.startswith('faq_qs:'):
        await state.clear()
        _, cat_id, sub_id = target.split(':')
        await render_faq_questions(callback.message, cat_id, sub_id)
    elif target.startswith('faq_a:'):
        await state.clear()
        _, cat_id, sub_id, q_id = target.split(':')
        await render_faq_answer(callback.message, cat_id, sub_id, q_id)
    elif target == 'op_topics':
        await show_operator_topics(callback.message, state)
    elif target == 'fb_menu':
        await show_feedback_menu(callback.message, state)
    elif target == 'fb_nav':
        await start_fb_rate(callback.message, state)


# --- АНКЕТИРОВАНИЕ ПОСЛЕ "НАЧАТЬ" ---


@dp.callback_query(ProfileForm.level, F.data.startswith('lvl:'))
async def prof_step_level(callback: types.CallbackQuery, state: FSMContext):
    level = callback.data.split(':', 1)[1]
    await state.update_data(level=level)
    await state.set_state(ProfileForm.institute)
    await callback.answer()
    await callback.message.edit_text(
        f'Уровень: <b>{level}</b>\n\n<b>Шаг 2 из 8.</b> Выберите ваш институт:',
        reply_markup=get_institutes_kb(),
    )


@dp.callback_query(ProfileForm.institute, F.data.startswith('inst:'))
async def prof_step_inst(callback: types.CallbackQuery, state: FSMContext):
    inst = callback.data.split(':', 1)[1]
    if inst not in INSTITUTES:
        return await callback.answer('Институт не найден', show_alert=True)
    await state.update_data(institute=inst, faculty=None)
    await callback.answer()

    if needs_faculty(inst):
        await state.set_state(ProfileForm.faculty)
        await callback.message.edit_text(
            f'Институт: <b>{inst}</b>\n\n<b>Шаг 3 из 8.</b> {faculty_prompt(inst)}',
            reply_markup=get_faculties_kb(inst, 'prof_inst'),
        )
        return

    await state.set_state(ProfileForm.course)
    await callback.message.edit_text(
        f'Институт: <b>{inst}</b>\n\n<b>Шаг 4 из 8.</b> Укажите курс:',
        reply_markup=get_course_kb(),
    )


@dp.callback_query(ProfileForm.faculty, F.data.startswith('fac:'))
async def prof_step_fac(callback: types.CallbackQuery, state: FSMContext):
    fac = callback.data.split(':', 1)[1]
    inst = (await state.get_data()).get('institute')
    if not is_valid_faculty(inst, fac):
        return await callback.answer('Не найдено, выберите ещё раз', show_alert=True)
    await state.update_data(faculty=fac)
    await state.set_state(ProfileForm.course)
    await callback.answer()
    await callback.message.edit_text(
        f'Институт: <b>{html.escape(unit_title(inst, fac))}</b>\n\n'
        '<b>Шаг 4 из 8.</b> Укажите курс:',
        reply_markup=get_course_kb(back='prof_fac'),
    )


# --- УТОЧНЕНИЕ ИНСТИТУТА ДЛЯ СТАРЫХ АНКЕТ ---


@dp.callback_query(UnitForm.institute, F.data.startswith('inst:'))
async def unit_step_inst(callback: types.CallbackQuery, state: FSMContext):
    inst = callback.data.split(':', 1)[1]
    if inst not in INSTITUTES:
        return await callback.answer('Институт не найден', show_alert=True)
    await callback.answer()
    if needs_faculty(inst):
        await state.update_data(unit_inst=inst)
        await state.set_state(UnitForm.faculty)
        await callback.message.edit_text(
            f'Институт: <b>{inst}</b>\n\n{faculty_prompt(inst)}',
            reply_markup=get_faculties_kb(inst, 'unit_inst'),
        )
        return
    await finish_unit_update(callback, state, inst, None)


@dp.callback_query(UnitForm.faculty, F.data.startswith('fac:'))
async def unit_step_fac(callback: types.CallbackQuery, state: FSMContext):
    fac = callback.data.split(':', 1)[1]
    inst = (await state.get_data()).get('unit_inst')
    if not is_valid_faculty(inst, fac):
        return await callback.answer('Не найдено, выберите ещё раз', show_alert=True)
    await callback.answer()
    await finish_unit_update(callback, state, inst, fac)


async def finish_unit_update(
    callback: types.CallbackQuery, state: FSMContext, inst: str, fac: str | None
):
    update_student_unit(callback.from_user.id, inst, fac)
    await state.clear()
    await send_curator_card(callback.from_user.id, inst, fac, edit=callback.message)
    if (get_student(callback.from_user.id) or {}).get('role') not in ROLES:
        await state.set_state(UnitForm.role)
        return await callback.message.answer(
            'Уточните, пожалуйста, вашу роль в группе:', reply_markup=get_roles_kb()
        )
    await callback.message.answer(
        '🏠 <b>Главное меню</b>\nВыберите нужное действие:',
        reply_markup=get_main_menu_kb(),
    )


@dp.callback_query(ProfileForm.course, F.data.startswith('course:'))
async def prof_step_course(callback: types.CallbackQuery, state: FSMContext):
    course = callback.data.split(':', 1)[1]
    await state.update_data(course=course)
    await state.set_state(ProfileForm.program)
    await callback.answer()
    await callback.message.edit_text(
        f'Курс: <b>{course}</b>\n\n<b>Шаг 5 из 8.</b> Введите название вашей '
        'образовательной программы / направления:',
        reply_markup=back_kb('prof_course'),
    )


@dp.message(ProfileForm.program, F.text)
async def prof_step_program(message: types.Message, state: FSMContext):
    await state.update_data(program=message.text.strip())
    await state.set_state(ProfileForm.group)
    await message.answer(
        '<b>Шаг 6 из 8.</b> Введите код/номер вашей группы (например: <code>ЭБ-24-01</code>):',
        reply_markup=back_kb('prof_program'),
    )


@dp.message(ProfileForm.group, F.text)
async def prof_step_group(message: types.Message, state: FSMContext):
    await state.update_data(group=message.text.strip())
    await state.set_state(ProfileForm.role)
    await message.answer(
        '<b>Шаг 7 из 8.</b> Ваша роль в группе:',
        reply_markup=get_roles_kb(back='prof_group'),
    )


@dp.callback_query(ProfileForm.role, F.data.startswith('role:'))
async def prof_step_role(callback: types.CallbackQuery, state: FSMContext):
    role = callback.data.split(':', 1)[1]
    if role not in ROLES:
        return await callback.answer('Выберите роль из списка', show_alert=True)
    await state.update_data(role=role)
    await state.set_state(ProfileForm.fio)
    await callback.answer()
    await callback.message.edit_text(
        f'Роль: <b>{ROLES[role]}</b>\n\n'
        '<b>Шаг 8 из 8.</b> Введите ваше <b>ФИО полностью</b> (например: <i>Иванов Иван Иванович</i>):',
        reply_markup=back_kb('prof_role'),
    )


@dp.message(ProfileForm.fio, F.text)
async def prof_step_fio(message: types.Message, state: FSMContext):
    fio = message.text.strip()
    if len(fio.split()) < 2:
        return await message.answer(
            '⚠️ Пожалуйста, введите ФИО полностью (минимум фамилию и имя):',
            reply_markup=back_kb('prof_role'),
        )

    await state.update_data(fio=fio)
    data = await state.get_data()
    save_student(message.from_user.id, data)
    await state.clear()

    await message.answer('✅ <b>Анкета успешно сохранена!</b>')
    await send_curator_card(message.from_user.id, data['institute'], data.get('faculty'))
    await message.answer(
        '🏠 <b>Главное меню</b>\nВыберите нужное действие:',
        reply_markup=get_main_menu_kb(),
    )


# --- 1. СЦЕНАРИЙ: НАЙТИ СВОЙ ВОПРОС (FAQ) ---


@dp.callback_query(F.data == 'menu:faq')
async def entry_faq(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await show_faq_categories(callback.message, state)


async def show_faq_categories(message: types.Message, state: FSMContext):
    await state.clear()
    builder = InlineKeyboardBuilder()
    for cat_id, cat_data in FAQ_TREE.items():
        builder.button(text=cat_data['title'], callback_data=f'faq_cat:{cat_id}')
    builder.button(text='⬅️ Назад', callback_data='back:main_menu')
    builder.adjust(1)
    await message.edit_text(
        '🔍 <b>Найти свой вопрос</b>\n\nВыберите категорию из списка:',
        reply_markup=builder.as_markup(),
    )


@dp.callback_query(F.data.startswith('faq_cat:'))
async def select_faq_category(callback: types.CallbackQuery, state: FSMContext):
    cat_id = callback.data.split(':', 1)[1]
    cat_data = FAQ_TREE.get(cat_id)
    if not cat_data:
        return await callback.answer('Категория не найдена', show_alert=True)

    await callback.answer()

    if cat_data.get('moderated'):
        topic_name = cat_data['topic_name']
        await state.update_data(op_topic=topic_name, faq_ref=None, back_target='faq_cats')
        await state.set_state(OperatorForm.writing_question)
        intro = f"\n<i>{html.escape(cat_data['intro'])}</i>\n" if cat_data.get('intro') else ''
        await callback.message.edit_text(
            f"ℹ️ Вопросы по тематике <b>«{topic_name}»</b> решает оператор.\n{intro}\n"
            '✍️ Напишите ваш вопрос одним сообщением, и мы передадим его специалисту:',
            reply_markup=back_kb('faq_cats'),
        )
        return

    if cat_data.get('flat'):
        # Подразделы не показываем — сразу список вопросов единственного подраздела
        sub_id = next(iter(cat_data['subs']))
        return await render_faq_questions(callback.message, cat_id, sub_id)

    await render_faq_subcategories(callback.message, cat_id)


# --- ПАМЯТКИ (PDF) ---

BASE_DIR = Path(__file__).resolve().parent
_memo_sending: set[tuple[int, str]] = set()  # защита от двойного нажатия во время загрузки


def memos_for(cat_id: str, sub_id: str | None = None) -> list[str]:
    """Памятки категории (видны во всех её списках) + памятки подраздела."""
    cat = FAQ_TREE.get(cat_id, {})
    ids = list(cat.get('memos', []))
    if sub_id:
        ids += cat.get('subs', {}).get(sub_id, {}).get('memos', [])
    return [m for m in dict.fromkeys(ids) if m in MEMOS and (BASE_DIR / MEMOS[m]['file']).is_file()]


def memo_buttons(memo_ids: list[str]) -> list[InlineKeyboardButton]:
    if len(memo_ids) == 1:
        return [InlineKeyboardButton(text='📎 Посмотреть памятку', callback_data=f'memo:{memo_ids[0]}')]
    return [
        InlineKeyboardButton(text=f"📎 Памятка: {MEMOS[m]['short']}", callback_data=f'memo:{m}')
        for m in memo_ids
    ]


def _file_stamp(path: Path) -> str:
    st = path.stat()
    return f'{st.st_size}:{int(st.st_mtime)}'


def cached_file_id(path: Path) -> str | None:
    with db() as conn:
        row = conn.execute('SELECT stamp, file_id FROM file_cache WHERE path = ?', (str(path),)).fetchone()
    # Если файл заменили (другой размер/дата) — загрузим заново
    return row['file_id'] if row and row['stamp'] == _file_stamp(path) else None


def save_file_id(path: Path, file_id: str):
    with db() as conn:
        conn.execute(
            'INSERT OR REPLACE INTO file_cache (path, stamp, file_id) VALUES (?, ?, ?)',
            (str(path), _file_stamp(path), file_id),
        )


@dp.callback_query(F.data.startswith('memo:'))
async def send_memo(callback: types.CallbackQuery):
    memo_id = callback.data.split(':', 1)[1]
    memo = MEMOS.get(memo_id)
    path = BASE_DIR / memo['file'] if memo else None
    if not memo or not path.is_file():
        return await callback.answer('Памятка временно недоступна', show_alert=True)

    key = (callback.from_user.id, memo_id)
    if key in _memo_sending:
        return await callback.answer('Уже отправляю памятку, секунду…')
    _memo_sending.add(key)
    await callback.answer('Отправляю памятку…')
    try:
        await bot.send_chat_action(callback.from_user.id, ChatAction.UPLOAD_DOCUMENT)
        caption = f"📎 <b>Памятка «{html.escape(memo['title'])}»</b>"
        file_id = cached_file_id(path)
        if file_id:
            try:
                await bot.send_document(callback.from_user.id, file_id, caption=caption)
                return
            except Exception as e:
                logging.warning(f'file_id памятки {memo_id} не сработал, загружаю файл: {e}')
        msg = await bot.send_document(
            callback.from_user.id,
            FSInputFile(path, filename=memo.get('filename') or path.name),
            caption=caption,
            request_timeout=300,
        )
        if msg.document:
            save_file_id(path, msg.document.file_id)
    except Exception as e:
        logging.error(f'Не удалось отправить памятку {memo_id}: {e}')
        await bot.send_message(
            callback.from_user.id, '⚠️ Не получилось отправить памятку. Попробуйте ещё раз чуть позже.'
        )
    finally:
        _memo_sending.discard(key)


async def render_faq_subcategories(message: types.Message, cat_id: str):
    cat_data = FAQ_TREE[cat_id]
    builder = InlineKeyboardBuilder()
    for sub_id, sub_data in cat_data['subs'].items():
        builder.button(
            text=sub_data['title'], callback_data=f'faq_sub:{cat_id}:{sub_id}'
        )
    for row in memo_buttons(memos_for(cat_id)):
        builder.row(row)
    builder.row(InlineKeyboardButton(text='⬅️ Назад', callback_data='back:faq_cats'))
    builder.adjust(1)
    await message.edit_text(
        f"📂 <b>{cat_data['title']}</b>\n\nВыберите подраздел:",
        reply_markup=builder.as_markup(),
    )


@dp.callback_query(F.data.startswith('faq_sub:'))
async def select_faq_subcategory(callback: types.CallbackQuery):
    _, cat_id, sub_id = callback.data.split(':')
    await callback.answer()
    await render_faq_questions(callback.message, cat_id, sub_id)


async def render_faq_questions(message: types.Message, cat_id: str, sub_id: str):
    cat_data = FAQ_TREE[cat_id]
    sub_data = cat_data['subs'][sub_id]
    flat = cat_data.get('flat')
    builder = InlineKeyboardBuilder()

    # Нумерованный список полных вопросов в тексте сообщения
    title = cat_data['title'] if flat else sub_data['title']
    lines = [f'📑 <b>{html.escape(title)}</b>\n']
    for idx, (q_id, (q_text, _)) in enumerate(sub_data['questions'].items(), start=1):
        lines.append(f'<b>{idx}.</b> {html.escape(q_text)}')
        # На кнопку ставим только цифру, она никогда не обрежется
        builder.button(text=str(idx), callback_data=f'faq_ans:{cat_id}:{sub_id}:{q_id}')

    lines.append('\n<i>Нажмите на кнопку с номером нужного вопроса:</i>')
    builder.adjust(4)

    for row in memo_buttons(memos_for(cat_id, sub_id)):
        builder.row(row)
    if cat_data.get('ask_operator'):
        builder.row(InlineKeyboardButton(
            text='✍️ Моего вопроса нет — спросить оператора',
            callback_data=f'faq_op:{cat_id}:{sub_id}:-',
        ))
    back = 'back:faq_cats' if flat else f'back:faq_sub:{cat_id}'
    builder.row(InlineKeyboardButton(text='⬅️ Назад', callback_data=back))

    await message.edit_text('\n\n'.join(lines), reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith('faq_ans:'))
async def show_faq_answer(callback: types.CallbackQuery):
    _, cat_id, sub_id, q_id = callback.data.split(':')
    await callback.answer()
    await render_faq_answer(callback.message, cat_id, sub_id, q_id)


async def render_faq_answer(message: types.Message, cat_id: str, sub_id: str, q_id: str):
    cat_data = FAQ_TREE[cat_id]
    q_text, a_text = cat_data['subs'][sub_id]['questions'][q_id]
    op_cb = f'faq_op:{cat_id}:{sub_id}:{q_id}'
    rows = []

    if a_text:
        text = (
            f'❓ <b>{html.escape(q_text)}</b>\n\n'
            f'💡 <b>Ответ:</b>\n{html.escape(a_text)}\n\n'
            f'{SEP}\n'
            '<i>Пожалуйста, оцените работу бота по этому ответу:</i>'
        )
        rows.append([
            InlineKeyboardButton(text=f'{i} ⭐', callback_data=f'rate:0:{i}:FAQ')
            for i in range(1, 6)
        ])
        if cat_data.get('ask_operator'):
            rows.append([InlineKeyboardButton(
                text='🙁 Не помогло — задать вопрос оператору', callback_data=op_cb
            )])
    else:
        # Ответ ещё не подготовлен — сразу ведём к оператору
        text = (
            f'❓ <b>{html.escape(q_text)}</b>\n\n'
            '⏳ Ответ на этот вопрос сейчас уточняется в профильном подразделении.\n\n'
            'Задайте вопрос оператору — он поможет разобраться и ответит в этом чате.'
        )
        rows.append([InlineKeyboardButton(text='✍️ Задать вопрос оператору', callback_data=op_cb)])

    rows.append([InlineKeyboardButton(
        text='⬅️ Назад к вопросам', callback_data=f'back:faq_qs:{cat_id}:{sub_id}'
    )])
    rows.append([InlineKeyboardButton(text='🏠 В главное меню', callback_data='back:main_menu')])
    await message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith('faq_op:'))
async def faq_ask_operator(callback: types.CallbackQuery, state: FSMContext):
    """«Не помогло» / «Моего вопроса нет» — пишем оператору прямо из FAQ."""
    _, cat_id, sub_id, q_id = callback.data.split(':')
    cat_data = FAQ_TREE.get(cat_id)
    sub_data = (cat_data or {}).get('subs', {}).get(sub_id)
    if not sub_data:
        return await callback.answer('Раздел не найден', show_alert=True)
    await callback.answer()

    topic = cat_data.get('topic_name') or cat_data['title'].split('. ', 1)[-1]
    if q_id in sub_data['questions']:
        q_text = sub_data['questions'][q_id][0]
        faq_ref = q_text
        back = f'faq_a:{cat_id}:{sub_id}:{q_id}'
        hint = f'По вопросу: <i>«{html.escape(q_text)}»</i>\n\n'
    else:
        faq_ref = None
        back = f'faq_qs:{cat_id}:{sub_id}'
        hint = ''

    await state.set_state(OperatorForm.writing_question)
    await state.update_data(op_topic=topic, faq_ref=faq_ref, back_target=back)
    await callback.message.edit_text(
        f'📂 Тема: <b>{html.escape(topic)}</b>\n'
        f'{hint}'
        '✍️ Опишите вашу ситуацию одним сообщением — оператор ответит в этом чате:',
        reply_markup=back_kb(back),
    )


# --- 2. СЦЕНАРИЙ: ЗАДАТЬ ВОПРОС ОПЕРАТОРУ ---


@dp.callback_query(F.data == 'menu:operator')
async def entry_operator(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await show_operator_topics(callback.message, state)


async def show_operator_topics(message: types.Message, state: FSMContext):
    await state.set_state(OperatorForm.choosing_topic)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text='🎓 Учебная деятельность',
                    callback_data='op_topic:Учебная деятельность',
                )
            ],
            [
                InlineKeyboardButton(
                    text='🎭 Внеучебная деятельность',
                    callback_data='op_topic:Внеучебная деятельность',
                )
            ],
            [InlineKeyboardButton(text='⬅️ Назад', callback_data='back:main_menu')],
        ]
    )
    await message.edit_text(
        '✍️ <b>Задать вопрос оператору</b>\n\nВыберите тематику обращения:',
        reply_markup=kb,
    )


@dp.callback_query(OperatorForm.choosing_topic, F.data.startswith('op_topic:'))
async def select_operator_topic(callback: types.CallbackQuery, state: FSMContext):
    topic = callback.data.split(':', 1)[1]
    await state.update_data(op_topic=topic, faq_ref=None, back_target='op_topics')
    await state.set_state(OperatorForm.writing_question)
    await callback.answer()
    await callback.message.edit_text(
        f'📂 Тема: <b>{topic}</b>\n\n'
        '✍️ Напишите ваш вопрос одним сообщением:',
        reply_markup=back_kb('op_topics'),
    )


@dp.message(OperatorForm.writing_question, F.text)
async def submit_operator_question(message: types.Message, state: FSMContext):
    student = get_student(message.from_user.id)
    if not student:
        await state.set_state(ProfileForm.level)
        return await message.answer(
            '⚠️ Сначала необходимо заполнить анкету. Выберите уровень обучения:',
            reply_markup=get_level_kb(),
        )

    data = await state.get_data()
    topic = data.get('op_topic', 'Общий вопрос')

    ticket_id = create_ticket(
        message.from_user.id, message.from_user.username, topic, message.text.strip(),
        faq_ref=data.get('faq_ref'),
        question_msg_id=message.message_id,
    )
    await broadcast_ticket(ticket_id)

    await state.clear()
    await message.answer(
        f'✅ Ваше обращение <b>№{ticket_id}</b> (тема: <i>{html.escape(topic)}</i>) передано операторам!\n'
        'Ожидайте ответ в этом чате.',
        reply_markup=get_main_menu_kb(),
    )


# --- 3. СЦЕНАРИЙ: ПРЕДЛОЖИТЬ ИДЕЮ ДЛЯ АКАДЕМИИ ---


@dp.callback_query(F.data == 'menu:idea')
async def entry_idea(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(IdeaForm.writing_idea)
    await callback.answer()
    await callback.message.edit_text(
        '💡 <b>Предложить идею для академии</b>\n\n'
        'Опишите вашу идею или инициативу одним сообщением:',
        reply_markup=back_kb('main_menu'),
    )


@dp.message(IdeaForm.writing_idea, F.text)
async def submit_idea(message: types.Message, state: FSMContext):
    student = get_student(message.from_user.id)
    if student:
        user_link = f'<a href="tg://user?id={message.from_user.id}">{html.escape(student["fio"])}</a>'
        info = f'{user_link} ({student["institute"]}, гр. {html.escape(student["group_code"])})'
    else:
        info = f'<a href="tg://user?id={message.from_user.id}">{html.escape(message.from_user.full_name)}</a>'

    admin_text = (
        '💡 <b>Новое предложение для Академии!</b>\n'
        '━━━━━━━━━━━━━━━━━━\n'
        f'👤 <b>От:</b> {info}\n'
        f'🆔 <b>ID:</b> <code>{message.from_user.id}</code>\n'
        '━━━━━━━━━━━━━━━━━━\n'
        f'📝 <b>Идея:</b>\n{html.escape(message.text.strip())}'
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, admin_text)
        except Exception as e:
            logging.error(f'Ошибка отправки идеи админу: {e}')

    await state.clear()
    await message.answer(
        '✅ <b>Спасибо! Ваша идея передана рабочей группе Администрации.</b>\n\n'
        '━━━━━━━━━━━━━━━━━━\n'
        '<i>Пожалуйста, оцените работу бота:</i>',
        reply_markup=get_rating_kb(0, 'Идея_Академии'),
    )


# --- 4. СЦЕНАРИЙ: ОБРАТНАЯ СВЯЗЬ ПО БОТУ ---


@dp.callback_query(F.data == 'menu:feedback')
async def entry_feedback(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await show_feedback_menu(callback.message, state)


async def show_feedback_menu(message: types.Message, state: FSMContext):
    await state.set_state(FeedbackForm.choosing_type)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text='⭐ Оценить бота', callback_data='fb:rate')],
            [
                InlineKeyboardButton(
                    text='❓ Предложить добавить вопрос в FAQ',
                    callback_data='fb:faq',
                )
            ],
            [
                InlineKeyboardButton(
                    text='🐞 Сообщить об ошибке', callback_data='fb:bug'
                )
            ],
            [InlineKeyboardButton(text='⬅️ Назад', callback_data='back:main_menu')],
        ]
    )
    await message.edit_text(
        '⚙️ <b>Обратная связь по боту</b>\n\nВыберите подходящий формат:',
        reply_markup=kb,
    )


@dp.callback_query(FeedbackForm.choosing_type, F.data == 'fb:rate')
async def fb_rate_entry(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await start_fb_rate(callback.message, state)


async def start_fb_rate(message: types.Message, state: FSMContext):
    await state.set_state(FeedbackForm.rate_nav)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text='👍 Всё предельно понятно',
                    callback_data='nav:Всё предельно понятно',
                )
            ],
            [
                InlineKeyboardButton(
                    text='🤔 Местами путаюсь',
                    callback_data='nav:Местами путаюсь',
                )
            ],
            [
                InlineKeyboardButton(
                    text='👎 Сложно разобраться',
                    callback_data='nav:Сложно разобраться',
                )
            ],
            [InlineKeyboardButton(text='⬅️ Назад', callback_data='back:fb_menu')],
        ]
    )
    await message.edit_text(
        '⭐ <b>Оценка бота (Вопрос 1 из 2)</b>\n\n'
        'Насколько вам понятна навигация в боте?',
        reply_markup=kb,
    )


@dp.callback_query(FeedbackForm.rate_nav, F.data.startswith('nav:'))
async def fb_rate_step2(callback: types.CallbackQuery, state: FSMContext):
    nav = callback.data.split(':', 1)[1]
    await state.update_data(nav=nav)
    await state.set_state(FeedbackForm.rate_missing)
    await callback.answer()
    await callback.message.edit_text(
        f'Навигация: <b>{nav}</b>\n\n'
        '⭐ <b>Оценка бота (Вопрос 2 из 2)</b>\n\n'
        'Чего не хватает в боте? Напишите ответ текстом:',
        reply_markup=back_kb('fb_nav'),
    )


@dp.message(FeedbackForm.rate_missing, F.text)
async def fb_rate_finish(message: types.Message, state: FSMContext):
    data = await state.get_data()
    content = (
        f"🧭 <b>Навигация:</b> {data['nav']}\n"
        f'💬 <b>Чего не хватает:</b> {html.escape(message.text.strip())}'
    )
    await notify_admins_feedback(message, '#Оценка_бота', content)
    await state.clear()
    await message.answer(
        '🙏 <b>Спасибо за прохождение опроса!</b>\n\n'
        '━━━━━━━━━━━━━━━━━━\n'
        '<i>Пожалуйста, поставьте общую оценку работе бота:</i>',
        reply_markup=get_rating_kb(0, 'Опрос_бота'),
    )


@dp.callback_query(FeedbackForm.choosing_type, F.data == 'fb:faq')
async def fb_faq_start(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(FeedbackForm.suggest_faq)
    await callback.answer()
    await callback.message.edit_text(
        '❓ <b>Предложить добавить вопрос в FAQ</b>\n\n'
        'Напишите частый вопрос, которого не хватает в базе знаний:',
        reply_markup=back_kb('fb_menu'),
    )


@dp.message(FeedbackForm.suggest_faq, F.text)
async def fb_faq_finish(message: types.Message, state: FSMContext):
    content = f'📝 <b>Предложенный вопрос:</b>\n{html.escape(message.text.strip())}'
    await notify_admins_feedback(message, '#Предложение_FAQ', content)
    await state.clear()
    await message.answer(
        '✅ <b>Спасибо! Мы передали вопрос редакторам FAQ.</b>\n\n'
        '━━━━━━━━━━━━━━━━━━\n'
        '<i>Пожалуйста, оцените работу бота:</i>',
        reply_markup=get_rating_kb(0, 'Предложение_FAQ'),
    )


@dp.callback_query(FeedbackForm.choosing_type, F.data == 'fb:bug')
async def fb_bug_start(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(FeedbackForm.report_bug)
    await callback.answer()
    await callback.message.edit_text(
        '🐞 <b>Сообщить об ошибке</b>\n\n'
        'Опишите, что не работает или какая ссылка устарела:',
        reply_markup=back_kb('fb_menu'),
    )


@dp.message(FeedbackForm.report_bug, F.text)
async def fb_bug_finish(message: types.Message, state: FSMContext):
    content = f'⚠️ <b>Описание ошибки:</b>\n{html.escape(message.text.strip())}'
    await notify_admins_feedback(message, '#Ошибка_бота', content)
    await state.clear()
    await message.answer(
        '🛠 <b>Спасибо! Информация об ошибке передана разработчикам.</b>\n\n'
        '━━━━━━━━━━━━━━━━━━\n'
        '<i>Пожалуйста, оцените работу бота:</i>',
        reply_markup=get_rating_kb(0, 'Баг_репорт'),
    )


async def notify_admins_feedback(message: types.Message, tag: str, content: str):
    student = get_student(message.from_user.id)
    name = html.escape(student['fio']) if student else html.escape(message.from_user.full_name)
    user_link = f'<a href="tg://user?id={message.from_user.id}">{name}</a>'
    report = (
        f'⚙️ <b>Обратная связь по боту</b> | {tag}\n'
        '━━━━━━━━━━━━━━━━━━\n'
        f'👤 <b>От:</b> {user_link} (ID: <code>{message.from_user.id}</code>)\n'
        '━━━━━━━━━━━━━━━━━━\n'
        f'{content}'
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, report)
        except Exception:
            pass


# --- 5. СЦЕНАРИЙ: МОИ ДАННЫЕ (ПРОСМОТР И ИЗМЕНЕНИЕ АНКЕТЫ) ---

EDITABLE_FIELDS = {
    # ключ: (колонка в БД, название поля)
    'level': ('level', 'Уровень обучения'),
    'course': ('course', 'Курс'),
    'program': ('program', 'Образовательная программа'),
    'group': ('group_code', 'Группа'),
    'role': ('role', 'Роль'),
    'fio': ('fio', 'ФИО'),
}


def update_student_field(user_id: int, field: str, value: str):
    column = EDITABLE_FIELDS[field][0]  # только колонки из белого списка
    with db() as conn:
        conn.execute(f'UPDATE students SET {column} = ? WHERE user_id = ?', (value, user_id))


def profile_text(student: dict, header: str = '') -> str:
    unit = (
        unit_title(student.get('institute'), student.get('faculty'))
        if has_valid_unit(student)
        else '⚠️ не указан'
    )
    lines = [header] if header else []
    lines += [
        '📝 <b>Ваши данные</b>',
        SEP,
        f'🎓 <b>Уровень:</b> {html.escape(student.get("level") or "—")}',
        f'🏛 <b>Институт / факультет:</b> {html.escape(unit)}',
        f'🔢 <b>Курс:</b> {html.escape(str(student.get("course") or "—"))}',
        f'📘 <b>Программа:</b> {html.escape(student.get("program") or "—")}',
        f'👥 <b>Группа:</b> <code>{html.escape(student.get("group_code") or "—")}</code>',
        f'🎖 <b>Роль:</b> {ROLES.get(student.get("role"), "⚠️ не указана")}',
        f'👤 <b>ФИО:</b> {html.escape(student.get("fio") or "—")}',
        SEP,
        'Если что-то указано неверно или устарело, выберите, что изменить:',
    ]
    return '\n'.join(lines)


def get_profile_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text='🎓 Уровень', callback_data='edit:level')
    builder.button(text='🏛 Институт', callback_data='edit:institute')
    builder.button(text='🔢 Курс', callback_data='edit:course')
    builder.button(text='📘 Программа', callback_data='edit:program')
    builder.button(text='👥 Группа', callback_data='edit:group')
    builder.button(text='🎖 Роль', callback_data='edit:role')
    builder.button(text='👤 ФИО', callback_data='edit:fio')
    builder.adjust(2)
    builder.row(InlineKeyboardButton(text='⬅️ В главное меню', callback_data='back:main_menu'))
    return builder.as_markup()


async def show_profile(
    user_id: int, state: FSMContext, edit: types.Message | None = None, header: str = ''
):
    """Показать анкету. edit — сообщение, которое можно заменить; иначе — новое сообщение."""
    await state.clear()
    student = get_student(user_id)
    if not student:
        await state.set_state(ProfileForm.level)
        text, kb = '⚠️ Сначала необходимо заполнить анкету. Выберите уровень обучения:', get_level_kb()
    else:
        text, kb = profile_text(student, header), get_profile_kb()
    if edit:
        try:
            await edit.edit_text(text, reply_markup=kb)
            return
        except Exception:
            pass
    await bot.send_message(user_id, text, reply_markup=kb)


@dp.callback_query(F.data == 'menu:profile')
async def entry_profile(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await show_profile(callback.from_user.id, state, edit=callback.message)


@dp.callback_query(F.data.startswith('edit:'))
async def edit_field_start(callback: types.CallbackQuery, state: FSMContext):
    field = callback.data.split(':', 1)[1]
    student = get_student(callback.from_user.id)
    if not student:
        await callback.answer()
        return await show_profile(callback.from_user.id, state, edit=callback.message)
    await callback.answer()
    await state.clear()

    if field == 'level':
        await state.set_state(EditForm.level)
        await callback.message.edit_text(
            '🎓 Выберите уровень обучения:', reply_markup=get_level_kb(back='profile')
        )
    elif field == 'institute':
        await state.set_state(EditForm.institute)
        await callback.message.edit_text(
            '🏛 Выберите ваш институт:',
            reply_markup=get_institutes_kb(back='profile'),
        )
    elif field == 'role':
        await state.set_state(EditForm.role)
        await callback.message.edit_text(
            '🎖 Ваша роль в группе:', reply_markup=get_roles_kb(back='profile')
        )
    elif field == 'course':
        await state.set_state(EditForm.course)
        await callback.message.edit_text(
            '🔢 Укажите курс:', reply_markup=get_course_kb(back='profile')
        )
    elif field in ('program', 'group', 'fio'):
        prompts = {
            'program': '📘 Введите название вашей образовательной программы / направления:',
            'group': '👥 Введите код/номер вашей группы (например: <code>ЭБ-24-01</code>):',
            'fio': '👤 Введите ваше <b>ФИО полностью</b> (например: <i>Иванов Иван Иванович</i>):',
        }
        await state.set_state(EditForm.text_value)
        await state.update_data(edit_field=field)
        await callback.message.edit_text(prompts[field], reply_markup=back_kb('profile'))


@dp.callback_query(EditForm.level, F.data.startswith('lvl:'))
async def edit_level(callback: types.CallbackQuery, state: FSMContext):
    update_student_field(callback.from_user.id, 'level', callback.data.split(':', 1)[1])
    await callback.answer('Сохранено')
    await show_profile(callback.from_user.id, state, edit=callback.message, header='✅ Уровень обучения изменён.\n')


@dp.callback_query(EditForm.role, F.data.startswith('role:'))
async def edit_role(callback: types.CallbackQuery, state: FSMContext):
    role = callback.data.split(':', 1)[1]
    if role not in ROLES:
        return await callback.answer('Выберите роль из списка', show_alert=True)
    update_student_field(callback.from_user.id, 'role', role)
    await callback.answer('Сохранено')
    await show_profile(callback.from_user.id, state, edit=callback.message, header='✅ Роль изменена.\n')


@dp.callback_query(EditForm.course, F.data.startswith('course:'))
async def edit_course(callback: types.CallbackQuery, state: FSMContext):
    update_student_field(callback.from_user.id, 'course', callback.data.split(':', 1)[1])
    await callback.answer('Сохранено')
    await show_profile(callback.from_user.id, state, edit=callback.message, header='✅ Курс изменён.\n')


@dp.callback_query(EditForm.institute, F.data.startswith('inst:'))
async def edit_institute(callback: types.CallbackQuery, state: FSMContext):
    inst = callback.data.split(':', 1)[1]
    if inst not in INSTITUTES:
        return await callback.answer('Институт не найден', show_alert=True)
    await callback.answer()
    if needs_faculty(inst):
        await state.update_data(edit_inst=inst)
        await state.set_state(EditForm.faculty)
        await callback.message.edit_text(
            f'Институт: <b>{inst}</b>\n\n{faculty_prompt(inst)}',
            reply_markup=get_faculties_kb(inst, 'edit_inst'),
        )
        return
    await finish_institute_edit(callback, state, inst, None)


@dp.callback_query(EditForm.faculty, F.data.startswith('fac:'))
async def edit_faculty(callback: types.CallbackQuery, state: FSMContext):
    fac = callback.data.split(':', 1)[1]
    inst = (await state.get_data()).get('edit_inst')
    if not is_valid_faculty(inst, fac):
        return await callback.answer('Не найдено, выберите ещё раз', show_alert=True)
    await callback.answer()
    await finish_institute_edit(callback, state, inst, fac)


async def finish_institute_edit(
    callback: types.CallbackQuery, state: FSMContext, inst: str, fac: str | None
):
    student = get_student(callback.from_user.id)
    changed = (student.get('institute'), student.get('faculty')) != (inst, fac)
    update_student_unit(callback.from_user.id, inst, fac)
    if not changed:
        return await show_profile(
            callback.from_user.id, state, edit=callback.message,
            header='ℹ️ Институт / факультет не изменился.\n',
        )
    # Новый ответственный: старая карточка открепляется, новая закрепляется
    await state.clear()
    await send_curator_card(callback.from_user.id, inst, fac, edit=callback.message)
    await show_profile(
        callback.from_user.id, state,
        header='✅ Институт / факультет изменён — выше ваш новый ответственный.\n',
    )


@dp.message(EditForm.text_value, F.text)
async def edit_text_value(message: types.Message, state: FSMContext):
    field = (await state.get_data()).get('edit_field')
    if field not in ('program', 'group', 'fio'):
        return await show_profile(message.from_user.id, state)
    value = message.text.strip()
    if field == 'fio' and len(value.split()) < 2:
        return await message.answer(
            '⚠️ Пожалуйста, введите ФИО полностью (минимум фамилию и имя):',
            reply_markup=back_kb('profile'),
        )
    if not value:
        return await message.answer('⚠️ Значение не может быть пустым.', reply_markup=back_kb('profile'))
    update_student_field(message.from_user.id, field, value)
    await show_profile(
        message.from_user.id, state, header=f'✅ Поле «{EDITABLE_FIELDS[field][1]}» изменено.\n'
    )


# --- ОЧЕРЕДЬ ВОПРОСОВ ДЛЯ ОПЕРАТОРОВ ---
#
# new        — вопрос виден всем операторам, кнопки «Взять в работу» / «Ответить»
# in_work    — взят в работу: у остальных пропал, у взявшего есть сутки
# answering  — нажато «Ответить»: у остальных пропал, на ответ час
# answered   — ответ отправлен студенту, засчитан оператору
# По истечении срока вопрос возвращается в статус new и снова приходит всем.


def build_ticket_card(t: dict, status_line: str, extra: str = '') -> str:
    student = get_student(t['user_id']) or {}
    fio = html.escape(student.get('fio') or 'Неизвестно')
    user_link = f'<a href="tg://user?id={t["user_id"]}">{fio}</a>'
    username = f' (@{t["username"]})' if t.get('username') else ''
    question = t.get('question') or ''
    if len(question) > 3000:
        question = question[:3000] + '…'

    lines = [
        f'📩 <b>Обращение №{t["ticket_id"]}</b>',
        f'📂 <b>Тема:</b> {html.escape(t.get("topic") or "—")}',
        status_line,
        SEP,
        f'👤 <b>Студент:</b> {user_link}{username}',
    ]
    if student:
        lines += [
            f'🏛 <b>Институт:</b> {html.escape(unit_title(student.get("institute"), student.get("faculty")))}',
            f'🎓 <b>Уровень:</b> {html.escape(student.get("level") or "—")}, {student.get("course")} курс',
            f'📘 <b>Программа:</b> {html.escape(student.get("program") or "—")}',
            f'👥 <b>Группа:</b> <code>{html.escape(student.get("group_code") or "—")}</code>',
            f'🎖 <b>Роль:</b> {ROLES.get(student.get("role"), "не указана")}',
        ]
    lines += [
        f'🆔 <b>ID:</b> <code>{t["user_id"]}</code>',
        SEP,
    ]
    if t.get('faq_ref'):
        lines.append(f'📎 <b>Пришёл из FAQ, вопрос:</b> «{html.escape(t["faq_ref"])}»')
    lines.append(f'❓ <b>Вопрос:</b>\n{html.escape(question)}')
    if extra:
        lines += [SEP, extra]
    return '\n'.join(lines)


def kb_ticket_free(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='🕐 Взять в работу', callback_data=f'op_take:{ticket_id}'),
        InlineKeyboardButton(text='💬 Ответить', callback_data=f'op_answer:{ticket_id}'),
    ]])


def kb_ticket_own(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='💬 Ответить', callback_data=f'op_answer:{ticket_id}')],
        [InlineKeyboardButton(text='↩️ Вернуть в общую очередь', callback_data=f'op_release:{ticket_id}')],
    ])


def own_status_line(t: dict) -> str:
    if t['status'] == 'answering':
        return f'✍️ <b>Вы отвечаете</b> — ответить до {fmt_ts(t["deadline"])} (МСК)'
    return f'🕐 <b>В работе у вас</b> — ответить до {fmt_ts(t["deadline"])} (МСК)'


async def safe_edit(chat_id: int, message_id: int, text: str, kb=None) -> bool:
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=kb)
        return True
    except Exception as e:
        if 'message is not modified' in str(e):
            return True
        logging.warning(f'Не удалось изменить сообщение {message_id} у {chat_id}: {e}')
        return False


async def broadcast_ticket(ticket_id: int, note: str = ''):
    """Разослать свободный вопрос всем операторам (старые карточки заменяются новыми)."""
    t = get_ticket(ticket_id)
    if not t:
        return
    status_line = '🟢 <b>Свободен</b>' + (f'\n{note}' if note else '')
    text = build_ticket_card(t, status_line)
    old = get_ticket_messages(ticket_id)
    for op_id in OPERATORS:
        if op_id in old:
            try:
                await bot.delete_message(op_id, old[op_id])
            except Exception:
                pass
            drop_ticket_message(ticket_id, op_id)
        try:
            msg = await bot.send_message(op_id, text, reply_markup=kb_ticket_free(ticket_id))
            set_ticket_message(ticket_id, op_id, msg.message_id)
        except Exception as e:
            logging.error(f'Не удалось отправить вопрос №{ticket_id} оператору {op_id}: {e}')


async def hide_from_others(ticket_id: int, keep_op: int, who: str):
    """Убрать карточку вопроса у всех операторов, кроме keep_op."""
    for op_id, msg_id in get_ticket_messages(ticket_id).items():
        if op_id == keep_op:
            continue
        try:
            await bot.delete_message(op_id, msg_id)
        except Exception:
            # Telegram не даёт удалять сообщения старше 48 ч — тогда просто гасим кнопки
            await safe_edit(op_id, msg_id, f'🔒 Вопрос №{ticket_id} {who}.')
        drop_ticket_message(ticket_id, op_id)


async def show_own_card(t: dict, callback_message: types.Message | None = None):
    """Показать оператору его закреплённый вопрос с актуальным сроком."""
    op_id = t['assigned_to']
    text = build_ticket_card(t, own_status_line(t))
    if callback_message and await safe_edit(op_id, callback_message.message_id, text, kb_ticket_own(t['ticket_id'])):
        set_ticket_message(t['ticket_id'], op_id, callback_message.message_id)
        return
    msg = await bot.send_message(op_id, text, reply_markup=kb_ticket_own(t['ticket_id']))
    set_ticket_message(t['ticket_id'], op_id, msg.message_id)


async def handle_unavailable(callback: types.CallbackQuery, result: str, t: dict | None):
    if result == 'not_found':
        return await callback.answer('Обращение не найдено.', show_alert=True)
    if result == 'busy':
        await callback.answer(
            f'Этот вопрос уже у оператора: {operator_name(t["assigned_to"])}.', show_alert=True
        )
    else:
        await callback.answer('На этот вопрос уже ответили.', show_alert=True)
    try:
        await callback.message.delete()
    except Exception:
        await callback.message.edit_reply_markup(reply_markup=None)
    drop_ticket_message(t['ticket_id'], callback.from_user.id)


@dp.callback_query(F.data.startswith('op_take:'))
async def op_take(callback: types.CallbackQuery):
    op_id = callback.from_user.id
    if not is_operator(op_id):
        return await callback.answer('У вас нет прав оператора.', show_alert=True)
    ticket_id = int(callback.data.split(':', 1)[1])

    result, t = reserve_ticket(ticket_id, op_id, 'take')
    if result == 'already_own':
        return await callback.answer('Этот вопрос уже у вас в работе.')
    if result != 'ok':
        return await handle_unavailable(callback, result, t)

    await callback.answer(f'Вопрос №{ticket_id} ваш. Ответить до {fmt_ts(t["deadline"])} (МСК)')
    await hide_from_others(ticket_id, op_id, f'взял в работу: {operator_name(op_id)}')
    await show_own_card(t, callback.message)


@dp.callback_query(F.data.regexp(r'^(op_answer|reply_to):\d+$'))
async def op_answer(callback: types.CallbackQuery, state: FSMContext):
    # reply_to: — кнопки из старой версии бота, работают так же
    op_id = callback.from_user.id
    if not is_operator(op_id):
        return await callback.answer('У вас нет прав оператора.', show_alert=True)
    ticket_id = int(callback.data.split(':', 1)[1])

    result, t = reserve_ticket(ticket_id, op_id, 'answer')
    if result not in ('ok', 'own'):
        return await handle_unavailable(callback, result, t)

    await callback.answer()
    if result == 'ok':
        await hide_from_others(ticket_id, op_id, f'отвечает: {operator_name(op_id)}')
    await show_own_card(t, callback.message)

    await state.set_state(AdminReply.waiting_for_answer)
    await state.update_data(target_ticket_id=ticket_id)
    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='⬅️ Отменить ответ', callback_data=f'cancel_admin_reply:{ticket_id}')
    ]])
    await callback.message.answer(
        f'✍️ Введите ответ на обращение <b>№{ticket_id}</b> одним сообщением.\n'
        f'⏳ Срок: до <b>{fmt_ts(t["deadline"])}</b> (МСК)',
        reply_markup=cancel_kb,
    )


@dp.callback_query(F.data.startswith('op_release:'))
async def op_release(callback: types.CallbackQuery, state: FSMContext):
    op_id = callback.from_user.id
    ticket_id = int(callback.data.split(':', 1)[1])
    if not release_ticket(ticket_id, op_id):
        await callback.answer('Вопрос уже не закреплён за вами.', show_alert=True)
        return
    data = await state.get_data()
    if data.get('target_ticket_id') == ticket_id:
        await state.clear()
    await callback.answer('Вопрос вернулся в общую очередь')
    await broadcast_ticket(ticket_id, f'↩️ Возвращён в очередь оператором {operator_name(op_id)}')


@dp.callback_query(F.data.startswith('cancel_admin_reply'))
async def cancel_admin_reply(callback: types.CallbackQuery, state: FSMContext):
    op_id = callback.from_user.id
    data = await state.get_data()
    ticket_id = data.get('target_ticket_id')
    if ':' in callback.data:
        ticket_id = int(callback.data.split(':', 1)[1])
    await state.clear()
    await callback.answer('Отменено')

    t = get_ticket(ticket_id) if ticket_id else None
    if t and t['status'] == 'answering' and t['assigned_to'] == op_id:
        # Нажали «Ответить», но передумали — вопрос снова доступен всем
        release_ticket(ticket_id, op_id)
        await callback.message.edit_text(f'❌ Ответ отменён. Вопрос №{ticket_id} вернулся в общую очередь.')
        await broadcast_ticket(ticket_id, f'↩️ Оператор {operator_name(op_id)} отменил ответ')
    elif t and t['status'] == 'in_work' and t['assigned_to'] == op_id:
        await callback.message.edit_text(
            f'❌ Ввод ответа отменён. Вопрос №{ticket_id} остаётся у вас в работе '
            f'до {fmt_ts(t["deadline"])} (МСК).'
        )
    else:
        await callback.message.edit_text('❌ Отправка ответа отменена.')


@dp.message(AdminReply.waiting_for_answer, F.text)
async def send_admin_reply(message: types.Message, state: FSMContext):
    op_id = message.from_user.id
    data = await state.get_data()
    ticket_id = data.get('target_ticket_id')
    await state.clear()

    result, t = lock_for_answer(ticket_id, op_id) if ticket_id else ('not_found', None)
    if result == 'not_found':
        return await message.answer('❌ Обращение не найдено.')
    if result == 'busy':
        return await message.answer(
            f'⏰ Время на ответ по №{ticket_id} истекло, и вопрос уже взял '
            f'{operator_name(t["assigned_to"])}. Ответ не отправлен.'
        )
    if result == 'answered':
        return await message.answer(f'ℹ️ На обращение №{ticket_id} уже ответили. Ответ не отправлен.')

    answer_raw = message.text.strip()
    # Ответ приходит «ответом» на сообщение студента с вопросом. Если студент его удалил
    # (или обращение из старой версии бота) — сообщение просто придёт без привязки.
    reply_to = (
        ReplyParameters(message_id=t['question_msg_id'], allow_sending_without_reply=True)
        if t.get('question_msg_id') else None
    )
    try:
        await bot.send_message(
            chat_id=t['user_id'],
            reply_parameters=reply_to,
            text=(
                f'📩 <b>Оператор ответил на ваше обращение №{ticket_id}:</b>\n\n'
                f'{html.escape(answer_raw)}\n\n'
                f'{SEP}\n'
                '<i>Пожалуйста, оцените работу бота и качество ответа:</i>'
            ),
            reply_markup=get_rating_kb(ticket_id, f'Тикет_№{ticket_id}'),
        )
    except TelegramForbiddenError:
        # Студент заблокировал бота — закрываем вопрос, в зачёт не идёт
        finish_ticket(ticket_id, op_id, answer_raw, status='undelivered')
        await hide_from_others(ticket_id, op_id, 'закрыт: студент недоступен')
        return await message.answer(
            f'⚠️ Студент заблокировал бота — ответ по №{ticket_id} доставить нельзя. Вопрос закрыт.'
        )
    except Exception as e:
        return await message.answer(
            f'❌ Не удалось отправить ответ: {html.escape(str(e))}\n'
            'Вопрос остаётся за вами — нажмите «Ответить» на карточке и попробуйте ещё раз.'
        )

    finish_ticket(ticket_id, op_id, answer_raw)
    await hide_from_others(ticket_id, op_id, f'ответил: {operator_name(op_id)}')

    done = get_ticket(ticket_id)
    snippet = answer_raw if len(answer_raw) <= 600 else answer_raw[:600] + '…'
    card_text = build_ticket_card(
        done,
        f'✅ <b>Вы ответили</b> {fmt_ts(done["answered_at"])} (МСК)',
        f'💬 <b>Ваш ответ:</b>\n{html.escape(snippet)}',
    )
    msg_id = get_ticket_messages(ticket_id).get(op_id)
    if msg_id:
        await safe_edit(op_id, msg_id, card_text)
    drop_ticket_message(ticket_id, op_id)

    await message.answer(
        f'✅ Ответ по обращению <b>№{ticket_id}</b> отправлен студенту!\n'
        f'📊 Ваших ответов сегодня: <b>{count_answers(op_id, day_start_ts())}</b>'
    )


# --- ПРОСРОЧКА: ВОЗВРАТ ВОПРОСОВ В ОБЩУЮ ОЧЕРЕДЬ ---


async def process_expired():
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            'SELECT * FROM tickets WHERE status IN (?, ?) AND deadline <= ?',
            (*HELD_STATUSES, now_ts()),
        ).fetchall()]

    for t in rows:
        op_id = t['assigned_to']
        if not release_ticket(t['ticket_id'], op_id, event='expire'):
            continue
        ticket_id = t['ticket_id']
        logging.info(f'Вопрос №{ticket_id}: истёк срок у оператора {op_id}, возвращаем в очередь')

        # Сбрасываем у оператора режим ввода ответа, если он был на этом вопросе
        try:
            op_state = dp.fsm.get_context(bot=bot, chat_id=op_id, user_id=op_id)
            if (await op_state.get_data()).get('target_ticket_id') == ticket_id:
                await op_state.clear()
        except Exception:
            pass

        # Карточку просрочившего оператора гасим и оставляем у него как напоминание
        msg_id = get_ticket_messages(ticket_id).get(op_id)
        if msg_id:
            await safe_edit(
                op_id, msg_id,
                f'⏰ Вы не успели ответить на вопрос №{ticket_id} — он вернулся в общую очередь.',
            )
            drop_ticket_message(ticket_id, op_id)

        await broadcast_ticket(
            ticket_id, f'🔁 Вернулся в очередь: истекло время у оператора {operator_name(op_id)}'
        )


async def expiry_watcher():
    while True:
        try:
            await process_expired()
        except Exception:
            logging.exception('Ошибка при проверке просроченных вопросов')
        await asyncio.sleep(EXPIRE_CHECK_INTERVAL)


# --- СТАТИСТИКА ОПЕРАТОРОВ ---


def day_start_ts(days_ago: int = 0) -> int:
    start = datetime.now(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((start - timedelta(days=days_ago)).timestamp())


def count_answers(op_id: int, since: int = 0) -> int:
    with db() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM tickets WHERE status = 'answered' AND answered_by = ? AND answered_at >= ?",
            (op_id, since),
        ).fetchone()[0]


def build_stats_text(viewer_id: int) -> str:
    today, week, month = day_start_ts(), day_start_ts(6), day_start_ts(29)
    with db() as conn:
        answered = {
            r['answered_by']: dict(r) for r in conn.execute(
                """
                SELECT answered_by,
                       COUNT(*) AS total,
                       SUM(answered_at >= ?) AS today,
                       SUM(answered_at >= ?) AS week,
                       SUM(answered_at >= ?) AS month
                FROM tickets
                WHERE status = 'answered' AND answered_by IS NOT NULL
                GROUP BY answered_by
                """,
                (today, week, month),
            ).fetchall()
        }
        expired = dict(conn.execute(
            "SELECT operator_id, COUNT(*) FROM ticket_events WHERE event = 'expire' GROUP BY operator_id"
        ).fetchall())
        held = dict(conn.execute(
            'SELECT assigned_to, COUNT(*) FROM tickets WHERE status IN (?, ?) GROUP BY assigned_to',
            HELD_STATUSES,
        ).fetchall())
        free_count = conn.execute("SELECT COUNT(*) FROM tickets WHERE status = 'new'").fetchone()[0]

    op_ids = list(OPERATORS) + [i for i in answered if i not in OPERATORS]
    op_ids.sort(key=lambda i: (answered.get(i, {}).get('total', 0)), reverse=True)

    lines = [
        '📊 <b>Статистика операторов</b>',
        f'📥 Свободных вопросов: <b>{free_count}</b> · в работе: <b>{sum(held.values())}</b>',
        SEP,
    ]
    for pos, op_id in enumerate(op_ids, start=1):
        a = answered.get(op_id, {})
        me = ' ← вы' if op_id == viewer_id else ''
        lines.append(
            f'<b>{pos}. {html.escape(operator_name(op_id))}</b>{me} — ✅ <b>{a.get("total", 0)}</b>\n'
            f'    сегодня {a.get("today") or 0} · 7 дней {a.get("week") or 0} · 30 дней {a.get("month") or 0}\n'
            f'    🕐 в работе сейчас: {held.get(op_id, 0)} · ⏰ просрочено: {expired.get(op_id, 0)}'
        )
    lines.append('\n<i>Время — МСК. «Просрочено» — сколько раз вопрос вернулся в очередь по таймеру.</i>')
    return '\n'.join(lines)


# --- УНИВЕРСАЛЬНАЯ ОЦЕНКА РАБОТЫ БОТА (1-5 ЗВЕЗД) ---


@dp.callback_query(F.data.startswith('rate:'))
async def handle_star_rating(callback: types.CallbackQuery, state: FSMContext):
    _, context_id_str, stars_str, label = callback.data.split(':', 3)
    context_id = int(context_id_str)
    stars = int(stars_str)
    await callback.answer()

    if stars >= 4:
        save_rating(context_id, stars)
        await callback.message.edit_text(
            callback.message.html_text
            + f'\n\n✅ <b>Спасибо за оценку ({stars} ⭐)!</b>',
            reply_markup=get_main_menu_kb(),
        )
    else:
        await state.update_data(
            rate_ctx=context_id, rate_stars=stars, rate_label=label
        )
        await state.set_state(RatingForm.waiting_for_reason)

        reasons_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text='⏳ Долго отвечали',
                        callback_data='low_r:Долго отвечали',
                    )
                ],
                [
                    InlineKeyboardButton(
                        text='❓ Ответ не решил проблему',
                        callback_data='low_r:Ответ не решил проблему',
                    )
                ],
                [
                    InlineKeyboardButton(
                        text='😠 Ответили невежливо',
                        callback_data='low_r:Ответили невежливо',
                    )
                ],
                [
                    InlineKeyboardButton(
                        text='✍️ Другое (написать текстом)',
                        callback_data='low_r:custom',
                    )
                ],
                [
                    InlineKeyboardButton(
                        text='⬅️ Назад в меню', callback_data='back:main_menu'
                    )
                ],
            ]
        )
        await callback.message.edit_text(
            callback.message.html_text
            + f'\n\n⚠️ <b>Вы поставили {stars} ⭐.</b> Укажите, пожалуйста, причину:',
            reply_markup=reasons_kb,
        )


@dp.callback_query(RatingForm.waiting_for_reason, F.data.startswith('low_r:'))
async def handle_low_rating_btn(callback: types.CallbackQuery, state: FSMContext):
    reason = callback.data.split(':', 1)[1]
    await callback.answer()

    if reason == 'custom':
        await callback.message.edit_text(
            '✍️ Напишите пару слов текстом, что именно пошло не так:',
            reply_markup=back_kb('main_menu'),
        )
        return

    await finalize_low_rating(callback.message, callback.from_user, state, reason)


@dp.message(RatingForm.waiting_for_reason, F.text)
async def handle_low_rating_text(message: types.Message, state: FSMContext):
    await finalize_low_rating(message, message.from_user, state, message.text.strip())


async def finalize_low_rating(
    message: types.Message, user: types.User, state: FSMContext, reason: str
):
    data = await state.get_data()
    ctx_id = data['rate_ctx']
    stars = data['rate_stars']
    label = data['rate_label']

    save_rating(ctx_id, stars, reason)

    student = get_student(user.id)
    student_name = html.escape(student['fio']) if student else html.escape(user.full_name)

    alert = (
        f'🚨 <b>Проблемная оценка ({stars} ⭐)</b>\n'
        f'📌 <b>Раздел / Тикет:</b> {html.escape(label)}\n'
        f'💬 <b>Причина:</b> {html.escape(reason)}\n'
        f'👤 <b>Студент:</b> {student_name} (ID: <code>{user.id}</code>)'
    )
    ticket = get_ticket(ctx_id) if ctx_id > 0 else None
    if ticket and ticket.get('answered_by'):
        alert += f'\n🧑‍💼 <b>Оператор:</b> {html.escape(operator_name(ticket["answered_by"]))}'

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, alert)
        except Exception:
            pass

    await state.clear()
    await message.answer(
        '🙏 Спасибо за обратную связь! Мы передали информацию администратору для разбора.',
        reply_markup=get_main_menu_kb(),
    )


# --- ЗАГЛУШКА ОТ НЕКОРРЕКТНОГО ВВОДА (ФОТО / СТИКЕРЫ) ---


@dp.message(ProfileForm())
@dp.message(OperatorForm())
@dp.message(IdeaForm())
@dp.message(FeedbackForm())
@dp.message(RatingForm())
@dp.message(EditForm())
@dp.message(AdminReply())
async def invalid_media_warning(message: types.Message):
    await message.answer(
        '⚠️ Пожалуйста, отправьте ответ <b>текстовым сообщением</b>.',
        reply_markup=back_kb('main_menu'),
    )


async def main():
    init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    watcher = asyncio.create_task(expiry_watcher())
    try:
        await dp.start_polling(bot)
    finally:
        watcher.cancel()


if __name__ == '__main__':
    asyncio.run(main())
