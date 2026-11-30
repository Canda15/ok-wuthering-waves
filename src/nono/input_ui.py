"""复用原版连接弹窗，在本机模式下显示 NoNo 选项及单次通知按钮。"""

import win32gui

from ok import og
from ok.core.notifications import alert_error
from ok.device.DeviceManager import CHILD_SESSION
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.shell import connection, run_bar

from src.nono.input_modes import NonoInteraction, PostMessageTestInteraction, send_activation
from src.nono.input_support import local_window


class NonoConnectionPopover(connection.ConnectionPopover):
    def __init__(self, parent):
        super().__init__(parent)
        self.activation_button = Button('发送伪激活通知', size='small')
        self.layout().insertWidget(self.layout().indexOf(self.interaction_group) + 1, self.activation_button)
        self.activation_button.clicked.connect(self._notify_game)

    def _refresh_device_state(self):
        super()._refresh_device_state()
        window = local_window(og.device_manager)
        self.activation_button.setVisible(window is not None)
        self.activation_button.setEnabled(bool(window and window.hwnd and win32gui.IsWindow(window.hwnd)))

    def _notify_game(self):
        window = local_window(og.device_manager)
        try:
            send_activation(window.hwnd if window else 0)
        except (RuntimeError, OSError) as error:
            alert_error(str(error))


def install_connection_controls():
    original = connection.interaction_options

    def interaction_options(manager, device):
        options, index, names = original(manager, device)
        if device['device'] != 'windows' or NonoInteraction.__name__ not in names:
            return options, index, names
        labels = {
            NonoInteraction.__name__: ('NoNo 前台', '使用系统键鼠操作前台游戏', None),
            PostMessageTestInteraction.__name__: ('后台测试', '向游戏窗口发送键鼠消息', None),
        }
        child_session = manager.uses_child_session()
        visible = [(name, labels.get(name, option)) for name, option in zip(names, options)
                   if (name == CHILD_SESSION) == child_session]
        filtered_names = [name for name, _ in visible]
        selected = names[index]
        return ([option for _, option in visible],
                filtered_names.index(selected) if selected in filtered_names else 0, filtered_names)

    connection.interaction_options = interaction_options
    run_bar.ConnectionPopover = NonoConnectionPopover
