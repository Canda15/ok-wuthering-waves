"""只处理 NoNo 与官方发行之间已约定的发布文件冲突。"""

import json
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
PYAPPIFY = 'pyappify.yml'
COCO = 'ok_templates/coco_annotations.json'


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


def _coco_records(document, key, path):
    records = document.get(key)
    if not isinstance(records, list):
        raise RuntimeError(f'{path} 的 {key} 必须是数组')
    indexed = {}
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get('id'), int) or isinstance(item['id'], bool):
            raise RuntimeError(f'{path} 的 {key} 包含无效记录编号')
        if item['id'] in indexed:
            raise RuntimeError(f'{path} 的 {key} 存在重复编号：{item["id"]}')
        indexed[item['id']] = item
    return indexed


def _merge_coco(versions):
    documents = []
    for content in versions:
        try:
            document = json.loads(content.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeError(f'{COCO} 不是有效 UTF-8 JSON') from error
        if not isinstance(document, dict):
            raise RuntimeError(f'{COCO} 顶层必须是对象')
        documents.append(document)

    base, local, incoming = documents
    keys = ('images', 'categories', 'annotations')
    remapped = {key: {} for key in keys}
    rows_by_key = {}
    # 先确定图片和类别的新编号，再按改写后的引用判断两条标注是否相同。
    for key in keys:
        previous, ours, theirs = (_coco_records(doc, key, COCO) for doc in documents)
        if key == 'annotations':
            for item in ours.values():
                for field, table in (('image_id', 'images'), ('category_id', 'categories')):
                    if item.get(field) in remapped[table]:
                        item[field] = remapped[table][item[field]]

        # 同号新增保留官方编号，NoNo 使用双方都未占用的后续编号，便于下一版继续按官方基线合并。
        collisions = (ours.keys() & theirs.keys()) - previous.keys()
        next_id = max((*previous, *ours, *theirs), default=-1) + 1
        for item_id in sorted(collisions):
            if ours[item_id] != theirs[item_id]:
                remapped[key][item_id] = next_id
                ours[next_id] = dict(ours.pop(item_id), id=next_id)
                next_id += 1
        rows_by_key[key] = _merge_mapping(previous, ours, theirs, label=f'{COCO} / {key}')

    merged = {}
    for key in dict.fromkeys([*incoming, *local, *base]):
        if key in keys:
            merged[key] = list(rows_by_key[key].values())
        else:
            value = _three_way(base.get(key), local.get(key), incoming.get(key), label=f'{COCO} / {key}')
            if value is not None:
                merged[key] = value

    for item in merged['annotations']:
        if item.get('image_id') not in rows_by_key['images'] or item.get('category_id') not in rows_by_key['categories']:
            raise RuntimeError(f'{COCO} 的标注引用不存在的 image 或 category')
    return (json.dumps(merged, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')


def merge_upstream_tree(root, base, incoming, local='HEAD'):
    result = subprocess.run(['git', 'merge-tree', '--write-tree', '--name-only', '-z',
                             '--messages', f'--merge-base={base}', local, incoming],
                            cwd=root, capture_output=True, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError((result.stderr or result.stdout).decode('utf-8').strip())
    files, _, messages = result.stdout.decode('utf-8').partition('\0\0')
    tree, *conflicts = files.rstrip('\0').split('\0')
    if result.returncode and not conflicts:
        raise RuntimeError('Git 报告了无法按文件解决的合并冲突，需人工处理')
    # Git 只识别行冲突。即使各自改在不同位置，也不能混入官方更新源或留下重号标注。
    changed = _git(root, 'diff', '--name-only', '--no-renames', base, incoming, '--', BUILD, PYAPPIFY, COCO)
    pending = set(conflicts) | set(changed.decode('utf-8').splitlines())
    if not pending:
        return tree
    allowed = {BUILD, CHANGELOG, PYAPPIFY, COCO, *CATALOGS,
               *(path[:-3] + '.mo' for path in CATALOGS)}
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
    reports = []
    for path in (BUILD, PYAPPIFY):
        if path in pending:
            resolved[path] = versions(path)[1]
            report = _git(root, 'diff', '--no-ext-diff', '--unified=0', base, incoming, '--', path).decode('utf-8')
            if report:
                reports.append((path, report))
    if CHANGELOG in conflicts:
        resolved[CHANGELOG] = _merge_changelog(versions(CHANGELOG))
    if COCO in pending:
        resolved[COCO] = _merge_coco(versions(COCO))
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
    for path, report in reports:
        if path == BUILD:
            reason = '构建流程'
        else:
            reason = '运行配置'
        print(f'保留 NoNo 自有{reason}；上游 {path} 的变更如下：\n{report.rstrip()}')
    print('已按发布文件规则合并：' + '、'.join(sorted(pending)))
    return tree
