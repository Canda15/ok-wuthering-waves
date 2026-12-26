import runpy
import unittest
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import numpy as np

from config import config
from ok import Box
from src.nono.input_modes import NonoInteraction, PostMessageTestInteraction
from ok.task.exceptions import TaskDisabledException, WaitFailedException
from ok.task.TaskExecutor import TaskExecutor
from ok.test.TaskTestCase import TaskTestCase
from src.task.ManualRedeemCodeTask import (
    REDEMPTION_CODES,
    ManualRedeemCodeTask,
    _Code,
    _CodeNotVerified,
    _Page,
    _PageChanged,
)


class TestRedeemCodeTask(unittest.TestCase):
    def setUp(self):
        self.task = task = ManualRedeemCodeTask.__new__(ManualRedeemCodeTask)
        task.config = {REDEMPTION_CODES: ''}
        task._executor = SimpleNamespace(
            method=SimpleNamespace(width=1920, height=1080), interaction=Mock(spec=NonoInteraction), reset_scene=Mock())
        task.executor.interaction.focus_epoch = 0
        task.executor.get_task_by_class = Mock()
        task._next_submission_at = 0.0
        task.clipboard = Mock(return_value='')
        task.sleep = Mock()
        task.log_info = Mock()
        task.logger = Mock()
        task.notification = Mock()
        task._wait_for_start_page = Mock(return_value=_Page.WORLD)
        task._leave_opened_pages = Mock()

    def test_empty_batch_prompts_without_preparing_or_notifying(self):
        self.task.config[REDEMPTION_CODES] = '\n \t\r\n　'
        self.task.run()
        self.task.sleep.assert_not_called()
        self.task._wait_for_start_page.assert_not_called()
        self.task.notification.assert_not_called()

    def test_manual_task_is_independent_of_livestream_expiry(self):
        manual = [ManualRedeemCodeTask.__module__, ManualRedeemCodeTask.__name__]
        livestream = ['src.task.RedeemCodeTask', 'RedeemCodeTask']
        config_path = Path(__file__).resolve().parents[1] / 'config.py'
        for active in (True, False):
            with self.subTest(active=active), patch('src.task.redeem_codes.codes_active', return_value=active):
                # 每次重新执行注册逻辑，不污染其他用例共享的配置。
                tasks = runpy.run_path(str(config_path))['config']['onetime_tasks']
                self.assertEqual(tasks.count(manual), 1)
                self.assertEqual(tasks.count(livestream), int(active))

    def test_unsupported_input_mode_cannot_start_redemption(self):
        self.task.config[REDEMPTION_CODES] = 'Alpha'
        self.task.executor.interaction = object()

        with self.assertRaises(WaitFailedException):
            self.task.run()

        self.task.sleep.assert_not_called()
        self.task._wait_for_start_page.assert_not_called()
        self.task.executor.reset_scene.assert_called_once_with(check_enabled=False)
        self.assertIn('Alpha：未提交', self.task.notification.call_args.args[0])

    def test_already_selected_background_mode_can_start_redemption_without_extra_activation(self):
        task = self.task
        interaction = Mock(spec=PostMessageTestInteraction)
        task.executor.interaction = interaction
        task.config[REDEMPTION_CODES] = 'Alpha'
        task._redeem_one = Mock()
        task._wait_after_result = Mock()

        task.run()

        task._wait_for_start_page.assert_called_once_with()
        self.assertEqual('Alpha', task._redeem_one.call_args.args[0].value)
        interaction.assert_not_called()

    def test_known_failures_continue_and_duplicates_are_only_reported(self):
        self.task.config[REDEMPTION_CODES] = ' Alpha  \r\n\r\nAlpha\nalpha\nBeta'
        self.task._wait_after_result = Mock()
        states = iter([('兑换失败', '兑换码无效'), ('已兑换', '兑换码已使用'), ('兑换成功', '')])

        def redeem(entry):
            entry.status, entry.detail = next(states)

        self.task._redeem_one = Mock(side_effect=redeem)
        self.task.run()
        self.assertEqual(['Alpha', 'alpha', 'Beta'], [c.args[0].value for c in self.task._redeem_one.call_args_list])
        self.task._leave_opened_pages.assert_called_once_with(_Page.WORLD)
        self.task.notification.assert_called_once_with(
            '兑换结果\n1. Alpha：兑换失败（兑换码无效）\n3. Alpha：本批次重复，已跳过\n4. alpha：已兑换（兑换码已使用）\n5. Beta：兑换成功',
            tray=True)

    def test_after_confirm_interruption_unknown_result_does_not_submit_again(self):
        self.task.config[REDEMPTION_CODES] = 'Alpha\nBeta'
        self.task._enter_code = Mock()
        self.task._aim = Mock(return_value=(1247, 676))
        self.task._click_at = Mock(side_effect=_PageChanged)
        self.task.next_frame = Mock()
        self.task.wait_until = Mock(return_value=None)
        executor = self.task.executor
        frame = np.full((100, 100, 3), 255, dtype=np.uint8)
        executor._frame = frame
        executor._last_frame = frame
        executor.scene = None
        executor.nullable_frame = TaskExecutor.nullable_frame.__get__(executor)
        executor.reset_scene = TaskExecutor.reset_scene.__get__(executor)
        self.task.screenshot = Mock()

        with self.assertRaises(WaitFailedException):
            self.task.run()

        self.task._enter_code.assert_called_once_with('Alpha')
        self.task._click_at.assert_called_once_with((1247, 676), '确认兑换')
        self.task.next_frame.assert_called_once()
        self.task.screenshot.assert_called_once()
        screenshot = self.task.screenshot.call_args.kwargs['frame']
        self.assertEqual((58, 39, 3), screenshot.shape)
        self.assertTrue((screenshot[29:38] == 0).all())
        self.assertTrue((frame == 255).all())
        self.assertIsNone(executor.nullable_frame())
        self.assertIsNone(executor._last_frame)
        self.task._leave_opened_pages.assert_not_called()
        self.assertIn('1. Alpha：结果未确认\n2. Beta：未提交', self.task.notification.call_args.args[0])

    def test_recovers_after_unknown_result_without_submitting_the_same_code(self):
        task = self.task
        task.config[REDEMPTION_CODES] = 'Alpha\nAlpha\nBeta'
        task._enter_code = Mock()
        task._aim = Mock(return_value=(1247, 676))
        task._click_at = Mock()
        task._save_unknown_result = Mock()
        task.wait_until = Mock(side_effect=[None, {('兑换成功', '兑换成功')}])
        task._wait_after_result = Mock()
        clock = SimpleNamespace(now=0.0)
        task.sleep.side_effect = lambda seconds: setattr(clock, 'now', clock.now + seconds)
        def start_page():
            self.assertEqual(task.info, {
                '1. Alpha': '待兑换', '2. Alpha': '本批次重复，已跳过', '3. Beta': '待兑换',
            })
            return _Page.WORLD

        task._wait_for_start_page.side_effect = start_page

        with patch('src.task.ManualRedeemCodeTask.monotonic', side_effect=lambda: clock.now):
            task.run()

        self.assertEqual(task._enter_code.call_args_list, [call('Alpha'), call('Beta')])
        self.assertEqual(task._click_at.call_count, 2)
        task._save_unknown_result.assert_called_once_with()
        self.assertEqual(task.info, {
            '1. Alpha': '结果未确认', '2. Alpha': '本批次重复，已跳过', '3. Beta': '兑换成功',
        })

    def test_unverified_input_advances_only_after_recovering_the_page(self):
        task = self.task
        task.config[REDEMPTION_CODES] = 'Alpha\nBeta\nGamma'
        task._enter_code = Mock(side_effect=[_CodeNotVerified('无法核对输入框中的完整兑换码'), None, None])
        task._aim = Mock(side_effect=[WaitFailedException('提交前无法核对兑换码或界面仍有旧提示'), (1247, 676)])
        task._click_at = Mock()
        task.wait_until = Mock(return_value={('兑换成功', '兑换成功')})
        reviewed = []
        task._wait_after_result = Mock(side_effect=lambda entry: reviewed.append((entry.value, entry.status)))

        task.run()

        self.assertEqual([('Alpha', '未提交'), ('Beta', '未提交'), ('Gamma', '兑换成功')], reviewed)
        task._click_at.assert_called_once_with((1247, 676), '确认兑换')
        self.assertEqual('未提交（无法核对输入框中的完整兑换码）', task.info['1. Alpha'])
        self.assertEqual('未提交（提交前无法核对兑换码或界面仍有旧提示）', task.info['2. Beta'])
        self.assertEqual('兑换成功', task.info['3. Gamma'])

    def test_retry_is_bounded_and_applies_cooldown_before_the_next_code(self):
        task = self.task
        task.config[REDEMPTION_CODES] = 'Alpha\nBeta\nGamma'
        task._enter_code = Mock()
        task._aim = Mock(return_value=(1247, 676))
        task._wait_after_result = Mock()
        task.wait_until = Mock(side_effect=[
            {('提交受限', '请５秒后重试')}, {('提交受限', '操作过于频繁，请稍后再试')},
            {('提交受限', '操作过快，几秒后重试')},
            {('兑换失败', '无效兑换码')}, {('兑换成功', '兑换成功')},
        ])
        clock = SimpleNamespace(now=0.0)
        task.sleep.side_effect = lambda seconds: setattr(clock, 'now', clock.now + seconds)
        submitted = []
        task._click_at = Mock(side_effect=lambda *_: submitted.append(clock.now))

        with patch('src.task.ManualRedeemCodeTask.monotonic', side_effect=lambda: clock.now):
            task.run()

        self.assertEqual([call('Alpha'), call('Alpha'), call('Alpha'), call('Beta'), call('Gamma')],
                         task._enter_code.call_args_list)
        self.assertEqual([.5, 6.0, 14.5, 23.0, 28.0], submitted)
        self.assertEqual('兑换失败（操作过快，几秒后重试）', task.info['1. Alpha'])
        self.assertEqual('兑换失败（无效兑换码）', task.info['2. Beta'])
        self.assertEqual('兑换成功', task.info['3. Gamma'])

    def test_does_not_repeat_prompt_dismissal_when_foreground_is_interrupted(self):
        task = self.task
        prompt_button = Box(1230, 660, 60, 30)
        task._success_prompt_button = Mock(return_value=prompt_button)
        task._outcomes = Mock(return_value={('兑换成功', '兑换成功')})
        task._aim = Mock(return_value=(1260, 675))
        task._click_at = Mock(side_effect=_PageChanged)
        task.next_frame = Mock()

        def wait(read, message, **kwargs):
            if state := read():
                return state
            raise WaitFailedException(message)

        task._wait_for = wait
        # 失焦后仍看到同一个成功提示，不能猜测前次点击未送达并再次点确认。
        with self.assertRaises(WaitFailedException):
            task._wait_after_result(_Code(1, 'Alpha', '兑换成功'))

        task._click_at.assert_called_once_with((1260, 675), '关闭兑换提示')
        task.next_frame.assert_called_once()

    def test_cancel_preserves_confirmed_and_unsubmitted_results(self):
        self.task.config[REDEMPTION_CODES] = 'Alpha\nBeta\nGamma'
        self.task._wait_after_result = Mock()

        def redeem(entry):
            if entry.value == 'Alpha':
                entry.status = '兑换成功'
            else:
                raise TaskDisabledException()

        self.task._redeem_one = Mock(side_effect=redeem)
        with self.assertRaises(TaskDisabledException):
            self.task.run()

        self.assertEqual(['Alpha', 'Beta'], [c.args[0].value for c in self.task._redeem_one.call_args_list])
        self.task._leave_opened_pages.assert_not_called()
        self.assertIn('任务已停止\n1. Alpha：兑换成功\n2. Beta：未提交\n3. Gamma：未提交',
                      self.task.notification.call_args.args[0])

    def test_after_partial_input_clears_again_before_reentering_the_full_code(self):
        task = self.task
        task._open_redeem_dialog = Mock()
        task._aim = Mock(return_value=(540, 510))
        task._click_at = Mock()
        task._dialog_controls = Mock(return_value={'确认': object()})
        task.wait_until = Mock(side_effect=lambda read, **kwargs: read())
        task.next_frame = Mock()
        actions = Mock()
        task.send_key_down = actions.key_down
        task.send_key = actions.key
        task.send_key_up = actions.key_up
        task.executor.interaction.input_text = actions.input
        def type_code(_code):
            if task.executor.interaction.input_text.call_count == 1:
                task.executor.interaction.focus_epoch += 1
        task.executor.interaction.input_text.side_effect = type_code

        task._enter_code('AbCd2')

        expected = [
            call.key_down('ctrl'), call.key('a'), call.key_up('ctrl'), call.key('backspace'), call.input('AbCd2'),
        ]
        self.assertEqual(expected * 2, actions.mock_calls)
        task.next_frame.assert_called_once()
        task._dialog_controls.assert_called_with('AbCd2')

    def test_paste_uses_only_matching_clipboard_and_validates_the_field(self):
        for clipboard, fields, expected_click, clears in (
            (['A7b2', 'A7b2'], [True], True, 1),
            (['A7b2', 'changed'], [True], False, 2),
            (['A7b2', 'A7b2'], [False, True], True, 2),
            (['wrong'], [True], False, 1),
        ):
            with self.subTest(clipboard=clipboard, fields=fields):
                task = self.task
                task.clipboard.side_effect = clipboard
                task._open_redeem_dialog = Mock()
                task._clear_field = Mock()
                task._aim = Mock(return_value=(1420, 508))
                task._click_at = Mock()
                task.executor.interaction.input_text = Mock()
                task._dialog_controls = Mock(side_effect=fields)
                task.wait_until = Mock(side_effect=lambda read, **kwargs: read())

                task._enter_code('A7b2')

                self.assertEqual(clears, task._clear_field.call_count)
                self.assertEqual(expected_click, task._click_at.called)
                if expected_click:
                    task._click_at.assert_called_once_with((1420, 508), '粘贴兑换码')
                if expected_click and fields == [True]:
                    task.executor.interaction.input_text.assert_not_called()
                else:
                    task.executor.interaction.input_text.assert_called_once_with('A7b2')
                task._dialog_controls.assert_called_with('A7b2')

    def test_redirects_hover_and_restarts_wait_when_button_moves(self):
        old = Box(100, 500, 40, 30)
        new = Box(200, 500, 40, 30)
        frames = iter([old, old, new, new, new, new])
        state = SimpleNamespace(time=0, target=None)

        def next_frame(**kwargs):
            state.time += .10
            state.target = next(frames)
            return object()

        executor = self.task.executor
        executor.reset_scene = Mock()
        executor.check_enabled = Mock()
        executor.exit_event = Event()
        self.enterContext(patch('ok.task.TaskExecutor.time')).time.side_effect = lambda: state.time
        executor.next_frame = next_frame
        executor.wait_condition = TaskExecutor.wait_condition.__get__(executor)
        self.task.move = Mock()

        self.assertEqual((220, 515), self.task._aim(lambda: state.target, '目标未就绪'))

        self.assertEqual([call(120, 515), call(220, 515)], self.task.move.call_args_list)
        # 移到新位置是在第三帧，随后还必须经历完整的稳定期。
        self.assertGreaterEqual(state.time, .59)

    def test_does_not_accept_a_target_after_same_wait_restores_foreground(self):
        self.task.move = Mock()

        def wait(read, **kwargs):
            read()
            self.task.executor.interaction.focus_epoch += 1
            return read()

        self.task.wait_until = wait
        with self.assertRaises(_PageChanged):
            self.task._aim(lambda: Box(100, 500, 40, 30), '目标未就绪')
        self.task.move.assert_called_once_with(120, 515)

    def test_rereads_page_before_scrolling_after_foreground_returns(self):
        task = self.task
        executor = task.executor
        executor.current_task = task
        task._wait_for_start_page.side_effect = [_Page.OTHER_SETTINGS, _Page.DIALOG]
        task._entry_button = Mock(return_value=None)
        task.next_frame = Mock()
        task.scroll_relative = Mock()

        def stale_wrench(*, active):
            self.assertTrue(active)
            executor.interaction.focus_epoch += 1
            return Box(56, 846, 38, 34)

        task._wrench = Mock(side_effect=stale_wrench)
        task._open_redeem_dialog()
        task.next_frame.assert_called_once()
        task.scroll_relative.assert_not_called()

    def test_waits_for_terminal_to_accept_escape_after_settings_closes(self):
        task = self.task
        task._leave_opened_pages = ManualRedeemCodeTask._leave_opened_pages.__get__(task)
        task._wait_for_start_page.return_value = _Page.OTHER_SETTINGS
        state = SimpleNamespace(time=0, page=_Page.OTHER_SETTINGS)
        task._page = lambda: state.page
        task.in_world = lambda: state.page is _Page.WORLD

        def next_frame(**kwargs):
            state.time += .10
            return object()

        def escape(key):
            self.assertEqual('esc', key)
            if state.page is _Page.OTHER_SETTINGS:
                state.page = _Page.TERMINAL
            elif state.page is _Page.TERMINAL and state.time >= .5:
                # 终端先显示，随后才接收下一次 Esc。
                state.page = _Page.WORLD

        executor = task.executor
        executor.reset_scene = Mock()
        executor.check_enabled = Mock()
        executor.exit_event = Event()
        self.enterContext(patch('ok.task.TaskExecutor.time')).time.side_effect = lambda: state.time
        executor.next_frame = next_frame
        executor.wait_condition = TaskExecutor.wait_condition.__get__(executor)
        task.send_key = Mock(side_effect=escape)
        task._leave_opened_pages(_Page.WORLD)
        self.assertEqual(task.send_key.call_args_list, [call('esc'), call('esc')])
        self.assertIs(state.page, _Page.WORLD)

    def test_result_parser_ignores_controls_and_accepts_only_explicit_verdicts(self):
        self.task.ocr = Mock(return_value=[
            Box(500, 300, 80, 25, name=label)
            for label in ('确认', '兑换码', '兑换成功后可前往邮箱', '兑换码已被使用', '兑换失败：兑换码已过期',
                          '操作过于频繁，请12秒后重试', '操作过快，几秒后重试', '建议稍后再试', '3秒兑换')
        ])
        self.assertEqual({('已兑换', '兑换码已被使用'), ('兑换失败', '兑换失败：兑换码已过期'),
                          ('提交受限', '操作过于频繁，请12秒后重试'), ('提交受限', '操作过快，几秒后重试')},
                         self.task._outcomes('Alpha'))

    def test_redemption_entry_must_pair_the_left_label_with_the_button_in_its_row(self):
        self.task._wrench = Mock()
        label = Box(228, 918, 88, 27, name='兑换码')
        different_row = Box(1390, 762, 60, 27, name='兑换')
        same_row = Box(1390, 919, 60, 28, name='兑换')
        self.task.ocr = Mock(side_effect=[
            [label, different_row], [label, different_row, same_row],
        ])
        self.assertIsNone(self.task._entry_button())
        self.assertIs(self.task._entry_button(), same_row)

    def test_long_batch_notifications_keep_every_result_in_order(self):
        entries = [_Code(i, f'CODE{i:02}', '兑换失败', '兑换码无效') for i in range(1, 109)]
        self.task._report(entries, '')
        messages = [item.args[0] for item in self.task.notification.call_args_list]
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message.encode('utf-8')) <= 1800 for message in messages))
        self.assertEqual([entry.describe() for entry in entries],
                         [line for message in messages for line in message.splitlines()[1:]])


