"""只在本机后台模式运行原版的光标回跳保护。"""

from src.nono.input_modes import PostMessageTestInteraction
from src.task.MouseResetTask import MouseResetTask as UpstreamMouseResetTask


class MouseResetTask(UpstreamMouseResetTask):
    def mouse_reset(self):
        interaction = self.executor.interaction
        if not self.enabled or not isinstance(interaction, PostMessageTestInteraction):
            self.mouse_pos = None
            return
        if interaction is not getattr(self, '_last_input', None):
            self._last_input = interaction
            self.mouse_pos = None
        if interaction.hwnd_window.is_foreground():
            self.mouse_pos = None
            self.post_mouse_reset(.1)
            return
        super().mouse_reset()
