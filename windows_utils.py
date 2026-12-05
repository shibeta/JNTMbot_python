import ctypes.wintypes
import os
import subprocess
import sys
import winreg
from contextlib import contextmanager, suppress
from functools import wraps
from pathlib import Path
from typing import Callable, ClassVar, Concatenate
from urllib.request import getproxies

import psutil
import win32api
import win32clipboard
import win32con
import win32gui
import win32print
import win32process
from win32con import (
    HWND_NOTOPMOST,
    HWND_TOPMOST,
    SW_RESTORE,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    SWP_SHOWWINDOW,
    THREAD_SUSPEND_RESUME,
    WM_CLOSE,
)

from app_lifecycle import sleep_smart, sleep_stoppable
from logger import get_logger

logger = get_logger(__name__)


class SuspendException(Exception):
    """挂起进程或线程时，触发的异常"""


class ResumeException(Exception):
    """恢复进程或线程时，触发的异常"""


class ClipboardScope:
    """
    剪贴板作用域管理器。
    进入作用域时备份剪贴板，退出时还原剪贴板。
    基于 win32clipboard 实现底层二进制级别的备份与还原。
    """

    # 定义 Windows 剪贴板常量，用于应用程序定义的 GDI 对象剪贴板格式
    CF_GDIOBJFIRST = 0x0300
    CF_GDIOBJLAST = 0x03FF

    # 不支持备份的单点格式集合 (GDI句柄、元文件句柄、显示格式等)
    unsupported_formats: ClassVar[set[int]] = {
        win32clipboard.CF_BITMAP,
        win32clipboard.CF_PALETTE,
        win32clipboard.CF_ENHMETAFILE,
        win32clipboard.CF_METAFILEPICT,
        win32clipboard.CF_OWNERDISPLAY,
        win32clipboard.CF_DSPBITMAP,
        win32clipboard.CF_DSPENHMETAFILE,
        win32clipboard.CF_DSPMETAFILEPICT,
        win32clipboard.CF_DSPTEXT,
    }

    # 不支持备份的格式范围列表 [(min, max), ...]
    unsupported_ranges: ClassVar[list[tuple[int, int]]] = [
        (CF_GDIOBJFIRST, CF_GDIOBJLAST),  # 应用程序定义的 GDI 对象
    ]

    def __init__(self, max_retries=5, retry_interval=0.1):
        self.max_retries = max_retries
        self.retry_interval = retry_interval
        self.backup_data = {}
        self.backup_success = False

    @staticmethod
    def _clipboard_guard[**P, R](
        func: Callable[Concatenate["ClipboardScope", P], R],
    ) -> Callable[Concatenate["ClipboardScope", P], R]:
        """用于打开和关闭剪贴板的装饰器"""

        @wraps(func)
        def wrapper(self: "ClipboardScope", *args: P.args, **kwargs: P.kwargs) -> R:
            # 打开剪贴板，多次重试
            is_opened = False
            for _ in range(self.max_retries):
                try:
                    win32clipboard.OpenClipboard()
                    is_opened = True
                    break
                except Exception:
                    # 剪贴板可能被其他程序占用，稍作等待
                    sleep_stoppable(self.retry_interval)

            if not is_opened:
                raise Exception("无法打开剪贴板")

            try:
                return func(self, *args, **kwargs)
            finally:
                # 确保剪贴板关闭
                win32clipboard.CloseClipboard()

        return wrapper

    def _should_skip_format(self, fmt: int) -> bool:
        """
        判断指定的格式是否应该被跳过（不做备份）。

        :param fmt: 剪贴板格式，定义在 https://learn.microsoft.com/en-us/windows/win32/dataxchg/standard-clipboard-formats
        :return: True: 不支持的格式，应当跳过; False: 支持的格式，应当备份
        """
        # 检查单点集合
        if fmt in self.unsupported_formats:
            return True

        # 检查范围集合
        return any(start <= fmt <= end for start, end in self.unsupported_ranges)

    @_clipboard_guard
    def _backup(self):
        """枚举并读取所有格式的剪贴板数据"""
        self.backup_data.clear()
        self.backup_success = False

        # 枚举第一个格式
        fmt = win32clipboard.EnumClipboardFormats(0)
        while fmt != 0:
            # 检查是否应当跳过该类型
            if not self._should_skip_format(fmt):
                try:
                    # 读取数据
                    data = win32clipboard.GetClipboardData(fmt)
                    self.backup_data[fmt] = data
                except Exception:
                    # 某些私有格式或锁定内存可能读取失败，忽略以保证整体流程
                    # logger.debug(f"无法读取剪贴板格式 {fmt}: {e}")
                    pass
            else:
                # logger.debug(f"跳过不支持的格式: {fmt}")
                pass

            # 枚举下一个格式
            fmt = win32clipboard.EnumClipboardFormats(fmt)

        self.backup_success = True
        # logger.debug(f"成功备份了 {len(self.backup_data)} 种格式的剪贴板数据。")

    @_clipboard_guard
    def _restore(self):
        """将备份的数据写回剪贴板"""
        if not self.backup_success:
            return

        # 还原前必须清空
        win32clipboard.EmptyClipboard()

        for fmt, data in self.backup_data.items():
            try:
                # 将数据原样写回
                win32clipboard.SetClipboardData(fmt, data)
            except Exception as e:
                logger.warning(f"还原格式为 {fmt} 的数据失败: {e} ，跳过该格式。")

        # logger.debug("剪贴板内容已还原。")

    def __enter__(self):
        """进入上下文：备份"""
        try:
            self._backup()
        except Exception as e:
            logger.warning(f"备份剪贴板整体失败: {e} ，原有内容可能会丢失。")

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """退出上下文：还原"""
        if self.backup_success:
            # 稍微等待一下，确保之前的粘贴操作（如 Ctrl+V）已被目标程序处理完毕
            sleep_smart(0.05)

            try:
                self._restore()
            except Exception as e:
                logger.error(f"还原剪贴板整体失败: {e} ，原有内容可能会丢失。")

    @staticmethod
    def _preserve_clipboard_decorator[**P, R](func: Callable[P, R]) -> Callable[P, R]:
        """
        用于自动还原剪贴板内容的装饰器。
        """

        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            with ClipboardScope():
                return func(*args, **kwargs)

        return wrapper


