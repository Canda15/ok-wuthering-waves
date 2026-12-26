import ctypes
import os
import threading
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import win32api
import win32con
import win32gui
import win32process

from ok.task.TaskExecutor import TaskExecutor
from ok.task.exceptions import TaskDisabledException

from src.nono import input_support
from src.nono.input_modes import NonoInteraction, PostMessageTestInteraction
from src.nono.input_tasks import MouseResetTask


class TestStartPolicy(unittest.TestCase):
    def test_missing_local_game_is_detected_before_any_launch(self):
        manager = Mock()
        manager.windows_capture_config = {'interaction': [NonoInteraction, PostMessageTestInteraction]}
        manager.get_preferred_device.return_value = {'device': 'windows'}
        manager.uses_child_session.return_value = False
        manager.hwnd_window = None
        original = Mock(return_value=True)
        start = input_support.connect_running_game(original)
        with patch.object(input_support, 'og', SimpleNamespace(device_manager=manager)):
            self.assertFalse(start(Mock(), initial_refresh_done=True))
            original.assert_not_called()
            manager.uses_child_session.return_value = True
            self.assertTrue(start(Mock(), initial_refresh_done=True))
            manager.get_preferred_device.return_value = {'device': 'browser'}
            self.assertTrue(start(Mock(), initial_refresh_done=True))
        self.assertEqual(original.call_count, 2)

    def test_existing_local_window_applies_requested_size_only_when_ready(self):
        manager, controller, original = Mock(), Mock(), Mock()
        manager.windows_capture_config = {'interaction': [NonoInteraction, PostMessageTestInteraction]}
        manager.get_preferred_device.return_value = {'device': 'windows'}
        manager.uses_child_session.return_value = False
        manager.hwnd_window.hwnd = 1
        controller._wait_until_device_ready.side_effect = [False, True]
        start = input_support.connect_running_game(original)
        with patch.object(input_support, 'og', SimpleNamespace(device_manager=manager)), \
                patch.object(win32gui, 'IsWindow', return_value=True):
            self.assertFalse(start(controller))
            controller.resize_to_requested_size.assert_not_called()
            self.assertTrue(start(controller))
            controller.resize_to_requested_size.assert_called_once_with()
        original.assert_not_called()

    def test_resume_and_screenshot_do_not_share_a_start(self):
        interaction = Mock(spec=PostMessageTestInteraction)
        executor = SimpleNamespace(interaction=interaction, current_task=None, reset_scene=Mock())
        prepare = input_support.prepare_task_input(Mock())
        prepare(executor, False)
        executor.current_task = object()
        prepare(executor, True)
        interaction.prepare_start.assert_not_called()
        prepare(executor, False)
        resume = input_support.resume_task_input(Mock())
        resume(SimpleNamespace(executor=executor, enabled=False, paused=True))
        resume(SimpleNamespace(executor=executor, enabled=True, paused=True))
        self.assertEqual(interaction.prepare_start.call_count, 2)

    def test_queued_request_does_not_resume_paused_game(self):
        mode = Mock(spec=NonoInteraction)
        executor = SimpleNamespace(interaction=mode, current_task=object(), paused=True, exclusive_owner=None)
        controller, original, queued = Mock(), Mock(), Mock()
        with patch.object(input_support, 'og', SimpleNamespace(executor=executor)):
            self.assertTrue(input_support.start_on_request(original)(controller, queued, exit_after=True))
        controller._mark_task_enabled.assert_called_once_with(queued)
        self.assertTrue(queued.exit_after_task)
        original.assert_not_called()
        mode.prepare_start.assert_not_called()

    def test_normal_and_child_sessions_show_their_own_input_options(self):
        from ok.device.DeviceManager import CHILD_SESSION, DeviceManager
        from src.nono.input_support import configure_inputs
        configure_inputs({'windows': {}, 'trigger_tasks': []})
        from ok.ui.qt.shell.connection import interaction_options

        manager = DeviceManager.__new__(DeviceManager)
        device = {'device': 'windows'}
        manager.get_preferred_device = lambda: device
        manager.child_session_config = {'resolution': (1920, 1080)}
        manager.windows_capture_config = {'interaction': [NonoInteraction, PostMessageTestInteraction]}
        manager.config = {'interaction': PostMessageTestInteraction.__name__, 'capture': 'WGC'}
        options, current, names = interaction_options(manager, device)
        self.assertEqual([name for name, _, _ in options], ['NoNo 前台', '后台测试'])
        self.assertEqual(names[current], PostMessageTestInteraction.__name__)
        manager.config.update(capture=CHILD_SESSION, interaction=CHILD_SESSION)
        self.assertEqual(interaction_options(manager, device)[2], [CHILD_SESSION])


