# -*- coding: utf-8 -*-
"""model_accounts.paths -- the single source of the host root directory (where `.env`, `state/`, `bin/account-token` live).

env `AGENTKIT_HOST_ROOT` wins; otherwise the host provides it via the `host_root` slot (`model_accounts.host`; dev-harness injects its repo root =
the same directory that `accounts.token._repo()` / `accounts.balance._repo_root()` derived from `__file__` before extraction => per-machine state file locations unchanged).

The only change made when moving into a standalone repo (2026-11-30, design model-accounts.md §9.2 step 1): in the dev-harness era the default was "three levels above this file"
(`<repo>/lib/agentkit/paths.py` -> `<repo>`). The account pool is now a package (Gideon installs it by tag into site-packages, dev-harness keeps a pinned copy),
so counting levels up is **not any host's root** => do not guess: no env and no slot -> raise `HostRootUnset` (iron rule 3: no silent default).
Spec: `docs/design/accounts.md` §3.
"""
from __future__ import annotations

import os
from typing import Mapping, Optional

ENV_HOST_ROOT = "AGENTKIT_HOST_ROOT"


class HostRootUnset(RuntimeError):
    """The host neither set env `AGENTKIT_HOST_ROOT` nor injected the `host_root` slot. Do not catch this and guess a directory: state files would be written elsewhere."""


def default_host_root() -> str:
    """The root the host provides via the `host_root` slot (ignores env). Not injected -> `HostRootUnset`."""
    from model_accounts import host as _host  # noqa: PLC0415
    try:
        loader = _host.get("host_root")
    except _host.HostMissing:
        raise HostRootUnset("model_accounts.paths: host root unknown -- set env %s, or have the host inject the host_root slot "
                            "(dev-harness: lib/accounts/harnesshost.py)" % ENV_HOST_ROOT) from None
    raw = str(loader() or "").strip()
    if not raw:
        raise HostRootUnset("model_accounts.paths: host slot host_root returned an empty string")
    return os.path.abspath(os.path.expanduser(raw))


def host_root(env: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if env is None else env
    raw = str(e.get(ENV_HOST_ROOT) or "").strip()
    return os.path.abspath(os.path.expanduser(raw)) if raw else default_host_root()
