"""
Kullanıcı Kimlik Doğrulama Modülü
Flask-Login ile entegre oturum yönetimi
"""
import os
import sqlite3
from datetime import datetime
from flask_login import UserMixin
from flask_bcrypt import Bcrypt

from config import DB_PATH as DB_NAME, BASE_DIR
bcrypt = Bcrypt()


class User(UserMixin):
    """
    Flask-Login için kullanıcı modeli.
    UserMixin: is_authenticated, is_active, is_anonymous, get_id() sağlar.
    """
    def __init__(self, id, email, password_hash, is_premium=False, is_admin=False, demo_used=False,
                 created_at=None, email_verified=True, terms_accepted_at=None, premium_until=None):
        self.id = id
        self.email = email
        self.password_hash = password_hash
        self.is_premium = is_premium
        self.is_admin = is_admin
        self.demo_used = demo_used
        self.created_at = created_at
        self.email_verified = email_verified
        self.terms_accepted_at = terms_accepted_at
        # users.premium_until kolonu (abonelik altyapısı) henüz yoksa None kalır
        self.premium_until = premium_until

    @staticmethod
    def _from_row(row):
        """sqlite3.Row -> User. Opsiyonel kolonlar (email_verified, premium_until...) yoksa varsayılan."""
        if row is None:
            return None
        keys = set(row.keys())

        def opt(name, default=None):
            return row[name] if name in keys else default

        verified = opt("email_verified", 1)
        return User(
            id=row["id"], email=row["email"], password_hash=row["password_hash"],
            is_premium=bool(opt("is_premium", 0)), is_admin=bool(opt("is_admin", 0)),
            demo_used=bool(opt("demo_used", 0)), created_at=opt("created_at"),
            email_verified=bool(1 if verified is None else verified),
            terms_accepted_at=opt("terms_accepted_at"),
            premium_until=opt("premium_until"),
        )

    @staticmethod
    def _fetch_one(where_sql, params):
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(f"SELECT * FROM users WHERE {where_sql}", params).fetchone()
        finally:
            conn.close()
        return User._from_row(row)

    @staticmethod
    def get_by_id(user_id):
        """ID ile kullanıcı bul"""
        return User._fetch_one("id = ?", (user_id,))

    @staticmethod
    def get_by_email(email):
        """Email ile kullanıcı bul"""
        normalized_email = (email or "").strip()
        return User._fetch_one("lower(email) = lower(?)", (normalized_email,))

    @staticmethod
    def create(email, password, email_verified=False, terms_accepted_at=None):
        """Yeni kullanıcı oluştur.

        Yeni kayıtlar varsayılan olarak doğrulanmamış (email_verified=0) başlar;
        kolonun DEFAULT 1 olması yalnızca migrasyon öncesi mevcut kullanıcılar içindir.
        """
        normalized_email = (email or "").strip().lower()
        password_hash = bcrypt.generate_password_hash(password).decode('utf-8')

        sql = """
            INSERT INTO users (email, password_hash, is_premium, is_admin, demo_used,
                               email_verified, terms_accepted_at)
            VALUES (?, ?, 0, 0, 0, ?, ?)
        """
        params = (normalized_email, password_hash, 1 if email_verified else 0, terms_accepted_at)
        for attempt in range(2):
            conn = sqlite3.connect(DB_NAME)
            try:
                c = conn.cursor()
                c.execute(sql, params)
                conn.commit()
                user_id = c.lastrowid
            except sqlite3.IntegrityError:
                return None  # Email zaten mevcut
            except sqlite3.OperationalError as e:
                # Şema henüz güncellenmemiş (setup_users_table çalışmamış) -> bir kez kur, tekrar dene
                if attempt == 0 and "no such column" in str(e):
                    conn.close()
                    setup_users_table()
                    continue
                raise
            finally:
                conn.close()
            return User.get_by_id(user_id)
        return None

    def check_password(self, password):
        """Şifre kontrolü"""
        if not password or not self.password_hash:
            return False
        try:
            return bcrypt.check_password_hash(self.password_hash, password)
        except ValueError:  # bozuk / bcrypt olmayan hash
            return False

    # --- Oturum parmak izi -------------------------------------------------
    # Flask-Login oturum/hatirla cerezine get_id() degerini yazar. Degere sifre
    # ozetinden turetilen bir parmak izi eklenir; sifre degisince/sifirlaninca
    # diger cihazlardaki acik oturumlar ve "beni hatirla" cerezleri gecersizlesir.
    def session_fingerprint(self):
        import hashlib
        import hmac
        try:
            from flask import current_app
            secret = current_app.secret_key
        except RuntimeError:
            secret = None
        if not secret:
            from config import SECRET_KEY as secret
        if isinstance(secret, str):
            secret = secret.encode('utf-8')
        msg = f"{self.id}:{self.password_hash or ''}".encode('utf-8')
        return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:24]

    def get_id(self):
        return f"{self.id}:{self.session_fingerprint()}"

    @staticmethod
    def get_by_session_id(session_id):
        """get_id() ile uretilen degerden kullaniciyi yukler; parmak izi uymazsa None."""
        import hmac
        value = str(session_id or '')
        uid, sep, fingerprint = value.partition(':')
        if not sep or not uid.isdigit() or not fingerprint:
            return None  # eski bicim (yalnizca id) veya bozuk deger -> yeniden giris
        user = User.get_by_id(int(uid))
        if user is None or not hmac.compare_digest(user.session_fingerprint(), fingerprint):
            return None
        return user

    def set_password(self, new_password):
        """Şifreyi günceller (DB + nesne). Eski şifre sıfırlama bağlantıları geçersizleşir."""
        new_hash = bcrypt.generate_password_hash(new_password).decode('utf-8')
        conn = sqlite3.connect(DB_NAME)
        try:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, self.id))
            conn.commit()
        finally:
            conn.close()
        self.password_hash = new_hash

    def mark_email_verified(self):
        conn = sqlite3.connect(DB_NAME)
        try:
            conn.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (self.id,))
            conn.commit()
        finally:
            conn.close()
        self.email_verified = True


