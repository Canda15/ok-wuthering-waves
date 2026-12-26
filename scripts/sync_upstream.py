"""从有记录的官方发行快照合并，保留 NoNo 独立的提交历史。"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.upstream_merge import merge_upstream_tree
from selfhost.versioning import (
    next_revision,
    require_version_tag,
    same_release_family,
    sort_version_tags,
)

SOURCE = Path('.github/nono-upstream.json')
MIRROR = 'https://github.com/Canda15/nono-update.git'
ASSETS = {'NoNo-win32-portable.zip', 'NoNo-win32-sha256.txt'}


def git(root, *args):
    result = subprocess.run(['git', *args], cwd=root, capture_output=True, encoding='utf-8', check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f'Git {args[0]} 执行失败')
    return result.stdout.strip()


def integrate(root, tag):
    target = require_version_tag(tag, branded=False)
    previous = json.loads((root / SOURCE).read_text(encoding='utf-8'))
    if target.key() < require_version_tag(previous['tag'], branded=False).key():
        raise ValueError('目标发行版早于当前已接入的上游版本')
    base = previous['commit']
    if not re.fullmatch(r'[0-9a-f]{40}', base):
        raise ValueError('记录中的上游提交号无效')
    if git(root, 'status', '--porcelain'):
        raise RuntimeError('请在干净的工作区运行上游同步')
    git(root, 'fetch', '--no-tags', '--depth=1', 'upstream', f'refs/tags/{tag}')
    incoming = git(root, 'rev-parse', 'FETCH_HEAD^{commit}')
    if previous == {'tag': tag, 'commit': incoming}:
        return False
    git(root, 'fetch', '--no-tags', '--depth=1', 'upstream', base)
    # 显式使用两次官方发布之间的基线。上游对象只参与三方比较，不会成为主线的父提交。
    tree = merge_upstream_tree(root, base, incoming)
    git(root, 'read-tree', '-m', '-u', 'HEAD', tree)
    (root / SOURCE).write_text(json.dumps({'tag': tag, 'commit': incoming}, indent=2) + '\n',
                               encoding='utf-8', newline='\n')
    git(root, 'add', '--', SOURCE.as_posix())
    git(root, 'commit', '-m', f'feat: 同步上游 {tag}\n\n官方提交 {incoming}，三方合并保留 NoNo 的独立改动。')
    return True


def remote_tags(root, remote, upstream_tag):
    result = git(root, 'ls-remote', '--tags', remote, f'refs/tags/{upstream_tag}-xmod*')
    refs = {}
    for line in result.splitlines():
        oid, ref = line.split('\t')
        name = ref.removeprefix('refs/tags/').removesuffix('^{}')
        # 附注标签使用其实际提交号，轻量标签直接使用引用值。
        if same_release_family(name, upstream_tag) and (ref.endswith('^{}') or name not in refs):
            refs[name] = oid
    return refs


def release_complete(repo, tag):
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', repo):
        raise ValueError('需要有效的 GitHub 仓库名')
    request = Request(f'https://api.github.com/repos/{repo}/releases/tags/{tag}',
                      headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'NoNo'})
    if token := os.environ.get('GH_TOKEN'):
        request.add_header('Authorization', f'Bearer {token}')
    try:
        with urlopen(request, timeout=30) as response:
            release = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return False
        raise
    uploaded = {a['name'] for a in release['assets'] if a['state'] == 'uploaded' and a['size'] > 0}
    preview = require_version_tag(tag, branded=True).channel is not None
    return (release['tag_name'] == tag and not release['draft']
            and release['prerelease'] is preview and ASSETS <= uploaded)


def check_deployment(mirror, tag, deployment, source):
    # 镜像保存部署树，有独立提交号；标签内的来源记录才与源码提交对应。
    with tempfile.TemporaryDirectory(prefix='nono-release-') as directory:
        root = Path(directory)
        git(root, 'init', '--bare')
        git(root, 'remote', 'add', 'mirror', mirror)
        git(root, 'config', 'remote.mirror.promisor', 'true')
        git(root, 'config', 'remote.mirror.partialclonefilter', 'blob:none')
        git(root, 'fetch', '--no-tags', '--filter=blob:none', '--depth=1', 'mirror', f'refs/tags/{tag}')
        if git(root, 'rev-parse', 'FETCH_HEAD^{commit}') != deployment:
            raise RuntimeError(f'核对期间镜像的 {tag} 标签发生变化')
        record = json.loads(git(root, 'show', 'FETCH_HEAD:selfhost/build-source.json'))
    if record != {'schema_version': 1, 'release_tag': tag, 'source_commit': source}:
        raise RuntimeError(f'更新镜像中 {tag} 的来源与源码标签不符')


def release_plan(root, upstream_tag, mirror=MIRROR, repo='Canda15/ok-wuthering-waves', force=False):
    recorded = json.loads((root / SOURCE).read_text(encoding='utf-8'))
    if recorded['tag'] != upstream_tag:
        raise ValueError('发布版本与实际合入的上游版本不同')
    source_tags = remote_tags(root, 'origin', upstream_tag)
    mirror_tags = remote_tags(root, mirror, upstream_tag)
    head = git(root, 'rev-parse', 'HEAD')
    if source_tags:
        last = sort_version_tags(source_tags)[0]
        oid = source_tags[last]
        git(root, 'merge-base', '--is-ancestor', oid, head)
        if last in mirror_tags:
            check_deployment(mirror, last, mirror_tags[last], oid)
        if oid == head:
            # 先前打标后发生构建失败时，应重跑同一提交，不消耗修订号。
            return last, not release_complete(repo, last) or last not in mirror_tags, False
        if not force and last in mirror_tags and release_complete(repo, last):
            # 只有同一官方快照才可跳过，否则上游同号重发也需要产生新修订。
            historical = git(root, 'show', f'{oid}:{SOURCE.as_posix()}')
            if json.loads(historical) == recorded:
                return last, False, False
    return next_revision(upstream_tag, set(source_tags) | set(mirror_tags)), True, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('sync', 'plan'))
    parser.add_argument('tag')
    parser.add_argument('--force', action='store_true', help='为同一上游版本的本地新提交准备修订')
    args = parser.parse_args()
    root = Path.cwd()
    if args.action == 'sync':
        if integrate(root, args.tag):
            print(f'已合入 {args.tag}')
        return
    tag, build, create = release_plan(root, args.tag, force=args.force)
    info = {'tag': tag, 'build': str(build).lower(), 'create': str(create).lower()}
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a', encoding='utf-8') as stream:
            for key, value in info.items():
                print(f'{key}={value}', file=stream)
    print(json.dumps(info, ensure_ascii=False))


if __name__ == '__main__':
    main()
