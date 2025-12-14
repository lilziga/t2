# -*- coding: utf-8 -*-
"""
Tele2 Beauty Bot v9.0 - Оптимизированная версия

Изменения относительно v8.0:
- ✅ Безопасность: токены через переменные окружения
- ✅ Производительность: batch-операции для БД
- ✅ Архитектура: callback router, убрано дублирование
- ✅ Кэширование настроек пользователя
- ✅ Улучшенный connection pooling
- ✅ Конфигурация вынесена в отдельный класс
- ✅ Типизация и dataclasses
"""

import os
import sys
import io
import re
import json
import time
import random
import sqlite3
import hashlib
import logging
import threading
import queue
from collections import deque
from itertools import groupby
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple, Callable
from dataclasses import dataclass, field
from contextlib import contextmanager
from functools import wraps, lru_cache
from pathlib import Path
from logging.handlers import RotatingFileHandler

import requests

# Принудительный UTF-8 вывод
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', line_buffering=True)


# ==================== КОНФИГУРАЦИЯ ====================

@dataclass
class BotConfig:
    """Основные настройки бота с жёсткими значениями"""
    
    # Telegram
    telegram_bot_token: str = field(default_factory=lambda: os.getenv('TELE2_BOT_TOKEN', ''))
    telegram_chat_id: int = field(default_factory=lambda: int(os.getenv('TELE2_CHAT_ID', '0') or 0))
    
    # URL-ы и паттерны
    main_page_url: str = "https://msk.t2.ru/shop/number"
    api_patterns: Tuple[str, ...] = (
        "/api/shop/products/numbers",
        "/api/numbers",
        "numbers/groups",
        "catalog/numbers"
    )
    
    # Тайминги
    poll_interval: int = 90
    max_failures: int = 5
    request_timeout: int = 30
    min_delay: float = 1.0
    max_delay: float = 3.0
    telegram_poll_timeout: int = 1
    
    # Rate limiting
    max_requests_per_minute: int = 10
    max_parse_per_hour: int = 30
    
    # Лимиты отображения
    max_numbers_in_message: int = 15
    max_notifications_per_batch: int = 5
    max_favorites_display: int = 20
    
    # Файлы
    db_path: str = "tele2_bot.db"
    log_file: str = "tele2_bot.log"
    bad_responses_dir: str = "bad_responses"
    
    def validate(self) -> bool:
        """Проверка обязательных параметров"""
        if not self.telegram_bot_token:
            raise ValueError(
                "❌ Токен бота не задан!\n"
                "Установите переменную окружения TELE2_BOT_TOKEN:\n"
                "  export TELE2_BOT_TOKEN='your_token_here'"
            )
        if not self.telegram_chat_id:
            raise ValueError(
                "❌ Chat ID не задан!\n"
                "Установите переменную окружения TELE2_CHAT_ID или передайте в конфиг:\n"
                "  setx TELE2_CHAT_ID your_chat_id  (Windows)\n"
                "  export TELE2_CHAT_ID=your_chat_id  (Linux/macOS)"
            )
        return True

    @classmethod
    def from_env(cls) -> "BotConfig":
        """Конструктор из окружения. Позволяет переопределять значения через env vars."""
        token = os.getenv('TELE2_BOT_TOKEN', '')
        chat = os.getenv('TELE2_CHAT_ID', '')
        try:
            chat_id = int(chat) if chat else 0
        except ValueError:
            chat_id = 0
        return cls(
            telegram_bot_token=token,
            telegram_chat_id=chat_id,
        )


# Ротация User-Agent
USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
]

# Дефолтные настройки пользователя
DEFAULT_USER_SETTINGS = {
    'min_beauty_score': 20,
    'max_price': 0,
    'region': '',
    'only_free': True,
    'monitoring_enabled': True,
    'notify_on_match': True,
    'search_pattern': '',
    'beauty_config': {
        'min_repeat': 2,
        'same_last_digits': 2,
        'max_unique_in_tail': 4,
        'patterns_enabled': True,
        'endings': []
    }
}


# ==================== ЛОГИРОВАНИЕ ====================


# Простая DTO для номера
@dataclass
class NumberItem:
    number: str
    price: Optional[int] = None
    is_free: bool = False
    category: str = ''
    region: str = ''
    beauty_score: int = 0
    beauty_reasons: str = ''


# ----------------- Helpers (formatting & keyboards) -----------------
def format_phone(num: str) -> str:
    digits = re.sub(r'\D', '', str(num))
    if len(digits) == 11 and digits.startswith('7'):
        digits = digits[1:]
    if len(digits) != 10:
        return num
    return f"+7 {digits[:3]} {digits[3:6]}-{digits[6:8]}-{digits[8:]}"


def build_main_keyboard(settings: Dict) -> Dict:
    monitoring = settings.get('monitoring_enabled', True)
    status_icon = "✅" if monitoring else "⏸"
    return {'inline_keyboard': [
        [
            {'text': f'{status_icon} Мониторинг', 'callback_data': 'toggle_monitor'},
            {'text': '🔍 Проверить', 'callback_data': 'check_now'}
        ],
        [
            {'text': '💎 Топ красивых', 'callback_data': 'top_beautiful'},
            {'text': '⭐ Избранное', 'callback_data': 'favorites'}
        ],
        [
            {'text': '🔎 Поиск', 'callback_data': 'search_menu'},
            {'text': '⚙️ Настройки', 'callback_data': 'settings'}
        ],
        [{'text': '📊 Статистика', 'callback_data': 'stats'}]
    ]}


def build_settings_keyboard(settings: Dict) -> Dict:
    bc = settings.get('beauty_config', {})
    patterns_status = '✅' if bc.get('patterns_enabled', True) else '❌'
    return {'inline_keyboard': [
        [{'text': f"🎯 Мин. скор: {settings.get('min_beauty_score', 20)}+", 'callback_data': 'set_min_score'}],
        [{'text': f"💰 Макс. цена: {settings.get('max_price', 0) or '∞'}", 'callback_data': 'set_max_price'}],
        [{'text': f"🔢 Повтор цифр: {bc.get('min_repeat', 2)}+", 'callback_data': 'set_repeat'}],
        [{'text': f"🔚 Одинаковых в конце: {bc.get('same_last_digits', 2)}+", 'callback_data': 'set_same_end'}],
        [{'text': f"🔮 Паттерны: {patterns_status}", 'callback_data': 'toggle_patterns'}],
        [{'text': '📝 VIP-окончания', 'callback_data': 'vip_endings'}],
        [{'text': '◀️ Назад', 'callback_data': 'back_main'}]
    ]}


def build_number_keyboard(number: str, is_favorite: bool) -> Dict:
    fav_text = '⭐ Убрать' if is_favorite else '⭐ В избранное'
    return {'inline_keyboard': [
        [
            {'text': fav_text, 'callback_data': f'fav_{number}'},
            {'text': '🔍 Похожие', 'callback_data': f'similar_{number}'}
        ],
        [{'text': '◀️ Назад', 'callback_data': 'back_main'}]
    ]}


def format_number_card(n: Dict, is_favorite: bool = False) -> str:
    pretty = format_phone(n.get('number', ''))
    score = int(n.get('beauty_score', 0) or 0)
    if score >= 80:
        emoji = '💎'
    elif score >= 50:
        emoji = '✨'
    elif score >= 30:
        emoji = '⭐'
    else:
        emoji = '📱'

    fav_mark = ' ⭐' if is_favorite else ''
    lines = [f"{emoji} <code>{pretty}</code>{fav_mark}", f"Красота: {score}/100"]
    if n.get('beauty_reasons'):
        lines.append(f"Причина: {n.get('beauty_reasons')}")
    if n.get('is_free'):
        lines.append("💰 Бесплатно")
    elif n.get('price'):
        lines.append(f"💰 {n.get('price')} ₽")
    return '\n'.join(lines)



def setup_logger(log_file: str = "tele2_bot.log", level: int = logging.INFO) -> logging.Logger:
    """Настроить стандартный логгер с ротацией файла и консолью."""
    logger = logging.getLogger("tele2_beauty_bot")
    if logger.handlers:
        return logger

    logger.setLevel(level)

    fmt = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    # Ротация файлового хендлера
    fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8')
    fh.setLevel(level)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    # Консоль
    ch = logging.StreamHandler()
    ch.setLevel(level)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    return logger


# ==================== БАЗА ДАННЫХ ====================

