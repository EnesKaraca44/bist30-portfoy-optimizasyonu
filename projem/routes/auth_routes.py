"""Giriş, kayıt ve çıkış route'ları (endpoint adları: login, register, logout)."""
from datetime import datetime, timezone

from flask import request, render_template, redirect, url_for, flash
from flask_login import login_user, logout_user, current_user

from auth import User
from routes._common import logger, _safe_next_url
from security import (
    login_limiter,
    login_ip_limiter,
    register_limiter,
    client_ip,
    login_key,
    format_wait,
    is_valid_email,
    validate_password,
)


def register_routes(app):
    # --- AUTH ROUTES ---

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for('home'))
    
        if request.method == 'POST':
            email = (request.form.get('email') or '').strip()
            password = request.form.get('password') or ''
            next_url = _safe_next_url(request.form.get('next'))

            # Brute-force koruması: IP+e-posta ve IP bazında başarısız deneme sınırı
            key = login_key(email)
            ip = client_ip()
            wait = max(login_limiter.retry_after(key), login_ip_limiter.retry_after(ip))
            if wait:
                logger.warning("Login hız sınırı aşıldı (ip=%s)", ip)
                return render_template(
                    'login.html',
                    error=f'Çok fazla başarısız giriş denemesi. Lütfen {format_wait(wait)} sonra tekrar deneyin.',
                    email=email, next=next_url,
                ), 429

            user = User.get_by_email(email) if email else None
            if user and password and user.check_password(password):
                login_limiter.reset(key)
                # Şifre doğru; zorunlu doğrulama modunda doğrulanmamış hesaplar giriş yapamaz
                from routes.account import require_email_verification, UNVERIFIED_LOGIN_MESSAGE
                if require_email_verification() and not user.email_verified:
                    return render_template('login.html', error=UNVERIFIED_LOGIN_MESSAGE,
                                           email=email, next=next_url, unverified_email=user.email), 403
                login_user(user)
                return redirect(next_url or url_for('home'))

            login_limiter.hit(key)
            login_ip_limiter.hit(ip)
            return render_template('login.html', error='E-posta veya şifre hatalı.',
                                   email=email, next=next_url)

        return render_template('login.html')


    @app.route('/register', methods=['GET', 'POST'])
    def register():
        if current_user.is_authenticated:
            return redirect(url_for('home'))
    
        if request.method == 'POST':
            email = (request.form.get('email') or '').strip().lower()
            password = request.form.get('password') or ''
            password_confirm = request.form.get('password_confirm') or ''

            if not is_valid_email(email):
                return render_template('register.html', error='Lütfen geçerli bir e-posta adresi girin.', email=email)

            password_error = validate_password(password)
            if password_error:
                return render_template('register.html', error=password_error, email=email)

            if password != password_confirm:
                return render_template('register.html', error='Şifreler eşleşmiyor.', email=email)

            # KVKK aydınlatma metni + kullanım koşulları onayı zorunlu
            if request.form.get('terms_accept') not in ('1', 'on', 'true'):
                return render_template(
                    'register.html',
                    error='Kayıt olmak için KVKK Aydınlatma Metni ve Kullanım Koşulları\'nı kabul etmelisiniz.',
                    email=email,
                )

            # Kayıt hız sınırı (IP başına)
            ip = client_ip()
            wait = register_limiter.retry_after(ip)
            if wait:
                logger.warning("Kayıt hız sınırı aşıldı (ip=%s)", ip)
                return render_template(
                    'register.html',
                    error=f'Çok fazla kayıt denemesi yapıldı. Lütfen {format_wait(wait)} sonra tekrar deneyin.',
                    email=email,
                ), 429
            register_limiter.hit(ip)

            terms_accepted_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
            user = User.create(email, password, email_verified=False, terms_accepted_at=terms_accepted_at)
            if user:
                from routes.account import require_email_verification, send_verification_email
                send_verification_email(user)
                if require_email_verification():
                    flash('Hesabınız oluşturuldu. Giriş yapmadan önce e-posta adresinize gönderilen '
                          'doğrulama bağlantısına tıklayın.', 'success')
                    return redirect(url_for('login'))
                # Yumuşak mod: giriş yapılır; ana sayfadaki bant doğrulama hatırlatır
                login_user(user)
                return redirect(url_for('home'))
            else:
                return render_template('register.html', error='Bu e-posta adresi zaten kayıtlı.', email=email)
    
        return render_template('register.html')


    @app.route('/logout', methods=['GET', 'POST'])
    def logout():
        # Çıkış yalnızca POST (CSRF korumalı) ile yapılır; GET oturumu kapatmaz.
        if request.method == 'POST':
            logout_user()
            return redirect(url_for('home'))
        if current_user.is_authenticated:
            return render_template('logout_confirm.html')
        return redirect(url_for('home'))
