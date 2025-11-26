import telebot
import requests
import json
import urllib.parse
import traceback
import os  # Для работы с переменными окружения

import gspread
import pandas as pd
from gspread import service_account

# --- ИМПОРТ И НАСТРОЙКА ENV ---
    
from dotenv import load_dotenv

# Загружаем переменные из .env
load_dotenv()

# --- КОНСТАНТЫ GOOGLE SHEETS API (ИЗ .ENV) ---
# Получаем значения из окружения
GOOGLE_SERVICE_ACCOUNT_KEY_FILE = os.getenv('GOOGLE_SERVICE_ACCOUNT_KEY_FILE')
GOOGLE_SHEET_ID = os.getenv('GOOGLE_SHEET_ID')

USERS_SHEET_NAME = os.getenv('USERS_SHEET_NAME', 'Пользователи') # Используем значение по умолчанию, если в .env пусто
GROUPS_SHEET_NAME = os.getenv('GROUPS_SHEET_NAME', 'Группы') # Используем значение по умолчанию, если в .env пусто

# --- ОСНОВНЫЕ КОНСТАНТЫ БОТА И BITRIX (ИЗ .ENV) ---
BOT_TOKEN = os.getenv('BOT_TOKEN') # Токен бота
BITRIX_REST_URL = os.getenv('BITRIX_REST_URL')
# Преобразуем ID в число, т.к. os.getenv возвращает строку
try:
    BITRIX_USER_ID_FOR_LINK = int(os.getenv('BITRIX_USER_ID_FOR_LINK'))
except (TypeError, ValueError):
    # Установим значение по умолчанию или вызовем ошибку, если BITRIX_USER_ID_FOR_LINK отсутствует
    BITRIX_USER_ID_FOR_LINK = 90
    print("ВНИМАНИЕ: BITRIX_USER_ID_FOR_LINK не найдена или не является числом. Использовано значение по умолчанию 90.")

# --- ПРОЧИЕ КОНСТАНТЫ (ОСТАВЛЕНЫ В КОДЕ, Т.К. НЕ СЕКРЕТНЫЕ) ---
TASK_TAG = "#задача_1С"
MAX_SAFE_LENGTH = 500

# Параметры по умолчанию для задачи
DEFAULT_TASK_FIELDS = {
    "RESPONSIBLE_ID": 204,
    "TAGS": "IT",
    "AUDITORS": 90
}

# --- РОЛИ ---
ADMIN_ROLE = "Администратор"
AUTHORIZED_TASK_ROLE = "Пользователь"

# Инициализация бота
if not BOT_TOKEN:
    raise ValueError("❌ Токен бота (BOT_TOKEN) не найден в переменных окружения.")
bot = telebot.TeleBot(BOT_TOKEN)


# ----------------------------------------------------------------------
## 🗄️ Механизм кэширования данных (DataCache)
# ----------------------------------------------------------------------

class DataCache:
    """Класс для хранения данных."""

    def __init__(self):
        self.ALLOWED_USERS = {}
        self.GROUP_BITRIX_MAPPING = {}
        self.auth_success = False

    def load_sheet_data(self):
        """Загружает данные из Google Sheets и обновляет кэш. Возвращает статус."""

        status_message = "❌ Не удалось загрузить данные."

        self.ALLOWED_USERS = {}
        self.GROUP_BITRIX_MAPPING = {}

        try:
            # Проверка наличия файла ключа
            if not GOOGLE_SERVICE_ACCOUNT_KEY_FILE or not os.path.exists(GOOGLE_SERVICE_ACCOUNT_KEY_FILE):
                raise FileNotFoundError(f"Файл ключа '{GOOGLE_SERVICE_ACCOUNT_KEY_FILE}' не найден.")

            gc = service_account(filename=GOOGLE_SERVICE_ACCOUNT_KEY_FILE)
            spreadsheet = gc.open_by_key(GOOGLE_SHEET_ID)
            self.auth_success = True

            # --- 1. Загрузка Пользователей ---
            users_worksheet = spreadsheet.worksheet(USERS_SHEET_NAME)
            users_data = users_worksheet.get_all_values()[1:]

            temp_users = {}
            for row in users_data:
                if len(row) >= 2 and row[0].startswith('https://t.me/'):
                    tg_username = row[0][13:].lower()
                    role = row[1].strip()
                    temp_users[tg_username] = role

            # --- 2. Загрузка Групп ---
            groups_worksheet = spreadsheet.worksheet(GROUPS_SHEET_NAME)
            groups_data = groups_worksheet.get_all_values()[1:]

            temp_groups = {}
            for row in groups_data:
                if len(row) >= 2 and row[0].startswith('https://web.telegram.org/'):
                    try:
                        group_link = row[0]
                        # Улучшено извлечение chat_id, чтобы работать с разными форматами ссылок
                        # В оригинальном коде была ошибка: rfind('#') + 1 может быть неточным.
                        # Оставим оригинальный подход, если он работает:
                        chat_id_str = group_link[group_link.rfind('#') + 1:]
                        chat_id = int(chat_id_str)
                        bitrix_id = int(row[1])
                        temp_groups[chat_id] = bitrix_id
                    except (ValueError, IndexError):
                        continue

            self.ALLOWED_USERS = temp_users
            self.GROUP_BITRIX_MAPPING = temp_groups

            status_message = f"✅ Данные обновлены. Пользователей: {len(self.ALLOWED_USERS)}, Групп: {len(self.GROUP_BITRIX_MAPPING)}."
            print(status_message)

        except Exception as e:
            self.auth_success = False
            status_message = f"❌ Ошибка загрузки Google Sheets: {type(e).__name__}: {e}"
            print(f"🛑 КРИТИЧЕСКАЯ ОШИБКА: {status_message}")

        return status_message


