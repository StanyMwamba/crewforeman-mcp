"""Environment available to each native worker and its preflight commands."""
import os


_SYSTEM = frozenset("""
    HOME PATH USERPROFILE APPDATA LOCALAPPDATA SYSTEMROOT WINDIR COMSPEC PATHEXT
    SYSTEMDRIVE HOMEDRIVE HOMEPATH TMP TEMP TMPDIR LANG LC_ALL LC_CTYPE TZ
    XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME
    SSL_CERT_FILE SSL_CERT_DIR
""".split())
_KEYS = {
    "git": set(),
    "codex": {"CODEX_HOME"},
    # dsh is keyless by default: native saved auth (credentials file / own
    # home state) is resolved explicitly in harness._child_env.  Legacy
    # explicit auth is still honoured optionally: child_env("dsh") retains
    # DEEPSEEK_API_KEY only when it is explicitly present in os.environ
    # (see below); absent it, the native keyless path applies.  No other
    # provider ever receives DEEPSEEK_API_KEY from here.
    "dsh": set(),
    "mimo": {"MIMO_API_KEY", "MIMOCODE_SERVER_USERNAME"},
    "muse": {"MUSE_API_KEY"},
}


def child_env(provider):
    allowed = _SYSTEM | _KEYS[provider]
    if provider == "dsh" and any(name.upper() == "DEEPSEEK_API_KEY"
                                  for name in os.environ):
        # Explicit legacy auth: only when the operator actually put the
        # key in this process's environment.  Absent -> no key is added
        # and dsh falls back to its native saved auth.
        allowed = allowed | {"DEEPSEEK_API_KEY"}
    return {name: value for name, value in os.environ.items()
            if name.upper() in allowed}
