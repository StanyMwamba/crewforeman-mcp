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
    "codex": {"CODEX_HOME", "CODEX_API_KEY", "OPENAI_API_KEY"},
    "mimo": {"MIMO_API_KEY", "MIMOCODE_SERVER_USERNAME"},
    "muse": {"MUSE_API_KEY"},
}


def child_env(provider):
    allowed = _SYSTEM | _KEYS[provider]
    return {name: value for name, value in os.environ.items()
            if name.upper() in allowed}
