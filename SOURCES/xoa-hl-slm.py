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
- packages: only software the request names or its stated purpose needs, at most 4, in the template family's naming (debian: apt, rhel: dnf, suse: zypper, arch: pacman, alpine: apk, windows: Windows Server feature names). Never add generic tools such as curl, vim or git unless asked. Empty when no software is asked for.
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
Request: an AlmaLinux 9 VM
{"intent":"create","template":"almalinux-9-cloud","size":"unspecified","packages":[],"services":[],"ports":[]}
Request: Erstelle eine Rocky Linux VM
{"intent":"create","template":"rocky-9-cloud","size":"unspecified","packages":[],"services":[],"ports":[]}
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
DOCKER_LIKE = re.compile(r'docker|moby|containerd|compose|buildx')
# Never planned: the build agent uses the family's package manager itself.
PACKAGE_MANAGERS = {'dnf', 'yum', 'apt', 'apt-get', 'zypper', 'pacman', 'apk', 'yum-utils', 'dnf-utils', 'dnf-plugins-core', 'rpm'}
# Package-name parts that say nothing about the software asked for.
NOT_STEMS = {'alpine', 'alinux', 'debian', 'ubuntu', 'fedora', 'rocky', 'alma', 'almalinux', 'arch', 'opensuse', 'suse', 'rhel',
             'centos', 'linux', 'windows', 'base', 'cloud', 'server', 'client', 'common', 'core', 'tools', 'utils', 'lib', 'image',
             'baseimage', 'system', 'default', 'web'}
# Other names a request uses for a package.
ALIASES = {'postgresql': ['postgres', 'pgsql', 'ポスグレ'], 'mariadb': ['mysql'], 'mysql': ['mariadb'], 'apache2': ['apache'],
           'httpd': ['apache'], 'apache': ['httpd'], 'docker': ['compose'], 'nodejs': ['node', 'node.js'], 'python3': ['python'],
           'openjdk': ['java', 'jdk'], 'bind9': ['bind', 'dns server'], 'samba': ['smb', 'cifs'], 'nfs': ['nfs-utils']}
# Requests by purpose: the phrases, then the packages that serve it.
PURPOSE_WORDS = {'web': ['web server', 'webserver', 'web-server', 'serveur web', 'servidor web', 'http server', 'website', 'site web',
                         'sitio web', 'webseite', 'webサーバ', 'web サーバ', 'ウェブサーバ'],
                 'database': ['database', 'base de données', 'datenbank', 'base de datos', 'データベース']}
PURPOSE = {'web': {'nginx', 'apache2', 'httpd', 'apache', 'lighttpd', 'caddy', 'web-server'},
           'database': {'postgresql', 'postgresql-server', 'mariadb', 'mariadb-server', 'mysql-server'}}
# Daemons of common server packages, per family when the name differs.
SERVICE_OF = {'nginx': 'nginx', 'apache2': 'apache2', 'httpd': 'httpd', ('arch', 'apache'): 'httpd', 'lighttpd': 'lighttpd',
              'caddy': 'caddy', 'postgresql': 'postgresql', 'postgresql-server': 'postgresql', 'mariadb': 'mariadb',
              'mariadb-server': 'mariadb', 'redis': 'redis', 'redis-server': 'redis-server', ('debian', 'redis'): 'redis-server',
              ('suse', 'redis'): None, 'docker': 'docker', 'memcached': 'memcached', 'haproxy': 'haproxy'}
DEFAULT_PORT = {'nginx': 80, 'apache2': 80, 'httpd': 80, 'apache': 80, 'lighttpd': 80, 'caddy': 80, 'web-server': 80,
                'postgresql': 5432, 'postgresql-server': 5432, 'mariadb': 3306, 'mariadb-server': 3306, 'mysql-server': 3306,
                'redis': 6379, 'redis-server': 6379, 'memcached': 11211}
# Software names a request may list; used to say which ones were left out.
KNOWN = ['nginx', 'apache', 'httpd', 'lighttpd', 'caddy', 'redis', 'postgresql', 'postgres', 'mariadb', 'mysql', 'memcached',
         'rabbitmq', 'mongodb', 'php', 'nodejs', 'docker', 'git', 'curl', 'haproxy', 'squid', 'samba', 'tomcat', 'jenkins',
         'grafana', 'prometheus', 'elasticsearch', 'kafka', 'wireguard', 'openvpn', 'postfix', 'dovecot', 'varnish', 'ansible',
         'podman', 'python', 'java']