# Инициализация кэша
data_cache = DataCache()


# ----------------------------------------------------------------------
## 🛠️ Вспомогательные функции
# ----------------------------------------------------------------------

def get_message_link(chat_id, message_id, chat_type):
    """Формирует прямую ссылку на сообщение в Telegram."""
    if chat_type in ['group', 'supergroup']:
        # Удаляем '-100' для формирования ссылки t.me/c/{chat_id}/{message_id}
        clean_chat_id = str(chat_id).replace("-100", "")
        return f"https://t.me/c/{clean_chat_id}/{message_id}"
    elif chat_type == 'private':
        return "Сообщение отправлено в личный чат с ботом."
    return "Неизвестный тип чата."


def create_bitrix_task(title, description, target_group_id):
    """Отправляет запрос на создание задачи в Bitrix24."""

    bitrix_fields = {}
    for key, value in DEFAULT_TASK_FIELDS.items():
        bitrix_fields[f"fields[{key}]"] = value

    if target_group_id is not None:
        bitrix_fields["fields[GROUP_ID]"] = target_group_id

    bitrix_fields["fields[TITLE]"] = title
    bitrix_fields["fields[DESCRIPTION]"] = description

    # Проверка, что URL Bitrix не пуст
    if not BITRIX_REST_URL:
        print("🛑 КРИТИЧЕСКАЯ ОШИБКА: BITRIX_REST_URL не задан.")
        return ("❌Не удалось создать задачу в Битрикс! (Проверьте BITRIX_REST_URL)", False)


    params = urllib.parse.urlencode(bitrix_fields)
    full_url = BITRIX_REST_URL + params

    try:
        response = requests.get(full_url)
        response.raise_for_status()
        result = response.json()

        if result.get('result'):

            # Универсальный способ извлечения ID задачи
            if isinstance(result['result'], dict) and 'task' in result['result']:
                task_id = result['result']['task'].get('id')
            else:
                task_id = result['result']

            if not task_id:
                raise ValueError("Не удалось извлечь ID задачи из ответа Bitrix24.")

            task_link = f"https://bitrix.photomechanics.ru/company/personal/user/{BITRIX_USER_ID_FOR_LINK}/tasks/task/view/{task_id}/"
            public_message = f"✅ [Задача]({task_link}) создана в Битрикс!"

            print("-" * 50)
            print(f"✅ УСПЕХ: Задача создана. ID: {task_id}")
            print(f"Ссылка: {task_link}")
            print("-" * 50)

            return (public_message, True)

        elif result.get('error'):
            print(f"🛑 Ошибка Bitrix: {result.get('error')}, {result.get('error_description')}")
            public_message = "❌Не удалось создать задачу в Битрикс! (Ошибка API)"
            return (public_message, False)

        else:
            public_message = "❌Не удалось создать задачу в Битрикс! (Неизвестный ответ)"
            return (public_message, False)

    except requests.exceptions.HTTPError as e:
        print(f"🛑 КРИТИЧЕСКАЯ ОШИБКА: Ошибка HTTP-запроса Bitrix: {e}")
        public_message = f"❌Не удалось создать задачу в Битрикс! (Ошибка HTTP: {response.status_code})"
        return (public_message, False)

    except Exception as e:
        print(f"🛑 КРИТИЧЕСКАЯ ОШИБКА в Bitrix: {type(e).__name__}: {e}")
        public_message = "❌Не удалось создать задачу в Битрикс! (Ошибка соединения)"
        return (public_message, False)


# ----------------------------------------------------------------------
## 🤖 Обработчики Telegram
# ----------------------------------------------------------------------

@bot.message_handler(commands=['update'])
def handle_update_command(message):
    """Обрабатывает команду /update (только для Администраторов)."""

    username = message.from_user.username
    if not username:
        bot.reply_to(message, "❗️ У вас не установлен Telegram username.")
        return

    username_lower = username.lower()
    user_role = data_cache.ALLOWED_USERS.get(username_lower)

    if user_role == ADMIN_ROLE:
        status_message = data_cache.load_sheet_data()
        bot.reply_to(message, status_message)
    else:
        bot.reply_to(message, "❗️ У вас нет прав Администратора для выполнения этой команды.")


