"""
Test #10: Resident accounts cannot modify announcements or system configuration.
Walang kailangang MySQL o templates - naka-mock ang database.

Patakbuhin:  python -m pytest test_resident_no_admin_changes.py -v
"""
import os
os.environ.setdefault("SECRET_KEY", "test-secret-key")

from unittest.mock import MagicMock
import pytest
import app as app_module


class DBSpy:
    """Nagre-record kung may tumawag sa database. Dapat WALA para sa resident."""
    def __init__(self):
        self.calls = 0
        self.conn = MagicMock()
        cur = self.conn.cursor.return_value
        cur.fetchone.return_value = {
            "id": 1, "is_pinned": False, "is_draft": False,
            "title": "t", "image_path": None, "maintenance_mode": False,
        }
        cur.rowcount = 1

    def __call__(self):
        self.calls += 1
        return self.conn


@pytest.fixture
def db(monkeypatch):
    spy = DBSpy()
    monkeypatch.setattr(app_module, "get_db", spy)
    return spy


@pytest.fixture
def client(monkeypatch, db):
    app_module.app.config["TESTING"] = True
    app_module.limiter.enabled = False
    monkeypatch.setattr(app_module, "is_maintenance_mode", lambda: False)
    monkeypatch.setattr(app_module, "render_template", lambda *a, **k: "page")
    return app_module.app.test_client()


def login_as(client, role):
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["role"] = role
        s["fullname"] = "Test User"
        s["email"] = "test@example.com"


# (method, url, form/json data)
ANNOUNCEMENT_ACTIONS = [
    ("POST",   "/create-announcement",                    {"title": "Hack", "content": "Hacked"}),
    ("POST",   "/edit-announcement/1",                    {"title": "Hack", "content": "Hacked"}),
    ("DELETE", "/delete-announcement/1",                  None),
    ("POST",   "/api/announcement/1/toggle-pin",          None),
    ("POST",   "/api/announcement/1/toggle-draft",        None),
    ("POST",   "/send-email-all",                         {"subject": "Spam", "message": "Spam"}),
    ("GET",    "/announcements",                          None),
]

SYSTEM_CONFIG_ACTIONS = [
    ("POST", "/system-config",      {"barangay_name": "Hacked", "barangay_address": "x",
                                     "contact_number": "0", "email_notifications": "disabled"}),
    ("POST", "/toggle-maintenance", {"maintenance_message": "Hacked"}),
    ("POST", "/update-profile",     {"first_name": "Hack", "last_name": "Hack"}),
    ("POST", "/change-password",    {"current_password": "a", "new_password": "12345678",
                                     "confirm_password": "12345678", "otp_code": "000000"}),
    ("POST", "/head-admin-delete-account", {"confirm_text": "DELETE", "password": "x"}),
]


def send(client, method, url, data):
    return client.open(url, method=method, data=data)


def blocked(resp):
    """Hinaharang = redirect sa login o 401/403."""
    if resp.status_code in (401, 403):
        return True
    return resp.status_code == 302 and "/login" in resp.headers["Location"]


# ---------- RESIDENT: dapat HARANGIN ----------

@pytest.mark.parametrize("method,url,data", ANNOUNCEMENT_ACTIONS)
def test_resident_cannot_modify_announcements(client, db, method, url, data):
    login_as(client, "resident")
    resp = send(client, method, url, data)
    assert blocked(resp), f"{method} {url} -> {resp.status_code}"
    assert db.calls == 0, "May tumawag sa database kahit resident lang!"


@pytest.mark.parametrize("method,url,data", SYSTEM_CONFIG_ACTIONS)
def test_resident_cannot_modify_system_config(client, db, method, url, data):
    login_as(client, "resident")
    resp = send(client, method, url, data)
    assert blocked(resp), f"{method} {url} -> {resp.status_code}"
    assert db.calls == 0, "May tumawag sa database kahit resident lang!"


def test_resident_cannot_open_admin_settings_page(client, db, monkeypatch):
    """/settings ay iba ang ipinapakita sa resident (hindi ang system config)."""
    login_as(client, "resident")
    captured = {}
    monkeypatch.setattr(app_module, "render_template",
                        lambda name, **k: captured.setdefault("t", name) or "page")
    client.get("/settings")
    assert captured["t"] == "settings.html"          # resident page lang
    assert captured["t"] != "admin/settings.html"    # hindi ang admin config page


# ---------- CONTROL: head_admin dapat PUMASOK ----------

@pytest.mark.parametrize("method,url,data", [
    ("POST", "/create-announcement", {"title": "Hello", "content": "World"}),
    ("POST", "/system-config", {"barangay_name": "B", "barangay_address": "A",
                                "contact_number": "1", "email_notifications": "enabled"}),
    ("POST", "/toggle-maintenance", {"maintenance_message": "Down"}),
])
def test_head_admin_can_modify(client, db, method, url, data):
    login_as(client, "head_admin")
    resp = send(client, method, url, data)
    assert resp.status_code == 302 and "/login" not in resp.headers["Location"]
    assert db.calls >= 1