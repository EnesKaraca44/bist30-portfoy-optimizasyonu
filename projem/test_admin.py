"""Yönetici paneli (/admin) testleri: erişim kontrolü, CSRF'li işlemler, kendi admin yetkisini alamama."""
import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)


def _set_flags(user_id, **flags):
    from db.schema import get_connection
    conn = get_connection()
    try:
        for col, val in flags.items():
            assert col in ("is_admin", "is_premium", "premium_until")
            conn.execute(f"UPDATE users SET {col} = ? WHERE id = ?", (val, user_id))
        conn.commit()
    finally:
        conn.close()


def _row(user_id):
    from db.schema import get_connection
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT is_premium, premium_until, is_admin FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    finally:
        conn.close()


def _unique_email(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


class AdminTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()
        import subscriptions
        cls.subs = subscriptions

    def setUp(self):
        from auth import User
        self.client = self.app.test_client()
        self.target = User.create(_unique_email("admin-target"), "hedef-parola-123")

    def login_admin(self):
        admin = testing_db.login_test_user(self.client, email=_unique_email("admin-user"))
        _set_flags(admin.id, is_admin=1)
        return admin

    def login_regular(self):
        return testing_db.login_test_user(self.client, email=_unique_email("admin-regular"))

    def post(self, path, data=None, csrf=True):
        data = dict(data or {})
        if csrf:
            token = testing_db.csrf_headers(self.client)
            if token:
                data["csrf_token"] = next(iter(token.values()))
        return self.client.post(path, data=data)


class TestAccessControl(AdminTestBase):
    def test_anonymous_redirects_to_login(self):
        r = self.client.get("/admin")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])
        r = self.client.post(f"/admin/users/{self.target.id}/premium/revoke",
                             data={"csrf_token": "x"}, headers=testing_db.csrf_headers(self.client))
        self.assertIn(r.status_code, (302, 401))

    def test_non_admin_forbidden(self):
        self.login_regular()
        self.assertEqual(self.client.get("/admin").status_code, 403)
        r = self.post(f"/admin/users/{self.target.id}/premium/grant", {"mode": "unlimited"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(_row(self.target.id)[0], 0)
        r = self.post(f"/admin/users/{self.target.id}/admin", {"action": "grant"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(_row(self.target.id)[2], 0)

    def test_admin_sees_panel(self):
        admin = self.login_admin()
        r = self.client.get("/admin")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("Yönetici Paneli", html)
        self.assertIn("Son abonelik olayları", html)
        self.assertIn('name="csrf_token"', html)
        self.assertIn("Yatırım tavsiyesi değildir", html)  # yasal alt bilgi
        r = self.client.get("/admin", query_string={"q": self.target.email})
        html = r.get_data(as_text=True)
        self.assertIn(self.target.email, html)
        self.assertNotIn(admin.email, html)

    def test_search_and_paging_edge_cases(self):
        self.login_admin()
        for q in ("%", "_", "\\", "' OR 1=1 --", "x" * 500):
            r = self.client.get("/admin", query_string={"q": q})
            self.assertEqual(r.status_code, 200, q)
        r = self.client.get("/admin", query_string={"q": "%"})
        self.assertIn("Kullanıcı bulunamadı", r.get_data(as_text=True))
        for page in ("0", "-5", "abc", "99999"):
            self.assertEqual(self.client.get("/admin", query_string={"page": page}).status_code, 200)


class TestActions(AdminTestBase):
    def test_csrf_required(self):
        self.login_admin()
        r = self.post(f"/admin/users/{self.target.id}/premium/grant", {"mode": "days", "days": "30"}, csrf=False)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(_row(self.target.id)[0], 0)
        r = self.client.post(f"/admin/users/{self.target.id}/premium/grant",
                             data={"mode": "days", "days": "30", "csrf_token": "yanlis-token"})
        testing_db.csrf_headers(self.client)  # oturumda token olsun
        r = self.client.post(f"/admin/users/{self.target.id}/premium/grant",
                             data={"mode": "days", "days": "30", "csrf_token": "yanlis-token"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(_row(self.target.id)[0], 0)

    def test_grant_days_then_extend_then_revoke(self):
        admin = self.login_admin()
        r = self.post(f"/admin/users/{self.target.id}/premium/grant",
                      {"mode": "days", "days": "90", "q": "abc", "page": "2"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("/admin", r.headers["Location"])
        self.assertIn("q=abc", r.headers["Location"])
        is_premium, until, _ = _row(self.target.id)
        self.assertEqual(is_premium, 1)
        self.assertIsNotNone(until)
        ev = self.subs.list_events(user_id=self.target.id)[0]
        self.assertEqual((ev["action"], ev["plan"], ev["actor_user_id"]), ("grant", "90d", admin.id))

        r = self.post(f"/admin/users/{self.target.id}/premium/extend", {"days": "30"})
        self.assertEqual(r.status_code, 302)
        new_until = _row(self.target.id)[1]
        delta = self.subs.parse_iso(new_until) - self.subs.parse_iso(until)
        self.assertEqual(delta.days, 30)

        r = self.post(f"/admin/users/{self.target.id}/premium/revoke", {})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(_row(self.target.id)[:2], (0, None))
        actions = [e["action"] for e in self.subs.list_events(user_id=self.target.id)]
        self.assertEqual(actions, ["revoke", "extend", "grant"])

        # Flash mesajı sonraki sayfada görünür
        html = self.client.get("/admin").get_data(as_text=True)
        self.assertIn("Premium erişimi kaldırıldı", html)

    def test_grant_custom_date_and_unlimited(self):
        self.login_admin()
        r = self.post(f"/admin/users/{self.target.id}/premium/grant",
                      {"mode": "custom", "until": "2099-06-30", "note": "kampanya"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(_row(self.target.id)[:2], (1, "2099-06-30T23:59:59Z"))
        self.assertEqual(self.subs.list_events(user_id=self.target.id)[0]["note"], "kampanya")

        r = self.post(f"/admin/users/{self.target.id}/premium/grant", {"mode": "unlimited"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(_row(self.target.id)[:2], (1, None))

    def test_invalid_input_rejected(self):
        self.login_admin()
        for data in ({"mode": "days", "days": "7"}, {"mode": "days", "days": "abc"},
                     {"mode": "custom", "until": "2001-01-01"}, {"mode": "custom", "until": "olmayan"},
                     {"mode": "custom"}):
            r = self.post(f"/admin/users/{self.target.id}/premium/grant", data)
            self.assertEqual(r.status_code, 302, data)
            self.assertEqual(_row(self.target.id)[0], 0, data)
        r = self.post(f"/admin/users/{self.target.id}/premium/extend", {"days": "1000"})
        self.assertEqual(_row(self.target.id)[0], 0)
        r = self.post("/admin/users/999999999/premium/grant", {"mode": "unlimited"})
        self.assertEqual(r.status_code, 302)
        html = self.client.get("/admin").get_data(as_text=True)
        self.assertIn("Kullanıcı bulunamadı", html)
        self.assertEqual(self.subs.list_events(user_id=self.target.id), [])

    def test_toggle_admin_for_other_user(self):
        self.login_admin()
        r = self.post(f"/admin/users/{self.target.id}/admin", {"action": "grant"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(_row(self.target.id)[2], 1)
        r = self.post(f"/admin/users/{self.target.id}/admin", {"action": "revoke"})
        self.assertEqual(_row(self.target.id)[2], 0)
        r = self.post(f"/admin/users/{self.target.id}/admin", {"action": "bilinmeyen"})
        self.assertEqual(_row(self.target.id)[2], 0)
        actions = [e["action"] for e in self.subs.list_events(user_id=self.target.id)]
        self.assertEqual(actions, ["admin_off", "admin_on"])

    def test_cannot_demote_self(self):
        admin = self.login_admin()
        r = self.post(f"/admin/users/{admin.id}/admin", {"action": "revoke"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(_row(admin.id)[2], 1)
        html = self.client.get("/admin", query_string={"q": admin.email}).get_data(as_text=True)
        self.assertIn("Kendi admin yetkinizi kaldıramazsınız", html)
        self.assertEqual(self.client.get("/admin").status_code, 200)

    def test_premium_status_visible_in_list(self):
        self.login_admin()
        self.subs.grant_premium(self.target.id, until="2099-03-15")
        html = self.client.get("/admin", query_string={"q": self.target.email}).get_data(as_text=True)
        self.assertIn("15.03.2099", html)
        self.assertIn("Premium", html)


if __name__ == "__main__":
    unittest.main()
