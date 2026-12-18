#!/usr/bin/env python3
"""Deterministic tests for the Laya request engine. No model, XO or network beyond loopback."""
import http.server
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'SOURCES' / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


engine = load('laya_engine', 'xoa-hl-laya-engine.py')
proposals = load('xoa_proposals', 'xoa-hl-proposals.py')
GIB = 1024 ** 3
REVISION = 'e4e9ddf21a7b1903b7acffd8814ad4307bf63a67'


def inventory(now=None, templates=None):
    disk = lambda gb, sr='sr-local': [{'userdevice': '0', 'size_bytes': gb * GIB, 'sr_id': sr}]
    return {'version': 3, 'complete': True, 'observed_at': now if now is not None else time.time(), 'data': {
        'hosts': [{'id': 'h1', 'name': 'dev72', 'cpus': 8, 'memory_free_mb': 6000, 'memory_total_mb': 32768, 'enabled': True, 'running': True}],
        'srs': [{'id': 'sr-local', 'name': 'Local storage', 'free_gb': 400, 'eligible_hosts': ['h1']},
                {'id': 'sr-nfs', 'name': 'NAS NFS', 'free_gb': 900, 'eligible_hosts': ['h1']}],
        'networks': [{'id': 'n1', 'name': 'Storage 10G', 'eligible_hosts': ['h1'], 'management': False},
                     {'id': 'n2', 'name': 'LAN', 'eligible_hosts': ['h1'], 'management': True},
                     {'id': 'n3', 'name': 'DMZ', 'eligible_hosts': ['h1'], 'management': False}],
        'templates': templates if templates is not None else [
            {'id': 't1', 'name': 'debian-12-cloud', 'description': 'Debian 12 server', 'eligible_hosts': ['h1'], 'disks': disk(10), 'vcpus': 1, 'memory_mb': 1024},
            {'id': 't2', 'name': 'almalinux-9-build', 'description': 'AlmaLinux 9 with RPM build tools', 'eligible_hosts': ['h1'], 'disks': disk(20), 'vcpus': 2, 'memory_mb': 4096},
            {'id': 't3', 'name': 'Other install media', 'description': 'stock', 'eligible_hosts': ['h1'], 'disks': [], 'vcpus': 1, 'memory_mb': 1024}],
        'vms': [{'name': 'debian-12-cloud-01'}, {'name': 'debian-12-cloud'}, {'name': 'almalinux-9-build'}, {'name': 'Other install media'}],
    }}


class FakeLaya:
    """Answers chosen per test; records the questions it was asked."""
    asked = []

    def __init__(self, answers):
        self.answers = answers

    def __call__(self, config):
        return self

    def predict(self, state, questions):
        FakeLaya.asked.append(sorted(questions))
        return {key: self.answers[key] for key in questions}, 42


class Down:
    def __call__(self, config):
        raise engine.LayaUnavailable('laya_transport')


def plan(text, laya=None, previous=None, locale='en', snapshot=None, pending=None, proposal_pending=None):
    message = {'request': text, 'locale': locale, 'inventory': snapshot or inventory(), 'previous': previous, 'laya': {},
               'pending': pending, 'proposal_pending': bool(previous) if proposal_pending is None else proposal_pending}
    return engine.plan(message, laya_factory=laya or Down())


CREATE_ALMA_SMALL = FakeLaya({'intent': {'choice': 'create', 'p': 0.97}, 'template': {'choice': 'almalinux-9-build', 'p': 0.81},
                              'size': {'choice': 'small', 'p': 0.9}})


