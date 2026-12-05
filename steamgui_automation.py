import time
from contextlib import suppress
from functools import wraps
from typing import Callable

import uiautomation as auto

from app_lifecycle import sleep_smart as sleep
from logger import get_logger
from windows_utils import ClipboardScope, get_process_name, is_window_handler_exist, set_active_window

logger = get_logger(__name__)

STEAM_PROCESS_NAMES = {"steam.exe", "steamwebhelper.exe"}


class SteamAutomation:
    """使用 UIautomation，自动化控制 Steam 客户端"""

    def __init__(self, window_title_substring: str):
        """
        :param window_title_substring: 目标 Steam 窗口的标题字符串的一部分，用于搜索聊天窗口
        """
        self.window_title_substring = window_title_substring
        self.last_send_monotonic_time = time.monotonic()  # 上次向 Steam 发送消息的相对时间
        self.last_send_system_time = time.time()  # 上次向 Steam 发送消息的系统时间，仅作参考
        # 缓存上一次查找到的 Steam 窗口控件，节省搜索时间
        self.last_steam_chat_window_control: auto.WindowControl | None = None
        # 缓存上一次查找到的发送按钮控件，节省搜索时间
        self.last_send_button_control: auto.ButtonControl | None = None

        self.verify_steam_chat_window()

        logger.info("Steam Automation 初始化完成。")

    @staticmethod
    def _preserve_focus_decorator[**P, R](func: Callable[P, R]) -> Callable[P, R]:
        """
        用于自动还原之前的键盘焦点的装饰器。

        注意: 频繁调用该修饰器可能会导致窗口闪烁
        """

        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                # 记录发送消息前的窗口句柄和键盘焦点，发送消息后切换回该控件
                original_window_handle = auto.GetForegroundWindow()
                if original_window_handle == 0:
                    # 句柄无效，跳过获取键盘焦点
                    raise ValueError(f"窗口句柄 {original_window_handle} 无效")
                original_focused_control = auto.GetFocusedControl()
            except Exception:
                original_window_handle = None
                original_focused_control = None

            try:
                return func(*args, **kwargs)

            finally:
                if original_window_handle:
                    # 检查当前的前台窗口和发送消息前是否是同一个窗口
                    try:
                        current_window_handle = auto.GetForegroundWindow()
                    except Exception:
                        current_window_handle = None

                    foreground_window_changed = original_window_handle != current_window_handle

                    # 切换回发送消息前激活的控件
                    if foreground_window_changed and is_window_handler_exist(original_window_handle):
                        # 某些控件（如桌面）可能无法被SetFocus
                        with suppress(Exception):
                            # 激活发送消息前的活动窗口
                            set_active_window(original_window_handle)
                            # 激活发送消息前的活动空间
                            if original_focused_control is not None and original_focused_control.Exists(0, 0):
                                original_focused_control.SetFocus()

        return wrapper

    @staticmethod
    def _set_keyboard_focus(control: auto.Control):
        """
        设置一个控件为键盘焦点元素。

        先使用`SetFocus()`，如果未能使其`HasKeyboardFocus`，则使用`Click()`模拟点击它。

        :param control: 要设置为键盘焦点的控件
        :return: 最终控件是否成为键盘焦点
        """
        if not control.HasKeyboardFocus:
            control.SetFocus()

            if not control.HasKeyboardFocus:
                if auto.GetForegroundWindow() != control.NativeWindowHandle:
                    logger.warning("目标窗口不在前台，放弃设置键盘焦点以防止误操作。")
                    return False

                logger.info("设置键盘焦点失败，将模拟点击以激活控件。")
                SteamAutomation._click_control_seamlessly(control)

            return control.HasKeyboardFocus
        else:
            return True

    @staticmethod
    def _click_control_seamlessly(control: auto.Control):
        """
        点击一个元素，然后立刻将鼠标移回点击前的位置。

        :param control: 要点击的元素
        """
        original_cursor_pos = auto.GetCursorPos()
        control.Click(simulateMove=False)
        auto.SetCursorPos(*original_cursor_pos)

    # 还原键盘焦点的范围为整个函数，而非更细粒度的寻找文本输入框
    # 避免发送消息时多次调用还原键盘焦点导致窗口闪烁
    @_preserve_focus_decorator
    def verify_steam_chat_window(self):
        """
        检查是否打开了正确的 Steam 聊天窗口。

        :raises ``Exception``: 未找到窗口标题正确的 Steam 聊天窗口，或者无法定位文本输入框
        """
        logger.info("正在查找 Steam 聊天窗口，请手动打开对应的 Steam 群组的聊天窗口，并切换至对应的频道...")
        # 聊天窗口是否打开
        try:
            chat_window = self.find_steam_chat_window()
            logger.info(f"已找到 Steam 聊天窗口: {chat_window.Name} 。")
        except Exception as e:
            logger.error(f"未找到 Steam 聊天窗口: {e}。")
            logger.warning("Steam Automation 需要手动打开 Steam 群组聊天窗口，请确保 Steam 群组聊天窗口已经打开。")
            raise

        # 窗口中能否找到文本输入框
        try:
            self.find_input_field(chat_window)
        except Exception as e:
            logger.error(f"找到了 Steam 聊天窗口，但{e}。")
            logger.warning("未找到聊天窗口输入框，请关闭 Steam 聊天窗口再重新打开。")
            raise

    def find_steam_chat_window(self):
        """
        查找 Steam 聊天窗口。
        该方法会缓存聊天窗口控件用于下一次查找。

        :raises ``Exception``: 未找到窗口标题正确的 Steam 聊天窗口
        """
        # 检查是否有缓存聊天窗口控件
        if self.last_steam_chat_window_control is not None:
            try:
                if (
                    self.last_steam_chat_window_control.Exists(0, 0)
                    and self.window_title_substring in self.last_steam_chat_window_control.Name
                ):
                    logger.debug("Steam 聊天窗口缓存有效，使用缓存的窗口控件。")
                    return self.last_steam_chat_window_control
            except Exception:
                # Control.Exists() 有时候会报错
                pass

        # 重新搜索聊天窗口，首先令发送按钮缓存过期
        self.last_send_button_control = None

        # 遍历顶层窗口，同时校验标题与所属进程，避免匹配到浏览器/编辑器等同名窗口
        chat_window = None
        for win in auto.GetRootControl().GetChildren():
            try:
                if win.ControlType != auto.ControlType.WindowControl:
                    continue
                if self.window_title_substring not in win.Name:
                    continue
                proc_name = get_process_name(win.ProcessId)
                if proc_name and proc_name.lower() in STEAM_PROCESS_NAMES:
                    chat_window = auto.WindowControl(element=win.Element)
                    break
            except Exception:
                continue

        if chat_window is None or not chat_window.Exists(0, 0):
            raise Exception(f"未找到标题包含 '{self.window_title_substring}' 的 Steam 窗口")

        # 缓存 Steam 聊天窗口空间
        self.last_steam_chat_window_control = chat_window

        return chat_window

    def find_input_field(self, steam_chat_window: auto.WindowControl):
        """
        查找 Steam 聊天窗口中的文本输入框。
        该方法会缓存发送按钮控件用于下一次查找。

        :raises ``Exception``: 未找到辅助定位文本输入框用的发送按钮, 或未找到文本输入框
        """
        # 处理窗口以准备查找元素
        hwnd = steam_chat_window.NativeWindowHandle
        if not hwnd or not set_active_window(hwnd):
            raise Exception("Steam 聊天窗口句柄无效，无法激活窗口")

        # 文本输入框没有特征，基于发送按钮辅助定位文本输入框
        # 检查是否有缓存发送按钮控件
        if self.last_send_button_control is not None:
            try:
                cache_valid = (
                    self.last_send_button_control.Exists(0, 0) and self.last_send_button_control.Name == "发送"
                )
            except Exception:
                # Control.Exists() 有时候会报错
                cache_valid = False
        else:
            cache_valid = False

        if cache_valid and self.last_send_button_control is not None:
            logger.debug("发送按钮缓存有效，使用缓存的发送按钮控件。")
            send_button = self.last_send_button_control
        else:
            if self.last_send_button_control is None:
                logger.debug("尚未缓存发送按钮，将重新查找发送按钮控件。")
            else:
                logger.debug("发送按钮缓存无效，将重新查找发送按钮控件。")

            send_button = steam_chat_window.ButtonControl(Name="发送")
            if send_button is None or not send_button.Exists(2, 0.2):
                raise Exception("未找到辅助定位文本输入框用的发送按钮")

            # 缓存发送按钮控件
            self.last_send_button_control = send_button

        # 文本输入框是发送按钮的上一个控件
        input_field = send_button.GetPreviousSiblingControl()
        if input_field is None or not input_field.Exists(0, 0):
            raise Exception("未找到文本输入框")

        return input_field

    # 还原键盘焦点的范围为整个函数，而非更细粒度的寻找文本输入框
    # 避免发送消息时多次调用还原键盘焦点导致窗口闪烁
    @ClipboardScope._preserve_clipboard_decorator
    @_preserve_focus_decorator
    def send_message_to_steam_chat_window(self, message: str):
        """
        查找 Steam 聊天窗口，并发送消息。发送消息会占用剪贴板。

        :param str message: 发送的文本消息内容
        :raises Exception: 查找窗口, 查找文本输入框，激活文本输入框或发送消息时出错
        """
        if not message:
            return

        # 寻找 Steam 聊天窗口
        chat_window = self.find_steam_chat_window()

        # 寻找文本输入框
        input_field = self.find_input_field(chat_window)

        # 激活文本输入框
        if not self._set_keyboard_focus(input_field):
            raise Exception("激活文本输入框失败")

        try:
            # 将消息写入剪贴板
            auto.SetClipboardText(message)
            # 粘贴内容
            input_field.SendKeys("{Ctrl}v", charMode=True)
        except Exception as e:
            logger.error(f"使用剪贴板粘贴消息失败: {e}。回退到模拟输入。")
            input_field.SendKeys(text=message, charMode=True)

        # 等待窗口响应剪贴板粘贴
        sleep(0.05)

        # 按下回车以发送消息
        if not self._set_keyboard_focus(input_field):
            raise Exception("发送回车前文本输入框失去焦点")
        self._set_keyboard_focus(input_field)

        input_field.SendKeys("{Enter}", charMode=True)
        # 多按一次
        input_field.SendKeys("{Enter}", charMode=True)

    def send_group_message(self, message: str):
        """
        查找 Steam 聊天窗口，并发送消息。

        :param str message: 发送的文本消息内容
        :raises Exception: 查找窗口或发送消息失败
        """
        logger.info(f'正在向 Steam 聊天窗口 "{self.window_title_substring}" 发送消息...')
        if message:
            logger.info(f'消息内容: "{message}"')
        else:
            logger.warning("消息内容为空，跳过发送。")
            self.reset_send_timer()
            return

        try:
            self.send_message_to_steam_chat_window(message)
            logger.info("消息发送成功。")
            self.reset_send_timer()

        except Exception as e:
            raise Exception(f"使用 Steam GUI 向群组发送消息时出错: {e}") from e

    def get_last_send_system_time(self):
        """
        返回上次发送消息时的本地时间

        :return float: 秒数形式的浮点时间
        """
        return self.last_send_system_time

    def get_last_send_monotonic_time(self):
        """
        返回上次发送消息时的单调时间

        :return float: 秒数形式的浮点时间
        """
        return self.last_send_monotonic_time

    def reset_send_timer(self):
        """重置上次发送消息的时间戳为当前时间。"""
        self.last_send_monotonic_time = time.monotonic()
        self.last_send_system_time = time.time()

    def get_login_status(self):
        """未实现的方法。总是返回``{"loggedIn": False, "name": ""}``"""
        return {"loggedIn": False, "name": ""}


if __name__ == "__main__":
    GROUP_NAME = "德瑞"
    MESSAGE_TO_SEND = "测试: 通过 UIautomation 发送 Steam 聊天消息。"
    my_steamautomation = SteamAutomation(GROUP_NAME)
    while True:
        print("1秒钟后将向Steam聊天窗口发送测试消息。")
        sleep(1)
        my_steamautomation.send_group_message(MESSAGE_TO_SEND)
        print("发送成功，休眠10秒钟后继续发送")
        sleep(10)
