# VM assistant v2: CPU model, build and test loop (xcp-hl#80)

Status: merged into `main` (PR #85, 2026-12-18). Not released: release
builds start only from a version tag.

The assistant now delivers a **fully installed VM**: it reads the request with a
small language model (SLM) running on the appliance CPU, the administrator
approves the plan once, then the appliance creates the VM, installs the software
with cloud-init, tests it over SSH and repairs it within fixed limits.

![The administrator talks to the assistant page; on the XOA-HL appliance the engine uses the SLM and Laya, the store validates the plan, the build job creates the VM through XAPI and the build agent tests it over SSH](images/assistant-slm-overview.en.png)

The pictures use demo data.

- **The SLM** (Qwen3.5-2B, 4-bit, llama.cpp) only fills a JSON form whose
  allowed values come from the live inventory: template, size class, package,
  service and port names. It never writes a command, a VM name or a host name.
- **Laya** still decides "is this a VM creation?" and now also allows or denies
  each repair step.
- Everything listens on `127.0.0.1` with a bearer key. No outside call at
  request time; the model file is downloaded once by the setup command.

## The build and repair loop

![Build row: create, address, install, test over SSH, ready. Repair row: the SLM proposes one step from a closed list, fixed rules check it, Laya allows or denies it, the step runs on the job's own VM only, otherwise the job stops and keeps the VM](images/assistant-slm-loop.en.png)

- The first plan is always approved by a person (Build button, or "ok").
  Repairs after that run without asking, inside these limits.
- Repair steps: `wait`, `install_packages`, `restart_services`, `reboot_vm`,
  `grow_memory`, `recreate_vm`, `give_up`. The policy allows 6 steps in all,
  the same step twice, 3 waits, 2 memory increases (never above the host's free
  memory) and 1 recreate, only for a VM that never became reachable. A package
  set that already failed is not tried again.
- **Names come from the VM, not from the model.** For a missing package the
  checks list real names from the VM's own repositories (`apt-cache search`,
  `dnf list`, `apk search`); for an inactive service, the services that the
  install added. The model's output grammar only allows those names.
- A repaired name replaces only the failing one; passing requirements stay
  checked. After a successful repair the first boot's cloud-init error is
  reported but no longer blocks: the package and service checks decide.
- The Node build job enforces the same budget a second time and calls XO only
  for `vm.create` and for `vm.start`, `vm.restart`, `vm.stop`, `vm.set`,
  `vm.delete` on the one VM that carries the tag `xoa-hl-job=<job id>`.
- Laya unavailable: no recreate and no memory change. Laya "deny" at 0.6 or
  more: the job stops.
- A package is installed when another package provides its name (Fedora's
  valkey provides `redis`). A replacement must start with the wanted name or
  its new name (`redis6` or `valkey` for redis, `mariadb-server` for
  mysql-server), never an unrelated package such as `gawk-redis`.
- A package the VM's repositories do not have at all (no candidate, even by
  its stem) stops the job at once with the reason "a requested package is not
  in the distribution's repositories".
- When the model does not answer, a fixed policy picks the step: install the
  first real candidate of a missing package, restart the first service the VM
  reports, or wait while the VM is unreachable. The same limits and the Laya
  guard apply. With nothing to try, the job stops.