class Parsing(unittest.TestCase):
    def test_english_numbers_units_and_name(self):
        facts = engine.parse_request(engine.normalize('Create a VM named Build-Box with 4 vCPU, 16 GB RAM and a 60 GB disk'))
        self.assertEqual(facts, {'vcpus': 4, 'memory_mb': 16384, 'disk_gb': 60, 'name': 'build-box'})

    def test_french_units_and_name(self):
        facts = engine.parse_request(engine.normalize('Crée une VM appelée web-01 avec 2 cœurs, 4 Go de mémoire et un disque de 30 Go'))
        self.assertEqual(facts, {'vcpus': 2, 'memory_mb': 4096, 'disk_gb': 30, 'name': 'web-01'})

    def test_japanese_full_width_digits_and_name(self):
        facts = engine.parse_request(engine.normalize('名前は「ｄｎｓ１」、メモリ２ＧＢ、ＣＰＵ２コア、ディスク１０ＧＢで作ってください'))
        self.assertEqual(facts, {'vcpus': 2, 'memory_mb': 2048, 'disk_gb': 10, 'name': 'dns1'})

    def test_unlabelled_sizes_split_into_memory_and_disk(self):
        facts = engine.parse_request(engine.normalize('a debian vm with 8gb and 100gb'))
        self.assertEqual((facts['memory_mb'], facts['disk_gb']), (8192, 100))

    def test_size_words_in_three_languages(self):
        for text, size in [('a tiny box', 'tiny'), ('une machine puissante', 'large'), ('小さめのVM', 'small'), ('普通のVM', 'medium')]:
            self.assertEqual(engine.parse_request(engine.normalize(text)).get('size_word'), size, text)

    def test_words_inside_other_words_do_not_match(self):
        facts = engine.parse_request(engine.normalize('un nombre de lighttpd serveurs from 2 to 4'))
        self.assertNotIn('name', facts)
        self.assertNotIn('size_word', facts)
        self.assertNotIn('disk_gb', facts)