class TestForegroundPreparation(unittest.TestCase):
    def make_executor(self, focused=False):
        # 保留真实执行器的开始、帧缓存和取消检查，只替换窗口与捕获，避免占用桌面输入。
        input_support.configure_inputs({'windows': {}, 'trigger_tasks': []})
        executor = TaskExecutor.__new__(TaskExecutor)
        executor.current_job = None
        executor.current_task = SimpleNamespace(_enabled=True)
        executor.thread = threading.current_thread()
        executor.paused = False
        executor.debug_mode = False
        executor.exit_event = threading.Event()
        executor._exclusive_owner = None
        executor._frame = None
        executor.scene = None
        executor.blur_overlay_processor = None
        capture = SimpleNamespace(connected=lambda: True, get_frame=Mock(return_value=np.zeros((2, 2, 3))))
        manager = SimpleNamespace(executor=executor, capture_method=capture,
                                  get_preferred_device=lambda: {'device': 'windows'})
        window = SimpleNamespace(
            visible_monitors=[], app_exit_event=executor.exit_event, stop_event=threading.Event(),
            device_manager=manager, is_foreground=Mock(return_value=focused), bring_to_front=Mock(),
        )
        manager.interaction = NonoInteraction(capture, window)
        executor.device_manager = manager
        self.addCleanup(manager.interaction.on_destroy)
        return executor, window, capture

    def test_start_waits_for_focus_after_activation_request(self):
        for accepted in (True, False):
            with self.subTest(accepted=accepted):
                executor, window, capture = self.make_executor()
                window.bring_to_front.return_value = accepted
                executor._frame = object()
                executor._prepare_task_for_run(False)
                window.bring_to_front.assert_called_once_with()

                def focus_after_wait(_):
                    self.assertEqual(wait.call_count, 1)
                    capture.get_frame.assert_not_called()
                    window.is_foreground.return_value = True

                with patch.object(window.app_exit_event, 'wait', side_effect=focus_after_wait) as wait:
                    self.assertIs(executor.frame, capture.get_frame.return_value)
                wait.assert_called_once_with(.05)
                capture.get_frame.assert_called_once()
                window.bring_to_front.assert_called_once_with()

    def test_focus_wait_can_be_cancelled(self):
        for reason in ('task', 'window', 'exit'):
            with self.subTest(reason=reason):
                executor, window, capture = self.make_executor()
                window.bring_to_front.return_value = False
                executor._prepare_task_for_run(False)

                def cancel_after_wait(_):
                    self.assertEqual(wait.call_count, 1)
                    if reason == 'task':
                        executor.current_task._enabled = False
                    elif reason == 'window':
                        window.stop_event.set()
                    else:
                        window.app_exit_event.set()

                with patch.object(window.app_exit_event, 'wait', side_effect=cancel_after_wait) as wait:
                    with self.assertRaises(TaskDisabledException):
                        _ = executor.frame
                capture.get_frame.assert_not_called()
                window.bring_to_front.assert_called_once_with()

    def test_focus_return_releases_held_input_and_replaces_cached_frame(self):
        executor, window, capture = self.make_executor(focused=True)
        mode = executor.interaction
        controller = Mock()
        mode._held['f24'] = controller
        executor._frame = object()
        window.is_foreground.return_value = False

        def focus_after_wait(_):
            self.assertEqual(wait.call_count, 1)
            controller.release.assert_called_once_with('f24')
            capture.get_frame.assert_not_called()
            window.is_foreground.return_value = True

        with patch.object(window.app_exit_event, 'wait', side_effect=focus_after_wait) as wait:
            self.assertIs(executor.frame, capture.get_frame.return_value)
        self.assertFalse(mode._held)
        capture.get_frame.assert_called_once()
        window.bring_to_front.assert_not_called()


