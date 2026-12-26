"""将本机模式接到官方的开始请求、执行器和连接选项。"""

from contextvars import ContextVar
from functools import wraps

import win32gui

from ok import og
from ok.core.start_controller import StartController
from ok.task.TaskExecutor import TaskExecutor
from ok.task.task import BaseTask
from ok.ui.qt.Communicate import communicate

from src.nono.input_modes import NonoInteraction, PostMessageTestInteraction


LOCAL_MODES = (NonoInteraction, PostMessageTestInteraction)
_global_start = ContextVar('nono_global_start', default=False)
_installed = False


def local_windows_selected(manager):
    device = manager.get_preferred_device()
    if not device or device['device'] != 'windows' or manager.uses_child_session():
        return False
    modes = (manager.windows_capture_config or {}).get('interaction', ())
    return isinstance(modes, (list, tuple)) and NonoInteraction in modes


def local_window(manager):
    return manager.hwnd_window if local_windows_selected(manager) else None


def start_on_request(original):
    @wraps(original)
    def start(controller, task=None, exit_after=False):
        executor = getattr(og, 'executor', None)
        if (task is not None and executor is not None and executor.paused and executor.current_task is not None
                and executor.current_task is not task and isinstance(executor.interaction, LOCAL_MODES)
                and executor.exclusive_owner is None):
            # 手动排队的新任务在自己的执行边界激活，暂停中的任务等用户主动恢复。
            if exit_after:
                task.exit_after_task = True
            controller._mark_task_enabled(task)
            communicate.starting_emulator.emit(True, None, 0)
            return True
        token = _global_start.set(task is None)
        try:
            return original(controller, task, exit_after)
        finally:
            _global_start.reset(token)
    return start


def connect_running_game(original):
    @wraps(original)
    def start_device(controller, initial_refresh_done=False):
        manager = og.device_manager
        if not local_windows_selected(manager):
            return original(controller, initial_refresh_done=initial_refresh_done)
        if not initial_refresh_done:
            manager.do_refresh(True)
        hwnd = getattr(manager.hwnd_window, 'hwnd', 0)
        if not hwnd or not win32gui.IsWindow(hwnd):
            communicate.starting_emulator.emit(True, '请先手动打开游戏', 0)
            return False
        if _global_start.get() and isinstance(manager.interaction, LOCAL_MODES):
            manager.interaction.prepare_start()
        ready = controller._wait_until_device_ready(refresh_first=False)
        if ready:
            # 本机只连接已有窗口，连接成功后仍由框架应用用户指定的窗口尺寸。
            controller.resize_to_requested_size()
            communicate.starting_emulator.emit(True, None, 0)
        return ready
    return start_device


def prepare_task_input(original):
    @wraps(original)
    def prepare(executor, is_trigger_task):
        interaction = executor.interaction
        if not isinstance(interaction, LOCAL_MODES):
            return original(executor, is_trigger_task)
        # 此处覆盖正常队列和显式 MCP run_task。MCP 截图也走这里，但没有当前任务。
        if not is_trigger_task and executor.current_task is not None:
            interaction.prepare_start()
            executor.reset_scene(check_enabled=False)
    return prepare


def resume_task_input(original):
    @wraps(original)
    def resume(task):
        interaction = task.executor.interaction
        if task.enabled and task.paused and isinstance(interaction, LOCAL_MODES):
            interaction.prepare_start()
            task.executor.reset_scene(check_enabled=False)
        return original(task)
    return resume


def pause_task_input(original):
    @wraps(original)
    def pause(executor, task=None):
        result = original(executor, task)
        if isinstance(executor.interaction, NonoInteraction):
            executor.interaction.release_all()
        return result
    return pause


def current_task_frame(original):
    @wraps(original)
    def frame(executor):
        mode = executor.interaction
        if isinstance(mode, NonoInteraction) and executor.current_task is not None and executor.is_executor_thread():
            mode.wait_foreground()
        return original(executor)
    return frame


def configure_inputs(config):
    """应用入口只安装一次。原版的子会话启动和浏览器输入仍按所选设备分派。"""
    global _installed
    config['windows']['interaction'] = list(LOCAL_MODES)
    for task in config.get('trigger_tasks', ()):
        if task[0] == 'src.task.MouseResetTask':
            task[0] = 'src.nono.input_tasks'
    if _installed:
        return
    from src.nono.input_ui import install_connection_controls
    install_connection_controls()
    StartController._do_start = start_on_request(StartController._do_start)
    StartController.start_device = connect_running_game(StartController.start_device)
    TaskExecutor._prepare_task_for_run = prepare_task_input(TaskExecutor._prepare_task_for_run)
    TaskExecutor.frame = property(current_task_frame(TaskExecutor.frame.fget))
    BaseTask.unpause = resume_task_input(BaseTask.unpause)
    TaskExecutor.pause = pause_task_input(TaskExecutor.pause)
    _installed = True
