from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException, Request, Response
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.auth import COOKIE_NAME, find_session_user, require_manager, require_operator, token_hash, utc_now
from app.auth.credentials import seed_auth
from app.auth.models import SessionRecord
from app.auth.router import (
    LOGIN_MAX_ATTEMPTS, LoginInput, Preferences, TwoFactorCodeInput,
    disable_2fa, enable_2fa, get_preferences, login, logout,
    reset_login_rate_limits, setup_2fa, update_preferences,
)
from app.auth.totp import totp_code
from app.core.crm_models import Customer
from app.core.operations_models import EmployeeRecord


def request(method: str = "POST", headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    return Request({"type": "http", "method": method, "headers": headers or [], "path": "/"})


class AuthTest(TestCase):
    def setUp(self):
        reset_login_rate_limits()
        engine = create_engine("sqlite+pysqlite:///:memory:")
        self.addCleanup(engine.dispose)
        Customer.metadata.create_all(engine)
        self.db = self.enterContext(Session(engine))
        self.env = self.enterContext(patch.dict("os.environ", {"IRIS_DEMO": "1"}, clear=True))
        self.db.add(EmployeeRecord(
            id="operator_1", full_name="Александра Орлова", department="technical_support",
            status="available", updated_at=utc_now(),
        ))
        self.db.flush()
        seed_auth(self.db)
        self.db.commit()

    def sign_in(self, role: str, previous: str | None = None):
        response = Response()
        user = login(LoginInput(username=role, password=f"iris-{role}"), request(), response, self.db, previous)
        cookie = response.headers["set-cookie"]
        token = cookie.split(";", 1)[0].removeprefix(f"{COOKIE_NAME}=")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        return user, token

    def test_roles_and_session_revocation(self):
        operator, operator_token = self.sign_in("operator")
        self.assertEqual(require_operator(operator).employee_id, "operator_1")
        with self.assertRaises(HTTPException) as denied:
            require_manager(operator)
        self.assertEqual(denied.exception.status_code, 403)

        manager, manager_token = self.sign_in("manager", operator_token)
        self.assertEqual(require_manager(manager).role, "manager")
        self.assertIsNone(find_session_user(self.db, operator_token))
        stored_hash = self.db.scalar(select(SessionRecord.token_hash))
        self.assertEqual(stored_hash, token_hash(manager_token))

        result = logout(request(), self.db, manager_token)
        self.assertEqual(result.status_code, 204)
        self.assertIsNone(find_session_user(self.db, manager_token))

    def test_expiration_and_demo_mode(self):
        _, token = self.sign_in("manager")
        self.env["IRIS_DEMO"] = "0"
        self.assertIsNone(find_session_user(self.db, token))
        with self.assertRaises(HTTPException) as invalid:
            self.sign_in("manager")
        self.assertEqual(invalid.exception.status_code, 401)

        self.env["IRIS_DEMO"] = "1"
        session = self.db.get(SessionRecord, token_hash(token))
        session.expires_at = utc_now() - timedelta(seconds=1)
        self.db.commit()
        self.assertIsNone(find_session_user(self.db, token))

    def test_preferences_stay_with_each_user(self):
        manager, _ = self.sign_in("manager")
        operator, _ = self.sign_in("operator")
        updated = update_preferences(Preferences(density="compact", notification_volume=20), operator, Response(), self.db)
        self.assertEqual(updated.density, "compact")
        self.assertEqual(updated.notification_volume, 20)
        updated = update_preferences(Preferences(sidebar_collapsed=True), operator, Response(), self.db)
        self.assertTrue(updated.sidebar_collapsed)
        self.assertEqual(updated.density, "compact")
        self.assertEqual(get_preferences(manager, Response(), self.db), Preferences())

    def test_login_rate_limiting(self):
        for _ in range(LOGIN_MAX_ATTEMPTS):
            with self.assertRaises(HTTPException) as bad:
                login(LoginInput(username="manager", password="wrong-password"), request(), Response(), self.db, None)
            self.assertEqual(bad.exception.status_code, 401)

        with self.assertRaises(HTTPException) as locked:
            login(LoginInput(username="manager", password="iris-manager"), request(), Response(), self.db, None)
        self.assertEqual(locked.exception.status_code, 429)
        self.assertIn("Retry-After", locked.exception.headers or {})

        # Other usernames are still allowed from the same client
        operator, _ = self.sign_in("operator")
        self.assertEqual(operator.username, "operator")

    def test_persistent_account_lockout_survives_rate_limit_reset(self):
        for _ in range(LOGIN_MAX_ATTEMPTS):
            with self.assertRaises(HTTPException) as bad:
                login(LoginInput(username="manager", password="wrong"), request(), Response(), self.db, None)
            self.assertEqual(bad.exception.status_code, 401)

        reset_login_rate_limits()
        with self.assertRaises(HTTPException) as locked:
            login(LoginInput(username="manager", password="iris-manager"), request(), Response(), self.db, None)
        self.assertEqual(locked.exception.status_code, 429)

    def test_manager_2fa_setup_enable_login_and_disable(self):
        manager, _ = self.sign_in("manager")
        setup = setup_2fa(manager, self.db, request())
        self.assertIn("otpauth://totp/IRIS%3Amanager", setup.otpauth_uri)

        with self.assertRaises(HTTPException) as bad_enable:
            enable_2fa(TwoFactorCodeInput(code="000000"), manager, self.db, request())
        self.assertEqual(bad_enable.exception.status_code, 400)

        code = totp_code(setup.secret)
        self.assertTrue(enable_2fa(TwoFactorCodeInput(code=code), manager, self.db, request()).enabled)

        with self.assertRaises(HTTPException) as missing_2fa:
            login(LoginInput(username="manager", password="iris-manager"), request(), Response(), self.db, None)
        self.assertEqual(missing_2fa.exception.status_code, 401)
        self.assertEqual((missing_2fa.exception.headers or {}).get("X-2FA-Required"), "true")

        logged_in = login(
            LoginInput(username="manager", password="iris-manager", totp_code=totp_code(setup.secret)),
            request(), Response(), self.db, None,
        )
        self.assertEqual(logged_in.username, "manager")
        self.assertFalse(disable_2fa(TwoFactorCodeInput(code=totp_code(setup.secret)), manager, self.db, request()).enabled)
