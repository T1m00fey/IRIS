import asyncio
from datetime import timedelta
from threading import Event, Lock
from unittest import TestCase
from unittest.mock import patch

from fastapi import HTTPException, Request, Response
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import COOKIE_NAME, CurrentUser, find_session_user, require_manager, require_operator, token_hash, utc_now
from app.auth.credentials import seed_auth
from app.auth.login_limits import LoginLimits, LoginSettings
from app.auth.models import SessionRecord
from app.auth.router import LoginInput, Preferences, get_preferences, login, logout, update_preferences
from app.core.crm_models import Customer
from app.core.operations_models import EmployeeRecord


def request(method: str = "POST", headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    return Request({"type": "http", "method": method, "headers": headers or [], "path": "/"})


class AuthTest(TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite+pysqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.addCleanup(engine.dispose)
        Customer.metadata.create_all(engine)
        self.db = self.enterContext(Session(engine))
        self.env = self.enterContext(patch.dict("os.environ", {"IRIS_DEMO": "1"}, clear=True))
        self.db.add(EmployeeRecord(
            id="operator_1", full_name="Александра Орлова", department="technical_support",
            status="available", updated_at=utc_now(),
        ))
        self.db.flush()
        self.enterContext(patch("app.auth.router.login_limits", LoginLimits(LoginSettings())))
        self.enterContext(patch("app.auth.router.SessionLocal", sessionmaker(bind=engine)))
        seed_auth(self.db)
        self.db.commit()

    def sign_in(self, role: str, previous: str | None = None):
        response = Response()
        user = asyncio.run(login(LoginInput(username=role, password=f"iris-{role}"), request(), response, previous))
        self.db.expire_all()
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

    def test_account_backoff_and_failure_budget_are_checked_before_password_derivation(self):
        fake_hash_check = self.enterContext(patch("app.auth.router.verify_password", return_value=False))
        clock = self.enterContext(patch("app.auth.login_limits.monotonic", return_value=100))
        for username, delay in zip(("Manager", "manager", "MANAGER", "manager", "manager"), (1, 2, 4, 8, 45)):
            data = LoginInput(username=username, password="synthetic-test-password")
            with self.assertRaises(HTTPException) as denied:
                asyncio.run(login(data, request(), Response(), None))
            self.assertEqual(denied.exception.status_code, 401)
            self.assertEqual(denied.exception.headers["Retry-After"], str(delay))
            with self.assertRaises(HTTPException) as delayed:
                asyncio.run(login(data, request(), Response(), None))
            self.assertEqual(delayed.exception.status_code, 429)
            self.assertEqual(delayed.exception.headers["Retry-After"], str(delay))
            clock.return_value += delay
        self.assertEqual(fake_hash_check.call_count, 5)
        fake_hash_check.return_value = True
        self.assertEqual(self.sign_in("manager")[0].username, "manager")

    def test_success_clears_backoff_without_erasing_recent_failures(self):
        clock = self.enterContext(patch("app.auth.login_limits.monotonic", return_value=100))
        limits = LoginLimits(LoginSettings())
        for _ in range(4):
            limits.begin_account_check("operator")
            self.assertEqual(limits.finish_account_check("operator", False), 1)
            clock.return_value += 1
            for _ in range(6):
                limits.begin_account_check("operator")
                self.assertEqual(limits.finish_account_check("operator", True), 0)
        limits.begin_account_check("operator")
        self.assertEqual(limits.finish_account_check("operator", False), 56)
        with self.assertRaises(HTTPException) as denied:
            limits.begin_account_check("operator")
        self.assertEqual(denied.exception.status_code, 429)

    def test_default_ip_and_process_limits_allow_multiple_accounts_per_office(self):
        clock = self.enterContext(patch("app.auth.login_limits.monotonic", return_value=100))
        limits = LoginLimits(LoginSettings())
        for _ in range(150):
            limits.admit_request("192.0.2.10")
        with self.assertRaises(HTTPException) as denied:
            limits.admit_request("192.0.2.10")
        self.assertEqual(denied.exception.headers["Retry-After"], "60")
        for _ in range(150):
            limits.admit_request("192.0.2.11")
        clock.return_value += 59
        with self.assertRaises(HTTPException) as denied:
            limits.admit_request("192.0.2.12")
        self.assertEqual(denied.exception.headers["Retry-After"], "1")
        clock.return_value += 1
        limits.admit_request("192.0.2.10")

    def test_concurrent_office_logins_wait_for_password_slots(self):
        release = Event()
        lock = Lock()
        active = 0
        peak = 0

        def authenticate(username, password, token):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                if not release.wait(timeout=5):
                    raise AssertionError("Test did not release password workers")
                return CurrentUser(id=username, username=username, full_name=username, role="manager",
                                   employee_id=None, company=None), "test-session"
            finally:
                with lock:
                    active -= 1

        async def sign_in(username):
            return await login(LoginInput(username=username, password="test-password"), request(), Response(), None)

        async def office_login():
            employees = [f"employee-{index}" for index in range(16)]
            tasks = [asyncio.create_task(sign_in(employee)) for employee in employees]
            try:
                async with asyncio.timeout(1):
                    while peak < 4:
                        await asyncio.sleep(0.001)
                with self.assertRaises(HTTPException) as denied:
                    await sign_in(employees[0])
                self.assertEqual(denied.exception.status_code, 429)
            finally:
                release.set()
                users = await asyncio.gather(*tasks)
            self.assertEqual([user.username for user in users], employees)

        with patch("app.auth.router.create_session", side_effect=authenticate):
            asyncio.run(office_login())
        self.assertEqual(peak, 4)

    def test_limit_overrides_from_environment(self):
        self.env.update({
            "IRIS_LOGIN_ACCOUNT_FAILURES_PER_MINUTE": "3",
            "IRIS_LOGIN_IP_REQUESTS_PER_MINUTE": "45",
            "IRIS_LOGIN_PROCESS_REQUESTS_PER_MINUTE": "75",
            "IRIS_LOGIN_BACKOFF_SECONDS": "2",
            "IRIS_LOGIN_MAX_BACKOFF_SECONDS": "6",
            "IRIS_LOGIN_PASSWORD_CONCURRENCY": "2",
            "IRIS_LOGIN_PASSWORD_WAIT_SECONDS": "3",
        })
        self.assertEqual(LoginSettings.from_env(), LoginSettings(3, 45, 75, 2, 6, 2, 3))
        self.env["IRIS_LOGIN_IP_REQUESTS_PER_MINUTE"] = "0"
        with self.assertRaisesRegex(RuntimeError, "IRIS_LOGIN_IP_REQUESTS_PER_MINUTE"):
            LoginSettings.from_env()
