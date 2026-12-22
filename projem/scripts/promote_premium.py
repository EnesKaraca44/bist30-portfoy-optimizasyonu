import scripts._bootstrap  # noqa: F401
"""
Kullanıcıya Premium vermek / kaldırmak için yardımcı script (online ödeme entegrasyonu
öncesi manuel aktivasyon). İşlemler subscription_events tablosuna denetim kaydı olarak
yazılır. Veritabanı: config.DB_PATH (MPT_DB_PATH ile değiştirilebilir).

Kullanım:
    python scripts/promote_premium.py <email>                 # süresiz Premium
    python scripts/promote_premium.py <email> --days 30       # 30 günlük Premium
    python scripts/promote_premium.py <email> --until 2027-12-31
    python scripts/promote_premium.py <email> --extend 30     # mevcut süreye 30 gün ekle
    python scripts/promote_premium.py <email> --revoke        # Premium'u kaldır
"""
import argparse
import sys

import subscriptions
from config import DB_PATH


def promote_to_premium(email, days=None, until=None, note=None):
    """Premium ver; abonelik bilgisini döndürür (kullanıcı yoksa None)."""
    user_id = subscriptions.find_user_id_by_email(email)
    if user_id is None:
        print(f"[-] HATA: '{email}' adresli kullanıcı bulunamadı.")
        return None
    sub = subscriptions.grant_premium(user_id, days=days, until=until, note=note or "promote_premium.py")
    until_txt = sub["premium_until"] or "süresiz"
    print(f"[+] BAŞARILI: {sub['email']} kullanıcısı Premium yapıldı (bitiş: {until_txt}).")
    return sub


def extend(email, days, note=None):
    user_id = subscriptions.find_user_id_by_email(email)
    if user_id is None:
        print(f"[-] HATA: '{email}' adresli kullanıcı bulunamadı.")
        return None
    sub = subscriptions.extend_premium(user_id, days, note=note or "promote_premium.py")
    print(f"[+] BAŞARILI: {sub['email']} Premium süresi uzatıldı (bitiş: {sub['premium_until'] or 'süresiz'}).")
    return sub


def revoke(email, note=None):
    user_id = subscriptions.find_user_id_by_email(email)
    if user_id is None:
        print(f"[-] HATA: '{email}' adresli kullanıcı bulunamadı.")
        return None
    sub = subscriptions.revoke_premium(user_id, note=note or "promote_premium.py")
    print(f"[+] BAŞARILI: {sub['email']} kullanıcısının Premium erişimi kaldırıldı.")
    return sub


def main(argv=None):
    parser = argparse.ArgumentParser(description="Kullanıcıya Premium ver / uzat / kaldır.")
    parser.add_argument("email")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--days", type=int, help="Premium süresi (gün). Verilmezse süresiz.")
    group.add_argument("--until", help="Bitiş tarihi (YYYY-AA-GG, gün sonu UTC).")
    group.add_argument("--extend", type=int, metavar="GUN", help="Mevcut süreye gün ekle.")
    group.add_argument("--revoke", action="store_true", help="Premium'u kaldır.")
    parser.add_argument("--note", help="Denetim kaydına yazılacak not.")
    args = parser.parse_args(argv)

    print(f"[*] Veritabanı: {DB_PATH}")
    try:
        if args.revoke:
            result = revoke(args.email, args.note)
        elif args.extend is not None:
            result = extend(args.email, args.extend, args.note)
        else:
            result = promote_to_premium(args.email, days=args.days, until=args.until, note=args.note)
    except subscriptions.SubscriptionError as exc:
        print(f"[-] HATA: {exc}")
        return 2
    return 0 if result else 1


if __name__ == "__main__":
    sys.exit(main())