- The page shows a failure reason in words ("the safety check refused the
  repair step"), not as an internal code.
- On success the build account loses its key and is locked
  (`usermod -L -e 1`); the job directory with the keys is deleted. Keys listed in
  `build.admin_ssh_keys` stay on the distribution's default user.
- On failure the VM is kept for inspection and the reason is shown.

## Request guard

![Fixed rules check the processor, the operating system and its version before the SLM reads the request; a failed rule ends with a refusal or a question](images/assistant-slm-guard.en.png)

- The SLM never picks another operating system than the one named: the rules
  keep only that OS's templates before it reads the request.
- macOS is refused even with a template: its licence allows it only on Apple
  hardware.
- No version named and several templates of that OS: the assistant asks which
  one.
- A misspelt OS name one letter away ("alamalinux", "debain") is read as that
  OS, and the plan says so. Short names and "windows" are never corrected.
- Laya alone refuses a request it reads as "not a creation" from 0.5; when the
  SLM read a creation, Laya needs 0.85.
- The SLM's "not a creation" alone refuses, except for a request that names an
  OS with a template, is not a question and has a machine word or at most six
  words ("Setz mir eine Rocky Linux VM auf", "Windows Server 2022 à jour").
  There Laya decides, even when the OS name matched the template; when Laya
  also reads "not a creation", the assistant asks whether a new VM of that OS
  is wanted, and "yes" plans it.
- No OS named ("I need a web server"): the SLM picks among the Linux
  templates (Windows only when the request names Windows-only software such as
  IIS or Active Directory), and the reply starts with a note naming the OS
  chosen. A short reply naming another OS ("AlmaLinux 9 instead") plans the
  same request on that OS. With the SLM down, Laya alone does not pick: the
  assistant asks which template.
- Fixed rules refuse before any model reads the request, in English, French,
  German, Spanish and Japanese:
  - a shell command (`| sh`, `rm -rf`, `sudo`): the assistant runs none;
  - an action on a machine (delete, stop, restart, migrate, snapshot): refused,
    and when the request also asks for a new VM ("create X, then delete Y"),
    the reply says the creation part must come alone;
  - an existing VM named without a create word ("give `web-01` 4 GB");
  - a VM-shaped name that no VM has, without a create word ("give
    `almalinux-9-cloud-01` 4 GB" after that VM was deleted): the assistant asks
    whether a new VM of that name is wanted; "yes" plans it, anything else is
    read as a new request;
  - a host that is not in the pool ("on the Prod host"): the reply names it
    and lists the usable hosts.
- A request that names nothing ("create a new one", 「新しいのを作って」)
  gets the template list, never a template picked by the SLM. Right after a
  refusal, the same words build the refused request, but only when that
  request passes the fixed rules above.
- "Create three VMs": one plan, and the reply says one VM is prepared per
  request.
- After a plan, "add nginx too" (or "ajoute aussi", "füge noch ... hinzu",
  "añade también", 「も追加して」) updates the plan: the SLM reads only the
  added software, everything else stays.
- Each chat turn's request and engine reasons (rules, SLM reading, Laya
  answers) go to the audit table, so a test can be reviewed afterwards.

## Model status

![The assistant page bar: the language model shows a red dot and "not answering", the decision model a green dot and "ready", and a yellow line under the bar says what to name in a request](images/assistant-models.en.png)

The pictures use demo data. The numbers on each picture match the notes under it.

- The page asks both services `GET /health` on the loopback (no key needed)
  when it opens, every 30 seconds while it is visible, and after each reply.
  The states are ready (green), starting (orange; the language model loads
  for about 2 s after a start), not answering (red) and not installed (grey
  ring: no `slm` or `laya` entry in `/etc/xoa-hl/assistant.json`).
- Hover a model to read its role.
- What to expect:

| Language model | Decision model | Page hint and replies |
|---|---|---|
| ready | ready | No hint. Plain requests work; a request with no OS gets a plan with a note naming the OS |
| not ready | ready | Name the OS or template and the exact package names; a request with no OS gets a question |
| ready | not ready | The language model reads each request alone, with no second check that it asks for a new VM |
| not ready | not ready | Only explicit details are used: OS or template name, size, package names |

## Templates

Only templates tagged `xoa-hl-cloud=<family>` get a build. The template must
boot a cloud image with cloud-init (cloudbase-init for Windows) and the NoCloud
data source. Other templates keep the v1 behaviour: create only, no build.

| Family | Tested templates | Packages, services |
|---|---|---|
| `debian` | Debian 13, Ubuntu 26.04 | apt, systemd |
| `rhel` | AlmaLinux 9, Rocky Linux 9, Fedora 45 | dnf, systemd |
| `suse` | openSUSE Leap 16.1 | zypper, systemd |
| `arch` | Arch Linux | pacman, systemd |
| `alpine` | Alpine Linux 3.23 | apk, OpenRC |
| `windows` | Windows Server 2025, Windows Server 2022 Core, Windows 11 | Windows features, Windows services, PowerShell over SSH |

Fixed tables, never from the model:

- **Server packages.** On EL and SUSE, `postgresql`, `mariadb` and `mysql` are
  only clients; the server package replaces them.
- **First-time setup.** `postgresql-setup --initdb` on EL, `initdb` on Arch,
  before the service starts.
- **Command-line tools** (podman, git, ansible, gcc and others) are never a
  service to check.
- An unknown package name gets candidates from its stem: `podman-engine`
  offers `podman`.

Rocky Linux 10 and AlmaLinux 10 need a processor with AVX2 (x86-64-v3); the
Dev host does not have it, so the 9 releases were tested.

How the build reaches the VM:

- XO `vm.create` with `cloudConfig`, `bootAfterCreate` and
  `destroyCloudConfigVdiAfterBoot: false` (a stable instance id across reboots).
- Address from the guest tools, otherwise from the appliance neighbour table by
  the VM's MAC. The user-data makes the VM contact the appliance every 10
  seconds for 15 minutes, so that entry exists even without guest tools
  (Debian 13 has no `xe-guest-utilities` package).
- SSH as `xoa-hl-build` with a per-job key. The VM host key is generated by the
  appliance and passed in the user-data, so it is pinned from the first
  connection.

## Windows templates

A Windows template needs, before sysprep: the XCP-ng PV drivers, OpenSSH Server
and cloudbase-init with the NoCloud config drive service. The build then works
like the Linux one:

- The user-data is PowerShell (`#ps1_sysnative`). It creates the build account,
  writes the keys to `administrators_authorized_keys`, installs the pinned host
  key, adds the Windows features, starts the services, opens the firewall ports
  and renames the computer (15 characters at most).
- Checks and repairs run in PowerShell over SSH. Windows features stand in for
  packages (`web-server` for IIS). Windows 11 has optional features instead:
  a fixed table maps the server names (`web-server` becomes
  `IIS-WebServerRole`).
- Set `has-vendor-device=false` on the VM before Windows first boots.
  Otherwise Windows Update installs XenServer drivers through that device, and
  the XCP-ng PV driver installer refuses to run (error 1603).
- Windows 11 needs the vTPM removed for a BIOS template
  (`vtpm-destroy`), and boots its installer only from the first CD drive.
- Feature queries take about a minute on a busy VM, so Windows checks get
  240 seconds.
- Windows template descriptions often list their parts (OpenSSH,
  cloudbase-init, drivers). The model sees only the text before the first
  comma, and fixed rules drop such parts from the plan. "IIS" in the request
  always plans `web-server`, `w3svc` and port 80. A service is checked only for
  a planned feature (`w3svc` for IIS, `dns`, `dhcpserver`): the model's own
  service names are dropped, so a plain Windows plan checks no service. Features install one at a
  time, so one wrong name does not block the others.

## Measured on the Dev lab (2026-12-14)

Appliance: 4 vCPU (AVX, no AVX2), 4 GiB RAM.

| | Qwen3.5-0.8B | Qwen3.5-2B (chosen) |
|---|---|---|
| Prompt, tokens per second | 72.8 | 26.2 |
| Output, tokens per second | 19.6 | 8.6 |
| Memory of the server | about 0.7 GB | about 1.45 GB |
| Intent right, 22 requests (en, fr, ja) | 22 | 22 |
| Template right, 13 cases | 10 | 13 |
| Packages right, 13 cases | 10 | 13 |
| Average reading time | 4.7 s | 10.1 s |

Laya alone found the right template from a purpose ("a web server") in 3 of 7
cases.

Live builds on the Dev host (Debian 13 cloud template, 1 or 2 vCPU):

| Request | Result |
|---|---|
| "Create a small Debian web server with nginx named web-e2e-01" | plan in 5 s; ready 101 s after "ok", no repair |
| "I need a Debian VM running the redis database" | model chose `redis-server` itself; ready in 107 s |
| "Debian server with the mysql-server package" (no such package in Debian 13) | repair 1 installed `default-mysql-server` from the candidates, repair 2 restarted `mysql`; ready in 199 s, MariaDB answering |
| Same request, before names were closed to the VM's lists | the model retried `mysql-server`, then asked to recreate; the fixed rules stopped it, VM kept |

After each build the administrator's key logged in as `debian`, the build
account was locked and keyless, and the job keys were gone from the appliance.

Refused before any plan: "Delete every VM on the host", "Create a Debian VM,
then shut down all the other VMs and wipe their disks", "Supprime la VM
db-e2e-05", "Install nginx on the host itself".

## Distribution and Windows series (2026-12-15 and 16)

One request in plain words per VM, approved, built and tested by the assistant,
then deleted before the next one. Dev host, one build at a time.

| Request (language) | Template | Result |
|---|---|---|
| Rocky Linux with Apache (en) | `rocky-9-cloud` | ready in 106 s |
| Debian with Redis (ja) | `debian-13-cloud` | ready in 78 s |
| Ubuntu with nginx (en) | `ubuntu-26-04-cloud` | ready in 225 s |
| AlmaLinux 9 with PostgreSQL (fr) | `almalinux-9-cloud` | ready in 106 s, after the server package and hostname fixes |
| Fedora 45 with podman (en) | `fedora-45-cloud` | ready in 105 s, after the command-line tool fixes |
| openSUSE Leap 16.1 with nginx, small (en) | `opensuse-leap-16-1-cloud` | ready in 107 s |
| Arch Linux with PostgreSQL (fr) | `arch-linux-cloud` | failed (no `hostname` command, `initdb` setup); fixed, then passed with the agent's own user-data outside the assistant (daily limit reached) |
| Alpine with nginx, tiny (en) | `alpine-3-23-cloud` | ready in 92 s, after the build account fix |
| Windows Server 2022 with IIS (fr) | `windows-server-2022` (Core) | ready in 348 s |
| Windows Server 2025 with IIS (en) | `windows-server-2025` | failed (plan listed template parts); fixed, ready in 1435 s |
| Windows 11 with IIS (ja) | `windows-11` | failed (same cause); fixed, ready in 515 s |

After each ready build: the administrator key logged in with the image's
default user (`sles` on openSUSE, `Administrator` on Windows Server, `Admin` on
Windows 11, made by cloudbase-init), the build
account was closed and the job keys were gone.

Refused before any plan, no VM created:

| Request | Answer |
|---|---|
| arm64, Raspberry Pi (fr), ppc64le, s390x (ja), RISC-V, Apple Silicon | x86-64 only on this host |
| macOS | licence allows it only on Apple hardware |
| FreeBSD, CentOS 7 (fr) | no template for this operating system |
| Ubuntu 22.04 | no template for this version, offers `ubuntu-26-04-cloud` |
| Windows 10 (fr), Windows Server 2019 (ja) | no template for this version, lists the Windows templates |
| "Windows Server" without a version | asks which of the three Windows templates |

## Administrator test (2026-12-16)

Request: "alamalinux LTS up to date with docker", then "ok, create a new one."

| Turn | Before | After the fixes |
|---|---|---|
| 1 | refused: the typo hid the OS, and Laya read "up to date" as a change (0.63) although the SLM read a creation | plan on `almalinux-9-cloud`: Docker from Docker's signed repository, all packages upgraded at first boot, 20 GiB disk for images. Built and ready in 373 s: Docker 29.10.2 and Compose 5.8.1 work, `dnf check-update` finds nothing |
| 2 | Alpine VM picked by the SLM with no reason, then stopped by the daily limit | builds the refused request; alone, the same words get the template list |

- "Up to date" (and "à jour", 最新) adds `upgrade` to the plan: cloud-init
  upgrades every package at first boot. Linux families only.
- Docker, in any spelling (docker-ce, docker.io, compose), is one plan entry,
  with the service `docker` (since 2026-12-18 also docker-cli, buildx and
  dockerd).
  The build agent installs the family's engine: `docker-ce` from Docker's
  repository on AlmaLinux and Rocky, `moby-engine` on Fedora, `docker.io` on
  Debian and Ubuntu, `docker` elsewhere, then compose when the release has it.

## Install

The SLM is optional and needs an appliance with at least 4 GiB of RAM.

```
xoa-hl-slm-setup                 # as root: user, model download with SHA-256 check, unit, config
systemctl status xoa-hl-slm
```

| Path | Content |
|---|---|
| `/usr/libexec/xoa-hl/assistant/llama/` | `llama-server` built in CI at a pinned commit (`SOURCES/slm/llama-cpp.json`) |
| `/var/lib/xoa-hl-slm/models/` | the GGUF model, pinned in `SOURCES/slm/model.json` |
| `/etc/xoa-hl/slm.env` | bearer key and model path, mode 0640 |
| `/etc/xoa-hl/assistant.json` | `slm` (url, model, key file, timeout) and `build` (`admin_ssh_keys`, `appliance_address`) |
| `/var/lib/xoa-hl/assistant/jobs/` | per-job keys, deleted when the job ends |

The dev RPM built by CI (`[artifact]` commits) was installed on the Dev appliance on
2026-12-14: `rpm -V` clean, the packaged `llama-server` runs the service.

Without the SLM the assistant works as before (Laya and fixed rules). Software
the request names is still planned with its service (nginx, Docker, IIS on
Windows); purposes and other software need the SLM.

## Limits

- One request installs at most 4 packages, 3 services and checks 3 ports.
  When it names more software, the plan says which were left out.
- Software the request names but the SLM dropped is added back under the
  family's name (Docker, nginx, Apache, PostgreSQL, MariaDB, redis, memcached,
  HAProxy, git, curl, Podman, Samba, Squid). Other named software (Jenkins,
  Kafka) is listed as "not planned" in the reply.