@contextmanager
def native_windows():
    """两个本进程窗口分别模拟游戏和工作窗口，退出时恢复桌面焦点和鼠标位置。"""
    previous = win32gui.GetForegroundWindow()
    cursor = win32api.GetCursorPos()
    messages = []
    wc = win32gui.WNDCLASS()
    wc.lpszClassName = f'NoNoInputTest{os.getpid()}'
    wc.hInstance = win32api.GetModuleHandle(None)

    def recv(hwnd, msg, wparam, lparam):
        messages.append((hwnd, msg, wparam, lparam))
        # 受控目标自行处理激活，不让默认窗口过程把测试通知再次转发为焦点动作。
        if msg == win32con.WM_ACTIVATE:
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    wc.lpfnWndProc = recv
    atom = win32gui.RegisterClass(wc)
    handles = []
    try:
        for label in ('游戏输入验证', '前台切换验证'):
            hwnd = win32gui.CreateWindowEx(win32con.WS_EX_TOOLWINDOW, atom, label,
                                           win32con.WS_POPUP, 45, 40, 640, 360,
                                           0, 0, wc.hInstance, None)
            handles.append(hwnd)
        yield handles[0], handles[1], messages
    finally:
        for hwnd in reversed(handles):
            win32gui.DestroyWindow(hwnd)
        win32gui.UnregisterClass(atom, wc.hInstance)
        if previous and win32gui.IsWindow(previous) and win32gui.GetForegroundWindow() != previous:
            ctypes.windll.user32.SetForegroundWindow(previous)
        if win32api.GetCursorPos() != cursor:
            ctypes.windll.user32.SetCursorPos(*cursor)


def pump():
    end = time.monotonic() + .09
    while time.monotonic() < end:
        win32gui.PumpWaitingMessages()
        time.sleep(.003)


def window_model(hwnd):
    executor = SimpleNamespace(check_enabled=Mock(), next_frame=Mock(return_value=object()))
    manager = SimpleNamespace(executor=executor, get_preferred_device=lambda: {'device': 'windows'},
                              uses_child_session=lambda: False, windows_capture_config={'interaction': [NonoInteraction]})
    window = SimpleNamespace(
        hwnd=hwnd, top_hwnd=hwnd, visible_monitors=[], hwnds=[],
        app_exit_event=threading.Event(), stop_event=threading.Event(),
        device_manager=manager, is_foreground=lambda: win32gui.GetForegroundWindow() == hwnd,
        get_top_window_cords=lambda x, y: (x, y), exists=True, visible=False,
    )
    manager.hwnd_window = window
    executor.device_manager = manager
    executor.method = SimpleNamespace(width=640, height=360)
    capture = SimpleNamespace(get_abs_cords=lambda x, y: win32gui.ClientToScreen(hwnd, (x, y)))
    return window, capture, executor


