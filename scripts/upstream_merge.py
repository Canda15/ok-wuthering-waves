"""只处理 NoNo 与官方发行之间已约定的发布文件冲突。"""

import os
import re
import subprocess
import tempfile
from pathlib import Path

import polib

from selfhost.versioning import require_version_tag, sort_version_tags

BUILD = '.github/workflows/build.yml'
CHANGELOG = 'CHANGELOG.zh-CN.md'
CATALOGS = tuple(f'i18n/{locale}/LC_MESSAGES/ok.po'
                 for locale in ('es_ES', 'ja_JP', 'ko_KR', 'zh_CN', 'zh_TW'))


def _git(root, *args, env=None, data=None):
    result = subprocess.run(['git', *args], cwd=root, env=env, input=data,
                            capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).decode('utf-8').strip())
    return result.stdout


def _three_way(base, local, incoming, *, label):
    if local == incoming or local == base:
        return incoming
    if incoming == base:
        return local
    raise RuntimeError(f'需要人工处理的内容冲突：{label}')


def _merge_mapping(base, local, incoming, *, label):
    merged = {}
    for key in dict.fromkeys([*incoming, *local, *base]):
        value = _three_way(base.get(key), local.get(key), incoming.get(key), label=f'{label} / {key!r}')
        if value is not None:
            merged[key] = value
    return merged


def _merge_changelog(versions):
    headers, sections = [], []
    for content in versions:
        text = content.decode('utf-8')
        headings = list(re.finditer(r'^##[ \t]+(v\S+)[^\r\n]*(?:\r?\n|$)', text, re.MULTILINE))
        if not headings:
            raise RuntimeError(f'{CHANGELOG} 缺少版本标题，需人工检查')
        headers.append(text[:headings[0].start()])
        parts = {}
        for index, heading in enumerate(headings):
            tag = heading[1]
            require_version_tag(tag)
            if tag in parts:
                raise RuntimeError(f'{CHANGELOG} 存在重复版本：{tag}')
            end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
            parts[tag] = text[heading.start():end]
        sections.append(parts)
    header = _three_way(*headers, label=f'{CHANGELOG} / 文件头')
    merged = _merge_mapping(*sections, label=CHANGELOG)
    return (header + ''.join(merged[tag] for tag in sort_version_tags(merged))).encode('utf-8')


def _merge_catalog(versions, path):
    catalogs, entries = [], []
    for content in versions:
        catalog = polib.pofile(content.decode('utf-8'), encoding='utf-8')
        items = {}
        for entry in catalog:
            key = (entry.msgctxt, entry.msgid)
            if key in items:
                raise RuntimeError(f'{path} 存在重复词条：{key!r}')
            # 完整序列化保留复数、注释、fuzzy 和废弃标记；POEntry 的相等比较会忽略部分字段。
            items[key] = str(entry)
        catalogs.append(catalog)
        entries.append(items)
    merged = _merge_mapping(*entries, label=path)
    catalog = polib.pofile('\n'.join(merged.values()), encoding='utf-8')
    catalog.header = _three_way(*(po.header for po in catalogs), label=f'{path} / 文件头')
    catalog.metadata = _merge_mapping(*(po.metadata for po in catalogs), label=f'{path} / 元数据')
    catalog.metadata_is_fuzzy = _three_way(*(po.metadata_is_fuzzy for po in catalogs),
                                          label=f'{path} / 元数据 fuzzy')
    return str(catalog).encode('utf-8'), catalog.to_binary()


def merge_upstream_tree(root, base, incoming, local='HEAD'):
    result = subprocess.run(['git', 'merge-tree', '--write-tree', '--name-only', '-z',
                             '--messages', f'--merge-base={base}', local, incoming],
                            cwd=root, capture_output=True, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError((result.stderr or result.stdout).decode('utf-8').strip())
    files, _, messages = result.stdout.decode('utf-8').partition('\0\0')
    tree, *conflicts = files.rstrip('\0').split('\0')
    if result.returncode == 0:
        return tree
    if not conflicts:
        raise RuntimeError('Git 报告了无法按文件解决的合并冲突，需人工处理')
    allowed = {BUILD, CHANGELOG, *CATALOGS, *(path[:-3] + '.mo' for path in CATALOGS)}
    if unresolved := set(conflicts) - allowed:
        raise RuntimeError('需要人工处理的合并冲突：\n' + '\n'.join(sorted(unresolved)))
    # Git 的目录重命名冲突未必出现在文件列表；只自动处理普通内容与翻译二进制冲突。
    records = messages.rstrip('\0').split('\0') if messages else []
    while records:
        count = int(records[0])
        paths, kind = records[1:count + 1], records[count + 1]
        records = records[count + 3:]
        if kind == 'Auto-merging':
            continue
        if kind == 'CONFLICT (contents)' and set(paths) <= allowed:
            continue
        if kind == 'CONFLICT (binary)' and all(path[:-3] + '.po' in CATALOGS for path in paths):
            continue
        raise RuntimeError(f'需要人工处理的合并类型：{kind} / {"、".join(paths)}')

    def versions(path):
        contents = []
        for revision in (base, local, incoming):
            entry = _git(root, 'ls-tree', '-z', revision, '--', path)
            # 删除、改名或文件类型变化不属于词条/版本增量，不能用本地文件覆盖它们。
            if not entry.startswith(b'100644 blob '):
                raise RuntimeError(f'{path} 的文件类型或路径发生变化，需人工处理')
            contents.append(_git(root, 'show', f'{revision}:{path}'))
        return contents

    resolved = {}
    report = ''
    if BUILD in conflicts:
        resolved[BUILD] = versions(BUILD)[1]
        report = _git(root, 'diff', '--no-ext-diff', '--unified=0', base, incoming, '--', BUILD).decode('utf-8')
    if CHANGELOG in conflicts:
        resolved[CHANGELOG] = _merge_changelog(versions(CHANGELOG))
    for path in CATALOGS:
        binary = path[:-3] + '.mo'
        if path in conflicts or binary in conflicts:
            versions(binary)
            resolved[path], resolved[binary] = _merge_catalog(versions(path), path)

    # 所有语义冲突都已检查。临时索引不会把冲突标记或半成品写入真实工作区。
    with tempfile.TemporaryDirectory(prefix='nono-merge-') as directory:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / 'index'))
        _git(root, 'read-tree', tree, env=env)
        for path, content in resolved.items():
            oid = _git(root, 'hash-object', '-w', '--stdin', data=content).decode('ascii').strip()
            _git(root, 'update-index', '--add', '--cacheinfo', f'100644,{oid},{path}', env=env)
        tree = _git(root, 'write-tree', env=env).decode('ascii').strip()
    if report:
        print(f'保留 NoNo 自有构建流程；上游 {BUILD} 的变更如下：\n{report.rstrip()}')
    print('已按发布文件规则合并：' + '、'.join(sorted(conflicts)))
    return tree
