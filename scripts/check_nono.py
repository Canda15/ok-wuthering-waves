"""使用当前解释器验证 NoNo 差异和直接相关的原版任务。"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GROUPS = (
    ('tests.test_nono_release',),
    ('tests.TestConfig', 'tests.TestOneTimeCombatRestart', 'tests.TestFarmEchoTeleport',
     'tests.TestMergeEchoTask.TestDailyMergeEchoTask', 'tests.TestCultivationTask.TestDailyCultivationTarget',
     'tests.TestMultiAccountDailyTask'),
    ('tests.TestNoNoInput',),
    ('tests.TestCustomCharLoader', 'tests.TestCharacterCodeTab'),
    ('tests.TestCloudCompat', 'tests.TestCloudWindow', 'tests.test_cloud_input_pr',
     'tests.test_cloud_cursor_page_lifecycle', 'tests.test_globals_cloud_switch'),
    # 两个截图测试各自会在结束时释放框架的全局捕获器，需要独立进程。
    ('tests.TestCloudCombatTarget',),
    ('tests.TestCloudDisconnect',),
    ('tests.TestRedeemCodeTask', 'tests.TestRedeemCodes', 'tests.TestRedeemCodeCooldown'),
)


def main():
    # 窗口、OCR 和用户配置由不同子进程持有；子进程退出后再回收各组的临时目录。
    for modules in GROUPS:
        with tempfile.TemporaryDirectory(prefix='nono-check-') as user_data:
            env = dict(os.environ, NONO_USER_DATA_ROOT=user_data, PYTHONUTF8='1')
            subprocess.run([sys.executable, str(ROOT / 'run_test.py'), *modules],
                           cwd=ROOT, env=env, check=True)


if __name__ == '__main__':
    main()
