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
    # home state) is resolved explicitly in harness._child_env, not forwarded
    # automatically from the process env.  Keeps secret filtering tight.
    "dsh": set(),
    "mimo": {"MIMO_API_KEY", "MIMOCODE_SERVER_USERNAME"},
    "muse": {"MUSE_API_KEY"},
}


def child_env(provider):
    allowed = _SYSTEM | _KEYS[provider]
    return {name: value for name, value in os.environ.items()
            if name.upper() in allowed}