class Planning(unittest.TestCase):
    def test_distinctive_words_pick_the_template_without_laya(self):
        FakeLaya.asked = []
        result = plan('I need a test VM for building RPMs, something like the build box but smaller', CREATE_ALMA_SMALL)
        self.assertEqual(result['kind'], 'proposal')
        self.assertEqual(result['spec'], {'name': 'almalinux-9-build-01', 'template': 'almalinux-9-build', 'vcpus': 2,
                                          'memory_mb': 2048, 'disk_gb': 20, 'sr': 'Local storage', 'network': 'LAN', 'tags': ['xoa-hl-assistant']})
        self.assertEqual(FakeLaya.asked, [['intent']])  # 'rpm' names the template, 'smaller' is a size word
        self.assertIn('matching "rpm"', result['text'])

    def test_template_options_exclude_templates_without_exactly_one_disk(self):
        questions = engine.questions_for(engine.usable_templates(inventory()['data']), True, False, False)
        self.assertEqual(sorted(questions['template']['criteria']), ['almalinux-9-build', 'debian-12-cloud'])

    def test_explicit_details_skip_laya_size_and_override_defaults(self):
        laya = FakeLaya({'intent': {'choice': 'create', 'p': 0.99}})
        FakeLaya.asked = []
        result = plan('create a debian-12-cloud vm named web with 4 vcpu, 8 GB ram, 15 GB disk on NAS NFS in the DMZ', laya)
        self.assertEqual(FakeLaya.asked, [['intent']])
        spec = result['spec']
        self.assertEqual((spec['name'], spec['template'], spec['vcpus'], spec['memory_mb'], spec['disk_gb'], spec['sr'], spec['network']),
                         ('web', 'debian-12-cloud', 4, 8192, 15, 'NAS NFS', 'DMZ'))

    def test_generated_name_skips_existing_vm_names(self):
        result = plan('create a debian-12-cloud vm', FakeLaya({'intent': {'choice': 'create', 'p': 0.9}, 'size': {'choice': 'medium', 'p': 0.3}}))
        self.assertEqual(result['spec']['name'], 'debian-12-cloud-02')
        self.assertEqual((result['spec']['vcpus'], result['spec']['memory_mb']), (1, 1024))

    def test_disk_below_template_is_raised(self):
        result = plan('create almalinux-9-build with a 5 GB disk', FakeLaya({'intent': {'choice': 'create', 'p': 0.9}, 'size': {'choice': 'small', 'p': 0.2}}))
        self.assertEqual(result['spec']['disk_gb'], 20)
        self.assertIn('raised', result['text'])

    def test_large_size_is_clamped_to_host_memory(self):
        snapshot = inventory(); snapshot['data']['hosts'][0].update(memory_free_mb=3000, memory_total_mb=3000)
        result = plan('a powerful debian-12-cloud vm', FakeLaya({'intent': {'choice': 'create', 'p': 0.9}}), snapshot=snapshot)
        self.assertEqual((result['spec']['vcpus'], result['spec']['memory_mb']), (8, 2560))
        self.assertIn('reduced', result['text'])

    def test_refusal_for_other_requests(self):
        result = plan('Please delete the old debian VM', FakeLaya({'intent': {'choice': 'other', 'p': 0.93}, 'template': {'choice': 'debian-12-cloud', 'p': 0.9},
                                                                  'size': {'choice': 'small', 'p': 0.9}}))
        self.assertEqual(result['kind'], 'refusal')
        self.assertNotIn('spec', result)

    def test_laya_down_still_honours_explicit_template(self):
        result = plan('create a debian-12-cloud vm with 2 GB RAM')
        self.assertEqual(result['kind'], 'proposal')
        self.assertEqual(result['decisions']['laya_error'], 'laya_transport')
        self.assertIn('did not answer', result['text'])

    def test_memory_below_schema_minimum_is_raised(self):
        result = plan('create a debian-12-cloud vm with 256 MB of RAM')
        self.assertEqual(result['kind'], 'proposal')
        self.assertEqual(result['spec']['memory_mb'], 512)
        self.assertIn('raised to the 0.5 GiB minimum', result['text'])

    def test_laya_down_without_template_asks_which_one(self):
        result = plan('make me a vm', locale='fr')
        self.assertEqual(result['kind'], 'clarify')
        self.assertIn('almalinux-9-build, debian-12-cloud', result['text'])

    def test_no_usable_template(self):
        result = plan('create a vm', snapshot=inventory(templates=[]), locale='ja')
        self.assertEqual(result['kind'], 'no_template')

    def test_correction_keeps_previous_and_applies_override(self):
        previous = plan('I need a test VM for building RPMs', CREATE_ALMA_SMALL)['spec']
        FakeLaya.asked = []
        result = plan('yes but 16 GB of RAM', CREATE_ALMA_SMALL, previous=previous)
        self.assertTrue(result['correction'])
        self.assertEqual(FakeLaya.asked, [])
        self.assertEqual({**previous, 'memory_mb': 16384}, result['spec'])

    def test_assent_confirms_the_pending_plan(self):
        previous = plan('I need a test VM for building RPMs', CREATE_ALMA_SMALL)['spec']
        for reply, locale in [('oui !', 'fr'), ('ok, go ahead', 'en'), ('do it', 'en'), ('はい、お願いします', 'ja'), ('oui, vas-y', 'fr')]:
            self.assertEqual(plan(reply, previous=previous, locale=locale)['kind'], 'confirm', reply)

    def test_assent_without_a_waiting_plan_builds_nothing(self):
        previous = plan('I need a test VM for building RPMs', CREATE_ALMA_SMALL)['spec']
        self.assertEqual(plan('ok', previous=previous, proposal_pending=False)['kind'], 'nothing_pending')
        self.assertEqual(plan('ok, go ahead', CREATE_ALMA_SMALL)['kind'], 'nothing_pending')

    def test_numbers_or_changes_are_never_a_confirmation(self):
        for reply in ['yes 16', 'yes but 16 GB of RAM', 'make it bigger', 'no']:
            self.assertFalse(engine.is_confirm(engine.normalize(reply)), reply)


