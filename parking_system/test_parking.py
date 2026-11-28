"""Run with:  python test_parking.py   (or: python -m pytest)"""
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import app as app_module
import database
import services

T0 = datetime(2026, 1, 1, 10, 0)


class FeeTests(unittest.TestCase):
    def fee(self, **delta):
        return services.calculate_parking_fee(T0, T0 + timedelta(**delta))

    def test_spec_examples(self):
        self.assertEqual(self.fee(minutes=35), (1, 20))
        self.assertEqual(self.fee(hours=1, minutes=15), (2, 30))
        self.assertEqual(self.fee(hours=5), (5, 60))
        self.assertEqual(self.fee(hours=8, minutes=45), (9, 100))
        self.assertEqual(self.fee(hours=14), (14, 100))

    def test_rounding_and_edges(self):
        self.assertEqual(self.fee(minutes=15), (1, 20))
        self.assertEqual(self.fee(hours=1, minutes=10), (2, 30))
        self.assertEqual(self.fee(hours=1), (1, 20))
        self.assertEqual(self.fee(minutes=0), (1, 20))   # minimum one billed hour

    def test_exit_before_entry_rejected(self):
        with self.assertRaises(services.ParkingError):
            self.fee(minutes=-5)


class AppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "t.db"
        database.init_db(path)
        app_module.app.config.update(DB_PATH=path, TESTING=True)
        self.client = app_module.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    # -- helpers --
    def token(self, client=None):
        c = client or self.client
        html = c.get("/login").get_data(as_text=True)
        return re.search(r'name="_csrf" value="([^"]+)"', html).group(1)

    def login(self, user, pw, client=None):
        c = client or self.client
        return c.post("/login", data={"username": user, "password": pw, "_csrf": self.token(c)},
                      follow_redirects=True)

    def post(self, url, **data):
        data["_csrf"] = self.token()
        return self.client.post(url, data=data, follow_redirects=True)

    # -- tests --
    def test_login_required(self):
        for url in ("/attendant", "/manager", "/dashboard"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302)
            self.assertIn("/login", r.headers["Location"])

    def test_lockout_after_three_failures(self):
        for _ in range(3):
            self.login("attendant@mallpark", "wrong")
        r = self.login("attendant@mallpark", "attendant@123")   # correct password, still locked
        self.assertIn("locked", r.get_data(as_text=True))
        self.assertNotIn("Attendant Dashboard", r.get_data(as_text=True))

    def test_failures_must_be_consecutive(self):
        self.login("attendant@mallpark", "wrong")
        self.login("attendant@mallpark", "wrong")
        r = self.login("attendant@mallpark", "attendant@123")   # success resets the counter
        self.assertIn("Attendant Dashboard", r.get_data(as_text=True))
        self.post("/logout")
        self.login("attendant@mallpark", "wrong")
        r = self.login("attendant@mallpark", "attendant@123")
        self.assertIn("Attendant Dashboard", r.get_data(as_text=True))

    def test_logout_clears_session(self):
        self.login("attendant@mallpark", "attendant@123")
        self.post("/logout")
        self.assertEqual(self.client.get("/attendant").status_code, 302)

    def test_entry_exit_flow(self):
        self.login("attendant@mallpark", "attendant@123")
        r = self.post("/entry", vehicle_number="ka01ab1234", vehicle_type="Car")
        self.assertIn("slot C-01", r.get_data(as_text=True))

        # duplicate rejected
        r = self.post("/entry", vehicle_number="KA 01 AB 1234", vehicle_type="Car")
        self.assertIn("already parked", r.get_data(as_text=True))
        # next car gets next slot
        r = self.post("/entry", vehicle_number="KA02", vehicle_type="Car")
        self.assertIn("slot C-02", r.get_data(as_text=True))

        # exit after 1h10m -> 2 billed hours -> Rs. 30
        exit_time = (datetime.now() + timedelta(hours=1, minutes=10)).strftime(services.TIME_FORMAT)
        r = self.post("/exit", vehicle_number="KA01AB1234", exit_time=exit_time)
        body = r.get_data(as_text=True)
        self.assertIn("Rs. 30", body)
        # slot is free again and gets reused
        r = self.post("/entry", vehicle_number="NEW 9999", vehicle_type="Car")
        self.assertIn("slot C-01", r.get_data(as_text=True))

    def test_full_capacity_denied(self):
        self.login("attendant@mallpark", "attendant@123")
        for i in range(database.BIKE_SLOT_COUNT):
            self.post("/entry", vehicle_number=f"BIKE {i:04d}", vehicle_type="Bike")
        r = self.post("/entry", vehicle_number="BIKE 9999", vehicle_type="Bike")
        self.assertIn("all Bike slots are occupied", r.get_data(as_text=True))

    def test_exit_unknown_vehicle_and_past_time(self):
        self.login("attendant@mallpark", "attendant@123")
        now = datetime.now().strftime(services.TIME_FORMAT)
        r = self.post("/exit", vehicle_number="GHOST 1", exit_time=now)
        self.assertIn("not currently parked", r.get_data(as_text=True))
        self.post("/entry", vehicle_number="ABCD 1", vehicle_type="Car")
        past = (datetime.now() - timedelta(hours=2)).strftime(services.TIME_FORMAT)
        r = self.post("/exit", vehicle_number="ABCD 1", exit_time=past)
        self.assertIn("earlier than the entry", r.get_data(as_text=True))

    def test_manager_is_read_only(self):
        self.login("attendant@mallpark", "attendant@123")
        self.post("/entry", vehicle_number="PARKED1", vehicle_type="Car")
        self.post("/logout")

        r = self.login("manager@mallpark", "manager@123")
        html = r.get_data(as_text=True)
        self.assertIn("PARKED1", html)
        self.assertIn("C-01", html)
        self.assertIn("Car amount", html)
        self.assertIn("Total amount", html)
        self.assertIn("Rs. 20", html)
        self.assertNotIn('action="/entry"', html)
        self.assertNotIn('action="/exit"', html)
        self.assertIn('action="/manager/add-slot"', html)
        # direct requests are forbidden
        self.assertEqual(self.client.get("/attendant").status_code, 403)
        tok = self.token()
        self.assertEqual(self.client.post("/entry", data={"vehicle_number": "X 1234", "vehicle_type": "Car", "_csrf": tok}).status_code, 403)
        self.assertEqual(self.client.post("/exit", data={"vehicle_number": "PARKED1", "exit_time": "2026-01-01T10:00", "_csrf": tok}).status_code, 403)

    def test_manager_can_add_slot(self):
        self.login("manager@mallpark", "manager@123")
        r = self.post("/manager/add-slot", slot_number="C-06", slot_type="Car")
        html = r.get_data(as_text=True)
        self.assertIn("Slot C-06 added successfully", html)
        self.assertIn("C-06", html)

        r = self.post("/manager/add-slot", slot_number="C-06", slot_type="Car")
        self.assertIn("already exists", r.get_data(as_text=True))

        self.post("/logout")
        self.login("attendant@mallpark", "attendant@123")
        tok = self.token()
        r = self.client.post(
            "/manager/add-slot",
            data={"slot_number": "C-07", "slot_type": "Car", "_csrf": tok},
        )
        self.assertEqual(r.status_code, 403)

    def test_csrf_enforced(self):
        self.assertEqual(self.client.post("/login", data={"username": "a", "password": "b"}).status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
