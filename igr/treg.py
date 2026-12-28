"""Thin wrapper over the `treg` CLI. Every call is logged with its cost."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field

RETRY_STATUSES = {409, 429, 500, 502, 503, 504}


class TregError(RuntimeError):
    def __init__(self, endpoint: str, status: int, detail):
        super().__init__(f"{endpoint} -> HTTP {status}: {str(detail)[:300]}")
        self.endpoint, self.status, self.detail = endpoint, status, detail


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Treg:
    """Calls treg and keeps a running cost total for one run."""
    max_cost_usd: float = 3.0
    on_call: callable = None          # fn(endpoint, status, cost_micro, call_id)
    timeout_s: int = 120
    token: str | None = None          # a treg key for this run only; falls back to the CLI's login
    spent_micro: int = 0
    calls: int = 0
    stop: threading.Event = field(default_factory=threading.Event, repr=False)   # set = make no more calls
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def call(self, endpoint: str, *, data: dict | None = None, query: dict | None = None,
             headers: dict | None = None, retries: int = 2) -> dict:
        """Return the provider's body. Raises TregError on a non-2xx answer."""
        if self.stop.is_set():
            raise BudgetExceeded("run stopped by user")
        with self._lock:
            if self.spent_micro / 1e6 >= self.max_cost_usd:
                raise BudgetExceeded(f"run budget ${self.max_cost_usd:.2f} reached")
        cmd = ["treg", "--json", "call", endpoint]
        for k, v in (query or {}).items():
            if v is not None:
                cmd += ["--query", f"{k}={v}"]
        for k, v in (headers or {}).items():
            cmd += ["--header", f"{k}: {v}"]
        if data is not None:
            cmd += ["--data", json.dumps(data, separators=(",", ":"), sort_keys=True)]

        for attempt in range(retries + 1):
            # stdout goes to a file: the CLI won't print answers over ~500 KB to a pipe.
            with tempfile.TemporaryFile("w+") as out:
                try:
                    proc = subprocess.run(cmd, stdout=out, stderr=subprocess.PIPE, text=True,
                                          timeout=self.timeout_s, env=_env(self.token))
                except subprocess.TimeoutExpired:
                    # The provider may still have answered and charged; don't blindly repeat.
                    self._log(endpoint, 0, 0, None)
                    raise TregError(endpoint, 0, "timed out on our side")
                out.seek(0)
                raw = out.read().strip()
            try:
                env = json.loads(raw)
            except json.JSONDecodeError:
                try:                        # tolerate a stray line before the JSON
                    env = json.loads(raw.splitlines()[-1])
                except (json.JSONDecodeError, IndexError):
                    raise TregError(endpoint, -1, proc.stderr.strip() or raw[:300])
            meta = env.get("_treg", {})
            status = int(meta.get("http_status") or 0)
            cost = int(meta.get("charged_micro") or 0)
            self._log(endpoint, status, cost, meta.get("call_id"))
            if 200 <= status < 300:
                return env.get("result") or {}
            if status in RETRY_STATUSES and attempt < retries and not self.stop.is_set():
                time.sleep(2 * (attempt + 1))
                continue
            raise TregError(endpoint, status, env.get("result"))
        raise AssertionError("unreachable")

    def _log(self, endpoint, status, cost, call_id):
        with self._lock:
            self.spent_micro += cost
            self.calls += 1
        if self.on_call:
            self.on_call(endpoint, status, cost, call_id)

    @property
    def spent_usd(self) -> float:
        return self.spent_micro / 1e6


def _env(token: str | None) -> dict | None:
    return {**os.environ, "TREG_TOKEN": token} if token else None


def balance(token: str | None = None) -> float:
    """The team's treg balance in USD. Raises TregError if the key or login doesn't work."""
    proc = subprocess.run(["treg", "balance", "--json"], capture_output=True, text=True, timeout=30,
                          env=_env(token))
    try:
        return int(json.loads(proc.stdout)["balance_micro"]) / 1e6
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        msg = (proc.stderr or proc.stdout).strip().splitlines()
        raise TregError("balance", proc.returncode, msg[0] if msg else "no answer")
