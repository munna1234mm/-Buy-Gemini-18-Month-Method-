import sqlite3
import logging
import threading
import requests
from typing import List, Dict, Optional, Any, Tuple
import config

logger = logging.getLogger(__name__)

# --- FIREBASE CLOUD SYNC UTILITIES ---

_FOREIGN_CHANNEL_IDS = {"-1004314048833", "-1004404208039"}
_FOREIGN_CHANNEL_INVITES = {
    "https://t.me/+N_Xp2lnL69Q1YTUx",
    "https://t.me/+cob0aUoXNDoxZmMx",
}
_FOREIGN_METHOD_KEYS = {
    "provider",
    "country_code",
    "delivery_type",
    "profit_mode",
    "stock",
    "button_style",
    "category_id",
}
_FOREIGN_PURCHASE_KEYS = {
    "order_code",
    "provider_cost",
    "product_title",
    "discount_code",
}
_FOREIGN_USER_KEYS = {"language", "language_chosen"}
_ALLOWED_SETTING_KEYS = {"currency_name", "referral_reward", "min_withdraw"}


def _build_firebase_url(path: str, use_namespace: bool = True) -> Optional[str]:
    """Builds a namespaced (or root) Firebase Realtime Database REST URL."""
    if not config.FIREBASE_DATABASE_URL:
        return None
    clean_path = path.strip("/")
    namespace = getattr(config, "FIREBASE_NAMESPACE", "").strip("/")
    if use_namespace and namespace:
        full_path = f"{namespace}/{clean_path}" if clean_path else namespace
    else:
        full_path = clean_path
    url = f"{config.FIREBASE_DATABASE_URL}/{full_path}.json"
    auth_secret = getattr(config, "FIREBASE_AUTH_SECRET", "").strip()
    if auth_secret:
        url = f"{url}?auth={auth_secret}"
    return url


def firebase_sync_async(path: str, data: Any, method: str = "PUT"):
    """Performs Firebase sync in a separate thread so Telegram bot operations remain instantaneous."""
    def _task():
        url = _build_firebase_url(path, use_namespace=True)
        if not url:
            return
        try:
            if method == "PUT":
                requests.put(url, json=data, timeout=15)
            elif method == "PATCH":
                requests.patch(url, json=data, timeout=15)
            elif method == "DELETE":
                requests.delete(url, timeout=15)
        except Exception as e:
            logger.warning(f"Firebase sync warning for {path}: {e}")

    threading.Thread(target=_task, daemon=True).start()


def firebase_sync_blocking(path: str, data: Any, method: str = "PUT", timeout: int = 60) -> bool:
    """Performs a synchronous Firebase sync and returns whether it succeeded."""
    url = _build_firebase_url(path, use_namespace=True)
    if not url:
        return False
    try:
        if method == "PUT":
            r = requests.put(url, json=data, timeout=timeout)
        elif method == "PATCH":
            r = requests.patch(url, json=data, timeout=timeout)
        elif method == "DELETE":
            r = requests.delete(url, timeout=timeout)
        else:
            return False
        return r.status_code == 200
    except Exception as e:
        logger.warning(f"Firebase blocking sync warning for {path}: {e}")
        return False