class TestNativeWindowInput(unittest.TestCase):
    def test_background_start_input_and_manual_notification(self):
        with native_windows() as (hwnd, other, messages):
            window, capture, executor = window_model(hwnd)
            mode = PostMessageTestInteraction(capture, window)
            executor.interaction = mode
            executor.current_task = object()
            executor.reset_scene = Mock()
            before = win32gui.GetForegroundWindow()
            messages.clear()
            input_support.prepare_task_input(Mock())(executor, False)
            mode.send_key('A')
            mode.click(20, 25, move=True)
            mode.input_text('A')
            mode.activate()
            mode.on_run()
            pump()
            self.assertEqual(sum(target == hwnd and msg == win32con.WM_ACTIVATE
                                 for target, msg, _, _ in messages), 1)
            input_support.resume_task_input(Mock())(
                SimpleNamespace(executor=executor, enabled=True, paused=True))
            pump()
            self.assertEqual(sum(target == hwnd and msg == win32con.WM_ACTIVATE
                                 for target, msg, _, _ in messages), 2)
            from PySide6.QtWidgets import QApplication, QWidget
            from src.nono import input_ui
            app = QApplication.instance() or QApplication([])
            owner = QWidget()
            with patch.object(input_ui, 'og', SimpleNamespace(device_manager=window.device_manager)):
                popover = input_ui.NonoConnectionPopover(owner)
                popover.activation_button.click()
            owner.close()
            app.processEvents()
            pump()
            received = [(msg, wp, lp) for target, msg, wp, lp in messages if target == hwnd]
            self.assertEqual(sum(msg == win32con.WM_ACTIVATE for msg, _, _ in received), 3)
            self.assertIn((win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, win32api.MAKELONG(20, 25)), received)
            self.assertIn((win32con.WM_CHAR, ord('A'), 0), received)
            self.assertIn(win32con.WM_KEYUP, [msg for msg, _, _ in received])
            self.assertEqual(win32gui.GetForegroundWindow(), before)

    @unittest.skipUnless(os.environ.get('NONO_NATIVE_INPUT_TESTS') == '1', '显式启用独立窗口的桌面输入验证')
    def test_focus_release_fresh_frame_and_cursor_restore(self):
        with native_windows() as (hwnd, other, messages):
            def focus(target):
                win32gui.ShowWindow(target, win32con.SW_SHOWNOACTIVATE)
                # 命令行自身未必拥有桌面焦点，暂时关联输入队列，把焦点交给测试自己的窗口。
                active_thread = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())[0]
                own_thread = win32api.GetCurrentThreadId()
                joined = active_thread != own_thread and ctypes.windll.user32.AttachThreadInput(
                    own_thread, active_thread, True)
                try:
                    ctypes.windll.user32.SetForegroundWindow(target)
                    ctypes.windll.user32.SetFocus(target)
                finally:
                    if joined:
                        ctypes.windll.user32.AttachThreadInput(own_thread, active_thread, False)
                pump()
                self.assertEqual(win32gui.GetForegroundWindow(), target)
                return True

            focus(other)
            window, capture, executor = window_model(hwnd)
            mode = NonoInteraction(capture, window)
            executor.interaction = mode
            window.bring_to_front = lambda: focus(hwnd)
            mode.prepare_start()
            pump()
            mode.send_key_down('f24')
            mode.mouse_down(20, 22)
            try:
                pump()
                self.assertTrue(win32api.GetAsyncKeyState(win32con.VK_F24) & 0x8000)
                self.assertTrue(win32api.GetAsyncKeyState(win32con.VK_LBUTTON) & 0x8000)
                focus(other)
                self.assertFalse(mode.should_capture())
                pump()
                self.assertFalse(win32api.GetAsyncKeyState(win32con.VK_F24) & 0x8000)
                self.assertFalse(win32api.GetAsyncKeyState(win32con.VK_LBUTTON) & 0x8000)
                focus(hwnd)
                mode.click(25, 30)
                pump()
                self.assertEqual(mode.focus_epoch, 1)
                executor.next_frame.assert_called_once()
                self.assertTrue(any(target == hwnd and msg == win32con.WM_LBUTTONUP
                                    and lp == win32api.MAKELONG(25, 30) for target, msg, _, lp in messages))
            finally:
                mode.on_destroy()

            focus(other)
            background = PostMessageTestInteraction(capture, window)
            executor.interaction = background
            guard = MouseResetTask.__new__(MouseResetTask)
            guard._enabled = True
            guard._executor = executor
            guard.post_mouse_reset = Mock()
            start = capture.get_abs_cords(20, 50)
            center = capture.get_abs_cords(320, 180)
            win32api.SetCursorPos(start)
            guard.mouse_reset()
            win32api.SetCursorPos(center)
            guard.mouse_reset()
            self.assertEqual(win32api.GetCursorPos(), start)
            self.assertEqual(win32gui.GetForegroundWindow(), other)