# Kullanıcı hesabı silinirken kullanıcının satırları da silinecek tablolar (user_id kolonu olan).
# Yeni kullanıcıya ait tablo eklenirse buraya eklenmelidir.
USER_OWNED_TABLES = ("user_portfolios", "leaderboard")


def delete_user_account(user_id):
    """Kullanıcıyı ve ona ait satırları (portföyler, liderlik kayıtları) tek işlemde siler.

    Dönüş: silinen kullanıcı satırı sayısı (0 veya 1).
    """
    conn = sqlite3.connect(DB_NAME, timeout=30.0)
    try:
        existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with conn:  # tek transaction: hata olursa hiçbir şey silinmez
            for table in USER_OWNED_TABLES:
                if table in existing:
                    conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return cur.rowcount
    finally:
        conn.close()


LEGACY_USERS_MIGRATED_KEY = "legacy_users_migrated"


def _migrate_users_from_legacy_db():
    """
    Eski projem/mpt_veritabani.db kullanicilarini ana DB'ye tasir (TEK SEFERLIK).

    - Ana DB'de zaten var olan kullanicilara ASLA dokunulmaz (sifre/premium/admin
      ana DB'de verildiyse geri alinmaz); sadece ana DB'de olmayanlar eklenir.
    - Basarili calisma app_meta tablosuna 'legacy_users_migrated' olarak kaydedilir,
      sonraki acilislarda tekrar calismaz.
    - Legacy DB yolu MPT_LEGACY_DB_PATH ile degistirilebilir; salt-okunur acilir.
    """
    from db.migrate_legacy import get_legacy_db_path, connect_readonly
    from db.schema import get_meta, set_meta

    legacy_db = get_legacy_db_path()
    if not os.path.isfile(legacy_db) or os.path.normcase(os.path.abspath(legacy_db)) == os.path.normcase(os.path.abspath(DB_NAME)):
        return

    try:
        dst = sqlite3.connect(DB_NAME, timeout=30.0)
        try:
            if get_meta(dst, LEGACY_USERS_MIGRATED_KEY):
                return

            src = connect_readonly(legacy_db)
            try:
                sc = src.cursor()
                sc.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
                rows = []
                if sc.fetchone():
                    src_cols = {r[1] for r in sc.execute("PRAGMA table_info(users)")}
                    wanted = ["email", "password_hash", "is_premium", "is_admin", "demo_used", "created_at"]
                    select = ", ".join(c if c in src_cols else "NULL" for c in wanted)
                    rows = sc.execute(f"SELECT {select} FROM users").fetchall()
            finally:
                src.close()

            dc = dst.cursor()
            inserted = 0
            for email, pw_hash, premium, admin, demo, created in rows:
                if not email or not pw_hash:
                    continue
                dc.execute("SELECT 1 FROM users WHERE lower(email)=lower(?)", (email,))
                if dc.fetchone():
                    continue  # Mevcut kullanici: ana DB'deki degerler korunur
                dc.execute(
                    """INSERT INTO users (email, password_hash, is_premium, is_admin, demo_used, created_at)
                       VALUES (?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP))""",
                    (email, pw_hash, premium or 0, admin or 0, demo or 0, created),
                )
                inserted += 1
            set_meta(dst, LEGACY_USERS_MIGRATED_KEY, f"{datetime.now().isoformat(timespec='seconds')} inserted={inserted}")
            dst.commit()
            if inserted:
                print(f"[+] {inserted} eksik kullanici eski DB'den eklendi ({legacy_db})")
        finally:
            dst.close()
    except Exception as e:
        print(f"[!] Eski DB kullanici aktarimi atlandi: {e}")