@contextmanager
def open_thread_handle(tid: int):
    """一个用于安全打开和关闭线程句柄的上下文管理器。"""
    thread_handle = None
    try:
        thread_handle = win32api.OpenThread(THREAD_SUSPEND_RESUME, False, tid)
        if not thread_handle:
            # 如果打开失败，OpenThread 返回 None 或 0
            raise ValueError(f"打开线程 {tid} 失败，可能线程不存在或权限不足。")

        yield thread_handle  # 将句柄交给 with 块使用

    finally:
        if thread_handle:
            win32api.CloseHandle(thread_handle)


def is_window_handler_exist(hwnd: int) -> bool:
    """
    检查窗口句柄是否有效

    :param hwnd: 窗口句柄 (整数)
    :return: True表示窗口存在，False表示不存在
    """
    if hwnd == 0:
        return False
    try:
        return bool(win32gui.IsWindow(hwnd))
    except Exception:
        return False


def get_window_title(hwnd: int) -> str | None:
    """
    获取一个窗口句柄的标题

    :param hwnd: 窗口句柄 (整数)
    :return: 标题字符串。如果未找到窗口，会返回 None
    """
    if hwnd == 0:
        return None
    try:
        return win32gui.GetWindowText(hwnd)
    except Exception:
        return None


def get_process_name(pid: int) -> str | None:
    """
    获取一个进程的进程名

    :param pid: 进程 PID (整数)
    :return: 进程名字符串。如果未找到进程，返回 None
    """
    if pid == 0:
        return None
    try:
        return psutil.Process(pid).name()
    except Exception:
        return None