class Database:
    """SQLite база данных с оптимизированными batch-операциями"""
    
    def __init__(self, db_path: str, logger: logging.Logger):
        self.db_path = db_path
        self.logger = logger
        self._local = threading.local()
        self._settings_cache: Dict[int, Tuple[Dict, float]] = {}
        self._cache_ttl = 60  # секунд
        self._init_db()
    
    @contextmanager
    def get_connection(self):
        """Thread-safe получение соединения с WAL mode"""
        if not hasattr(self._local, 'conn') or self._local.conn is None:
            self._local.conn = sqlite3.connect(
                self.db_path, 
                check_same_thread=False,
                timeout=30.0
            )
            self._local.conn.row_factory = sqlite3.Row
            # Оптимизации SQLite
            self._local.conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn.execute("PRAGMA cache_size=10000")
        
        try:
            yield self._local.conn
        except Exception as e:
            self._local.conn.rollback()
            raise e
    
    def _init_db(self):
        """Инициализация схемы БД"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            
            # Таблица номеров (кэш)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS numbers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    number TEXT UNIQUE NOT NULL,
                    price INTEGER,
                    is_free BOOLEAN,
                    category TEXT,
                    region TEXT,
                    beauty_score INTEGER DEFAULT 0,
                    beauty_reasons TEXT,
                    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    notified BOOLEAN DEFAULT FALSE
                )
            ''')
            
            # Таблица избранного
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS favorites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    number TEXT NOT NULL,
                    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    notes TEXT,
                    UNIQUE(user_id, number)
                )
            ''')
            
            # Настройки пользователей
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER PRIMARY KEY,
                    min_beauty_score INTEGER DEFAULT 20,
                    max_price INTEGER DEFAULT 0,
                    region TEXT DEFAULT '',
                    only_free BOOLEAN DEFAULT TRUE,
                    monitoring_enabled BOOLEAN DEFAULT TRUE,
                    notify_on_match BOOLEAN DEFAULT TRUE,
                    search_pattern TEXT DEFAULT '',
                    settings_json TEXT DEFAULT '{}',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            # Статистика и логи
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    event_data TEXT,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            # Индексы для оптимизации запросов
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_numbers_score ON numbers(beauty_score DESC)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_numbers_free ON numbers(is_free)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_numbers_last_seen ON numbers(last_seen)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_numbers_notified ON numbers(notified, beauty_score)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_favorites_user ON favorites(user_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_stats_type_time ON stats(event_type, timestamp)')
            
            conn.commit()
            self.logger.info("✅ База данных инициализирована")
    
    # --- Batch-операции с номерами ---
    
    def upsert_numbers_batch(self, numbers: List[Dict]) -> Tuple[int, int]:
        """
        Batch upsert номеров. Возвращает (new_count, updated_count).
        Значительно быстрее чем по одному!
        """
        if not numbers:
            return 0, 0
        
        # Упрощённый upsert через INSERT ... ON CONFLICT
        # Подготавливаем данные
        rows = []
        for n in numbers:
            item = NumberItem(
                number=n['number'],
                price=n.get('price'),
                is_free=bool(n.get('is_free', False)),
                category=n.get('category', ''),
                region=n.get('region', ''),
                beauty_score=int(n.get('beauty_score', 0)),
                beauty_reasons=n.get('beauty_reasons', '') or ''
            )
            rows.append((
                item.number, item.price, int(item.is_free), item.category,
                item.region, item.beauty_score, item.beauty_reasons
            ))

        insert_sql = '''
            INSERT INTO numbers (number, price, is_free, category, region, beauty_score, beauty_reasons)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(number) DO UPDATE SET
                price = excluded.price,
                is_free = excluded.is_free,
                category = excluded.category,
                region = excluded.region,
                beauty_score = excluded.beauty_score,
                beauty_reasons = excluded.beauty_reasons,
                last_seen = CURRENT_TIMESTAMP
        '''

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.executemany(insert_sql, rows)
            conn.commit()

            # sqlite3 doesn't provide easy counts for upserted vs inserted here; approximate
            return len(numbers), 0
    
    def get_top_beautiful(self, limit: int = 20, only_free: bool = True,
                          min_score: int = 0, max_price: int = None) -> List[Dict]:
        """Получить топ красивых номеров"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            
            conditions = ['beauty_score >= ?']
            params = [min_score]
            
            if only_free:
                conditions.append('is_free = 1')
            
            if max_price is not None and max_price > 0:
                conditions.append('(price IS NULL OR price <= ?)')
                params.append(max_price)
            
            query = f'''
                SELECT * FROM numbers 
                WHERE {' AND '.join(conditions)}
                ORDER BY beauty_score DESC, last_seen DESC 
                LIMIT ?
            '''
            params.append(limit)
            
            cursor.execute(query, params)
            return [dict(row) for row in cursor.fetchall()]
    
    def search_by_pattern(self, pattern: str, limit: int = 50) -> List[Dict]:
        """Поиск номеров по шаблону (* = любая цифра, # = любые цифры)"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            
            sql_pattern = pattern.replace('*', '_').replace('#', '%')
            
            cursor.execute('''
                SELECT * FROM numbers 
                WHERE number LIKE ? 
                ORDER BY beauty_score DESC, last_seen DESC 
                LIMIT ?
            ''', (f'%{sql_pattern}%', limit))
            
            return [dict(row) for row in cursor.fetchall()]
    
    def mark_notified_batch(self, numbers: List[str]):
        """Batch-пометка номеров как отправленных"""
        if not numbers:
            return
        
        with self.get_connection() as conn:
            cursor = conn.cursor()
            placeholders = ','.join('?' * len(numbers))
            cursor.execute(
                f'UPDATE numbers SET notified = 1 WHERE number IN ({placeholders})',
                numbers
            )
            conn.commit()
    
    def get_unnotified(self, min_score: int = 30, only_free: bool = True,
                       limit: int = 10) -> List[Dict]:
        """Получить номера, о которых ещё не уведомляли"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            
            conditions = ['notified = 0', 'beauty_score >= ?']
            params = [min_score]
            
            if only_free:
                conditions.append('is_free = 1')
            
            query = f'''
                SELECT * FROM numbers 
                WHERE {' AND '.join(conditions)}
                ORDER BY beauty_score DESC
                LIMIT ?
            '''
            params.append(limit)
            
            cursor.execute(query, params)
            return [dict(row) for row in cursor.fetchall()]
    
    def reset_notifications(self) -> int:
        """Сброс всех уведомлений, возвращает количество"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('UPDATE numbers SET notified = 0')
            count = cursor.rowcount
            conn.commit()
            return count
    
    def cleanup_old(self, days: int = 7) -> int:
        """Удалить старые номера, возвращает количество удалённых"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cutoff = datetime.now() - timedelta(days=days)
            cursor.execute('''
                DELETE FROM numbers 
                WHERE last_seen < ? AND number NOT IN (SELECT number FROM favorites)
            ''', (cutoff,))
            deleted = cursor.rowcount
            conn.commit()
            return deleted
    
    # --- Избранное ---
    
    def add_favorite(self, user_id: int, number: str, notes: str = '') -> bool:
        """Добавить в избранное"""
        with self.get_connection() as conn:
            try:
                cursor = conn.cursor()
                cursor.execute(
                    'INSERT INTO favorites (user_id, number, notes) VALUES (?, ?, ?)',
                    (user_id, number, notes)
                )
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False
    
    def remove_favorite(self, user_id: int, number: str) -> bool:
        """Удалить из избранного"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                'DELETE FROM favorites WHERE user_id = ? AND number = ?',
                (user_id, number)
            )
            conn.commit()
            return cursor.rowcount > 0
    
    def clear_favorites(self, user_id: int) -> int:
        """Очистить всё избранное пользователя (одним запросом!)"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM favorites WHERE user_id = ?', (user_id,))
            count = cursor.rowcount
            conn.commit()
            return count
    
    def get_favorites(self, user_id: int, limit: int = 50) -> List[Dict]:
        """Получить избранное пользователя"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT f.*, n.price, n.is_free, n.beauty_score, n.beauty_reasons
                FROM favorites f
                LEFT JOIN numbers n ON f.number = n.number
                WHERE f.user_id = ?
                ORDER BY f.added_at DESC
                LIMIT ?
            ''', (user_id, limit))
            return [dict(row) for row in cursor.fetchall()]
    
    def is_favorite(self, user_id: int, number: str) -> bool:
        """Проверить есть ли номер в избранном"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                'SELECT 1 FROM favorites WHERE user_id = ? AND number = ?',
                (user_id, number)
            )
            return cursor.fetchone() is not None
    
    # --- Настройки пользователя с кэшированием ---
    
    def get_user_settings(self, user_id: int) -> Dict:
        """Получить настройки пользователя (с кэшированием)"""
        now = time.time()
        
        # Проверяем кэш
        if user_id in self._settings_cache:
            cached, timestamp = self._settings_cache[user_id]
            if now - timestamp < self._cache_ttl:
                return cached.copy()
        
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM user_settings WHERE user_id = ?', (user_id,))
            row = cursor.fetchone()
            
            if row:
                settings = dict(row)
                try:
                    settings['beauty_config'] = json.loads(settings.get('settings_json', '{}'))
                except json.JSONDecodeError:
                    settings['beauty_config'] = DEFAULT_USER_SETTINGS['beauty_config'].copy()
            else:
                settings = {'user_id': user_id, **DEFAULT_USER_SETTINGS}
            
            # Кэшируем
            self._settings_cache[user_id] = (settings, now)
            return settings.copy()
    
    def save_user_settings(self, user_id: int, settings: Dict):
        """Сохранить настройки пользователя"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            
            beauty_config = settings.get('beauty_config', {})
            settings_json = json.dumps(beauty_config, ensure_ascii=False)
            
            cursor.execute('''
                INSERT INTO user_settings 
                (user_id, min_beauty_score, max_price, region, only_free, 
                 monitoring_enabled, notify_on_match, search_pattern, settings_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    min_beauty_score = excluded.min_beauty_score,
                    max_price = excluded.max_price,
                    region = excluded.region,
                    only_free = excluded.only_free,
                    monitoring_enabled = excluded.monitoring_enabled,
                    notify_on_match = excluded.notify_on_match,
                    search_pattern = excluded.search_pattern,
                    settings_json = excluded.settings_json,
                    updated_at = CURRENT_TIMESTAMP
            ''', (
                user_id,
                settings.get('min_beauty_score', 20),
                settings.get('max_price', 0),
                settings.get('region', ''),
                settings.get('only_free', True),
                settings.get('monitoring_enabled', True),
                settings.get('notify_on_match', True),
                settings.get('search_pattern', ''),
                settings_json
            ))
            conn.commit()
            
            # Инвалидируем кэш
            self._settings_cache.pop(user_id, None)
    
    def invalidate_settings_cache(self, user_id: int = None):
        """Инвалидация кэша настроек"""
        if user_id:
            self._settings_cache.pop(user_id, None)
        else:
            self._settings_cache.clear()
    
    # --- Статистика ---
    
    def log_event(self, event_type: str, event_data: Dict = None):
        """Записать событие в статистику"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            data_json = json.dumps(event_data, ensure_ascii=False) if event_data else None
            cursor.execute(
                'INSERT INTO stats (event_type, event_data) VALUES (?, ?)',
                (event_type, data_json)
            )
            conn.commit()
    
    def get_stats(self, hours: int = 24) -> Dict:
        """Получить статистику за период"""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cutoff = datetime.now() - timedelta(hours=hours)
            
            # Количество событий по типам
            cursor.execute('''
                SELECT event_type, COUNT(*) as cnt 
                FROM stats 
                WHERE timestamp > ?
                GROUP BY event_type
            ''', (cutoff,))
            events = {row['event_type']: row['cnt'] for row in cursor.fetchall()}
            
            # Количество номеров в кэше
            cursor.execute('SELECT COUNT(*) as total, SUM(is_free) as free FROM numbers')
            numbers_row = cursor.fetchone()
            
            # Последние ошибки
            cursor.execute('''
                SELECT event_data, timestamp FROM stats 
                WHERE event_type = 'error'
                ORDER BY timestamp DESC LIMIT 5
            ''')
            errors = [{'data': row['event_data'], 'time': row['timestamp']} 
                     for row in cursor.fetchall()]
            
            return {
                'events': events,
                'total_numbers': numbers_row['total'] or 0,
                'free_numbers': int(numbers_row['free'] or 0),
                'recent_errors': errors
            }


