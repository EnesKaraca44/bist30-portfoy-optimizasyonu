"""E-posta gönderimi (sadece stdlib: smtplib).

Yapılandırma ortam değişkenleriyle yapılır:

    SMTP_HOST       SMTP sunucusu (ayarlı DEĞİLSE "dev modu": e-posta gönderilmez, loglanır)
    SMTP_PORT       varsayılan 587 (465 verilirse SMTP_SSL kullanılır)
    SMTP_USER       kimlik doğrulama kullanıcı adı (opsiyonel)
    SMTP_PASSWORD   kimlik doğrulama şifresi (opsiyonel)
    SMTP_FROM       gönderen adresi (varsayılan SMTP_USER veya no-reply@localhost)
    SMTP_USE_TLS    "1"/"true" (varsayılan) -> STARTTLS; "0" -> düz bağlantı
    SMTP_TIMEOUT    saniye, varsayılan 10
    APP_BASE_URL    e-postadaki mutlak bağlantılar için kök adres (örn. https://portfoyoptim.com)
                    ayarlı değilse istek adresi (request.url_root) kullanılır.
"""
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

logger = logging.getLogger(__name__)

_TRUE = {"1", "true", "yes", "on", "evet"}


def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


def is_configured():
    """SMTP_HOST ayarlı mı? (değilse dev modu)"""
    return bool(_env("SMTP_HOST"))


def build_external_url(endpoint, **values):
    """E-postalarda kullanılacak mutlak URL.

    APP_BASE_URL ayarlıysa onunla birleştirilir (Host başlığı sahteciliğine karşı
    üretimde ayarlanması önerilir); değilse Flask'ın _external URL'i kullanılır.
    """
    from flask import url_for

    base = _env("APP_BASE_URL").rstrip("/")
    if base:
        return base + url_for(endpoint, **values)
    return url_for(endpoint, _external=True, **values)


def send_email(to, subject, body_text, body_html=None):
    """E-posta gönderir. Gönderildiyse True, gönderilemediyse / dev modundaysa False döner.

    Hiçbir zaman istisna fırlatmaz (çağıran akış e-posta hatasıyla bozulmamalı).
    """
    if not to:
        return False

    if not is_configured():
        # Dev modu: SMTP yapılandırılmamış -> içeriği (bağlantı dahil) loga yaz
        # Govde (sifirlama/dogrulama baglantisi) yalnizca gelistirmede loga yazilir;
        # aksi halde log dosyasina giren baglantilar hesap ele gecirmeye yol acabilir.
        if _env("FLASK_DEBUG").lower() in _TRUE or _env("MAIL_LOG_BODY").lower() in _TRUE:
            logger.warning(
                "SMTP_HOST ayarlı değil (dev modu) - e-posta GÖNDERİLMEDİ.\n"
                "Alıcı: %s\nKonu: %s\n%s",
                to, subject, body_text,
            )
        else:
            logger.warning(
                "SMTP_HOST ayarlı değil - e-posta GÖNDERİLMEDİ (alıcı: %s, konu: %s). "
                "İçeriği loga yazmak için FLASK_DEBUG=1 veya MAIL_LOG_BODY=1 ayarlayın.",
                to, subject,
            )
        return False

    host = _env("SMTP_HOST")
    try:
        port = int(_env("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    user = _env("SMTP_USER")
    password = os.environ.get("SMTP_PASSWORD") or ""
    sender = _env("SMTP_FROM") or user or "no-reply@localhost"
    use_tls = _env("SMTP_USE_TLS", "1").lower() in _TRUE
    try:
        timeout = float(_env("SMTP_TIMEOUT", "10"))
    except ValueError:
        timeout = 10.0

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")

    try:
        context = ssl.create_default_context()
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=timeout)
        with server:
            if port != 465 and use_tls:
                server.starttls(context=context)
            if user:
                server.login(user, password)
            server.send_message(msg)
        logger.info("E-posta gönderildi: %s (%s)", to, subject)
        return True
    except (smtplib.SMTPException, OSError) as e:
        logger.error("E-posta gönderilemedi (%s -> %s): %s", subject, to, e)
        return False