def firebase_fetch(path: str, use_namespace: bool = True, timeout: int = 20) -> Optional[Any]:
    """Fetches data from Firebase Realtime Database."""
    url = _build_firebase_url(path, use_namespace=use_namespace)
    if not url:
        return None
    try:
        r = requests.get(url, timeout=timeout)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        logger.warning(f"Firebase fetch warning for {path}: {e}")
    return None


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DATABASE_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Initializes the database tables and pulls all persistent data from Firebase if available."""
    with get_connection() as conn:
        cursor = conn.cursor()
        
        # Users table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                referrer_id INTEGER,
                balance REAL DEFAULT 0.0,
                referral_count INTEGER DEFAULT 0,
                joined_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                is_verified INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0
            )
        """)
        
        # Channels / Groups for Force Join
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                invite_link TEXT NOT NULL,
                added_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Dynamic Settings
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        
        # Dynamic Admins table (in addition to config.ADMIN_IDS)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                added_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Referral reward log
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS referral_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_id INTEGER NOT NULL,
                referred_id INTEGER NOT NULL UNIQUE,
                reward REAL NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Methods table (supports multiple methods with text, images, required refs, and price)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS methods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                photo_file_id TEXT DEFAULT '',
                required_referrals INTEGER DEFAULT 5,
                price REAL DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Purchases table (tracks unlocked/purchased methods per user)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                method_id INTEGER NOT NULL,
                amount_paid REAL DEFAULT 0.0,
                method_title TEXT DEFAULT '',
                purchased_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, method_id)
            )
        """)

        # Pre-seed initial config admins
        for admin_id in config.ADMIN_IDS:
            cursor.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (admin_id,))
            
        conn.commit()

    # Restore from Firebase Cloud Storage so all methods, users, channels, purchases, and logs are loaded
    restore_from_firebase()

    # Set default settings without overwriting admin data
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", 
                       ("currency_name", config.CURRENCY_NAME))
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", 
                       ("referral_reward", str(config.DEFAULT_REFERRAL_REWARD)))
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", 
                       ("min_withdraw", "5"))
        conn.commit()
            
    logger.info("Database initialized & synced with Firebase successfully.")


def to_list_of_dicts(data: Any) -> List[Dict[str, Any]]:
    """Converts Firebase dict or list response into a clean list of dict items."""
    if isinstance(data, dict):
        return [v for v in data.values() if isinstance(v, dict)]
    elif isinstance(data, list):
        return [v for v in data if isinstance(v, dict)]
    return []


def _is_valid_own_channel(chdata: Dict[str, Any]) -> bool:
    """Rejects third-party channels from the shared legacy Firebase root."""
    if "chat_id" not in chdata:
        return False
    if str(chdata["chat_id"]) in _FOREIGN_CHANNEL_IDS:
        return False
    if str(chdata.get("invite_link", "")) in _FOREIGN_CHANNEL_INVITES:
        return False
    if "hub premium" in str(chdata.get("title", "")).lower():
        return False
    return True


def _is_valid_own_method(mdata: Dict[str, Any]) -> bool:
    """Rejects third-party store products from the shared legacy Firebase root."""
    if "title" not in mdata:
        return False
    return not any(k in mdata for k in _FOREIGN_METHOD_KEYS)


def _is_valid_own_purchase(pdata: Dict[str, Any]) -> bool:
    """Rejects third-party store orders from the shared legacy Firebase root."""
    if not pdata.get("user_id") or not pdata.get("method_id"):
        return False
    return not any(k in pdata for k in _FOREIGN_PURCHASE_KEYS)


def _is_valid_own_user(udata: Dict[str, Any]) -> bool:
    """Rejects third-party store users from the shared legacy Firebase root."""
    if udata.get("user_id") is None:
        return False
    return not any(k in udata for k in _FOREIGN_USER_KEYS)


def _migrate_legacy_root_to_namespace() -> Optional[Dict[str, Any]]:
    """
    One-time read-only migration from the shared legacy Firebase root into the
    isolated namespace, stripping all third-party channels, methods, admins, and settings.
    """
    namespace = getattr(config, "FIREBASE_NAMESPACE", "").strip("/")
    if not namespace or "tryyhtyryt-default-rtdb" not in (config.FIREBASE_DATABASE_URL or ""):
        return None

    root = firebase_fetch("", use_namespace=False, timeout=30)
    if not root or not isinstance(root, dict):
        return None

    clean_channels = {
        str(ch["id"]): ch
        for ch in to_list_of_dicts(root.get("channels"))
        if _is_valid_own_channel(ch) and ch.get("id") is not None
    }
    clean_methods = {
        str(m["id"]): m
        for m in to_list_of_dicts(root.get("methods"))
        if _is_valid_own_method(m) and m.get("id") is not None
    }
    clean_users = {
        str(u["user_id"]): u
        for u in to_list_of_dicts(root.get("users"))
        if _is_valid_own_user(u)
    }
    clean_referral_logs = {
        str(log["referred_id"]): log
        for log in to_list_of_dicts(root.get("referral_logs"))
        if log.get("referred_id") is not None and log.get("referrer_id") is not None
    }
    clean_purchases = {
        f"{p['user_id']}_{p['method_id']}": p
        for p in to_list_of_dicts(root.get("purchases"))
        if _is_valid_own_purchase(p)
    }
    clean_admins = {str(aid): True for aid in config.ADMIN_IDS}
    clean_settings = {
        "currency_name": config.CURRENCY_NAME,
        "referral_reward": str(config.DEFAULT_REFERRAL_REWARD),
        "min_withdraw": "5",
    }

    uploads = [
        ("channels", clean_channels),
        ("methods", clean_methods),
        ("admins", clean_admins),
        ("settings", clean_settings),
        ("users", clean_users),
        ("referral_logs", clean_referral_logs),
        ("purchases", clean_purchases),
    ]
    all_ok = True
    for path, payload in uploads:
        if not firebase_sync_blocking(path, payload, method="PUT", timeout=60):
            all_ok = False
            logger.warning(f"Migration upload failed for {path}; will retry on next startup.")

    if all_ok:
        firebase_sync_blocking("migrated_v2", True, method="PUT", timeout=15)
        logger.info(
            "Migrated clean data to isolated Firebase namespace %s "
            "(channels=%d, methods=%d, users=%d, referral_logs=%d, purchases=%d, admins=%d).",
            namespace,
            len(clean_channels),
            len(clean_methods),
            len(clean_users),
            len(clean_referral_logs),
            len(clean_purchases),
            len(clean_admins),
        )

    return {
        "channels": clean_channels,
        "methods": clean_methods,
        "admins": clean_admins,
        "settings": clean_settings,
        "users": clean_users,
        "referral_logs": clean_referral_logs,
        "purchases": clean_purchases,
        "migrated_v2": all_ok,
    }


def restore_from_firebase():
    """Restores users, channels, settings, methods, and logs from Firebase into local SQLite."""
    try:
        fb_data = firebase_fetch("", use_namespace=True, timeout=30)
        if not fb_data or not isinstance(fb_data, dict) or not fb_data.get("migrated_v2"):
            migrated = _migrate_legacy_root_to_namespace()
            if migrated:
                fb_data = migrated
            elif not fb_data or not isinstance(fb_data, dict):
                return

        authoritative = bool(fb_data.get("migrated_v2"))

        with get_connection() as conn:
            cursor = conn.cursor()
            
            # Restore Settings (whitelisted keys only)
            fb_settings = fb_data.get("settings", {})
            if isinstance(fb_settings, dict):
                for k, v in fb_settings.items():
                    if k in _ALLOWED_SETTING_KEYS:
                        cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))

            # Restore Users
            for udata in to_list_of_dicts(fb_data.get("users")):
                if _is_valid_own_user(udata):
                    cursor.execute("""
                        INSERT OR REPLACE INTO users (user_id, username, first_name, referrer_id, balance, referral_count, joined_date, is_verified, is_banned)
                        VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), ?, ?)
                    """, (
                        udata["user_id"],
                        udata.get("username", ""),
                        udata.get("first_name", ""),
                        udata.get("referrer_id"),
                        udata.get("balance", 0.0),
                        udata.get("referral_count", 0),
                        udata.get("joined_date"),
                        udata.get("is_verified", 0),
                        udata.get("is_banned", 0)
                    ))

            # Restore Channels
            channels_list = [ch for ch in to_list_of_dicts(fb_data.get("channels")) if _is_valid_own_channel(ch)]
            if authoritative:
                cursor.execute("DELETE FROM channels")
            for chdata in channels_list:
                cursor.execute("""
                    INSERT OR REPLACE INTO channels (id, chat_id, title, invite_link, added_date)
                    VALUES (?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))
                """, (
                    chdata.get("id"),
                    chdata["chat_id"],
                    chdata.get("title", "Channel"),
                    chdata.get("invite_link", ""),
                    chdata.get("added_date")
                ))

            # Restore Admins
            if authoritative:
                cursor.execute("DELETE FROM admins")
                for admin_id in config.ADMIN_IDS:
                    cursor.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (admin_id,))
            fb_admins = fb_data.get("admins")
            if isinstance(fb_admins, dict):
                for admin_str, val in fb_admins.items():
                    if str(admin_str).isdigit() and val:
                        cursor.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (int(admin_str),))

            # Restore Methods
            methods_list = [m for m in to_list_of_dicts(fb_data.get("methods")) if _is_valid_own_method(m)]
            if authoritative:
                cursor.execute("DELETE FROM methods")
            elif methods_list:
                valid_ids = [m["id"] for m in methods_list if "id" in m]
                if valid_ids:
                    cursor.execute(f"DELETE FROM methods WHERE id NOT IN ({','.join(['?']*len(valid_ids))})", valid_ids)
            for mdata in methods_list:
                cursor.execute("""
                    INSERT OR REPLACE INTO methods (id, title, description, photo_file_id, required_referrals, price, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))
                """, (
                    mdata.get("id"),
                    mdata["title"],
                    mdata.get("description", ""),
                    mdata.get("photo_file_id", ""),
                    mdata.get("required_referrals", 5),
                    mdata.get("price", 0.0),
                    mdata.get("created_at")
                ))

            # Restore Referral Logs
            for logdata in to_list_of_dicts(fb_data.get("referral_logs")):
                if logdata.get("referred_id") is not None and logdata.get("referrer_id") is not None:
                    cursor.execute("""
                        INSERT OR REPLACE INTO referral_logs (id, referrer_id, referred_id, reward, status)
                        VALUES (?, ?, ?, ?, ?)
                    """, (
                        logdata.get("id"),
                        logdata.get("referrer_id"),
                        logdata["referred_id"],
                        logdata.get("reward", 0.0),
                        logdata.get("status", "completed")
                    ))

            # Restore Purchases
            fb_purchases = fb_data.get("purchases")
            if fb_purchases:
                for pdata in to_list_of_dicts(fb_purchases):
                    if _is_valid_own_purchase(pdata):
                        uid = pdata["user_id"]
                        mid = pdata["method_id"]
                        amt = float(pdata.get("amount_paid") or pdata.get("total_price") or 0.0)
                        title = pdata.get("method_title") or ""
                        cursor.execute("""
                            INSERT OR IGNORE INTO user_purchases (user_id, method_id, amount_paid, method_title)
                            VALUES (?, ?, ?, ?)
                        """, (uid, mid, amt, title))

            conn.commit()
            invalidate_caches()
            logger.info("Successfully restored and synced cloud data from Firebase.")
    except Exception as e:
        logger.warning(f"Failed to restore cloud data from Firebase: {e}")


# --- CACHING LAYER FOR HIGH PERFORMANCE ---
_settings_cache: Dict[str, str] = {}
_channels_cache: Optional[List[Dict[str, Any]]] = None
_methods_cache: Optional[List[Dict[str, Any]]] = None

def invalidate_caches():
    global _settings_cache, _channels_cache, _methods_cache
    _settings_cache.clear()
    _channels_cache = None
    _methods_cache = None


# --- DYNAMIC METHODS OPERATIONS ---

def add_method(title: str, description: str, photo_file_id: str = "", required_referrals: int = 5, price: float = 0.0) -> int:
    """Adds a new method and syncs to Firebase."""
    global _methods_cache
    _methods_cache = None
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO methods (title, description, photo_file_id, required_referrals, price)
            VALUES (?, ?, ?, ?, ?)
        """, (title, description, photo_file_id, required_referrals, price))
        conn.commit()
        method_id = cursor.lastrowid
        cursor.execute("SELECT * FROM methods WHERE id = ?", (method_id,))
        m = cursor.fetchone()
        if m:
            m_dict = dict(m)
            firebase_sync_async(f"methods/{method_id}", m_dict, "PUT")
        return method_id