def get_window_thread_id(hwnd: int) -> int | None:
    """
    获取一个窗口的线程ID

    :param hwnd: 窗口句柄 (整数)
    :return: 线程ID。如果未找到窗口，或者未找到窗口线程，会返回 None
    :raises TypeError: hwnd 类型错误
    """
    if not isinstance(hwnd, int):
        logger.error(f"参数 hwnd 类型错误，期望为 int，实际为 {type(hwnd).__name__}。")
        raise TypeError("窗口句柄必须是一个整数")

    if hwnd == 0:
        return None

    try:
        thread_id, _ = win32process.GetWindowThreadProcessId(hwnd)
        if thread_id == 0:
            logger.error(f"无法找到与窗口句柄 {hwnd} 关联的线程ID。")
            return None
        else:
            return thread_id
    except Exception as e:
        logger.error(f"获取线程ID时出错: {e} (可能窗口已关闭)")
        return None


def enable_dpi_awareness():
    """
    启用 Python 进程的 DPI Awareness。
    在 Windows 8.1+ 上可以获取实时的 DPI 值，在低版本系统仅能获取应用程序启动时的系统 DPI。
    可能与部分截图或屏幕录制库冲突。

    :return:
        - True: 成功启用了 DPI Awareness
        - False: 失败
    """
    version = sys.getwindowsversion()[:2]
    try:
        if version >= (6, 3):
            # Windows 8.1+
            # PROCESS_PER_MONITOR_DPI_AWARE = 2
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        elif (6, 0) <= version < (6, 3):
            # Windows Vista, 7, 8, Server 2012
            # 早期的系统版本仅能配置为 PROCESS_SYSTEM_DPI_AWARE
            ctypes.windll.user32.SetProcessDPIAware()
        return True
    except Exception as e:
        logger.error(f"设置 DPI Awareness 失败: {e}")
        return False


def get_window_dpi_scale(hwnd: int):
    """
    获取指定窗口所在显示器的 DPI 缩放比例。获取失败将返回 1.0 。
    必须设置 Python 进程为 DPI Awareness，才能获取缩放比例。

    :param hwnd: 目标窗口的句柄。
    :return: DPI缩放比例 (例如 1.0, 1.25, 1.5)。
    """
    if not isinstance(hwnd, int) or hwnd == 0:
        logger.warning(f"窗口句柄 '{hwnd}' 不是一个有效的非零整数。")
        return 1.0
    try:
        # 调用 Shcore.dll 的 GetDpiForMonitor 函数获取 DPI 缩放
        # 函数签名: HRESULT GetDpiForMonitor(HMONITOR hmonitor, int dpiType, UINT *dpiX, UINT *dpiY)
        shcore = ctypes.windll.shcore
        monitor = win32api.MonitorFromWindow(hwnd)  # 从窗口句柄获取显示器句柄
        dpi_x = ctypes.c_uint()
        dpi_y = ctypes.c_uint()

        # MONITOR_DPI_TYPE 0: MDT_EFFECTIVE_DPI
        # 我们关心的是有效DPI，它考虑了用户的缩放设置
        result = shcore.GetDpiForMonitor(int(monitor), 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))

        if result != 0:
            # 如果调用失败，返回默认值
            return 1.0

        # 标准DPI是96，计算缩放比例
        # 通常 dpi_x 和 dpi_y 是相等的
        return dpi_x.value / 96.0

    except Exception as e:
        logger.error(f"获取DPI缩放比例时发生异常: {e}", exc_info=e)
        # 在一些非常老的系统上, Shcore.dll 不可用，返回默认值
        return 1.0


def get_primary_monitor_dpi_scale():
    """
    获取主显示器的 DPI 缩放比例。
    必须设置 Python 进程为不支持 DPI Awareness，才能获取缩放比例。

    :return: DPI缩放比例 (例如 1.0, 1.25, 1.5)。
    """
    hdc = None
    try:
        hdc = win32gui.GetDC(0)
        dpi_x = win32print.GetDeviceCaps(hdc, win32con.LOGPIXELSX)
        return dpi_x / 96.0
    finally:
        if hdc:
            win32gui.ReleaseDC(0, hdc)


