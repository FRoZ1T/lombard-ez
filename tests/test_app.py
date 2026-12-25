import os
import shutil
import tempfile
import unittest

from app import create_app


class PawnshopTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp_dir, "test_lombard.accdb")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
                "SECRET_KEY": "test-secret",
            }
        )
        self.client = self.app.test_client()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def login(self, username, password):
        return self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=True,
        )

    def test_requires_login(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

    def test_role_access_control(self):
        self.login("client1", "client123")
        resp = self.client.get("/items", follow_redirects=True)
        self.assertIn("Недостаточно прав", resp.get_data(as_text=True))

        self.client.get("/logout")
        self.login("appraiser", "appraiser123")
        resp_admin = self.client.get("/users", follow_redirects=True)
        self.assertIn("Недостаточно прав", resp_admin.get_data(as_text=True))

        self.client.get("/logout")
        self.login("admin", "admin123")
        resp_ok = self.client.get("/users")
        self.assertEqual(resp_ok.status_code, 200)
        self.assertIn("Пользователи системы", resp_ok.get_data(as_text=True))

    def test_add_edit_delete_item(self):
        self.login("appraiser", "appraiser123")
        resp = self.client.post(
            "/items/new",
            data={
                "title": "Планшет iPad Air",
                "category_id": 2,
                "condition": "Отличное",
                "estimated_value": 35000,
                "sale_price": 32000,
                "status": "for_sale",
                "description": "Тестовый планшет",
            },
            follow_redirects=True,
        )
        html = resp.get_data(as_text=True)
        self.assertIn("Планшет iPad Air", html)

        resp_items = self.client.get("/items?q=iPad+Air")
        self.assertIn("Планшет iPad Air", resp_items.get_data(as_text=True))

        # Seed has 6 items, so new item has id 7
        resp_del = self.client.post("/items/7/delete", follow_redirects=True)
        self.assertIn("удалён из базы", resp_del.get_data(as_text=True))

    def test_admin_links_client_and_changes_rate(self):
        self.login("admin", "admin123")
        self.client.post("/users", data={
            "action": "create", "username": "client2", "password": "client123",
            "full_name": "Кузнецова Анна Игоревна", "role": "client", "client_id": 2,
        })
        resp = self.client.post("/categories/1/rate", data={"base_interest_rate": 0.4}, follow_redirects=True)
        self.assertIn("Ставка обновлена", resp.get_data(as_text=True))
        self.client.get("/logout")
        resp_client = self.login("client2", "client123")
        self.assertIn("4512 445566", resp_client.get_data(as_text=True))

    def test_ticket_lifecycle_and_showcase_sale(self):
        self.login("appraiser", "appraiser123")
        resp = self.client.post(
            "/tickets/new",
            data={
                "client_id": 1,
                "category_id": 1,
                "item_title": "Золотой браслет",
                "condition": "Отличное",
                "weight_grams": 10.5,
                "estimated_value": 50000,
                "loan_amount": 35000,
                "days_term": 30,
            },
            follow_redirects=True,
        )
        html = resp.get_data(as_text=True)
        self.assertIn("Золотой браслет", html)
        self.assertIn("Оформлен залоговый билет", html)

        resp_ext = self.client.post(
            "/tickets/5/extend",
            data={"amount": 500, "extra_days": 15},
            follow_redirects=True,
        )
        self.assertIn("продлён", resp_ext.get_data(as_text=True))

        # активный билет на витрину передать нельзя
        resp_early = self.client.post("/tickets/5/forfeit", follow_redirects=True)
        self.assertIn("только просроченный", resp_early.get_data(as_text=True))

        # билет 2 из демоданных просрочен
        resp_forfeit = self.client.post(
            "/tickets/2/forfeit",
            data={"sale_price": 44000},
            follow_redirects=True,
        )
        self.assertIn("выставлен на витрину", resp_forfeit.get_data(as_text=True))

        resp_sell = self.client.post(
            "/showcase/2/sell",
            data={"sale_price": 44000},
            follow_redirects=True,
        )
        self.assertIn("продан за 44000.00", resp_sell.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
