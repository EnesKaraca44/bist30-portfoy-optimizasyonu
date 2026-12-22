"""
Yönetici paneli (/admin) + abonelik altyapısının uygulamaya bağlanması.

- /admin                                   kullanıcı listesi (arama + sayfalama), son abonelik olayları
- POST /admin/users/<id>/premium/grant      premium ver (30/90/365 gün, özel tarih veya süresiz)
- POST /admin/users/<id>/premium/extend     premium süresini uzat
- POST /admin/users/<id>/premium/revoke     premium'u kaldır
- POST /admin/users/<id>/admin              admin yetkisi ver/al (kendi yetkini alamazsın)
- POST /admin/market-sync                   GitHub Actions tahmin verisini şimdi senkronize et

Tüm POST'lar CSRF korumalıdır (security.py). Giriş yapmamış kullanıcı login'e yönlendirilir,
admin olmayan kullanıcı 403 alır.
"""
import logging
import math
from urllib.parse import urlencode

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from functools import wraps

import market_sync
import subscriptions
from db.schema import get_connection

logger = logging.getLogger(__name__)

PER_PAGE = 25
GRANT_DAY_CHOICES = (30, 90, 365)
# Elle senkronizasyonda isteğin beklediği en uzun süre; aşılırsa iş arka planda sürer
MARKET_SYNC_WAIT_SECONDS = 25
OPTIONAL_USER_COLUMNS = ("email_verified", "email_verified_at", "last_login_at")


def admin_only(view):
    """Giriş yoksa login'e yönlendirir (Flask-Login), admin değilse 403."""
    @wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        if not getattr(current_user, "is_admin", False):
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def _current_subscription():
    """Şablonlar için: giriş yapmış kullanıcının abonelik bilgisi (yoksa None)."""
    try:
        if current_user and current_user.is_authenticated:
            return subscriptions.get_subscription(current_user.id)
    except Exception as exc:  # şablon render'ı bozulmasın
        logger.warning("Abonelik bilgisi okunamadi: %s", exc)
    return None


def _user_columns(conn):
    return {row[1] for row in conn.execute("PRAGMA table_info(users)")}


def _list_users(q, page):
    conn = get_connection()
    try:
        cols = _user_columns(conn)
        select = ["id", "email", "created_at", "is_premium", "is_admin"]
        select.append("premium_until" if "premium_until" in cols else "NULL AS premium_until")
        optional = [c for c in OPTIONAL_USER_COLUMNS if c in cols]
        select.extend(optional)
        where, params = "", []
        if q:
            where = "WHERE lower(email) LIKE ? ESCAPE '\\'"
            escaped = q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{escaped}%")
        total = conn.execute(f"SELECT COUNT(*) FROM users {where}", params).fetchone()[0]
        pages = max(1, math.ceil(total / PER_PAGE))
        page = min(max(1, page), pages)
        rows = conn.execute(
            f"SELECT {', '.join(select)} FROM users {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [PER_PAGE, (page - 1) * PER_PAGE],
        ).fetchall()
    finally:
        conn.close()

    now = subscriptions.utcnow()
    users = []
    for r in rows:
        u = {
            "id": r[0], "email": r[1], "created_at": r[2],
            "is_premium": bool(r[3]), "is_admin": bool(r[4]), "premium_until": r[5],
        }
        for i, col in enumerate(optional):
            u[col] = r[6 + i]
        until_dt = subscriptions.parse_iso(u["premium_until"])
        u["premium_until_display"] = until_dt.strftime("%d.%m.%Y %H:%M") if until_dt else None
        u["unlimited"] = u["is_premium"] and until_dt is None
        u["expired"] = until_dt is not None and until_dt < now
        if "email_verified" in u or "email_verified_at" in u:
            u["verified"] = bool(u.get("email_verified") or u.get("email_verified_at"))
        else:
            u["verified"] = None  # kolon yok
        users.append(u)
    return {
        "users": users, "total": total, "page": page, "pages": pages,
        "has_verified": any(c in cols for c in ("email_verified", "email_verified_at")),
    }


def _back_to_list():
    """İşlem sonrası listeye dön (arama/sayfa korunur; yalnızca güvenli değerler)."""
    params = {}
    q = (request.form.get("q") or "").strip()[:100]
    if q:
        params["q"] = q
    try:
        page = int(request.form.get("page") or 1)
        if page > 1:
            params["page"] = page
    except ValueError:
        pass
    url = url_for("admin_panel")
    return redirect(f"{url}?{urlencode(params)}" if params else url)