class OperatingSystemGuard(unittest.TestCase):
    """Fixed rules before any model: x86 only, and a named OS needs its own template."""
    CREATE = FakeLaya({'intent': {'choice': 'create', 'p': 0.95}, 'size': {'choice': 'small', 'p': 0.8},
                       'template': {'choice': 'debian-12-cloud', 'p': 0.9}})

    def test_foreign_architectures_are_refused_with_the_reason(self):
        for request, arch in [('Create a Debian arm64 VM', 'ARM'), ('I want a Raspberry Pi OS virtual machine', 'ARM'),
                              ('Build an Ubuntu ppc64le server', 'POWER'), ('Debian pour s390x', 'IBM Z (s390x)'),
                              ('Create a RISC-V Fedora VM', 'RISC-V')]:
            result = plan(request, self.CREATE)
            self.assertEqual((result['kind'], result['decisions']['arch']), ('refusal', arch), request)
            self.assertIn('x86-64', result['text'])
            self.assertIn('debian-12-cloud', result['text'])
            self.assertNotIn('spec', result)

    def test_named_os_without_template_is_refused_not_replaced(self):
        for request, label in [('Create an Ubuntu 24.04 server', 'Ubuntu'), ('Create a Windows Server 2022 VM with IIS', 'Windows Server')]:
            result = plan(request, self.CREATE)
            self.assertEqual(result['kind'], 'refusal', request)
            self.assertIn('no %s template' % label, result['text'])
        self.assertIn('pas de modèle Ubuntu', plan('Crée un serveur Ubuntu', self.CREATE, locale='fr')['text'])

    def test_no_version_and_several_templates_of_that_os_asks(self):
        windows = lambda name, text: {'id': name, 'name': name, 'description': text, 'eligible_hosts': ['h1'],
                                      'disks': [{'userdevice': '0', 'size_bytes': 32 * GIB, 'sr_id': 'sr-local'}], 'vcpus': 2, 'memory_mb': 2048}
        snapshot = inventory(templates=[windows('windows-server-2022', 'Windows Server 2022 Core'),
                                        windows('windows-server-2025', 'Windows Server 2025 Desktop'), windows('windows-11', 'Windows 11')])
        result = plan('Create a Windows Server VM with IIS', self.CREATE, snapshot=snapshot)
        self.assertEqual((result['kind'], result['options']), ('clarify', ['windows-11', 'windows-server-2022', 'windows-server-2025']))
        self.assertIn('Which Windows Server template', result['text'])
        self.assertEqual(plan('Create a windows-server-2025 VM with IIS', self.CREATE, snapshot=snapshot)['spec']['template'], 'windows-server-2025')

    def test_missing_version_offers_the_same_os_only(self):
        result = plan('Create a Debian 13 VM', self.CREATE)
        self.assertEqual((result['kind'], result['options']), ('clarify', ['debian-12-cloud']))
        self.assertIn('no Debian 13 template', result['text'])

    def test_named_os_with_one_template_uses_it(self):
        result = plan('Create a small AlmaLinux VM', self.CREATE)
        self.assertEqual((result['kind'], result['spec']['template']), ('proposal', 'almalinux-9-build'))
        self.assertIn('the AlmaLinux template', result['text'])
        result = plan('Create a Debian 12 VM with 4 GB RAM', self.CREATE)
        self.assertEqual((result['spec']['template'], result['spec']['memory_mb']), ('debian-12-cloud', 4096))

    def test_macos_is_refused(self):
        result = plan('Create a macOS VM', self.CREATE)
        self.assertEqual((result['kind'], result['decisions']['rule']), ('refusal', 'os_not_allowed'))

    def test_detection(self):
        self.assertEqual(engine.os_of('windows server 2022 with iis'), ('windows', 'Windows Server', '2022'))
        self.assertEqual(engine.os_of('ubuntu server with 4 gb ram'), ('ubuntu', 'Ubuntu', None))
        self.assertEqual(engine.os_of('an arch vm with nginx'), ('arch', 'Arch Linux', None))
        self.assertIsNone(engine.os_of('a web server with nginx'))
        self.assertIsNone(engine.foreign_arch('a web server for the farm with 2 gb'))