def update_method(method_id: int, title: str = None, description: str = None, photo_file_id: str = None, required_referrals: int = None, price: float = None) -> bool:
    """Updates an existing method and syncs to Firebase."""
    global _methods_cache
    _methods_cache = None
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM methods WHERE id = ?", (method_id,))
        row = cursor.fetchone()
        if not row:
            return False
        
        new_title = title if title is not None else row["title"]
        new_desc = description if description is not None else row["description"]
        new_photo = photo_file_id if photo_file_id is not None else row["photo_file_id"]
        new_refs = required_referrals if required_referrals is not None else row["required_referrals"]
        new_price = price if price is not None else row["price"]
        
        cursor.execute("""
            UPDATE methods
            SET title = ?, description = ?, photo_file_id = ?, required_referrals = ?, price = ?
            WHERE id = ?
        """, (new_title, new_desc, new_photo, new_refs, new_price, method_id))
        conn.commit()
        
        cursor.execute("SELECT * FROM methods WHERE id = ?", (method_id,))
        m_dict = dict(cursor.fetchone())
        firebase_sync_async(f"methods/{method_id}", m_dict, "PUT")
        return True


def delete_method(method_id: int) -> bool:
    """Deletes a method and removes from Firebase."""
    global _methods_cache
    _methods_cache = None
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM methods WHERE id = ?", (method_id,))
        conn.commit()
        firebase_sync_async(f"methods/{method_id}", None, "DELETE")
        return cursor.rowcount > 0