def register_routes(app):
    # Abonelik şeması + açılışta süre dolumu + periyodik (throttled) kontrol
    subscriptions.init_app(app)

    @app.context_processor
    def _subscription_context():
        return {"current_subscription": _current_subscription}

    @app.route("/admin")
    @admin_only
    def admin_panel():
        q = (request.args.get("q") or "").strip()[:100]
        try:
            page = int(request.args.get("page") or 1)
        except ValueError:
            page = 1
        data = _list_users(q, page)
        events = subscriptions.list_events(limit=30)
        try:
            market_status = market_sync.get_status()
        except Exception as exc:  # panel her durumda açılsın
            logger.warning("Piyasa verisi durumu okunamadi: %s", exc)
            market_status = None
        return render_template(
            "admin.html", q=q, events=events, grant_days=GRANT_DAY_CHOICES,
            today=subscriptions.utcnow().strftime("%Y-%m-%d"),
            market_status=market_status, market_base_url=market_sync.base_url(), **data,
        )

    @app.route("/admin/market-sync", methods=["POST"])
    @admin_only
    def admin_market_sync():
        """GitHub Actions tahmin verisini zorla (ETag/zaman kontrolü olmadan) çeker."""
        thread, box = market_sync.run_in_background(force=True)
        thread.join(MARKET_SYNC_WAIT_SECONDS)
        result = box.get("result")
        if result is None:
            flash("Senkronizasyon arka planda sürüyor; birkaç dakika sonra sayfayı yenileyin.", "info")
        elif result.get("status") == market_sync.STATUS_BUSY:
            flash(result.get("message") or "Senkronizasyon zaten çalışıyor.", "info")
        elif result.get("ok"):
            flash(result.get("message") or "Senkronizasyon tamamlandı.", "success")
        else:
            flash(f"Senkronizasyon başarısız: {result.get('message')}", "error")
        logger.info("Admin %s piyasa verisi senkronizasyonu tetikledi: %s",
                    current_user.id, (result or {}).get("status", "arka planda"))
        return redirect(url_for("admin_panel"))

    @app.route("/admin/users/<int:user_id>/premium/grant", methods=["POST"])
    @admin_only
    def admin_grant_premium(user_id):
        mode = (request.form.get("mode") or "").strip()
        note = (request.form.get("note") or "").strip()[:500] or None
        try:
            if mode == "unlimited":
                sub = subscriptions.grant_premium(user_id, actor_user_id=current_user.id, note=note)
            elif mode == "custom":
                until = (request.form.get("until") or "").strip()
                if not until:
                    raise subscriptions.SubscriptionError("Bitiş tarihi seçin.")
                sub = subscriptions.grant_premium(user_id, until=until, actor_user_id=current_user.id, note=note)
            else:
                days = int(request.form.get("days") or 0)
                if days not in GRANT_DAY_CHOICES:
                    raise subscriptions.SubscriptionError("Geçersiz süre seçimi.")
                sub = subscriptions.grant_premium(user_id, days=days, actor_user_id=current_user.id, note=note)
        except (subscriptions.SubscriptionError, ValueError) as exc:
            flash(str(exc) or "Geçersiz istek.", "error")
            return _back_to_list()
        until_txt = sub["premium_until_display"] or "süresiz"
        flash(f"{sub['email']} için Premium verildi (bitiş: {until_txt}).", "success")
        return _back_to_list()

    @app.route("/admin/users/<int:user_id>/premium/extend", methods=["POST"])
    @admin_only
    def admin_extend_premium(user_id):
        note = (request.form.get("note") or "").strip()[:500] or None
        try:
            days = int(request.form.get("days") or 0)
            if days not in GRANT_DAY_CHOICES:
                raise subscriptions.SubscriptionError("Geçersiz süre seçimi.")
            sub = subscriptions.extend_premium(user_id, days, actor_user_id=current_user.id, note=note)
        except (subscriptions.SubscriptionError, ValueError) as exc:
            flash(str(exc) or "Geçersiz istek.", "error")
            return _back_to_list()
        until_txt = sub["premium_until_display"] or "süresiz"
        flash(f"{sub['email']} Premium süresi uzatıldı (bitiş: {until_txt}).", "success")
        return _back_to_list()

    @app.route("/admin/users/<int:user_id>/premium/revoke", methods=["POST"])
    @admin_only
    def admin_revoke_premium(user_id):
        note = (request.form.get("note") or "").strip()[:500] or None
        try:
            sub = subscriptions.revoke_premium(user_id, actor_user_id=current_user.id, note=note)
        except subscriptions.SubscriptionError as exc:
            flash(str(exc), "error")
            return _back_to_list()
        flash(f"{sub['email']} kullanıcısının Premium erişimi kaldırıldı.", "success")
        return _back_to_list()

    @app.route("/admin/users/<int:user_id>/admin", methods=["POST"])
    @admin_only
    def admin_toggle_admin(user_id):
        action = (request.form.get("action") or "").strip()
        if action not in ("grant", "revoke"):
            flash("Geçersiz işlem.", "error")
            return _back_to_list()
        if action == "revoke" and int(user_id) == int(current_user.id):
            flash("Kendi admin yetkinizi kaldıramazsınız.", "error")
            return _back_to_list()
        try:
            sub = subscriptions.set_admin(user_id, action == "grant", actor_user_id=current_user.id)
        except subscriptions.SubscriptionError as exc:
            flash(str(exc), "error")
            return _back_to_list()
        if action == "grant":
            flash(f"{sub['email']} admin yapıldı.", "success")
        else:
            flash(f"{sub['email']} kullanıcısının admin yetkisi kaldırıldı.", "success")
        return _back_to_list()