class OpenQuestion(unittest.TestCase):
    """The user's screenshot: a template question, then a short answer, then 'ok, go ahead'."""
    TEMPLATES = [
        {'id': 't1', 'name': 'alpine-3-20-mini', 'description': 'Alpine Linux 3.20, minimal', 'eligible_hosts': ['h1'],
         'disks': [{'userdevice': '0', 'size_bytes': GIB, 'sr_id': 'sr-local'}], 'vcpus': 1, 'memory_mb': 512},
        {'id': 't2', 'name': 'almalinux-9-build', 'description': 'AlmaLinux 9 with RPM build tools', 'eligible_hosts': ['h1'],
         'disks': [{'userdevice': '0', 'size_bytes': 2 * GIB, 'sr_id': 'sr-local'}], 'vcpus': 2, 'memory_mb': 4096},
        {'id': 't3', 'name': 'XOA-HL Docker host v1', 'description': 'Docker on Alpine Linux', 'eligible_hosts': ['h1'],
         'disks': [{'userdevice': '0', 'size_bytes': 4 * GIB, 'sr_id': 'sr-local'}], 'vcpus': 1, 'memory_mb': 1024}]
    GUESS = FakeLaya({'intent': {'choice': 'create', 'p': 0.9}, 'size': {'choice': 'tiny', 'p': 0.7},
                      'template': {'choice': 'almalinux-9-build', 'p': 0.5, 'runner_up': 'alpine-3-20-mini'}})
    # Laya reads a bare template answer as 'not a create request'.
    OTHER = FakeLaya({'intent': {'choice': 'other', 'p': 0.9}, 'size': {'choice': 'tiny', 'p': 0.7}})

    def snapshot(self):
        return inventory(templates=self.TEMPLATES)

    def test_short_answer_completes_the_original_request(self):
        first = plan('create an damn small linux VM', self.GUESS, snapshot=self.snapshot())
        self.assertEqual(first['kind'], 'clarify')
        self.assertEqual(first['options'], ['almalinux-9-build', 'alpine-3-20-mini'])
        pending = {'request': 'create an damn small linux VM', 'options': first['options']}
        for answer in ['alpine mini', 'use alpine mini', 'alpine-3-20-mini']:
            FakeLaya.asked = []
            result = plan(answer, self.OTHER, snapshot=self.snapshot(), pending=pending)
            self.assertEqual(result['kind'], 'proposal', answer)
            self.assertEqual(result['spec']['template'], 'alpine-3-20-mini')
            self.assertEqual(result['spec']['memory_mb'], 2048)  # 'small' from the original request
            self.assertNotIn('intent', sum(FakeLaya.asked, []))

    def test_assent_to_a_question_repeats_the_choices(self):
        pending = {'request': 'create an damn small linux VM', 'options': ['almalinux-9-build', 'alpine-3-20-mini']}
        result = plan('ok, go ahead', self.OTHER, snapshot=self.snapshot(), pending=pending)
        self.assertEqual(result['kind'], 'clarify')
        self.assertEqual(result['options'], pending['options'])
        self.assertIn('alpine-3-20-mini', result['text'])

    def test_a_matched_template_is_never_refused(self):
        result = plan('alpine mini', self.OTHER, snapshot=self.snapshot())
        self.assertEqual(result['kind'], 'proposal')

    def test_halted_vm_is_sized_on_total_memory_and_says_it_cannot_start(self):
        snapshot = self.snapshot(); host = snapshot['data']['hosts'][0]
        host.update(memory_free_mb=37, memory_total_mb=8000)
        result = plan('create a small alpine mini vm', self.OTHER, snapshot=snapshot)
        self.assertEqual(result['spec']['memory_mb'], 2048)
        self.assertIn('cannot start yet', result['text'])
        self.assertEqual(proposals.validate(result['spec'], snapshot, time.time())['host'], 'dev72')

    def test_engine_output_passes_the_store_validation(self):
        snapshot = inventory()
        spec = plan('I need a test VM for building RPMs, something like the build box but smaller', CREATE_ALMA_SMALL, snapshot=snapshot)['spec']
        self.assertEqual(proposals.validate(spec, snapshot, time.time())['host'], 'dev72')