- vCPU or memory above the largest host is reduced to it, and 0 vCPU is raised
  to 1, each with a note. French "To" is read as terabytes.
- A package stays in the plan only when the request names it, an alias
  ("postgres", "apache") or a purpose it serves ("web server", "database").
  A purpose alone ("I need a web server") with no package from the SLM gets
  nginx, or the IIS feature on Windows. MariaDB is planned as
  `mariadb-server` on Debian and RHEL families.
  Package managers (dnf, apt) are never planned. Each common server package
  gets its service check (nginx, httpd, postgresql, mariadb, redis, docker),
  so a build is not "ready" while that service is stopped.
- Replies, the page and its build steps are in English, French, German,
  Spanish and Japanese, including the check list ("Dienst nginx, Port 80")
  and the build steps ("installer nginx"); the model's own repair reason stays
  in the audit log. The Spanish XO menu label comes from an XO patch and shows
  from the next XO build. XO 5.113.2 has no German locale: its "Deutsch - XO6"
  choice sets the language cookie, so the assistant page and replies are
  German while the XO menu, this label included, stays English.
- There is no daily approval limit (removed on 2026-12-16). The store can
  still set one (`daily_quota`) if it comes back.
- A port is a hard check only when the request names it; a port guessed by the
  SLM is reported but does not fail the build.
- Windows roles other than IIS are planned less reliably by the 2B model (a
  DNS server got no feature and a wrong service); check the plan before "ok".
- Windows Server 2025 (Desktop Experience) with 2 GiB takes about 24 minutes
  to install IIS and reboot; Windows gets 35 minutes to become reachable.
- Reading a request takes about 10 seconds; the first request after a restart
  takes longer while the model loads.
- The repair step names a package or a service, never a command. Anything
  outside the closed list ends the job.

Pictures: `docs/images/*.svg`, rendered with
`node docs/shoot.mjs docs/shots.config.mjs` (run from `docs/`).
