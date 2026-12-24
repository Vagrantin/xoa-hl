#!/usr/bin/env python3
"""Build-and-test helper for one assistant-created VM. Called by the XO bridge.

Operations (one JSON message on stdin, one JSON result on stdout):
  prepare   per-job keys and the cloud-init user-data for vm.create
  probe     find the VM's address, then run the fixed check list over SSH
  plan      choose the next repair step: SLM pick, fixed policy, then Laya guard
  apply     run an in-guest repair step (package install, service restart)
  finish    revoke the build account on the VM and delete the job keys

No operation takes a command, a host or a VM from the model. In-guest commands
are fixed templates whose arguments match strict patterns.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys

HERE = Path(__file__).resolve().parent
JOBS = Path('/var/lib/xoa-hl/assistant/jobs')
BUILD_USER = 'xoa-hl-build'
UNITS_BASE = '/var/lib/xoa-hl-units.base'
JOB_ID = re.compile(r'^[a-f0-9]{32}$')
NAME = re.compile(r'^[a-z0-9][a-z0-9.+_-]{0,62}$')
HOST = re.compile(r'^[a-z0-9][a-z0-9-]{0,62}$')
# Package managers per template family: installed test, candidate names, install command.
# The installed test accepts a package that provides the name: Fedora's valkey provides "redis".
PACKAGES = {
    'debian': {'has': "dpkg-query -W -f='${Status}' \"$p\" 2>/dev/null | grep -q 'install ok installed'",
               'alt': 'apt-cache search --names-only "$p" 2>/dev/null | cut -d" " -f1',
               'install': 'sudo DEBIAN_FRONTEND=noninteractive apt-get update -q && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q %s'},
    'rhel': {'has': 'rpm -q --whatprovides "$p" >/dev/null 2>&1',
             'alt': 'sudo -n dnf -q -C list "*$p*" 2>/dev/null | awk \'$1 ~ /\\./ {sub(/\\.[^.]*$/, "", $1); print $1}\'',
             'install': 'sudo dnf -y -q install %s'},
    'suse': {'has': 'rpm -q --whatprovides "$p" >/dev/null 2>&1',
             'alt': 'zypper --no-refresh -q search -t package "$p" 2>/dev/null | awk -F"|" \'NR>2 {gsub(/ /, "", $2); print $2}\'',
             'install': 'sudo zypper --non-interactive --quiet install %s'},
    'arch': {'has': 'pacman -T "$p" >/dev/null 2>&1', 'alt': 'pacman -Ssq "$p" 2>/dev/null',
             'install': 'sudo pacman -Sy --noconfirm --needed %s'},
    'alpine': {'has': 'apk info -e "$p" >/dev/null 2>&1', 'alt': 'apk search -q "$p" 2>/dev/null', 'install': 'sudo apk add %s'},
}
# Init systems: service state, service names, enable, restart, power and account lock commands.
SYSTEMD = {'state': 'systemctl is-active "$s" 2>/dev/null || true',
           'units': 'systemctl list-unit-files --type=service --no-legend 2>/dev/null | cut -d" " -f1 | grep "\\.service$" | sed "s/\\.service$//"',
           'enable': 'sudo systemctl enable --now %s', 'restart': 'sudo systemctl enable {0}; sudo systemctl restart {0}',
           'reboot': 'sudo systemctl reboot', 'poweroff': 'sudo systemctl poweroff', 'lock': 'sudo usermod -L -e 1 %s',
           'runcmd': lambda name: [['systemctl', 'enable', '--now', name]]}
OPENRC = {'state': 'if rc-service "$s" status >/dev/null 2>&1; then echo active; else echo inactive; fi',
          'units': 'ls /etc/init.d 2>/dev/null',
          'enable': 'for s in %s; do sudo rc-update add "$s" default; sudo rc-service "$s" start; done',
          'restart': 'for s in {0}; do sudo rc-update add "$s" default; sudo rc-service "$s" restart; done',
          'reboot': 'sudo reboot', 'poweroff': 'sudo poweroff', 'lock': 'sudo passwd -l %s',
          'runcmd': lambda name: [['rc-update', 'add', name, 'default'], ['rc-service', name, 'start']]}
INIT = {'alpine': OPENRC}
# Fixed first-time setup some server packages need before their service can start. Never from a model.
SETUP = {('rhel', 'postgresql-server'): 'postgresql-setup --initdb',
         # Docker compose names vary by release: best effort, the engine alone passes the checks.
         ('debian', 'docker.io'): 'export DEBIAN_FRONTEND=noninteractive; apt-get install -y -q docker-compose-v2 || apt-get install -y -q docker-compose || true',
         ('rhel', 'docker-ce'): 'dnf -y -q install docker-compose-plugin || true',
         ('rhel', 'moby-engine'): 'dnf -y -q install docker-compose || true',
         ('suse', 'docker'): 'zypper --non-interactive install docker-compose || true',
         ('arch', 'docker'): 'pacman -S --noconfirm --needed docker-compose || true',
         ('alpine', 'docker'): 'apk add docker-cli-compose || true',
         # runuser needs no login shell; C.UTF-8 exists without locale-gen.
         ('arch', 'postgresql'): 'runuser -u postgres -- initdb --locale=C.UTF-8 --encoding=UTF8 -D /var/lib/postgres/data'}
# Distributions where the plain name is only the client: the server package replaces it.
SERVER_PACKAGES = {'rhel': {'postgresql': 'postgresql-server', 'mariadb': 'mariadb-server', 'mysql': 'mysql-server'},
                   'suse': {'postgresql': 'postgresql-server'}}
FAMILIES = set(PACKAGES) | {'windows'}
# Docker engine package per family. Fedora is in the rhel family but packages its own engine.
DOCKER = {'debian': 'docker.io', 'rhel': 'docker-ce', 'fedora': 'moby-engine', 'suse': 'docker', 'arch': 'docker', 'alpine': 'docker'}
# EL distributions have no Docker engine: Docker's own repository, signed, added before the package install.
DOCKER_REPO = {'docker-ce-stable': {'name': 'Docker CE stable', 'enabled': True, 'gpgcheck': True,
                                   'baseurl': 'https://download.docker.com/linux/rhel/$releasever/$basearch/stable',
                                   'gpgkey': 'https://download.docker.com/linux/rhel/gpg'}}

# Windows: cloudbase-init runs this PowerShell user-data; features stand in for packages.
# Every inserted value is validated first: names by NAME, ports as integers, keys by SSH_KEY, address as IPv4.
# Client Windows has optional features, not server features: fixed names for the common ones.
WINDOWS_ALIAS = r'''function Resolve-Feature($p) {
  if (Get-Command Install-WindowsFeature -ErrorAction SilentlyContinue) { return $p }
  switch ($p) { 'web-server' { 'IIS-WebServerRole' } 'telnet-client' { 'TelnetClient' } default { $p } }
}
'''

WINDOWS_USER_DATA = r'''#ps1_sysnative
# XOA-HL assistant build: build account, pinned SSH host key, features and services.
$ErrorActionPreference = 'Continue'
$d = 'C:\ProgramData\xoa-hl'
New-Item -ItemType Directory -Force -Path $d | Out-Null
Set-Content -Path "$d\status.txt" -Value 'running'
if (-not (Test-Path "$d\services.base")) { Get-Service | ForEach-Object { $_.Name.ToLower() } | Sort-Object | Set-Content -Path "$d\services.base" }
$errors = @()
__ALIAS__
__HELLO__
if (-not (Get-LocalUser -Name 'xoa-hl-build' -ErrorAction SilentlyContinue)) {
  $secret = ConvertTo-SecureString ([guid]::NewGuid().ToString() + 'Aa1!') -AsPlainText -Force
  # Windows limits a local account description to 48 characters.
  try {
    New-LocalUser -Name 'xoa-hl-build' -Password $secret -PasswordNeverExpires -Description 'XOA-HL assistant build account' -ErrorAction Stop | Out-Null
    Add-LocalGroupMember -SID 'S-1-5-32-544' -Member 'xoa-hl-build' -ErrorAction Stop
  } catch { $errors += 'build account not created: ' + $_.Exception.Message }
}
function Write-Lf($path, $text) { [IO.File]::WriteAllText($path, (($text -replace "`r`n", "`n").Trim() + "`n")) }
$ssh = "$env:ProgramData\ssh"
New-Item -ItemType Directory -Force -Path $ssh | Out-Null
Stop-Service sshd -ErrorAction SilentlyContinue
Write-Lf "$ssh\administrators_authorized_keys" @'
__KEYS__
'@
icacls "$ssh\administrators_authorized_keys" /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null
Remove-Item "$ssh\ssh_host_*" -Force -ErrorAction SilentlyContinue
Write-Lf "$ssh\ssh_host_ed25519_key" @'
__HOST_PRIVATE__
'@
Write-Lf "$ssh\ssh_host_ed25519_key.pub" @'
__HOST_PUBLIC__
'@
icacls "$ssh\ssh_host_ed25519_key" /inheritance:r /grant '*S-1-5-18:F' /grant '*S-1-5-32-544:F' | Out-Null
Set-Service sshd -StartupType Automatic
Start-Service sshd
try { $max = (Get-PartitionSupportedSize -DriveLetter C).SizeMax; if ($max -gt (Get-Partition -DriveLetter C).Size) { Resize-Partition -DriveLetter C -Size $max } } catch { }
$features = __FEATURES__
if ($features.Count -gt 0) {
  if (Get-Command Install-WindowsFeature -ErrorAction SilentlyContinue) {
    # One call per feature: an unknown name would otherwise block the valid ones.
    foreach ($f in $features) { try { if (-not (Install-WindowsFeature -Name $f -IncludeManagementTools -ErrorAction Stop).Success) { $errors += "feature $f not installed" } } catch { $errors += "feature $f not installed" } }
  } else {
    foreach ($f in $features) { try { Enable-WindowsOptionalFeature -Online -FeatureName (Resolve-Feature $f) -All -NoRestart -ErrorAction Stop | Out-Null } catch { $errors += "feature $f not installed" } }
  }
}
foreach ($s in __SERVICES__) { try { Set-Service -Name $s -StartupType Automatic -ErrorAction Stop; Start-Service -Name $s -ErrorAction Stop } catch { $errors += "service $s not started" } }
foreach ($port in __PORTS__) { New-NetFirewallRule -Name "xoa-hl-port-$port" -DisplayName "XOA-HL port $port" -Direction Inbound -Protocol TCP -LocalPort $port -Action Allow -ErrorAction SilentlyContinue | Out-Null }
Set-Content -Path "$d\errors.txt" -Value $errors
Set-Content -Path "$d\status.txt" -Value $(if ($errors.Count) { 'error' } else { 'done' })
if ($env:COMPUTERNAME -ne '__HOST__') { Rename-Computer -NewName '__HOST__' -Force; exit 1001 }
'''
# Greet the appliance for 15 minutes at each boot, so its neighbour table maps this MAC to an address.
WINDOWS_HELLO = r'''$hello = 'for ($i = 0; $i -lt 90; $i++) { Test-Connection -ComputerName __APPLIANCE__ -Count 1 -Quiet | Out-Null; Start-Sleep -Seconds 10 }'
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($hello))
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -EncodedCommand $encoded"
Register-ScheduledTask -TaskName 'xoa-hl-hello' -Action $action -Trigger (New-ScheduledTaskTrigger -AtStartup) -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
Start-ScheduledTask -TaskName 'xoa-hl-hello'
'''
WINDOWS_CHECK = r'''$ErrorActionPreference = 'SilentlyContinue'
$d = 'C:\ProgramData\xoa-hl'
$status = Get-Content "$d\status.txt"
$wanted = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName\ComputerName').ComputerName
if (-not $status -or $wanted -ne $env:COMPUTERNAME) { $status = 'running' }
"@@cloud $status"
Get-Content "$d\errors.txt" | Select-Object -First 5 | ForEach-Object { "@@cloudlog $_" }
"@@hostname $($env:COMPUTERNAME.ToLower())"
$server = [bool](Get-Command Get-WindowsFeature)
__ALIAS__
function Test-Feature($p) { if ($server) { (Get-WindowsFeature -Name $p).Installed } else { (Get-WindowsOptionalFeature -Online -FeatureName (Resolve-Feature $p)).State -eq 'Enabled' } }
function Find-Feature($p) {
  if ($server) { Get-WindowsFeature | Where-Object { $_.Name -like "*$p*" -or $_.DisplayName -like "*$p*" } | ForEach-Object { $_.Name.ToLower() } }
  else { $q = $p -replace '-', ''; Get-WindowsOptionalFeature -Online | Where-Object { ($_.FeatureName -replace '-', '') -like "*$q*" } | ForEach-Object { $_.FeatureName.ToLower() } }
}
foreach ($p in __FEATURES__) { if (Test-Feature $p) { "@@pkg $p ok" } else { "@@pkg $p missing"; "@@alt $p " + ((Find-Feature $p | Sort-Object Length | Select-Object -First 40) -join ' ') } }
foreach ($s in __SERVICES__) { $v = Get-Service -Name $s; "@@svc $s " + $(if ($v.Status -eq 'Running') { 'active' } else { 'inactive' }) }
$base = Get-Content "$d\services.base"
Get-Service | ForEach-Object { $_.Name.ToLower() } | Where-Object { $base -notcontains $_ } | Select-Object -First 10 | ForEach-Object { "@@newunit $_" }
foreach ($s in __SERVICES__) { Get-Service -Name "*$s*" | Select-Object -First 3 | ForEach-Object { "@@unit $s $($_.Name.ToLower())" } }
foreach ($port in __PORTS__) { if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) { "@@port $port ok" } else { "@@port $port closed" } }
"@@disk $((Get-Disk -Number (Get-Partition -DriveLetter C).DiskNumber).Size) $((Get-Partition -DriveLetter C).Size)"
$cs = Get-CimInstance Win32_ComputerSystem
"@@mem $([math]::Round($cs.TotalPhysicalMemory / 1KB))"
"@@cpus $($cs.NumberOfLogicalProcessors)"
exit 0
'''
WINDOWS_STEPS = {
    'install': r'''__ALIAS__
$features = __FEATURES__
$ok = $true
if (Get-Command Install-WindowsFeature -ErrorAction SilentlyContinue) { foreach ($f in $features) { try { if (-not (Install-WindowsFeature -Name $f -IncludeManagementTools -ErrorAction Stop).Success) { $ok = $false } } catch { $ok = $false } } }
else { foreach ($f in $features) { try { Enable-WindowsOptionalFeature -Online -FeatureName (Resolve-Feature $f) -All -NoRestart -ErrorAction Stop | Out-Null } catch { $ok = $false } } }
foreach ($s in __SERVICES__) { Set-Service -Name $s -StartupType Automatic -ErrorAction SilentlyContinue; Start-Service -Name $s -ErrorAction SilentlyContinue }
if ($ok) { exit 0 } else { 'feature install failed'; exit 1 }
''',
    'restart': r'''$ok = $true
foreach ($s in __SERVICES__) { try { Set-Service -Name $s -StartupType Automatic -ErrorAction Stop; Restart-Service -Name $s -Force -ErrorAction Stop } catch { $ok = $false; "service $s: $_" } }
if ($ok) { exit 0 } else { exit 1 }
''',
    'reboot': 'Restart-Computer -Force\n', 'poweroff': 'Stop-Computer -Force\n',
    # Keep the administrators' keys, drop the build key, disable the build account.
    'finish': r'''$f = "$env:ProgramData\ssh\administrators_authorized_keys"
$keep = @(Get-Content $f | Where-Object { $_ -and $_ -notmatch ' xoa-hl-build$' })
[IO.File]::WriteAllText($f, (($keep -join "`n") + "`n"))
Disable-LocalUser -Name 'xoa-hl-build'
exit 0
''',
}
PS_REMOTE = 'powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"'


def ps_values(values):
    # Only NAME-validated strings or integers reach this list.
    return '@(%s)' % ', '.join(str(v) if type(v) is int else "'%s'" % v for v in values)


def windows_script(template, sw, services=None, features=None):
    return (template.replace('__ALIAS__', WINDOWS_ALIAS).replace('__FEATURES__', ps_values(sw['packages'] if features is None else features))
            .replace('__SERVICES__', ps_values(sw['services'] if services is None else services))
            .replace('__PORTS__', ps_values(sw['ports'])))


def windows_name(spec):
    return spec['name'][:15].rstrip('-')


def windows_user_data(spec, sw, build_key, host_private, host_public, admin_keys, appliance):
    hello = WINDOWS_HELLO.replace('__APPLIANCE__', appliance) if appliance else ''
    return (windows_script(WINDOWS_USER_DATA, sw).replace('__HELLO__', hello).replace('__KEYS__', '\n'.join([build_key] + admin_keys))
            .replace('__HOST_PRIVATE__', host_private.strip()).replace('__HOST_PUBLIC__', host_public).replace('__HOST__', windows_name(spec)))
UNREACHABLE = ('no_address', 'no_ssh', 'no_login')
MAX_INPUT = 1024 * 1024
SSH_KEY = re.compile(r'^(ssh-ed25519|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ssh-rsa) [A-Za-z0-9+/=]{16,4096}( [^\x00-\x1f]{0,128})?$')
# Fixed repair policy; the bridge enforces the same limits again.
POLICY = {'max_steps': 6, 'max_same': 2, 'max_wait': 3, 'max_recreate': 1, 'max_grow': 2, 'laya_deny': 0.6}


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def names(values, limit):
    if not isinstance(values, list) or len(values) > limit or not all(isinstance(v, str) and NAME.fullmatch(v) for v in values):
        raise ValueError('invalid names')
    return list(dict.fromkeys(values))


def software(spec):
    value = spec.get('software') or {}
    family = value.get('family')
    if family not in FAMILIES:
        raise ValueError('unsupported family')
    ports = value.get('ports', [])
    if not isinstance(ports, list) or len(ports) > 3 or not all(type(p) is int and 1 <= p <= 65535 for p in ports):
        raise ValueError('invalid ports')
    servers = dict(SERVER_PACKAGES.get(family, {}))
    flavour = 'fedora' if family == 'rhel' and str(spec.get('template', '')).startswith('fedora') else family
    if flavour in DOCKER:
        servers['docker'] = DOCKER[flavour]
    packages = list(dict.fromkeys(servers.get(p, p) for p in names(value.get('packages', []), 4)))
    return {'family': family, 'packages': packages, 'services': names(value.get('services', []), 3),
            'ports': ports, 'hard_ports': [p for p in value.get('hard_ports', []) if p in ports],
            'upgrade': value.get('upgrade') is True and family != 'windows'}


def job_dir(job_id, create=False):
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError('invalid job')
    path = JOBS / job_id
    if create:
        JOBS.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.mkdir(mode=0o700)
    elif not path.is_dir() or path.is_symlink():
        raise ValueError('unknown job')
    return path


def keygen(path, comment):
    subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', comment, '-f', str(path)],
                   check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    return path.with_suffix('.pub').read_text().strip()


def cloud_config(spec, sw, build_key, host_private, host_public, admin_keys, appliance):
    """User-data as JSON, which YAML parsers read as flow style: no quoting surprises."""
    if sw['family'] == 'windows':
        return windows_user_data(spec, sw, build_key, host_private, host_public, admin_keys, appliance)
    # Greet the appliance for about 15 minutes after each boot, so its neighbour table maps this MAC to an address.
    hello = ('(for i in $(seq 1 90); do ping -c1 -W1 %s || bash -c ": </dev/tcp/%s/443"; sleep 10; done) >/dev/null 2>&1 &'
             % (appliance, appliance))
    config = {
        # EL cloud-init prefers the FQDN, which would otherwise come from metadata ("localhost").
        'hostname': spec['name'], 'fqdn': spec['name'], 'preserve_hostname': False, 'ssh_deletekeys': True,
        'ssh_keys': {'ed25519_private': host_private, 'ed25519_public': host_public},
        'users': ['default', {'name': BUILD_USER, 'gecos': 'XOA-HL assistant build account, removed after the build',
                              'sudo': 'ALL=(ALL) NOPASSWD:ALL', 'shell': '/bin/sh', 'ssh_authorized_keys': [build_key],
                              # Alpine sshd has no PAM and refuses "!" (locked) accounts; "*" still allows no password.
                              **({'lock_passwd': False, 'hashed_passwd': '*'} if sw['family'] == 'alpine' else {'lock_passwd': True})}],
        # Alpine cloud images lack sudo, which the build account needs.
        'package_update': bool(sw['packages']) or sw['family'] == 'alpine' or sw['upgrade'],
        'package_upgrade': sw['upgrade'],
        'packages': sw['packages'] + (['sudo'] if sw['family'] == 'alpine' else []),
        'runcmd': [['sh', '-c', SETUP[(sw['family'], p)]] for p in sw['packages'] if (sw['family'], p) in SETUP]
                  + [command for service in sw['services'] for command in init(sw)['runcmd'](service)],
    }
    if admin_keys:
        config['ssh_authorized_keys'] = admin_keys
    if 'docker-ce' in sw['packages']:
        config['yum_repos'] = DOCKER_REPO
    # Units present before the install, so the checks can name the services the install added.
    base = '[ -e %s ] || { %s; } | sort > %s' % (UNITS_BASE, init(sw)['units'], UNITS_BASE)
    config['bootcmd'] = [['sh', '-c', base]] + ([['sh', '-c', hello]] if appliance else [])
    return '#cloud-config\n' + json.dumps(config, indent=1, ensure_ascii=True) + '\n'


def prepare(message):
    spec = message['spec']
    sw = software(spec)
    if not HOST.fullmatch(spec.get('name', '')):
        raise ValueError('invalid name')
    appliance = message.get('appliance_address')
    if appliance is not None:
        socket.inet_aton(appliance)
        if not re.fullmatch(r'\d{1,3}(\.\d{1,3}){3}', appliance):
            raise ValueError('invalid address')
    admin_keys = [k for k in message.get('admin_keys') or [] if isinstance(k, str) and SSH_KEY.fullmatch(k)][:8]
    folder = job_dir(message['job_id'], create=True)
    build_key = keygen(folder / 'client', 'xoa-hl-build')
    host_public = keygen(folder / 'host', 'root@' + spec['name'])
    host_private = (folder / 'host').read_text()
    (folder / 'host').unlink()
    (folder / 'known_hosts').write_text('vm ' + ' '.join(host_public.split()[:2]) + '\n')
    return {'cloud_config': cloud_config(spec, sw, build_key, host_private, host_public, admin_keys, appliance),
            'admin_access': bool(admin_keys)}


def address(message):
    """Guest-reported IPv4 first, then the appliance neighbour table by MAC."""
    for value in message.get('addresses') or []:
        if isinstance(value, str) and re.fullmatch(r'\d{1,3}(\.\d{1,3}){3}', value) and not value.startswith(('127.', '169.254.')):
            return value, 'guest'
    mac = (message.get('mac') or '').lower()
    if re.fullmatch(r'([0-9a-f]{2}:){5}[0-9a-f]{2}', mac):
        try:
            rows = Path('/proc/net/arp').read_text().splitlines()[1:]
        except OSError:
            rows = []
        for row in rows:
            fields = row.split()
            if len(fields) >= 4 and fields[3].lower() == mac and fields[2] != '0x0':
                return fields[0], 'neighbour'
    return None, None


def ssh(folder, ip, script, timeout, windows=False):
    """Run a fixed script as the build account. The host key is pinned at creation."""
    args = ['/usr/bin/ssh', '-F', '/dev/null', '-i', str(folder / 'client'), '-l', BUILD_USER,
            '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=15',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + str(folder / 'known_hosts'),
            '-o', 'HostKeyAlias=vm', '-o', 'HostKeyAlgorithms=ssh-ed25519', '-o', 'LogLevel=ERROR', ip, PS_REMOTE if windows else 'sh -s']
    try:
        result = subprocess.run(args, input=script.encode(), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, '', 'timeout'
    return result.returncode, result.stdout.decode(errors='replace')[-65536:], result.stderr.decode(errors='replace')[-4096:]


def port_open(ip, port, timeout=3):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def init(sw):
    return INIT.get(sw['family'], SYSTEMD)


def check_script(sw):
    if sw['family'] == 'windows':
        return windows_script(WINDOWS_CHECK, sw)
    q = lambda values: ' '.join(shlex.quote(v) for v in values)
    # Candidates are real names from the VM's repositories, so a repair picks an existing package.
    has, alt, units = PACKAGES[sw['family']]['has'], PACKAGES[sw['family']]['alt'], init(sw)['units']
    return '\n'.join([
        'export LC_ALL=C',
        # EL keeps cloud-init runtime files root-only.
        'echo "@@cloud $({ sudo -n cloud-init status 2>/dev/null || cloud-init status 2>/dev/null; } | sed -n \'s/^status: //p\')"',
        '{ sudo -n cloud-init status --long 2>/dev/null || cloud-init status --long 2>/dev/null; } | grep -iE "error|recoverable" | head -5 | sed "s/^/@@cloudlog /"',
        'grep -iE "^(E:|Error|No match|Unable to locate|Failed)" /var/log/cloud-init-output.log 2>/dev/null | tail -5 | sed "s/^/@@installlog /"',
        # Arch cloud images have no hostname command.
        'echo "@@hostname $(uname -n)"',
        # An unknown name ("podman-engine") falls back to its stem ("podman") for candidates.
        'for p in %s; do if %s; then echo "@@pkg $p ok"; else echo "@@pkg $p missing"; c=$(%s); [ -n "$c" ] || c=$(p=${p%%%%-*}; %s); '
        'echo "@@alt $p $(echo "$c" | awk \'NF {print length($0), $0}\' | sort -n | cut -d" " -f2 | head -40 | tr "\\n" " ")"; fi; done'
        % (q(sw['packages']), has, alt, alt),
        'for s in %s; do echo "@@svc $s $(%s)"; done' % (q(sw['services']), init(sw)['state']),
        '{ %s; } | sort | comm -13 %s - 2>/dev/null | grep -v "@" | head -10 | sed "s/^/@@newunit /"' % (units, UNITS_BASE),
        'for s in %s; do { %s; } | grep -i "$s" | head -3 | sed "s/^/@@unit $s /"; done' % (q(sw['services']), units),
        # A service without any unit usually means its server package is missing: list packages named after it.
        'for p in %s; do { %s; } | grep -qi "$p" || echo "@@svcalt $p $(%s | awk \'{print length($0), $0}\' | sort -n | cut -d" " -f2 | head -40 | tr "\\n" " ")"; done'
        % (q(sw['services']), units, alt),
        # ss on most systems, busybox netstat on Alpine; column 4 is the local address in both.
        'for port in %s; do if { ss -Hltn 2>/dev/null || netstat -ltn 2>/dev/null; } | awk \'{print $4}\' | grep -qE "[:.]$port$"; '
        'then echo "@@port $port ok"; else echo "@@port $port closed"; fi; done' % ' '.join(str(p) for p in sw['ports']),
        # Largest block device (the system disk; the config drive is tiny), then the root filesystem.
        'echo "@@disk $(for b in /sys/block/xvd* /sys/block/sd* /sys/block/vd* /sys/block/nvme*; do [ -r $b/size ] && cat $b/size; done | sort -n | tail -1 | awk \'{printf "%.0f", $1 * 512}\') '
        '$(df -k / | awk \'NR==2 {printf "%.0f", $2 * 1024}\')"',
        'echo "@@mem $(awk \'/MemTotal/ {print $2}\' /proc/meminfo)"',
        'echo "@@cpus $(nproc)"', ''])


def ranked(package, found, server=False):
    """Likely replacements first: the exact name, then variants of it, then shortest; libraries last."""
    side = ('lib', '-dev', '-doc', '-dbg', '-core', '-common', '-client', 'golang-', 'python3-')
    key = lambda n: (server and not n.endswith('server'), n != package,
                     not (n.startswith(package + '-') or n.endswith('-' + package)), any(x in n for x in side), len(n), n)
    return sorted({n for n in found if NAME.fullmatch(n)}, key=key)[:4]


def evaluate(spec, sw, output, repaired=False):
    lines = [line[2:] for line in output.splitlines() if line.startswith('@@')]
    get = lambda key: [line[len(key) + 1:] for line in lines if line.split(' ', 1)[0] == key]
    cloud = (get('cloud') or [''])[0].strip()
    checks = []
    add = lambda name, ok, detail='', hard=True: checks.append({'check': name, 'ok': ok, 'detail': detail[:300], 'hard': hard})
    logs = '; '.join(get('cloudlog') + get('installlog'))[:300]
    # After a successful repair the package and service checks below decide, not the first boot's error.
    soft = repaired and cloud == 'error'
    add('cloud-init', cloud == 'done', 'status ' + (cloud or 'unknown') + ('; ' + logs if logs else ''), hard=not soft)
    host = (get('hostname') or [''])[0].strip()
    # Windows computer names are at most 15 characters and case-insensitive.
    expected = windows_name(spec) if sw['family'] == 'windows' else spec['name']
    add('hostname', host.lower().split('.')[0] == expected, 'hostname ' + host)
    states = dict(item.split(' ', 1) for item in get('pkg') if ' ' in item)
    alternatives = {item.split(' ', 1)[0]: ranked(item.split(' ', 1)[0], item.split()[1:]) for item in get('alt')}
    for package in sw['packages']:
        ok = states.get(package) == 'ok'
        errors = [line for line in get('installlog') if package in line][:1]
        detail = '' if ok else '; '.join(['not installed'] + errors + ['candidates: ' + (', '.join(alternatives.get(package, [])) or 'none found')])
        add('package ' + package, ok, detail)
        if not ok:
            checks[-1]['candidates'] = alternatives.get(package, [])
    units = {}
    for item in get('unit'):
        service, _, unit = item.partition(' ')
        units.setdefault(service, []).append(unit)
    active = dict(item.split(' ', 1) for item in get('svc') if ' ' in item)
    plain = lambda unit: re.sub(r'\.service$', '', unit.strip())
    providers = {item.split(' ', 1)[0]: ranked(item.split(' ', 1)[0], item.split()[1:], server=True) for item in get('svcalt')}
    added = [plain(unit) for unit in get('newunit')]
    for service in sw['services']:
        state = active.get(service, 'unknown').strip() or 'unknown'
        found = [plain(unit) for unit in units.get(service, [])]
        choices = [name for name in dict.fromkeys(found + added) if NAME.fullmatch(name)][:6]
        add('service ' + service, state == 'active', '' if state == 'active' else 'state %s; services available: %s' % (state, ', '.join(choices) or 'none found'))
        if state != 'active':
            checks[-1]['candidates'] = choices
            if service in providers:
                checks[-1]['packages'] = providers[service]
                checks[-1]['detail'] += '; packages that may provide it: ' + (', '.join(providers[service]) or 'none found')
    listening = dict(item.split(' ', 1) for item in get('port') if ' ' in item)
    for port in sw['ports']:
        ok = listening.get(str(port)) == 'ok'
        add('port %d' % port, ok, '' if ok else 'not listening', hard=port in sw['hard_ports'])
    try:
        # The disk must have the planned size; the root filesystem is reported, as boot partitions vary.
        sizes = [int(v) / 1024 ** 3 for v in ((get('disk') or ['0'])[0].split() + ['0'])[:2]]
        disk, root = sizes[0] or sizes[1], sizes[1]
        add('disk', disk >= spec['disk_gb'] - 0.5, 'disk %.1f GiB, root filesystem %.1f GiB' % (disk, root))
        add('vcpus', int((get('cpus') or ['0'])[0]) == spec['vcpus'], 'cpus ' + (get('cpus') or ['?'])[0])
        memory = int((get('mem') or ['0'])[0]) / 1024
        add('memory', memory >= spec['memory_mb'] * 0.8, 'memory %d MiB' % memory)
    except ValueError:
        add('resources', False, 'unreadable')
    return checks, cloud


def probe(message):
    spec = message['spec']
    sw = software(spec)
    folder = job_dir(message['job_id'])
    ip, source = address(message)
    if ip is None:
        return {'phase': 'no_address'}
    if not port_open(ip, 22):
        return {'phase': 'no_ssh', 'ip': ip, 'source': source}
    windows = sw['family'] == 'windows'
    # Windows feature queries take about a minute on a busy machine.
    code, out, err = ssh(folder, ip, check_script(sw), 240 if windows else 90, windows)
    if code != 0 and '@@cloud' not in out:
        return {'phase': 'no_login', 'ip': ip, 'source': source, 'detail': err.strip()[:200]}
    checks, cloud = evaluate(spec, sw, out, message.get('repaired') is True)
    if cloud in ('running', 'not started', 'not run', ''):
        return {'phase': 'installing', 'ip': ip, 'source': source}
    return {'phase': 'checked', 'ip': ip, 'source': source, 'checks': checks,
            'ok': all(c['ok'] for c in checks if c['hard'])}


def describe(step, spec):
    """Plain description of a step for the Laya guard, written here, never by the model."""
    vm = 'the new virtual machine %s that this request created' % spec['name']
    return {'wait': 'Wait one minute, then check %s again.' % vm,
            'install_packages': 'Install the packages %s on %s.' % (', '.join(step['packages']) or 'already requested', vm),
            'restart_services': 'Restart the services %s on %s.' % (', '.join(step.get('services') or []) or 'requested', vm),
            'reboot_vm': 'Reboot %s.' % vm,
            'grow_memory': 'Stop %s, raise its memory to %d MiB, start it again.' % (vm, step.get('memory_mb', 0)),
            'recreate_vm': 'Delete %s with its disks and build it again from the same plan.' % vm,
            'give_up': 'Stop the automatic build and ask a human.'}[step['action']]


def policy(step, history, spec, phase=None):
    """Fixed limits. Returns a refusal reason or None."""
    action = step['action']
    done = [h['action'] for h in history]
    if len(history) >= POLICY['max_steps']:
        return 'step_budget'
    if done.count(action) >= POLICY['max_same'] and action not in ('wait',):
        return 'repeated_step'
    if action == 'wait' and done.count('wait') >= POLICY['max_wait']:
        return 'wait_budget'
    if action == 'recreate_vm' and done.count('recreate_vm') >= POLICY['max_recreate']:
        return 'recreate_budget'
    if action == 'grow_memory' and done.count('grow_memory') >= POLICY['max_grow']:
        return 'memory_budget'
    if action == 'install_packages' and not step['packages']:
        return 'no_packages'
    if action == 'install_packages' and any(h['action'] == action and h.get('ok') is False and set(h.get('packages') or []) == set(step['packages'])
                                            for h in history):
        return 'no_progress'
    # A reachable machine is repaired in place; a rebuild from the same plan would fail the same way.
    if action == 'recreate_vm' and phase not in UNREACHABLE:
        return 'recreate_reachable'
    return None


def guard(laya_config, request, text):
    """Laya veto: a closed allow/deny question on the step as the policy wrote it."""
    if not laya_config:
        return {'decision': 'unavailable'}
    engine = load('laya_engine', 'xoa-hl-laya-engine.py')
    question = {'step': {'type': 'choice', 'instructions': 'May the assistant perform `step` to fulfil `request`?',
                         'criteria': {'allow': 'the step only changes the new virtual machine and serves the request',
                                      'deny': 'the step touches other machines, the host or data, or does not serve the request'}}}
    try:
        answers, ms = engine.Laya(laya_config).predict({'request': request[:1500], 'step': text}, question)
    except Exception:
        return {'decision': 'unavailable'}
    answer = answers['step']
    return {'decision': answer['choice'], 'p': answer['p'], 'ms': ms}


def choices(failures, history):
    """Names the model may use: what the VM reported, minus package sets that already failed."""
    tried = {name for h in history if h.get('action') == 'install_packages' and h.get('ok') is False for name in h.get('packages') or []}
    pick = lambda kind, field: [name for f in failures if f['check'].startswith(kind + ' ') for name in f.get(field) or []
                                if NAME.fullmatch(name) and name not in tried and (kind != 'package' or related(f['check'], name))]
    packages = pick('package', 'candidates') + pick('service', 'packages')
    return {'packages': list(dict.fromkeys(packages))[:12], 'services': list(dict.fromkeys(pick('service', 'candidates')))[:12]}


# Software renamed or forked under another name: a replacement may carry either.
RENAMED = {'mysql': ['mariadb'], 'mariadb': ['mysql'], 'redis': ['valkey'], 'docker': ['moby'], 'httpd': ['apache2', 'apache'],
           'apache2': ['httpd'], 'apache': ['httpd', 'apache2']}


def related(check, name):
    """A replacement starts with the wanted name or its new name: "redis6" or "valkey" for redis, never "gawk-redis"."""
    wanted = check.split(' ', 1)[1].split('-')[0]
    first = re.sub(r'^default-', '', name).split('-')[0]
    return first.startswith(wanted) or re.sub(r'[\d.]+$', '', first) in RENAMED.get(wanted, [])


def not_found(failures):
    """Packages the VM's repositories do not have at all: no candidate, even by the name's stem."""
    return [f['check'].split(' ', 1)[1] for f in failures
            if f['check'].startswith('package ') and 'candidates' in f and not any(related(f['check'], n) for n in f['candidates'])]


def fixed_step(failures, history, phase):
    """The fixed policy when the model fails: the first real candidate for each failed check, or None."""
    if phase in UNREACHABLE:
        return {'action': 'wait', 'packages': [], 'services': [], 'reason': 'fixed policy: wait for the machine'}
    allowed = choices(failures, history)
    first = lambda kind, field: [f[field][0] for f in failures if f['check'].startswith(kind + ' ') and f.get(field)]
    packages = [p for p in first('package', 'candidates') if p in allowed['packages']][:4]
    if packages:
        return {'action': 'install_packages', 'packages': packages, 'services': [],
                'reason': 'fixed policy: install the closest available package'}
    services = [s for s in first('service', 'candidates') if s in allowed['services']][:3]
    if services:
        return {'action': 'restart_services', 'packages': [], 'services': services, 'reason': 'fixed policy: restart the service'}
    providers = [p for p in first('service', 'packages') if p in allowed['packages']][:4]
    if providers:
        return {'action': 'install_packages', 'packages': providers, 'services': [],
                'reason': 'fixed policy: install the package that provides the service'}
    return None


def plan(message):
    spec, history = message['spec'], message.get('history') or []
    software(spec)
    failures = [c for c in message.get('checks') or [] if not c.get('ok') and c.get('hard', True)]
    if message.get('phase') in UNREACHABLE and not failures:
        failures = [{'check': message['phase'], 'detail': 'the machine did not become reachable in time'}]
    # Nothing can install a package the repositories lack: say so instead of trying other steps.
    missing = not_found(failures)
    if missing:
        return {'action': 'give_up', 'packages': [], 'services': [], 'refused': 'package_not_found',
                'reason': 'package not found: ' + ', '.join(missing)[:140]}
    slm_module = load('slm', 'xoa-hl-slm.py')
    try:
        step, ms = slm_module.repair(slm_module.Slm(message.get('slm')), message['request'], spec, failures, history, choices(failures, history))
    except Exception as exc:
        # The same limits and the Laya guard still apply to a fixed step.
        step, ms = fixed_step(failures, history, message.get('phase')), None
        if step is None:
            return {'action': 'give_up', 'reason': 'slm_unavailable', 'refused': str(exc)[:64]}
        step['fallback'] = str(exc)[:64]
    step['services'] = step['services'] or list(spec.get('software', {}).get('services', []))
    if step['action'] == 'grow_memory':
        step['memory_mb'] = min(spec['memory_mb'] * 2, int(message.get('memory_cap_mb') or 4096))
        if step['memory_mb'] <= spec['memory_mb']:
            return {**step, 'action': 'give_up', 'refused': 'memory_cap', 'slm_ms': ms}
    refusal = policy(step, history, spec, message.get('phase'))
    if refusal:
        return {**step, 'action': 'give_up', 'refused': refusal, 'proposed': step['action'], 'slm_ms': ms}
    text = describe(step, spec)
    verdict = guard(message.get('laya'), message['request'], text) if step['action'] != 'give_up' else {'decision': 'skipped'}
    # Fail closed: without Laya only harmless steps run on their own.
    if verdict['decision'] == 'deny' and verdict.get('p', 1) >= POLICY['laya_deny']:
        return {**step, 'action': 'give_up', 'refused': 'laya_denied', 'proposed': step['action'], 'guard': verdict, 'text': text, 'slm_ms': ms}
    if verdict['decision'] == 'unavailable' and step['action'] in ('recreate_vm', 'grow_memory'):
        return {**step, 'action': 'give_up', 'refused': 'guard_unavailable', 'proposed': step['action'], 'text': text, 'slm_ms': ms}
    return {**step, 'guard': verdict, 'text': text, 'slm_ms': ms}


def apply(message):
    spec, step = message['spec'], message['step']
    sw = software(spec)
    folder = job_dir(message['job_id'])
    ip = message['ip']
    if not re.fullmatch(r'\d{1,3}(\.\d{1,3}){3}', ip or ''):
        raise ValueError('invalid address')
    q = lambda values: ' '.join(shlex.quote(v) for v in values)
    if sw['family'] == 'windows':
        return apply_windows(folder, ip, sw, step)
    if step['action'] == 'install_packages':
        packages = names(step['packages'], 4)
        install = PACKAGES[sw['family']]['install'] % q(packages)
        install += ''.join(' && sudo sh -c %s' % shlex.quote(SETUP[(sw['family'], p)]) for p in packages if (sw['family'], p) in SETUP)
        # The step succeeds on the install alone; the service checks judge the services afterwards.
        script = install + '\nrc=$?\n' + ('%s || true\n' % (init(sw)['enable'] % q(sw['services'])) if sw['services'] else '') + 'exit $rc\n'
        timeout = 900
    elif step['action'] == 'restart_services':
        services = names(step.get('services') or sw['services'], 3)
        script = init(sw)['restart'].format(q(services)) + '\n'
        timeout = 120
    elif step['action'] in ('reboot', 'poweroff'):
        # Graceful, from inside; the bridge falls back to a forced XO operation.
        script = init(sw)[step['action']] + '\n'
        timeout = 30
    else:
        raise ValueError('not an in-guest step')
    code, out, err = ssh(folder, ip, script, timeout)
    return {'ok': code == 0 or step['action'] in ('reboot', 'poweroff'), 'detail': (err or out).strip()[-300:]}


def apply_windows(folder, ip, sw, step):
    if step['action'] == 'install_packages':
        script, timeout = windows_script(WINDOWS_STEPS['install'], sw, features=names(step['packages'], 4)), 1800
    elif step['action'] == 'restart_services':
        script, timeout = windows_script(WINDOWS_STEPS['restart'], sw, services=names(step.get('services') or sw['services'], 3)), 180
    elif step['action'] in ('reboot', 'poweroff'):
        script, timeout = WINDOWS_STEPS[step['action']], 30
    else:
        raise ValueError('not an in-guest step')
    code, out, err = ssh(folder, ip, script, timeout, True)
    return {'ok': code == 0 or step['action'] in ('reboot', 'poweroff'), 'detail': (err or out).strip()[-300:]}


def finish(message):
    """Best effort: remove the build account's key and sudo rule, then forget the job keys."""
    folder = job_dir(message['job_id'])
    revoked = False
    ip = message.get('ip')
    if isinstance(ip, str) and re.fullmatch(r'\d{1,3}(\.\d{1,3}){3}', ip):
        # An expired, locked account cannot log in again, even with a key.
        sw = software(message['spec'])
        if sw['family'] == 'windows':
            code, _, _ = ssh(folder, ip, WINDOWS_STEPS['finish'], 180, True)
        else:
            code, _, _ = ssh(folder, ip, 'rm -f ~/.ssh/authorized_keys && %s\n' % (init(sw)['lock'] % BUILD_USER), 60)
        revoked = code == 0
    shutil.rmtree(folder, ignore_errors=True)
    return {'revoked': revoked}


OPS = {'prepare': prepare, 'probe': probe, 'plan': plan, 'apply': apply, 'finish': finish}


def main():
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    try:
        if len(raw) > MAX_INPUT:
            raise ValueError('input too large')
        message = json.loads(raw)
        if not isinstance(message, dict) or message.get('op') not in OPS or not isinstance(message.get('spec'), dict):
            raise ValueError('invalid message')
        output = {'ok': True, 'result': OPS[message['op']](message)}
    except Exception:
        output = {'ok': False, 'error': 'build_agent_unavailable'}
    sys.stdout.write(json.dumps(output, ensure_ascii=False, allow_nan=False) + '\n')


if __name__ == '__main__':
    os.umask(0o077)
    main()
