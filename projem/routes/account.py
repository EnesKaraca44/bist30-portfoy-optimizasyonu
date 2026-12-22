"""Hesap yönetimi route'ları.

- Şifremi unuttum / şifre sıfırlama (imzalı, süreli, şifre değişince geçersizleşen token)
- E-posta doğrulama (kayıt sonrası bağlantı, yeniden gönderme)
- Hesabım sayfası: üyelik bilgisi, şifre değiştirme, hesap silme

Ortam değişkenleri:
    REQUIRE_EMAIL_VERIFICATION=1  -> doğrulanmamış kullanıcılar giriş yapamaz
                                     (varsayılan: yumuşak mod, sadece uyarı bandı)
    SMTP_* / APP_BASE_URL         -> services/mailer.py
"""
import hashlib
import hmac
import logging
import os
from datetime import datetime

from flask import (current_app, flash, redirect, render_template, request,
                   session, url_for)
from flask_login import current_user, login_required, login_user, logout_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from auth import User, delete_user_account
from security import (make_limiter, client_ip, format_wait,
                      is_valid_email, validate_password)
from services import mailer

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Ayarlar
# ---------------------------------------------------------------------------

RESET_TOKEN_SALT = "mpt-password-reset-v1"
VERIFY_TOKEN_SALT = "mpt-email-verify-v1"
RESET_TOKEN_MAX_AGE = 60 * 60            # 1 saat
VERIFY_TOKEN_MAX_AGE = 48 * 60 * 60      # 48 saat

GENERIC_RESET_MESSAGE = (
    'Bu e-posta adresi sistemimizde kayıtlıysa, şifre sıfırlama bağlantısı gönderildi. '
    'Bağlantı 1 saat geçerlidir. Gelen kutunuzu (ve gereksiz klasörünü) kontrol edin.'
)
GENERIC_RESEND_MESSAGE = (
    'Bu e-posta adresi kayıtlı ve henüz doğrulanmamışsa, yeni bir doğrulama bağlantısı gönderildi.'
)
INVALID_RESET_LINK_MESSAGE = (
    'Şifre sıfırlama bağlantısı geçersiz veya süresi dolmuş. Lütfen yeni bir bağlantı isteyin.'
)
UNVERIFIED_LOGIN_MESSAGE = (
    'Giriş yapabilmek için e-posta adresinizi doğrulamanız gerekiyor. '
    'Gelen kutunuzdaki doğrulama bağlantısına tıklayın.'
)

# Hız sınırlayıcılar (bellek içi, tek süreç)
reset_request_ip_limiter = make_limiter('reset_request_ip', 10, 60 * 60)
reset_request_email_limiter = make_limiter('reset_request_email', 3, 60 * 60)
verification_resend_limiter = make_limiter('verification_resend', 3, 60 * 60)
verification_resend_ip_limiter = make_limiter('verification_resend_ip', 10, 60 * 60)
# Hesap sayfasında yanlış mevcut şifre denemeleri (şifre değiştirme / hesap silme)
account_password_limiter = make_limiter('account_password', 5, 15 * 60)

ALL_LIMITERS = (
    reset_request_ip_limiter,
    reset_request_email_limiter,
    verification_resend_limiter,
    verification_resend_ip_limiter,
    account_password_limiter,
)


def reset_rate_limits():
    """Tüm hesap hız sınırlayıcılarını sıfırlar (testler için)."""
    for limiter in ALL_LIMITERS:
        limiter.clear()


def require_email_verification():
    """REQUIRE_EMAIL_VERIFICATION=1 ise doğrulanmamış kullanıcılar giriş yapamaz."""
    return (os.environ.get("REQUIRE_EMAIL_VERIFICATION") or "").strip().lower() in {"1", "true", "yes", "on", "evet"}


# ---------------------------------------------------------------------------
# Token yardımcıları
# ---------------------------------------------------------------------------

def _serializer(salt):
    return URLSafeTimedSerializer(current_app.secret_key, salt=salt)


