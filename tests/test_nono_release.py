"""用独立的临时 Git 仓库验证上游快照合并和发布重试。"""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.sync_upstream import SOURCE, git, integrate, release_complete, release_plan


class TestPortableGit(unittest.TestCase):
    def test_broken_nested_bare_repo_never_uses_parent_origin(self):
        """旧 ZIP 漏掉空 refs/ 时，不能向上发现并改写源码库。"""
        from scripts.portable import bare_git

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            git(root, 'init')
            git(root, 'remote', 'add', 'origin', 'https://example.invalid/source')
            config = root / '.git/config'
            before = config.read_bytes()
            broken = root / 'build/unpacked/data/apps/NoNo/repo'
            (broken / 'objects').mkdir(parents=True)
            (broken / 'HEAD').write_text('ref: refs/heads/main\n', encoding='ascii')
            with self.assertRaisesRegex(ValueError, '裸仓库不完整'):
                bare_git(broken, 'remote', 'set-url', 'origin', 'file:///fixture')
            self.assertEqual(before, config.read_bytes())


class TestNoNoRelease(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.official = root / 'official'
        self.local = root / 'nono'
        self.mirror = root / 'mirror'
        for repo in (self.official, self.local, self.mirror):
            repo.mkdir()
            git(repo, 'init', '-b', 'master')
            git(repo, 'config', 'user.email', 'test@example.invalid')
            git(repo, 'config', 'user.name', '测试')
        for repo in (self.official, self.local):
            (repo / 'tasks.txt').write_text('原版任务\n', encoding='utf-8')
            git(repo, 'add', 'tasks.txt')
            git(repo, 'commit', '-m', repo.name)
        self.baseline = git(self.local, 'rev-parse', 'HEAD')
        self.previous = git(self.official, 'rev-parse', 'HEAD')
        git(self.official, 'tag', '-a', 'v3.8.18', '-m', 'v3.8.18')
        (self.local / SOURCE).parent.mkdir()
        (self.local / SOURCE).write_text(json.dumps({'tag': 'v3.8.18', 'commit': self.previous}),
                                          encoding='utf-8')
        (self.local / 'workshop.txt').write_text('工坊\n', encoding='utf-8')
        git(self.local, 'add', '.')
        git(self.local, 'commit', '-m', '工坊与来源')
        git(self.local, 'remote', 'add', 'upstream', self.official.as_uri())
        git(self.local, 'remote', 'add', 'origin', self.local.as_uri())
        (self.official / 'tasks.txt').write_text('新版任务\n', encoding='utf-8')
        git(self.official, 'commit', '-am', '上游更新')
        git(self.official, 'tag', 'v3.8.19')

    def deploy_mirror(self, tag, source):
        marker = self.mirror / 'selfhost/build-source.json'
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps({'schema_version': 1, 'release_tag': tag, 'source_commit': source}),
                          encoding='utf-8')
        git(self.mirror, 'add', '.')
        git(self.mirror, 'commit', '-m', '部署')
        git(self.mirror, 'tag', '-a', tag, '-m', tag)

    def test_sync_keeps_independent_history_and_local_workshop(self):
        self.assertTrue(integrate(self.local, 'v3.8.19'))
        self.assertEqual((self.local / 'tasks.txt').read_text(encoding='utf-8'), '新版任务\n')
        self.assertTrue((self.local / 'workshop.txt').is_file())
        self.assertEqual(git(self.local, 'rev-list', '--max-parents=0', 'HEAD'), self.baseline)
        self.assertFalse(integrate(self.local, 'v3.8.19'))
        with self.assertRaisesRegex(ValueError, '早于'):
            integrate(self.local, 'v3.8.18')

    def test_conflict_preserves_head_index_and_record(self):
        (self.local / 'tasks.txt').write_text('冲突的本地任务\n', encoding='utf-8')
        git(self.local, 'commit', '-am', '修改任务')
        head = git(self.local, 'rev-parse', 'HEAD')
        with self.assertRaises(RuntimeError):
            integrate(self.local, 'v3.8.19')
        self.assertEqual(git(self.local, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(self.local, 'status', '--porcelain'), '')
        self.assertEqual(json.loads((self.local / SOURCE).read_text(encoding='utf-8'))['commit'], self.previous)

    @patch('scripts.sync_upstream.release_complete')
    def test_tag_allocation_and_retry(self, complete):
        mirror = self.mirror.as_uri()
        tag = 'v3.8.18-xmod'
        self.assertEqual(release_plan(self.local, 'v3.8.18', mirror), (tag, True, True))
        git(self.local, 'tag', '-a', tag, '-m', tag)
        complete.return_value = False
        self.assertEqual(release_plan(self.local, 'v3.8.18', mirror), (tag, True, False))
        self.deploy_mirror(tag, git(self.local, 'rev-parse', 'HEAD'))
        complete.return_value = True
        self.assertEqual(release_plan(self.local, 'v3.8.18', mirror), (tag, False, False))
        git(self.local, 'commit', '--allow-empty', '-m', '本地修订')
        self.assertEqual(release_plan(self.local, 'v3.8.18', mirror), (tag, False, False))
        self.assertEqual(release_plan(self.local, 'v3.8.18', mirror, force=True), (tag + '.1', True, True))

    @patch('scripts.sync_upstream.release_complete', return_value=True)
    def test_same_name_cannot_hide_different_deployment(self, _):
        tag = 'v3.8.18-xmod'
        git(self.local, 'tag', tag)
        self.deploy_mirror(tag, self.baseline)
        with self.assertRaisesRegex(RuntimeError, '来源与源码标签不符'):
            release_plan(self.local, 'v3.8.18', self.mirror.as_uri())

    @patch('scripts.sync_upstream.release_complete', return_value=True)
    def test_republished_official_tag_gets_new_revision(self, _):
        tag = 'v3.8.18-xmod'
        git(self.local, 'tag', tag)
        self.deploy_mirror(tag, git(self.local, 'rev-parse', 'HEAD'))
        git(self.official, 'tag', '-f', 'v3.8.18')
        self.assertTrue(integrate(self.local, 'v3.8.18'))
        self.assertEqual(release_plan(self.local, 'v3.8.18', self.mirror.as_uri()), (tag + '.1', True, True))

    @patch('scripts.sync_upstream.urlopen')
    def test_stable_and_preview_release_channels(self, fetch):
        assets = [{'name': f'NoNo-win32-{suffix}', 'state': 'uploaded', 'size': 1}
                  for suffix in ('portable.zip', 'sha256.txt')]
        for tag, preview, expected in [('v3.8.18-xmod', True, False),
                                       ('v3.8.18-beta.1-xmod', True, True),
                                       ('v3.8.18-xmod', False, True)]:
            with self.subTest(tag=tag, preview=preview):
                info = {'tag_name': tag, 'draft': False, 'prerelease': preview, 'assets': assets}
                fetch.return_value = io.BytesIO(json.dumps(info).encode('utf-8'))
                self.assertEqual(release_complete('example/nono', tag), expected)
