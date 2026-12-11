# -*- coding: utf-8 -*-
"""pgtmp -- a **throwaway local PostgreSQL cluster** for real-SQL ledger tests (`initdb` + `pg_ctl`, unix socket only). Never connects to the NAS.

- Starts only with env `MODEL_ACCOUNTS_PG_TESTS=1` (`enabled()`); if `initdb` / `pg_ctl` / `psql` cannot be found locally (the directory in env `MODEL_ACCOUNTS_PG_BIN`,
  PATH, common Homebrew / Debian directories) -> the tests skip and say what is missing. Not started by default in the full pre-push run.
- Cluster data lives in the temp directory the caller provides; the socket directory is a short one under the system TMPDIR (macOS limits unix socket paths to 104 bytes,
  pytest's `tmp_path` is too long). TCP is off (`listen_addresses=''`): one more safeguard on top of the outbound gate.
- Roles mirror the NAS: superuser `postgres` (= the "DB admin" who runs admin.sql), `harness_token`, `harness_ro`, `harness_rw` (all non-superuser, LOGIN),
  database `harness`. SQL lacking privileges goes red here rather than at rollout.
- **External loopback leg** (no local PG server, but a throwaway PG container is running): point env `MODEL_ACCOUNTS_PG_TEST_HOST` / `MODEL_ACCOUNTS_PG_TEST_PORT`
  at it (loopback addresses only, checked by `external()`; superuser `postgres` without a password). Only `psql` is needed; each run creates a randomly named database and drops it at the end;
  cluster-level roles are created idempotently. Never points at the NAS / any non-loopback address.
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import tempfile
from typing import Dict, Optional

ENV_FLAG = "MODEL_ACCOUNTS_PG_TESTS"
ENV_BIN = "MODEL_ACCOUNTS_PG_BIN"
ENV_HOST = "MODEL_ACCOUNTS_PG_TEST_HOST"
ENV_PORT = "MODEL_ACCOUNTS_PG_TEST_PORT"
LOOPBACK = ("127.0.0.1", "::1", "localhost")
TOOLS = ("initdb", "pg_ctl", "psql")
ROLES = ("harness_token", "harness_ro", "harness_rw")
DB = "harness"
SUPERUSER = "postgres"


def enabled() -> bool:
    return (os.environ.get(ENV_FLAG) or "").strip() in ("1", "true", "yes")


def external() -> Optional[tuple]:
    """(host, port) of the external loopback leg; unset -> None; set but not a loopback address -> raise (tests never connect to the NAS)."""
    host = (os.environ.get(ENV_HOST) or "").strip()
    if not host:
        return None
    if host not in LOOPBACK:
        raise RuntimeError("%s only accepts loopback addresses, got %r" % (ENV_HOST, host))
    return host, (os.environ.get(ENV_PORT) or "5432").strip()


def _candidates():
    if os.environ.get(ENV_BIN):
        yield os.environ[ENV_BIN]
    for d in (os.environ.get("PATH") or "").split(os.pathsep):
        if d:
            yield d
    for pat in ("/opt/homebrew/bin", "/opt/homebrew/opt/postgresql*/bin", "/usr/local/opt/postgresql*/bin",
                "/usr/lib/postgresql/*/bin"):
        for d in sorted(glob.glob(pat), reverse=True):
            yield d


def find_bins(tools=TOOLS) -> Optional[Dict[str, str]]:
    """-> {tool: absolute path}; all must come from the same directory (consistent version); not found -> None."""
    for d in _candidates():
        got = {t: os.path.join(d, t) for t in tools}
        if all(os.access(p, os.X_OK) for p in got.values()):
            return got
    return None


class TmpPg:
    """Throwaway PG. Local leg: `TmpPg(base, bins).start()` starts a cluster; external loopback leg: `TmpPg(base, bins, host=…, port=…).start()`
    only creates a randomly named database (`self.db`). `stop()` cleans up both legs."""

    def __init__(self, base: str, bins: Dict[str, str], *, host: str = "", port: str = ""):
        self.bins = bins
        self.data = os.path.join(base, "data")
        self.external = bool(host)
        self.sock = host or tempfile.mkdtemp(prefix="mapg")
        self.port = port or "5432"
        self.db = ("harness_t%s" % os.urandom(4).hex()) if self.external else DB
        self._started = False

    def start(self) -> "TmpPg":
        if not self.external:
            subprocess.run([self.bins["initdb"], "-D", self.data, "-U", SUPERUSER, "--auth=trust", "-E", "UTF8",
                            "--no-sync"], check=True, capture_output=True, text=True, timeout=120)
            opts = "-k %s -c listen_addresses='' -p %s -c fsync=off" % (self.sock, self.port)
            subprocess.run([self.bins["pg_ctl"], "-D", self.data, "-o", opts, "-l", os.path.join(self.data, "log"),
                            "-w", "-t", "60", "start"], check=True, capture_output=True, text=True, timeout=90)
        self._started = True
        self.psql_as(SUPERUSER, "postgres", "CREATE DATABASE %s;" % self.db)
        for r in ROLES:
            self.psql_as(SUPERUSER, self.db, "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '%s') "
                                             "THEN CREATE ROLE %s LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE; END IF; END $$;"
                         % (r, r))
        self.psql_as(SUPERUSER, self.db, "GRANT CONNECT ON DATABASE %s TO %s;" % (self.db, ", ".join(ROLES)))
        return self

    def env(self, user: str, db: str = "") -> Dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
        base.update(PGHOST=self.sock, PGPORT=self.port, PGUSER=user, PGDATABASE=db or self.db)
        return base

    def psql_as(self, user: str, db: str, sql: str, *, check: bool = True) -> subprocess.CompletedProcess:
        p = subprocess.run([self.bins["psql"], "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-f", "-"],
                           input=sql, capture_output=True, text=True, env=self.env(user, db), timeout=60)
        if check and p.returncode != 0:
            raise RuntimeError("psql(%s@%s)rc=%d:%s" % (user, db, p.returncode, p.stderr.strip()[-800:]))
        return p

    def stop(self) -> None:
        if self._started and self.external:
            self.psql_as(SUPERUSER, "postgres", "DROP DATABASE IF EXISTS %s WITH (FORCE);" % self.db, check=False)
        elif self._started:
            subprocess.run([self.bins["pg_ctl"], "-D", self.data, "-m", "immediate", "-w", "stop"],
                           capture_output=True, text=True, timeout=60)
            shutil.rmtree(self.sock, ignore_errors=True)
        self._started = False


def make(base: str) -> "TmpPg":
    """Pick a leg from env and start it; neither local leg works -> raise `LookupError` (the caller skips and quotes the reason)."""
    ext = external()
    bins = find_bins(("psql",) if ext else TOOLS)
    if not bins:
        raise LookupError("%s not found locally (same directory); set %s to point at them, or start a throwaway PG container and set %s / %s"
                          % ("psql" if ext else " / ".join(TOOLS), ENV_BIN, ENV_HOST, ENV_PORT))
    if ext:
        return TmpPg(base, bins, host=ext[0], port=ext[1]).start()
    return TmpPg(base, bins).start()
