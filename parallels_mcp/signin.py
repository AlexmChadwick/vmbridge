"""Sign in at the guest's login or lock screen with the stored password.

The agent asks for a sign-in; the password goes straight from the private file to
the VM's virtual keyboard. It is never returned, logged, or put on a command
line. Before typing, the screen must be shown to be a login or lock screen —
by the guest itself where Parallels Tools can tell us, and always by finding a
password field on screen — so a password is never typed into an ordinary app.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Literal

from . import secrets
from .computer import ComputerService
from .guest import ISOLATED_MESSAGE, ISOLATION_UNVERIFIED_MESSAGE, GuestService, isolation_before_tools_hint_for
from .keys import untypeable_chars

ScreenState = Literal["unlocked", "locked", "greeter", "unknown"]

# Whole words only: "pin" must not match "typing" or "shopping".
PASSWORD_PROMPT = re.compile(r"\b(password|passcode|pin|passwort|kennwort|mot de passe|contraseña|senha|wachtwoord)\b", re.IGNORECASE)

MACOS_STATE = r"""
owner=$(stat -f '%Su' /dev/console 2>/dev/null)
if [ -z "$owner" ] || [ "$owner" = "root" ] || [ "$owner" = "_mbsetupuser" ]; then echo greeter; exit 0; fi
if ioreg -n Root -d1 -a 2>/dev/null | grep -A1 CGSSessionScreenIsLocked | grep -q '<true/>'; then echo locked; else echo unlocked; fi
"""

WINDOWS_STATE = (
    "$u = (Get-CimInstance Win32_ComputerSystem).UserName; "
    "$ui = Get-Process LogonUI -ErrorAction SilentlyContinue; "
    "if (-not $u) { 'greeter' } elseif ($ui) { 'locked' } else { 'unlocked' }"
)


class SignInError(RuntimeError):
    """Sign-in could not be attempted."""


class SignInService:
    def __init__(self, computer: ComputerService, guest: GuestService) -> None:
        self._computer = computer
        self._guest = guest

    async def state(self, uuid: str, family: str) -> ScreenState:
        """What the guest itself says about its login state ("unknown" without Tools)."""

        try:
            if family == "linux":
                session = await self._guest.session(uuid, fresh=True)
                if session is None:
                    return "unknown"
                if not session.signed_in:
                    return "greeter"
                return "locked" if session.locked else "unlocked"
            if family == "windows":
                result = await self._guest.run_shell(uuid, WINDOWS_STATE, admin=True, timeout=20)
            elif family == "macos":
                result = await self._guest.execute(uuid, ["/bin/sh", "-c", MACOS_STATE], admin=True, timeout=20)
            else:
                return "unknown"
        except Exception as exc:
            # These two are the answer. Swallowing them made vm_sign_in say Tools was missing.
            if str(exc) in {ISOLATED_MESSAGE, ISOLATION_UNVERIFIED_MESSAGE}:
                raise
            return "unknown"
        value = result.stdout.strip().splitlines()[-1] if result.ok and result.stdout.strip() else ""
        return value if value in {"unlocked", "locked", "greeter"} else "unknown"  # type: ignore[return-value]

    async def _isolation_ahead(self, uuid: str) -> str | None:
        """Isolation text when it outranks the Tools-missing sign-in hint.

        Test guests often have no status(). Those keep the Tools-missing wording.
        """

        vms = getattr(self._guest, "vms", None)
        if not callable(getattr(vms, "status", None)):
            return None
        return await isolation_before_tools_hint_for(vms, uuid)

    async def _password_prompt_visible(self, uuid: str) -> bool:
        from .ocr import OcrUnavailableError, recognize_text

        shot = await self._computer.screenshot(uuid, max_size=(10000, 10000))
        try:
            lines = await recognize_text(shot.data, accurate=True)
        except OcrUnavailableError:
            return False
        # OCR confuses look-alike digits in light placeholder text ("Pa55word").
        text = " ".join(line.text for line in lines).translate(str.maketrans("50134", "solea"))
        return bool(PASSWORD_PROMPT.search(text))

    async def sign_in(self, uuid: str, *, submit: bool = True, confirmed_login_screen: bool = False) -> dict[str, Any]:
        stored = await secrets.get_password(uuid)
        if stored is None:
            raise SignInError(
                "No sign-in password is stored for this VM. Ask the user to save one in "
                "VMBridge › VM › Sign-in password, or to run: "
                f"vmbridge password set {uuid}"
            )
        user, password = stored
        if untypeable_chars(password):
            raise SignInError(
                "The stored password contains characters that cannot be typed on the VM's "
                "US keyboard layout, so it cannot be entered at a login screen."
            )
        family = await self._guest.vms.os_family(uuid)
        before = await self.state(uuid, family)
        if before == "unknown" and not confirmed_login_screen:
            # First-call-after-start transient retry: guest might be just finishing startup
            await asyncio.sleep(1.0)
            before = await self.state(uuid, family)
        if before == "unlocked":
            return {"user": user or None, "submitted": False, "signed_in": True, "message": "Already signed in and unlocked; nothing was typed."}
        if before == "unknown" and not confirmed_login_screen:
            ahead = await self._isolation_ahead(uuid)
            if ahead is not None:
                raise RuntimeError(ahead)
            raise SignInError(
                "The guest cannot report whether it is at a login or lock screen (Parallels Tools missing or not "
                "answering), so nothing was typed. Take a screenshot; if it shows the login or lock screen with the "
                "password field ready, call vm_sign_in again with confirmed_login_screen=true."
            )

        if family == "linux" and before == "greeter":
            # After a resume GDM can be asleep and drop the first keys. A harmless Shift
            # press wakes it before anything is read or typed. (A lock screen gets a click below.)
            await self._computer.press(uuid, ["shift"])
            await asyncio.sleep(0.9)
        if family == "linux" and before == "locked":
            # GNOME's lock-screen curtain ignores synthetic keys but lifts on a click.
            geometry = await self._computer.geometry(uuid)
            await self._computer.click(uuid, geometry.screen_width // 2, int(geometry.screen_height * 0.93))
            await asyncio.sleep(1.2)
        elif family == "windows" and before in {"locked", "greeter"}:
            await self._computer.press(uuid, ["ctrl"])  # lifts the lock-screen curtain; harmless in the field
            await asyncio.sleep(1.2)
        visible = await self._password_prompt_visible(uuid)
        if not visible and family == "linux" and before == "greeter":
            # GDM's user list: Return opens the highlighted user's password prompt.
            await self._computer.press(uuid, ["Return"])
            await asyncio.sleep(1.2)
            visible = await self._password_prompt_visible(uuid)
        if not visible:
            # Wake or reset the greeter and retry once if greeter was not ready or asleep
            if family == "linux" and before == "greeter":
                await self._computer.press(uuid, ["Escape"])
                await asyncio.sleep(0.8)
                await self._computer.press(uuid, ["Return"])
                await asyncio.sleep(0.8)
                visible = await self._password_prompt_visible(uuid)
        if not visible:
            raise SignInError(
                "No password prompt is visible, so nothing was typed (no authentication attempt happened). "
                "Take a screenshot: the user may need to be picked first (click their name)."
            )

        await self._computer.type_keys(uuid, password, delay_ms=18)
        if submit:
            await self._computer.press(uuid, ["Return"])
        await self._computer.wait_until_settled(uuid, timeout_s=4.0)

        signed_in: bool | None = None
        if before != "unknown":
            for _ in range(10):
                now = await self.state(uuid, family)
                if now == "unlocked":
                    signed_in = True
                    break
                await asyncio.sleep(1.0)
            else:
                signed_in = False
        return {
            "user": user or None,
            "submitted": submit,
            "signed_in": signed_in,
            "message": (
                "Signed in." if signed_in else
                "Password typed. Take a screenshot to confirm the desktop appeared." if signed_in is None else
                "Password typed, but the guest still shows its login or lock screen (the password was rejected or did not unlock). "
                "The stored password may be wrong; take a screenshot."
            ),
        }
