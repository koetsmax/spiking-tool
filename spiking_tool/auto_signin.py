"""Makes Windows sign in by itself on a hold PC, and says when it does not.

A hold PC is woken over the network with nobody there. The game and the client need a
signed-in desktop, so Windows has to sign this user in at every start. Without that the PC
waits at the sign-in screen and the client only starts once somebody signs in by hand, for
example through Remote Desktop.

Windows does this when ``AutoAdminLogon`` is "1" in its Winlogon registry key, with the user
name there and the password stored as an LSA secret (encrypted, readable by administrators
only). That is exactly what Sysinternals Autologon sets. The client does it too:

  - an account without a password (most hold PCs): nothing is needed, the client sees that
    Windows accepts an empty password and switches automatic sign-in on by itself. Windows
    wants a ``DefaultPassword`` value to exist even when it is empty, otherwise it switches
    ``AutoAdminLogon`` off again at the next start;
  - an account with a password: the client needs it once, as ``windows_password = "..."``
    in config.toml. It checks the password with Windows first, stores it, and removes the
    line from the file again.

``review`` and ``ensure_auto_signin`` are plain Python and tested everywhere; the Windows
calls live in ``WindowsSignIn`` and are only reached on a hold PC.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

MAX_PROBLEM_LENGTH = 200
WINLOGON_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
LSA_PASSWORD_NAME = "DefaultPassword"
HOW_TO_FIX = 'add windows_password = "..." (this Windows account\'s password) to config.toml once and restart the client'


@dataclass(frozen=True)
class SignInState:
    """What the Winlogon key holds. ``password_stored`` is None when that could not be read."""

    enabled: bool = False
    user: str = ""
    domain: str = ""
    password_stored: Optional[bool] = None
    # The registry has a DefaultPassword value (possibly empty): somebody set this up before.
    registry_password: bool = False


@dataclass(frozen=True)
class SignInSetup:
    problem: str = ""
    changes: tuple[str, ...] = ()
    # True when a windows_password from config.toml was looked at (used or rejected): the
    # caller removes it from the file either way.
    password_consumed: bool = False

    @property
    def ok(self) -> bool:
        return not self.problem


def split_account(account: str) -> tuple[str, str]:
    """``PC\\user`` -> (user, domain). A bare name has no domain."""
    domain, _, user = account.rpartition("\\")
    return user.strip(), domain.strip()


def review(state: SignInState, user: str) -> str:
    """Empty when Windows signs ``user`` in by itself, otherwise what is wrong."""
    if not state.enabled:
        return "Windows does not sign in by itself, so the client cannot start after a wake"
    stored_user = split_account(state.user)[0] or state.user
    if stored_user.strip().lower() != user.strip().lower():
        return f"Windows signs in as {state.user or 'nobody'} by itself, not as {user}"
    if state.password_stored is False:
        return "automatic sign-in is switched on but has no password stored"
    return ""


def ensure_auto_signin(password: str = "", api: Any = None) -> SignInSetup:
    """Check automatic sign-in, and switch it on when ``password`` is given. Never raises."""
    try:
        api = api or WindowsSignIn()
        user, domain = api.current_user()
        if not user:
            return SignInSetup(problem="automatic sign-in could not be checked (the Windows user name is unknown)")
        state = api.read_state()
        problem = review(state, user)
        account = f"{domain}\\{user}" if domain else user
        if not password:
            if not problem:
                return SignInSetup()
            if not api.has_blank_password(user, domain):
                return SignInSetup(problem=f"{problem}; {HOW_TO_FIX}"[:MAX_PROBLEM_LENGTH])
            # The account has no password, so there is nothing to ask for.
            switched_off_again = state.registry_password and not state.enabled and review(SignInState(True, state.user, state.domain, True), user) == ""
            try:
                api.enable_without_password(user, domain)
            except Exception as error:  # pylint: disable=broad-except
                return SignInSetup(problem=f"automatic sign-in could not be switched on ({type(error).__name__}: {error})"[:MAX_PROBLEM_LENGTH])
            after = review(api.read_state(), user)
            if after:
                return SignInSetup(problem=f"switching on automatic sign-in did not stick: {after}"[:MAX_PROBLEM_LENGTH])
            changes = (f"this account has no password; Windows now signs in as {account} by itself at every start",)
            if switched_off_again:
                # It was set up like this before and Windows undid it: say so instead of
                # quietly repeating the same change at every start.
                return SignInSetup(
                    problem="Windows switched automatic sign-in off again since the last start; it is on once more, but if the PC still waits at the sign-in screen, use Sysinternals Autologon",
                    changes=changes,
                )
            return SignInSetup(changes=changes)

        # A password was given: use it even when sign-in looks right (it may have changed).
        rejected = api.check_password(user, domain, password)
        if rejected:
            text = f"the windows_password in config.toml was not accepted by Windows ({rejected}); it has been removed from the file"
            if not problem:
                # Sign-in was fine before and nothing was touched.
                logger.warning("Automatic sign-in: %s", text)
                return SignInSetup(password_consumed=True)
            return SignInSetup(problem=f"{problem}; {text}"[:MAX_PROBLEM_LENGTH], password_consumed=True)
        try:
            api.enable(user, domain, password)
        except Exception as error:  # pylint: disable=broad-except
            return SignInSetup(
                problem=f"automatic sign-in could not be switched on ({type(error).__name__}: {error}); Sysinternals Autologon can do it by hand"[:MAX_PROBLEM_LENGTH],
                password_consumed=True,
            )
        after = review(api.read_state(), user)
        if after:
            return SignInSetup(problem=f"switching on automatic sign-in did not stick: {after}"[:MAX_PROBLEM_LENGTH], password_consumed=True)
        return SignInSetup(changes=(f"Windows now signs in as {account} by itself at every start",), password_consumed=True)
    except Exception as error:  # pylint: disable=broad-except
        return SignInSetup(
            problem=f"automatic sign-in could not be checked ({type(error).__name__}: {error})"[:MAX_PROBLEM_LENGTH],
            password_consumed=bool(password),
        )


class WindowsSignIn:
    """The Windows side: the Winlogon registry key, the LSA secret and a password check."""

    _LOGON_INTERACTIVE = 2
    _LOGON_PROVIDER_DEFAULT = 0
    _POLICY_GET_PRIVATE_INFORMATION = 0x00000004
    _POLICY_CREATE_SECRET = 0x00000020
    _STATUS_OBJECT_NAME_NOT_FOUND = 0xC0000034

    # ------------------------------------------------------------------ who

    def current_user(self) -> tuple[str, str]:
        try:
            import win32api
            import win32con

            user, domain = split_account(win32api.GetUserNameEx(win32con.NameSamCompatible))
            if user:
                return user, domain
        except Exception:  # pylint: disable=broad-except
            pass
        return os.environ.get("USERNAME", ""), os.environ.get("USERDOMAIN", "")

    # ------------------------------------------------------------- registry

    def _open_key(self, write: bool = False):
        import winreg

        access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        if write:
            access |= winreg.KEY_SET_VALUE
        return winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINLOGON_KEY, 0, access)

    def read_state(self) -> SignInState:
        import winreg

        def value(key, name: str) -> Optional[str]:
            try:
                return str(winreg.QueryValueEx(key, name)[0])
            except FileNotFoundError:
                return None

        with self._open_key() as key:
            enabled = (value(key, "AutoAdminLogon") or "").strip() == "1"
            user = value(key, "DefaultUserName") or ""
            domain = value(key, "DefaultDomainName") or ""
            plain_password = value(key, "DefaultPassword")
        password_stored: Optional[bool]
        if plain_password is not None:
            # Present, even when empty: that is how an account without a password is set up.
            password_stored = True
        else:
            try:
                password_stored = self._lsa_secret_exists()
            except Exception as error:  # pylint: disable=broad-except
                logger.debug("Could not look for the stored sign-in password: %s", error)
                password_stored = None
        return SignInState(enabled=enabled, user=user, domain=domain, password_stored=password_stored, registry_password=plain_password is not None)

    def _write_registry(self, user: str, domain: str, *, empty_password: bool = False) -> None:
        import winreg

        with self._open_key(write=True) as key:
            winreg.SetValueEx(key, "DefaultUserName", 0, winreg.REG_SZ, user)
            winreg.SetValueEx(key, "DefaultDomainName", 0, winreg.REG_SZ, domain)
            # A count would switch automatic sign-in off again after that many starts.
            stale = ["AutoLogonCount"]
            if empty_password:
                # Without any DefaultPassword value Windows sets AutoAdminLogon back to 0.
                winreg.SetValueEx(key, "DefaultPassword", 0, winreg.REG_SZ, "")
            else:
                # A plain-text password here would win over the stored secret.
                stale.append("DefaultPassword")
            for name in stale:
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
            winreg.SetValueEx(key, "AutoAdminLogon", 0, winreg.REG_SZ, "1")

    # ------------------------------------------------------- password check

    _ERROR_ACCOUNT_RESTRICTION = 1327

    def has_blank_password(self, user: str, domain: str) -> bool:
        """True when this account has no password.

        Windows then either accepts the empty password, or answers "account restriction"
        (1327): right password, but empty ones are only allowed at the PC itself. An account
        that does have a password answers "wrong password" (1326).
        """
        return self._try_logon(user, domain, "") in (0, self._ERROR_ACCOUNT_RESTRICTION)

    def check_password(self, user: str, domain: str, password: str) -> str:
        """Empty when Windows accepts the password for a sign-in at the PC, otherwise why not."""
        import ctypes

        code = self._try_logon(user, domain, password)
        if code == 0:
            return ""
        return f"error {code}: {ctypes.FormatError(code).strip()}"

    def _try_logon(self, user: str, domain: str, password: str) -> int:
        """Ask Windows whether this password signs the user in: 0, or the Windows error code."""
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32.LogonUserW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.LogonUserW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        token = wintypes.HANDLE()
        if advapi32.LogonUserW(user, domain or ".", password, self._LOGON_INTERACTIVE, self._LOGON_PROVIDER_DEFAULT, ctypes.byref(token)):
            kernel32.CloseHandle(token)
            return 0
        return ctypes.get_last_error() or -1

    # ------------------------------------------------------------ LSA secret

    def _lsa(self):
        import ctypes
        from ctypes import wintypes

        class LsaString(ctypes.Structure):
            _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]

        class LsaObjectAttributes(ctypes.Structure):
            _fields_ = [
                ("Length", wintypes.ULONG),
                ("RootDirectory", wintypes.HANDLE),
                ("ObjectName", ctypes.c_void_p),
                ("Attributes", wintypes.ULONG),
                ("SecurityDescriptor", ctypes.c_void_p),
                ("SecurityQualityOfService", ctypes.c_void_p),
            ]

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.LsaOpenPolicy.argtypes = [ctypes.c_void_p, ctypes.POINTER(LsaObjectAttributes), wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.LsaOpenPolicy.restype = wintypes.LONG
        advapi32.LsaStorePrivateData.argtypes = [wintypes.HANDLE, ctypes.POINTER(LsaString), ctypes.POINTER(LsaString)]
        advapi32.LsaStorePrivateData.restype = wintypes.LONG
        advapi32.LsaRetrievePrivateData.argtypes = [wintypes.HANDLE, ctypes.POINTER(LsaString), ctypes.POINTER(ctypes.POINTER(LsaString))]
        advapi32.LsaRetrievePrivateData.restype = wintypes.LONG
        advapi32.LsaFreeMemory.argtypes = [ctypes.c_void_p]
        advapi32.LsaFreeMemory.restype = wintypes.LONG
        advapi32.LsaClose.argtypes = [wintypes.HANDLE]
        advapi32.LsaClose.restype = wintypes.LONG
        advapi32.LsaNtStatusToWinError.argtypes = [wintypes.LONG]
        advapi32.LsaNtStatusToWinError.restype = wintypes.ULONG
        return ctypes, advapi32, LsaString, LsaObjectAttributes

    @staticmethod
    def _lsa_string(ctypes, LsaString, text: str):
        """An LSA_UNICODE_STRING for ``text``; the buffer is returned too so it stays alive."""
        buffer = ctypes.create_unicode_buffer(text)
        size = len(text.encode("utf-16-le"))
        return LsaString(size, size + 2, ctypes.cast(buffer, ctypes.c_void_p)), buffer

    def _lsa_call(self, access: int, action):
        ctypes, advapi32, LsaString, LsaObjectAttributes = self._lsa()
        from ctypes import wintypes

        attributes = LsaObjectAttributes()
        attributes.Length = ctypes.sizeof(LsaObjectAttributes)
        policy = wintypes.HANDLE()
        status = advapi32.LsaOpenPolicy(None, ctypes.byref(attributes), access, ctypes.byref(policy))
        if status != 0:
            raise OSError(f"LsaOpenPolicy failed (Windows error {advapi32.LsaNtStatusToWinError(status)})")
        try:
            name, name_buffer = self._lsa_string(ctypes, LsaString, LSA_PASSWORD_NAME)
            return action(ctypes, advapi32, LsaString, policy, name, name_buffer)
        finally:
            advapi32.LsaClose(policy)

    def _read_secret(self) -> Optional[str]:
        """The stored password, or None when there is none."""

        def action(ctypes, advapi32, LsaString, policy, name, _name_buffer):
            data = ctypes.POINTER(LsaString)()
            status = advapi32.LsaRetrievePrivateData(policy, ctypes.byref(name), ctypes.byref(data))
            if (status & 0xFFFFFFFF) == self._STATUS_OBJECT_NAME_NOT_FOUND or (status == 0 and not data):
                return None
            if status != 0:
                raise OSError(f"LsaRetrievePrivateData failed (Windows error {advapi32.LsaNtStatusToWinError(status)})")
            try:
                if not data.contents.Buffer or not data.contents.Length:
                    return ""
                return ctypes.wstring_at(data.contents.Buffer, data.contents.Length // 2)
            finally:
                advapi32.LsaFreeMemory(data)

        return self._lsa_call(self._POLICY_GET_PRIVATE_INFORMATION, action)

    def _lsa_secret_exists(self) -> bool:
        return bool(self._read_secret())

    def _store_secret(self, password: str) -> None:
        def action(ctypes, advapi32, LsaString, policy, name, _name_buffer):
            secret, secret_buffer = self._lsa_string(ctypes, LsaString, password)
            status = advapi32.LsaStorePrivateData(policy, ctypes.byref(name), ctypes.byref(secret))
            del secret_buffer
            if status != 0:
                raise OSError(f"LsaStorePrivateData failed (Windows error {advapi32.LsaNtStatusToWinError(status)})")

        self._lsa_call(self._POLICY_CREATE_SECRET, action)

    # ---------------------------------------------------------------- enable

    def enable(self, user: str, domain: str, password: str) -> None:
        """Store the password and switch automatic sign-in on. Raises when a step fails."""
        self._store_secret(password)
        # Read it back before Windows is told to use it: a sign-in that fails at the next
        # start would leave the PC stuck at the sign-in screen.
        if self._read_secret() != password:
            raise OSError("the stored sign-in password does not read back correctly")
        self._write_registry(user, domain)

    def enable_without_password(self, user: str, domain: str) -> None:
        """Switch automatic sign-in on for an account that has no password."""
        self._write_registry(user, domain, empty_password=True)
