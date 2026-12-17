#!/usr/bin/env python3
"""Proposal and approval state. No XO client or network; live creation runs in the XO bridge."""
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

HERE = Path(__file__).resolve().parent
SCHEMA = json.loads((HERE / 'xoa-hl-create-vm.schema.json').read_text())


class Rejected(ValueError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def validate(spec, snapshot, now, max_age=30):
    if not isinstance(snapshot, dict) or type(snapshot.get('observed_at')) not in (int, float) or not math.isfinite(snapshot['observed_at']) or not 0 <= now - snapshot['observed_at'] <= max_age:
        raise Rejected('stale_snapshot')
    # History is useful to the model but is not a collision/placement inventory.
    # Only the trusted adapter may assert completeness, after all reads succeed.
    if snapshot.get('version') not in (2, 3) or snapshot.get('complete') is not True:
        raise Rejected('incomplete_snapshot')
    if not isinstance(spec, dict) or set(spec) - set(SCHEMA['properties']) or not set(SCHEMA['required']) <= set(spec):
        raise Rejected('invalid_schema')
    try:
        encoded_size = len(canonical(spec).encode())
    except (ValueError, TypeError):
        raise Rejected('invalid_schema')
    if encoded_size > 65536:
        raise Rejected('spec_too_large')
    for key, value in spec.items():
        rule = SCHEMA['properties'][key]
        kind = rule['type']
        if kind == 'integer':
            if type(value) is not int or value < rule.get('minimum', value) or value > rule.get('maximum', value):
                raise Rejected('invalid_schema')
        elif kind == 'string':
            if not isinstance(value, str) or len(value) < rule.get('minLength', 0) or len(value) > rule.get('maxLength', len(value)) or ('pattern' in rule and re.fullmatch(rule['pattern'], value) is None):
                raise Rejected('invalid_schema')
        elif kind == 'array':
            if not isinstance(value, list) or len(value) > rule['maxItems'] or not all(isinstance(item, str) and 1 <= len(item) <= rule['items']['maxLength'] for item in value) or len(set(value)) != len(value):
                raise Rejected('invalid_schema')
        elif kind == 'object' and key == 'software':
            valid_software(value, rule)
        else:
            raise Rejected('unsupported_schema')
    data = snapshot.get('data', {})
    try:
        if not isinstance(data, dict):
            raise Rejected('invalid_snapshot')
        for collection in ('hosts', 'srs', 'networks', 'templates'):
            if not isinstance(data[collection], list):
                raise Rejected('invalid_snapshot')
            names = [item['name'] for item in data[collection]]
            ids = [item['id'] for item in data[collection]]
            if not all(isinstance(value, str) and value for value in names + ids) or len(set(ids)) != len(ids):
                raise Rejected('invalid_snapshot')
            if len(set(names)) != len(names):
                raise Rejected('ambiguous_snapshot')
        if not isinstance(data['vms'], list) or not all(isinstance(vm, dict) and isinstance(vm.get('name'), str) for vm in data['vms']):
            raise Rejected('invalid_snapshot')
        host_ids = {host['id'] for host in data['hosts']}
        for collection in ('srs', 'networks', 'templates'):
            for item in data[collection]:
                eligible = item['eligible_hosts']
                if not isinstance(eligible, list) or not all(isinstance(value, str) and value in host_ids for value in eligible) or len(set(eligible)) != len(eligible):
                    raise Rejected('invalid_snapshot')
        for host in data['hosts']:
            if type(host['cpus']) is not int or host['cpus'] < 1 or type(host['enabled']) is not bool or type(host['running']) is not bool:
                raise Rejected('invalid_snapshot')
            if not finite_capacity(host['memory_free_mb']) or not finite_capacity(host.get('memory_total_mb', 0)):
                raise Rejected('invalid_snapshot')
        if any(not finite_capacity(sr['free_gb']) for sr in data['srs']):
            raise Rejected('invalid_snapshot')
        for field, collection in [('template', 'templates'), ('network', 'networks'), ('sr', 'srs')]:
            if spec[field] not in {r['name'] for r in data[collection]}:
                raise Rejected('unknown_' + field)
        if spec['name'] in {v['name'] for v in data['vms']}:
            raise Rejected('name_collision')
        hosts = data['hosts']
        if 'host' in spec:
            hosts = [h for h in hosts if h['name'] == spec['host']]
            if not hosts:
                raise Rejected('unknown_host')
        sr = next(r for r in data['srs'] if r['name'] == spec['sr'])
        network = next(r for r in data['networks'] if r['name'] == spec['network'])
        template = next(r for r in data['templates'] if r['name'] == spec['template'])
        if snapshot['version'] == 3:
            template_disk(template, spec['disk_gb'])
        # Building and testing needs a cloud-init template of the same family.
        if 'software' in spec and template.get('cloud') != spec['software']['family']:
            raise Rejected('template_not_cloud')
        if sr['free_gb'] < spec['disk_gb']:
            raise Rejected('insufficient_storage')
        possible = [h for h in hosts if h['enabled'] and h['running'] and h['cpus'] >= spec['vcpus'] and capacity_mb(h) >= spec['memory_mb'] and all(h['id'] in item['eligible_hosts'] for item in (sr, network, template))]
        if not possible:
            raise Rejected('no_feasible_host')
    except (KeyError, TypeError, StopIteration, AttributeError):
        raise Rejected('invalid_snapshot')
    # Fully resolve an omitted host before presenting the immutable proposal.
    return {**spec, 'host': sorted(h['name'] for h in possible)[0] if 'host' not in spec else spec['host']}


def valid_software(value, rule):
    props = rule['properties']
    if not isinstance(value, dict) or not set(rule['required']) <= set(value) <= set(props) or value['family'] not in props['family']['enum']:
        raise Rejected('invalid_schema')
    if 'upgrade' in value and type(value['upgrade']) is not bool:
        raise Rejected('invalid_schema')
    for key in ('packages', 'services'):
        items = value[key]
        if not isinstance(items, list) or len(items) > props[key]['maxItems'] or len(set(items)) != len(items) or not all(
                isinstance(item, str) and re.fullmatch(props[key]['items']['pattern'], item) and len(item) <= 63 for item in items):
            raise Rejected('invalid_schema')
    for key in ('ports', 'hard_ports'):
        items = value[key]
        if not isinstance(items, list) or len(items) > 3 or len(set(items)) != len(items) or not all(type(p) is int and 1 <= p <= 65535 for p in items):
            raise Rejected('invalid_schema')
    if not set(value['hard_ports']) <= set(value['ports']):
        raise Rejected('invalid_schema')


def template_disk(template, disk_gb):
    """v1 creation needs exactly one known template disk no larger than the request."""
    disks = template.get('disks')
    if disks is None:
        raise Rejected('template_disks_unavailable')
    if not isinstance(disks, list):
        raise Rejected('invalid_snapshot')
    if not disks:
        raise Rejected('template_without_disk')
    if len(disks) > 1:
        raise Rejected('template_multiple_disks')
    size = disks[0].get('size_bytes') if isinstance(disks[0], dict) else None
    if type(size) is not int or size < 0:
        raise Rejected('template_disks_unavailable')
    if disk_gb * 1024 ** 3 < size:
        raise Rejected('disk_smaller_than_template')


def capacity_mb(host):
    # VMs are created halted: a host must be able to hold it, not have it free now.
    return host['memory_total_mb'] if 'memory_total_mb' in host else host['memory_free_mb']


def finite_capacity(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def resource_ids(spec, snapshot):
    return {field: next(item['id'] for item in snapshot['data'][collection] if item['name'] == spec[field])
            for field, collection in [('host', 'hosts'), ('template', 'templates'), ('sr', 'srs'), ('network', 'networks')]}


class Proposals:
    # daily_quota=None (the default) means no daily approval limit.
    def __init__(self, database, *, daily_quota=None, ttl=300, clock=time.time):
        if (daily_quota is not None and (type(daily_quota) is not int or daily_quota < 1)) or not 1 <= ttl <= 3600:
            raise ValueError('invalid proposal policy')
        path = Path(database)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.stat().st_mode & 0o077 or path.parent.stat().st_uid != os.getuid():
            raise ValueError('proposal state requires a private owned directory')
        if path.exists() and (path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid()):
            raise ValueError('proposal database must be a private owned regular file')
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600); os.close(fd)
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS proposals(
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, session TEXT NOT NULL,
            request TEXT NOT NULL, spec TEXT NOT NULL, digest TEXT NOT NULL,
            snapshot_digest TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
            status TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS turns(
            owner TEXT NOT NULL, session TEXT NOT NULL, id TEXT NOT NULL,
            request TEXT NOT NULL, expires REAL NOT NULL, active INTEGER NOT NULL,
            PRIMARY KEY(owner, session));
          CREATE TABLE IF NOT EXISTS audit(
            seq INTEGER PRIMARY KEY, at REAL NOT NULL, owner TEXT NOT NULL,
            session TEXT NOT NULL, proposal_id TEXT, event TEXT NOT NULL, detail TEXT NOT NULL);
        ''')
        # Multiple newly started workers may open the same older database.
        # Serialize column discovery and migration with their state changes.
        with self.transaction():
            columns = {row['name'] for row in self.db.execute('PRAGMA table_info(proposals)')}
            for column in ('resource_ids', 'turn_id', 'mode', 'vm_id'):
                if column not in columns:
                    self.db.execute('ALTER TABLE proposals ADD COLUMN ' + column + ' TEXT')
        self.quota, self.ttl, self.clock = daily_quota, ttl, clock

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def actor(self, owner, session):
        if not all(isinstance(x, str) and 0 < len(x) <= 256 for x in (owner, session)):
            raise Rejected('invalid_identity')

    def event(self, owner, session, ident, event, detail):
        self.db.execute('INSERT INTO audit(at,owner,session,proposal_id,event,detail) VALUES(?,?,?,?,?,?)',
                        (self.clock(), owner, session, ident, event, canonical(detail)))

    def used(self, owner, now):
        day = int(now // 86400) * 86400
        return self.db.execute("SELECT count(*) FROM audit WHERE owner=? AND event IN ('approved_dry_run','approved') AND at>=? AND at<?", (owner, day, day + 86400)).fetchone()[0]

    def over_quota(self, owner, now):
        return self.quota is not None and self.used(owner, now) >= self.quota

    def public(self, row):
        live = row['mode'] == 'live'
        result = {'id': row['id'], 'spec': json.loads(row['spec']), 'digest': row['digest'],
                  'expires_at': row['expires'], 'status': row['status'], 'mode': 'live' if live else 'propose_only',
                  'created': row['status'] in ('created', 'building', 'ready', 'build_failed'), 'live_execution_available': live}
        if row['vm_id']:
            result['vm_id'] = row['vm_id']
        return result

    def propose(self, owner, session, request, spec, snapshot, *, turn_id, replaces=None, live=False):
        self.actor(owner, session)
        if not isinstance(request, str) or not 0 < len(request) <= 16384:
            raise Rejected('invalid_request')
        if type(live) is not bool:
            raise Rejected('invalid_mode')
        now = self.clock()
        self.assert_turn(owner, session, turn_id, request)
        try:
            resolved = validate(spec, snapshot, now)
        except Rejected as error:
            with self.transaction():
                self.assert_turn(owner, session, turn_id, request)
                if replaces:
                    self.db.execute("UPDATE proposals SET status='invalidated' WHERE id=? AND owner=? AND session=? AND status='pending'", (replaces, owner, session))
                self.event(owner, session, None, 'preflight_rejected', {'reason': str(error), 'request': request})
            raise
        encoded = canonical(resolved)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        snapshot_digest = hashlib.sha256(canonical(snapshot).encode()).hexdigest()
        ident = secrets.token_urlsafe(32)
        failure = None
        with self.transaction():
            # Inventory is read before this transaction. Cancellation may have
            # committed while that read/validation was in flight.
            self.assert_turn(owner, session, turn_id, request)
            if self.over_quota(owner, now):
                failure = 'daily_quota'
            pending = self.db.execute("SELECT count(*) FROM proposals WHERE owner=? AND status='pending' AND expires>?", (owner, now)).fetchone()[0]
            if pending >= 10 and not replaces:
                failure = failure or 'pending_limit'
            if replaces:
                row = self.db.execute('SELECT * FROM proposals WHERE id=? AND owner=? AND session=?', (replaces, owner, session)).fetchone()
                if row is None or row['status'] != 'pending':
                    failure = failure or 'proposal_unavailable'
                elif failure:
                    self.db.execute("UPDATE proposals SET status='invalidated' WHERE id=?", (replaces,))
                elif not failure:
                    self.db.execute("UPDATE proposals SET status='superseded' WHERE id=?", (replaces,))
                    self.event(owner, session, replaces, 'superseded', {'replacement_id': ident})
            if failure:
                self.event(owner, session, None, 'preflight_rejected', {'reason': failure, 'request': request})
            else:
                bindings = resource_ids(resolved, snapshot)
                deadline = self.db.execute('SELECT expires FROM turns WHERE owner=? AND session=?', (owner, session)).fetchone()[0]
                self.db.execute('INSERT INTO proposals(id,owner,session,request,spec,digest,snapshot_digest,created,expires,status,resource_ids,turn_id,mode) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                (ident, owner, session, request, encoded, digest, snapshot_digest, now, min(now + self.ttl, deadline), 'pending', canonical(bindings), turn_id, 'live' if live else 'propose_only'))
                self.event(owner, session, ident, 'proposed', {'request': request, 'spec': resolved, 'digest': digest, 'snapshot_digest': snapshot_digest, 'resource_ids': bindings})
        if failure:
            raise Rejected(failure)
        return self.get(owner, session, ident)

    def get(self, owner, session, ident):
        self.actor(owner, session)
        row = self.db.execute('SELECT * FROM proposals WHERE id=? AND owner=? AND session=?', (ident, owner, session)).fetchone()
        if row is None:
            raise Rejected('proposal_unavailable')
        return self.public(row)

    def decide(self, owner, session, ident, decision, snapshot=None):
        self.actor(owner, session)
        if decision not in ('approve', 'reject'):
            raise Rejected('invalid_decision')
        now, failure, result = self.clock(), None, None
        with self.transaction():
            row = self.db.execute('SELECT * FROM proposals WHERE id=? AND owner=? AND session=?', (ident, owner, session)).fetchone()
            if row is None or row['status'] != 'pending':
                failure = 'proposal_unavailable'
            elif now >= row['expires']:
                failure = 'proposal_expired'
                self.db.execute("UPDATE proposals SET status='expired' WHERE id=?", (ident,))
            elif not self.turn_current(owner, session, row['turn_id']):
                failure = 'turn_unavailable'
                self.db.execute("UPDATE proposals SET status='invalidated' WHERE id=?", (ident,))
            elif decision == 'reject':
                self.db.execute("UPDATE proposals SET status='rejected' WHERE id=?", (ident,))
                self.event(owner, session, ident, 'rejected', {'digest': row['digest']})
            else:
                if self.over_quota(owner, now):
                    failure = 'daily_quota'
                else:
                    try:
                        current = validate(json.loads(row['spec']), snapshot, now)
                        if canonical(current) != row['spec']:
                            raise Rejected('spec_changed')
                        if canonical(resource_ids(current, snapshot)) != row['resource_ids']:
                            raise Rejected('resource_replaced')
                    except Rejected as error:
                        failure = str(error)
                if failure:
                    self.db.execute("UPDATE proposals SET status='invalidated' WHERE id=?", (ident,))
                else:
                    # A live plan moves to executing exactly once; the bridge then reports the outcome.
                    live = row['mode'] == 'live'
                    status, event = ('executing', 'approved') if live else ('approved_dry_run', 'approved_dry_run')
                    self.db.execute('UPDATE proposals SET status=? WHERE id=?', (status, ident))
                    self.event(owner, session, ident, event, {'request': row['request'], 'spec': json.loads(row['spec']),
                               'digest': row['digest'], 'preflight_snapshot_digest': row['snapshot_digest'],
                               'approval_snapshot_digest': hashlib.sha256(canonical(snapshot).encode()).hexdigest(),
                               'approver': owner, 'created': False})
            if failure:
                self.event(owner, session, ident, 'decision_rejected', {'reason': failure})
            else:
                result = self.public(self.db.execute('SELECT * FROM proposals WHERE id=?', (ident,)).fetchone())
        if failure:
            raise Rejected(failure)
        return result

    def execution(self, owner, session, ident):
        """Private to the bridge: the approved spec and bound IDs of an executing plan."""
        self.actor(owner, session)
        row = self.db.execute("SELECT * FROM proposals WHERE id=? AND owner=? AND session=? AND status='executing'", (ident, owner, session)).fetchone()
        if row is None:
            raise Rejected('proposal_unavailable')
        return {'spec': json.loads(row['spec']), 'resource_ids': json.loads(row['resource_ids']), 'request': row['request']}

    BUILD_EVENTS = {'build_started': 'building', 'build_step': None, 'vm_replaced': None, 'build_ready': 'ready', 'build_failed': 'build_failed'}

    def build(self, owner, session, ident, event, detail):
        """Record the build-and-test loop of a created VM. Terminal outcomes are written once."""
        self.actor(owner, session)
        if event not in self.BUILD_EVENTS or not isinstance(detail, dict) or len(canonical(detail).encode()) > 16384:
            raise Rejected('invalid_build_event')
        with self.transaction():
            row = self.db.execute("SELECT * FROM proposals WHERE id=? AND owner=? AND session=? AND status IN ('created','building')",
                                  (ident, owner, session)).fetchone()
            if row is None:
                raise Rejected('proposal_unavailable')
            if event == 'vm_replaced':
                vm_id = detail.get('vm_id')
                if not isinstance(vm_id, str) or not 0 < len(vm_id) <= 256:
                    raise Rejected('invalid_build_event')
                self.db.execute('UPDATE proposals SET vm_id=? WHERE id=?', (vm_id, ident))
            status = self.BUILD_EVENTS[event]
            if status:
                self.db.execute('UPDATE proposals SET status=? WHERE id=?', (status, ident))
            self.event(owner, session, ident, event, detail)
            return {'status': status or row['status']}

    def complete(self, owner, session, ident, *, vm_id=None, error=None):
        """Record the XO outcome of an executing plan once; later reports are refused."""
        self.actor(owner, session)
        ok = isinstance(vm_id, str) and 0 < len(vm_id) <= 256 and error is None
        if not ok and not (vm_id is None and isinstance(error, str) and 0 < len(error) <= 128):
            raise Rejected('invalid_outcome')
        with self.transaction():
            row = self.db.execute("SELECT * FROM proposals WHERE id=? AND owner=? AND session=? AND status='executing'", (ident, owner, session)).fetchone()
            if row is None:
                raise Rejected('proposal_unavailable')
            self.db.execute('UPDATE proposals SET status=?, vm_id=? WHERE id=?', ('created' if ok else 'failed', vm_id, ident))
            self.event(owner, session, ident, 'created' if ok else 'creation_failed',
                       {'request': row['request'], 'spec': json.loads(row['spec']), 'digest': row['digest'],
                        'approver': owner, **({'vm_id': vm_id} if ok else {'error': error})})
            return self.public(self.db.execute('SELECT * FROM proposals WHERE id=?', (ident,)).fetchone())

    def turn_current(self, owner, session, turn_id):
        if not isinstance(turn_id, str) or not 1 <= len(turn_id) <= 256:
            return False
        row = self.db.execute('SELECT * FROM turns WHERE owner=? AND session=?', (owner, session)).fetchone()
        return row is not None and row['id'] == turn_id and row['active'] == 1 and self.clock() < row['expires']

    def assert_turn(self, owner, session, turn_id, request=None):
        self.actor(owner, session)
        if not self.turn_current(owner, session, turn_id):
            raise Rejected('turn_unavailable')
        if request is not None:
            row = self.db.execute('SELECT request FROM turns WHERE owner=? AND session=?', (owner, session)).fetchone()
            if row['request'] != request:
                raise Rejected('turn_unavailable')

    def begin_turn(self, owner, session, request, decision=None):
        """Trusted supervisor only: replace this conversation's active turn."""
        self.actor(owner, session)
        if not isinstance(request, str) or not 0 < len(request) <= 16384:
            raise Rejected('invalid_request')
        # The engine's reasons, kept so an administrator's test can be reviewed later.
        if decision is not None and (not isinstance(decision, dict) or len(canonical(decision)) > 8192):
            raise Rejected('invalid_decision')
        turn_id = secrets.token_urlsafe(32)
        with self.transaction():
            self._invalidate(owner, session, 'new_request')
            self.db.execute('INSERT INTO turns VALUES(?,?,?,?,?,1) ON CONFLICT(owner,session) DO UPDATE SET id=excluded.id,request=excluded.request,expires=excluded.expires,active=1',
                            (owner, session, turn_id, request, self.clock() + self.ttl))
            self.event(owner, session, None, 'turn_started', {'turn_id': turn_id, 'request': request, 'decision': decision})
        return turn_id

    def revoke_turn(self, owner, session, turn_id, reason='cancelled'):
        """Revocation survives restart; late cleanup cannot revoke a newer turn."""
        self.actor(owner, session)
        if reason not in ('cancelled', 'disconnected', 'disabled'):
            raise Rejected('invalid_invalidation')
        with self.transaction():
            row = self.db.execute('SELECT id,active FROM turns WHERE owner=? AND session=?', (owner, session)).fetchone()
            if row is None or row['id'] != turn_id or row['active'] != 1:
                return False
            self.db.execute('UPDATE turns SET active=0 WHERE owner=? AND session=?', (owner, session))
            self._invalidate(owner, session, reason)
            self.event(owner, session, None, 'turn_revoked', {'turn_id': turn_id, 'reason': reason})
        return True

    def _invalidate(self, owner, session, reason):
        pending = self.db.execute("SELECT id FROM proposals WHERE owner=? AND session=? AND status='pending'", (owner, session)).fetchall()
        for row in pending:
            self.db.execute("UPDATE proposals SET status='invalidated' WHERE id=?", (row['id'],))
            self.event(owner, session, row['id'], 'invalidated', {'reason': reason})
        return len(pending)

    def invalidate_pending(self, owner, session, *, turn_id):
        """A retry clears its prior plans only while its turn is still active."""
        with self.transaction():
            self.assert_turn(owner, session, turn_id)
            return self._invalidate(owner, session, 'new_request')