def find_window(window_class: str | None = None, window_title: str | None = None):
    """
    通过窗口类名, 窗口标题查找窗口，返回窗口句柄和进程ID。

    :param window_class: 窗口类名，可选，与 window_title 至少要提供一个
    :param window_title: 窗口标题，可选，与 window_class 至少要提供一个
    :return: 如果找到符合条件的窗口，返回 (hwnd, pid) 元组，否则返回 None
    :raises ``ValueError``: 传入的窗口类名和窗口标题均为空值
    """
    if not window_class and not window_title:
        raise ValueError("查找窗口必须要提供窗口类名或窗口标题。")

    # 使用 FindWindow 直接查找窗口
    hwnd = win32gui.FindWindow(window_class, window_title)
    if hwnd == 0:
        return None

    # 获取窗口对应进程的 PID
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    if pid == 0:
        return None

    return hwnd, pid


def suspend_thread(tid: int):
    """
    挂起一个线程。

    :param tid: 要挂起的线程的 TID
    :return: 线程之前的挂起计数 (>=0)。
    :raises ``SuspendException``: 挂起线程失败
    """
    try:
        with open_thread_handle(tid) as thread_handle:
            result = win32process.SuspendThread(thread_handle)
            if result < 0:
                raise SuspendException(f"调用 SuspendThread API 失败，线程TID: {tid}")
            return result
    except (OSError, Exception) as e:
        raise SuspendException(f"挂起线程 {tid} 时发生异常: {e}") from e


def resume_thread(tid: int) -> int:
    """
    从挂起中恢复一个线程。如果线程未挂起则没有副作用。

    :param tid: 要恢复的线程的 TID
    :return: 线程之前的挂起计数 (>=0)。
    :raises ResumeException: 恢复线程失败
    """
    try:
        with open_thread_handle(tid) as thread_handle:
            result = win32process.ResumeThread(thread_handle)
            if result < 0:
                raise ResumeException(f"调用 ResumeThread API 失败，线程TID: {tid}")
            return result
    except (OSError, Exception) as e:
        raise ResumeException(f"恢复线程 {tid} 时发生异常: {e}") from e


def suspend_window_thread_for_duration(hwnd: int, duration_seconds: float):
    """
    将一个窗口的线程挂起指定的时长，然后恢复它。

    :param hwnd: 要挂起的窗口的句柄
    :param duration_seconds: 要挂起的时间(秒)
    :raises ``ValueError``: 提供的 hwnd 无效，或未找到其窗口线程
    :raises ``SuspendException``: 挂起进程时失败
    :raises ``ResumeException``: 恢复进程时失败 (严重错误，可能导致线程永久挂起)
    """
    thread_id = get_window_thread_id(hwnd)
    if thread_id is None or thread_id == 0:
        raise ValueError(f"无法挂起：未找到窗口 {hwnd} 的主线程")

    try:
        logger.info(f"正在挂起线程 {thread_id}，持续 {duration_seconds} 秒。")
        suspend_thread(thread_id)
    except SuspendException:
        logger.error(f"挂起线程 {thread_id} 失败，操作中止。")
        raise

    try:
        sleep_stoppable(duration_seconds)
    finally:
        logger.info(f"正在恢复线程 {thread_id}...")
        try:
            resume_thread(thread_id)
            logger.info(f"线程 {thread_id} 已恢复。")
        except ResumeException as e:
            # 记录严重错误并重新抛出，让上层调用者知道发生了重大问题
            logger.critical(f"恢复线程 {thread_id} 失败！该线程可能被永久挂起，导致关联的窗口无响应。")
            raise e