def _fingerprint(value):
    """Token'a gömülecek kısa, anahtarlı parmak izi (değer değişince token geçersizleşir)."""
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode("utf-8")
    return hmac.new(key, (value or "").encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def make_reset_token(user):
    return _serializer(RESET_TOKEN_SALT).dumps({"uid": user.id, "fp": _fingerprint(user.password_hash)})


def load_reset_token(token, max_age=RESET_TOKEN_MAX_AGE):
    """Geçerliyse kullanıcıyı, değilse None döndürür.

    Şifre değiştiğinde (password_hash değişir) parmak izi tutmaz -> bağlantı tek kullanımlıktır.
    """
    try:
        data = _serializer(RESET_TOKEN_SALT).loads(token, max_age=max_age)
    except (SignatureExpired, BadSignature):
        return None
    if not isinstance(data, dict):
        return None
    user = User.get_by_id(data.get("uid"))
    if user is None:
        return None
    if not hmac.compare_digest(str(data.get("fp", "")), _fingerprint(user.password_hash)):
        return None
    return user


def make_verify_token(user):
    return _serializer(VERIFY_TOKEN_SALT).dumps({"uid": user.id, "em": _fingerprint((user.email or "").lower())})


def load_verify_token(token, max_age=VERIFY_TOKEN_MAX_AGE):
    try:
        data = _serializer(VERIFY_TOKEN_SALT).loads(token, max_age=max_age)
    except (SignatureExpired, BadSignature):
        return None
    if not isinstance(data, dict):
        return None
    user = User.get_by_id(data.get("uid"))
    if user is None:
        return None
    if not hmac.compare_digest(str(data.get("em", "")), _fingerprint((user.email or "").lower())):
        return None
    return user


# ---------------------------------------------------------------------------
# E-posta içerikleri
# ---------------------------------------------------------------------------

def send_password_reset_email(user):
    link = mailer.build_external_url("reset_password", token=make_reset_token(user))
    body = (
        "Merhaba,\n\n"
        "Portföy Robotu hesabınız için şifre sıfırlama talebinde bulunuldu.\n"
        "Yeni şifre belirlemek için aşağıdaki bağlantıyı açın (1 saat geçerlidir):\n\n"
        f"{link}\n\n"
        "Bu talebi siz yapmadıysanız bu e-postayı yok sayabilirsiniz; şifreniz değişmeyecektir.\n"
    )
    return mailer.send_email(user.email, "Şifre sıfırlama bağlantınız", body)


def send_verification_email(user):
    link = mailer.build_external_url("verify_email", token=make_verify_token(user))
    body = (
        "Merhaba,\n\n"
        "Portföy Robotu'na kaydolduğunuz için teşekkürler.\n"
        "E-posta adresinizi doğrulamak için aşağıdaki bağlantıyı açın (48 saat geçerlidir):\n\n"
        f"{link}\n\n"
        "Bu kaydı siz yapmadıysanız bu e-postayı yok sayabilirsiniz.\n"
    )
    return mailer.send_email(user.email, "E-posta adresinizi doğrulayın", body)


# ---------------------------------------------------------------------------
# Görünüm yardımcıları
# ---------------------------------------------------------------------------

def _format_premium_until(value):
    if not value:
        return None
    text = str(value)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.strftime("%d.%m.%Y")
    except ValueError:
        return text[:10]


def _get_subscription(user_id):
    """subscriptions modülü (abonelik altyapısı) varsa abonelik özetini döndürür, yoksa None."""
    try:
        import subscriptions
        return subscriptions.get_subscription(user_id)
    except Exception as e:  # modül yok / şema henüz hazır değil -> sayfa yine açılsın
        logger.debug("Abonelik bilgisi alınamadı: %s", e)
        return None


def _render_account(status=200):
    user = User.get_by_id(current_user.id) or current_user
    subscription = _get_subscription(user.id)
    premium_until = (subscription or {}).get("premium_until_display") or \
        _format_premium_until(getattr(user, "premium_until", None))
    return render_template(
        "account.html",
        user=user,
        subscription=subscription,
        premium_until=premium_until,
        require_verification=require_email_verification(),
    ), status


def _message_page(title, message, status=200, kind="info", links=None):
    return render_template(
        "account_message.html", title=title, message=message, kind=kind, links=links or [],
    ), status


# ---------------------------------------------------------------------------
# Route'lar
# ---------------------------------------------------------------------------

def register_routes(app):

    @app.route('/sifremi-unuttum', methods=['GET', 'POST'])
    def forgot_password():
        if request.method == 'GET':
            return render_template('forgot_password.html')

        email = (request.form.get('email') or '').strip().lower()
        if not is_valid_email(email):
            return render_template('forgot_password.html', error='Lütfen geçerli bir e-posta adresi girin.',
                                   email=email), 400

        ip = client_ip()
        wait = reset_request_ip_limiter.retry_after(ip)
        if wait:
            logger.warning("Şifre sıfırlama hız sınırı aşıldı (ip=%s)", ip)
            return render_template(
                'forgot_password.html',
                error=f'Çok fazla istek yapıldı. Lütfen {format_wait(wait)} sonra tekrar deneyin.',
                email=email,
            ), 429
        reset_request_ip_limiter.hit(ip)

        # E-posta başına sınır: aşılırsa sessizce gönderilmez (yanıt aynı kalır -> kullanıcı tespiti yok)
        if not reset_request_email_limiter.is_limited(email):
            reset_request_email_limiter.hit(email)
            user = User.get_by_email(email)
            if user is not None:
                send_password_reset_email(user)
        else:
            logger.warning("Şifre sıfırlama e-posta başına sınırı aşıldı (ip=%s)", ip)

        return render_template('forgot_password.html', sent=True, message=GENERIC_RESET_MESSAGE)

    @app.route('/sifre-sifirla/<token>', methods=['GET', 'POST'])
    def reset_password(token):
        user = load_reset_token(token)
        if user is None:
            return render_template('reset_password.html', invalid=True, error=INVALID_RESET_LINK_MESSAGE), 400

        if request.method == 'GET':
            return render_template('reset_password.html', token=token)

        password = request.form.get('password') or ''
        password_confirm = request.form.get('password_confirm') or ''
        error = validate_password(password)
        if not error and password != password_confirm:
            error = 'Şifreler eşleşmiyor.'
        if error:
            return render_template('reset_password.html', token=token, error=error), 400

        user.set_password(password)
        # Bağlantıya tıklayabilmek e-posta sahipliğini kanıtlar
        if not user.email_verified:
            user.mark_email_verified()
        logger.info("Şifre sıfırlandı (user_id=%s)", user.id)

        # Başka bir hesapla açık oturum varsa kapat; ardından yeni şifreyle giriş istenir
        if current_user.is_authenticated:
            logout_user()
        flash('Şifreniz güncellendi. Yeni şifrenizle giriş yapabilirsiniz.', 'success')
        return redirect(url_for('login'))

    @app.route('/verify-email/<token>')
    def verify_email(token):
        user = load_verify_token(token)
        if user is None:
            return _message_page(
                'Doğrulama bağlantısı geçersiz',
                'Bu doğrulama bağlantısı geçersiz veya süresi dolmuş. Hesabım sayfasından '
                '(ya da giriş ekranından) yeni bir doğrulama bağlantısı isteyebilirsiniz.',
                status=400, kind="error",
                links=[('/hesap', 'Hesabım'), ('/login', 'Giriş Yap')],
            )
        if not user.email_verified:
            user.mark_email_verified()
            logger.info("E-posta doğrulandı (user_id=%s)", user.id)
        return _message_page(
            'E-posta adresiniz doğrulandı',
            'Teşekkürler! E-posta adresiniz başarıyla doğrulandı.',
            kind="success",
            links=[('/', 'Ana Sayfa')] if current_user.is_authenticated else [('/login', 'Giriş Yap')],
        )

    @app.route('/verify-email/resend', methods=['POST'])
    def resend_verification():
        if current_user.is_authenticated:
            user = User.get_by_id(current_user.id)
            if user is None or user.email_verified:
                flash('E-posta adresiniz zaten doğrulanmış.', 'info')
                return redirect(url_for('account'))
            key = f"user:{user.id}"
            wait = verification_resend_limiter.retry_after(key)
            if wait:
                flash(f'Çok fazla doğrulama isteği gönderildi. Lütfen {format_wait(wait)} sonra tekrar deneyin.',
                      'error')
                return redirect(url_for('account'))
            verification_resend_limiter.hit(key)
            sent = send_verification_email(user)
            if sent:
                flash('Doğrulama bağlantısı e-posta adresinize gönderildi.', 'success')
            else:
                flash('Doğrulama e-postası şu anda gönderilemedi. Lütfen daha sonra tekrar deneyin.', 'error')
            return redirect(url_for('account'))

        # Giriş yapılmamış (ör. REQUIRE_EMAIL_VERIFICATION modunda girişi reddedilen kullanıcı)
        email = (request.form.get('email') or '').strip().lower()
        if not is_valid_email(email):
            return _message_page('Geçersiz e-posta', 'Lütfen geçerli bir e-posta adresi girin.',
                                 status=400, kind="error", links=[('/login', 'Giriş Yap')])
        ip = client_ip()
        wait = verification_resend_ip_limiter.retry_after(ip)
        if wait:
            return _message_page('Çok fazla istek',
                                 f'Çok fazla istek yapıldı. Lütfen {format_wait(wait)} sonra tekrar deneyin.',
                                 status=429, kind="error", links=[('/login', 'Giriş Yap')])
        verification_resend_ip_limiter.hit(ip)
        key = f"email:{email}"
        if not verification_resend_limiter.is_limited(key):
            verification_resend_limiter.hit(key)
            user = User.get_by_email(email)
            if user is not None and not user.email_verified:
                send_verification_email(user)
        return _message_page('Doğrulama e-postası', GENERIC_RESEND_MESSAGE, kind="info",
                             links=[('/login', 'Giriş Yap')])

    @app.route('/hesap')
    @login_required
    def account():
        return _render_account()

    def _check_current_password(user, password):
        """Mevcut şifreyi hız sınırıyla doğrular. Hata mesajı veya None döndürür."""
        key = f"user:{user.id}"
        wait = account_password_limiter.retry_after(key)
        if wait:
            return f'Çok fazla hatalı şifre denemesi. Lütfen {format_wait(wait)} sonra tekrar deneyin.'
        if not user.check_password(password):
            account_password_limiter.hit(key)
            return 'Mevcut şifreniz hatalı.'
        account_password_limiter.reset(key)
        return None

    @app.route('/hesap/sifre', methods=['POST'])
    @login_required
    def change_password():
        user = User.get_by_id(current_user.id)
        current_password = request.form.get('current_password') or ''
        new_password = request.form.get('new_password') or ''
        new_password_confirm = request.form.get('new_password_confirm') or ''

        error = _check_current_password(user, current_password)
        if not error:
            error = validate_password(new_password)
        if not error and new_password != new_password_confirm:
            error = 'Yeni şifreler eşleşmiyor.'
        if not error and new_password == current_password:
            error = 'Yeni şifre mevcut şifrenizden farklı olmalıdır.'
        if error:
            flash(error, 'error')
            return redirect(url_for('account'))

        user.set_password(new_password)
        # Bu oturumu yeni parmak iziyle yenile; diger cihazlardaki oturumlar duser
        login_user(user)
        logger.info("Şifre değiştirildi (user_id=%s)", user.id)
        flash('Şifreniz başarıyla değiştirildi.', 'success')
        return redirect(url_for('account'))

    @app.route('/hesap/sil', methods=['POST'])
    @login_required
    def delete_account():
        user = User.get_by_id(current_user.id)
        error = _check_current_password(user, request.form.get('password') or '')
        if not error and request.form.get('confirm_delete') not in ('1', 'on', 'true'):
            error = 'Hesabınızı silmek için onay kutusunu işaretleyin.'
        if error:
            flash(error, 'error')
            return redirect(url_for('account'))

        user_id = user.id
        delete_user_account(user_id)
        logger.info("Hesap silindi (user_id=%s)", user_id)
        logout_user()
        session.clear()
        return _message_page(
            'Hesabınız silindi',
            'Hesabınız ve hesabınıza ait portföy ile liderlik tablosu kayıtları kalıcı olarak silindi.',
            kind="success", links=[('/', 'Ana Sayfa')],
        )
