"""Route modüllerinin paylaştığı yardımcılar (eski routes/views.py'den taşındı)."""
import logging
from functools import wraps

from flask import jsonify, abort
from flask_login import login_required, current_user

from config import DB_PATH
from security import wants_json_response

DB_NAME = DB_PATH

# Logger adı bilinçli olarak eski modül adıyla aynı tutuldu ("routes.views"):
# mevcut log filtreleri / izleme kuralları değişmeden çalışmaya devam eder.
logger = logging.getLogger("routes.views")

GENERIC_SERVER_ERROR = 'Sunucu hatası oluştu. Lütfen daha sonra tekrar deneyin.'
FORBIDDEN_ADMIN_MESSAGE = 'Bu işlem için yönetici yetkisi gerekiyor.'


def admin_required(view):
    """Giriş + admin yetkisi gerektirir. API isteklerinde JSON 401/403 döner."""
    @wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        if not getattr(current_user, 'is_admin', False):
            if wants_json_response():
                return jsonify({
                    'error': FORBIDDEN_ADMIN_MESSAGE,
                    'message': FORBIDDEN_ADMIN_MESSAGE,
                    'code': 'FORBIDDEN',
                }), 403
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def _safe_next_url(target):
    """Yalnızca site içi göreli yollara yönlendirmeye izin ver (open redirect koruması)."""
    if not target or not isinstance(target, str):
        return None
    target = target.strip()
    if not target.startswith('/') or target.startswith('//') or '\\' in target:
        return None
    return target
