import re
from dataclasses import dataclass
from enum import Enum, auto
from time import monotonic

from src.nono.input_modes import NonoInteraction, PostMessageTestInteraction
from ok.task.exceptions import (
    FinishedException,
    TaskDisabledException,
    WaitFailedException,
)
from ok.third_party.paperclip import PyperclipException
from src.task.BaseWWTask import BaseWWTask
from src.task.task_icons import task_icon
from src.task.WWOneTimeTask import WWOneTimeTask

REDEMPTION_CODES = 'Redemption Codes'
_PENDING = '待兑换'
_NOT_SUBMITTED = '未提交'
_DUPLICATE = '本批次重复，已跳过'
_UNCONFIRMED = '结果未确认'
_RATE_LIMITED = '提交受限'
_RESULT_AREA = (.23, .14, .77, .72)
_FIELD_AREA = (.249, .445, .72, .501)
_WRENCH = 'redeem_settings_wrench'
_WRENCH_ACTIVE = 'redeem_settings_wrench_active'
_PASTE_ICON = 'redeem_dialog_paste'
_SUBMIT_INTERVAL = 5.0
_RATE_LIMIT_RETRIES = 2
_RATE_LIMIT_FALLBACK = 8.0
_RATE_LIMIT_PREFIX = r'(?:兑换(?:操作)?|操作|请求)(?:(?:过于|太)?频繁|过快|太快)[，,。!！：:\s]*'
_RATE_LIMIT = re.compile(
    rf'(?:兑换失败[，,。!！：:\s]*)?(?:{_RATE_LIMIT_PREFIX})?'
    r'(?:请(?:等待|于|在)?)?\s*(?P<seconds>[0-9０-９]{1,4}|[零一二三四五六七八九十两百几]+)\s*'
    r'秒(?:钟)?(?:后(?:再(?:次)?)?|再(?:次)?)(?:重试|尝试|试|兑换)[。.!！\s]*')
_RATE_LIMIT_VAGUE = re.compile(
    rf'{_RATE_LIMIT_PREFIX}请?(?:稍后|稍等)再?(?:重试|尝试|试|兑换)[。.!！\s]*')
# 给共享推送渠道的标题和格式留余量，中文按 UTF-8 字节计。
_NOTICE_LIMIT = 1800
_VERDICTS = (
    ('兑换成功', re.compile(r'^兑换成功(?=$|[，,。.!！：:\s])')),
    ('已兑换', re.compile(
        r'^(?:(?:该|此)?(?:兑换码|礼包码)(?:已|已经|已被)(?:兑换|使用|领取)(?:过)?'
        r'|(?:已|已经)兑换(?:过)?|请勿重复兑换)(?=$|[，,。.!！：:\s])')),
    ('兑换失败', re.compile(
        r'^(?:兑换失败|(?:该|此)?(?:兑换码|礼包码)(?:有误|无效|错误|不存在|已过期|已失效)'
        r'|无效(?:的)?兑换码)(?=$|[，,。.!！：:\s])')),
)


class _Page(Enum):
    WORLD = auto()
    TERMINAL = auto()
    SETTINGS = auto()
    OTHER_SETTINGS = auto()
    DIALOG = auto()


class _PageChanged(Exception):
    """输入焦点发生变化，原来识别到的控件需要重新定位。"""


class _CodeNotVerified(WaitFailedException):
    """当前码未通过读回，尚未发送本次确认。"""


@dataclass
class _Code:
    line: int
    value: str
    status: str = _NOT_SUBMITTED
    detail: str = ''

    @property
    def label(self):
        return f'{self.line}. {self.value}'

    @property
    def result(self):
        if self.detail and self.detail != self.status:
            return f'{self.status}（{self.detail}）'
        return self.status

    def describe(self):
        return f'{self.label}：{self.result}'


