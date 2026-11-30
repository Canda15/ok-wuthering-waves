"""本机输入后端，坐标和等待时序沿用发行版的 Windows 实现。"""

import ctypes
import threading
import time

import win32con
import win32gui
import win32process
import win32api
from pywintypes import error as WindowsError
from pynput import keyboard, mouse

from ok.device.interaction_methods.post_message import PostMessageInteraction
from ok.device.interaction_methods.pynput import PynputInteraction
from ok.task.exceptions import TaskDisabledException


def send_activation(hwnd):
    """手动和任务开始时共用一次窗口通知，系统前台保持原状。"""
    if not hwnd or not win32gui.IsWindow(hwnd):
        raise RuntimeError('请先手动打开游戏')
    try:
        win32gui.PostMessage(hwnd, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0)
    except WindowsError as error:
        raise RuntimeError(f'发送伪激活通知失败，系统错误码 {error.winerror}') from error


def _retire_monitors(window):
    # 上游切换输入类时替换实例，不销毁原实例。窗口监视器必须随选项一起切换。
    for monitor in tuple(window.visible_monitors):
        if isinstance(monitor, (NonoInteraction, PostMessageTestInteraction)):
            monitor.on_destroy()


class PostMessageTestInteraction(PostMessageInteraction):
    focus_epoch = 0

    def __init__(self, capture, hwnd_window):
        _retire_monitors(hwnd_window)
        super().__init__(capture, hwnd_window)

    def prepare_start(self):
        send_activation(self.hwnd_window.hwnd)

    def try_activate(self, force=False):
        # 原版的普通鼠标、文字和按键在这里补发激活；NoNo 只在开始或手动按钮发送。
        pass

    def activate(self, hwnd=None):
        # WWOneTimeTask 也会直接要求激活，包括已处于运行中的内层任务。
        pass

    def on_destroy(self):
        if self in self.hwnd_window.visible_monitors:
            self.hwnd_window.visible_monitors.remove(self)


