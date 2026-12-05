"""``steamgui_automation`` 的单元测试。

``SteamAutomation`` 通过 ``uiautomation`` 操作真实的 Steam 聊天窗口，所有 UI 调用都
必须被 mock。这里不会真正构造 ``SteamAutomation``（其 ``__init__`` 会去查找窗口），
而是用 ``__new__`` 创建实例后手动注入属性。

几个装饰器/依赖的注意事项：

- ``_preserve_focus_decorator`` 会在运行时调用 ``auto.GetForegroundWindow()``、
  ``is_window_handler_exist()`` 和 ``set_active_window()``，因此必须 patch 模块级
  ``auto`` 以及 ``steamgui_automation`` 中导入的这两个函数。
- ``ClipboardScope._preserve_clipboard_decorator`` 定义在 ``windows_utils`` 中，其
  ``wrapper`` 在**运行时**通过 ``windows_utils`` 的模块全局名查找 ``ClipboardScope``，
  所以必须 ``patch("windows_utils.ClipboardScope")`` 才能避免真实剪贴板操作。
- 当前版本通过 ``auto.GetRootControl().GetChildren()`` 遍历顶层窗口，同时校验标题与
  进程名，因此查找窗口的用例需要 mock 顶层窗口列表和 ``get_process_name``。
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, call, patch

import pytest

import steamgui_automation
from steamgui_automation import SteamAutomation


@pytest.fixture(autouse=True)
def never_touch_real_ui():
    """兜底保护：任何用例都不会碰到真实 ``uiautomation``。"""
    with patch("steamgui_automation.auto"):
        yield


@pytest.fixture
def automation() -> SteamAutomation:
    """未执行 ``__init__`` 的 SteamAutomation，所有属性手动注入。"""
    instance = SteamAutomation.__new__(SteamAutomation)
    instance.window_title_substring = "蠢人帮"
    instance.last_steam_chat_window_control = None
    instance.last_send_button_control = None
    instance.last_send_monotonic_time = 0.0
    instance.last_send_system_time = 0.0
    return instance


@pytest.fixture
def activate_window(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """替换 ``steamgui_automation.set_active_window``，默认激活成功。"""
    activate = MagicMock(return_value=True)
    monkeypatch.setattr(steamgui_automation, "set_active_window", activate)
    return activate


def _make_top_level_window(auto, name="蠢人帮 - Steam 聊天", pid=4242, control_type=None, element=None):
    """构造 ``auto.GetRootControl().GetChildren()`` 返回的顶层窗口 mock。"""
    win = MagicMock(name=f"top_level_{pid}")
    win.ControlType = auto.ControlType.WindowControl if control_type is None else control_type
    win.Name = name
    win.ProcessId = pid
    win.Element = object() if element is None else element
    return win


def _make_send_button_and_input() -> tuple[MagicMock, MagicMock]:
    """构造“发送按钮 + 其上一个兄弟控件（输入框）”的控件对。"""
    button = MagicMock(name="send_button")
    button.Exists.return_value = True
    button.Name = "发送"
    input_field = MagicMock(name="input_field")
    input_field.Exists.return_value = True
    button.GetPreviousSiblingControl.return_value = input_field
    return button, input_field


class TestInit:
    def test_init_sets_fields_and_verifies_window(self):
        with patch.object(SteamAutomation, "verify_steam_chat_window") as verify:
            instance = SteamAutomation("蠢人帮")

        assert instance.window_title_substring == "蠢人帮"
        assert instance.last_steam_chat_window_control is None
        assert instance.last_send_button_control is None
        verify.assert_called_once_with()

    def test_init_propagates_verify_failure(self):
        with (
            patch.object(SteamAutomation, "verify_steam_chat_window", side_effect=Exception("找不到窗口")),
            pytest.raises(Exception, match="找不到窗口"),
        ):
            SteamAutomation("蠢人帮")


class TestSetKeyboardFocus:
    """``_set_keyboard_focus`` 的各个分支。"""

    def test_already_focused(self):
        control = MagicMock(name="control")
        control.HasKeyboardFocus = True

        assert SteamAutomation._set_keyboard_focus(control) is True
        control.SetFocus.assert_not_called()

    def test_focus_gained_after_setfocus(self):
        control = MagicMock(name="control")
        control.HasKeyboardFocus = False
        control.SetFocus.side_effect = lambda: setattr(control, "HasKeyboardFocus", True)

        assert SteamAutomation._set_keyboard_focus(control) is True
        control.SetFocus.assert_called_once_with()
        control.Click.assert_not_called()

    def test_falls_back_to_click_when_still_unfocused(self):
        control = MagicMock(name="control")
        control.HasKeyboardFocus = False
        control.NativeWindowHandle = 555

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.return_value = 555
            auto.GetCursorPos.return_value = (10, 20)
            result = SteamAutomation._set_keyboard_focus(control)

        assert result is False
        control.SetFocus.assert_called_once_with()
        control.Click.assert_called_once_with(simulateMove=False)
        auto.SetCursorPos.assert_called_once_with(10, 20)

    def test_gains_focus_after_click(self):
        control = MagicMock(name="control")
        control.HasKeyboardFocus = False
        control.NativeWindowHandle = 555
        control.Click.side_effect = lambda **kwargs: setattr(control, "HasKeyboardFocus", True)

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.return_value = 555
            auto.GetCursorPos.return_value = (10, 20)
            result = SteamAutomation._set_keyboard_focus(control)

        assert result is True
        control.Click.assert_called_once_with(simulateMove=False)

    def test_abandons_click_when_target_window_not_foreground(self):
        control = MagicMock(name="control")
        control.HasKeyboardFocus = False
        control.NativeWindowHandle = 555

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.return_value = 999
            result = SteamAutomation._set_keyboard_focus(control)

        assert result is False
        control.SetFocus.assert_called_once_with()
        control.Click.assert_not_called()
        auto.SetCursorPos.assert_not_called()


class TestClickControlSeamlessly:
    def test_restores_cursor_position(self):
        control = MagicMock(name="control")

        with patch("steamgui_automation.auto") as auto:
            auto.GetCursorPos.return_value = (100, 200)
            SteamAutomation._click_control_seamlessly(control)

        control.Click.assert_called_once_with(simulateMove=False)
        auto.SetCursorPos.assert_called_once_with(100, 200)


class TestPreserveFocusDecorator:
    """发送消息前后自动还原前台窗口与键盘焦点。"""

    @pytest.fixture
    def focus_stubs(self, monkeypatch: pytest.MonkeyPatch):
        activate = MagicMock()
        exists = MagicMock(return_value=True)
        monkeypatch.setattr(steamgui_automation, "set_active_window", activate)
        monkeypatch.setattr(steamgui_automation, "is_window_handler_exist", exists)
        return activate

    @staticmethod
    def _focused_control() -> MagicMock:
        focused = MagicMock(name="focused")
        focused.Exists.return_value = True
        return focused

    def test_restores_focus_when_foreground_changed(self, focus_stubs):
        focused = self._focused_control()

        @SteamAutomation._preserve_focus_decorator
        def do_work(value):
            return value * 2

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.side_effect = [111, 222]
            auto.GetFocusedControl.return_value = focused

            assert do_work(21) == 42

        focus_stubs.assert_called_once_with(111)
        focused.Exists.assert_called_once_with(0, 0)
        focused.SetFocus.assert_called_once_with()

    def test_does_not_restore_when_foreground_unchanged(self, focus_stubs):
        focused = self._focused_control()

        @SteamAutomation._preserve_focus_decorator
        def do_work():
            return "ok"

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.return_value = 111
            auto.GetFocusedControl.return_value = focused

            assert do_work() == "ok"

        focus_stubs.assert_not_called()
        focused.Exists.assert_not_called()
        focused.SetFocus.assert_not_called()

    def test_skips_capture_when_original_handle_invalid(self, focus_stubs):
        @SteamAutomation._preserve_focus_decorator
        def do_work():
            return "ok"

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.return_value = 0

            assert do_work() == "ok"

        auto.GetFocusedControl.assert_not_called()
        focus_stubs.assert_not_called()

    def test_skips_restore_when_original_window_gone(self, focus_stubs, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(steamgui_automation, "is_window_handler_exist", MagicMock(return_value=False))
        focused = self._focused_control()

        @SteamAutomation._preserve_focus_decorator
        def do_work():
            return "ok"

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.side_effect = [111, 222]
            auto.GetFocusedControl.return_value = focused

            assert do_work() == "ok"

        focus_stubs.assert_not_called()
        focused.SetFocus.assert_not_called()

    def test_skips_setfocus_when_focused_control_gone(self, focus_stubs):
        focused = self._focused_control()
        focused.Exists.return_value = False

        @SteamAutomation._preserve_focus_decorator
        def do_work():
            return "ok"

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.side_effect = [111, 222]
            auto.GetFocusedControl.return_value = focused

            assert do_work() == "ok"

        focus_stubs.assert_called_once_with(111)
        focused.Exists.assert_called_once_with(0, 0)
        focused.SetFocus.assert_not_called()

    def test_restore_errors_are_suppressed(self, focus_stubs):
        focus_stubs.side_effect = OSError("无法激活原窗口")
        focused = self._focused_control()

        @SteamAutomation._preserve_focus_decorator
        def do_work():
            return "ok"

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.side_effect = [111, 222]
            auto.GetFocusedControl.return_value = focused

            assert do_work() == "ok"

        focused.SetFocus.assert_not_called()

    def test_setfocus_failure_is_suppressed(self, focus_stubs):
        focused = self._focused_control()
        focused.SetFocus.side_effect = OSError("无法设置焦点")

        @SteamAutomation._preserve_focus_decorator
        def do_work():
            return "ok"

        with patch("steamgui_automation.auto") as auto:
            auto.GetForegroundWindow.side_effect = [111, 222]
            auto.GetFocusedControl.return_value = focused

            assert do_work() == "ok"

        focus_stubs.assert_called_once_with(111)


class TestFindSteamChatWindow:
    """聊天窗口查找与缓存。"""

    def test_uses_valid_cache(self, automation: SteamAutomation):
        cached = MagicMock(name="cached")
        cached.Exists.return_value = True
        cached.Name = "蠢人帮 - Steam 聊天"
        automation.last_steam_chat_window_control = cached

        with patch("steamgui_automation.auto") as auto:
            result = automation.find_steam_chat_window()

        assert result is cached
        cached.Exists.assert_called_once_with(0, 0)
        auto.GetRootControl.assert_not_called()

    def test_searches_when_cache_is_none(self, automation: SteamAutomation):
        found = MagicMock(name="found")
        found.Exists.return_value = True

        with patch("steamgui_automation.auto") as auto:
            win = _make_top_level_window(auto)
            auto.GetRootControl.return_value.GetChildren.return_value = [win]
            auto.WindowControl.return_value = found

            with patch("steamgui_automation.get_process_name", return_value="steam.exe"):
                result = automation.find_steam_chat_window()

        assert result is found
        auto.WindowControl.assert_called_once_with(element=win.Element)
        found.Exists.assert_called_once_with(0, 0)
        assert automation.last_steam_chat_window_control is found
        assert automation.last_send_button_control is None

    def test_filters_non_window_wrong_title_and_non_steam_processes(self, automation: SteamAutomation):
        found = MagicMock(name="found")
        found.Exists.return_value = True

        with patch("steamgui_automation.auto") as auto:
            pane = _make_top_level_window(auto, control_type=auto.ControlType.PaneControl)
            other_title = _make_top_level_window(auto, name="别的窗口", pid=1)
            browser = _make_top_level_window(auto, name="蠢人帮 - Chromium", pid=2)
            helper = _make_top_level_window(auto, name="蠢人帮 - Steam 聊天", pid=3)
            auto.GetRootControl.return_value.GetChildren.return_value = [pane, other_title, browser, helper]
            auto.WindowControl.return_value = found

            with patch(
                "steamgui_automation.get_process_name",
                side_effect=lambda pid: {2: "chrome.exe", 3: "steamwebhelper.exe"}[pid],
            ):
                result = automation.find_steam_chat_window()

        assert result is found
        auto.WindowControl.assert_called_once_with(element=helper.Element)

    def test_process_name_match_is_case_insensitive(self, automation: SteamAutomation):
        found = MagicMock(name="found")
        found.Exists.return_value = True

        with patch("steamgui_automation.auto") as auto:
            win = _make_top_level_window(auto)
            auto.GetRootControl.return_value.GetChildren.return_value = [win]
            auto.WindowControl.return_value = found

            with patch("steamgui_automation.get_process_name", return_value="Steam.exe"):
                assert automation.find_steam_chat_window() is found

    def test_skips_window_with_unknown_process_name(self, automation: SteamAutomation):
        with patch("steamgui_automation.auto") as auto:
            win = _make_top_level_window(auto)
            auto.GetRootControl.return_value.GetChildren.return_value = [win]

            with (
                patch("steamgui_automation.get_process_name", return_value=None),
                pytest.raises(Exception, match="未找到标题包含"),
            ):
                automation.find_steam_chat_window()

        auto.WindowControl.assert_not_called()

    def test_skips_children_that_raise(self, automation: SteamAutomation):
        class BrokenWindow:
            @property
            def ControlType(self):
                raise OSError("窗口已销毁")

        found = MagicMock(name="found")
        found.Exists.return_value = True

        with patch("steamgui_automation.auto") as auto:
            win = _make_top_level_window(auto)
            auto.GetRootControl.return_value.GetChildren.return_value = [BrokenWindow(), win]
            auto.WindowControl.return_value = found

            with patch("steamgui_automation.get_process_name", return_value="steam.exe"):
                assert automation.find_steam_chat_window() is found

    def test_invalid_cache_triggers_search_and_clears_send_button(self, automation: SteamAutomation):
        stale = MagicMock(name="stale")
        stale.Exists.return_value = True
        stale.Name = "完全不相干的窗口"
        automation.last_steam_chat_window_control = stale
        automation.last_send_button_control = MagicMock(name="stale_button")

        found = MagicMock(name="found")
        found.Exists.return_value = True

        with patch("steamgui_automation.auto") as auto:
            win = _make_top_level_window(auto)
            auto.GetRootControl.return_value.GetChildren.return_value = [win]
            auto.WindowControl.return_value = found

            with patch("steamgui_automation.get_process_name", return_value="steam.exe"):
                result = automation.find_steam_chat_window()

        assert result is found
        stale.Exists.assert_called_once_with(0, 0)
        assert automation.last_send_button_control is None

    def test_cache_exists_error_triggers_search(self, automation: SteamAutomation):
        stale = MagicMock(name="stale")
        stale.Exists.side_effect = OSError("控件已失效")
        automation.last_steam_chat_window_control = stale

        found = MagicMock(name="found")
        found.Exists.return_value = True

        with patch("steamgui_automation.auto") as auto:
            win = _make_top_level_window(auto)
            auto.GetRootControl.return_value.GetChildren.return_value = [win]
            auto.WindowControl.return_value = found

            with patch("steamgui_automation.get_process_name", return_value="steam.exe"):
                assert automation.find_steam_chat_window() is found

    def test_raises_when_window_not_found(self, automation: SteamAutomation):
        with patch("steamgui_automation.auto") as auto:
            auto.GetRootControl.return_value.GetChildren.return_value = []

            with pytest.raises(Exception, match="未找到标题包含"):
                automation.find_steam_chat_window()

        auto.WindowControl.assert_not_called()

    def test_raises_when_matched_window_not_exists(self, automation: SteamAutomation):
        missing = MagicMock(name="missing")
        missing.Exists.return_value = False

        with patch("steamgui_automation.auto") as auto:
            win = _make_top_level_window(auto)
            auto.GetRootControl.return_value.GetChildren.return_value = [win]
            auto.WindowControl.return_value = missing

            with (
                patch("steamgui_automation.get_process_name", return_value="steam.exe"),
                pytest.raises(Exception, match="未找到标题包含"),
            ):
                automation.find_steam_chat_window()

        assert automation.last_steam_chat_window_control is None


class TestFindInputField:
    """文本输入框查找、窗口激活与发送按钮缓存。"""

    @staticmethod
    def _make_window(hwnd: int = 4242) -> MagicMock:
        window = MagicMock(name="window")
        window.NativeWindowHandle = hwnd
        return window

    def test_activates_window_before_searching(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window()
        button, input_field = _make_send_button_and_input()
        window.ButtonControl.return_value = button

        result = automation.find_input_field(window)

        assert result is input_field
        activate_window.assert_called_once_with(4242)

    def test_uses_cached_send_button(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window()
        button, input_field = _make_send_button_and_input()
        automation.last_send_button_control = button

        result = automation.find_input_field(window)

        assert result is input_field
        window.ButtonControl.assert_not_called()
        button.Exists.assert_called_once_with(0, 0)

    def test_searches_send_button_when_no_cache(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window()
        button, input_field = _make_send_button_and_input()
        window.ButtonControl.return_value = button

        result = automation.find_input_field(window)

        assert result is input_field
        window.ButtonControl.assert_called_once_with(Name="发送")
        button.Exists.assert_called_once_with(2, 0.2)
        assert automation.last_send_button_control is button

    def test_stale_send_button_cache_is_refreshed(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window()
        stale = MagicMock(name="stale_button")
        stale.Exists.return_value = True
        stale.Name = "别的按钮"
        automation.last_send_button_control = stale

        button, input_field = _make_send_button_and_input()
        window.ButtonControl.return_value = button

        result = automation.find_input_field(window)

        assert result is input_field
        stale.Exists.assert_called_once_with(0, 0)
        window.ButtonControl.assert_called_once_with(Name="发送")
        assert automation.last_send_button_control is button

    def test_raises_when_window_handle_invalid(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window(hwnd=0)

        with pytest.raises(Exception, match="句柄无效"):
            automation.find_input_field(window)

        activate_window.assert_not_called()
        window.ButtonControl.assert_not_called()

    def test_raises_when_window_activation_fails(self, automation: SteamAutomation, activate_window: MagicMock):
        activate_window.return_value = False
        window = self._make_window()

        with pytest.raises(Exception, match="无法激活窗口"):
            automation.find_input_field(window)

        activate_window.assert_called_once_with(4242)
        window.ButtonControl.assert_not_called()

    def test_raises_when_send_button_missing(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window()
        missing = MagicMock(name="missing")
        missing.Exists.return_value = False
        window.ButtonControl.return_value = missing

        with pytest.raises(Exception, match="未找到辅助定位文本输入框用的发送按钮"):
            automation.find_input_field(window)

        missing.Exists.assert_called_once_with(2, 0.2)

    def test_raises_when_send_button_is_none(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window()
        window.ButtonControl.return_value = None

        with pytest.raises(Exception, match="未找到辅助定位文本输入框用的发送按钮"):
            automation.find_input_field(window)

    def test_raises_when_input_field_missing(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window()
        button, _ = _make_send_button_and_input()
        button.GetPreviousSiblingControl.return_value = None
        window.ButtonControl.return_value = button

        with pytest.raises(Exception, match="未找到文本输入框"):
            automation.find_input_field(window)

    def test_raises_when_input_field_not_exists(self, automation: SteamAutomation, activate_window: MagicMock):
        window = self._make_window()
        button, input_field = _make_send_button_and_input()
        input_field.Exists.return_value = False
        window.ButtonControl.return_value = button

        with pytest.raises(Exception, match="未找到文本输入框"):
            automation.find_input_field(window)

        input_field.Exists.assert_called_once_with(0, 0)


class TestVerifySteamChatWindow:
    def test_success(self, automation: SteamAutomation):
        chat_window = MagicMock(name="chat_window")
        automation.find_steam_chat_window = MagicMock(return_value=chat_window)
        automation.find_input_field = MagicMock(return_value=MagicMock(name="input_field"))

        automation.verify_steam_chat_window()

        automation.find_input_field.assert_called_once_with(chat_window)

    def test_raises_when_window_missing(self, automation: SteamAutomation):
        automation.find_steam_chat_window = MagicMock(side_effect=Exception("未找到窗口"))
        automation.find_input_field = MagicMock()

        with pytest.raises(Exception, match="未找到窗口"):
            automation.verify_steam_chat_window()

        automation.find_input_field.assert_not_called()

    def test_raises_when_input_field_missing(self, automation: SteamAutomation):
        automation.find_steam_chat_window = MagicMock(return_value=MagicMock(name="chat_window"))
        automation.find_input_field = MagicMock(side_effect=Exception("未找到文本输入框"))

        with pytest.raises(Exception, match="未找到文本输入框"):
            automation.verify_steam_chat_window()


class TestSendMessageToSteamChatWindow:
    """剪贴板粘贴发送消息。"""

    @pytest.fixture
    def prepared(self, automation: SteamAutomation):
        """准备好窗口/输入框/focus 的桩，并 patch 掉剪贴板作用域与 auto。"""
        input_field = MagicMock(name="input_field")
        automation.find_steam_chat_window = MagicMock(return_value=MagicMock(name="chat_window"))
        automation.find_input_field = MagicMock(return_value=input_field)
        automation._set_keyboard_focus = MagicMock(return_value=True)

        with (
            patch("steamgui_automation.auto") as auto,
            patch("windows_utils.ClipboardScope") as clipboard_scope,
        ):
            yield automation, input_field, auto, clipboard_scope

    def test_empty_message_returns_early(self, automation: SteamAutomation):
        automation.find_steam_chat_window = MagicMock()

        with (
            patch("steamgui_automation.auto"),
            patch("windows_utils.ClipboardScope"),
        ):
            automation.send_message_to_steam_chat_window("")

        automation.find_steam_chat_window.assert_not_called()

    def test_happy_path_pastes_and_sends(self, prepared):
        automation, input_field, auto, _ = prepared

        automation.send_message_to_steam_chat_window("你好")

        auto.SetClipboardText.assert_called_once_with("你好")
        assert input_field.SendKeys.call_args_list == [
            call("{Ctrl}v", charMode=True),
            call("{Enter}", charMode=True),
            call("{Enter}", charMode=True),
        ]

        assert automation._set_keyboard_focus.call_count == 2

    def test_clipboard_failure_falls_back_to_typing(self, prepared):
        automation, input_field, auto, _ = prepared
        auto.SetClipboardText.side_effect = Exception("剪贴板被占用")

        automation.send_message_to_steam_chat_window("你好")

        assert input_field.SendKeys.call_args_list == [
            call(text="你好", charMode=True),
            call("{Enter}", charMode=True),
            call("{Enter}", charMode=True),
        ]

    def test_focus_failure_raises(self, prepared):
        automation, input_field, _, _ = prepared
        automation._set_keyboard_focus = MagicMock(return_value=False)

        with pytest.raises(Exception, match="激活文本输入框失败"):
            automation.send_message_to_steam_chat_window("你好")

        input_field.SendKeys.assert_not_called()

    def test_focus_lost_before_enter_raises(self, prepared):
        automation, input_field, _, _ = prepared
        automation._set_keyboard_focus = MagicMock(side_effect=[True, False])

        with pytest.raises(Exception, match="发送回车前文本输入框失去焦点"):
            automation.send_message_to_steam_chat_window("你好")

        input_field.SendKeys.assert_called_once_with("{Ctrl}v", charMode=True)

    def test_uses_clipboard_scope(self, prepared):
        automation, _, _, clipboard_scope = prepared

        automation.send_message_to_steam_chat_window("你好")

        clipboard_scope.assert_called_once_with()


class TestSendGroupMessage:
    """``send_group_message`` 的计时重置与异常包装。"""

    def test_empty_message_resets_timer_only(self, automation: SteamAutomation):
        automation.reset_send_timer = MagicMock()
        automation.send_message_to_steam_chat_window = MagicMock()

        automation.send_group_message("")

        automation.reset_send_timer.assert_called_once_with()
        automation.send_message_to_steam_chat_window.assert_not_called()

    def test_success_resets_timer(self, automation: SteamAutomation):
        automation.reset_send_timer = MagicMock()
        automation.send_message_to_steam_chat_window = MagicMock()

        automation.send_group_message("你好")

        automation.send_message_to_steam_chat_window.assert_called_once_with("你好")
        automation.reset_send_timer.assert_called_once_with()

    def test_failure_is_wrapped(self, automation: SteamAutomation):
        automation.send_message_to_steam_chat_window = MagicMock(side_effect=RuntimeError("窗口消失了"))

        with pytest.raises(Exception, match="使用 Steam GUI 向群组发送消息时出错"):
            automation.send_group_message("你好")


class TestLoginStatusAndTimers:
    def test_get_login_status_always_logged_out(self, automation: SteamAutomation):
        assert automation.get_login_status() == {"loggedIn": False, "name": ""}

    def test_get_last_send_times(self, automation: SteamAutomation):
        automation.last_send_monotonic_time = 11.0
        automation.last_send_system_time = 22.0

        assert automation.get_last_send_monotonic_time() == 11.0
        assert automation.get_last_send_system_time() == 22.0

    def test_reset_send_timer_updates_both_timestamps(self, automation: SteamAutomation):
        before_wall = time.time()

        automation.reset_send_timer()

        assert automation.last_send_monotonic_time > 0
        assert automation.last_send_system_time >= before_wall
