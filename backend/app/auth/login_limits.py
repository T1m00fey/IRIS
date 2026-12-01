import os
from asyncio import Semaphore
from collections import deque
from dataclasses import dataclass, field
from math import ceil
from threading import Lock
from time import monotonic

from fastapi import HTTPException


WINDOW_SECONDS = 60


def positive_env(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = 0
    if value < 1:
        raise RuntimeError(f"{name} должен быть положительным целым числом")
    return value


@dataclass(frozen=True)
class LoginSettings:
    account_failures: int = 5
    ip_requests: int = 150
    process_requests: int = 300
    backoff_seconds: int = 1
    max_backoff_seconds: int = 8
    password_concurrency: int = 4
    password_wait_seconds: int = 2

    @classmethod
    def from_env(cls) -> "LoginSettings":
        settings = cls(
            account_failures=positive_env("IRIS_LOGIN_ACCOUNT_FAILURES_PER_MINUTE", 5),
            ip_requests=positive_env("IRIS_LOGIN_IP_REQUESTS_PER_MINUTE", 150),
            process_requests=positive_env("IRIS_LOGIN_PROCESS_REQUESTS_PER_MINUTE", 300),
            backoff_seconds=positive_env("IRIS_LOGIN_BACKOFF_SECONDS", 1),
            max_backoff_seconds=positive_env("IRIS_LOGIN_MAX_BACKOFF_SECONDS", 8),
            password_concurrency=positive_env("IRIS_LOGIN_PASSWORD_CONCURRENCY", 4),
            password_wait_seconds=positive_env("IRIS_LOGIN_PASSWORD_WAIT_SECONDS", 2),
        )
        if not settings.backoff_seconds <= settings.max_backoff_seconds <= WINDOW_SECONDS:
            raise RuntimeError("Начальная и максимальная задержки входа должны быть упорядочены и не превышать 60 секунд")
        return settings


def rate_limited(seconds: float) -> HTTPException:
    return HTTPException(429, "Слишком много попыток входа", headers={"Retry-After": str(max(1, ceil(seconds)))})


def expire(timestamps: deque[float], now: float) -> None:
    while timestamps and timestamps[0] <= now - WINDOW_SECONDS:
        timestamps.popleft()


@dataclass
class AccountAttempts:
    failures: deque[float] = field(default_factory=deque)
    in_progress: bool = False
    delay: int = 0
    retry_at: float = 0.0

    def next_attempt_at(self, limit: int) -> float:
        if len(self.failures) >= limit:
            return max(self.retry_at, self.failures[0] + WINDOW_SECONDS)
        return self.retry_at


class LoginLimits:
    def __init__(self, settings: LoginSettings):
        self.settings = settings
        self.password_slots = Semaphore(settings.password_concurrency)
        self.lock = Lock()
        self.by_ip: dict[str, deque[float]] = {}
        self.process: deque[float] = deque()
        self.accounts: dict[str, AccountAttempts] = {}
        self.next_cleanup = 0.0

    def admit_request(self, ip: str) -> None:
        with self.lock:
            now = monotonic()
            if now >= self.next_cleanup:
                self.by_ip = {
                    key: values for key, values in self.by_ip.items() if values and values[-1] > now - WINDOW_SECONDS
                }
                self.accounts = {
                    key: state for key, state in self.accounts.items()
                    if state.in_progress or (state.failures and state.failures[-1] > now - WINDOW_SECONDS)
                }
                self.next_cleanup = now + WINDOW_SECONDS

            expire(self.process, now)
            attempts = self.by_ip.get(ip, deque())
            expire(attempts, now)
            retry_at = 0.0
            if len(attempts) >= self.settings.ip_requests:
                retry_at = attempts[0] + WINDOW_SECONDS
            if len(self.process) >= self.settings.process_requests:
                retry_at = max(retry_at, self.process[0] + WINDOW_SECONDS)
            if retry_at > now:
                raise rate_limited(retry_at - now)
            attempts.append(now)
            self.by_ip[ip] = attempts
            self.process.append(now)

    def begin_account_check(self, username: str) -> None:
        with self.lock:
            now = monotonic()
            state = self.accounts.setdefault(username, AccountAttempts())
            expire(state.failures, now)
            if not state.failures:
                state.delay = 0
                state.retry_at = 0.0

            retry_at = state.next_attempt_at(self.settings.account_failures)
            if retry_at > now:
                raise rate_limited(retry_at - now)
            if state.in_progress:
                raise rate_limited(1)
            state.in_progress = True

    def finish_account_check(self, username: str, authenticated: bool | None) -> int:
        with self.lock:
            state = self.accounts[username]
            now = monotonic()
            expire(state.failures, now)
            if not state.failures or authenticated:
                state.delay = 0
                state.retry_at = 0.0
            if authenticated is False:
                state.failures.append(now)
                state.delay = min(
                    self.settings.max_backoff_seconds,
                    max(self.settings.backoff_seconds, state.delay * 2),
                )
                state.retry_at = now + state.delay
            state.in_progress = False
            if not state.failures:
                del self.accounts[username]
            return max(0, ceil(state.next_attempt_at(self.settings.account_failures) - now))