def ensure_window_thread_resumed(hwnd: int):
    """
    确保一个窗口的线程恢复运行。

    此函数会持续调用 resume_thread，直到线程的挂起计数为0。

    :param hwnd: 目标窗口的句柄
    :raises ValueError: 提供的 hwnd 无效，或未找到其关联的线程
    :raises ResumeException: 在最大尝试次数后线程仍未恢复，或者在尝试恢复过程中发生不可恢复的错误。
    """
    thread_id = get_window_thread_id(hwnd)
    if thread_id is None:
        raise ValueError(f"无法操作：未找到窗口 {hwnd} 的线程ID")

    MAX_RESUME_ATTEMPTS = 5
    logger.info(f"正在尝试恢复线程 {thread_id} (窗口 {hwnd}) 运行...")

    for _ in range(MAX_RESUME_ATTEMPTS):
        try:
            previous_suspend_count = resume_thread(thread_id)

            if previous_suspend_count == 0:
                # 如果之前的挂起计数0，那么现在肯定是0。
                logger.info(f"线程 {thread_id} 已确认恢复运行。")
                return

        except ResumeException as e:
            # 如果 resume_thread 内部失败 (例如 OpenThread 失败)，
            # 那么继续尝试没有意义。
            logger.error(f"在尝试恢复线程 {thread_id} 时发生错误，操作中止。")
            raise ResumeException(f"无法恢复线程 {thread_id}，底层API调用失败。") from e

    # 如果循环正常结束（即从未成功返回），则意味着达到了最大尝试次数
    raise ResumeException(f"在 {MAX_RESUME_ATTEMPTS} 次尝试后未能恢复线程 {thread_id}")


def suspend_process_for_duration(pid: int, duration_seconds: float):
    """
    将一个进程挂起指定的时长，然后恢复它。

    :param pid: 要挂起的进程的 PID
    :param duration_seconds: 要挂起的时间(秒)
    :raises ``ValueError``: 提供的 PID 无效或不存在
    :raises ``SuspendException``: 挂起进程时失败
    :raises ``ResumeException``: 恢复进程时失败
    """
    try:
        proc = psutil.Process(pid)
        logger.info(f"正在挂起进程 {pid}，持续 {duration_seconds} 秒。")
        proc.suspend()
        sleep_stoppable(duration_seconds)
    except psutil.NoSuchProcess as e:
        raise ValueError(f"无法挂起：未找到 PID 为 {pid} 的进程") from e
    except Exception as e:
        raise SuspendException(f"挂起进程 {pid} 时发生异常: {e}") from e
    finally:
        # 无论如何总是恢复进程
        resume_process(pid)


def resume_process(pid: int, max_retries: int = 5):
    """
    将一个挂起的进程恢复。如果进程未被挂起则没有副作用。

    :param pid: 要恢复的进程的 PID
    :param max_retries: 恢复进程的最大尝试次数
    :raises ``ValueError``: 提供的 PID 无效或不存在
    :raises ``ResumeException``: 恢复进程失败
    """
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess as e:
        raise ValueError(f"无法从挂起恢复：未找到 PID 为 {pid} 的进程") from e

    try:
        proc.resume()
    except psutil.NoSuchProcess:
        return  # 进程可能在操作期间关闭了
    except Exception as e:
        logger.error(f"恢复进程 {pid} 时出错: {e}")

    # 检查进程是否仍处于挂起状态
    for retries in range(max_retries - 1):
        # 稍微等待一下，因为 NtResumeProcess 是异步触发的
        sleep_stoppable(0.1)
        try:
            # 注意：如果进程卡死在内核态，status 可能不准，但这是唯一的非侵入式检查手段
            current_status = proc.status()
            if current_status in {
                psutil.STATUS_RUNNING,
                psutil.STATUS_SLEEPING,
                psutil.STATUS_DISK_SLEEP,
            }:
                logger.info(f"已恢复进程 {pid}。")
                return
            elif current_status == psutil.STATUS_STOPPED:
                logger.warning(f"进程 {pid} 仍处于挂起状态，正在尝试第 {retries + 1} 次额外恢复...")
                proc.resume()
            elif current_status in {
                psutil.STATUS_ZOMBIE,
                psutil.STATUS_DEAD,
            }:
                raise ResumeException(f"无法从挂起恢复：进程 {pid} 已变成僵尸或死亡进程")
            else:
                # 其他状态假设进程已恢复
                logger.info(f"进程 {pid} 处于非挂起状态 ({current_status})，视为已恢复。")
                return

        except psutil.NoSuchProcess:
            return  # 进程可能在操作期间关闭了
        except ResumeException:
            raise
        except Exception as e:
            logger.error(f"恢复进程 {pid} 时出错: {e}")

    raise ResumeException(f"尝试了 {max_retries} 次仍无法恢复进程 {pid} ，进程可能被外部调试器挂起或锁死")


