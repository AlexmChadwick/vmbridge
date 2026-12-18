import io
import json
import unittest
from unittest import mock

from parallels_mcp.native import worker
from parallels_mcp.native.sdk import RECONNECTABLE, SdkError

UUID = "{aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee}"


class FakeSdk:
    """Fails once with a dropped display link on the ``fail_at``-th input event."""

    library_path = "/fake/libprl_sdk.dylib"

    def __init__(self, fail_at: int | None = None, number: int = next(iter(RECONNECTABLE))) -> None:
        self.fail_at = fail_at
        self.number = number
        self.keys: list[tuple[int, bool]] = []
        self.mouse: list[tuple[int, int, int]] = []
        self.mouse_modes: list[str] = []
        self.forgotten: list[str] = []
        self.calls = 0
        self.captured: list[tuple[str, int]] = []
        self.resolutions: list[tuple[int, int]] = []
        self.queries: list[str] = []

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass

    def forget(self, uuid: str) -> None:
        self.forgotten.append(uuid)

    def _maybe_fail(self) -> None:
        self.calls += 1
        if self.fail_at is not None and self.calls == self.fail_at:
            self.fail_at = None
            raise SdkError("PrlDevDisplay_SendKey", -self.number)

    def key(self, uuid: str, code: int, pressed: bool) -> None:
        self._maybe_fail()
        self.keys.append((code, pressed))

    def mouse_absolute(self, uuid: str, x: int, y: int, buttons: int, scroll_y: int, scroll_x: int) -> None:
        self._maybe_fail()
        self.mouse.append((x, y, buttons))

    def mouse_relative(self, uuid: str, dx: int, dy: int, buttons: int, scroll_y: int, scroll_x: int) -> None:
        self.mouse_modes.append("relative")
        self.mouse.append((dx, dy, buttons))

    def mouse_event(self, uuid: str, x: int, y: int, buttons: int, *, absolute: bool = True, scroll_y_120: int = 0, scroll_x_120: int = 0) -> None:
        self.mouse_modes.append("event")
        self.mouse.append((x, y, buttons))

    def capture(self, uuid: str, *, image_format: str = "png", quality: int = -1, region=None, scale_to=None) -> bytes:
        self.captured.append((image_format, quality))
        return b"\x89PNG"

    def display_info(self, uuid: str) -> dict:
        self.queries.append("display_info")
        return {"width": 10, "height": 10}

    def screen_size(self, uuid: str) -> dict:
        self.queries.append("screen_size")
        return {"width": 10, "height": 10}

    def tools_state(self, uuid: str) -> str:
        self.queries.append("tools_state")
        return "installed"

    def set_resolution(self, uuid: str, width: int, height: int) -> None:
        self.resolutions.append((width, height))


def run(sdk: FakeSdk, *requests: dict) -> list[dict]:
    inp = io.BytesIO(b"".join(json.dumps(r).encode() + b"\n" for r in requests))
    out = io.BytesIO()
    with mock.patch.object(worker, "Sdk", return_value=sdk):
        worker.serve(inp, out)
    replies: list[dict] = []
    raw = out.getvalue()
    offset = 0
    while offset < len(raw):
        end = raw.find(b"\n", offset)
        if end < 0:
            break
        line = raw[offset:end]
        offset = end + 1
        if not line.strip():
            continue
        reply = json.loads(line)
        replies.append(reply)
        offset += int(reply.get("blob", 0))
    return replies


