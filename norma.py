# -*- coding: utf-8 -*-
"""
VK-бот для таблицы лидеров.

Беседа:
  - принимает заявку (полная или короткая форма), удаляет сообщение автора,
    публикует аккуратную форму с ВСЕМИ фото и кнопками
    Норма / Перенорма / Натяг / Расшифровка / Удалить заявку;
  - после вердикта сообщение становится:
        Заявка от — Имя Фамилия (кликабельно)

        Норма
Личка бота: /управление или /managment -> Неактив / Выговор / Предупреждение.

pip install vk_api gspread google-auth
"""
import base64
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import date

import gspread
import vk_api
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.keyboard import VkKeyboard, VkKeyboardColor
from vk_api.utils import get_random_id

# ===================== НАСТРОЙКИ =====================
# Пути не зависят от рабочей папки, из которой запущен процесс.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# На Bothost постоянные данные лежат в /app/data (переживают передеплой).
DATA_DIR = os.getenv("DATA_DIR") or ("/app/data" if os.path.isdir("/app/data") else BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)

CREDS_FILE = os.path.join(BASE_DIR, "service_account.json")


def _load_vk_token():
    """Токен VK: переменные окружения (Bothost) или token.txt рядом с ботом (локально)."""
    for name in ("VK_TOKEN", "BOT_TOKEN"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    token_path = os.path.join(BASE_DIR, "token.txt")
    try:
        with open(token_path, "r", encoding="utf-8") as f:
            value = f.read().strip()
        if value:
            return value
    except FileNotFoundError:
        pass
    for name in ("API_TOKEN", "TOKEN"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    raise RuntimeError(
        "Не задан токен VK: добавьте переменную окружения VK_TOKEN "
        "или положите token.txt рядом с norma.py"
    )


def _prepare_creds_file():
    """Файл ключа Google: service_account.json рядом с ботом/в data или переменные окружения."""
    data_file = os.path.join(DATA_DIR, "service_account.json")
    for path in (CREDS_FILE, data_file):
        if os.path.exists(path):
            return path
    b64 = (os.getenv("GOOGLE_CREDENTIALS_B64") or "").strip()
    raw = (os.getenv("GOOGLE_CREDENTIALS") or "").strip()
    if b64:
        try:
            payload = base64.b64decode(b64, validate=True)
        except Exception as e:
            raise RuntimeError(
                f"Переменная GOOGLE_CREDENTIALS_B64 повреждена (длина {len(b64)}): {e}. "
                "Загрузите service_account.json в папку data через «Файлы» в панели Bothost."
            )
    elif raw:
        payload = raw.encode("utf-8")
    else:
        raise RuntimeError(
            "Нет ключа Google: загрузите service_account.json в папку data через «Файлы» "
            "в панели Bothost или задайте переменную окружения GOOGLE_CREDENTIALS_B64"
        )
    try:
        json.loads(payload.decode("utf-8"))
    except Exception as e:
        raise RuntimeError(
            f"Ключ Google из переменной не похож на JSON (длина {len(b64 or raw)}): {e}. "
            "Загрузите service_account.json в папку data через «Файлы» в панели Bothost."
        )
    with open(data_file, "wb") as f:
        f.write(payload)
    return data_file


VK_TOKEN = _load_vk_token()
GROUP_ID = 244337529
SPREADSHEET_ID = "1LBXioY51K9aDUQs_LB1u7-kuf4_0WvvJ_UFeE5oLzlY"

# ВЛАДЕЛЬЦЫ: могут жать кнопки и выдавать доступ командой /addadmin
ALLOWED_IDS = {877246890, 764878888, 234310045}
ADMINS_FILE = os.path.join(DATA_DIR, "admins.json")

SCORES = {"norm": 3, "over": 5, "tight": 1}
VERDICT_TEXT = {"norm": "Норма", "over": "Перенорма", "tight": "Натяг"}
LEGEND = ("Норма = 3 балла\n"
          "Перенорма = 5 баллов\n"
          "Натяг = 1 балл\n"
          "Нет нормы = 0 баллов + предупреждение\n"
          "Неактив = -2 балла")
PENDING_FILE = os.path.join(DATA_DIR, "pending.json")

INACTIVE_VALUE = -2
PAGE_SIZE = 6
ALLOWED_ATTACHMENTS = {"photo", "video", "doc"}   # голосовые, стикеры и пр. пропускаем
PHOTO_BEFORE_SEC = 90   # фото, присланные отдельными сообщениями ДО текста заявки
WAIT_AFTER_SEC = 3      # ждём фото, которые придут сразу ПОСЛЕ текста
MANAGE_CMDS = {"/управление", "/management", "/managment"}

# Сокращения организаций -> как называется в таблице (колонка B)
ORG_ALIASES = {
    "арз": "Арзамасская ОПГ", "арзамасская": "Арзамасская ОПГ",
    "бат": "Батыревская ОПГ", "батыревская": "Батыревская ОПГ",
    "лыт": "Лытаркинская ОПГ", "лытаркинская": "Лытаркинская ОПГ",
}
# =====================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("normbot")

vk_session = vk_api.VkApi(token=VK_TOKEN, api_version="5.199")
vk = vk_session.get_api()
gc = gspread.service_account(filename=_prepare_creds_file())
spreadsheet = gc.open_by_key(SPREADSHEET_ID)

def load_state_file(path):
    """Читает JSON-файл состояния; если в DATA_DIR его ещё нет — берёт исходный из папки проекта."""
    candidates = [path]
    base_variant = os.path.join(BASE_DIR, os.path.basename(path))
    if base_variant not in candidates:
        candidates.append(base_variant)
    for p in candidates:
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            continue
    return None


lock = threading.Lock()
_loaded_pending = load_state_file(PENDING_FILE)
pending = _loaded_pending if isinstance(_loaded_pending, dict) else {}

manage_state = {}


def save_pending():
    with open(PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump(pending, f, ensure_ascii=False)


class BotError(Exception):
    pass


def describe_error(e):
    if isinstance(e, BotError):
        return str(e)
    if isinstance(e, gspread.exceptions.APIError):
        try:
            err = e.response.json().get("error", {})
            return f"{err.get('code')} {err.get('status')}: {err.get('message')}"
        except Exception:
            return str(e)
    return f"{type(e).__name__}: {e}"


# ---------------------- админы и команды ----------------------
_loaded_admins = load_state_file(ADMINS_FILE)
try:
    admins = set(_loaded_admins) if _loaded_admins else set()
except Exception:
    admins = set()


def save_admins():
    with open(ADMINS_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(admins), f)


def is_admin(uid):
    return uid in ALLOWED_IDS or uid in admins


def resolve_target(msg, args):
    rm = msg.get("reply_message")
    if rm and rm.get("from_id", 0) > 0:
        return rm["from_id"]
    fw = msg.get("fwd_messages") or []
    if fw and fw[0].get("from_id", 0) > 0:
        return fw[0]["from_id"]
    m = re.search(r"\[id(\d+)\|", args)
    if m:
        return int(m.group(1))
    args = args.strip()
    if not args:
        return None
    token = args.split()[0]
    token = re.sub(r"^https?://(m\.)?vk\.(com|ru)/", "", token).lstrip("@")
    if token.isdigit():
        return int(token)
    m = re.fullmatch(r"id(\d+)", token)
    if m:
        return int(m.group(1))
    try:
        return vk.users.get(user_ids=token)[0]["id"]
    except Exception:
        return None


def reply(peer_id, text, keyboard=None):
    kwargs = {"keyboard": keyboard} if keyboard else {}
    vk.messages.send(peer_ids=peer_id, random_id=get_random_id(),
                     message=text, disable_mentions=1, **kwargs)


def handle_command(msg, text):
    m = re.match(r"^\s*/(addadmin|deladmin|admins)(?:@\S+)?\b(.*)$", text, re.S | re.I)
    if not m:
        return False
    cmd, args = m.group(1).lower(), m.group(2)
    peer_id = msg["peer_id"]
    if msg["from_id"] not in ALLOWED_IDS:
        reply(peer_id, "У вас нет прав на эту команду")
        return True
    if cmd == "admins":
        ids = sorted(ALLOWED_IDS | admins)
        reply(peer_id, "Доступ к кнопкам:\n" + "\n".join(f"[id{i}|id{i}]" for i in ids))
        return True
    uid = resolve_target(msg, args)
    if not uid:
        reply(peer_id, "Не нашёл пользователя. Ответь командой на его сообщение "
                       "или укажи: /addadmin id")
        return True
    if cmd == "addadmin":
        admins.add(uid)
        save_admins()
        reply(peer_id, f"Доступ выдан: {user_name(uid)}")
    else:
        if uid in ALLOWED_IDS:
            reply(peer_id, "Владельца удалить нельзя")
        else:
            admins.discard(uid)
            save_admins()
            reply(peer_id, f"Доступ снят: {user_name(uid)}")
    return True


def clean_text(text):
    """Убирает строки «Заявка от ...», если сообщение бота переслали."""
    lines = [l for l in text.splitlines()
             if not re.match(r"^\s*Заявка от\b", l, re.I)
             and not re.search(r"—\s*Выставлен", l, re.I)]
    return "\n".join(lines).strip()


# ---------------------- парсинг заявки ----------------------
DATE_RE = re.compile(r"(\d{1,2})[./\-](\d{1,2})[./\-](\d{2,4})")
NICK_RE = re.compile(r"^\S+_\S+$")


def parse_date(text):
    m = DATE_RE.search(text or "")
    if not m:
        return None
    d, mth, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000
    try:
        return date(y, mth, d)
    except ValueError:
        return None


def get_field(text, n):
    """Значение пункта n. Работает и с полной формой
    ('1.Ваш Nick_Name: Mad_KiIler'), и с короткой ('1.Mad_KiIler')."""
    m = re.search(rf"(?im)^[ \t]*{n}[ \t]*[.)][ \t]*(.*?)[ \t]*$", text)
    if not m:
        return None
    val = m.group(1)
    if ":" in val:
        val = val.split(":", 1)[1]
    return val.strip() or None


def norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def resolve_org(org):
    o = norm(org)
    if not o:
        return org
    return ORG_ALIASES.get(o) or ORG_ALIASES.get(o.split()[0]) or org.strip()


def parse_request(text):
    nick = get_field(text, 1)
    d = parse_date(get_field(text, 2) or "")
    org = get_field(text, 3)
    if not (nick and d and org and NICK_RE.match(nick)):
        return None
    action = get_field(text, 4) or "Норма"
    proof = get_field(text, 5) or "сверху фото"
    return {
        "nick": nick,
        "date": d.isoformat(),
        "org": resolve_org(org),
        "action": action[:1].upper() + action[1:],
        "proof": proof,
    }


def build_form(data):
    d = date.fromisoformat(data["date"])
    return (
        f"1.Ваш Nick_Name: {data['nick']}\n"
        f"2.Число за которое вы подаете ответ: {d:%d.%m.%Y}\n"
        f"3.Ваша организация: {data['org']}\n"
        f"4.Что было сделано за день (Норма/Пере норма/Натяг): {data['action']}\n"
        f"5.Ваши доказательства: {data['proof']}"
    )


# ---------------------- работа с таблицей ----------------------
def sheet_period(ws):
    ds = [parse_date(x.group(0)) for x in DATE_RE.finditer(ws.title)]
    ds = [x for x in ds if x]
    return (ds[0], ds[1]) if len(ds) >= 2 else None


def sheet_header_dates(ws):
    """Даты из шапки листа успеваемости (название листа может быть устаревшим).
    Служебные листы (реестр, логи и т.п.) возвращают []."""
    data = ws.get_values("A1:AZ8")
    head = " ".join(norm(c) for row in data[:2] for c in row)
    if not ("выговор" in head and "предупрежд" in head):
        return []
    ds = []
    for row in data:
        for cell in row:
            cell = cell.strip()
            if DATE_RE.fullmatch(cell):
                d = parse_date(cell)
                if d and d not in ds:
                    ds.append(d)
    return sorted(ds)


def candidate_sheets(d):
    res = []
    for ws in spreadsheet.worksheets():
        p = sheet_period(ws)
        if p and p[0] <= d <= p[1]:
            res.append(ws)
            continue
        try:
            ds = sheet_header_dates(ws)
        except Exception as e:
            log.warning("не смог прочитать шапку листа %r: %s", ws.title, e)
            continue
        if ds and ds[0] <= d <= ds[-1]:
            res.append(ws)
    return res


def latest_sheet():
    best = None
    for ws in spreadsheet.worksheets():
        p = sheet_period(ws)
        try:
            ds = sheet_header_dates(ws)
        except Exception as e:
            log.warning("не смог прочитать шапку листа %r: %s", ws.title, e)
            ds = []
        if ds:
            last = ds[-1]
        elif p:
            last = p[1]
        else:
            continue
        if best is None or last > best[0]:
            best = (last, ws)
    if not best:
        raise BotError("не найден лист с периодом")
    return best[1]


def find_date_col(data, d):
    for r in range(min(8, len(data))):
        for c, cell in enumerate(data[r]):
            if parse_date(cell) == d and DATE_RE.fullmatch(cell.strip()):
                return c
    return None


def find_column_by_name(data, names):
    for r in range(min(5, len(data))):
        for c, cell in enumerate(data[r]):
            cell_norm = norm(cell)
            for name in names:
                if name in cell_norm:
                    return c
    return None


def find_block(data, nick):
    start = None
    for i, row in enumerate(data):
        if row and norm(row[0]) == norm(nick):
            start = i
            break
    if start is None:
        raise BotError(f"ник {nick} не найден в таблице")
    end = start + 1
    while end < len(data) and not (data[end] and data[end][0].strip()):
        end += 1
    return start, end


def find_row(data, nick, org):
    start, end = find_block(data, nick)
    o = norm(org)
    exact, loose = [], []
    for i in range(start, end):
        cell = norm(data[i][1]) if len(data[i]) > 1 else ""
        if not cell or not o:
            continue
        if cell == o:
            exact.append(i)
        elif (o in cell or cell in o
              or cell.split()[0][:3] == o.split()[0][:3]):
            loose.append(i)
    if exact:
        return exact[0]
    if len(loose) == 1:
        return loose[0]
    if end - start == 1:
        return start
    raise BotError(f"у {nick} не найдена организация «{org}»")


def write_raw(ws, row, col, text):
    """Запись строки как есть (чтобы '1/3' не превратилось в дату)."""
    a1 = gspread.utils.rowcol_to_a1(row + 1, col + 1)
    spreadsheet.values_update(
        f"'{ws.title}'!{a1}",
        params={"valueInputOption": "RAW"},
        body={"values": [[text]]},
    )


def write_score(nick, iso_date, org, value):
    d = date.fromisoformat(iso_date)
    sheets = candidate_sheets(d)
    if not sheets:
        raise BotError(f"нет листа с периодом для {d:%d.%m.%Y}")
    for ws in sheets:
        data = ws.get_all_values()
        col = find_date_col(data, d)
        if col is None:
            continue
        row = find_row(data, nick, org)
        try:
            ws.update_cell(row + 1, col + 1, value)
        except gspread.exceptions.APIError as e:
            log.warning("update_cell не прошёл (%s), пробую как текст", e)
            write_raw(ws, row, col, str(value))
        log.info("%s | %s | %s -> %s (лист %s)", nick, iso_date, org, value, ws.title)
        return
    raise BotError(f"дата {d:%d.%m.%Y} не найдена в шапке листа")


def write_reprimand(nick, org, count, mode):
    """Прибавляет выговор (X/3) или предупреждение (X/2) на последнем листе."""
    ws = latest_sheet()
    data = ws.get_all_values()
    if mode == "vg":
        names, default_max = ["выговор"], 3
    else:
        names, default_max = ["предупрежден"], 2

    col = find_column_by_name(data, names)
    if col is None:
        raise BotError(f"не найден столбец «{MODE_NAME[mode]}»")
    row = find_row(data, nick, org)
    cell = data[row][col] if len(data[row]) > col else ""

    m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", cell)
    current, max_val = (int(m.group(1)), int(m.group(2))) if m else (0, default_max)
    new_val = min(current + count, max_val)
    new_text = f"{new_val}/{max_val}"
    write_raw(ws, row, col, new_text)
    log.info("%s | %s -> %s: %s -> %s (лист %s)", nick, org, mode, cell, new_text, ws.title)
    return new_text


def list_nicks(data):
    """Ники лидеров (всё ниже строки «Лидеры...»; руководство не включается)."""
    seen, res, started = set(), [], False
    for row in data:
        v = row[0].strip() if row else ""
        if not started and any(norm(c).startswith("лидеры") for c in row):
            started = True
            continue
        if started and v and NICK_RE.match(v) and v not in seen:
            seen.add(v)
            res.append(v)
    return res


def block_orgs(data, nick):
    start, end = find_block(data, nick)
    orgs = []
    for i in range(start, end):
        c = data[i][1].strip() if len(data[i]) > 1 else ""
        if c and c not in orgs:
            orgs.append(c)
    return orgs


# ---------------------- VK: заявки ----------------------
def build_keyboard(key):
    kb = VkKeyboard(inline=True)
    kb.add_callback_button("Норма", VkKeyboardColor.POSITIVE, {"k": key, "a": "norm"})
    kb.add_callback_button("Перенорма", VkKeyboardColor.PRIMARY, {"k": key, "a": "over"})
    kb.add_line()
    kb.add_callback_button("Натяг", VkKeyboardColor.SECONDARY, {"k": key, "a": "tight"})
    kb.add_callback_button("Расшифровка", VkKeyboardColor.SECONDARY, {"k": key, "a": "info"})
    kb.add_line()
    kb.add_callback_button("Удалить заявку", VkKeyboardColor.NEGATIVE, {"k": key, "a": "del"})
    return kb.get_keyboard()


def attachments_to_str(attachments):
    """Все вложения (все фото) в виде строки для messages.send, максимум 10."""
    out = []
    for att in attachments or []:
        t = att.get("type")
        if t not in ALLOWED_ATTACHMENTS:
            continue
        o = att.get(t, {})
        if "owner_id" not in o or "id" not in o:
            continue
        s = f"{t}{o['owner_id']}_{o['id']}"
        if o.get("access_key"):
            s += f"_{o['access_key']}"
        out.append(s)
    return ",".join(out[:10])


def full_attachments(msg):
    """Все вложения сообщения. В событии long poll список может прийти неполным,
    поэтому дополнительно запрашиваем сообщение целиком (до его удаления)."""
    atts = msg.get("attachments") or []
    try:
        r = vk.messages.getByConversationMessageId(
            peer_id=msg["peer_id"],
            conversation_message_ids=msg["conversation_message_id"],
            group_id=GROUP_ID,
        )
        items = r.get("items") or []
        if items:
            full = items[0].get("attachments") or []
            if len(full) > len(atts):
                atts = full
    except Exception as e:
        log.warning("getByConversationMessageId: %s", e)
    log.info("Вложений в событии: %s, всего найдено: %s",
             len(msg.get("attachments") or []), len(atts))
    return atts


def user_name(uid):
    try:
        u = vk.users.get(user_ids=uid)[0]
        return f"[id{uid}|{u['first_name']} {u['last_name']}]"
    except Exception:
        return f"[id{uid}|автор]"


def delete_message(peer_id, cmids):
    if isinstance(cmids, (list, tuple)):
        cmids = ",".join(str(c) for c in cmids)
    for kwargs in ({"group_id": GROUP_ID}, {}):
        try:
            vk.messages.delete(peer_id=peer_id, cmids=cmids, delete_for_all=1, **kwargs)
            return True
        except Exception as e:
            log.warning("не удалось удалить сообщение (%s): %s", kwargs, e)
    return False


photo_buffer = {}   # (peer_id, user_id) -> [{"t", "cmid", "atts"}]


def remember_photos(msg):
    """Сообщение только с фото (без текста): запоминаем, вдруг следом придёт заявка."""
    atts = full_attachments(msg)
    if not attachments_to_str(atts):
        return
    now = time.time()
    key = (msg["peer_id"], msg["from_id"])
    with lock:
        lst = [it for it in photo_buffer.get(key, []) if now - it["t"] < 300]
        lst.append({"t": now, "cmid": msg["conversation_message_id"], "atts": atts})
        photo_buffer[key] = lst


def handle_new_message(msg):
    if msg.get("from_id", 0) < 0:
        return
    text = msg.get("text") or ""

    if msg["peer_id"] < 2000000000:
        return handle_dm(msg, text)

    log.info("Сообщение в беседе %s от %s: %r", msg["peer_id"], msg["from_id"], text[:500])

    if handle_command(msg, text):
        return
    cleaned = clean_text(text)
    data = parse_request(cleaned)
    if not data:
        if text.strip():
            log.info("Заявка НЕ распознана: %r", cleaned[:500])
        if not text.strip() and msg.get("attachments"):
            remember_photos(msg)
        return

    own = full_attachments(msg)
    timer = threading.Timer(WAIT_AFTER_SEC, finalize_request, args=(msg, data, own))
    timer.daemon = True
    timer.start()


def finalize_request(msg, data, own_atts):
    """Собирает фото из самой заявки + из соседних сообщений автора
    (до и сразу после текста), удаляет их и публикует одну карточку."""
    try:
        peer_id, uid = msg["peer_id"], msg["from_id"]
        now = time.time()
        with lock:
            items = photo_buffer.pop((peer_id, uid), [])
        items = [it for it in items if now - it["t"] <= PHOTO_BEFORE_SEC + WAIT_AFTER_SEC]

        parts = [(msg["conversation_message_id"], own_atts)]
        parts += [(it["cmid"], it["atts"]) for it in items]
        parts.sort(key=lambda x: x[0])
        all_atts = [a for _, atts in parts for a in atts]
        cmids = [c for c, _ in parts]
        attachments = attachments_to_str(all_atts)
        log.info("Заявка %s: сообщений %s, вложений %s", data["nick"], len(cmids), len(all_atts))

        key = uuid.uuid4().hex[:12]
        body = build_form(data)
        send_args = dict(
            peer_ids=peer_id,
            random_id=get_random_id(),
            message=body,
            keyboard=build_keyboard(key),
            disable_mentions=1,
        )
        try:
            vk.messages.send(**send_args, **({"attachment": attachments} if attachments else {}))
        except Exception:
            log.exception("не удалось отправить с вложениями, отправляю без них")
            attachments = ""
            send_args["random_id"] = get_random_id()
            vk.messages.send(**send_args)

        if not delete_message(peer_id, cmids):
            log.error("Сообщение НЕ удалено. Сделай бота администратором беседы!")
        with lock:
            pending[key] = {
                **data,
                "body": body,
                "attachment": attachments,
                "mention": user_name(uid),
            }
            save_pending()
    except Exception:
        log.exception("ошибка публикации заявки")


def answer_event(event_obj, text=None):
    kwargs = {}
    if text:
        kwargs["event_data"] = json.dumps({"type": "show_snackbar", "text": text[:90]})
    try:
        vk.messages.sendMessageEventAnswer(
            event_id=event_obj["event_id"],
            user_id=event_obj["user_id"],
            peer_id=event_obj["peer_id"],
            **kwargs,
        )
    except Exception as e:
        log.warning("answer_event: %s", e)


def handle_event(obj):
    payload = obj["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    log.info("Нажата кнопка от id%s: %s", obj.get("user_id"), payload)

    if "m" in payload:
        return handle_manage(obj, payload)

    action, key = payload.get("a"), payload.get("k")

    if action == "info":
        return answer_event(obj, LEGEND.replace("\n", "; "))

    if not is_admin(obj["user_id"]):
        return answer_event(obj, "У вас нет прав нажимать эти кнопки")

    with lock:
        req = pending.get(key)
    if not req:
        return answer_event(obj, "Заявка уже обработана")

    if action == "del":
        with lock:
            pending.pop(key, None)
            save_pending()
        if not delete_message(obj["peer_id"], obj["conversation_message_id"]):
            vk.messages.edit(
                peer_id=obj["peer_id"],
                conversation_message_id=obj["conversation_message_id"],
                message="Заявка удалена",
                keyboard=json.dumps({"buttons": [], "inline": True}),
            )
        return answer_event(obj, "Заявка удалена")

    try:
        write_score(req["nick"], req["date"], req["org"], SCORES[action])
    except Exception as e:
        log.exception("ошибка записи")
        return answer_event(obj, describe_error(e))

    with lock:
        pending.pop(key, None)
        save_pending()

    kwargs = {"attachment": req["attachment"]} if req.get("attachment") else {}
    vk.messages.edit(
        peer_id=obj["peer_id"],
        conversation_message_id=obj["conversation_message_id"],
        message=(f"Заявка от — {req['mention']}\n\n{VERDICT_TEXT[action]}\n\n"
                 f"Рассмотрел: {user_name(obj['user_id'])}"),
        keyboard=json.dumps({"buttons": [], "inline": True}),
        keep_forward_messages=1,
        disable_mentions=1,
        **kwargs,
    )
    answer_event(obj, "Готово")


# ---------------------- VK: управление в личке ----------------------
MODE_NAME = {"in": "Неактив", "vg": "Выговор", "pr": "Предупреждение"}
MENU_TEXT = "Управление таблицей лидеров!\n\nВыберите действие:"


def menu_keyboard():
    kb = VkKeyboard(inline=True)
    kb.add_callback_button("Неактив", VkKeyboardColor.PRIMARY, {"m": "t", "t": "in"})
    kb.add_callback_button("Выговор", VkKeyboardColor.NEGATIVE, {"m": "t", "t": "vg"})
    kb.add_line()
    kb.add_callback_button("Предупреждение", VkKeyboardColor.SECONDARY, {"m": "t", "t": "pr"})
    return kb.get_keyboard()


def cancel_keyboard():
    kb = VkKeyboard(inline=True)
    kb.add_callback_button("Отмена", VkKeyboardColor.NEGATIVE, {"m": "menu"})
    return kb.get_keyboard()


def count_keyboard():
    kb = VkKeyboard(inline=True)
    for n in (1, 2, 3):
        kb.add_callback_button(str(n), VkKeyboardColor.PRIMARY, {"m": "c", "c": n})
    kb.add_line()
    kb.add_callback_button("Отмена", VkKeyboardColor.NEGATIVE, {"m": "menu"})
    return kb.get_keyboard()


def nicks_keyboard(nicks, page):
    pages = max(1, (len(nicks) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = nicks[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    kb = VkKeyboard(inline=True)
    for j, nick in enumerate(chunk):
        if j and j % 2 == 0:
            kb.add_line()
        kb.add_callback_button(nick[:40], VkKeyboardColor.PRIMARY,
                               {"m": "n", "i": page * PAGE_SIZE + j})
    if pages > 1:
        kb.add_line()
        kb.add_callback_button("Назад", VkKeyboardColor.SECONDARY,
                               {"m": "p", "p": (page - 1) % pages})
        kb.add_callback_button("Вперед", VkKeyboardColor.SECONDARY,
                               {"m": "p", "p": (page + 1) % pages})
    kb.add_line()
    kb.add_callback_button("В меню", VkKeyboardColor.NEGATIVE, {"m": "menu"})
    return kb.get_keyboard(), page, pages


def orgs_keyboard(orgs):
    kb = VkKeyboard(inline=True)
    for j, o in enumerate(orgs[:6]):
        if j:
            kb.add_line()
        kb.add_callback_button(o[:40], VkKeyboardColor.PRIMARY, {"m": "o", "i": j})
    kb.add_line()
    kb.add_callback_button("В меню", VkKeyboardColor.NEGATIVE, {"m": "menu"})
    return kb.get_keyboard()


def edit_msg(obj, text, keyboard):
    vk.messages.edit(
        peer_id=obj["peer_id"],
        conversation_message_id=obj["conversation_message_id"],
        message=text,
        keyboard=keyboard,
        disable_mentions=1,
    )


def show_nicks(obj, st, page):
    kb, page, pages = nicks_keyboard(st["nicks"], page)
    edit_msg(obj, f"{MODE_NAME[st['mode']]}\nВыберите никнейм (стр. {page + 1}/{pages}):", kb)


def ask_dates(obj, st):
    st["await"] = True
    org = f" ({st['org']})" if st.get("org") else ""
    edit_msg(
        obj,
        f"{MODE_NAME[st['mode']]}: {st['nick']}{org}\n\n"
        "Напишите дату, за которую нужно выставить. Можно несколько через запятую:\n"
        "01.11.26, 02.11.26, 03.11.26\n"
        "Год можно писать и полностью: 01.11.2026",
        cancel_keyboard(),
    )


def ask_count(obj, st):
    st["await"] = False
    org = f" ({st['org']})" if st.get("org") else ""
    edit_msg(obj, f"{MODE_NAME[st['mode']]}: {st['nick']}{org}\n\nСколько добавить?",
             count_keyboard())


def next_step(obj, st):
    if st["mode"] in ("vg", "pr"):
        ask_count(obj, st)
    else:
        ask_dates(obj, st)


def handle_manage(obj, payload):
    uid = obj["user_id"]
    if not is_admin(uid):
        return answer_event(obj, "У вас нет прав")
    m = payload.get("m")

    try:
        if m == "menu":
            manage_state.pop(uid, None)
            edit_msg(obj, MENU_TEXT, menu_keyboard())
            return answer_event(obj)

        if m == "t":
            ws = latest_sheet()
            nicks = list_nicks(ws.get_all_values())
            if not nicks:
                return answer_event(obj, "В таблице не нашёл ников")
            st = {"mode": payload["t"], "nicks": nicks, "ws": ws.title}
            manage_state[uid] = st
            show_nicks(obj, st, 0)
            return answer_event(obj)

        st = manage_state.get(uid)
        if not st:
            edit_msg(obj, MENU_TEXT, menu_keyboard())
            return answer_event(obj, "Сессия устарела, начните заново")

        if m == "p":
            show_nicks(obj, st, int(payload["p"]))
            return answer_event(obj)

        if m == "n":
            nick = st["nicks"][int(payload["i"])]
            st["nick"] = nick
            orgs = block_orgs(spreadsheet.worksheet(st["ws"]).get_all_values(), nick)
            if len(orgs) > 1:
                st["orgs"] = orgs
                edit_msg(obj, f"{nick}\nВыберите организацию:", orgs_keyboard(orgs))
            else:
                st["org"] = orgs[0] if orgs else ""
                next_step(obj, st)
            return answer_event(obj)

        if m == "o":
            st["org"] = st["orgs"][int(payload["i"])]
            next_step(obj, st)
            return answer_event(obj)

        if m == "c":
            count = int(payload["c"])
            new_val = write_reprimand(st["nick"], st.get("org", ""), count, st["mode"])
            manage_state.pop(uid, None)
            edit_msg(
                obj,
                f"{MODE_NAME[st['mode']]}: {st['nick']} — добавлено {count}, теперь {new_val}"
                f"\n\n{MENU_TEXT}",
                menu_keyboard(),
            )
            return answer_event(obj, "Готово")

    except Exception as e:
        log.exception("ошибка управления")
        answer_event(obj, describe_error(e))


def apply_marks(st, dates):
    lines = []
    for d in dates:
        try:
            write_score(st["nick"], d.isoformat(), st.get("org", ""), INACTIVE_VALUE)
            lines.append(f"{d:%d.%m.%Y}: готово")
        except Exception as e:
            log.exception("ошибка записи")
            lines.append(f"{d:%d.%m.%Y}: ошибка, {describe_error(e)}")
    return lines


def handle_dm(msg, text):
    uid = msg["from_id"]
    peer_id = msg["peer_id"]
    log.info("ЛС от %s: %r", uid, text[:300])
    cmd = text.strip().split("@")[0].lower() if text.strip().startswith("/") else ""

    if cmd in MANAGE_CMDS:
        if not is_admin(uid):
            return reply(peer_id, "У вас нет прав на эту команду")
        manage_state.pop(uid, None)
        return reply(peer_id, MENU_TEXT, menu_keyboard())

    if handle_command(msg, text):
        return

    st = manage_state.get(uid)
    if not (st and st.get("await") and is_admin(uid)):
        return

    dates, seen = [], set()
    for mt in DATE_RE.finditer(text):
        d = parse_date(mt.group(0))
        if d and d not in seen:
            seen.add(d)
            dates.append(d)
    if not dates:
        return reply(peer_id, "Не понял дату. Напишите, например: 01.11.26, 02.11.26",
                     cancel_keyboard())

    lines = apply_marks(st, dates)
    manage_state.pop(uid, None)
    reply(peer_id,
          f"{MODE_NAME[st['mode']]}: {st['nick']}\n" + "\n".join(lines) + f"\n\n{MENU_TEXT}",
          menu_keyboard())


def main():
    while True:
        try:
            longpoll = VkBotLongPoll(vk_session, GROUP_ID)
            log.info("Бот запущен")
            for event in longpoll.listen():
                try:
                    if event.type == VkBotEventType.MESSAGE_NEW:
                        handle_new_message(event.obj.message)
                    elif event.type == VkBotEventType.MESSAGE_EVENT:
                        handle_event(event.obj)
                except Exception:
                    log.exception("ошибка обработки события")
        except Exception:
            log.exception("longpoll упал, перезапуск через 5 сек")
            time.sleep(5)


if __name__ == "__main__":
    main()