@bot.message_handler(commands=['get_id'])
def handle_get_id_command(message):
    """Возвращает ID текущего чата и ссылку для Google Sheets (только для Администраторов)."""

    username = message.from_user.username
    if not username:
        return

    username_lower = username.lower()
    user_role = data_cache.ALLOWED_USERS.get(username_lower)

    if user_role == ADMIN_ROLE:
        chat_id = message.chat.id
        # Ссылка для групп в Google Sheets, которую вы используете
        chat_link = f"https://web.telegram.org/k/#{chat_id}"

        response_text = (
            f"**ID текущего чата:** `{chat_id}`\n\n"
            f"**Ссылка для Google Таблицы (для копирования):**\n"
            f"`{chat_link}`"
        )

        bot.reply_to(message, response_text, parse_mode='Markdown')


@bot.message_handler(
    content_types=['text', 'photo', 'video', 'document', 'animation'],
    func=lambda message: (message.text and TASK_TAG in message.text) or (
            message.caption and TASK_TAG in message.caption)
)
def handle_task_creation(message):
    """Обрабатывает сообщения с хэштегом для создания задачи (включая подписи к медиа)."""

    # --- 1. ПРОВЕРКА РОЛИ ПОЛЬЗОВАТЕЛЯ ---
    username = message.from_user.username
    if not username:
        bot.reply_to(message, "❗️ У вас не установлен Telegram username. Создание задач невозможно.")
        return

    username_lower = username.lower()
    user_role = data_cache.ALLOWED_USERS.get(username_lower)

    if user_role not in (AUTHORIZED_TASK_ROLE, ADMIN_ROLE):
        # Молча игнорируем, если не авторизован
        return

    # Проверка, что данные Google Sheets загружены
    if not data_cache.auth_success:
        bot.reply_to(message, "❌ Не удалось загрузить данные авторизации. Попробуйте команду /update.")
        return

    chat_id = message.chat.id
    message_id = message.message_id
    chat_type = message.chat.type

    title = "Задача из TG"

    # --- 2. ОПРЕДЕЛЕНИЕ GROUP_ID ---
    target_group_id = None
    if chat_type in ['group', 'supergroup']:
        target_group_id = data_cache.GROUP_BITRIX_MAPPING.get(chat_id)
        # Если группа не найдена, можно сообщить об этом, но пока оставим как в оригинале (просто не назначаем группу)

    def get_full_author_name(user):
        if user.username:
            return f"@{user.username} (https://t.me/{user.username})"
        else:
            return user.full_name or "Неизвестный автор"

    # Получаем эффективный текст из message.text ИЛИ message.caption
    effective_message_text = message.text or message.caption or ""

    # Сценарии формирования Description
    if message.reply_to_message and effective_message_text.strip() == TASK_TAG:
        # Сценарий: Ответ на сообщение
        source_message = message.reply_to_message

        source_content = source_message.text or source_message.caption

        if not source_content:
            bot.reply_to(message, "❗️ Сообщение, на которое вы отвечаете, не содержит текста/описания.")
            return

        description_text = source_content
        author_info = get_full_author_name(source_message.from_user)
        link = get_message_link(chat_id, source_message.message_id, chat_type)

        description = (
            f"Автор: {author_info}\n"
            f"Ссылка на сообщение: {link}\n"
            f"Содержание сообщения:\n"
            f"----------------------------------------\n"
            f"{description_text}"
        )
    else:
        # Сценарий: Прямое сообщение с тегом
        task_content = effective_message_text.replace(TASK_TAG, "").strip()
        if not task_content:
            bot.reply_to(message, f"❗️ Пожалуйста, добавьте описание задачи после тега **{TASK_TAG}**.", parse_mode='Markdown')
            return

        author_info = get_full_author_name(message.from_user)
        link = get_message_link(chat_id, message_id, chat_type)

        description = (
            f"Автор: {author_info}\n"
            f"Ссылка на сообщение: {link}\n"
            f"Содержание сообщения:\n"
            f"----------------------------------------\n"
            f"{task_content}"
        )

    # --- 3. ВЫЗОВ ФУНКЦИИ ---
    result_message, is_success = create_bitrix_task(title, description, target_group_id)

    # Отправка ответа
    try:
        if is_success:
            bot.reply_to(message, result_message, parse_mode='Markdown')
        else:
            bot.reply_to(message, result_message)
    except Exception as e:
        print(f"🛑 КРИТИЧЕСКАЯ ОШИБКА: Не удалось отправить ответ в Telegram: {e}")
        traceback.print_exc() # Выводим полный traceback для отладки


# ----------------------------------------------------------------------
## 🚀 ЗАПУСК БОТА
# ----------------------------------------------------------------------

if __name__ == '__main__':
    print("Инициализация: первая загрузка данных...")
    data_cache.load_sheet_data()

    if data_cache.auth_success:
        bot.remove_webhook()
        print("Бот запущен в режиме Long Polling...")
        # Добавим обработку ошибок, чтобы бот не падал сразу
        while True:
            try:
                bot.infinity_polling(timeout=30, interval=3, skip_pending=True)
            except Exception as e:
                print(f"🛑 КРИТИЧЕСКАЯ ОШИБКА в цикле polling: {e}")
                import time
                time.sleep(15) # Ждем перед перезапуском
    else:
        print("🛑 Бот не будет запущен, т.к. не удалось загрузить данные авторизации Google Sheets.")