class ReconnectTests(unittest.TestCase):
    def test_a_dropped_link_resumes_keys_at_the_failed_event(self) -> None:
        sdk = FakeSdk(fail_at=3)
        events = [[38, True, 0], [38, False, 0], [56, True, 0], [56, False, 0]]
        (reply,) = run(sdk, {"id": 1, "op": "keys", "args": {"uuid": UUID, "events": events}})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["result"], {"sent": 4})
        # Every event exactly once: nothing before the failure is typed twice.
        self.assertEqual(sdk.keys, [(38, True), (38, False), (56, True), (56, False)])
        self.assertEqual(sdk.forgotten, [UUID])

    def test_a_dropped_link_resumes_mouse_events_without_double_clicking(self) -> None:
        sdk = FakeSdk(fail_at=2)
        events = [{"x": 10, "y": 20, "buttons": 0}, {"x": 10, "y": 20, "buttons": 1}, {"x": 10, "y": 20, "buttons": 0}]
        (reply,) = run(sdk, {"id": 7, "op": "mouse", "args": {"uuid": UUID, "events": events}})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(sdk.mouse, [(10, 20, 0), (10, 20, 1), (10, 20, 0)])

    def test_a_second_failure_is_reported(self) -> None:
        class TwiceFailing(FakeSdk):
            def key(self, uuid: str, code: int, pressed: bool) -> None:
                raise SdkError("PrlDevDisplay_SendKey", -self.number)

        sdk = TwiceFailing()
        (reply,) = run(sdk, {"id": 2, "op": "keys", "args": {"uuid": UUID, "events": [[38, True, 0]]}})
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["type"], "sdk")
        self.assertEqual(sdk.forgotten, [UUID])

    def test_errors_that_are_not_a_dropped_link_are_not_retried(self) -> None:
        sdk = FakeSdk(fail_at=1, number=-999999)
        (reply,) = run(sdk, {"id": 3, "op": "keys", "args": {"uuid": UUID, "events": [[38, True, 0], [38, False, 0]]}})
        self.assertFalse(reply["ok"])
        self.assertEqual(sdk.keys, [])
        self.assertEqual(sdk.forgotten, [])

    def test_unknown_ops_are_invalid_and_the_worker_keeps_serving(self) -> None:
        sdk = FakeSdk()
        bad, good = run(sdk, {"id": 1, "op": "nope", "args": {}}, {"id": 2, "op": "ping", "args": {}})
        self.assertEqual((bad["ok"], bad["error"]["type"]), (False, "invalid"))
        self.assertTrue(good["ok"])
        self.assertEqual(good["result"]["library"], "/fake/libprl_sdk.dylib")

    def test_capture_display_and_resolution_ops_return_payloads(self) -> None:
        sdk = FakeSdk()
        replies = run(
            sdk,
            {"id": 1, "op": "capture", "args": {"uuid": UUID, "format": "jpeg", "quality": 1}},
            {"id": 2, "op": "display_info", "args": {"uuid": UUID}},
            {"id": 3, "op": "screen_size", "args": {"uuid": UUID}},
            {"id": 4, "op": "tools_state", "args": {"uuid": UUID}},
            {"id": 5, "op": "set_resolution", "args": {"uuid": UUID, "width": 1280, "height": 720}},
        )
        self.assertEqual(replies[0]["blob"], 4)
        self.assertEqual(sdk.captured[0], ("jpeg", 1))
        self.assertEqual(replies[1]["result"]["width"], 10)
        self.assertEqual(replies[2]["result"]["height"], 10)
        self.assertEqual(replies[3]["result"], "installed")
        self.assertEqual(sdk.queries, ["display_info", "screen_size", "tools_state"])
        self.assertEqual(replies[4]["result"], None)
        self.assertEqual(sdk.resolutions[-1], (1280, 720))

    def test_mouse_relative_and_event_modes_are_supported(self) -> None:
        sdk = FakeSdk()
        (reply,) = run(
            sdk,
            {
                "id": 1,
                "op": "mouse",
                "args": {
                    "uuid": UUID,
                    "events": [
                        {"mode": "relative", "dx": 3, "dy": -1, "buttons": 0},
                        {"mode": "event", "x": 5, "y": 6, "buttons": ["left"], "absolute": True},
                    ],
                },
            },
        )
        self.assertTrue(reply["ok"])
        self.assertEqual(sdk.mouse_modes, ["relative", "event"])

    def test_an_unknown_mouse_button_is_invalid(self) -> None:
        sdk = FakeSdk()
        (reply,) = run(
            sdk,
            {"id": 1, "op": "mouse", "args": {"uuid": UUID, "events": [{"mode": "absolute", "x": 1, "y": 2, "buttons": ["nope"]}]}},
        )
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["type"], "invalid")


if __name__ == "__main__":
    unittest.main()