class NonoInteraction(PynputInteraction):
    def __init__(self, capture, hwnd_window):
        _retire_monitors(hwnd_window)
        super().__init__(capture, hwnd_window)
        self._lock = threading.RLock()
        self._held = {}
        self._focused = hwnd_window.is_foreground()
        self.focus_epoch = 0
        self._fresh_epoch = 0
        hwnd_window.visible_monitors.append(self)

    def on_run(self):
        # 框架在启用和执行同一任务时都调用 on_run，实际切前台只在开始入口执行。
        pass

    def prepare_start(self):
        window = self.hwnd_window
        if window.is_foreground() or (window.bring_to_front() and window.is_foreground()):
            return
        # 开始可能由后台热键或计划任务发起。只在这次显式请求中临时关联前台输入队列。
        foreground = win32gui.GetForegroundWindow()
        foreground_thread = win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
        own_thread = win32api.GetCurrentThreadId()
        joined = foreground_thread and foreground_thread != own_thread and ctypes.windll.user32.AttachThreadInput(
            own_thread, foreground_thread, True)
        try:
            focused = window.bring_to_front() and window.is_foreground()
        finally:
            if joined:
                ctypes.windll.user32.AttachThreadInput(own_thread, foreground_thread, False)
        if not focused:
            raise RuntimeError('无法将游戏窗口切到前台')

    def release_all(self):
        with self._lock:
            for key, controller in tuple(self._held.items()):
                controller.release(key)
                del self._held[key]

    def on_visible(self, visible):
        with self._lock:
            if not visible and self._focused:
                self.focus_epoch += 1
                self.release_all()
            self._focused = visible

    def on_destroy(self):
        self.release_all()
        if self in self.hwnd_window.visible_monitors:
            self.hwnd_window.visible_monitors.remove(self)

    def should_capture(self):
        visible = self.hwnd_window.is_foreground()
        self.on_visible(visible)
        return visible

    def wait_foreground(self):
        """焦点回来后让下一步使用新画面；等待期间仍响应停任务和退出。"""
        executor = self.hwnd_window.device_manager.executor
        while True:
            if (self.hwnd_window.app_exit_event.is_set() or self.hwnd_window.stop_event.is_set()
                    or executor.interaction is not self):
                raise TaskDisabledException()
            executor.check_enabled(check_pause=False)
            if self.should_capture():
                epoch = self.focus_epoch
                if self._fresh_epoch != epoch:
                    self._fresh_epoch = epoch
                    if executor.next_frame() is None or epoch != self.focus_epoch:
                        self._fresh_epoch = -1
                        continue
                return epoch
            self.hwnd_window.app_exit_event.wait(.05)

    def _perform(self, epoch, action, *args):
        # 焦点变化与持键释放串行。中断的长按或拖动不会在另一个窗口补发剩余动作。
        with self._lock:
            visible = self.hwnd_window.is_foreground()
            self.on_visible(visible)
            if not visible or self.focus_epoch != epoch:
                return False
            action(*args)
            return True

    def _press(self, controller, key):
        controller.press(key)
        self._held[key] = controller

    def _release(self, key):
        with self._lock:
            controller = self._held.get(key)
            if controller is not None:
                controller.release(key)
                del self._held[key]

    def send_key_down(self, key):
        epoch = self.wait_foreground()
        controller, key = self._key_controller(key)
        self._perform(epoch, self._press, controller, key)

    def send_key_up(self, key):
        _, key = self._key_controller(key)
        self._release(key)

    def send_key(self, key, down_time=.01):
        self.send_key_down(key)
        try:
            time.sleep(down_time)
        finally:
            self.send_key_up(key)

    def input_text(self, text):
        controller = keyboard.Controller()
        epoch = self.wait_foreground()
        for character in text:
            if not self._perform(epoch, controller.type, character):
                break

    def _position(self, controller, epoch, position):
        return self._perform(epoch, setattr, controller, 'position', position)

    def _mouse_down(self, controller, epoch, x, y, key):
        if x != -1 and y != -1:
            if not self._position(controller, epoch, self.capture.get_abs_cords(x, y)):
                return False
            time.sleep(.02)
        return self._perform(epoch, self._press, controller, self.get_mouse_button(key))

    def mouse_down(self, x=-1, y=-1, name=None, key='left'):
        return self._mouse_down(mouse.Controller(), self.wait_foreground(), x, y, key)

    def mouse_up(self, key='left'):
        self._release(self.get_mouse_button(key))

    def click(self, x=-1, y=-1, move_back=False, name=None, down_time=.01, move=False, key='left'):
        epoch = self.wait_foreground()
        controller = mouse.Controller()
        original = controller.position if move_back else None
        if self._mouse_down(controller, epoch, x, y, key):
            try:
                time.sleep(down_time)
            finally:
                self.mouse_up(key)
            if original is not None:
                self._position(controller, epoch, original)

    def move(self, x, y):
        self._position(mouse.Controller(), self.wait_foreground(), self.capture.get_abs_cords(x, y))

    def scroll(self, x, y, scroll_amount):
        epoch = self.wait_foreground()
        controller = mouse.Controller()
        if self._position(controller, epoch, self.capture.get_abs_cords(x, y)):
            time.sleep(.001)
            for _ in range(abs(scroll_amount)):
                if not self._perform(epoch, controller.scroll, 0, 1 if scroll_amount > 0 else -1):
                    return
                time.sleep(.001)
            time.sleep(.02)

    def swipe(self, x1, y1, x2, y2, duration, settle_time=0):
        epoch = self.wait_foreground()
        controller = mouse.Controller()
        start = self.capture.get_abs_cords(x1, y1)
        end = self.capture.get_abs_cords(x2, y2)
        if not self._position(controller, epoch, start):
            return
        time.sleep(.1)
        if not self._perform(epoch, self._press, controller, mouse.Button.left):
            return
        try:
            steps = max(1, int(duration / 100))
            for i in range(steps):
                position = tuple(a + int(i * (b - a) / steps) for a, b in zip(start, end))
                if not self._position(controller, epoch, position):
                    return
                time.sleep(.01)
            self._position(controller, epoch, end)
        finally:
            self._release(mouse.Button.left)