# ==================== RATE LIMITING ====================

class RateLimiter:
    """Потокобезопасный rate limiter (оптимизированный с deque O(1))"""
    
    def __init__(self, max_per_minute: int = 10, max_per_hour: int = 30):
        self.max_per_minute = max_per_minute
        self.max_per_hour = max_per_hour
        self._minute_requests = deque(maxlen=max_per_minute)
        self._hour_requests = deque(maxlen=max_per_hour)
        self._lock = threading.Lock()
    
    def can_request(self) -> Tuple[bool, str]:
        """Проверить можно ли делать запрос (O(1) благодаря deque)"""
        with self._lock:
            now = time.time()
            
            # Удаляем истёкшие записи
            while self._minute_requests and now - self._minute_requests[0] >= 60:
                self._minute_requests.popleft()
            
            while self._hour_requests and now - self._hour_requests[0] >= 3600:
                self._hour_requests.popleft()
            
            if len(self._minute_requests) >= self.max_per_minute:
                wait = 60 - (now - self._minute_requests[0])
                return False, f"⏳ Подождите {int(wait)} сек."
            
            if len(self._hour_requests) >= self.max_per_hour:
                wait = 3600 - (now - self._hour_requests[0])
                return False, f"⏳ Подождите {int(wait // 60)} мин."
            
            return True, ""
    
    def record_request(self):
        """Записать запрос (O(1) операция)"""
        with self._lock:
            now = time.time()
            self._minute_requests.append(now)
            self._hour_requests.append(now)


# ==================== СКОРИНГ КРАСОТЫ ====================

class BeautyScorer:
    """Скоринг красивости номеров (0-100)"""
    
    # Предвычисленные таблицы скоров для производительности
    REPEAT_SCORES = {2: 10, 3: 25, 4: 45, 5: 65, 6: 80, 7: 95}
    SAME_END_SCORES = {2: 15, 3: 30, 4: 50}
    UNIQUE_SCORES = {1: 50, 2: 35, 3: 25, 4: 15}
    BEAUTIFUL_DIGITS = frozenset('7890')
    
    def __init__(self, config: Dict = None):
        self.config = config or DEFAULT_USER_SETTINGS['beauty_config'].copy()
    
    def score(self, number: str) -> Tuple[int, List[str]]:
        """Оценить красоту номера. Возвращает (score: 0-100, reasons) (оптимизировано)"""
        # Оптимизация 1: кэшируем digits и его длину
        digits = ''.join(c for c in number if c.isdigit())
        digits_len = len(digits)
        
        if digits_len < 7:
            return 0, []
        
        # Оптимизация 2: берём хвосты один раз
        tail7 = digits[-7:]
        tail4 = digits[-4:]
        
        total_score = 0
        reasons = []
        
        # 1. VIP-окончания (максимальный приоритет)
        endings = self.config.get('endings', [])
        if endings:
            for end in endings:
                if digits.endswith(end):
                    return 100, [f"VIP: ...{end}"]
        
        # 2. Повторяющиеся цифры подряд
        score, reason = self._score_repeats(tail7)
        if score:
            total_score += score
            reasons.append(reason)
        
        # 3. Одинаковые последние цифры
        score, reason = self._score_same_ending(tail4)
        if score:
            total_score += score
            reasons.append(reason)
        
        # 4. Уникальность цифр
        score, reason = self._score_uniqueness(tail7)
        if score:
            total_score += score
            reasons.append(reason)
        
        # 5. Паттерны
        if self.config.get('patterns_enabled', True):
            score, reason = self._score_patterns(tail7)
            if score:
                total_score += score
                reasons.append(reason)
        
        # 6. Круглые числа
        if tail4.endswith('000'):
            total_score += 20
            reasons.append(f"круглое ...{tail4}")
        elif tail4.endswith('00') and len(tail4) >= 3 and tail4[-3] in '05':
            total_score += 10
            reasons.append(f"полукруглое ...{tail4}")
        
        return min(total_score, 100), reasons
    
    def _score_repeats(self, digits: str) -> Tuple[int, str]:
        """Оценка повторяющихся цифр подряд"""
        max_run = 0
        max_digit = ''
        
        for digit, group in groupby(digits):
            run_len = sum(1 for _ in group)
            if run_len > max_run:
                max_run = run_len
                max_digit = digit
        
        min_repeat = self.config.get('min_repeat', 2)
        if max_run < min_repeat:
            return 0, ''
        
        score = self.REPEAT_SCORES.get(max_run, 95)
        
        # Бонус за "красивые" цифры
        if max_digit in self.BEAUTIFUL_DIGITS:
            score += 5
        
        return score, max_digit * max_run
    
    def _score_same_ending(self, tail4: str) -> Tuple[int, str]:
        """Оценка одинаковых последних цифр"""
        min_same = self.config.get('same_last_digits', 2)
        if min_same <= 0:
            return 0, ''
        
        last = tail4[-1]
        count = 1
        for i in range(len(tail4) - 2, -1, -1):
            if tail4[i] == last:
                count += 1
            else:
                break
        
        if count < min_same:
            return 0, ''
        
        return self.SAME_END_SCORES.get(count, 50), f"конец: {last * count}"
    
    def _score_uniqueness(self, tail7: str) -> Tuple[int, str]:
        """Оценка по количеству уникальных цифр"""
        max_unique = self.config.get('max_unique_in_tail', 4)
        if max_unique <= 0:
            return 0, ''
        
        unique_count = len(set(tail7))
        
        if unique_count > max_unique:
            return 0, ''
        
        return self.UNIQUE_SCORES.get(unique_count, 10), f"{unique_count} цифр"
    
    def _score_patterns(self, digits: str) -> Tuple[int, str]:
        """Оценка паттернов"""
        # Последовательности (1234, 4321)
        for i in range(len(digits) - 3):
            chunk = digits[i:i+4]
            if self._is_sequence(chunk):
                return 30, f"последоват. {chunk}"
        
        last4 = digits[-4:]
        
        # Зеркало (7007, 1221)
        if last4[0] == last4[3] and last4[1] == last4[2]:
            return 25, f"зеркало {last4}"
        
        # Повтор пары (1212, 3434)
        if last4[0] == last4[2] and last4[1] == last4[3] and last4[0] != last4[1]:
            return 20, f"пара {last4[:2]}×2"
        
        return 0, ''
    
    @staticmethod
    def _is_sequence(s: str) -> bool:
        """Проверка на последовательность"""
        if len(s) < 3:
            return False
        try:
            diffs = [int(s[i+1]) - int(s[i]) for i in range(len(s)-1)]
            return len(set(diffs)) == 1 and diffs[0] != 0 and abs(diffs[0]) == 1
        except (ValueError, IndexError):
            return False