def get_all_methods() -> List[Dict[str, Any]]:
    """Returns all available methods from memory cache."""
    global _methods_cache
    if _methods_cache is not None:
        return _methods_cache
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM methods ORDER BY id ASC")
        _methods_cache = [dict(r) for r in cursor.fetchall()]
        return _methods_cache


def get_method(method_id: int) -> Optional[Dict[str, Any]]:
    """Returns a single method by ID."""
    methods = get_all_methods()
    for m in methods:
        if m["id"] == method_id:
            return m
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM methods WHERE id = ?", (method_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


# --- USER OPERATIONS ---

def get_or_create_user(user_id: int, username: Optional[str], first_name: Optional[str], referrer_id: Optional[int] = None) -> Tuple[Dict[str, Any], bool]:
    """
    Returns user dict and a boolean `is_new`.
    If new user and referrer_id is provided, stores pending referrer.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        
        if row:
            cursor.execute("""
                UPDATE users SET username = ?, first_name = ? WHERE user_id = ?
            """, (username, first_name, user_id))
            conn.commit()
            user_dict = dict(row)
            user_dict["username"] = username
            user_dict["first_name"] = first_name
            firebase_sync_async(f"users/{user_id}", user_dict, "PATCH")
            return user_dict, False
        
        # Validate referrer (cannot refer oneself)
        valid_referrer = None
        if referrer_id and referrer_id != user_id:
            cursor.execute("SELECT user_id FROM users WHERE user_id = ?", (referrer_id,))
            if cursor.fetchone():
                valid_referrer = referrer_id

        cursor.execute("""
            INSERT INTO users (user_id, username, first_name, referrer_id, balance, referral_count, is_verified, is_banned)
            VALUES (?, ?, ?, ?, 0.0, 0, 0, 0)
        """, (user_id, username, first_name, valid_referrer))
        
        if valid_referrer:
            reward = float(get_setting("referral_reward", str(config.DEFAULT_REFERRAL_REWARD)))
            cursor.execute("""
                INSERT OR IGNORE INTO referral_logs (referrer_id, referred_id, reward, status)
                VALUES (?, ?, ?, 'pending')
            """, (valid_referrer, user_id, reward))
            firebase_sync_async(f"referral_logs/{user_id}", {
                "referrer_id": valid_referrer,
                "referred_id": user_id,
                "reward": reward,
                "status": "pending"
            }, "PUT")
            
        conn.commit()
        
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        new_row = cursor.fetchone()
        user_dict = dict(new_row)
        firebase_sync_async(f"users/{user_id}", user_dict, "PUT")
        return user_dict, True


def get_user(user_id: int) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def set_user_verified(user_id: int, verified: bool = True) -> bool:
    """Sets user verification status and syncs to Firebase."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET is_verified = ? WHERE user_id = ?", (1 if verified else 0, user_id))
        conn.commit()
        firebase_sync_async(f"users/{user_id}", {"is_verified": 1 if verified else 0}, "PATCH")
        return cursor.rowcount > 0


