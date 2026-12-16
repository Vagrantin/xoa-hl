#!/usr/bin/env python3
"""Bounded client for the appliance-local small language model (llama-server).

The model never writes free text into a plan: every answer is forced into a
JSON schema whose choices come from the live inventory or a closed catalog,
then validated again here and by the caller.
"""
import ipaddress
import json
import re
import time
from urllib import error, parse, request as urlrequest

MAX_RESPONSE = 256 * 1024
NAME = re.compile(r'^[a-z0-9][a-z0-9.+_-]{0,62}$')


class SlmUnavailable(RuntimeError):
    pass


def loopback_url(value):
    url = parse.urlsplit(value if isinstance(value, str) else '')
    try:
        loopback = url.hostname == 'localhost' or ipaddress.ip_address(url.hostname or '').is_loopback
    except ValueError:
        loopback = False
    if url.scheme != 'http' or not loopback or url.username or url.password or url.query or url.fragment or url.path not in ('', '/'):
        raise SlmUnavailable('slm_url_not_loopback')
    return value.rstrip('/')


def read_key(path):
    """A bare key, or the service environment file holding LLAMA_API_KEY=."""
    with open(path, encoding='ascii') as stream:
        lines = [line.strip() for line in stream if line.strip()]
    keyed = [line.split('=', 1)[1] for line in lines if line.startswith('LLAMA_API_KEY=')]
    return (keyed[0] if keyed else lines[0] if len(lines) == 1 else '') or None


def check(value, schema):
    """Small JSON Schema subset used by the plans: object, enum, array, string pattern, integer range."""
    if 'enum' in schema:
        return value in schema['enum']
    kind = schema.get('type')
    if kind == 'object':
        props = schema['properties']
        return (isinstance(value, dict) and set(value) <= set(props) and set(schema.get('required', [])) <= set(value)
                and all(check(value[key], props[key]) for key in value))
    if kind == 'array':
        return (isinstance(value, list) and len(value) <= schema.get('maxItems', len(value))
                and all(check(item, schema['items']) for item in value))
    if kind == 'string':
        return (isinstance(value, str) and len(value) <= schema.get('maxLength', 4096)
                and ('pattern' not in schema or re.fullmatch(schema['pattern'], value) is not None))
    if kind == 'integer':
        return type(value) is int and schema.get('minimum', value) <= value <= schema.get('maximum', value)
    return False