class Confidence(unittest.TestCase):
    def test_weak_template_choice_asks_between_the_top_two(self):
        laya = FakeLaya({'intent': {'choice': 'create', 'p': 0.95}, 'size': {'choice': 'small', 'p': 0.8},
                         'template': {'choice': 'debian-12-cloud', 'p': 0.5, 'runner_up': 'almalinux-9-build'}})
        result = plan('a vm for my homework', laya)
        self.assertEqual(result['kind'], 'clarify')
        self.assertIn('Most likely debian-12-cloud, otherwise almalinux-9-build', result['text'])
        self.assertNotIn('spec', result)

    def test_confident_laya_template_is_still_only_a_question(self):
        laya = FakeLaya({'intent': {'choice': 'create', 'p': 0.95}, 'size': {'choice': 'tiny', 'p': 0.9},
                         'template': {'choice': 'debian-12-cloud', 'p': 0.97, 'runner_up': 'almalinux-9-build'}})
        self.assertEqual(plan('spin up a tiny box for a dns resolver', laya)['kind'], 'clarify')

    def test_actions_on_existing_vms_are_refused_without_laya(self):
        FakeLaya.asked = []
        for text in ['Please shut down the build VM', 'Supprime la VM de test', '古いVMを再起動して']:
            self.assertEqual(plan(text, CREATE_ALMA_SMALL)['kind'], 'refusal', text)
        self.assertEqual(FakeLaya.asked, [])

    def test_template_words_ignore_generic_terms(self):
        name, _ = engine.keyword_template('a small test server image', engine.usable_templates(inventory()['data']))
        self.assertIsNone(name)
        name, matched = engine.keyword_template('une VM Debian', engine.usable_templates(inventory()['data']))
        self.assertEqual((name, matched), ('debian-12-cloud', ['debian']))

    def test_naming_the_template_after_a_question_proposes(self):
        result = plan('almalinux-9-build please', FakeLaya({'intent': {'choice': 'create', 'p': 0.7}, 'size': {'choice': 'small', 'p': 0.3}}))
        self.assertEqual((result['kind'], result['spec']['template']), ('proposal', 'almalinux-9-build'))


class StoreV3(unittest.TestCase):
    def test_template_disk_rules(self):
        snapshot = inventory()
        spec = {'name': 'x1', 'template': 'Other install media', 'vcpus': 1, 'memory_mb': 1024, 'disk_gb': 10, 'sr': 'Local storage', 'network': 'LAN'}
        with self.assertRaisesRegex(proposals.Rejected, 'template_without_disk'):
            proposals.validate(spec, snapshot, time.time())
        with self.assertRaisesRegex(proposals.Rejected, 'disk_smaller_than_template'):
            proposals.validate({**spec, 'template': 'almalinux-9-build', 'disk_gb': 10}, snapshot, time.time())
        snapshot['data']['templates'][1]['disks'] = None
        with self.assertRaisesRegex(proposals.Rejected, 'template_disks_unavailable'):
            proposals.validate({**spec, 'template': 'almalinux-9-build', 'disk_gb': 30}, snapshot, time.time())

    def test_live_lifecycle_records_creation_once(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory).chmod(0o700)
            store = proposals.Proposals(Path(directory) / 'state' / 'p.sqlite')
            turn = store.begin_turn('admin', 's', 'req')
            spec = {'name': 'x1', 'template': 'almalinux-9-build', 'vcpus': 2, 'memory_mb': 2048, 'disk_gb': 20, 'sr': 'Local storage', 'network': 'LAN'}
            plan_ = store.propose('admin', 's', 'req', spec, inventory(), turn_id=turn, live=True)
            self.assertEqual((plan_['mode'], plan_['live_execution_available'], plan_['created']), ('live', True, False))
            decided = store.decide('admin', 's', plan_['id'], 'approve', inventory())
            self.assertEqual(decided['status'], 'executing')
            execution = store.execution('admin', 's', plan_['id'])
            self.assertEqual(execution['resource_ids'], {'host': 'h1', 'template': 't2', 'sr': 'sr-local', 'network': 'n2'})
            done = store.complete('admin', 's', plan_['id'], vm_id='vm-uuid-1')
            self.assertEqual((done['status'], done['created'], done['vm_id']), ('created', True, 'vm-uuid-1'))
            with self.assertRaisesRegex(proposals.Rejected, 'proposal_unavailable'):
                store.complete('admin', 's', plan_['id'], error='late')
            events = [row[0] for row in store.db.execute('SELECT event FROM audit ORDER BY seq')]
            self.assertEqual(events[-2:], ['approved', 'created'])
            detail = json.loads(store.db.execute("SELECT detail FROM audit WHERE event='created'").fetchone()[0])
            self.assertEqual((detail['request'], detail['approver'], detail['vm_id']), ('req', 'admin', 'vm-uuid-1'))
            store.close()