def setup_users_table():
    """Kullanıcı tablosunu oluştur"""
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            is_premium INTEGER DEFAULT 0,
            is_admin INTEGER DEFAULT 0,
            demo_used INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            email_verified INTEGER DEFAULT 1,
            terms_accepted_at TEXT
        )
    """)
    
    # Kolonlar yoksa ekle (Upgrade senaryosu)
    try:
        c.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0")
        print("[*] is_admin kolonu eklendi.")
    except sqlite3.OperationalError:
        pass # Zaten var

    try:
        c.execute("ALTER TABLE users ADD COLUMN demo_used INTEGER DEFAULT 0")
        print("[*] demo_used kolonu eklendi.")
    except sqlite3.OperationalError:
        pass  # Zaten var
    try:
        c.execute("ALTER TABLE users ADD COLUMN free_stock_views TEXT DEFAULT '[]'")
        print("[*] free_stock_views kolonu eklendi.")
    except sqlite3.OperationalError:
        pass  # Zaten var
    # E-posta doğrulama: DEFAULT 1 -> mevcut kullanıcılar doğrulanmış sayılır (kimse kilitlenmez).
    # Yeni kayıtlar User.create içinde açıkça 0 ile eklenir.
    try:
        c.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER DEFAULT 1")
        print("[*] email_verified kolonu eklendi.")
    except sqlite3.OperationalError:
        pass  # Zaten var
    try:
        c.execute("ALTER TABLE users ADD COLUMN terms_accepted_at TEXT")
        print("[*] terms_accepted_at kolonu eklendi.")
    except sqlite3.OperationalError:
        pass  # Zaten var
    conn.commit()
    conn.close()
    _migrate_users_from_legacy_db()
    print("[+] Users tablosu hazır.")


def setup_user_portfolios_table():
    """Kullanıcı portföylerini saklamak için tablo"""
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS user_portfolios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            portfolio_name TEXT NOT NULL,
            weights_json TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """)
    conn.commit()
    conn.close()
    print("[+] User portfolios tablosu hazır.")


def setup_leaderboard_table():
    """Liderlik tablosunu oluştur"""
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS leaderboard (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            week_start_date TEXT NOT NULL,
            week_end_date TEXT NOT NULL,
            user_return REAL NOT NULL,
            ai_return REAL NOT NULL,
            is_winner INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """)
    conn.commit()
    conn.close()
    print("[+] Leaderboard tablosu hazır.")


if __name__ == "__main__":
    setup_users_table()
    setup_user_portfolios_table()
    setup_leaderboard_table()
    print("[+] Tüm tablolar oluşturuldu!")


# --- PORTFÖY YÖNETİM FONKSİYONLARI ---

def save_portfolio(user_id, portfolio_name, weights_dict):
    """Kullanıcı için yeni portföy kaydet"""
    import json
    weights_json = json.dumps(weights_dict)
    
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("""
        INSERT INTO user_portfolios (user_id, portfolio_name, weights_json)
        VALUES (?, ?, ?)
    """, (user_id, portfolio_name, weights_json))
    conn.commit()
    portfolio_id = c.lastrowid
    conn.close()
    return portfolio_id


def get_user_portfolios(user_id):
    """Kullanıcının tüm portföylerini getir"""
    import json
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("""
        SELECT id, portfolio_name, weights_json, created_at 
        FROM user_portfolios 
        WHERE user_id = ? 
        ORDER BY created_at DESC
    """, (user_id,))
    rows = c.fetchall()
    conn.close()
    
    portfolios = []
    for row in rows:
        portfolios.append({
            'id': row[0],
            'name': row[1],
            'weights': json.loads(row[2]),
            'created_at': row[3]
        })
    return portfolios


def delete_portfolio(user_id, portfolio_id):
    """Kullanıcının portföyünü sil (sadece kendi portföyünü silebilir)"""
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("""
        DELETE FROM user_portfolios 
        WHERE id = ? AND user_id = ?
    """, (portfolio_id, user_id))
    deleted = c.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def get_portfolio_by_id(user_id, portfolio_id):
    """Belirli bir portföyü getir"""
    import json
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute("""
        SELECT id, portfolio_name, weights_json, created_at 
        FROM user_portfolios 
        WHERE id = ? AND user_id = ?
    """, (portfolio_id, user_id))
    row = c.fetchone()
    conn.close()
    
    if row:
        return {
            'id': row[0],
            'name': row[1],
            'weights': json.loads(row[2]),
            'created_at': row[3]
        }
    return None