class ManualRedeemCodeTask(WWOneTimeTask, BaseWWTask):
    support_multi_account = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = 'Redeem Gift Codes'
        self.default_config[REDEMPTION_CODES] = ''
        self.config_type[REDEMPTION_CODES] = {'type': 'text_edit'}
        self.icon = task_icon('settings')
        self._next_submission_at = 0.0

    def run(self):
        entries, seen = [], set()
        for line, text in enumerate(self.config[REDEMPTION_CODES].splitlines(), 1):
            if code := text.strip():
                entries.append(_Code(line, code, _DUPLICATE if code in seen else _NOT_SUBMITTED))
                seen.add(code)
        # 替换整个快照，避免任务页轮询时枚举到正在增删的字典项。
        self.info = {entry.label: entry.result if entry.status == _DUPLICATE else _PENDING for entry in entries}
        if not entries:
            self.log_info('请先填写兑换码，每行一个。')
            return

        stop_reason = '本批兑换提前停止'
        try:
            # 使用用户已选的电脑输入方式；后台仍由执行器完成单次激活及首帧准备。
            if not isinstance(self.executor.interaction, (NonoInteraction, PostMessageTestInteraction)):
                raise WaitFailedException('自动兑换码仅支持电脑客户端的前台键鼠和后台测试模式')
            super().run()
            start_page = self._wait_for_start_page()
            for entry in entries:
                if entry.status != _DUPLICATE:
                    self.info[entry.label] = '正在准备兑换'
                    self._redeem_one(entry)
                    try:
                        self._wait_after_result(entry)
                    except WaitFailedException as error:
                        if entry.status == _UNCONFIRMED:
                            raise WaitFailedException('兑换结果未确认，且无法恢复到可兑换页面') from error
                        raise
            self._leave_opened_pages(start_page)
            stop_reason = ''
        except (TaskDisabledException, FinishedException):
            stop_reason = '任务已停止'
            raise
        except Exception as error:
            stop_reason = str(error)
            # 3.0.15b2 在当前帧为空时会用上一帧保存异常截图；两处均可能含有兑换码和账号。
            self.executor.reset_scene(check_enabled=False)
            self.executor._last_frame = None
            raise
        finally:
            self._report(entries, stop_reason)

    def _require_epoch(self, epoch):
        if epoch != self.executor.interaction.focus_epoch:
            raise _PageChanged('兑换页面已更新，请重新定位')

    def _wait_for(self, read, message, time_out=4, settle_time=.18):
        epoch = self.executor.interaction.focus_epoch

        def current():
            self._require_epoch(epoch)
            value = read()
            self._require_epoch(epoch)
            return value

        value = self.wait_until(current, time_out=time_out, settle_time=settle_time)
        self._require_epoch(epoch)
        if not value:
            raise WaitFailedException(message)
        return value

    def _aim(self, locate, message, y_offset=.5, time_out=4):
        cursor = None

        def ready():
            nonlocal cursor
            epoch = self.executor.interaction.focus_epoch
            if not (box := locate()):
                cursor = None
                return None
            self._require_epoch(epoch)
            point = (box.x + box.width // 2, box.y + round(box.height * y_offset))
            # 移入后给控件激活时间；目标移位时重新移动，重新计时。
            if cursor is None or max(abs(a - b) for a, b in zip(point, cursor)) > max(2, self.height * .003):
                self.move(*point)
                cursor = point
                return None
            return point

        return self._wait_for(ready, message, time_out=time_out)

    def _click_at(self, point, name):
        if not self.click(*point, name=name):
            raise WaitFailedException(f'未能发送「{name}」点击')

    def _wrench(self, active=False):
        box = self._settings_wrench()
        expected = _WRENCH_ACTIVE if active else _WRENCH
        return box if box and box.name == expected else None

    def _settings_wrench(self):
        # 选中模板包含侧栏高亮；滚动时侧栏随列表上移，仍需在新高度识别。
        active = self.find_one(_WRENCH_ACTIVE, vertical_variance=.10, threshold=.90)
        return active or self.find_one(_WRENCH, vertical_variance=.10, threshold=.80)

    def _white_dialog_frame(self):
        frame = self.frame
        if frame is None:
            return None
        height, width = frame.shape[:2]
        # 先核对白色弹窗底板，不在终端或其它暗色页面搜索私有资料和控制文字。
        panel = frame[round(height * .305):round(height * .37):4,
                      round(width * .42):round(width * .62):4, :3]
        return frame if panel.size and (panel.min(axis=2) > 200).mean() >= .75 else None

    def _dialog_words(self):
        frame = self._white_dialog_frame()
        return self.ocr(.22, .29, .77, .67, frame=frame, threshold=.60) if frame is not None else []

    def _dialog_labels(self, words, locations):
        controls = {}
        for text, (left, right, top, bottom) in locations.items():
            matches = [box for box in words if box.name == text and
                       left < (box.x + box.width / 2) / self.width < right and
                       top < (box.y + box.height / 2) / self.height < bottom]
            if len(matches) != 1:
                return None
            controls[text] = matches[0]
        return controls

    def _dialog_controls(self, code=None):
        words = self._dialog_words()
        locations = {'兑换码': (.22, .38, .29, .38), '取消': (.24, .43, .57, .67), '确认': (.57, .76, .57, .67)}
        if not (controls := self._dialog_labels(words, locations)):
            return None
        if code is not None:
            # 与弹窗的三个标记使用同一帧，逐字核对实际输入，避免截断、残留和大小写错误。
            left, top, right, bottom = _FIELD_AREA
            values = [box.name for box in words if
                      left < (box.x + box.width / 2) / self.width < right and
                      top < (box.y + box.height / 2) / self.height < bottom]
            if values != [code]:
                return None
        return controls

    def _success_prompt_button(self):
        # 成功提示和兑换输入框都有「确认」；只接受同帧的提示标题、成功文案和邮件说明。
        locations = {
            '兑换提示': (.22, .38, .29, .38),
            '兑换成功': (.39, .61, .42, .48),
            '请前往邮箱领取奖励': (.37, .65, .48, .55),
            '确认': (.57, .76, .57, .67),
        }
        controls = self._dialog_labels(self._dialog_words(), locations)
        return controls['确认'] if controls else None

    def _page(self):
        # 设置页标记可透过半透明背景出现，优先识别居中的兑换弹窗。
        if self._white_dialog_frame() is not None:
            return _Page.DIALOG if self._dialog_controls() else None
        if settings := self._settings_page():
            return settings
        if self.find_one('esc_setting'):
            return _Page.TERMINAL
        if self.in_world():
            return _Page.WORLD
        return None

    def _wait_for_start_page(self):
        while True:
            try:
                return self._wait_for(self._page, '未识别到兑换相关页面，请从游戏大世界启动任务')
            except _PageChanged:
                self.next_frame()

    def _entry_button(self):
        if not self._wrench(active=True):
            return None
        words = self.ocr(.105, .18, .93, .91, match=re.compile(r'^(兑换码|兑换)$'), threshold=.65)
        labels = [box for box in words if box.name == '兑换码' and box.x < self.width * .4]
        buttons = [box for box in words if box.name == '兑换' and box.x > self.width * .5]
        pairs = [button for label in labels for button in buttons
                 if abs(label.y + label.height / 2 - button.y - button.height / 2) <= max(label.height, button.height)]
        return pairs[0] if len(pairs) == 1 else None

    def _open_redeem_dialog(self):
        """从能确认的游戏页面导航到输入框，不提交兑换。"""
        while True:
            try:
                page = self._wait_for_start_page()
                if page is _Page.DIALOG:
                    return
                if page is _Page.WORLD:
                    self.send_key('esc')
                    self._wait_for(lambda: self.find_one('esc_setting'), '未看到终端的设置齿轮')
                    page = _Page.TERMINAL
                if page is _Page.TERMINAL:
                    # 识别框向上包含了部分边线；实测落点在框内偏下的齿轮中心。
                    self._click_at(self._aim(lambda: self.find_one('esc_setting'), '未能定位设置齿轮', .77), '设置')
                    page = self._wait_for(self._settings_page, '未确认进入设置界面')
                if page is _Page.SETTINGS:
                    self._click_at(self._aim(self._wrench, '未能定位其他设置页签'), '其他设置')
                    self._wait_for(lambda: self._wrench(active=True), '未确认打开其他设置')
                for _ in range(6):
                    epoch = self.executor.interaction.focus_epoch
                    entry = self._entry_button()
                    self._require_epoch(epoch)
                    if entry:
                        break
                    settings_active = self._wrench(active=True)
                    # 抓图本身可能等待失焦恢复，旧的扳手识别结果不能继续驱动滚动。
                    self._require_epoch(epoch)
                    if not settings_active:
                        raise WaitFailedException('设置页面已变化，停止查找兑换入口')
                    self.scroll_relative(.72, .70, -3)
                    self._wait_for(lambda: self._wrench(active=True), '滚动后未确认设置页面', settle_time=.30)
                self._click_at(self._aim(self._entry_button, '未能定位兑换码条目和同一行的兑换按钮'), '兑换')
                self._wait_for(self._dialog_controls, '未确认打开兑换输入框')
                return
            except _PageChanged:
                self.next_frame()

    def _settings_page(self):
        if box := self._settings_wrench():
            return _Page.OTHER_SETTINGS if box.name == _WRENCH_ACTIVE else _Page.SETTINGS
        return None

    def _clear_field(self):
        epoch = self.executor.interaction.focus_epoch

        def field():
            return self.box_of_screen(.25, .445, .38, .501) if self._dialog_controls() else None

        self._click_at(self._aim(field, '未能定位兑换码输入框'), '兑换码输入框')
        self._wait_for(self._dialog_controls, '输入前兑换弹窗已变化')
        self._require_epoch(epoch)
        try:
            self.send_key_down('ctrl')
            self._require_epoch(epoch)
            self.send_key('a')
        finally:
            self.send_key_up('ctrl')
        self._require_epoch(epoch)
        self.send_key('backspace')
        self._wait_for(self._dialog_controls, '清空后兑换弹窗已变化')
        self._require_epoch(epoch)

    def _paste_button(self):
        return self.find_one(_PASTE_ICON, threshold=.86) if self._dialog_controls() else None

    def _clipboard_matches(self, code):
        try:
            return self.clipboard() == code
        except (OSError, PyperclipException):
            return False

    def _try_paste_code(self, code):
        epoch = self.executor.interaction.focus_epoch
        try:
            point = self._aim(self._paste_button, '未能定位粘贴按钮', time_out=1.5)
            # 移入期间用户可能复制了别的内容。只读剪贴板，且点击之前再核对一次。
            if not self._clipboard_matches(code):
                return False
            self._require_epoch(epoch)
            self._click_at(point, '粘贴兑换码')
            self._wait_for(lambda: self._dialog_controls(code), '游戏粘贴后读回不一致', time_out=1.5)
            return True
        except WaitFailedException:
            # 成功与否都没有提交兑换；调用者会重新清空，避免直输接在错误内容后。
            return False

    def _enter_code(self, code):
        """定位输入框、清空并输入完整兑换码，读回确认但不提交。"""
        if not code.isprintable():
            raise _CodeNotVerified('兑换码含有不可输入的字符')
        while True:
            try:
                self._open_redeem_dialog()
                self._clear_field()
                if self._clipboard_matches(code):
                    if self._try_paste_code(code):
                        return
                    self._clear_field()
                # 上游 BaseTask.input_text 会把完整正文写进调试框；兑换码只传给已验证的输入后端。
                epoch = self.executor.interaction.focus_epoch
                self.executor.interaction.input_text(code)
                self._require_epoch(epoch)
                try:
                    self._wait_for(lambda: self._dialog_controls(code), '无法核对输入框中的完整兑换码')
                except WaitFailedException as error:
                    raise _CodeNotVerified(str(error)) from error
                return
            except _PageChanged:
                # 只恢复尚未提交的文本输入，重新定位并清空残留字符。
                self.next_frame()

    def _outcomes(self, code):
        found = set()
        for box in self.ocr(*_RESULT_AREA, threshold=.70):
            message = box.name.strip()
            if message == code:
                continue
            if _RATE_LIMIT.fullmatch(message) or _RATE_LIMIT_VAGUE.fullmatch(message):
                found.add((_RATE_LIMITED, message))
                continue
            for status, pattern in _VERDICTS:
                if pattern.match(message):
                    found.add((status, message))
        return found

    def _redeem_one(self, entry):
        for attempt in range(_RATE_LIMIT_RETRIES + 1):
            while (remaining := self._next_submission_at - monotonic()) > 0:
                try:
                    self.sleep(min(remaining, .25))
                except _PageChanged:
                    self.next_frame()
            try:
                self._submit_once(entry)
            except _CodeNotVerified as error:
                entry.detail = f'{entry.detail}；重试前：{error}' if entry.detail else str(error)
                self.info[entry.label] = entry.result
                return
            if entry.status != _RATE_LIMITED:
                self.info[entry.label] = entry.result
                return
            self._extend_cooldown(entry.detail)
            entry.status = '兑换失败'
            if attempt == _RATE_LIMIT_RETRIES:
                self.info[entry.label] = entry.result
                return
            self.info[entry.label] = f'限速，等待重试（{entry.detail}）'
            self._wait_after_result(entry)

    def _extend_cooldown(self, message):
        matched = _RATE_LIMIT.fullmatch(message)
        seconds = matched['seconds'] if matched else ''
        wait = _RATE_LIMIT_FALLBACK
        if seconds.isdecimal():
            wait = int(seconds)
        elif seconds and '几' not in seconds:
            digits = dict(zip('零一二三四五六七八九两', (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 2)))
            wait, digit = 0, None
            for char in seconds:
                if char in ('十', '百'):
                    wait += (digit if digit is not None else 1) * (10 if char == '十' else 100)
                    digit = None
                else:
                    digit = digits[char]
            wait += digit if digit is not None else 0
        # 多等少量时间避开服务端秒数显示取整；提示等待较长时不缩短。
        self._next_submission_at = max(self._next_submission_at, monotonic() + wait + .5)

    def _submit_once(self, entry):
        while True:
            try:
                self._enter_code(entry.value)

                def confirm():
                    if ((controls := self._dialog_controls(entry.value))
                            and not self._outcomes(entry.value) and not self._result_toast_visible()):
                        return controls['确认']
                    return None

                try:
                    point = self._aim(confirm, '提交前无法核对兑换码或界面仍有旧提示')
                except WaitFailedException as error:
                    # 未点击确认，跳过本条；外层仍要等旧提示消失并确认页面可用。
                    raise _CodeNotVerified(str(error)) from error
                break
            except _PageChanged:
                self.next_frame()

        # 在输入边界落下标记；此后无论发出了多少事件，都只观察结果。
        entry.status = _UNCONFIRMED
        entry.detail = ''
        self.info[entry.label] = '等待游戏结果'
        try:
            try:
                self._click_at(point, '确认兑换')
            finally:
                self._next_submission_at = monotonic() + _SUBMIT_INTERVAL
        except _PageChanged:
            self.next_frame()
        except WaitFailedException:
            self._save_unknown_result()
            raise

        while True:
            epoch = self.executor.interaction.focus_epoch
            try:
                result = self.wait_until(lambda: self._outcomes(entry.value), time_out=7, settle_time=0)
                self._require_epoch(epoch)
            except _PageChanged:
                self.next_frame()
                continue
            if result and len(result) == 1:
                entry.status, entry.detail = result.pop()
                return
            break
        self._save_unknown_result()

    def _result_toast_visible(self):
        frame = self.frame
        if frame is None:
            return False
        height, width = frame.shape[:2]
        # 即使没读懂短提示，也要等实测的红色提示条消失，不能将残留提示归给下一个码。
        region = frame[round(height * .385):round(height * .455):4,
                       round(width * .38):round(width * .66):4, :3].astype('int16')
        if not region.size:
            return False
        red = (region[:, :, 2] > region[:, :, 1] + 35) & (region[:, :, 2] > region[:, :, 0] + 30)
        return (red.mean(axis=1) > .55).sum() >= max(1, round(height * .008 / 4))

    def _wait_after_result(self, entry):
        def can_continue():
            if self._outcomes(entry.value) or self._result_toast_visible():
                return False
            if self._white_dialog_frame() is not None:
                return bool(self._dialog_controls())
            return self._settings_page() is _Page.OTHER_SETTINGS

        close_attempted = False

        def settled():
            if entry.status == '兑换成功' and not close_attempted and self._success_prompt_button():
                return '成功提示'
            return '可继续' if can_continue() else None

        while True:
            try:
                # 限速提醒可能持续到冷却期结束，界面恢复检查不能提前超时。
                time_out = max(6.0, self._next_submission_at - monotonic() + 1)
                state = self._wait_for(settled, '未回到可继续兑换的页面', time_out=time_out)
                if state == '成功提示':
                    point = self._aim(self._success_prompt_button, '未确认兑换成功提示的关闭按钮')
                    close_attempted = True
                    self._click_at(point, '关闭兑换提示')
                    self._wait_for(can_continue, '关闭成功提示后未回到可继续兑换的页面', time_out=6)
                return
            except _PageChanged:
                self.next_frame()

    def _leave_opened_pages(self, start_page):
        if start_page is _Page.DIALOG:
            return
        while True:
            try:
                page = self._wait_for_start_page()
                if page is _Page.DIALOG:
                    def cancel():
                        return controls['取消'] if (controls := self._dialog_controls()) else None

                    self._click_at(self._aim(cancel, '未能定位兑换弹窗取消按钮'), '取消')
                    page = self._wait_for(lambda: self._settings_page() if not self._dialog_controls() else None,
                                          '未确认关闭兑换弹窗', settle_time=.35)
                if start_page in (_Page.SETTINGS, _Page.OTHER_SETTINGS):
                    return
                if page in (_Page.SETTINGS, _Page.OTHER_SETTINGS):
                    self.send_key('esc')
                    page = self._wait_for(lambda: page_on_exit if (page_on_exit := self._page()) in
                                          (_Page.TERMINAL, _Page.WORLD) else None,
                                          '未确认返回终端', settle_time=.60)
                if page is _Page.TERMINAL and start_page is _Page.WORLD:
                    self.send_key('esc')
                    self._wait_for(self.in_world, '未确认返回大世界')
                return
            except _PageChanged:
                self.next_frame()

    def _save_unknown_result(self):
        frame = self.executor.nullable_frame()
        if frame is None:
            return
        height, width = frame.shape[:2]
        # 只留结果附近的右半区，排除终端左侧资料和底部水印；遮住可能仍在的兑换码。
        result_frame = frame[round(height * .14):round(height * .72),
                             round(width * .38):round(width * .77)].copy()
        result_frame[round(height * .29):round(height * .38), :] = 0
        self.screenshot('兑换结果未确认', frame=result_frame)

    def _report(self, entries, stop_reason):
        self.info = {entry.label: entry.result for entry in entries}
        heading = '兑换结果' if not stop_reason else f'兑换结果：{stop_reason}'
        rows = [entry.describe() for entry in entries]
        # 逐条结果已在任务信息中显示，汇总只写日志和通知，避免额外产生一条很长的信息行。
        self.logger.info('\n'.join([heading, *rows]))
        lines = [heading]
        for entry, row in zip(entries, rows):
            if len(f'{heading}\n{row}'.encode('utf-8', errors='replace')) > _NOTICE_LIMIT:
                row = f'{entry.line}. {entry.status}（内容过长，完整条目见任务日志）'
            if len('\n'.join([*lines, row]).encode('utf-8', errors='replace')) > _NOTICE_LIMIT:
                self.notification('\n'.join(lines), tray=True)
                lines = [heading]
            lines.append(row)
        self.notification('\n'.join(lines), tray=True)