def kill_processes(process_names: list[str]):
    """
    强制终止所有符合名称的进程。

    :param process_names: 进程名称列表
    :raises ``Exception("`taskkill` 命令未找到，请确保脚本在Windows环境中运行。")``: 未找到taskkill命令
    """
    for proc_name in process_names:
        try:
            # 构建 taskkill 命令
            # /F: 强制终止
            # /IM: 指定进程名
            # /T: 终止指定进程及其所有子进程
            command = ["taskkill", "/F", "/IM", proc_name, "/T"]

            # 使用 subprocess.run 来执行命令，并抑制输出
            subprocess.run(command, check=True, capture_output=True, text=True)
            logger.info(f"已发送终止命令给所有名为 '{proc_name}' 的进程。")

        except subprocess.CalledProcessError as e:
            # 如果进程不存在，taskkill 会返回错误码，这通常是可以接受的
            if e.returncode == 128:
                logger.debug(f"没有找到名为 '{proc_name}' 的正在运行的进程。")
            else:
                logger.warning(f"无法终止进程 '{proc_name}': {e.stderr}")
        except FileNotFoundError as e:
            raise Exception("`taskkill` 命令未找到，请确保脚本在Windows环境中运行。") from e
        except Exception as e:
            logger.error(f"执行 taskkill 时发生未知错误: {e}")


def close_window(hwnd: int):
    """
    向一个窗口发送 WM_CLOSE 消息以触发其关闭。

    :param hwnd: 要关闭的窗口句柄
    :raises ``ValueError``: 提供的窗口句柄不存在
    :raises ``Exception``: 发送 WM_CLOSE 消息时出错
    """
    if not is_window_handler_exist(hwnd):
        raise ValueError(f"未找到句柄为 {hwnd} 的窗口。")
    win32gui.PostMessage(hwnd, WM_CLOSE, 0, 0)


def _wait_for_foreground(hwnd: int, timeout: float = 0.1, interval: float = 0.02) -> bool:
    """短暂轮询确认目标窗口是否已正式成为前台窗口（兼容异步激活窗口）"""
    if win32gui.GetForegroundWindow() == hwnd:
        return True

    elapsed = 0.0
    while elapsed < timeout:
        sleep_smart(interval)
        elapsed += interval
        if win32gui.GetForegroundWindow() == hwnd:
            return True
    return False


def _try_set_foreground_direct(hwnd: int) -> bool:
    """第 1 级：直接调用 SetForegroundWindow"""
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        return False
    return _wait_for_foreground(hwnd, timeout=0.04)


def _try_set_foreground_attach_thread(hwnd: int) -> bool:
    """第 2 级：通过 AttachThreadInput 绕过前台锁"""
    curr_tid = win32api.GetCurrentThreadId()
    fg_hwnd = win32gui.GetForegroundWindow()
    fg_tid = get_window_thread_id(fg_hwnd) if fg_hwnd else None
    target_tid = get_window_thread_id(hwnd)

    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != curr_tid:
            try:
                win32process.AttachThreadInput(curr_tid, fg_tid, True)
                attached_fg = True
            except Exception:
                pass

        if target_tid and target_tid != curr_tid and target_tid != fg_tid:
            try:
                win32process.AttachThreadInput(curr_tid, target_tid, True)
                attached_target = True
            except Exception:
                pass

        try:
            win32gui.BringWindowToTop(hwnd)
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            return False
    finally:
        if attached_target and target_tid:
            with suppress(Exception):
                win32process.AttachThreadInput(curr_tid, target_tid, False)
        if attached_fg and fg_tid:
            with suppress(Exception):
                win32process.AttachThreadInput(curr_tid, fg_tid, False)

    return _wait_for_foreground(hwnd, timeout=0.06)


