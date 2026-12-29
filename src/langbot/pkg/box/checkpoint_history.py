"""Version metadata for the assistant's private, content-addressed checkpoints."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import uuid

from langbot_plugin.box.errors import BoxValidationError

from ..persistence.workspace_metadata import (
    delete_workspace_metadata,
    get_workspace_metadata,
    upsert_workspace_metadata,
)

_PREFIX = 'assistant_sandbox_revision_'
_MAX_BRANCHES = 8
_MAX_READ = 1024 * 1024


def require_settled(head):
    if head.get('checkout'):
        raise BoxValidationError('Retry the pending file checkout or cancel it before continuing')


def _index(head):
    """An existing single-head checkpoint already represents a valid main branch."""
    if 'history' in head:
        return copy.deepcopy(head['history'])
    revision = head['revision']
    return {'active': 'main', 'branches': {'main': revision}, 'versions': [revision], 'keep': 1}


def _tip(index):
    return index['branches'][index['active']]


def _trim(index):
    versions = index['versions']
    live = set(index['branches'].values()).union(versions[-index['keep'] :])
    index['versions'] = [version for version in versions if version in live]
    return index


def _archives(head):
    index = head.get('history')
    return set(index['versions']) - {_tip(index)} if index else set()


def _root(entry):
    return entry['path'].split('/', 1)[0]


def visible_entries(head):
    """The private manifest always describes the complete tree, even after a partial checkout."""
    if not head.get('roots'):
        return head['entries']
    roots = set(head['roots'])
    return [entry for entry in head['entries'] if _root(entry) in roots]


def merge_unloaded(old, head):
    roots = set(old['roots'])
    hidden = [entry for entry in old['entries'] if _root(entry) not in roots]
    written = {_root(entry) for entry in head['entries']}
    if any(_root(entry) in written for entry in hidden):
        raise BoxValidationError('A local path conflicts with an unloaded project root. Move it before saving')
    # Keep new top-level files visible on the next handoff. Missing *loaded* files are deletions.
    head['roots'] = sorted(roots | written)
    # Match the capture order: all names in one directory, then each subtree.
    head['entries'] = sorted(
        head['entries'] + hidden, key=lambda entry: (entry['path'].split('/')[:-1], entry['path'].rsplit('/', 1)[-1])
    )
    for entry in hidden:
        if entry['kind'] == 'file':
            key = entry['sha256']
            head['blobs'][key] = old['blobs'][key]


class CheckpointHistory:
    """Keep the active manifest in its original row and archive only retained predecessors."""

    def __init__(self, checkpoints):
        self.checkpoints = checkpoints
        self.ap = checkpoints.ap
        self.store = checkpoints.store

    @staticmethod
    def advance(old, revision):
        index = _index(old)
        index['versions'].append(revision)
        index['branches'][index['active']] = revision
        return _trim(index)

    @staticmethod
    async def _archived(uow, workspace, version):
        raw = await get_workspace_metadata(uow, workspace, _PREFIX + version)
        if raw is None:
            raise BoxValidationError('Missing checkpoint revision. Keep the current workspace intact')
        return json.loads(raw)

    async def collect(self, uow, context, old, new):
        """Run under the successful head CAS. No shared blob is removed until its last root disappears."""
        workspace = context.workspace_uuid
        before, after = _archives(old), _archives(new)
        removed, added = before - after, after - before
        if added:
            version = _tip(_index(old))
            if added != {version}:
                raise BoxValidationError('Invalid checkpoint history transition')
            manifest = {'entries': old['entries'], 'blobs': old['blobs']}
            await upsert_workspace_metadata(
                uow,
                workspace,
                _PREFIX + version,
                json.dumps(manifest, separators=(',', ':')),
                target=self.ap.persistence_mgr,
            )
        unused = set() if added else set(old.get('blobs', {}).values())
        for version in removed:
            unused.update((await self._archived(uow, workspace, version))['blobs'].values())
        if removed:
            await delete_workspace_metadata(uow, workspace, [_PREFIX + version for version in removed])
        unused.difference_update(new.get('blobs', {}).values())
        for version in after:
            if not unused:
                break
            unused.difference_update((await self._archived(uow, workspace, version))['blobs'].values())
        for ref in unused:
            await self.store.delete(context, ref)

    async def _manifest(self, context, head, version):
        index = _index(head)
        if version not in index['versions']:
            raise BoxValidationError('Unknown checkpoint version')
        if version == _tip(index):
            return {'entries': head['entries'], 'blobs': head['blobs']}
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            return await self._archived(uow, context.workspace_uuid, version)

    async def inspect(self, context, head, *, version, path=None, offset=0):
        """Listing reads only one manifest. Opening a file fetches exactly its immutable object."""
        manifest = await self._manifest(context, head, version)
        entries = manifest['entries']
        if path is None:
            page = entries[offset : offset + 100]
            end = offset + len(page)
            return {'entries': page, 'next_offset': end if end < len(entries) else None}
        item = next((entry for entry in entries if entry['path'] == path and entry['kind'] == 'file'), None)
        if item is None or item['size'] > _MAX_READ:
            raise BoxValidationError('Select an existing regular file of at most 1 MiB')
        digest = item['sha256']
        data = await self.store.get(context, manifest['blobs'][digest], max_bytes=max(1, item['size']))
        if hashlib.sha256(data).hexdigest() != digest:
            raise BoxValidationError('Stored checkpoint file has a different digest')
        return {'entry': item, 'content_base64': base64.b64encode(data).decode('ascii')}

    async def _diff(self, context, head, version, offset):
        previous = await self._manifest(context, head, version)
        before = {entry['path']: entry for entry in previous['entries']}
        after = {entry['path']: entry for entry in head['entries']}
        paths = [path for path in sorted(before.keys() | after.keys()) if before.get(path) != after.get(path)]
        page = [
            {'path': path, 'change': 'added' if path not in before else 'deleted' if path not in after else 'modified'}
            for path in paths[offset : offset + 100]
        ]
        end = offset + len(page)
        return {'entries': page, 'next_offset': end if end < len(paths) else None}

    async def _write(self, context, spec, transfer, raw, head, request):
        """Use the same compare-and-exchange as checkout, including recovery after a lost acknowledgement."""
        if spec.managed_assistant or head.get('pending_files') or head.get('roots'):
            raise BoxValidationError('Direct writes require a complete, saved local project')
        path = request.path
        if path.split('/')[0] in {'.skills', '.langbot-snapshots', 'inbox', 'outbox'}:
            raise BoxValidationError('Select a writable project path')
        entries = {e['path']: e for e in head['entries']}
        old = entries.get(path, {})
        if old and old['kind'] != 'file':
            raise BoxValidationError('Cannot replace a directory or link')
        data = base64.b64decode(request.content_base64, validate=True)
        digest = hashlib.sha256(data).hexdigest()
        entries[path] = dict(path=path, kind='file', mode=old.get('mode', 0o600), sha256=digest, size=len(data))
        ordered = sorted(entries.values(), key=lambda e: (e['path'].split('/')[:-1], e['path'].rsplit('/', 1)[-1]))
        try:
            self.checkpoints.validate_tree(spec, ordered)
        except ValueError as exc:
            raise BoxValidationError(str(exc)) from exc
        writer, info = await transfer(spec, identity=True)
        if (
            not self.checkpoints.supports_checkout(info)
            or info['awake']
            or not info['exists']
            or writer != head['writer']
        ):
            raise BoxValidationError('A direct write requires a sleeping local workspace and an atomic Runtime')
        await self.checkpoints.page_budget(ordered, info)
        target = {'write': path, 'sha256': digest}
        if 'checkout' not in head:
            await self.checkpoints.verify(spec, transfer, head, info['limit'])
            raw = await self.checkpoints._replace(context, raw, {**head, 'checkout': target})
        elif head['checkout'] != target:
            raise BoxValidationError('Another file checkout is pending')
        index = self.advance(head, uuid.uuid4().hex)
        needed = {e['sha256'] for e in ordered if e['kind'] == 'file'}
        refs = {key: value for key, value in head['blobs'].items() if key in needed}
        changed = {**head, 'entries': ordered, 'blobs': refs, 'history': index, 'activity': info.get('activity')}
        changed.pop('checkout', None)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid):
            if digest not in refs:
                refs[digest] = await self.store.put(
                    context, owner_type='workspace_checkpoint', owner='assistant', key=digest, value=data
                )
            result = await self.checkpoints.install(context, spec, transfer, raw, changed, writer, info, previous=head)
        return {**result, **index}

    async def run(self, context, spec, transfer, request):
        """All mutations require the administrator's observed head."""
        await self.store._validate(context)
        raw, head = await self.checkpoints.current(context)
        if not head.get('revision') or 'entries' not in head or ('activity' not in head and not head['entries']):
            raise BoxValidationError('Save a checkpoint before managing versions')
        index = _index(head)
        if request.action == 'list':
            if spec.managed_assistant or head.get('pending_files'):
                atomic_checkout = False
            else:
                _, info = await transfer(spec, identity=True)
                atomic_checkout = self.checkpoints.supports_checkout(info)
            actions = ['list', 'files', 'read', 'diff', 'fork', 'drop', 'retain']
            if atomic_checkout:
                actions.extend(('switch', 'rollback', 'load'))
                if not head.get('roots'):
                    actions.append('write')
            if head.get('checkout'):
                actions.append('cancel')
            return {
                'actions': actions,
                'revision': head['revision'],
                **index,
                'checkout': head.get('checkout'),
                'roots': head.get('roots', []),
                'atomic_checkout': atomic_checkout,
                'unsaved_changes': bool(head.get('pending_files')),
            }
        if request.action == 'diff':
            return await self._diff(context, head, request.version, request.offset or 0)
        if request.action in ('files', 'read'):
            return await self.inspect(
                context, head, version=request.version, path=request.path, offset=request.offset or 0
            )
        if head['revision'] != request.expected_revision:
            raise BoxValidationError('Checkpoint changed. Refresh the version list')
        action, name, version = request.action, request.branch, request.version
        if action == 'write':
            return await self._write(context, spec, transfer, raw, head, request)
        if action == 'retain':
            index['keep'] = request.keep
        elif action == 'fork':
            if name in index['branches'] or len(index['branches']) >= _MAX_BRANCHES:
                raise BoxValidationError('Branch already exists or the branch limit was reached')
            if version not in index['versions']:
                raise BoxValidationError('Unknown checkpoint version')
            index['branches'][name] = version
        elif action == 'drop':
            if name in ('main', index['active']) or name not in index['branches']:
                raise BoxValidationError('Select an inactive branch other than main')
            del index['branches'][name]
        elif action in ('switch', 'rollback', 'load'):
            if action == 'switch':
                if name not in index['branches']:
                    raise BoxValidationError('Unknown checkpoint branch')
                index['active'] = name
            elif action == 'rollback':
                if version not in index['versions']:
                    raise BoxValidationError('Unknown checkpoint version')
                index['branches'][index['active']] = version
            return await self._checkout(context, spec, transfer, raw, head, index, request.roots)
        elif action != 'cancel' or not head.get('checkout'):
            raise BoxValidationError('No matching checkpoint action')
        if action != 'cancel':
            require_settled(head)
        changed = {**head, 'history': _trim(index), 'revision': uuid.uuid4().hex}
        changed.pop('checkout', None)
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await self.checkpoints._replace(context, raw, changed)
            if action == 'cancel':
                await self.checkpoints.verify(spec, transfer, head)
            await self.collect(uow, context, head, changed)
        return {'revision': changed['revision'], **changed['history']}

    async def _checkout(self, context, spec, transfer, raw, head, index, roots):
        if spec.managed_assistant:
            raise BoxValidationError('Managed OpenSandbox does not support in-place checkout or partial loading')
        if head.get('pending_files'):
            raise BoxValidationError('Save or explicitly restore unsaved workspace changes before checkout')
        writer, info = await transfer(spec, identity=True)
        if not self.checkpoints.supports_checkout(info) or info['awake']:
            raise BoxValidationError('File checkout requires the sleeping local workspace and an atomic Runtime')
        target = {'branch': index['active'], 'version': _tip(index)}
        manifest = await self._manifest(context, head, target['version'])
        changed = {**head, **manifest, 'history': _trim(index), 'activity': info.get('activity')}
        changed.pop('checkout', None)
        changed.pop('roots', None)
        if roots:
            available = {_root(entry) for entry in manifest['entries']}
            if len(set(roots)) != len(roots) or set(roots) - available:
                raise BoxValidationError('Select distinct top-level project names from the saved version')
            # Keep Runtime-created directories visible so a new session can safely reuse them.
            changed['roots'] = sorted(set(roots) | (available & {'.home', 'inbox', 'outbox'}))
            target['roots'] = changed['roots']
        # Retained versions can outlive a quota or transport limit change. Reject an
        # impossible checkout before publishing a pending operation that blocks opens.
        visible = visible_entries(changed)
        try:
            self.checkpoints.validate_tree(spec, changed['entries'])
            if roots:
                self.checkpoints.validate_tree(spec, visible)
        except ValueError as exc:
            raise BoxValidationError(str(exc)) from exc
        if roots is not None and (not info['exists'] or writer != head['writer']):
            # Explicit handoff. The regular install path refuses a different existing tree.
            require_settled(head)
            result = await self.checkpoints.install(context, spec, transfer, raw, changed, writer, info)
            return {**result, **changed['history'], 'roots': changed.get('roots', [])}
        if writer != head['writer'] or not info['exists']:
            raise BoxValidationError('Restore the current checkpoint before switching versions')
        if 'checkout' not in head:
            # Refuse dirty trees before claiming the operation. The Runtime checks again at exchange.
            await self.checkpoints.page_budget(visible, info)
            await self.checkpoints.verify(spec, transfer, head, info['limit'])
            raw = await self.checkpoints._replace(context, raw, {**head, 'checkout': target})
        elif head['checkout'] != target:
            raise BoxValidationError('Another file checkout is pending')
        result = await self.checkpoints.install(
            context,
            spec,
            transfer,
            raw,
            changed,
            writer,
            info,
            previous=head,
        )
        return {**result, **changed['history'], 'roots': changed.get('roots', [])}
