"""
Yasal sayfalar: KVKK aydınlatma metni, kullanım koşulları, risk bildirimi.

Metinler ŞABLONDUR; yayına almadan önce bir hukukçu tarafından gözden geçirilmelidir
(sayfalarda da görünür bir uyarı vardır).

Ortam değişkenleri:
  DATA_CONTROLLER_NAME  veri sorumlusunun unvanı (yoksa yer tutucu gösterilir)
  CONTACT_EMAIL         iletişim / başvuru e-postası
  DATA_CONTROLLER_ADDRESS  (opsiyonel) veri sorumlusu adresi

Ayrıca tüm şablonlara contact_email, data_controller_name, current_year değişkenleri
(context processor) sağlanır; _legal_footer.html ve abonelik.html bunları kullanır.
"""
import os
from datetime import datetime

from flask import render_template

DEFAULT_CONTACT_EMAIL = "destek@portfoyoptim.com"
DATA_CONTROLLER_PLACEHOLDER = "[Veri sorumlusunun unvanı — DATA_CONTROLLER_NAME ile ayarlayın]"
LEGAL_LAST_UPDATED = "22.12.2026"


def get_contact_email():
    return (os.environ.get("CONTACT_EMAIL") or "").strip() or DEFAULT_CONTACT_EMAIL


def get_data_controller_name():
    return (os.environ.get("DATA_CONTROLLER_NAME") or "").strip() or DATA_CONTROLLER_PLACEHOLDER


def _legal_context():
    return {
        "contact_email": get_contact_email(),
        "data_controller_name": get_data_controller_name(),
        "data_controller_address": (os.environ.get("DATA_CONTROLLER_ADDRESS") or "").strip(),
        "data_controller_is_placeholder": not (os.environ.get("DATA_CONTROLLER_NAME") or "").strip(),
        "legal_last_updated": LEGAL_LAST_UPDATED,
    }


def register_routes(app):
    @app.context_processor
    def _legal_template_globals():
        return {
            "contact_email": get_contact_email(),
            "data_controller_name": get_data_controller_name(),
            "current_year": datetime.now().year,
        }

    @app.route("/kvkk")
    def legal_kvkk():
        return render_template("legal_kvkk.html", **_legal_context())

    @app.route("/kullanim-kosullari")
    def legal_terms():
        return render_template("legal_kullanim_kosullari.html", **_legal_context())

    @app.route("/risk-bildirimi")
    def legal_risk():
        return render_template("legal_risk_bildirimi.html", **_legal_context())