class TestRedeemSettingsRecognition(TaskTestCase):
    task_class = ManualRedeemCodeTask
    config = deepcopy(config)

    def test_distinguishes_the_real_unselected_tab_and_scrolled_redemption_row(self):
        root = Path(__file__).resolve().parents[1] / 'ok_templates'
        self.set_image(str(root / 'redeem_settings_sound.png'))
        self.assertIs(self.task._settings_page(), _Page.SETTINGS)
        self.assertIsNone(self.task._entry_button())

        self.set_image(str(root / 'redeem_settings_other.png'))
        self.assertIs(self.task._settings_page(), _Page.OTHER_SETTINGS)
        self.assertIsNone(self.task._entry_button())

        self.set_image(str(root.parent / 'tests' / 'images' / 'redeem_entry.png'))
        self.assertIs(self.task._settings_page(), _Page.OTHER_SETTINGS)
        button = self.task._entry_button()
        self.assertIsNotNone(button)
        self.assertEqual('兑换', button.name)
        self.assertAlmostEqual(1418, button.x + button.width / 2, delta=22)
        self.assertAlmostEqual(935, button.y + button.height / 2, delta=22)

    def test_reads_invalid_code_message_from_game_frame(self):
        path = Path(__file__).resolve().parent / 'images' / 'redeem_invalid_result.png'
        self.set_image(str(path))
        self.assertEqual({('兑换失败', '无效兑换码')}, self.task._outcomes('Q7X4N9P2M6'))
        self.assertTrue(self.task._result_toast_visible())

    def test_success_prompt_close_button_is_not_the_redemption_submit_button(self):
        root = Path(__file__).resolve().parent / 'images'
        self.set_image(str(root / 'redeem_success_result.png'))
        self.assertEqual({('兑换成功', '兑换成功')}, self.task._outcomes(''))
        button = self.task._success_prompt_button()
        self.assertIsNotNone(button)
        self.assertAlmostEqual(1260, button.x + button.width / 2, delta=22)
        self.assertAlmostEqual(675, button.y + button.height / 2, delta=22)
        self.assertIsNone(self.task._dialog_controls())
        self.assertIsNone(self.task._page())

        self.set_image(str(root.parent.parent / 'ok_templates' / 'redeem_empty_dialog.png'))
        self.assertIn('确认', self.task._dialog_controls())
        self.assertIsNone(self.task._success_prompt_button())
        self.assertFalse(self.task._result_toast_visible())
        paste = self.task._paste_button()
        self.assertIsNotNone(paste)
        self.assertAlmostEqual(1420, paste.x + paste.width / 2, delta=22)
        self.assertAlmostEqual(508, paste.y + paste.height / 2, delta=22)