# ==================== HTTP КЛИЕНТ ====================

class HttpClient:
    """HTTP клиент с прокси, ротацией UA и обработкой ошибок (оптимизированный)"""
    
    def __init__(self, config: BotConfig, logger: logging.Logger, proxies: List[str] = None):
        self.config = config
        self.logger = logger
        self.proxies = proxies or []
        self._proxy_index = 0
        
        # Оптимизация: настройка connection pooling в сессии
        self._session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=10,  # Количество соединений в пуле
            pool_maxsize=10,      # Максимальный размер пула
            max_retries=0
        )
        self._session.mount('http://', adapter)
        self._session.mount('https://', adapter)
    
    def get_random_ua(self) -> str:
        return random.choice(USER_AGENTS)
    
    def get_proxy(self) -> Optional[Dict]:
        """Получить следующий прокси (round-robin)"""
        if not self.proxies:
            return None
        
        proxy = self.proxies[self._proxy_index % len(self.proxies)]
        self._proxy_index += 1
        
        return {'http': proxy, 'https': proxy}
    
    def random_delay(self):
        """Случайная задержка между запросами"""
        delay = random.uniform(self.config.min_delay, self.config.max_delay)
        time.sleep(delay)
    
    def get(self, url: str, **kwargs) -> Tuple[Optional[requests.Response], Optional[str]]:
        """GET запрос с обработкой ошибок (оптимизирован с пулингом)"""
        headers = kwargs.pop('headers', {})
        headers.update({
            'User-Agent': self.get_random_ua(),
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.8'
        })
        
        proxies = self.get_proxy()
        timeout = kwargs.pop('timeout', self.config.request_timeout)
        
        try:
            self.random_delay()
            response = self._session.get(
                url, headers=headers, proxies=proxies, timeout=timeout, **kwargs
            )
            return response, None
        except requests.exceptions.Timeout:
            return None, "Таймаут запроса"
        except requests.exceptions.ProxyError:
            return None, "Ошибка прокси"
        except requests.exceptions.ConnectionError:
            return None, "Ошибка соединения"
        except Exception as e:
            return None, f"Ошибка: {str(e)}"
    
    def parse_json_response(self, response: requests.Response, 
                           bad_responses_dir: str) -> Tuple[Optional[Dict], Optional[str]]:
        """Парсинг JSON ответа с проверкой Content-Type"""
        content_type = response.headers.get('Content-Type', '')
        
        if 'application/json' not in content_type:
            if 'text/html' in content_type:
                self._log_bad_response(response.text, response.url, content_type, bad_responses_dir)
                
                text_lower = response.text.lower()
                if any(x in text_lower for x in ['captcha', 'blocked', 'forbidden', 'access denied']):
                    return None, "Обнаружена блокировка/captcha"
                
                return None, "Получен HTML вместо JSON"
            
            self.logger.warning(f"Неожиданный Content-Type: {content_type}")
        
        try:
            return response.json(), None
        except json.JSONDecodeError as e:
            self._log_bad_response(response.text, response.url, content_type, bad_responses_dir)
            return None, f"Ошибка парсинга JSON: {e}"
    
    def _log_bad_response(self, text: str, url: str, content_type: str, output_dir: str):
        """Сохраняет плохой ответ в файл"""
        Path(output_dir).mkdir(exist_ok=True)
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{output_dir}/bad_response_{timestamp}.txt"
        
        try:
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(f"URL: {url}\nContent-Type: {content_type}\nTimestamp: {timestamp}\n")
                f.write("=" * 50 + "\n")
                f.write(text[:50000])
            self.logger.warning(f"Плохой ответ сохранён: {filename}")
        except Exception as e:
            self.logger.error(f"Не удалось сохранить: {e}")


# ==================== ПАРСЕР НОМЕРОВ ====================

class NumberParser:
    """Парсер номеров из API Tele2"""
    
    def __init__(self, scorer: BeautyScorer):
        self.scorer = scorer
    
    def extract_from_json(self, data: Any, depth: int = 0,
                          category_name: str = None) -> List[Dict]:
        """Итеративный извлекатель номеров из JSON (замена рекурсии)."""
        numbers: List[Dict] = []
        queue = deque()
        queue.append((data, depth, category_name))

        while queue:
            node, d, cat = queue.popleft()
            if d > 20:
                continue

            if isinstance(node, dict):
                current_category = cat
                for key in ('name', 'title', 'categoryName', 'groupName'):
                    if key in node and node.get(key):
                        try:
                            current_category = str(node[key]).lower()
                        except Exception:
                            current_category = current_category
                        break

                category_price = self._extract_price(node)

                number_data = self._extract_number(node, current_category, category_price)
                if number_data:
                    numbers.append(number_data)

                for v in node.values():
                    queue.append((v, d + 1, current_category))

            elif isinstance(node, list):
                for item in node:
                    queue.append((item, d + 1, cat))

        return numbers
    
    def _extract_price(self, data: Dict) -> Optional[int]:
        """Извлечение цены"""
        if 'price' not in data:
            return None
        
        p = data['price']
        if isinstance(p, dict):
            return int(float(p.get('amount', p.get('value', 0))))
        elif p is not None:
            try:
                return int(float(p))
            except (ValueError, TypeError):
                return None
        return None
    
    def _extract_number(self, data: Dict, category: str,
                        category_price: int) -> Optional[Dict]:
        """Извлечение данных номера"""
        for key in ('number', 'msisdn', 'phone', 'phoneNumber'):
            if key not in data:
                continue
            
            val = str(data[key])
            cleaned = re.sub(r'\D', '', val)
            
            # Валидация номера
            if len(cleaned) == 10 and cleaned[0] == '9':
                number = cleaned
            elif len(cleaned) == 11 and cleaned[:2] == '79':
                number = cleaned[1:]
            else:
                continue
            
            item_price = self._extract_price(data)
            final_price = item_price if item_price is not None else category_price
            
            is_free = False
            if category:
                is_free = any(x in category for x in ('бесплатн', 'free', '0 ₽'))
            if final_price == 0:
                is_free = True
            
            beauty_score, reasons = self.scorer.score(number)
            
            return {
                'number': number,
                'price': final_price,
                'is_free': is_free,
                'category': category,
                'beauty_score': beauty_score,
                'beauty_reasons': ', '.join(reasons) if reasons else ''
            }
        
        return None
    
    def deduplicate(self, numbers: List[Dict]) -> List[Dict]:
        """Удаление дубликатов с приоритетом бесплатных"""
        seen = {}
        for n in numbers:
            num = n['number']
            if num not in seen or (n.get('is_free') and not seen[num].get('is_free')):
                seen[num] = n
        return list(seen.values())


