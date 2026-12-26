"""用独立的临时 Git 仓库验证上游快照合并和发布重试。"""

import gettext
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import polib

from scripts.sync_upstream import SOURCE, git, integrate, release_complete, release_plan
from scripts.upstream_merge import BUILD, CATALOGS, CHANGELOG, COCO, PYAPPIFY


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
            (repo / BUILD).parent.mkdir(parents=True)
            (repo / BUILD).write_text('name: 原版\n步骤: 原版构建\n', encoding='utf-8')
            (repo / PYAPPIFY).write_text('name: 原版\n源: upstream\n', encoding='utf-8')
            coco = {
                'images': [{'id': 1, 'file_name': 'base.png', 'width': 1920, 'height': 1080}],
                'categories': [{'id': 10, 'name': 'base', 'supercategory': ''}],
                'annotations': [{'id': 100, 'image_id': 1, 'category_id': 10,
                                 'bbox': [0, 0, 1, 1], 'area': 1, 'iscrowd': 0}],
            }
            (repo / COCO).parent.mkdir(parents=True, exist_ok=True)
            (repo / COCO).write_text(json.dumps(coco, indent=2) + '\n', encoding='utf-8')
            (repo / CHANGELOG).write_text('# 更新说明\n\n## v3.8.18\n\n- 原版记录\n', encoding='utf-8')
            for path in CATALOGS:
                catalog = polib.POFile()
                catalog.metadata = {'Content-Type': 'text/plain; charset=UTF-8',
                                    'Plural-Forms': 'nplurals=2; plural=(n != 1);',
                                    'Language-Team': '原版', 'Last-Translator': '原版'}
                catalog.extend([polib.POEntry(msgid='Open', msgctxt='菜单', msgstr='打开'),
                                polib.POEntry(msgid='Open', msgctxt='状态', msgstr='开放')])
                self.save_catalog(repo, path, catalog)
            git(repo, 'add', '.')
            git(repo, 'commit', '-m', repo.name)
        self.baseline = git(self.local, 'rev-parse', 'HEAD')
        self.previous = git(self.official, 'rev-parse', 'HEAD')
        git(self.official, 'tag', '-a', 'v3.8.18', '-m', 'v3.8.18')
        (self.local / SOURCE).parent.mkdir(exist_ok=True)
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

    @staticmethod
    def save_catalog(repo, path, catalog):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        catalog.save(str(target))
        catalog.save_as_mofile(str(target.with_suffix('.mo')))

    def prepare_release_conflicts(self):
        for repo, tag, description in ((self.local, 'v3.8.18-xmod', 'NoNo'),
                                        (self.official, 'v3.8.19', '新版官方')):
            (repo / BUILD).write_text(f'name: 原版\n步骤: {description}构建\n', encoding='utf-8')
            changelog = repo / CHANGELOG
            changelog.write_text(changelog.read_text(encoding='utf-8').replace(
                '## v3.8.18\n', f'## {tag}\n\n- {description}记录\n\n## v3.8.18\n'), encoding='utf-8')
            for path in CATALOGS:
                catalog = polib.pofile(str(repo / path))
                if repo == self.local:
                    catalog.metadata['Language-Team'] = 'NoNo'
                    catalog.find('Open', msgctxt='菜单').msgstr = '开启'
                    catalog.append(polib.POEntry(msgid='NoNo', msgstr='本地翻译', comment='保留提取注释',
                                                tcomment='保留翻译注释', occurrences=[('src/nono.py', '10')],
                                                flags=['python-format'], previous_msgid='旧标识'))
                    catalog.append(polib.POEntry(msgid='待确认', msgstr='不可启用', flags=['fuzzy']))
                    catalog.append(polib.POEntry(msgid='已废弃', msgstr='不可启用', obsolete=True))
                else:
                    catalog.metadata['Last-Translator'] = '新版官方'
                    catalog.find('Open', msgctxt='状态').msgstr = '可用'
                    catalog.append(polib.POEntry(msgid='apple', msgid_plural='apples', msgctxt='计数',
                                                msgstr_plural={0: '一个苹果', 1: '多个苹果'}))
                self.save_catalog(repo, path, catalog)
            git(repo, 'commit', '-am', f'{description}发布内容')
        git(self.official, 'tag', '-f', 'v3.8.19')

    def assert_sync_conflict_preserves_checkout(self, expected):
        git(self.local, 'status', '--porcelain')
        head = git(self.local, 'rev-parse', 'HEAD')
        index = (self.local / '.git/index').read_bytes()
        files = {name: (self.local / name).read_bytes() for name in git(self.local, 'ls-files').splitlines()}
        with self.assertRaisesRegex(RuntimeError, expected):
            integrate(self.local, 'v3.8.19')
        self.assertEqual(git(self.local, 'rev-parse', 'HEAD'), head)
        self.assertEqual((self.local / '.git/index').read_bytes(), index)
        self.assertEqual({name: (self.local / name).read_bytes() for name in files}, files)
        self.assertEqual(git(self.local, 'status', '--porcelain'), '')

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
        self.prepare_release_conflicts()
        (self.local / 'tasks.txt').write_text('冲突的本地任务\n', encoding='utf-8')
        git(self.local, 'commit', '-am', '修改任务')
        self.assert_sync_conflict_preserves_checkout('tasks.txt')

    def test_release_conflicts_preserve_both_sides_and_recompile_catalogs(self):
        self.prepare_release_conflicts()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(integrate(self.local, 'v3.8.19'))
        self.assertIn('新版官方构建', output.getvalue())
        self.assertEqual((self.local / BUILD).read_text(encoding='utf-8'), 'name: 原版\n步骤: NoNo构建\n')
        changelog = (self.local / CHANGELOG).read_text(encoding='utf-8')
        self.assertEqual(changelog, '# 更新说明\n\n## v3.8.19\n\n- 新版官方记录\n\n'
                                   '## v3.8.18-xmod\n\n- NoNo记录\n\n## v3.8.18\n\n- 原版记录\n')
        for path in CATALOGS:
            with self.subTest(catalog=path):
                catalog = polib.pofile(str(self.local / path))
                self.assertEqual(catalog.metadata['Language-Team'], 'NoNo')
                self.assertEqual(catalog.metadata['Last-Translator'], '新版官方')
                entry = catalog.find('NoNo')
                self.assertEqual((entry.comment, entry.tcomment, entry.flags, entry.previous_msgid),
                                 ('保留提取注释', '保留翻译注释', ['python-format'], '旧标识'))
                self.assertEqual(entry.occurrences, [('src/nono.py', '10')])
                self.assertTrue(catalog.find('待确认').fuzzy)
                self.assertEqual([item.msgid for item in catalog.obsolete_entries()], ['已废弃'])
                translations = gettext.GNUTranslations(io.BytesIO((self.local / path).with_suffix('.mo').read_bytes()))
                self.assertEqual(translations.pgettext('菜单', 'Open'), '开启')
                self.assertEqual(translations.pgettext('状态', 'Open'), '可用')
                self.assertEqual(translations.gettext('NoNo'), '本地翻译')
                self.assertEqual(translations.npgettext('计数', 'apple', 'apples', 1), '一个苹果')
                self.assertEqual(translations.npgettext('计数', 'apple', 'apples', 3), '多个苹果')
                self.assertEqual(translations.gettext('待确认'), '待确认')
                self.assertEqual(translations.gettext('已废弃'), '已废弃')

    def prepare_structured_release_conflicts(self, divergent=False):
        for repo, label in ((self.local, 'NoNo'), (self.official, 'Anna')):
            (repo / PYAPPIFY).write_text(
                f'name: {label}\n源: {label}\n', encoding='utf-8')
            coco_path = repo / COCO
            coco = json.loads(coco_path.read_text(encoding='utf-8'))
            coco['images'][0]['width'] = 2560 if not divergent or label == 'NoNo' else 3840
            code = label.lower()
            coco['images'].append({'id': 2, 'file_name': f'{code}.png', 'width': 1920, 'height': 1080})
            coco['categories'].append({'id': 20, 'name': code, 'supercategory': ''})
            coco['annotations'].append({'id': 200, 'image_id': 2, 'category_id': 20,
                                        'bbox': [1, 2, 3, 4], 'area': 12, 'iscrowd': 0})
            coco_path.write_text(json.dumps(coco, indent=2) + '\n', encoding='utf-8')
            git(repo, 'add', '--', PYAPPIFY, COCO)
            git(repo, 'commit', '-m', f'{label}发布配置与识别数据')
        git(self.official, 'tag', '-f', 'v3.8.19')

    def test_structured_release_conflicts_keep_nono_config_and_remap_coco_ids(self):
        self.prepare_structured_release_conflicts()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(integrate(self.local, 'v3.8.19'))

        self.assertEqual((self.local / PYAPPIFY).read_text(encoding='utf-8'), 'name: NoNo\n源: NoNo\n')
        self.assertIn('Anna', output.getvalue())
        coco = json.loads((self.local / COCO).read_text(encoding='utf-8'))
        images = {row['file_name']: row for row in coco['images']}
        categories = {row['name']: row for row in coco['categories']}
        annotations = {row['id']: row for row in coco['annotations']}
        self.assertEqual(images['anna.png']['id'], 2)
        self.assertEqual(images['nono.png']['id'], 3)
        self.assertEqual(categories['anna']['id'], 20)
        self.assertEqual(categories['nono']['id'], 21)
        self.assertEqual(annotations[200]['image_id'], 2)
        self.assertEqual(annotations[200]['category_id'], 20)
        self.assertEqual(annotations[201]['image_id'], 3)
        self.assertEqual(annotations[201]['category_id'], 21)
        self.assertEqual(images['base.png']['width'], 2560)

    def test_divergent_coco_record_preserves_checkout(self):
        self.prepare_structured_release_conflicts(divergent=True)
        self.assert_sync_conflict_preserves_checkout('COCO|coco_annotations.json')

    def test_clean_text_merge_cannot_change_release_channel_or_duplicate_template_ids(self):
        # 在文件两端分别插入新内容，Git 可以直接合并，但标注编号和更新渠道仍会冲突。
        for repo, index, filename in ((self.local, 0, 'local.png'), (self.official, 1, 'anna.png')):
            path = repo / COCO
            data = json.loads(path.read_text(encoding='utf-8'))
            data['images'].insert(index, {'id': 2, 'file_name': filename})
            path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
            profile = repo / PYAPPIFY
            old = profile.read_text(encoding='utf-8')
            profile.write_text('本机\n' + old if repo == self.local else old + '外部源\n', encoding='utf-8')
            git(repo, 'commit', '-am', '更新模板和发布配置')
        git(self.official, 'tag', '-f', 'v3.8.19')
        before = (self.local / PYAPPIFY).read_bytes()
        self.assertTrue(integrate(self.local, 'v3.8.19'))
        self.assertEqual((self.local / PYAPPIFY).read_bytes(), before)
        images = json.loads((self.local / COCO).read_text(encoding='utf-8'))['images']
        self.assertEqual({row['file_name']: row['id'] for row in images},
                         {'base.png': 1, 'anna.png': 2, 'local.png': 3})

    def test_invalid_coco_json_preserves_checkout(self):
        self.prepare_structured_release_conflicts()
        (self.official / COCO).write_text('{broken', encoding='utf-8')
        git(self.official, 'commit', '-am', '损坏上游识别数据')
        git(self.official, 'tag', '-f', 'v3.8.19')
        self.assert_sync_conflict_preserves_checkout('有效 UTF-8 JSON')

    def test_divergent_translation_preserves_checkout(self):
        self.prepare_release_conflicts()
        path = CATALOGS[0]
        catalog = polib.pofile(str(self.official / path))
        catalog.find('Open', msgctxt='菜单').msgstr = '不同译文'
        self.save_catalog(self.official, path, catalog)
        git(self.official, 'commit', '-am', '上游修改相同译文')
        git(self.official, 'tag', '-f', 'v3.8.19')
        self.assert_sync_conflict_preserves_checkout('Open')

    def test_divergent_release_notes_preserve_checkout(self):
        self.prepare_release_conflicts()
        for repo in (self.local, self.official):
            target = repo / CHANGELOG
            target.write_text(target.read_text(encoding='utf-8').replace('原版记录', repo.name), encoding='utf-8')
            git(repo, 'commit', '-am', '修改同一版本说明')
        git(self.official, 'tag', '-f', 'v3.8.19')
        self.assert_sync_conflict_preserves_checkout('CHANGELOG.zh-CN.md / .*v3.8.18')

    def test_deleted_catalog_is_not_restored_over_upstream_change(self):
        self.prepare_release_conflicts()
        path = CATALOGS[0]
        git(self.local, 'rm', path, path[:-3] + '.mo')
        git(self.local, 'commit', '-m', '删除目录')
        self.assert_sync_conflict_preserves_checkout('需要人工处理')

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