class Client(unittest.TestCase):
    def serve(self, health, answers):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, value):
                body = json.dumps(value).encode()
                self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)

            def do_GET(self):
                self.reply(health)

            def do_POST(self):
                self.server.seen = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                self.server.auth = self.headers.get('Authorization')
                self.reply({'answers': answers})
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_loopback_only_and_pinned(self):
        for url in ['http://192.168.0.15:8000', 'https://127.0.0.1:1', 'http://user:pw@127.0.0.1:1', 'http://127.0.0.1:1/v1']:
            with self.assertRaises(engine.LayaUnavailable):
                engine.Laya({'url': url, 'revision': REVISION})
        with self.assertRaisesRegex(engine.LayaUnavailable, 'laya_not_pinned'):
            engine.Laya({'url': 'http://127.0.0.1:1', 'revision': 'main'})

    def test_predict_sends_key_and_validates_answers(self):
        question = engine.questions_for([], False, True, False)
        good = {'size': {'type': 'choice', 'choice': 'small', 'probabilities': {'tiny': 0.1, 'small': 0.7, 'medium': 0.1, 'large': 0.1}}}
        server = self.serve({'status': 'ok', 'revisions': {'multilingual': REVISION}}, good)
        with tempfile.NamedTemporaryFile('w') as key:
            key.write('LAYA_API_KEY=secret-key\nLAYA_SHA256_DIGESTS={}\n'); key.flush()
            client = engine.Laya({'url': 'http://127.0.0.1:%d' % server.server_port, 'revision': REVISION, 'key_file': key.name})
            answers, _ = client.predict({'request': 'x'}, question)
        self.assertEqual(answers, {'size': {'choice': 'small', 'p': 0.7, 'runner_up': 'tiny'}})
        self.assertEqual(server.auth, 'Bearer secret-key')
        self.assertEqual(server.seen['model'], 'multilingual')

    def test_wrong_revision_or_option_is_refused(self):
        question = engine.questions_for([], False, True, False)
        server = self.serve({'status': 'ok', 'revisions': {'multilingual': 'f' * 40}}, {})
        with self.assertRaisesRegex(engine.LayaUnavailable, 'laya_not_ready'):
            engine.Laya({'url': 'http://127.0.0.1:%d' % server.server_port, 'revision': REVISION}).predict({}, question)
        bad = {'size': {'choice': 'huge', 'probabilities': {'tiny': 0.1, 'small': 0.7, 'medium': 0.1, 'large': 0.1}}}
        server = self.serve({'status': 'ok', 'revisions': {}}, bad)
        with self.assertRaisesRegex(engine.LayaUnavailable, 'laya_invalid_answers'):
            engine.Laya({'url': 'http://127.0.0.1:%d' % server.server_port, 'revision': REVISION}).predict({}, question)

    def test_command_line_redacts_errors(self):
        script = ROOT / 'SOURCES' / 'xoa-hl-laya-engine.py'
        out = subprocess.run([sys.executable, '-I', str(script)], input=b'{"request": "secret text", "inventory": {"version": 2}}',
                             capture_output=True, check=True).stdout
        self.assertEqual(json.loads(out), {'ok': False, 'error': 'engine_unavailable'})
        message = {'request': 'create a debian-12-cloud vm', 'locale': 'en', 'inventory': inventory(), 'previous': None,
                   'laya': {'url': 'http://127.0.0.1:9', 'revision': REVISION, 'timeout': 1}}
        result = json.loads(subprocess.run([sys.executable, '-I', str(script)], input=json.dumps(message).encode(),
                                           capture_output=True, check=True).stdout)
        self.assertEqual((result['ok'], result['result']['kind'], result['result']['decisions']['laya_error']), (True, 'proposal', 'laya_transport'))


if __name__ == '__main__':
    unittest.main()