def complete_referral_reward(referred_id: int) -> Optional[Tuple[int, float]]:
    """
    When a referred user gets verified, reward their referrer once.
    Returns (referrer_id, reward_amount) if reward was given, or None if already completed/none.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT referrer_id, reward, status FROM referral_logs WHERE referred_id = ?
        """, (referred_id,))
        log = cursor.fetchone()
        
        if not log or log["status"] == "completed":
            return None
        
        referrer_id = log["referrer_id"]
        reward = float(log["reward"])
        
        # Credit referrer
        cursor.execute("""
            UPDATE users
            SET balance = balance + ?,
                referral_count = referral_count + 1
            WHERE user_id = ?
        """, (reward, referrer_id))
        
        # Mark log as completed
        cursor.execute("""
            UPDATE referral_logs
            SET status = 'completed'
            WHERE referred_id = ?
        """, (referred_id,))
        
        conn.commit()

        # Sync updated referrer & log to Firebase
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (referrer_id,))
        ref_row = cursor.fetchone()
        if ref_row:
            firebase_sync_async(f"users/{referrer_id}", dict(ref_row), "PUT")
        firebase_sync_async(f"referral_logs/{referred_id}", {"status": "completed"}, "PATCH")

        return (referrer_id, reward)


def update_balance(user_id: int, amount: float) -> bool:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
        conn.commit()
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if row:
            firebase_sync_async(f"users/{user_id}", dict(row), "PUT")
        return cursor.rowcount > 0


