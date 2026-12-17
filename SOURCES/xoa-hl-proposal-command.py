#!/usr/bin/env python3
"""Private XO bridge command. Not an MCP tool or a network service."""
import importlib.util
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('create_mcp', HERE / 'xoa-hl-create-mcp.py')
mcp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mcp)
MAX_INPUT = mcp.MAX_INVENTORY + 65536
DATABASE = Path('/var/lib/xoa-hl/assistant/proposals.sqlite')


def execute(message, store):
    if not isinstance(message, dict):
        raise ValueError('invalid command')
    action = message.get('action')
    extra = {'begin': {'request'}, 'revoke': {'turn_id', 'reason'}, 'get': {'id'},
             'decide': {'id', 'decision', 'snapshot'}, 'propose': {'turn_id', 'request', 'spec', 'snapshot', 'live', 'replaces'},
             'complete': {'id', 'vm_id', 'error'}, 'build': {'id', 'event', 'detail'}}.get(action)
    optional = {'decision'} if action == 'begin' else set()
    if extra is None or not {'owner', 'session', 'action'} | extra <= set(message) <= {'owner', 'session', 'action'} | extra | optional:
        raise ValueError('invalid command')
    owner, session = message['owner'], message['session']
    store.actor(owner, session)
    if action == 'begin':
        return {'turn_id': store.begin_turn(owner, session, message['request'], message.get('decision'))}
    if action == 'revoke':
        changed = store.revoke_turn(owner, session, message['turn_id'], message['reason'])
        return {'revoked': changed}
    if action == 'propose':
        # Engine output is untrusted: the store validates it against the bridge's fresh inventory.
        try:
            plan = store.propose(owner, session, message['request'], message['spec'], message['snapshot'],
                                 turn_id=message['turn_id'], replaces=message['replaces'] or None, live=message['live'])
            return {'proposal': plan}
        except mcp.proposals.Rejected as error:
            return {'rejected': str(error)}
    if not isinstance(message['id'], str) or not 1 <= len(message['id']) <= 256:
        raise ValueError('invalid proposal')
    if action == 'get':
        return store.get(owner, session, message['id'])
    if action == 'complete':
        return store.complete(owner, session, message['id'], vm_id=message['vm_id'], error=message['error'])
    if action == 'build':
        return store.build(owner, session, message['id'], message['event'], message['detail'])
    result = store.decide(owner, session, message['id'], message['decision'], message['snapshot'])
    if result['status'] == 'executing':
        result = {**result, 'execution': store.execution(owner, session, message['id'])}
    return result


def serve(source, destination, database=DATABASE):
    # One request per process; no unbounded stream, path argument or credential.
    try:
        raw = source.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError('command too large')
        message = mcp.decode(raw)
        store = mcp.proposals.Proposals(database)
        try:
            result = execute(message, store)
        finally:
            store.close()
        output = {'ok': True, 'result': result}
    except Exception:
        # The caller reconciles unavailable/terminal plans via get. Neither
        # adapter details, SQLite paths nor request text enter error output.
        output = {'ok': False, 'error': 'proposal_unavailable'}
    destination.write((json.dumps(output, ensure_ascii=False, allow_nan=False) + '\n').encode())
    destination.flush()


if __name__ == '__main__':
    os.umask(0o077)
    serve(sys.stdin.buffer, sys.stdout.buffer)