def _try_set_foreground_alt_key(hwnd: int) -> bool:
    """第 3 级：模拟 Alt 键释放前台锁后再激活"""
    alt_pressed = False
    try:
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
        alt_pressed = True
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        return False
    finally:
        if alt_pressed:
            with suppress(Exception):
                win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)

    return _wait_for_foreground(hwnd, timeout=0.06)


def _try_set_foreground_topmost_pulse(hwnd: int) -> bool:
    """第 4 级：短暂置顶刷新 Z 序后配合 Alt+SetForegroundWindow"""
    try:
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        was_topmost = bool(ex_style & win32con.WS_EX_TOPMOST)

        flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
        win32gui.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
        if not was_topmost:
            win32gui.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
    except Exception:
        return False

    return _try_set_foreground_direct(hwnd) or _try_set_foreground_alt_key(hwnd)


def set_active_window(hwnd: int) -> bool:
    """
    将传入的窗口句柄从最小化还原并激活到前台。传入的句柄无效则返回 False。

    优先直接调用 SetForegroundWindow；若受 Windows 前台锁定机制拦截，
    依次尝试 AttachThreadInput、模拟 Alt 键、Z 序刷新等方式解除限制。

    :param hwnd: 窗口句柄 (整数)
    :return:
        - True: 窗口已成功处于前台活动状态
        - False: 传入的句柄无效
    :raises ``Exception``: 窗口存在但激活到前台失败
    """
    if not is_window_handler_exist(hwnd):
        return False

    try:
        # 1. 如果最小化，从最小化中恢复并等待还原完成
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, SW_RESTORE)
            waited = 0.0
            while win32gui.IsIconic(hwnd) and waited < 0.5:
                sleep_smart(0.03)
                waited += 0.03

        # 2. 若已经是当前前台窗口，直接返回成功
        if win32gui.GetForegroundWindow() == hwnd:
            return True

        # 3. 依次尝试各级激活策略
        if _try_set_foreground_direct(hwnd):
            return True

        logger.debug(f"直接激活窗口 {hwnd} 失败，尝试通过 AttachThreadInput 解除前台锁。")
        if _try_set_foreground_attach_thread(hwnd):
            return True

        logger.debug(f"AttachThreadInput 激活窗口 {hwnd} 失败，尝试通过模拟 Alt 键解除前台锁。")
        if _try_set_foreground_alt_key(hwnd):
            return True

        logger.debug(f"模拟 Alt 键激活窗口 {hwnd} 失败，尝试刷新窗口 Z 序。")
        if _try_set_foreground_topmost_pulse(hwnd):
            return True

        # 全部失败，收集当前阻挡的前台窗口信息辅助排查
        fg_hwnd = win32gui.GetForegroundWindow()
        fg_title = get_window_title(fg_hwnd) if fg_hwnd else None
        raise RuntimeError(
            f"所有激活策略均未生效，当前前台窗口仍为 hwnd={fg_hwnd} ({fg_title!r})，"
            "可能是前台进程权限更高(UAC 隔离)或处于全屏独占状态。"
        )
    except Exception as e:
        raise Exception(f"激活窗口 {hwnd} 时出错: {e}") from e


def restore_minimized_window(hwnd: int):
    """
    将传入的窗口句柄从最小化还原。
    传入的句柄无效或未被最小化则不做任何事。

    :param hwnd: 窗口句柄
    :type hwnd: int
    :return:
        - True: 窗口存在且被最小化，已从最小化中恢复
        - False: 窗口不存在，或窗口未被最小化
    """
    if not is_window_handler_exist(hwnd):
        return False

    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, SW_RESTORE)
            return True
        else:
            return False
    except Exception as e:
        raise Exception(f"恢复窗口 {hwnd} 时出错: {e}") from e


