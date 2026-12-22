import scripts._bootstrap  # noqa: F401
"""
Kullanıcıya admin yetkisi vermek / almak için yardımcı script. İşlem subscription_events
tablosuna denetim kaydı olarak yazılır. İsteğe bağlı olarak aynı anda Premium da verilebilir.
Veritabanı: config.DB_PATH (MPT_DB_PATH ile değiştirilebilir).

Kullanım:
    python scripts/promote_admin.py <email>                  # admin yap
    python scripts/promote_admin.py <email> --premium-days 365   # admin + 365 gün Premium
    python scripts/promote_admin.py <email> --revoke         # admin yetkisini al
"""
import argparse
import sys

import subscriptions
from config import DB_PATH


def promote_to_admin(email, premium_days=None, note=None):
    user_id = subscriptions.find_user_id_by_email(email)
    if user_id is None:
        print(f"[-] HATA: '{email}' adresli kullanıcı bulunamadı.")
        return None
    sub = subscriptions.set_admin(user_id, True, note=note or "promote_admin.py")
    if premium_days is not None:
        sub = subscriptions.grant_premium(user_id, days=premium_days, note=note or "promote_admin.py")
    print(f"[+] BAŞARILI: {sub['email']} kullanıcısı Admin yapıldı.")
    return sub


def revoke_admin(email, note=None):
    user_id = subscriptions.find_user_id_by_email(email)
    if user_id is None:
        print(f"[-] HATA: '{email}' adresli kullanıcı bulunamadı.")
        return None
    sub = subscriptions.set_admin(user_id, False, note=note or "promote_admin.py")
    print(f"[+] BAŞARILI: {sub['email']} kullanıcısının admin yetkisi kaldırıldı.")
    return sub


def main(argv=None):
    parser = argparse.ArgumentParser(description="Kullanıcıya admin yetkisi ver / al.")
    parser.add_argument("email")
    parser.add_argument("--revoke", action="store_true", help="Admin yetkisini al.")
    parser.add_argument("--premium-days", type=int, help="Ayrıca bu kadar gün Premium ver.")
    parser.add_argument("--note", help="Denetim kaydına yazılacak not.")
    args = parser.parse_args(argv)

    print(f"[*] Veritabanı: {DB_PATH}")
    try:
        if args.revoke:
            result = revoke_admin(args.email, args.note)
        else:
            result = promote_to_admin(args.email, premium_days=args.premium_days, note=args.note)
    except subscriptions.SubscriptionError as exc:
        print(f"[-] HATA: {exc}")
        return 2
    return 0 if result else 1


if __name__ == "__main__":
    sys.exit(main())
