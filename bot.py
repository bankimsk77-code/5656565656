import asyncio
import logging
import os
import re
import subprocess
import time
import json
import uuid
import threading
from datetime import datetime

from aiogram import Bot, Dispatcher, types, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import FSInputFile, Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from dotenv import load_dotenv
from flask import Flask

# Загрузка переменных окружения
load_dotenv()

# Инициализация Flask приложения для Render.com
app = Flask(__name__)

@app.route("/")
def hello_world():
    return "Bot is alive and running!"

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    logging.info(f"Starting Flask server on port {port}")
    app.run(host='0.0.0.0', port=port)

# Настройка логирования
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Инициализация бота
TOKEN = os.getenv('BOT_TOKEN')
if not TOKEN:
    logger.error("BOT_TOKEN not found! Please set it in Environment Variables.")
    exit(1)

bot = Bot(TOKEN, parse_mode=ParseMode.HTML)
dp = Dispatcher()

# Папка для загрузок
DOWNLOAD_DIR = 'downloads'
if not os.path.exists(DOWNLOAD_DIR):
    os.makedirs(DOWNLOAD_DIR)

# Лимит Telegram (50 МБ)
MAX_FILE_SIZE = 48 * 1024 * 1024  # 48 MB

# Хранилище ссылок для callback-запросов
user_links = {}

# --- Вспомогательные функции ---

def get_video_info(url):
    try:
        command = ['yt-dlp', '--dump-json', '--no-playlist', url]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        return json.loads(result.stdout)
    except Exception as e:
        logger.error(f"Error getting video info: {e}")
        return None

def get_available_formats(info):
    formats = []
    # Видео форматы
    for f in info.get('formats', []):
        if f.get('vcodec') != 'none' and f.get('acodec') != 'none' and f.get('ext') == 'mp4':
            filesize = f.get('filesize') or f.get('filesize_approx')
            if filesize:
                formats.append({
                    'format_id': f['format_id'],
                    'resolution': f.get('resolution', f.get('height', 'N/A')),
                    'filesize': filesize
                })
    # Аудио форматы
    for f in info.get('formats', []):
        if f.get('acodec') != 'none' and f.get('vcodec') == 'none' and f.get('ext') in ['m4a', 'mp3']:
            filesize = f.get('filesize') or f.get('filesize_approx')
            if filesize:
                formats.append({
                    'format_id': f['format_id'],
                    'resolution': 'audio',
                    'filesize': filesize
                })
    
    # Сортировка: сначала видео (по разрешению), потом аудио
    video_formats = [f for f in formats if f['resolution'] != 'audio']
    audio_formats = [f for f in formats if f['resolution'] == 'audio']
    
    video_formats.sort(key=lambda x: int(str(x['resolution']).replace('p', '')) if str(x['resolution']).replace('p', '').isdigit() else 0, reverse=True)
    
    # Убираем дубликаты разрешений
    seen_res = set()
    unique_video = []
    for f in video_formats:
        if f['resolution'] not in seen_res:
            unique_video.append(f)
            seen_res.add(f['resolution'])
            
    return unique_video + audio_formats[:1]

async def split_video(input_path, base_name):
    logger.info(f"Splitting video: {input_path}")
    file_size = os.path.getsize(input_path)
    
    # Получаем длительность через ffprobe
    probe_cmd = ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', input_path]
    try:
        duration = float(subprocess.check_output(probe_cmd, text=True).strip())
    except:
        duration = 0
        
    num_parts = (file_size // MAX_FILE_SIZE) + 1
    part_duration = duration / num_parts if duration > 0 else 0
    
    parts = []
    for i in range(int(num_parts)):
        start_time = i * part_duration
        part_path = f"{base_name}_part{i+1}.mp4"
        split_cmd = [
            'ffmpeg', '-y', '-ss', str(start_time), '-t', str(part_duration),
            '-i', input_path, '-c', 'copy', '-map', '0', part_path
        ]
        subprocess.run(split_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.exists(part_path) and os.path.getsize(part_path) > 0:
            parts.append(part_path)
            
    return parts

# --- Обработчики ---

@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        f"Привет, {message.from_user.first_name}! 👋\n\n"
        "Я помогу тебе скачать видео из YouTube, TikTok, RuTube или VK.\n"
        "Просто отправь мне ссылку на ролик.\n\n"
        "⚠️ Если видео весит больше 50 МБ, я разделю его на части, чтобы Telegram смог его принять."
    )

@dp.message(F.text.regexp(r'https?://[^\s]+'))
async def handle_url(message: Message):
    url = message.text.strip()
    wait_msg = await message.answer("🔍 Обрабатываю ссылку...")
    
    info = get_video_info(url)
    if not info:
        await wait_msg.edit_text("❌ Не удалось получить информацию о видео. Проверь ссылку.")
        return
        
    formats = get_available_formats(info)
    if not formats:
        await wait_msg.edit_text("❌ Нет доступных форматов для скачивания.")
        return
        
    session_id = str(uuid.uuid4())[:8]
    user_links[session_id] = {"url": url, "title": info.get('title', 'video')}
    
    buttons = []
    for f in formats:
        size_mb = f['filesize'] / (1024 * 1024)
        label = f"{f['resolution']} (~{size_mb:.1f} MB)" if f['resolution'] != 'audio' else f"🎵 Аудио MP3 (~{size_mb:.1f} MB)"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"dl:{session_id}:{f['format_id']}")])
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    await wait_msg.edit_text(f"🎬 <b>{info.get('title', 'Видео')}</b>\n\nВыбери качество:", reply_markup=keyboard)

@dp.callback_query(F.data.startswith("dl:"))
async def process_dl(callback: CallbackQuery):
    _, session_id, format_id = callback.data.split(":")
    data = user_links.get(session_id)
    
    if not data:
        await callback.answer("❌ Сессия истекла, отправь ссылку снова.", show_alert=True)
        return
        
    await callback.message.edit_text("⏳ Начинаю загрузку... Это может занять время.")
    
    title = "".join(x for x in data['title'] if x.isalnum() or x in " ._-").strip()
    file_id = str(uuid.uuid4())[:6]
    output_path = os.path.join(DOWNLOAD_DIR, f"{file_id}_{title}.mp4")
    
    # Скачивание
    dl_cmd = ['yt-dlp', '-f', format_id, '-o', output_path, data['url']]
    try:
        subprocess.run(dl_cmd, check=True)
        
        file_size = os.path.getsize(output_path)
        
        if file_size > MAX_FILE_SIZE:
            await callback.message.edit_text("📦 Файл большой, разделяю на части...")
            parts = await split_video(output_path, os.path.join(DOWNLOAD_DIR, f"{file_id}_part"))
            for i, p in enumerate(parts):
                await callback.message.answer_video(FSInputFile(p), caption=f"Часть {i+1}/{len(parts)}")
                os.remove(p)
            await callback.message.delete()
        else:
            await callback.message.edit_text("🚀 Отправляю...")
            await callback.message.answer_video(FSInputFile(output_path), caption=data['title'])
            await callback.message.delete()
            
    except Exception as e:
        logger.error(f"Download error: {e}")
        await callback.message.edit_text(f"❌ Ошибка при скачивании: {str(e)[:100]}")
    finally:
        if os.path.exists(output_path):
            os.remove(output_path)

async def main():
    # Запуск Flask сервера в фоне
    threading.Thread(target=run_flask, daemon=True).start()
    
    # Запуск бота
    logger.info("Bot starting...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