class Slm:
    def __init__(self, config):
        if not isinstance(config, dict):
            raise SlmUnavailable('slm_not_configured')
        self.url = loopback_url(config.get('url'))
        self.model = config.get('model') if isinstance(config.get('model'), str) else 'default'
        self.timeout = float(config.get('timeout', 90))
        self.key = read_key(config['key_file']) if config.get('key_file') else None
        self.opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))

    def ask(self, system, user, schema, max_tokens=200):
        """One constrained completion. Returns (value, milliseconds)."""
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if self.key:
            headers['Authorization'] = 'Bearer ' + self.key
        body = {'model': self.model, 'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
                'temperature': 0, 'max_tokens': max_tokens, 'cache_prompt': True,
                'chat_template_kwargs': {'enable_thinking': False},
                'response_format': {'type': 'json_schema', 'json_schema': {'name': 'plan', 'schema': schema}}}
        started = time.monotonic()
        try:
            data = json.dumps(body, ensure_ascii=False).encode()
            with self.opener.open(urlrequest.Request(self.url + '/v1/chat/completions', data=data, headers=headers), timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except (error.URLError, OSError, ValueError) as exc:
            raise SlmUnavailable('slm_transport') from exc
        if len(raw) > MAX_RESPONSE:
            raise SlmUnavailable('slm_response_too_large')
        try:
            choice = json.loads(raw)['choices'][0]
            if choice.get('finish_reason') == 'length':
                raise SlmUnavailable('slm_truncated')
            value = json.loads(choice['message']['content'])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise SlmUnavailable('slm_invalid_json') from exc
        if not check(value, schema):
            raise SlmUnavailable('slm_schema_violation')
        return value, int((time.monotonic() - started) * 1000)


# Request understanding: fixed prompt prefix so llama-server reuses its cache.
EXTRACT_SYSTEM = '''You turn an administrator's request into a JSON plan for ONE new virtual machine.
Rules:
- intent is "create" only when the request asks only to create a new VM. Use "other" for anything else: questions, starting, stopping, restarting, changing or deleting existing VMs, commands on a host, and requests that mix creation with another action.
- template: the template whose name or description fits the operating system or purpose. "none" if no template clearly fits.
- packages: only the main packages for the stated purpose, at most 4, in the template family's naming (debian: apt, rhel: dnf, suse: zypper, arch: pacman, alpine: apk, windows: Windows Server feature names). Never add generic tools such as curl, vim or git unless asked. Empty when no software is asked for.
- services: background daemons that must keep running afterwards. Empty for command-line tools (compilers, podman, ansible, git). ports: TCP ports that must listen afterwards.
- size: from words like tiny, small, big; otherwise "unspecified".

Examples (templates differ in real requests):
Request: a centos-like box with apache, small
{"intent":"create","template":"rocky-9-cloud","size":"small","packages":["httpd"],"services":["httpd"],"ports":[80]}
Request: debian VM for postgres
{"intent":"create","template":"debian-12-cloud","size":"unspecified","packages":["postgresql"],"services":["postgresql"],"ports":[5432]}
Request: windows server with IIS
{"intent":"create","template":"windows-server-2022","size":"unspecified","packages":["web-server"],"services":["w3svc"],"ports":[80]}
Request: stop the mail server
{"intent":"other","template":"none","size":"unspecified","packages":[],"services":[],"ports":[]}
Request: new VM then reboot the host
{"intent":"other","template":"none","size":"unspecified","packages":[],"services":[],"ports":[]}
Request: a VM to compile RPM packages
{"intent":"create","template":"rocky-9-cloud","size":"unspecified","packages":["rpm-build","rpmdevtools","gcc","make"],"services":[],"ports":[]}
Request: alma box with ansible for automation
{"intent":"create","template":"almalinux-9-cloud","size":"unspecified","packages":["ansible-core"],"services":[],"ports":[]}
Answer with the JSON object only.'''

PACKAGE = {'type': 'string', 'maxLength': 63, 'pattern': NAME.pattern}


# Command-line tools without a daemon: never a service to check, whatever the model says.
CLI_TOOLS = {'podman', 'buildah', 'skopeo', 'git', 'ansible', 'ansible-core', 'gcc', 'make', 'python3', 'kubectl',
             'helm', 'terraform', 'docker-cli', 'curl', 'wget', 'vim', 'tmux', 'rsync', 'jq'}


# Generic tools the model adds on its own despite the prompt; kept only when the request names them.
GENERIC_TOOLS = {'curl', 'wget', 'vim', 'nano', 'git', 'ca-certificates', 'htop', 'tmux', 'jq', 'rsync', 'unzip', 'gnupg',
                 'net-tools', 'sudo', 'openssh-server', 'openssh', 'bash-completion', 'less'}


# Docker in any spelling is one plan entry; the build agent installs the family's engine and compose.
DOCKER = {'docker', 'docker-ce', 'docker.io', 'docker-engine', 'moby-engine', 'moby', 'docker-compose', 'docker-compose-plugin',
          'docker-compose-v2', 'compose', 'docker-ce-cli', 'containerd', 'containerd.io', 'docker-buildx-plugin'}


# Parts of every Windows template, never planned as features or services.
# Compared without punctuation or a plural "s": "pv-drivers", "pv-driver" and "pvdriver" all match.
WINDOWS_BASE = {'openssh', 'opensshserver', 'sshd', 'ssh', 'cloudbaseinit', 'cloudbase', 'cloudinit', 'xentool',
                'xeguestutilitie', 'pvdriver', 'driver', 'sysprep', 'powershell', 'winrm'}


def windows_base(name):
    key = re.sub(r'[^a-z0-9]', '', name.lower())
    return key in WINDOWS_BASE or key.rstrip('s') in WINDOWS_BASE or key.startswith('windows')
# IIS is named the same in every language; the model sometimes drops it or uses the product name.
# ASCII lookarounds: Japanese text puts kana right after "IIS", which \b would not split.
IIS = re.compile(r'(?<![a-z])iis(?![a-z])', re.I)


def extract_schema(template_names):
    return {'type': 'object', 'additionalProperties': False,
            'required': ['intent', 'template', 'size', 'packages', 'services', 'ports'],
            'properties': {'intent': {'enum': ['create', 'other']},
                           'template': {'enum': list(template_names) + ['none']},
                           'size': {'enum': ['tiny', 'small', 'medium', 'large', 'unspecified']},
                           'packages': {'type': 'array', 'maxItems': 4, 'items': PACKAGE},
                           'services': {'type': 'array', 'maxItems': 3, 'items': PACKAGE},
                           'ports': {'type': 'array', 'maxItems': 3, 'items': {'type': 'integer', 'minimum': 1, 'maximum': 65535}}}}


def extract(slm, request, templates):
    """templates: [{'name', 'family', 'description'}]. Returns (plan, ms)."""
    def about(t):
        text = (t.get('description') or t['name'])[:200]
        # Windows descriptions list template parts (OpenSSH, drivers) that the model copies as features.
        return re.split(r'\\?,', text)[0] if t.get('family') == 'windows' else text
    lines = '\n'.join('- %s (%s): %s' % (t['name'], t.get('family') or 'none', about(t)) for t in templates)
    user = 'Templates:\n%s\n\nRequest:\n%s' % (lines, request[:2000])
    plan, ms = slm.ask(EXTRACT_SYSTEM, user, extract_schema([t['name'] for t in templates]), max_tokens=160)
    if isinstance(plan, dict) and isinstance(plan.get('services'), list):
        plan['services'] = [s for s in plan['services'] if s not in CLI_TOOLS]
    if isinstance(plan, dict) and isinstance(plan.get('packages'), list):
        asked = request.lower()
        plan['packages'] = [p for p in plan['packages'] if p not in GENERIC_TOOLS or re.search(r'(?<![\w-])' + re.escape(p) + r'(?![\w-])', asked)]
    family = {t['name']: t.get('family') for t in templates}.get(plan.get('template')) if isinstance(plan, dict) else None
    if family == 'windows' and isinstance(plan.get('packages'), list) and isinstance(plan.get('services'), list):
        # The template already holds these; the OS name is never a feature.
        packages = ['web-server' if p.startswith('iis') else p for p in plan['packages']]
        services = ['w3svc' if s.startswith('iis') else s for s in plan['services']]
        if IIS.search(request):
            packages, services = ['web-server'] + packages, ['w3svc'] + services
            plan['ports'] = sorted(set(plan.get('ports') or []) | {80})[:3]
        plan['packages'] = list(dict.fromkeys(p for p in packages if not windows_base(p)))[:4]
        plan['services'] = list(dict.fromkeys(s for s in services if not windows_base(s)))[:3]
    elif isinstance(plan, dict) and isinstance(plan.get('packages'), list) and isinstance(plan.get('services'), list) \
            and DOCKER & set(plan['packages'] + plan['services']):
        plan['packages'] = list(dict.fromkeys(['docker'] + [p for p in plan['packages'] if p not in DOCKER]))[:4]
        plan['services'] = list(dict.fromkeys(['docker'] + [s for s in plan['services'] if s not in DOCKER]))[:3]
    return plan, ms


# Repair: the model picks one step from a closed catalog. It never names a VM,
# a host or a command; the target is always the job's own VM.
REPAIR_ACTIONS = ['wait', 'install_packages', 'restart_services', 'reboot_vm', 'grow_memory', 'recreate_vm', 'give_up']

REPAIR_SYSTEM = '''You repair ONE new virtual machine that an automated build created. Checks failed. Choose the single next step.
Steps:
- wait: the machine is still booting or installing; check again later.
- install_packages: install packages again, optionally with corrected names for the machine's family (debian: apt, rhel: dnf, suse: zypper, arch: pacman, alpine: apk, windows: Windows features). At most 4.
- restart_services: enable and restart services; give corrected service names when a unit has another name (see "unit files").
- reboot_vm: reboot the machine.
- grow_memory: give the machine more memory (installers killed by lack of memory).
- recreate_vm: delete this new machine and build it again from scratch (last resort).
- give_up: nothing above can fix it; a human must look.
Prefer the smallest step that fixes the failed checks.
A package that is not installed: install a replacement from its "candidates" (they exist in the machine's repositories).
A service that is not active: restart one of the "services available" (installed on the machine).
Never repeat a step with the same names when it already failed. recreate_vm only helps a machine that never became reachable.
Answer with the JSON object only.'''


def repair_schema(choices=None):
    """With choices, names are closed lists from the VM; an empty list allows no name at all."""
    choices = choices or {}
    names = lambda key, limit: {'type': 'array', 'items': {'enum': choices[key]} if choices.get(key) else PACKAGE,
                                'maxItems': limit if choices.get(key) or key not in choices else 0}
    return {'type': 'object', 'additionalProperties': False, 'required': ['action', 'packages', 'services', 'reason'],
            'properties': {'action': {'enum': REPAIR_ACTIONS}, 'packages': names('packages', 4), 'services': names('services', 3),
                           'reason': {'type': 'string', 'maxLength': 160}}}


def tried(step):
    names = ' '.join((step.get('packages') or []) + (step.get('services') or []))
    outcome = {True: 'worked', False: 'failed'}.get(step.get('ok'), 'done')
    detail = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(step.get('detail') or ''))[-120:]
    return '%s %s: %s%s' % (step.get('action'), names, outcome, (' (' + detail + ')') if detail and step.get('ok') is False else '')


def repair(slm, request, spec, failures, history, choices=None):
    software = spec.get('software') or {}
    user = ('Request: %s\nMachine: template %s, family %s, %s vCPU, %s MiB, %s GiB disk\n'
            'Wanted packages: %s; services: %s; ports: %s\n\nFailed checks:\n%s\n\nSteps already tried: %s') % (
        request[:600], spec['template'], software.get('family', 'unknown'), spec['vcpus'], spec['memory_mb'], spec['disk_gb'],
        ', '.join(software.get('packages', [])) or 'none', ', '.join(software.get('services', [])) or 'none',
        ', '.join(str(p) for p in software.get('ports', [])) or 'none',
        '\n'.join('- %s: %s' % (f['check'], f.get('detail', '')[:300]) for f in failures[:8]) or '- none',
        '; '.join(tried(h) for h in history[-6:]) or 'none')
    value, ms = slm.ask(REPAIR_SYSTEM, user, repair_schema(choices), max_tokens=120)
    # The reason is shown to the administrator only: printable, single line.
    value['reason'] = re.sub(r'[\x00-\x1f\x7f]+', ' ', value['reason']).strip()
    return value, ms