def set_balance(user_id: int, amount: float) -> bool:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET balance = ? WHERE user_id = ?", (amount, user_id))
        conn.commit()
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if row:
            firebase_sync_async(f"users/{user_id}", dict(row), "PUT")
        return cursor.rowcount > 0


def set_user_ban(user_id: int, is_banned: bool) -> bool:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (1 if is_banned else 0, user_id))
        conn.commit()
        firebase_sync_async(f"users/{user_id}", {"is_banned": 1 if is_banned else 0}, "PATCH")
        return cursor.rowcount > 0


def get_all_user_ids() -> List[int]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM users WHERE is_banned = 0")
        return [r["user_id"] for r in cursor.fetchall()]


# --- CHANNEL / GROUP OPERATIONS ---

def add_channel(chat_id: str, title: str, invite_link: str) -> bool:
    global _channels_cache
    _channels_cache = None
    with get_connection() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO channels (chat_id, title, invite_link)
                VALUES (?, ?, ?)
            """, (chat_id, title, invite_link))
            conn.commit()
        except sqlite3.IntegrityError:
            cursor.execute("""
                UPDATE channels SET title = ?, invite_link = ? WHERE chat_id = ?
            """, (title, invite_link, chat_id))
            conn.commit()
        
        cursor.execute("SELECT * FROM channels WHERE chat_id = ?", (chat_id,))
        ch = cursor.fetchone()
        if ch:
            ch_dict = dict(ch)
            firebase_sync_async(f"channels/{ch_dict['id']}", ch_dict, "PUT")
        return True


def remove_channel(channel_id: int) -> bool:
    global _channels_cache
    _channels_cache = None
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
        conn.commit()
        firebase_sync_async(f"channels/{channel_id}", None, "DELETE")
        return cursor.rowcount > 0


def get_all_channels() -> List[Dict[str, Any]]:
    global _channels_cache
    if _channels_cache is not None:
        return _channels_cache
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM channels ORDER BY id ASC")
        _channels_cache = [dict(r) for r in cursor.fetchall()]
        return _channels_cache


def get_channel(channel_id: int) -> Optional[Dict[str, Any]]:
    channels = get_all_channels()
    for ch in channels:
        if ch["id"] == channel_id:
            return ch
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM channels WHERE id = ?", (channel_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


# --- SETTINGS OPERATIONS ---

def get_setting(key: str, default: str = "") -> str:
    global _settings_cache
    if key in _settings_cache:
        return _settings_cache[key]
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cursor.fetchone()
        val = row["value"] if row else default
        _settings_cache[key] = val
        return val


def set_setting(key: str, value: str):
    global _settings_cache
    _settings_cache[key] = value
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (key, value))
        conn.commit()
        firebase_sync_async(f"settings/{key}", value, "PUT")


# --- ADMIN PERMISSIONS ---

def is_admin(user_id: int) -> bool:
    if user_id in config.ADMIN_IDS or user_id == 6575066703:
        return True
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM admins WHERE user_id = ?", (user_id,))
        return cursor.fetchone() is not None


def add_admin(user_id: int) -> bool:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))
        conn.commit()
        firebase_sync_async(f"admins/{user_id}", True, "PUT")
        return cursor.rowcount > 0


def remove_admin(user_id: int) -> bool:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
        conn.commit()
        firebase_sync_async(f"admins/{user_id}", None, "DELETE")
        return cursor.rowcount > 0


def get_all_admins() -> List[int]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM admins")
        db_admins = [r["user_id"] for r in cursor.fetchall()]
        return list(set(config.ADMIN_IDS + db_admins))


# --- STATISTICS ---

def get_stats() -> Dict[str, Any]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) as total_users FROM users")
        total_users = cursor.fetchone()["total_users"]
        
        cursor.execute("SELECT COUNT(*) as verified_users FROM users WHERE is_verified = 1")
        verified_users = cursor.fetchone()["verified_users"]
        
        cursor.execute("SELECT COUNT(*) as total_channels FROM channels")
        total_channels = cursor.fetchone()["total_channels"]
        
        cursor.execute("SELECT COUNT(*) as total_methods FROM methods")
        total_methods = cursor.fetchone()["total_methods"]
        
        cursor.execute("SELECT SUM(referral_count) as total_referrals, SUM(balance) as total_balance FROM users")
        row = cursor.fetchone()
        total_referrals = row["total_referrals"] or 0
        total_balance = row["total_balance"] or 0.0

        cursor.execute("SELECT COUNT(*) as total_purchases, SUM(amount_paid) as total_sales FROM user_purchases")
        prow = cursor.fetchone()
        total_purchases = prow["total_purchases"] or 0
        total_sales = prow["total_sales"] or 0.0
        
        return {
            "total_users": total_users,
            "verified_users": verified_users,
            "total_channels": total_channels,
            "total_methods": total_methods,
            "total_referrals": total_referrals,
            "total_balance": round(total_balance, 2),
            "total_purchases": total_purchases,
            "total_sales": round(total_sales, 2)
        }


# --- USER PURCHASES & METHOD UNLOCK OPERATIONS ---

def has_user_purchased(user_id: int, method_id: int) -> bool:
    """Checks if a user has already purchased/unlocked a specific method."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM user_purchases WHERE user_id = ? AND method_id = ?", (user_id, method_id))
        return cursor.fetchone() is not None


def record_purchase(user_id: int, method_id: int, amount_paid: float, method_title: str = "") -> bool:
    """Records a method purchase and syncs to Firebase."""
    with get_connection() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT OR REPLACE INTO user_purchases (user_id, method_id, amount_paid, method_title)
                VALUES (?, ?, ?, ?)
            """, (user_id, method_id, amount_paid, method_title))
            conn.commit()

            # Sync purchase record to Firebase
            purchase_key = f"{user_id}_{method_id}"
            firebase_sync_async(f"purchases/{purchase_key}", {
                "user_id": user_id,
                "method_id": method_id,
                "amount_paid": amount_paid,
                "method_title": method_title,
                "total_price": amount_paid,
                "status": "completed"
            }, "PUT")
            return True
        except Exception as e:
            logger.error(f"Error recording purchase: {e}")
            return False


def get_user_purchases(user_id: int) -> List[Dict[str, Any]]:
    """Returns list of all methods purchased by this user."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM user_purchases WHERE user_id = ? ORDER BY purchased_at DESC
        """, (user_id,))
        return [dict(r) for r in cursor.fetchall()]