# ==================== БРАУЗЕРНЫЙ ПАРСЕР ====================

class BrowserParser:
    """Парсер через headless браузер (Playwright, оптимизированный)"""
    
    def __init__(self, config: BotConfig, logger: logging.Logger, 
                 number_parser: NumberParser, db: Database):
        self.config = config
        self.logger = logger
        self.number_parser = number_parser
        self.db = db
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self.captured_responses = []
        self._initialized = False  # Флаг инициализации
    
    def init(self) -> bool:
        """Инициализация браузера (оптимизировано - повторная инициализация проверяется)"""
        # Оптимизация: пропускаем повторную инициализацию
        if self._initialized and self.page:
            return True
        
        try:
            from playwright.sync_api import sync_playwright
            
            self.close()
            self.captured_responses = []
            
            self.logger.info("🔧 Запуск браузера...")
            
            self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.launch(
                headless=True,
                args=['--disable-blink-features=AutomationControlled', '--no-sandbox']
            )
            
            self.context = self.browser.new_context(
                viewport={'width': 1920, 'height': 1080},
                user_agent=random.choice(USER_AGENTS),
                locale='ru-RU',
                timezone_id='Europe/Moscow',
            )
            
            self.context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            
            self.page = self.context.new_page()
            self.page.on("response", self._handle_response)
            
            self._initialized = True
            self.logger.info("✅ Браузер готов")
            return True
            
        except ImportError:
            self.logger.error("❌ Playwright не установлен! pip install playwright && playwright install")
            return False
        except Exception as e:
            self.logger.error(f"❌ Ошибка браузера: {e}")
            return False
    
    def close(self):
        """Закрытие браузера"""
        try:
            if self.page:
                self.page.close()
            if self.context:
                self.context.close()
            if self.browser:
                self.browser.close()
            if self.playwright:
                self.playwright.stop()
        except Exception:
            pass
        
        self.page = self.context = self.browser = self.playwright = None
    
    def _handle_response(self, response):
        """Обработка перехваченных ответов"""
        try:
            url = response.url
            if any(pattern in url for pattern in self.config.api_patterns):
                content_type = response.headers.get('content-type', '')
                
                if 'application/json' not in content_type:
                    return
                
                try:
                    body = response.json()
                    self.captured_responses.append({'url': url, 'data': body})
                except Exception:
                    pass
        except Exception:
            pass
    
    def fetch_numbers(self) -> List[Dict]:
        """Получить номера с сайта"""
        if not self.page:
            if not self.init():
                return []
        
        self.captured_responses = []
        all_numbers = []
        
        try:
            time.sleep(random.uniform(1, 3))
            
            self.logger.info(f"📡 Загрузка {self.config.main_page_url}")
            self.page.goto(
                self.config.main_page_url, 
                wait_until='domcontentloaded', 
                timeout=60000
            )
            
            try:
                self.page.wait_for_load_state('networkidle', timeout=15000)
            except Exception:
                pass
            
            time.sleep(random.uniform(6, 10))
            
            # Скролл для подгрузки
            self.page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
            time.sleep(random.uniform(1, 3))
            
            # Кнопка "Показать ещё"
            for selector in ['button:has-text("Показать ещё")', 'button:has-text("Показать еще")']:
                try:
                    btn = self.page.locator(selector).first
                    if btn.is_visible(timeout=1000):
                        btn.click()
                        time.sleep(random.uniform(2, 4))
                        break
                except Exception:
                    continue
            
            # Извлекаем номера
            for resp in self.captured_responses:
                nums = self.number_parser.extract_from_json(resp['data'])
                all_numbers.extend(nums)
            
            unique = self.number_parser.deduplicate(all_numbers)
            
            free_count = sum(1 for n in unique if n.get('is_free'))
            self.logger.info(f"✅ Найдено: {len(unique)} номеров ({free_count} бесплатных)")
            
            return unique
            
        except Exception as e:
            self.logger.error(f"❌ Ошибка парсинга: {e}")
            self.db.log_event('error', {'type': 'parse_error', 'message': str(e)})
            self.init()  # Перезапуск браузера
            return []


# ==================== CALLBACK ROUTER ====================

class CallbackRouter:
    """Роутер для callback'ов - убирает дублирование в handle_callback"""
    
    def __init__(self):
        self._exact_handlers: Dict[str, Callable] = {}
        self._prefix_handlers: List[Tuple[str, Callable]] = []
    
    def register(self, pattern: str, handler: Callable):
        """Регистрация обработчика. pattern='exact' или pattern='prefix_*'"""
        if pattern.endswith('_*'):
            self._prefix_handlers.append((pattern[:-2], handler))
        else:
            self._exact_handlers[pattern] = handler
    
    def route(self, data: str) -> Optional[Tuple[Callable, Optional[str]]]:
        """Найти обработчик. Возвращает (handler, suffix) или None"""
        # Сначала точные совпадения
        if data in self._exact_handlers:
            return self._exact_handlers[data], None
        
        # Затем префиксы
        for prefix, handler in self._prefix_handlers:
            if data.startswith(prefix + '_'):
                suffix = data[len(prefix) + 1:]
                return handler, suffix
        
        return None


# ==================== TELEGRAM БОТ ====================

