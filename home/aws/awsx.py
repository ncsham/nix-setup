"""awsx: one AWS CLI profile per account behind Okta SAML tiles (macOS and Windows).

Settings: $AWSX_DIR/config (default ~/.aws/awsx/config), written by Nix on the Mac
and by install.ps1 on Windows:

  [okta]
  user = <Okta username>

  [tiles]
  <name> = <Okta tile link>

State in $AWSX_DIR: accounts.tsv (profile, tile, account_id, role_arn,
duration_seconds; no header) and okta-cookies.txt. Credentials go to
$AWS_SHARED_CREDENTIALS_FILE (default ~/.aws/credentials). The Okta password is
in the macOS Keychain or Windows Credential Manager.
"""
import collections
import configparser
import datetime
import getpass
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error

import awsx_okta as okta

KEYCHAIN_SERVICE = "awsx-okta"
MAX_DURATION = 43200
FALLBACK_DURATION = 3600
# Credentials with less than this many seconds left are refreshed.
MIN_LEFT = 300
STORE = {"darwin": "the Keychain", "win32": "Credential Manager"}.get(sys.platform, "the OS keyring")

USAGE = f"""usage: awsx <command>
  login [-f] [tile...]    discover accounts in Okta tiles (default: all) and refresh them
  ls                      list profiles and credential status
  refresh [-f] <profile>  refresh one profile if expired (-f: always)
  pick [query]            choose a profile, refresh it if needed, print its name
  password                store or update the Okta password in {STORE}"""

Row = collections.namedtuple("Row", "profile tile account_id role_arn duration")
AwsxError = okta.AwsxError


def say(message):
    print(message, file=sys.stderr, flush=True)


def _path(env, default):
    return os.path.expanduser(os.environ.get(env) or default)


def _error_text(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code} {e.reason} from {str(e.filename).split('?')[0]}"
    if isinstance(e, urllib.error.URLError):
        return f"network error: {e.reason}"
    return str(e)


# ── Files ─────────────────────────────────────────────────────────────────────

def load_config(path):
    """(okta user, {tile: url} in file order) from the INI config."""
    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    parser.optionxform = str
    try:
        with open(path, encoding="utf-8-sig") as f:
            parser.read_file(f)
    except FileNotFoundError:
        raise AwsxError(f"no config at {path}; on Windows re-run the installer") from None
    except configparser.Error as e:
        raise AwsxError(f"cannot read {path}: {e}") from None
    user = parser.get("okta", "user", fallback="").strip()
    if not user:
        raise AwsxError(f"no [okta] user in {path}")
    tiles = {name: url.strip() for name, url in parser.items("tiles")} if parser.has_section("tiles") else {}
    if not tiles:
        raise AwsxError(f"no [tiles] in {path}")
    return user, tiles