def set_top_window(hwnd: int):
    """
    将传入的窗口句柄从最小化还原并置顶。传入的句柄无效则不做任何事。

    :param hwnd: 窗口句柄 (整数)
    :raises ``Exception``: 置顶窗口失败
    """
    if not is_window_handler_exist(hwnd):
        return

    try:
        # 如果最小化，从最小化中恢复
        if restore_minimized_window(hwnd):
            sleep_smart(0.2)  # 等待窗口恢复
        # 将窗口置顶
        win32gui.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW | SWP_NOACTIVATE)
    except Exception as e:
        raise Exception(f"置顶窗口 {hwnd} 时出错: {e}") from e


def unset_top_window(hwnd: int):
    """
    将传入的窗口句柄设置为非置顶状态。传入的句柄无效则不做任何事。

    :param hwnd: 窗口句柄 (整数)
    :raises ``Exception``: 取消置顶窗口失败
    """
    if not is_window_handler_exist(hwnd):
        return

    try:
        win32gui.SetWindowPos(
            hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW | SWP_NOACTIVATE
        )
    except Exception as e:
        raise Exception(f"取消置顶窗口 {hwnd} 时出错: {e}") from e


def get_document_fold_path() -> Path:
    """
    获取"我的文档"文件夹位置。

    :return: "我的文档"文件夹的 Path 对象
    """
    try:
        CSIDL_PERSONAL = 5  # My Documents
        SHGFP_TYPE_CURRENT = 0  # Get current, not default value
        buf = ctypes.create_unicode_buffer(ctypes.wintypes.MAX_PATH)
        ctypes.windll.shell32.SHGetFolderPathW(None, CSIDL_PERSONAL, None, SHGFP_TYPE_CURRENT, buf)
        documents_path = Path(buf.value)
    except Exception as e:
        logger.error(f'调用 Windows API 获取"我的文档"文件夹位置失败 ({e})，将返回默认路径。')
        documents_path = Path.home() / "Documents"

    return documents_path


def get_steam_exe_path() -> str | None:
    """
    从 Windows 注册表中获取 steam.exe 的路径。

    :return: steam.exe 的完整路径字符串。如果未找到，返回 None
    """
    try:
        # HKEY_CURRENT_USER\Software\Valve\Steam
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam")
        steam_path, _ = winreg.QueryValueEx(key, "SteamExe")
        winreg.CloseKey(key)
        return steam_path
    except FileNotFoundError:
        logger.error("错误: 找不到 Steam 的注册表项。请确保 Steam 已安装。")
        return None
    except Exception as e:
        logger.error(f"读取注册表时发生未知错误: {e}")
        return None


def get_system_proxy() -> str | None:
    """
    使用 urllib 获取系统代理。优先获取 HTTP 代理，其次是 SOCKS 代理。

    :return: 代理字符串。如果未找到，返回 None
    """
    # getproxies_environment() 会错误地将 NODE_USE_ENV_PROXY 视为一个代理
    # 因此先将其从环境变量中移除, 获取系统代理后再还原
    node_env_proxy = os.environ.pop("NODE_USE_ENV_PROXY", None)
    try:
        system_proxy = getproxies()
    finally:
        if node_env_proxy is not None:
            os.environ["NODE_USE_ENV_PROXY"] = node_env_proxy

    # 由于 http 代理总能自动代理 dns, 因此优先使用 http 代理
    http_proxy = system_proxy.get("http", None)
    socks_proxy = system_proxy.get("socks", None)
    if http_proxy:
        return http_proxy
    elif socks_proxy:
        return socks_proxy
    else:
        return None


def exec_command_detached(command_list: list):
    """
    以分离模式执行一个命令行指令。

    :param command: 命令列表，例如 ["my_app.exe", "-arg1", "val1"]
    :raises ``Exception``: 启动命令失败
    """
    try:
        # subprocess.Popen 可以避免阻塞主进程
        # CREATE_BREAKAWAY_FROM_JOB 使主程序退出时不会关闭子进程
        subprocess.Popen(
            command_list,
            shell=False,
            creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB,
            close_fds=True,
        )
    except Exception as e:
        raise Exception(f"执行命令 '{' '.join(command_list)}' 失败: {e}") from e