class TelegramBot:
    """Telegram бот с inline-меню и оптимизированными обработчиками"""
    
    def __init__(self, config: BotConfig, logger: logging.Logger, db: Database, 
                 parser: BrowserParser, rate_limiter: RateLimiter):
        self.config = config
        self.logger = logger
        self.db = db
        self.parser = parser
        self.rate_limiter = rate_limiter
        self.chat_id = config.telegram_chat_id
        self.update_offset = None
        self._api_base = f"https://api.telegram.org/bot{config.telegram_bot_token}"
        
        # Инициализация роутера
        self.router = CallbackRouter()
        self._register_handlers()
    
    def _register_handlers(self):
        """Регистрация всех обработчиков callback"""
        r = self.router
        
        # Главное меню
        r.register('back_main', self._handle_back_main)
        r.register('toggle_monitor', self._handle_toggle_monitor)
        r.register('check_now', self._handle_check_now)
        r.register('top_beautiful', self._handle_top_beautiful)
        r.register('favorites', self._handle_favorites)
        r.register('clear_favorites', self._handle_clear_favorites)
        r.register('search_menu', self._handle_search_menu)
        r.register('settings', self._handle_settings)
        r.register('stats', self._handle_stats)
        r.register('cleanup_cache', self._handle_cleanup_cache)
        
        # Настройки
        r.register('set_min_score', self._handle_set_min_score)
        r.register('set_max_price', self._handle_set_max_price)
        r.register('set_repeat', self._handle_set_repeat)
        r.register('set_same_end', self._handle_set_same_end)
        r.register('toggle_patterns', self._handle_toggle_patterns)
        r.register('vip_endings', self._handle_vip_endings)
        r.register('clear_vip', self._handle_clear_vip)
        
        # Динамические (с суффиксами)
        r.register('fav_*', self._handle_fav_toggle)
        r.register('similar_*', self._handle_similar)
        r.register('minscore_*', self._handle_minscore_set)
        r.register('maxprice_*', self._handle_maxprice_set)
        r.register('repeat_*', self._handle_repeat_set)
        r.register('sameend_*', self._handle_sameend_set)
    
    # === API Methods ===
    
    def _request(self, method: str, data: Dict = None) -> Optional[Dict]:
        """Запрос к Telegram API"""
        try:
            resp = requests.post(
                f"{self._api_base}/{method}",
                json=data,
                timeout=10
            )
            result = resp.json()
            if result.get('ok'):
                return result.get('result')
            else:
                self.logger.error(f"TG API error: {result.get('description')}")
        except Exception as e:
            self.logger.error(f"TG request error: {e}")
        return None
    
    def send(self, text: str, reply_markup: Dict = None,
             chat_id: int = None) -> Optional[int]:
        """Отправить сообщение"""
        data = {
            'chat_id': chat_id or self.chat_id,
            'text': text,
            'parse_mode': 'HTML',
            'disable_web_page_preview': True
        }
        if reply_markup:
            data['reply_markup'] = reply_markup
        
        result = self._request('sendMessage', data)
        return result.get('message_id') if result else None
    
    def edit(self, message_id: int, text: str, reply_markup: Dict = None):
        """Редактировать сообщение"""
        data = {
            'chat_id': self.chat_id,
            'message_id': message_id,
            'text': text,
            'parse_mode': 'HTML',
            'disable_web_page_preview': True
        }
        if reply_markup:
            data['reply_markup'] = reply_markup
        
        self._request('editMessageText', data)
    
    def answer_callback(self, callback_id: str, text: str = ''):
        """Ответить на callback"""
        self._request('answerCallbackQuery', {
            'callback_query_id': callback_id,
            'text': text
        })
    
    def get_updates(self) -> List[Dict]:
        """Получить обновления"""
        params = {'timeout': self.config.telegram_poll_timeout}
        if self.update_offset:
            params['offset'] = self.update_offset
        
        result = self._request('getUpdates', params)
        return result if result else []
    
    # === Keyboards ===
    
    def get_main_keyboard(self, settings: Dict) -> Dict:
        """Главное меню (делегирует helper)"""
        return build_main_keyboard(settings)
    
    def get_settings_keyboard(self, settings: Dict) -> Dict:
                """Меню настроек (делегирует helper)"""
                return build_settings_keyboard(settings)
    
    def get_number_keyboard(self, number: str, is_favorite: bool) -> Dict:
        """Клавиатура для карточки номера (делегирует helper)"""
        return build_number_keyboard(number, is_favorite)
    
    # === Formatting ===
    
    @staticmethod
    def format_number(num: str) -> str:
        """Форматирование номера (делегирует helper)"""
        return format_phone(num)
    
    def format_number_card(self, n: Dict, is_favorite: bool = False) -> str:
        """Карточка номера (делегирует helper)"""
        return format_number_card(n, is_favorite)
    
    # === Callback Handlers ===
    
    def _handle_back_main(self, ctx: Dict):
        settings = self.db.get_user_settings(ctx['user_id'])
        self.answer_callback(ctx['callback_id'])
        self.edit(ctx['message_id'], "🤖 <b>Tele2 Beauty Bot</b>\n\nВыберите действие:",
                  self.get_main_keyboard(settings))
    
    def _handle_toggle_monitor(self, ctx: Dict):
        settings = self.db.get_user_settings(ctx['user_id'])
        settings['monitoring_enabled'] = not settings.get('monitoring_enabled', True)
        self.db.save_user_settings(ctx['user_id'], settings)
        
        status = "включён ✅" if settings['monitoring_enabled'] else "на паузе ⏸"
        self.answer_callback(ctx['callback_id'], f"Мониторинг {status}")
        self.edit(ctx['message_id'], f"🤖 <b>Tele2 Beauty Bot</b>\n\nМониторинг {status}",
                  self.get_main_keyboard(settings))
    
    def _handle_check_now(self, ctx: Dict):
        can_request, error_msg = self.rate_limiter.can_request()
        if not can_request:
            self.answer_callback(ctx['callback_id'], error_msg)
            return
        
        self.rate_limiter.record_request()
        self.answer_callback(ctx['callback_id'], "Проверяю...")
        self.edit(ctx['message_id'], "🔍 <b>Проверка номеров...</b>\n\n⏳ Загружаю сайт Tele2...")
        
        numbers = self.parser.fetch_numbers()
        settings = self.db.get_user_settings(ctx['user_id'])
        
        if not numbers:
            self.edit(ctx['message_id'],
                      "❌ <b>Не удалось загрузить номера</b>\n\nПопробуйте позже",
                      self.get_main_keyboard(settings))
            return
        
        # Batch-сохранение
        new_count, updated_count = self.db.upsert_numbers_batch(numbers)
        self.db.log_event('parse', {'total': len(numbers), 'new': new_count})
        
        # Фильтрация
        min_score = settings.get('min_beauty_score', 20)
        only_free = settings.get('only_free', True)
        
        beautiful = [n for n in numbers
                     if n.get('beauty_score', 0) >= min_score
                     and (not only_free or n.get('is_free'))]
        
        msg = f"📊 <b>Результаты проверки</b>\n\n"
        msg += f"Всего номеров: {len(numbers)}\n"
        msg += f"Новых в кэше: {new_count}\n"
        msg += f"💎 Подходящих (скор≥{min_score}): {len(beautiful)}\n\n"
        
        if beautiful:
            msg += "<b>Топ найденных:</b>\n\n"
            for n in sorted(beautiful, key=lambda x: x.get('beauty_score', 0), 
                           reverse=True)[:self.config.max_numbers_in_message]:
                is_fav = self.db.is_favorite(ctx['user_id'], n['number'])
                msg += self.format_number_card(n, is_fav) + "\n\n"
        else:
            msg += "<i>Красивых номеров по вашим критериям не найдено</i>\n"
            msg += "\n💡 Попробуйте изменить критерии в настройках"
        
        self.edit(ctx['message_id'], msg, self.get_main_keyboard(settings))
    
    def _handle_top_beautiful(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        settings = self.db.get_user_settings(ctx['user_id'])
        
        min_score = settings.get('min_beauty_score', 20)
        only_free = settings.get('only_free', True)
        max_price = settings.get('max_price')
        
        top = self.db.get_top_beautiful(20, only_free, min_score, max_price)
        
        if not top:
            msg = "💎 <b>Топ красивых номеров</b>\n\n"
            msg += "<i>Пока нет номеров в кэше. Нажмите \"Проверить\" для парсинга.</i>"
        else:
            msg = f"💎 <b>Топ красивых номеров</b> (скор≥{min_score})\n\n"
            for n in top[:self.config.max_numbers_in_message]:
                is_fav = self.db.is_favorite(ctx['user_id'], n['number'])
                msg += self.format_number_card(n, is_fav) + "\n\n"
        
        keyboard = {'inline_keyboard': [
            [{'text': '🔄 Обновить', 'callback_data': 'top_beautiful'}],
            [{'text': '◀️ Назад', 'callback_data': 'back_main'}]
        ]}
        self.edit(ctx['message_id'], msg, keyboard)
    
    def _handle_favorites(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        
        favs = self.db.get_favorites(ctx['user_id'], self.config.max_favorites_display)
        
        if not favs:
            msg = "⭐ <b>Избранное</b>\n\n<i>Пока пусто. Добавьте номера из результатов поиска.</i>"
        else:
            msg = f"⭐ <b>Избранное</b> ({len(favs)} номеров)\n\n"
            for f in favs:
                pretty = self.format_number(f['number'])
                score = f.get('beauty_score', 0) or 0
                msg += f"📱 <code>{pretty}</code> — {score}/100\n"
        
        keyboard = {'inline_keyboard': [
            [{'text': '🗑 Очистить всё', 'callback_data': 'clear_favorites'}],
            [{'text': '◀️ Назад', 'callback_data': 'back_main'}]
        ]}
        self.edit(ctx['message_id'], msg, keyboard)
    
    def _handle_clear_favorites(self, ctx: Dict):
        count = self.db.clear_favorites(ctx['user_id'])
        self.answer_callback(ctx['callback_id'], f"Удалено {count} номеров")
        self.edit(ctx['message_id'], "⭐ <b>Избранное</b>\n\n<i>Очищено.</i>", {
            'inline_keyboard': [[{'text': '◀️ Назад', 'callback_data': 'back_main'}]]
        })
    
    def _handle_fav_toggle(self, ctx: Dict, number: str):
        if self.db.is_favorite(ctx['user_id'], number):
            self.db.remove_favorite(ctx['user_id'], number)
            self.answer_callback(ctx['callback_id'], "Удалено из избранного")
        else:
            self.db.add_favorite(ctx['user_id'], number)
            self.answer_callback(ctx['callback_id'], "Добавлено в избранное ⭐")
    
    def _handle_similar(self, ctx: Dict, number: str):
        self.answer_callback(ctx['callback_id'])
        
        # Ищем похожие по последним 4 цифрам
        pattern = number[-4:]
        results = self.db.search_by_pattern(pattern, 10)
        
        if results:
            msg = f"🔍 <b>Похожие на ...{pattern}</b>\n\n"
            for n in results:
                is_fav = self.db.is_favorite(ctx['user_id'], n['number'])
                msg += self.format_number_card(n, is_fav) + "\n\n"
        else:
            msg = f"🔍 <b>Похожие на ...{pattern}</b>\n\n<i>Ничего не найдено</i>"
        
        keyboard = {'inline_keyboard': [
            [{'text': '◀️ Назад', 'callback_data': 'back_main'}]
        ]}
        self.edit(ctx['message_id'], msg, keyboard)
    
    def _handle_search_menu(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        
        msg = "🔎 <b>Поиск номеров</b>\n\n"
        msg += "Отправьте шаблон для поиска:\n\n"
        msg += "• <code>*77</code> — две семёрки в конце\n"
        msg += "• <code>1990#</code> — содержит 1990\n"
        msg += "• <code>31*12</code> — дата рождения\n"
        msg += "• <code>777</code> — три семёрки подряд\n\n"
        msg += "<i>* = любая цифра, # = любые цифры</i>"
        
        keyboard = {'inline_keyboard': [
            [{'text': '◀️ Назад', 'callback_data': 'back_main'}]
        ]}
        self.edit(ctx['message_id'], msg, keyboard)
    
    def _handle_settings(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        settings = self.db.get_user_settings(ctx['user_id'])
        self.edit(ctx['message_id'], "⚙️ <b>Настройки</b>\n\nНастройте критерии красоты номеров:",
                  self.get_settings_keyboard(settings))
    
    def _handle_set_min_score(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        keyboard = {'inline_keyboard': [
            [
                {'text': '10', 'callback_data': 'minscore_10'},
                {'text': '20', 'callback_data': 'minscore_20'},
                {'text': '30', 'callback_data': 'minscore_30'},
            ],
            [
                {'text': '40', 'callback_data': 'minscore_40'},
                {'text': '50', 'callback_data': 'minscore_50'},
                {'text': '60', 'callback_data': 'minscore_60'},
            ],
            [{'text': '◀️ Назад', 'callback_data': 'settings'}]
        ]}
        self.edit(ctx['message_id'], "🎯 <b>Минимальный скор красоты</b>\n\n"
                  "Номера с меньшим скором будут игнорироваться", keyboard)
    
    def _handle_minscore_set(self, ctx: Dict, value: str):
        val = int(value)
        settings = self.db.get_user_settings(ctx['user_id'])
        settings['min_beauty_score'] = val
        self.db.save_user_settings(ctx['user_id'], settings)
        self.answer_callback(ctx['callback_id'], f"Установлено: {val}+")
        self.edit(ctx['message_id'], "⚙️ <b>Настройки</b>", self.get_settings_keyboard(settings))
    
    def _handle_set_max_price(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        keyboard = {'inline_keyboard': [
            [
                {'text': 'Бесплатные', 'callback_data': 'maxprice_0'},
                {'text': '≤500₽', 'callback_data': 'maxprice_500'},
            ],
            [
                {'text': '≤1000₽', 'callback_data': 'maxprice_1000'},
                {'text': '≤5000₽', 'callback_data': 'maxprice_5000'},
            ],
            [{'text': 'Любая', 'callback_data': 'maxprice_-1'}],
            [{'text': '◀️ Назад', 'callback_data': 'settings'}]
        ]}
        self.edit(ctx['message_id'], "💰 <b>Максимальная цена</b>", keyboard)
    
    def _handle_maxprice_set(self, ctx: Dict, value: str):
        val = int(value)
        settings = self.db.get_user_settings(ctx['user_id'])
        settings['max_price'] = val if val >= 0 else None
        settings['only_free'] = val == 0
        self.db.save_user_settings(ctx['user_id'], settings)
        self.answer_callback(ctx['callback_id'], "Сохранено")
        self.edit(ctx['message_id'], "⚙️ <b>Настройки</b>", self.get_settings_keyboard(settings))
    
    def _handle_set_repeat(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        keyboard = {'inline_keyboard': [
            [
                {'text': '2', 'callback_data': 'repeat_2'},
                {'text': '3', 'callback_data': 'repeat_3'},
                {'text': '4', 'callback_data': 'repeat_4'},
            ],
            [{'text': '❌ Выкл', 'callback_data': 'repeat_0'}],
            [{'text': '◀️ Назад', 'callback_data': 'settings'}]
        ]}
        self.edit(ctx['message_id'], "🔢 <b>Минимум повторов подряд</b>\n\nПример: 77, 555, 8888", 
                  keyboard)
    
    def _handle_repeat_set(self, ctx: Dict, value: str):
        val = int(value)
        settings = self.db.get_user_settings(ctx['user_id'])
        bc = settings.get('beauty_config', {})
        bc['min_repeat'] = val
        settings['beauty_config'] = bc
        self.db.save_user_settings(ctx['user_id'], settings)
        self.answer_callback(ctx['callback_id'], f"Установлено: {val}" if val else "Выключено")
        self.edit(ctx['message_id'], "⚙️ <b>Настройки</b>", self.get_settings_keyboard(settings))
    
    def _handle_set_same_end(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        keyboard = {'inline_keyboard': [
            [
                {'text': '2', 'callback_data': 'sameend_2'},
                {'text': '3', 'callback_data': 'sameend_3'},
                {'text': '4', 'callback_data': 'sameend_4'},
            ],
            [{'text': '❌ Выкл', 'callback_data': 'sameend_0'}],
            [{'text': '◀️ Назад', 'callback_data': 'settings'}]
        ]}
        self.edit(ctx['message_id'], "🔚 <b>Одинаковых цифр в конце</b>\n\nПример: ...77, ...555", 
                  keyboard)
    
    def _handle_sameend_set(self, ctx: Dict, value: str):
        val = int(value)
        settings = self.db.get_user_settings(ctx['user_id'])
        bc = settings.get('beauty_config', {})
        bc['same_last_digits'] = val
        settings['beauty_config'] = bc
        self.db.save_user_settings(ctx['user_id'], settings)
        self.answer_callback(ctx['callback_id'], f"Установлено: {val}" if val else "Выключено")
        self.edit(ctx['message_id'], "⚙️ <b>Настройки</b>", self.get_settings_keyboard(settings))
    
    def _handle_toggle_patterns(self, ctx: Dict):
        settings = self.db.get_user_settings(ctx['user_id'])
        bc = settings.get('beauty_config', {})
        bc['patterns_enabled'] = not bc.get('patterns_enabled', True)
        settings['beauty_config'] = bc
        self.db.save_user_settings(ctx['user_id'], settings)
        
        status = "включены" if bc['patterns_enabled'] else "выключены"
        self.answer_callback(ctx['callback_id'], f"Паттерны {status}")
        self.edit(ctx['message_id'], "⚙️ <b>Настройки</b>", self.get_settings_keyboard(settings))
    
    def _handle_vip_endings(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        settings = self.db.get_user_settings(ctx['user_id'])
        bc = settings.get('beauty_config', {})
        endings = bc.get('endings', [])
        
        msg = "📝 <b>VIP-окончания</b>\n\n"
        if endings:
            msg += "Текущие: " + ", ".join(endings) + "\n\n"
        else:
            msg += "Пока не добавлены\n\n"
        msg += "Отправьте окончание номера (например: 7777)"
        
        keyboard = {'inline_keyboard': [
            [{'text': '🗑 Очистить все', 'callback_data': 'clear_vip'}],
            [{'text': '◀️ Назад', 'callback_data': 'settings'}]
        ]}
        self.edit(ctx['message_id'], msg, keyboard)
    
    def _handle_clear_vip(self, ctx: Dict):
        settings = self.db.get_user_settings(ctx['user_id'])
        bc = settings.get('beauty_config', {})
        bc['endings'] = []
        settings['beauty_config'] = bc
        self.db.save_user_settings(ctx['user_id'], settings)
        self.answer_callback(ctx['callback_id'], "VIP-окончания очищены")
        self.edit(ctx['message_id'], "⚙️ <b>Настройки</b>", self.get_settings_keyboard(settings))
    
    def _handle_stats(self, ctx: Dict):
        self.answer_callback(ctx['callback_id'])
        
        stats = self.db.get_stats(24)
        
        msg = "📊 <b>Статистика</b>\n\n"
        msg += f"📦 Номеров в кэше: {stats['total_numbers']}\n"
        msg += f"🆓 Из них бесплатных: {stats['free_numbers']}\n\n"
        
        msg += "<b>За последние 24 часа:</b>\n"
        events = stats['events']
        msg += f"• Парсингов: {events.get('parse', 0)}\n"
        msg += f"• Ошибок: {events.get('error', 0)}\n\n"
        
        if stats['recent_errors']:
            msg += "<b>Последние ошибки:</b>\n"
            for err in stats['recent_errors'][:3]:
                msg += f"• {err['time']}: {str(err['data'])[:50]}\n"
        
        keyboard = {'inline_keyboard': [
            [{'text': '🧹 Очистить кэш', 'callback_data': 'cleanup_cache'}],
            [{'text': '◀️ Назад', 'callback_data': 'back_main'}]
        ]}
        self.edit(ctx['message_id'], msg, keyboard)
    
    def _handle_cleanup_cache(self, ctx: Dict):
        deleted = self.db.cleanup_old(3)
        self.answer_callback(ctx['callback_id'], f"Удалено {deleted} номеров")
    
    # === Main Handlers ===
    
    def handle_callback(self, callback: Dict):
        """Обработка нажатий кнопок через роутер"""
        data = callback.get('data', '')
        callback_id = callback.get('id')
        message = callback.get('message', {})
        message_id = message.get('message_id')
        user_id = callback.get('from', {}).get('id', self.chat_id)
        
        self.logger.debug(f"Callback: {data}")
        
        ctx = {
            'callback_id': callback_id,
            'message_id': message_id,
            'user_id': user_id
        }
        
        result = self.router.route(data)
        
        if result:
            handler, suffix = result
            if suffix is not None:
                handler(ctx, suffix)
            else:
                handler(ctx)
        else:
            self.answer_callback(callback_id)
    
    def handle_message(self, message: Dict):
        """Обработка текстовых сообщений"""
        text = message.get('text', '').strip()
        user_id = message.get('from', {}).get('id', self.chat_id)
        settings = self.db.get_user_settings(user_id)
        
        if text.startswith('/start') or text.startswith('/help'):
            self.send(
                "🤖 <b>Tele2 Beauty Bot v9.0</b>\n\n"
                "Бот находит красивые бесплатные номера на сайте Tele2.\n\n"
                "Выберите действие:",
                self.get_main_keyboard(settings)
            )
        
        elif text.startswith('/stats'):
            stats = self.db.get_stats(24)
            msg = f"📊 Номеров: {stats['total_numbers']}, ошибок: {stats['events'].get('error', 0)}"
            self.send(msg)
        
        elif text.startswith('/reset'):
            count = self.db.reset_notifications()
            self.send(f"✅ Сброшено {count} уведомлений")
        
        # Поиск по шаблону
        elif re.match(r'^[\d*#]+$', text) and len(text) >= 2:
            results = self.db.search_by_pattern(text, 20)
            
            if results:
                msg = f"🔎 <b>Результаты поиска: {text}</b>\n\n"
                for n in results[:self.config.max_numbers_in_message]:
                    is_fav = self.db.is_favorite(user_id, n['number'])
                    msg += self.format_number_card(n, is_fav) + "\n\n"
            else:
                msg = f"🔎 <b>Поиск: {text}</b>\n\n<i>Ничего не найдено в кэше.</i>"
            
            self.send(msg, self.get_main_keyboard(settings))
        
        # VIP-окончание
        elif text.isdigit() and 2 <= len(text) <= 6:
            bc = settings.get('beauty_config', {})
            endings = bc.get('endings', [])
            
            if text not in endings:
                endings.append(text)
                bc['endings'] = endings
                settings['beauty_config'] = bc
                self.db.save_user_settings(user_id, settings)
                self.send(f"✅ VIP-окончание добавлено: {text}")
            else:
                self.send(f"⚠️ Окончание {text} уже есть")


# ==================== ГЛАВНЫЙ ЦИКЛ ====================

def main():
    """Главная функция"""
    # Загрузка конфигурации
    config = BotConfig.from_env()
    
    try:
        config.validate()
    except ValueError as e:
        print(str(e))
        sys.exit(1)
    
    # Рандомизация интервала
    config.poll_interval += random.randint(-10, 15)
    
    # Инициализация компонентов
    logger = setup_logger(config.log_file)
    logger.info("=" * 50)
    logger.info("🚀 TELE2 BEAUTY BOT v9.0 (Optimized)")
    logger.info("=" * 50)
    
    db = Database(config.db_path, logger)
    rate_limiter = RateLimiter(config.max_requests_per_minute, config.max_parse_per_hour)
    scorer = BeautyScorer()
    number_parser = NumberParser(scorer)
    browser_parser = BrowserParser(config, logger, number_parser, db)
    
    if not browser_parser.init():
        logger.error("❌ Не удалось запустить браузер!")
        return
    
    bot = TelegramBot(config, logger, db, browser_parser, rate_limiter)
    
    # Стартовое сообщение
    settings = db.get_user_settings(config.telegram_chat_id)
    bot.send(
        "🚀 <b>Tele2 Beauty Bot v9.0</b>\n\n"
        "✅ Бот запущен и готов к работе!\n\n"
        "Новые функции:\n"
        "• 💎 Скоринг красоты (0-100)\n"
        "• ⭐ Избранное\n"
        "• 🔎 Поиск по шаблону\n"
        "• 📊 Статистика и кэш\n"
        "• ⚡ Оптимизированная производительность\n\n"
        "Выберите действие:",
        build_main_keyboard(settings)
    )
    
    last_check = 0
    consecutive_failures = 0
    
    try:
        while True:
            # Telegram polling
            try:
                updates = bot.get_updates()
                
                for u in updates:
                    bot.update_offset = u['update_id'] + 1
                    
                    # Callback от кнопок
                    if 'callback_query' in u:
                        cb = u['callback_query']
                        if cb.get('message', {}).get('chat', {}).get('id') == config.telegram_chat_id:
                            bot.handle_callback(cb)
                    
                    # Текстовые сообщения
                    msg = u.get('message')
                    if msg and msg.get('chat', {}).get('id') == config.telegram_chat_id:
                        bot.handle_message(msg)
            
            except Exception as e:
                logger.error(f"Ошибка polling: {e}")
            
            # Автоматическая проверка
            settings = db.get_user_settings(config.telegram_chat_id)
            
            if settings.get('monitoring_enabled', True):
                if time.time() - last_check >= config.poll_interval:
                    last_check = time.time()
                    
                    if consecutive_failures >= config.max_failures:
                        logger.warning("⚠️ Много ошибок, пауза...")
                        time.sleep(config.poll_interval)
                        consecutive_failures = 0
                        continue
                    
                    can_request, _ = rate_limiter.can_request()
                    if not can_request:
                        continue
                    
                    rate_limiter.record_request()
                    
                    numbers = browser_parser.fetch_numbers()
                    
                    if not numbers:
                        consecutive_failures += 1
                        continue
                    
                    consecutive_failures = 0
                    
                    # Batch-сохранение
                    new_count, _ = db.upsert_numbers_batch(numbers)
                    
                    # Уведомления
                    if settings.get('notify_on_match', True):
                        min_score = settings.get('min_beauty_score', 30)
                        only_free = settings.get('only_free', True)
                        
                        unnotified = db.get_unnotified(
                            min_score, only_free, 
                            config.max_notifications_per_batch
                        )
                        
                        notified_numbers = []
                        for n in unnotified:
                            msg = bot.format_number_card(n)
                            msg = f"💎 <b>Новый красивый номер!</b>\n\n{msg}\n\n"
                            msg += f"🔗 <a href='https://msk.t2.ru/shop/number'>Открыть на сайте</a>"
                            
                            bot.send(msg, build_number_keyboard(n['number'], False))
                            notified_numbers.append(n['number'])
                            
                            time.sleep(0.5)
                        
                        # Batch-пометка как уведомлённых
                        if notified_numbers:
                            db.mark_notified_batch(notified_numbers)
            
            time.sleep(0.5)
            
    except KeyboardInterrupt:
        logger.info("👋 Остановка...")
        bot.send("👋 Бот остановлен")
    finally:
        browser_parser.close()
        logger.info("Браузер закрыт")


if __name__ == "__main__":
    main()  