def write_text(path, text):
    """Atomic replace with \\n line endings on every OS."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix="." + os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_index(path):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return rows
    for line in lines:
        parts = line.split("\t")
        if len(parts) >= 5 and parts[0]:
            duration = int(parts[4]) if parts[4].isdigit() else MAX_DURATION
            rows.append(Row(*parts[:4], duration))
    return rows


def write_index(path, rows):
    write_text(path, "".join("\t".join(map(str, row)) + "\n" for row in rows))


def tile_rows(tile, accounts, rows):
    """Index rows for a tile from awsx_okta.account_roles output, applying the naming rules:
    the account name (or id when unnamed); <account>--<role> when the account has several roles;
    --<tile> appended when another tile already uses the name. Known roles keep their duration."""
    durations = {r.role_arn: r.duration for r in rows if r.tile == tile}
    taken = {r.profile for r in rows if r.tile != tile}
    new = []
    for account_id, name, roles in accounts:
        for arn in roles:
            profile = name or account_id
            if len(roles) > 1:
                profile += "--" + arn.rsplit("/", 1)[-1]
            if profile in taken:
                profile += "--" + tile
            new.append(Row(profile, tile, account_id, arn, durations.get(arn, MAX_DURATION)))
    return new


def credential_expiries(path):
    """{profile: x_security_token_expires} from the shared credentials file."""
    expires, section = {}, None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return expires
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
        elif section and "=" in stripped:
            key, value = (part.strip() for part in stripped.split("=", 1))
            if key == "x_security_token_expires":
                expires[section] = value
    return expires


def _parse_time(ts):
    return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()


def seconds_left(ts, now):
    """Seconds until `ts` (RFC 3339), 0 when expired or unreadable, -1 when there is no timestamp."""
    if ts is None:
        return -1
    try:
        return max(0, int(_parse_time(ts).timestamp() - now))
    except ValueError:
        return 0


def hhmm(ts):
    try:
        return _parse_time(ts).strftime("%H:%M")
    except ValueError:
        return ts[11:16]


# ── Output ────────────────────────────────────────────────────────────────────

def enable_colors(stream):
    """True if `stream` is a terminal that understands ANSI colours (turned on for Windows consoles)."""
    if not stream.isatty():
        return False
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handle = kernel32.GetStdHandle(-12 if stream is sys.stderr else -11)
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except (OSError, AttributeError):
        return False


def status_text(left, color):
    green, red, yellow, reset = ("\033[32m", "\033[31m", "\033[33m", "\033[0m") if color else ("",) * 4
    if left < 0:
        return f"{yellow}missing{reset}"
    if left == 0:
        return f"{red}expired{reset}"
    return f"{green}valid {left // 3600}h{left % 3600 // 60:02d}m{reset}"


def table(statuses, color):
    """Header line plus one line per (row, seconds_left), sorted by profile."""
    statuses = sorted(statuses, key=lambda s: s[0].profile)
    pw = max([len("PROFILE")] + [len(row.profile) for row, _ in statuses])
    tw = max([len("TILE")] + [len(row.tile) for row, _ in statuses])
    lines = [f"{'PROFILE':<{pw}}  {'ACCOUNT':<12}  {'TILE':<{tw}}  STATUS"]
    for row, left in statuses:
        lines.append(f"{row.profile:<{pw}}  {row.account_id:<12}  {row.tile:<{tw}}  {status_text(left, color)}")
    return lines


def fzf_pick(lines, query):
    """(exit status, profile) from fzf over the table; 1 means nothing matched the query."""
    result = subprocess.run(
        ["fzf", "--ansi", "--header-lines=1", "--query", query, "--select-1", "--exit-0",
         "--prompt", "aws profile> ", "--header", "current: " + (os.environ.get("AWS_PROFILE") or "none")],
        input="".join(line + "\n" for line in lines), stdout=subprocess.PIPE, encoding="utf-8")
    choice = result.stdout.split()
    return result.returncode, choice[0] if choice else ""


def menu_pick(statuses, query, read=lambda: sys.stdin.readline()):
    """Numbered list on stderr when fzf is not installed; None when cancelled."""
    statuses = sorted(statuses, key=lambda s: s[0].profile)
    matches = [s for s in statuses if query.lower() in s[0].profile.lower()]
    if query and len(matches) == 1:
        return matches[0][0].profile
    if not matches:
        matches = statuses
    lines = table(matches, enable_colors(sys.stderr))
    say("current: " + (os.environ.get("AWS_PROFILE") or "none"))
    say("     " + lines[0])
    for number, line in enumerate(lines[1:], 1):
        say(f"{number:>3})  {line}")
    print("pick a number (empty to cancel): ", end="", file=sys.stderr, flush=True)
    answer = read().strip()
    if answer.isdigit() and 1 <= int(answer) <= len(matches):
        return matches[int(answer) - 1][0].profile
    return None


# ── Okta password ─────────────────────────────────────────────────────────────

def _wincred_api():
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
    advapi32.CredWriteW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]
    advapi32.CredFree.restype = None
    return ctypes, CREDENTIAL, advapi32


CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


def wincred_target(user):
    return f"{KEYCHAIN_SERVICE}:{user}"


def wincred_read(target, api=None):
    ctypes, CREDENTIAL, advapi32 = api or _wincred_api()
    credential = ctypes.POINTER(CREDENTIAL)()
    if not advapi32.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(credential)):
        error = ctypes.get_last_error()
        if error == ERROR_NOT_FOUND:
            return None
        raise AwsxError(f"Credential Manager: {ctypes.FormatError(error)}")
    try:
        c = credential.contents
        return ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
    finally:
        advapi32.CredFree(credential)


def wincred_write(target, user, password, api=None):
    ctypes, CREDENTIAL, advapi32 = api or _wincred_api()
    blob = password.encode("utf-16-le")
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    credential = CREDENTIAL(Type=CRED_TYPE_GENERIC, TargetName=target, Comment="awsx Okta password",
                            CredentialBlobSize=len(blob), CredentialBlob=buffer,
                            Persist=CRED_PERSIST_LOCAL_MACHINE, UserName=user)
    if not advapi32.CredWriteW(ctypes.byref(credential), 0):
        raise AwsxError(f"Credential Manager: {ctypes.FormatError(ctypes.get_last_error())}")


def get_password(user):
    """The stored Okta password; called only when Okta asks for it."""
    if sys.platform == "darwin":
        result = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", user, "-w"],
                                capture_output=True, text=True)
        if result.returncode != 0:
            raise AwsxError("no Okta password in the Keychain; run: awsx password")
        return result.stdout.rstrip("\n")
    if sys.platform == "win32":
        password = wincred_read(wincred_target(user))
        if password is None:
            raise AwsxError("no Okta password in Credential Manager; run: awsx password")
        return password
    raise AwsxError(f"unsupported platform: {sys.platform}")


def store_password(user):
    if sys.platform == "darwin":
        say(f"Storing the Okta password for {user} in the Keychain (service: {KEYCHAIN_SERVICE}).")
        return subprocess.run(["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", user,
                               "-l", "awsx Okta password", "-w"]).returncode
    if sys.platform == "win32":
        target = wincred_target(user)
        say(f"Storing the Okta password for {user} in Credential Manager ({target}).")
        password = getpass.getpass("Okta password: ")
        if not password:
            raise AwsxError("empty password; nothing stored")
        if getpass.getpass("Retype it: ") != password:
            raise AwsxError("passwords did not match; nothing stored")
        wincred_write(target, user, password)
        say("stored.")
        return 0
    raise AwsxError(f"unsupported platform: {sys.platform}")


# ── Commands ──────────────────────────────────────────────────────────────────

class Awsx:
    """One run: paths, the config (read on first use), the Okta client and one SAML response per tile."""

    def __init__(self):
        self.dir = _path("AWSX_DIR", "~/.aws/awsx")
        self.index = os.path.join(self.dir, "accounts.tsv")
        self.creds = _path("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials")
        self._config = None
        self._client = None
        self._saml = {}

    @property
    def config(self):
        if self._config is None:
            self._config = load_config(os.path.join(self.dir, "config"))
        return self._config

    def saml(self, tile):
        """SAML response for a tile: a push only if the Okta session has ended, at most once per tile per run."""
        if tile not in self._saml:
            user, tiles = self.config
            if self._client is None:
                self._client = okta.OktaHttp(os.path.join(self.dir, "okta-cookies.txt"))
            try:
                self._saml[tile] = okta.okta_saml(self._client, tiles[tile], user, lambda: get_password(user))
            finally:
                self._client.save()
        return self._saml[tile]

    def statuses(self, rows=None):
        expires, now = credential_expiries(self.creds), time.time()
        rows = read_index(self.index) if rows is None else rows
        return [(row, seconds_left(expires.get(row.profile), now)) for row in rows]

    def set_duration(self, profile, duration):
        write_index(self.index, [r._replace(duration=duration) if r.profile == profile else r
                                 for r in read_index(self.index)])

    def login_role(self, row):
        """Fetch new credentials for one index row; False (after saying why) on failure."""
        try:
            saml = self.saml(row.tile)
            try:
                creds = okta.sts_credentials(saml, row.role_arn, row.duration)
            except okta.DurationTooLong:
                if row.duration <= FALLBACK_DURATION:
                    raise
                say(f"{row.profile}: role does not allow {row.duration}s sessions; retrying with {FALLBACK_DURATION}s")
                self.set_duration(row.profile, FALLBACK_DURATION)
                creds = okta.sts_credentials(saml, row.role_arn, FALLBACK_DURATION)
            okta.write_credentials(self.creds, row.profile, creds)
        except okta.DurationTooLong:
            say(f"{row.profile}: role refused a {FALLBACK_DURATION}s session")
            say(f"✗ {row.profile}")
            return False
        except (AwsxError, OSError) as e:
            say(f"awsx: {_error_text(e)}")
            say(f"✗ {row.profile}")
            return False
        say(f"✓ {row.profile}  valid until {hhmm(creds['Expiration'])}")
        return True

    def refresh(self, profile, force=False):
        match = [(row, left) for row, left in self.statuses() if row.profile == profile]
        if not match:
            raise AwsxError(f"unknown profile '{profile}'; run awslogin")
        row, left = match[0]
        if not force and left > MIN_LEFT:
            return True
        if row.tile not in self.config[1]:
            raise AwsxError(f"tile '{row.tile}' is no longer configured; run awslogin")
        return self.login_role(row)

    def cmd_refresh(self, args):
        force = bool(args) and args[0] == "-f"
        args = args[1:] if force else args
        if len(args) != 1:
            raise AwsxError("usage: awsx refresh [-f] <profile>")
        return 0 if self.refresh(args[0], force) else 1

    def cmd_login(self, args):
        force = bool(args) and args[0] == "-f"
        args = args[1:] if force else args
        tiles = self.config[1]
        for tile in args:
            if tile not in tiles:
                raise AwsxError(f"unknown tile '{tile}' (configured: {' '.join(tiles)})")
        rows = read_index(self.index)
        if not args:
            rows = [r for r in rows if r.tile in tiles]
        write_index(self.index, rows)

        failed = []
        for tile in args or list(tiles):
            say(f"── {tile}")
            try:
                new = tile_rows(tile, okta.account_roles(self.saml(tile)), rows)
            except (AwsxError, OSError) as e:
                say(f"awsx: {_error_text(e)}")
                failed.append(f"tile:{tile}")
                continue
            if not new:
                say(f"no AWS roles found in tile '{tile}'")
                failed.append(f"tile:{tile}")
                continue
            rows = [r for r in rows if r.tile != tile] + new
            write_index(self.index, rows)
            expires = credential_expiries(self.creds)
            for row, left in self.statuses(new):
                if not force and left > MIN_LEFT:
                    say(f"✓ {row.profile}  valid until {hhmm(expires[row.profile])}")
                elif not self.login_role(row):
                    failed.append(row.profile)

        say("")
        if failed:
            say("failed: " + " ".join(failed))
            return 1
        say("done. switch with: awsp")
        return 0

    def cmd_ls(self, args):
        statuses = self.statuses()
        if not statuses:
            raise AwsxError("no profiles yet; run awslogin")
        color = "--color" in args or enable_colors(sys.stdout)
        print("\n".join(table(statuses, color)))
        return 0

    def cmd_pick(self, args):
        query = args[0] if args else ""
        statuses = self.statuses()
        if not statuses:
            raise AwsxError("no profiles yet; run awslogin")
        if query in {row.profile for row, _ in statuses}:
            profile = query
        elif shutil.which("fzf"):
            lines = table(statuses, True)
            rc, profile = fzf_pick(lines, query)
            if rc == 1 and query:
                rc, profile = fzf_pick(lines, "")
            if rc != 0:
                profile = None
        else:
            profile = menu_pick(statuses, query)
        if not profile:
            return 1
        if not self.refresh(profile):
            return 1
        print(profile)
        return 0

    def cmd_password(self, args):
        return store_password(self.config[0])


def main(argv):
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    command, args = (argv[1], argv[2:]) if len(argv) > 1 else ("", [])
    awsx = Awsx()
    commands = {"login": awsx.cmd_login, "ls": awsx.cmd_ls, "refresh": awsx.cmd_refresh,
                "pick": awsx.cmd_pick, "password": awsx.cmd_password}
    try:
        if command in commands:
            return commands[command](args)
        say(USAGE)
        return 0 if command in ("", "-h", "--help", "help") else 1
    except AwsxError as e:
        say(f"awsx: {e}")
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv))