# Parts of every Windows template, never planned as features or services.
# Compared without punctuation or a plural "s": "pv-drivers", "pv-driver" and "pvdriver" all match.
WINDOWS_BASE = {'openssh', 'opensshserver', 'sshd', 'ssh', 'cloudbaseinit', 'cloudbase', 'cloudinit', 'xentool',
                'xeguestutilitie', 'pvdriver', 'driver', 'sysprep', 'powershell', 'winrm'}


def windows_base(name):
    key = re.sub(r'[^a-z0-9]', '', name.lower())
    return key in WINDOWS_BASE or key.rstrip('s') in WINDOWS_BASE or key.startswith('windows')
# Windows features that run a service of their own: IIS, DNS, DHCP.
WINDOWS_SERVICE_OF = {'web-server': 'w3svc', 'dns': 'dns', 'dhcp': 'dhcpserver'}
# IIS is named the same in every language; the model sometimes drops it or uses the product name.
# ASCII lookarounds: Japanese text puts kana right after "IIS", which \b would not split.
IIS = re.compile(r'(?<![a-z])iis(?![a-z])', re.I)


def extract_schema(template_names):
    return {'type': 'object', 'additionalProperties': False,
            'required': ['intent', 'template', 'size', 'packages', 'services', 'ports'],
            'properties': {'intent': {'enum': ['create', 'other']},
                           'template': {'enum': list(template_names) + ['none']},
                           'size': {'enum': ['tiny', 'small', 'medium', 'large', 'unspecified']},
                           'packages': {'type': 'array', 'maxItems': 8, 'items': PACKAGE},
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
    plan, ms = slm.ask(EXTRACT_SYSTEM, user, extract_schema([t['name'] for t in templates]), max_tokens=256)
    family = {t['name']: t.get('family') for t in templates}.get(plan.get('template')) if isinstance(plan, dict) else None
    if isinstance(plan, dict) and isinstance(plan.get('packages'), list) and isinstance(plan.get('services'), list):
        hygiene(plan, request, family)
        if family == 'windows':
            windows_features(plan, request)
    return plan, ms


def windows_features(plan, request):
    """Windows features from the plan or IIS in the request; a service is checked only for a kept feature."""
    # The template already holds its parts; the OS name is never a feature.
    packages = ['web-server' if p.startswith('iis') else p for p in plan['packages']]
    if IIS.search(request):
        packages = ['web-server'] + packages
        plan['ports'] = sorted(set(plan.get('ports') or []) | {80})[:3]
    plan['packages'] = list(dict.fromkeys(p for p in packages if not windows_base(p)))[:4]
    # The model names services nobody asked for (w3svc, wscsvc); a plain Windows plan then fails its build.
    plan['services'] = [WINDOWS_SERVICE_OF[p] for p in plan['packages'] if p in WINDOWS_SERVICE_OF][:3]


def without_model(request, family):
    """The plan when the SLM is down: software the request names, with its service, and IIS on Windows."""
    plan = {'packages': [], 'services': [], 'ports': []}
    if family:
        hygiene(plan, request, family)
        if family == 'windows':
            windows_features(plan, request)
    return plan


def asked_text(request):
    """The request without shell commands, lower-cased: words inside a command never ask for a package."""
    # A command has a URL or path argument: "curl 入りの" or "curl installed" still names curl.
    return re.sub(r'(?:curl|wget)(?:\s+-\S+)*\s+\S*(?:://|/)\S*(?:\s*\|\s*\S+)*', ' ', request.lower())


def says(word, asked):
    if re.search(r'[\u3040-\u9fff]', word):
        return word in asked
    return re.search(r'(?<![a-z0-9])' + re.escape(word) + r'(?![a-z0-9])', asked) is not None


def stems(package):
    first = package.split('-')[0]
    found = {package, first, re.sub(r'[\d.]+$', '', first)}
    return {s for s in found if len(s) >= 3 and s not in NOT_STEMS}


def grounded(package, asked):
    """True when the request names the package, an alias of it, or a purpose it serves."""
    names = stems(package)
    if any(says(stem, asked) for stem in names):
        return True
    if any(says(alias, asked) for stem in names for alias in ALIASES.get(stem, [])):
        return True
    return any(package in packages and any(says(phrase, asked) for phrase in PURPOSE_WORDS[purpose])
               for purpose, packages in PURPOSE.items())


def named_software(request):
    """Known software names written in the request, in order."""
    asked = asked_text(request)
    hits = [(m.start(), word) for word in KNOWN for m in [re.search(r'(?<![a-z0-9])' + re.escape(word) + r'(?![a-z0-9])', asked)] if m]
    return [word for _, word in sorted(hits)]


def hygiene(plan, request, family):
    """Keep only what the request asks for: packages, Docker as one entry, a service per server package, stated ports."""
    asked = asked_text(request)
    packages = [p for p in plan['packages'] if p not in PACKAGE_MANAGERS and len(p) <= 40 and grounded(p, asked)
                and (p not in GENERIC_TOOLS or says(p, asked))]
    # The administrator's word wins: "MariaDB" is never planned as MySQL.
    packages = ['mariadb-server' if p.startswith('mysql') and says('mariadb', asked) and not says('mysql', asked) else p
                for p in packages]
    # Server packages by family: Debian and RHEL ship the MariaDB server as mariadb-server.
    packages = ['mariadb-server' if p == 'mariadb' and family in ('debian', 'rhel') else p for p in packages]
    services = [s for s in plan['services'] if s not in CLI_TOOLS]
    # A purpose alone ("I need a web server") may get no package from the model: nginx, or IIS.
    if not packages and any(says(phrase, asked) for phrase in PURPOSE_WORDS['web']):
        packages = ['web-server' if family == 'windows' else 'nginx']
        services = ['w3svc'] if family == 'windows' else []
        plan['ports'] = sorted(set(plan.get('ports') or []) | {80})
    # Software the request names but the model dropped comes back under the family's package name.
    for word in named_software(request):
        name = named_package(word, family)
        if name and not any(grounded(p, word) for p in packages):
            packages.append(name)
    if any(DOCKER_LIKE.search(p) for p in packages) or (says('docker', asked) and any(DOCKER_LIKE.search(s) for s in services)):
        packages = ['docker'] + [p for p in packages if not DOCKER_LIKE.search(p)]
    services = [s for s in services if not DOCKER_LIKE.search(s)]
    packages = list(dict.fromkeys(packages))
    kept = packages[:4]
    if family != 'windows':
        derived = [SERVICE_OF.get((family, p), SERVICE_OF.get(p)) for p in kept]
        covered = {stem for p, d in zip(kept, derived) if d for stem in stems(p)}
        # The model's own service names stay only for kept packages without a fixed service name.
        own = [s for s in services if not (stems(s) & covered) and any(stems(s) & stems(p) for p in kept)]
        services = [d for d in derived if d] + own
    plan['packages'], plan['services'] = kept, list(dict.fromkeys(services))[:3]
    defaults = {DEFAULT_PORT.get(p) for p in kept}
    plan['ports'] = [port for port in plan.get('ports') or [] if port in defaults or re.search(r'(?<!\d)%d(?!\d)' % port, asked)][:3]
    left = [word for word in named_software(request) if not any(grounded(p, word) for p in kept)]
    if len(packages) > 4 or (len(kept) == 4 and left):
        plan['left_out'] = (left or packages[4:])[:4]
    elif left:
        # Named, but no package name this family is sure to have: say so instead of dropping it silently.
        plan['not_planned'] = left[:4]


def named_package(word, family):
    """The family's package for software the request names, or None (vendor repository, or no sure name)."""
    if family in (None, 'windows'):
        return None
    names = {'docker': 'docker', 'nginx': 'nginx', 'memcached': 'memcached', 'haproxy': 'haproxy', 'git': 'git', 'curl': 'curl',
             'podman': 'podman', 'samba': 'samba', 'squid': 'squid',
             'redis': 'redis-server' if family == 'debian' else 'redis',
             'postgresql': 'postgresql-server' if family in ('rhel', 'suse') else 'postgresql',
             'mariadb': 'mariadb-server' if family in ('debian', 'rhel') else 'mariadb',
             'apache': {'debian': 'apache2', 'rhel': 'httpd', 'suse': 'apache2', 'arch': 'apache', 'alpine': 'apache2'}.get(family)}
    names['postgres'] = names['postgresql']
    return names.get(word)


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
    value, ms = slm.ask(REPAIR_SYSTEM, user, repair_schema(choices), max_tokens=256)
    # The reason is shown to the administrator only: printable, single line.
    value['reason'] = re.sub(r'[\x00-\x1f\x7f]+', ' ', value['reason']).strip()
    return value, ms
