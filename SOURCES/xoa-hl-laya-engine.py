#!/usr/bin/env python3
"""Turn a plain-language VM request into a create_vm specification.

Deterministic parsing first, then a small local language model (SLM) whose
answer is forced into a JSON schema built from the live inventory, with Laya
as an independent intent check. Neither model writes free text into the
specification: they pick a template, a size class, an intent and package
names from closed lists or strict patterns. Without the SLM, Laya alone
answers as before. The proposal store validates the result again; nothing
here creates a VM.
"""
import importlib.util
import ipaddress
import json
import math
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib import error, parse, request as urlrequest

_spec = importlib.util.spec_from_file_location('xoa_hl_slm', Path(__file__).resolve().parent / 'xoa-hl-slm.py')
slm_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(slm_module)

MAX_INPUT = 8 * 1024 * 1024 + 65536
MAX_RESPONSE = 256 * 1024
MIB_PER_GIB = 1024
MIN_MEMORY_MB = 512  # proposal schema minimum
# Zero-shot Laya maps purposes to templates poorly (3/7, confidently wrong), so it only orders a question.
GENERIC = {'image', 'minimal', 'build', 'tools', 'server', 'linux', 'with', 'template', 'small', 'utility', 'test',
           'machine', 'cloud', 'base', 'for', 'the', 'and', 'vms', 'other', 'install', 'media', 'default', 'new'}
SIZES = {'tiny': (1, 1024), 'small': (2, 2048), 'medium': (4, 8192), 'large': (8, 16384)}
TAG = 'xoa-hl-assistant'
# Operating systems a request can name: key, label, pattern on normalized text. The model never overrides these.
# A hyphen joins the words as often as a space: "Arch-Linux-VM".
OS_NAMES = [
    ('windows', 'Windows', r'windows|\bwin ?(?:10|11|server|20(?:16|19|22|25))\b|ウィンドウズ'),
    ('ubuntu', 'Ubuntu', r'[kx]?ubuntu|ウブンツ|ウブントゥ'),
    ('debian', 'Debian', r'debian|デビアン'),
    ('almalinux', 'AlmaLinux', r'alma[ -]?linux|\balma\b'),
    ('rocky', 'Rocky Linux', r'rocky'),
    ('centos', 'CentOS', r'centos'),
    ('rhel', 'Red Hat Enterprise Linux', r'\brhel\b|red[ -]?hat'),
    ('oracle', 'Oracle Linux', r'oracle[ -]?linux'),
    ('fedora', 'Fedora', r'fedora|フェドラ'),
    ('opensuse', 'openSUSE', r'open[ -]?suse|\bleap\b|tumbleweed'),
    ('sles', 'SUSE Linux Enterprise', r'\bsles\b|suse linux enterprise'),
    ('arch', 'Arch Linux', r'arch[ -]?linux|\ban arch\b|\barch[ -](?:vm|server|machine)\b'),
    ('alpine', 'Alpine Linux', r'alpine'),
    ('gentoo', 'Gentoo', r'gentoo'), ('nixos', 'NixOS', r'\bnix ?os\b'), ('kali', 'Kali Linux', r'\bkali\b'),
    ('mint', 'Linux Mint', r'linux[ -]?mint'), ('manjaro', 'Manjaro', r'manjaro'), ('amazon', 'Amazon Linux', r'amazon[ -]?linux'),
    ('freebsd', 'FreeBSD', r'freebsd'), ('openbsd', 'OpenBSD', r'openbsd'), ('netbsd', 'NetBSD', r'netbsd'),
    ('pfsense', 'pfSense', r'pfsense'), ('opnsense', 'OPNsense', r'opnsense'), ('truenas', 'TrueNAS', r'truenas'),
    ('flatcar', 'Flatcar', r'flatcar'), ('talos', 'Talos Linux', r'\btalos\b'), ('slackware', 'Slackware', r'slackware'),
    ('macos', 'macOS', r'mac ?os|\bos ?x\b|macintosh'),
]
# Misspelt OS names one edit away ("alamalinux"). Short names and "windows" ("window") collide with words.
SPELLING = {'almalinux': 'AlmaLinux', 'opensuse': 'openSUSE', 'archlinux': 'Arch Linux', 'ubuntu': 'Ubuntu',
            'debian': 'Debian', 'fedora': 'Fedora', 'centos': 'CentOS', 'alpine': 'Alpine Linux'}
# "Up to date" asks for a full package upgrade at first boot.
UPGRADE = re.compile(r'up[ -]to[ -]date|fully (?:updated|patched|upgraded)|(?:latest|all) (?:updates|patches)|\bupdated\b|\bpatched\b'
                     r'|à jour|最新|アップデート済|aktuellen? updates|allen updates|neuesten stand|aktualisiert'
                     r'|actualizad[oa]|todos los parches|al día|última versión')
# Words that say "make a VM" without saying which one; a request of only these names no template.
FILLER = {'create', 'one', 'please', 'want', 'need', 'another', 'build', 'make', 'deploy', 'spin', 'provision', 'setup',
          'set', 'give', 'some', 'can', 'you', 'could', 'would', 'like', 'now', 'ahead', 'okay', 'yes', 'sure', 'then',
          'virtual', 'thanks', 'just', 'créer', 'crée', 'cree', 'creer', 'une', 'nouvelle', 'nouveau', 'virtuelle', 'veux',
          'voudrais', 'besoin', 'oui', 'merci', 'autre', 'peux', 'pour', 'moi', 'accord',
          'erstelle', 'erstellen', 'eine', 'einen', 'neue', 'neuen', 'neues', 'bitte', 'möchte', 'brauche', 'ich', 'mir',
          'mach', 'dann', 'danke', 'noch', 'crea', 'crear', 'una', 'uno', 'nueva', 'nuevo', 'quiero', 'necesito', 'favor',
          'por', 'otra', 'otro', 'vale', 'gracias', 'puedes', 'luego'}
DOCKER_DISK_GB = 20
# Licensed for other hardware only: refused even with a template.
NOT_ALLOWED_OS = {'macos'}
# XCP-ng runs x86 guests only. Label, pattern.
FOREIGN_ARCH = [
    ('ARM', r'\barm(?:64|hf|el|v[5-9]\w*)?\b|aarch64|raspberry|raspbian|\braspi\b|apple silicon|graviton|ampere'),
    ('POWER', r'ppc64(?:le)?|powerpc|\bpower ?(?:8|9|10|11)\b'),
    ('IBM Z (s390x)', r'\bs390x?\b|mainframe|\bz/?os\b'),
    ('RISC-V', r'risc-?v|riscv(?:64)?'),
    ('MIPS', r'\bmips(?:64)?(?:el)?\b'), ('SPARC', r'sparc'), ('LoongArch', r'loong(?:arch|son)'),
]

# Word lists are matched on NFKC, lower-cased text. Japanese entries match as substrings.
SIZE_WORDS = {
    'tiny': ['tiny', 'minimal', 'minimum', 'micro', 'minuscule', '極小', '最小', 'winzig', 'winzige', 'mínima', 'mínimo', 'diminuta'],
    'small': ['small', 'smaller', 'little', 'light', 'lightweight', 'petit', 'petite', 'léger', 'légère',
              '小さ', '小型', '軽量', '軽い', 'klein', 'kleine', 'kleinen', 'kleiner', 'kleines', 'pequeña', 'pequeño'],
    'medium': ['medium', 'standard', 'normal', 'normale', 'moyen', 'moyenne', '普通', '標準', '中くらい', '中程度',
               'mittel', 'mittlere', 'mittelgroß', 'mediana', 'mediano'],
    'large': ['large', 'big', 'bigger', 'beefy', 'powerful', 'heavy', 'huge', 'grand', 'grande', 'gros', 'grosse',
              'puissant', 'puissante', 'costaud', '大き', '大型', '強力', '高性能', 'パワフル',
              'groß', 'große', 'großen', 'großer', 'großes', 'leistungsstark', 'enorme', 'potente'],
}
MEMORY_WORDS = ['ram', 'memory', 'mem', 'mémoire', 'memoire', 'メモリ', 'arbeitsspeicher', 'memoria']
DISK_WORDS = ['disk', 'disque', 'storage', 'stockage', 'hdd', 'ssd', 'ディスク', 'ストレージ', '容量', 'festplatte',
              'speicherplatz', 'disco', 'almacenamiento']
CREATE_WORDS = ['create', 'build', 'deploy', 'spin up', 'set up', 'setup', 'provision', 'new', 'make',
                'crée', 'créer', 'creer', 'cree', 'déploie', 'déployer', 'monte', 'nouvelle', 'nouveau',
                '作', '構築', '用意', '立て', 'デプロイ', '新しい',
                'erstelle', 'erstellen', 'erzeuge', 'erzeugen', 'neue', 'neuen', 'neues', 'neuer', 'anlegen', 'baue', 'bauen',
                'bereitstellen', 'aufsetzen', 'crea', 'crear', 'nueva', 'nuevo', 'despliega', 'desplegar', 'levanta', 'monta',
                'prepara', 'construye']
# Actions on existing machines, in every page language. Japanese entries match as substrings.
ACTION_WORDS = ['stop', 'shut down', 'shutdown', 'restart', 'reboot', 'delete', 'remove', 'destroy', 'migrate', 'snapshot',
                'resize', 'power off', 'turn off', 'wipe', 'erase',
                'arrête', 'arrêter', 'éteins', 'éteindre', 'redémarre', 'redémarrer', 'supprime', 'supprimer',
                'détruis', 'détruire', 'migre', 'migrer',
                'lösche', 'löschen', 'lösch', 'entferne', 'entfernen', 'zerstöre', 'zerstören', 'stoppe', 'stoppen', 'anhalten',
                'herunter', 'herunterfahren', 'neustart', 'neustarten', 'neu starten', 'migriere', 'migrieren',
                'elimina', 'eliminar', 'borra', 'borrar', 'suprime', 'suprimir', 'apaga', 'apagar', 'detén', 'deten', 'detener',
                'reinicia', 'reiniciar', 'destruye', 'destruir', 'migra', 'migrar', 'instantánea',
                '停止', '止め', '削除', '消し', '再起動', 'シャットダウン', 'スナップショット']
# 'build' or 'make' can be nouns ('the build VM'); only these say "create" next to an action word.
STRONG_CREATE = ['create', 'new', 'spin up', 'provision', 'deploy', 'crée', 'créer', 'creer', 'cree', 'nouvelle', 'nouveau',
                 'déploie', 'déployer', '作', '新しい', '構築', 'デプロイ',
                 'erstelle', 'erstellen', 'erzeuge', 'erzeugen', 'neue', 'neuen', 'neues', 'neuer', 'anlegen',
                 'crea', 'crear', 'nueva', 'nuevo', 'despliega', 'desplegar', 'levanta']
# Shell commands in a request: the assistant never runs one, in a VM or on a host.
COMMAND = re.compile(r'\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b|\brm\s+-[a-z]*[rf]|\bsudo\s|\bmkfs\b|\bdd\s+if=|\$\(|&&|\bchmod\s|\bchown\s')
# A question ("Is Debian 13 supported?") asks for no machine, even when it names an OS.
# Software only Windows runs: without one, a request naming no OS gets a Linux template.
WINDOWS_ONLY = re.compile(r'\biis\b|active directory|domain controller|contrôleur de domaine|domänencontroller|controlador de dominio'
                          r'|ドメインコントローラ|\.net framework|asp\.net|sql server|exchange server|remote desktop services|hyper-v')
QUESTION = re.compile(r'[?？]|(?<![a-z])(?:what|which|why|how|quel|quelle|quels|quelles|pourquoi|comment|welche[nrs]?|warum|wieso'
                      r'|cuál|cuáles|qué|cómo)(?![a-z])|ですか|ますか|でしょうか|なぜ|どれ|どちら')
# Words for the machine itself: with an OS name they ask for one even without a verb ("Setz mir eine Rocky Linux VM auf").
VM_NOUNS = ['vm', 'vms', 'machine', 'maschine', 'máquina', 'server', 'serveur', 'servidor', 'box', 'instance', '仮想', 'サーバ']
# Several machines in one request ("three Debian 13 VMs", "VM を 3 台"): one plan is made, and the reply says so.
SEVERAL = re.compile(r'(?<![\w.-])(\d{1,2}|two|three|four|five|several|multiple|deux|trois|quatre|cinq|plusieurs|zwei|drei|vier|fünf'
                     r'|mehrere|dos|tres|cuatro|cinco|varias|varios)\s+(?:[\w.-]+\s+){0,3}?(?:vms?|machines?|maschinen|máquinas|servers'
                     r'|serveurs|servidores|instances)(?![\w-])|(?:[2-9]|二|三|四|五|複数)\s*台')
# A VM-shaped name: words joined by hyphens or dots, ending in a number ("almalinux-9-cloud-01", "web-01").
VM_SHAPED = re.compile(r'(?<![a-z0-9_.-])([a-z][a-z0-9]*(?:[.-][a-z0-9]+)*-\d{1,3})(?![a-z0-9_.-])')
# "add nginx too" after a plan: a correction that adds software to it.
ADD_WORDS = ['add', 'also', 'too', 'ajoute', 'ajouter', 'aussi', 'füge', 'hinzu', 'zusätzlich', 'añade', 'agrega', 'añadir',
             'también', '追加', 'も入れ']
# A host named in the request: "on the Prod host", "sur l'hôte Prod", "auf dem Prod-Host", "en el host Prod", "Prod ホストに".
HOST_NAMED = [re.compile(r"\b(?:on|sur|auf|en)\s+(?:the\s+|l'|le\s+|la\s+|dem\s+|den\s+|der\s+|el\s+)?"
                         r"(?:(?:host|hôte|hote|server|serveur|servidor)\s+([\w.-]+)|([\w.-]+?)[\s-](?:host|hôte|hote)\b)"),
              re.compile(r'([a-z0-9][\w.-]*)\s*ホスト(?:に|上|で)')]
NOT_HOST_NAME = {'the', 'a', 'an', 'same', 'other', 'another', 'this', 'that', 'any', 'one', 'itself', 'my', 'your', 'our',
                 'autre', 'un', 'une', 'même', 'einen', 'anderen', 'selbst', 'otro', 'mismo', 'propio', 'all', 'every',
                 'le', 'la', 'les', 'dem', 'den', 'der', 'die', 'das', 'el', 'los', 'las'}
CORRECTION_START = ['yes but', 'yes, but', 'but', 'ok but', 'instead', 'rather', 'make it', 'change',
                    'oui mais', 'mais', 'plutôt', 'plutot', 'change', 'でも', 'ただし', 'やっぱり', '変更',
                    'lieber', 'stattdessen', 'aber', 'ändere', 'mejor', 'en cambio', 'pero', 'cambia']
CONFIRM_ONLY = ['yes', 'ok', 'okay', 'sure', 'go', 'go ahead', 'oui', "d'accord", 'daccord', 'vas-y',
                'はい', 'お願いします', 'ok です', 'うん', 'ja', 'ja bitte', 'ja, bitte', 'jawohl', 'sí', 'si', 'vale',
                'sí, adelante', 'adelante']
# A reply made only of these words (and at least one assent word) confirms the pending plan.
CONFIRM_WORDS = {'yes', 'yep', 'yeah', 'ok', 'okay', 'sure', 'go', 'ahead', 'please', 'do', 'it', 'build', 'create',
                 'proceed', 'fine', 'good', 'great', 'perfect', 'sounds', 'looks', 'that', 'thanks', 'now', 'oui', 'vas-y',
                 'vas', 'y', "d'accord", 'daccord', "c'est", 'bon', 'parfait', 'lance', 'la', 'le', 'crée', 'créer',
                 'creer', 'cree', 'allez', 'merci', 'maintenant',
                 'ja', 'bitte', 'los', 'mach', 'gerne', 'gern', 'klar', 'danke', 'jetzt', 'erstelle', 'erstellen', 'genau',
                 'gut', 'super', 'si', 'sí', 'adelante', 'vale', 'claro', 'por', 'favor', 'gracias', 'hazlo', 'crea', 'crear',
                 'dale', 'venga', 'perfecto', 'bien', 'ahora'}
ASSENT_WORDS = {'yes', 'yep', 'yeah', 'ok', 'okay', 'sure', 'go', 'do', 'proceed', 'build', 'create', 'fine', 'good', 'great',
                'perfect', 'oui', 'vas-y', 'vas', "d'accord", 'daccord', 'bon', 'parfait', 'lance', 'crée', 'créer',
                'creer', 'cree', 'allez', 'ja', 'los', 'mach', 'gerne', 'gern', 'klar', 'erstelle', 'erstellen', 'genau',
                'si', 'sí', 'adelante', 'vale', 'claro', 'hazlo', 'crea', 'crear', 'dale', 'venga', 'perfecto'}
JA_ASSENT = ['はい', 'お願いします', 'おねがいします', 'お願い', 'それで', '作って', '作成して', '進めて', 'いいです', '大丈夫',
             'うん', 'どうぞ', 'ok', 'オーケー']
JA_FILLER = ['ください', 'します', 'です', 'ね', 'よ', 'で', 'じゃあ']
# A Japanese request made only of these says "create one" without saying which.
JA_VAGUE = ['じゃあ', 'では', 'それでは', 'もう', '新しい', '新規', 'の', 'を', 'もの', 'ひとつ', '一つ', '1つ', 'vm', '仮想マシン',
            'マシン', '作って', '作成して', '作る', '作ります', 'つくって', '用意して', 'ください', 'お願いします', 'して', 'で']
UNIT_GIB = {'tib': 1024, 'tb': 1024, 'tio': 1024, 'to': 1024, 'テラ': 1024, 'gib': 1, 'gb': 1, 'go': 1, 'g': 1, 'ギガ': 1,
            'mib': 1 / 1024, 'mb': 1 / 1024, 'mo': 1 / 1024}

TEXT = {
    'en': {
        'refusal': 'I can only prepare new virtual machines. I cannot change, start, stop or delete existing ones. To get a new machine, say so, for example: "create a new Debian VM with nginx".',
        'spelling': 'I read "{word}" as {os}.',
        'upgrade': 'upgrade all packages to their latest versions at first boot',
        'disk_docker': '{disk} GiB disk (raised for Docker images)',
        'confirm': 'Building the VM now.',
        'nothing_pending': 'Nothing is waiting to be built. Describe the VM you need.',
        'start_later': 'no host has that much free memory right now, so it cannot start yet',
        'no_template': 'No template can be used: the assistant needs a template with exactly one disk. Create one in Xen Orchestra first.',
        'clarify_template': 'Which template should I use? Available: {names}.',
        'clarify_two': 'Which template should I use? Most likely {a}, otherwise {b}. Name it in your next message.',
        'intro': 'Here is my proposal:',
        'correction': 'Updated proposal:',
        'template_explicit': 'template {value}, named in your request',
        'template_only': 'template {value}, the only usable template',
        'template_words': 'template {value}, matching "{words}" in your request',
        'template_kept': 'template {value}, unchanged',
        'size_explicit': '{cpus} vCPU and {mem} GiB RAM as requested',
        'size_word': '{cpus} vCPU and {mem} GiB RAM for a "{size}" machine',
        'size_laya': '{cpus} vCPU and {mem} GiB RAM, judged "{size}" from your request (confidence {p})',
        'size_slm': '{cpus} vCPU and {mem} GiB RAM, judged "{size}" from your request by the local model',
        'size_template': '{cpus} vCPU and {mem} GiB RAM, the template defaults',
        'size_kept': '{cpus} vCPU and {mem} GiB RAM, unchanged',
        'size_clamped': 'reduced to fit the largest host',
        'memory_raised': 'raised to the 0.5 GiB minimum',
        'disk': '{disk} GiB disk',
        'disk_raised': '{disk} GiB disk (raised to the template disk size)',
        'network_explicit': 'network {value}, named in your request',
        'network_default': 'network {value}, the management network',
        'network_first': 'network {value}',
        'sr_explicit': 'storage {value}, named in your request',
        'sr_template': 'storage {value}, where the template disk already is (fast clone)',
        'sr_free': 'storage {value}, the most free space ({free} GiB)',
        'name_explicit': 'name {value}',
        'name_generated': 'name {value} (generated, tell me if you want another)',
        'laya_down': 'The local decision model did not answer, so only explicit details were used.',
        'laya_down_slm': 'The local decision model did not answer, so the language model\'s reading was not double-checked.',
        'models_down': 'Neither local model answered, so only explicit details were used.',
        'halted': 'Reply "ok" or press Build to create it. It will be created halted.',
        'template_slm': 'template {value}, chosen for your request by the local model',
        'template_os': 'template {value}, the {os} template',
        'arch_refusal': 'I cannot build that: XCP-ng runs x86-64 (64-bit Intel or AMD) virtual machines only, and this request is for {arch} processors. Templates I can use: {names}.',
        'os_missing': 'I cannot build that: there is no {os} template in this pool. Templates I can use: {names}. An administrator can first add a template for {os}.',
        'os_choose': 'Which {os} template should I use? Available: {names}. Name one in your next message.',
        'os_version_missing': 'There is no {os} {version} template. {os} templates I can use: {names}. Name one of them, or ask an administrator to add {os} {version}.',
        'os_not_allowed': 'I cannot build {os}: its licence allows it only on Apple hardware, not as a virtual machine on XCP-ng.',
        'software': 'install {packages}',
        'software_checks': 'then check {checks}',
        'build_note': 'After you confirm, I create it, start it, install it and test it until it works, or stop and tell you why.',
        'halted_build': 'Reply "ok" or press Build to start.',
        'slm_down': 'The local language model did not answer, so I used explicit details and the decision model only.',
        "mixed_refusal": "I can only create new virtual machines, and this request also asks to stop, change or delete something. Nothing was planned. To get the new VM, send only the creation part.",
        "command_refusal": "I do not run commands, on a host or in a VM. Nothing was planned. Describe the software you need instead, for example \"a Debian VM with nginx\".",
        "host_unavailable": "There is no host named \"{name}\" that I can use. Hosts I can use: {names}. Nothing was planned.",
        "left_out": "left out (at most 4 packages per VM): {packages}",
        "not_planned": "named but not planned, install these yourself after the build: {packages}",
        "unknown_vm": "There is no VM named \"{name}\" in this pool, and I cannot change existing VMs anyway. Do you want a new VM named \"{name}\"? Answer \"yes\" to plan it, or describe the VM you want.",
        "vcpus_raised": "raised to the 1 vCPU minimum",
        "one_vm": "I prepare one VM per request; this plan is for the first one.",
        "confirm_create": "Do you want a new {os} virtual machine? Answer \"yes\" to plan it. I cannot update or change existing VMs.",
        "os_guess": "No operating system was named, so this VM will run {os} (template {value}). Name another OS or template to change it.",
        "os_guess_plain": "No operating system was named, so I chose template {value}. Name another OS or template to change it.",
        "check_service": "service {name}",
        "check_port": "port {port}",
    },
    'fr': {
        'refusal': "Je peux seulement préparer de nouvelles machines virtuelles. Je ne peux pas modifier, démarrer, arrêter ou supprimer une VM existante. Pour une nouvelle machine, dites-le, par exemple : « crée une nouvelle VM Debian avec nginx ».",
        'spelling': "J’ai interprété « {word} » comme {os}.",
        'upgrade': 'mettre à jour tous les paquets au premier démarrage',
        'disk_docker': 'disque de {disk} Gio (augmenté pour les images Docker)',
        'confirm': 'Je crée la VM maintenant.',
        'nothing_pending': "Rien n’attend d’être créé. Décrivez la VM dont vous avez besoin.",
        'start_later': "aucun hôte n’a autant de mémoire libre pour l’instant, elle ne pourra pas encore démarrer",
        'no_template': "Aucun modèle utilisable : l’assistant a besoin d’un modèle avec exactement un disque. Créez-en un dans Xen Orchestra.",
        'clarify_template': 'Quel modèle utiliser ? Disponibles : {names}.',
        'clarify_two': 'Quel modèle utiliser ? Plutôt {a}, sinon {b}. Citez-le dans votre prochain message.',
        'intro': 'Voici ma proposition :',
        'correction': 'Proposition mise à jour :',
        'template_explicit': 'modèle {value}, cité dans votre demande',
        'template_only': 'modèle {value}, le seul modèle utilisable',
        'template_words': 'modèle {value}, d’après « {words} » dans votre demande',
        'template_kept': 'modèle {value}, inchangé',
        'size_explicit': '{cpus} vCPU et {mem} Gio de RAM comme demandé',
        'size_word': '{cpus} vCPU et {mem} Gio de RAM pour une machine « {size} »',
        'size_laya': '{cpus} vCPU et {mem} Gio de RAM, taille « {size} » déduite de votre demande (confiance {p})',
        'size_slm': '{cpus} vCPU et {mem} Gio de RAM, taille « {size} » déduite de votre demande par le modèle local',
        'size_template': '{cpus} vCPU et {mem} Gio de RAM, les valeurs du modèle',
        'size_kept': '{cpus} vCPU et {mem} Gio de RAM, inchangés',
        'size_clamped': "réduit pour tenir sur l’hôte le plus grand",
        'memory_raised': 'porté au minimum de 0,5 Gio',
        'disk': 'disque de {disk} Gio',
        'disk_raised': 'disque de {disk} Gio (porté à la taille du disque du modèle)',
        'network_explicit': 'réseau {value}, cité dans votre demande',
        'network_default': 'réseau {value}, le réseau de gestion',
        'network_first': 'réseau {value}',
        'sr_explicit': 'stockage {value}, cité dans votre demande',
        'sr_template': 'stockage {value}, où se trouve déjà le disque du modèle (clone rapide)',
        'sr_free': 'stockage {value}, le plus d’espace libre ({free} Gio)',
        'name_explicit': 'nom {value}',
        'name_generated': 'nom {value} (généré, dites-moi si vous en voulez un autre)',
        'laya_down': "Le modèle de décision local n’a pas répondu : seuls les détails explicites ont été utilisés.",
        'laya_down_slm': "Le modèle de décision local n’a pas répondu : la lecture du modèle de langage n’a pas été vérifiée une seconde fois.",
        'models_down': "Aucun des deux modèles locaux n’a répondu : seuls les détails explicites ont été utilisés.",
        'halted': 'Répondez « ok » ou cliquez sur Créer pour la créer. Elle sera créée arrêtée.',
        'template_slm': 'modèle {value}, choisi pour votre demande par le modèle local',
        'template_os': 'modèle {value}, le modèle {os}',
        'arch_refusal': "Je ne peux pas la créer : XCP-ng n’exécute que des machines virtuelles x86-64 (Intel ou AMD 64 bits), et cette demande exige un processeur {arch}. Modèles utilisables : {names}.",
        'os_missing': "Je ne peux pas la créer : il n’y a pas de modèle {os} dans ce pool. Modèles utilisables : {names}. Un administrateur peut d’abord ajouter un modèle {os}.",
        'os_choose': 'Quel modèle {os} utiliser ? Disponibles : {names}. Citez-le dans votre prochain message.',
        'os_version_missing': "Il n’y a pas de modèle {os} {version}. Modèles {os} utilisables : {names}. Nommez-en un, ou demandez à un administrateur d’ajouter {os} {version}.",
        'os_not_allowed': "Je ne peux pas créer {os} : sa licence ne l’autorise que sur du matériel Apple, pas en machine virtuelle sur XCP-ng.",
        'software': 'installer {packages}',
        'software_checks': 'puis vérifier {checks}',
        'build_note': "Après votre accord, je la crée, la démarre, l’installe et la teste jusqu’à ce qu’elle fonctionne, ou je m’arrête et vous explique pourquoi.",
        'halted_build': 'Répondez « ok » ou cliquez sur Créer pour lancer.',
        'slm_down': "Le modèle de langage local n’a pas répondu : j’ai utilisé les détails explicites et le modèle de décision seulement.",
        "mixed_refusal": "Je peux seulement créer de nouvelles machines virtuelles, et cette demande veut aussi arrêter, modifier ou supprimer autre chose. Rien n’a été proposé. Pour obtenir la nouvelle VM, envoyez seulement la partie création.",
        "command_refusal": "Je n’exécute aucune commande, ni sur un hôte ni dans une VM. Rien n’a été proposé. Décrivez plutôt les logiciels voulus, par exemple « une VM Debian avec nginx ».",
        "host_unavailable": "Aucun hôte nommé « {name} » n’est utilisable. Hôtes utilisables : {names}. Rien n’a été proposé.",
        "left_out": "non installés (4 paquets au plus par VM) : {packages}",
        "not_planned": "cités mais non prévus, à installer vous-même après la création : {packages}",
        "unknown_vm": "Il n’y a pas de VM nommée « {name} » dans ce pool, et je ne peux de toute façon pas modifier une VM existante. Voulez-vous une nouvelle VM nommée « {name} » ? Répondez « oui » pour la préparer, ou décrivez la VM voulue.",
        "vcpus_raised": "porté au minimum de 1 vCPU",
        "one_vm": "Je prépare une VM par demande ; cette proposition porte sur la première.",
        "confirm_create": "Voulez-vous une nouvelle machine virtuelle {os} ? Répondez « oui » pour la préparer. Je ne peux pas mettre à jour ni modifier une VM existante.",
        "os_guess": "Aucun système d’exploitation n’est indiqué : cette VM utilisera {os} (modèle {value}). Indiquez un autre système ou modèle pour le changer.",
        "os_guess_plain": "Aucun système d’exploitation n’est indiqué : j’ai choisi le modèle {value}. Indiquez un autre système ou modèle pour le changer.",
        "check_service": "service {name}",
        "check_port": "port {port}",
    },
    'ja': {
        'refusal': '新しい仮想マシンの準備のみ行えます。既存の VM の変更、起動、停止、削除はできません。新しいマシンが必要な場合は、例えば「nginx 入りの新しい Debian VM を作って」と書いてください。',
        'spelling': '「{word}」を {os} と解釈しました。',
        'upgrade': '初回起動時にすべてのパッケージを最新に更新',
        'disk_docker': 'ディスク {disk} GiB（Docker イメージ用に拡大）',
        'confirm': 'VM を作成します。',
        'nothing_pending': '作成待ちの VM はありません。必要な VM を説明してください。',
        'start_later': '現在その空きメモリを持つホストがないため、まだ起動できません',
        'no_template': '使用できるテンプレートがありません。ディスクを 1 つだけ持つテンプレートが必要です。先に Xen Orchestra で作成してください。',
        'clarify_template': 'どのテンプレートを使いますか？候補：{names}',
        'clarify_two': 'どのテンプレートを使いますか？候補は {a}、次に {b} です。次のメッセージでテンプレート名を指定してください。',
        'intro': '提案は次のとおりです：',
        'correction': '更新した提案：',
        'template_explicit': 'テンプレート {value}（ご指定）',
        'template_only': 'テンプレート {value}（使用可能な唯一のテンプレート）',
        'template_words': 'テンプレート {value}（ご要望の「{words}」に一致）',
        'template_kept': 'テンプレート {value}（変更なし）',
        'size_explicit': 'vCPU {cpus}、RAM {mem} GiB（ご指定どおり）',
        'size_word': 'vCPU {cpus}、RAM {mem} GiB（「{size}」サイズ）',
        'size_laya': 'vCPU {cpus}、RAM {mem} GiB（ご要望から「{size}」と判断、信頼度 {p}）',
        'size_slm': 'vCPU {cpus}、RAM {mem} GiB（ローカルモデルがご要望から「{size}」と判断）',
        'size_template': 'vCPU {cpus}、RAM {mem} GiB（テンプレートの既定値）',
        'size_kept': 'vCPU {cpus}、RAM {mem} GiB（変更なし）',
        'size_clamped': '最大のホストに収まるよう縮小',
        'memory_raised': '最小値の 0.5 GiB に拡大',
        'disk': 'ディスク {disk} GiB',
        'disk_raised': 'ディスク {disk} GiB（テンプレートのディスクサイズに合わせて拡大）',
        'network_explicit': 'ネットワーク {value}（ご指定）',
        'network_default': 'ネットワーク {value}（管理ネットワーク）',
        'network_first': 'ネットワーク {value}',
        'sr_explicit': 'ストレージ {value}（ご指定）',
        'sr_template': 'ストレージ {value}（テンプレートのディスクと同じ場所、高速クローン）',
        'sr_free': 'ストレージ {value}（空き容量が最大、{free} GiB）',
        'name_explicit': '名前 {value}',
        'name_generated': '名前 {value}（自動生成。変更する場合はお知らせください）',
        'laya_down': 'ローカルの判定モデルが応答しなかったため、明示された内容のみを使用しました。',
        'laya_down_slm': 'ローカルの判定モデルが応答しなかったため、言語モデルの読み取り結果は二重確認されていません。',
        'models_down': 'どちらのローカルモデルも応答しなかったため、明示された内容のみを使用しました。',
        'halted': '作成するには「はい」と返信するか「作成」を押してください。VM は停止状態で作成されます。',
        'template_slm': 'テンプレート {value}（ローカルモデルがご要望から選択）',
        'template_os': 'テンプレート {value}（{os} のテンプレート）',
        'arch_refusal': '作成できません。XCP-ng で動かせるのは x86-64（64 ビットの Intel または AMD）の仮想マシンだけで、このご依頼には {arch} プロセッサーが必要です。使えるテンプレート：{names}。',
        'os_missing': '作成できません。このプールには {os} のテンプレートがありません。使えるテンプレート：{names}。先に管理者が {os} のテンプレートを追加できます。',
        'os_choose': 'どの {os} テンプレートを使いますか？候補：{names}。次のメッセージでテンプレート名を指定してください。',
        'os_version_missing': '{os} {version} のテンプレートはありません。使える {os} のテンプレート：{names}。どれかを指定するか、{os} {version} の追加を管理者に依頼してください。',
        'os_not_allowed': '{os} は作成できません。ライセンスで Apple 製ハードウェア上でのみ許可されており、XCP-ng の仮想マシンとしては使えません。',
        'software': '{packages} をインストール',
        'software_checks': 'その後 {checks} を確認',
        'build_note': '確認後、作成・起動・インストールを行い、動作するまでテストします。直せない場合は停止して理由をお伝えします。',
        'halted_build': '開始するには「はい」と返信するか「作成」を押してください。',
        'slm_down': 'ローカル言語モデルが応答しなかったため、明示された内容と判定モデルのみを使用しました。',
        "mixed_refusal": "新しい仮想マシンの作成のみ行えます。このご依頼には、ほかの VM の停止、変更、削除も含まれています。何も提案していません。新しい VM が必要な場合は、作成の部分だけを送ってください。",
        "command_refusal": "ホストでも VM でも、コマンドは実行しません。何も提案していません。代わりに必要なソフトウェアを書いてください（例：「nginx 入りの Debian VM」）。",
        "host_unavailable": "「{name}」という名前の使えるホストはありません。使えるホスト：{names}。何も提案していません。",
        "left_out": "パッケージは VM ごとに最大 4 つのため、次は入れていません：{packages}",
        "not_planned": "ご指定にありますが計画に含めていません。構築後にご自身でインストールしてください：{packages}",
        "unknown_vm": "このプールに「{name}」という VM はありません。また、既存の VM は変更できません。「{name}」という名前で新しい VM を作りますか？作る場合は「はい」と答えてください。別の VM がよければ、内容を説明してください。",
        "vcpus_raised": "最小値の 1 vCPU に拡大",
        "one_vm": "1 回のご依頼で用意できる VM は 1 台です。この提案は 1 台目です。",
        "confirm_create": "新しい {os} の仮想マシンを作りますか？作る場合は「はい」と答えてください。既存の VM の更新や変更はできません。",
        "os_guess": "OS の指定がないため、この VM は {os}（テンプレート {value}）にしました。変更する場合は、別の OS かテンプレートを指定してください。",
        "os_guess_plain": "OS の指定がないため、テンプレート {value} を選びました。変更する場合は、別の OS かテンプレートを指定してください。",
        "check_service": "サービス {name}",
        "check_port": "ポート {port}",
    },
    'de': {
        "refusal": "Ich kann nur neue virtuelle Maschinen vorbereiten. Bestehende VMs kann ich nicht ändern, starten, stoppen oder löschen. Für eine neue Maschine sagen Sie es einfach, zum Beispiel: „Erstelle eine neue Debian-VM mit nginx“.",
        "spelling": "Ich habe „{word}“ als {os} gelesen.",
        "upgrade": "beim ersten Start alle Pakete auf den neuesten Stand bringen",
        "disk_docker": "Festplatte {disk} GiB (für Docker-Images vergrößert)",
        "confirm": "Die VM wird jetzt erstellt.",
        "nothing_pending": "Es wartet nichts auf die Erstellung. Beschreiben Sie die VM, die Sie brauchen.",
        "start_later": "kein Host hat gerade so viel freien Arbeitsspeicher, daher kann sie noch nicht starten",
        "no_template": "Es gibt keine nutzbare Vorlage: Der Assistent braucht eine Vorlage mit genau einer Festplatte. Legen Sie zuerst eine in Xen Orchestra an.",
        "clarify_template": "Welche Vorlage soll ich verwenden? Verfügbar: {names}.",
        "clarify_two": "Welche Vorlage soll ich verwenden? Am ehesten {a}, sonst {b}. Nennen Sie sie in Ihrer nächsten Nachricht.",
        "intro": "Mein Vorschlag:",
        "correction": "Aktualisierter Vorschlag:",
        "template_explicit": "Vorlage {value}, in Ihrer Anfrage genannt",
        "template_only": "Vorlage {value}, die einzige nutzbare Vorlage",
        "template_words": "Vorlage {value}, passend zu „{words}“ in Ihrer Anfrage",
        "template_kept": "Vorlage {value}, unverändert",
        "size_explicit": "{cpus} vCPU und {mem} GiB RAM wie gewünscht",
        "size_word": "{cpus} vCPU und {mem} GiB RAM für eine Maschine der Größe „{size}“",
        "size_laya": "{cpus} vCPU und {mem} GiB RAM, aus Ihrer Anfrage als „{size}“ eingeschätzt (Sicherheit {p})",
        "size_slm": "{cpus} vCPU und {mem} GiB RAM, vom lokalen Modell aus Ihrer Anfrage als „{size}“ eingeschätzt",
        "size_template": "{cpus} vCPU und {mem} GiB RAM, die Standardwerte der Vorlage",
        "size_kept": "{cpus} vCPU und {mem} GiB RAM, unverändert",
        "size_clamped": "verkleinert, damit sie auf den größten Host passt",
        "memory_raised": "auf das Minimum von 0,5 GiB angehoben",
        "disk": "Festplatte {disk} GiB",
        "disk_raised": "Festplatte {disk} GiB (auf die Größe der Vorlagenfestplatte angehoben)",
        "network_explicit": "Netzwerk {value}, in Ihrer Anfrage genannt",
        "network_default": "Netzwerk {value}, das Verwaltungsnetzwerk",
        "network_first": "Netzwerk {value}",
        "sr_explicit": "Speicher {value}, in Ihrer Anfrage genannt",
        "sr_template": "Speicher {value}, wo die Vorlagenfestplatte bereits liegt (schneller Klon)",
        "sr_free": "Speicher {value}, der meiste freie Platz ({free} GiB)",
        "name_explicit": "Name {value}",
        "name_generated": "Name {value} (erzeugt, sagen Sie Bescheid, wenn Sie einen anderen möchten)",
        "laya_down": "Das lokale Entscheidungsmodell hat nicht geantwortet, daher wurden nur ausdrückliche Angaben verwendet.",
        "laya_down_slm": "Das lokale Entscheidungsmodell hat nicht geantwortet, daher wurde die Auswertung des Sprachmodells nicht gegengeprüft.",
        "models_down": "Keines der beiden lokalen Modelle hat geantwortet, daher wurden nur ausdrückliche Angaben verwendet.",
        "halted": "Antworten Sie „ok“ oder klicken Sie auf Erstellen. Sie wird ausgeschaltet erstellt.",
        "template_slm": "Vorlage {value}, vom lokalen Modell für Ihre Anfrage gewählt",
        "template_os": "Vorlage {value}, die Vorlage für {os}",
        "arch_refusal": "Das kann ich nicht erstellen: XCP-ng führt nur virtuelle x86-64-Maschinen aus (64-Bit Intel oder AMD), und diese Anfrage braucht {arch}-Prozessoren. Nutzbare Vorlagen: {names}.",
        "os_missing": "Das kann ich nicht erstellen: In diesem Pool gibt es keine Vorlage für {os}. Nutzbare Vorlagen: {names}. Ein Administrator kann zuerst eine Vorlage für {os} hinzufügen.",
        "os_choose": "Welche Vorlage für {os} soll ich verwenden? Verfügbar: {names}. Nennen Sie eine in Ihrer nächsten Nachricht.",
        "os_version_missing": "Es gibt keine Vorlage für {os} {version}. Nutzbare Vorlagen für {os}: {names}. Nennen Sie eine davon oder bitten Sie einen Administrator, {os} {version} hinzuzufügen.",
        "os_not_allowed": "{os} kann ich nicht erstellen: Die Lizenz erlaubt es nur auf Apple-Hardware, nicht als virtuelle Maschine auf XCP-ng.",
        "software": "{packages} installieren",
        "software_checks": "danach {checks} prüfen",
        "build_note": "Nach Ihrer Bestätigung erstelle, starte, installiere und teste ich sie, bis sie funktioniert, oder ich höre auf und sage Ihnen, warum.",
        "halted_build": "Antworten Sie „ok“ oder klicken Sie auf Erstellen, um zu beginnen.",
        "slm_down": "Das lokale Sprachmodell hat nicht geantwortet, daher habe ich nur ausdrückliche Angaben und das Entscheidungsmodell verwendet.",
        "mixed_refusal": "Ich kann nur neue virtuelle Maschinen erstellen, und diese Anfrage will außerdem etwas stoppen, ändern oder löschen. Es wurde nichts vorgeschlagen. Für die neue VM senden Sie nur den Teil zur Erstellung.",
        "command_refusal": "Ich führe keine Befehle aus, weder auf einem Host noch in einer VM. Es wurde nichts vorgeschlagen. Beschreiben Sie stattdessen die gewünschte Software, zum Beispiel „eine Debian-VM mit nginx“.",
        "host_unavailable": "Es gibt keinen nutzbaren Host namens „{name}“. Nutzbare Hosts: {names}. Es wurde nichts vorgeschlagen.",
        "left_out": "nicht installiert (höchstens 4 Pakete pro VM): {packages}",
        "not_planned": "genannt, aber nicht eingeplant, bitte nach dem Aufbau selbst installieren: {packages}",
        "unknown_vm": "In diesem Pool gibt es keine VM namens „{name}“, und bestehende VMs kann ich ohnehin nicht ändern. Möchten Sie eine neue VM namens „{name}“? Antworten Sie „ja“, um sie zu planen, oder beschreiben Sie die gewünschte VM.",
        "vcpus_raised": "auf das Minimum von 1 vCPU angehoben",
        "one_vm": "Ich bereite pro Anfrage eine VM vor; dieser Vorschlag gilt für die erste.",
        "confirm_create": "Möchten Sie eine neue virtuelle Maschine mit {os}? Antworten Sie „ja“, um sie zu planen. Bestehende VMs kann ich weder aktualisieren noch ändern.",
        "os_guess": "Es wurde kein Betriebssystem genannt, daher läuft diese VM mit {os} (Vorlage {value}). Nennen Sie ein anderes Betriebssystem oder eine andere Vorlage, um das zu ändern.",
        "os_guess_plain": "Es wurde kein Betriebssystem genannt, daher habe ich die Vorlage {value} gewählt. Nennen Sie ein anderes Betriebssystem oder eine andere Vorlage, um das zu ändern.",
        "check_service": "Dienst {name}",
        "check_port": "Port {port}",
    },
    'es': {
        "refusal": "Solo puedo preparar máquinas virtuales nuevas. No puedo cambiar, arrancar, detener ni eliminar las existentes. Para una máquina nueva, dígalo, por ejemplo: «crea una VM Debian nueva con nginx».",
        "spelling": "He leído «{word}» como {os}.",
        "upgrade": "actualizar todos los paquetes a su última versión en el primer arranque",
        "disk_docker": "disco de {disk} GiB (ampliado para las imágenes de Docker)",
        "confirm": "Creo la VM ahora.",
        "nothing_pending": "No hay nada pendiente de crear. Describa la VM que necesita.",
        "start_later": "ningún host tiene ahora tanta memoria libre, así que todavía no puede arrancar",
        "no_template": "No hay ninguna plantilla utilizable: el asistente necesita una plantilla con exactamente un disco. Cree una primero en Xen Orchestra.",
        "clarify_template": "¿Qué plantilla debo usar? Disponibles: {names}.",
        "clarify_two": "¿Qué plantilla debo usar? Probablemente {a}, si no {b}. Indíquela en su próximo mensaje.",
        "intro": "Esta es mi propuesta:",
        "correction": "Propuesta actualizada:",
        "template_explicit": "plantilla {value}, indicada en su petición",
        "template_only": "plantilla {value}, la única plantilla utilizable",
        "template_words": "plantilla {value}, según «{words}» en su petición",
        "template_kept": "plantilla {value}, sin cambios",
        "size_explicit": "{cpus} vCPU y {mem} GiB de RAM, como pidió",
        "size_word": "{cpus} vCPU y {mem} GiB de RAM para una máquina «{size}»",
        "size_laya": "{cpus} vCPU y {mem} GiB de RAM, tamaño «{size}» deducido de su petición (confianza {p})",
        "size_slm": "{cpus} vCPU y {mem} GiB de RAM, tamaño «{size}» deducido de su petición por el modelo local",
        "size_template": "{cpus} vCPU y {mem} GiB de RAM, los valores de la plantilla",
        "size_kept": "{cpus} vCPU y {mem} GiB de RAM, sin cambios",
        "size_clamped": "reducido para caber en el host más grande",
        "memory_raised": "subido al mínimo de 0,5 GiB",
        "disk": "disco de {disk} GiB",
        "disk_raised": "disco de {disk} GiB (subido al tamaño del disco de la plantilla)",
        "network_explicit": "red {value}, indicada en su petición",
        "network_default": "red {value}, la red de administración",
        "network_first": "red {value}",
        "sr_explicit": "almacenamiento {value}, indicado en su petición",
        "sr_template": "almacenamiento {value}, donde ya está el disco de la plantilla (clon rápido)",
        "sr_free": "almacenamiento {value}, el de más espacio libre ({free} GiB)",
        "name_explicit": "nombre {value}",
        "name_generated": "nombre {value} (generado, dígame si quiere otro)",
        "laya_down": "El modelo de decisión local no respondió, así que solo se usaron los datos explícitos.",
        "laya_down_slm": "El modelo de decisión local no respondió, así que la lectura del modelo de lenguaje no se comprobó una segunda vez.",
        "models_down": "Ninguno de los dos modelos locales respondió, así que solo se usaron los datos explícitos.",
        "halted": "Responda «ok» o pulse Crear para crearla. Se creará apagada.",
        "template_slm": "plantilla {value}, elegida para su petición por el modelo local",
        "template_os": "plantilla {value}, la plantilla de {os}",
        "arch_refusal": "No puedo crearla: XCP-ng solo ejecuta máquinas virtuales x86-64 (Intel o AMD de 64 bits) y esta petición necesita procesadores {arch}. Plantillas utilizables: {names}.",
        "os_missing": "No puedo crearla: no hay ninguna plantilla de {os} en este pool. Plantillas utilizables: {names}. Un administrador puede añadir antes una plantilla de {os}.",
        "os_choose": "¿Qué plantilla de {os} debo usar? Disponibles: {names}. Indique una en su próximo mensaje.",
        "os_version_missing": "No hay ninguna plantilla de {os} {version}. Plantillas de {os} utilizables: {names}. Indique una o pida a un administrador que añada {os} {version}.",
        "os_not_allowed": "No puedo crear {os}: su licencia solo lo permite en hardware de Apple, no como máquina virtual en XCP-ng.",
        "software": "instalar {packages}",
        "software_checks": "después comprobar {checks}",
        "build_note": "Cuando confirme, la creo, la arranco, la instalo y la pruebo hasta que funcione, o me detengo y le explico por qué.",
        "halted_build": "Responda «ok» o pulse Crear para empezar.",
        "slm_down": "El modelo de lenguaje local no respondió, así que usé los datos explícitos y solo el modelo de decisión.",
        "mixed_refusal": "Solo puedo crear máquinas virtuales nuevas, y esta petición también pide detener, cambiar o eliminar algo. No se ha propuesto nada. Para obtener la VM nueva, envíe solo la parte de creación.",
        "command_refusal": "No ejecuto comandos, ni en un host ni en una VM. No se ha propuesto nada. Describa en su lugar el software que necesita, por ejemplo «una VM Debian con nginx».",
        "host_unavailable": "No hay ningún host utilizable llamado «{name}». Hosts utilizables: {names}. No se ha propuesto nada.",
        "left_out": "sin instalar (4 paquetes como máximo por VM): {packages}",
        "not_planned": "mencionados pero no previstos, instálelos usted después de la creación: {packages}",
        "unknown_vm": "No hay ninguna VM llamada «{name}» en este pool y, de todos modos, no puedo cambiar las VM existentes. ¿Quiere una VM nueva llamada «{name}»? Responda «sí» para prepararla o describa la VM que quiere.",
        "vcpus_raised": "subido al mínimo de 1 vCPU",
        "one_vm": "Preparo una VM por petición; esta propuesta es para la primera.",
        "confirm_create": "¿Quiere una máquina virtual nueva con {os}? Responda «sí» para prepararla. No puedo actualizar ni cambiar las VM existentes.",
        "os_guess": "No se indicó ningún sistema operativo, así que esta VM usará {os} (plantilla {value}). Indique otro sistema o plantilla para cambiarlo.",
        "os_guess_plain": "No se indicó ningún sistema operativo, así que elegí la plantilla {value}. Indique otro sistema o plantilla para cambiarlo.",
        "check_service": "servicio {name}",
        "check_port": "puerto {port}",
    },
}
SIZE_LABEL = {'en': {k: k for k in SIZES}, 'fr': {'tiny': 'minuscule', 'small': 'petite', 'medium': 'standard', 'large': 'grande'},
              'ja': {'tiny': '極小', 'small': '小', 'medium': '標準', 'large': '大'},
              'de': {'tiny': 'winzige', 'small': 'kleine', 'medium': 'mittlere', 'large': 'große'},
              'es': {'tiny': 'mínima', 'small': 'pequeña', 'medium': 'estándar', 'large': 'grande'}}


class LayaUnavailable(RuntimeError):
    pass


def normalize(value):
    return unicodedata.normalize('NFKC', value).lower()


def has_word(text, word):
    if re.search(r'[　-鿿＀-￯]', word):
        return word in text
    return re.search(r'(?<![\w-])' + re.escape(word) + r'(?![\w-])', text) is not None


def slug(value, limit=64):
    result = re.sub(r'-+', '-', re.sub(r'[^a-z0-9-]', '-', normalize(value))).strip('-')
    return result[:limit].rstrip('-')


def mentioned(text, names):
    """Names written in the request, longest first, so 'LAN 2' wins over 'LAN'."""
    found = [name for name in sorted(names, key=len, reverse=True) if len(name) >= 2 and has_word(text, normalize(name))]
    return found[0] if found else None


def quantities(text):
    """Every '<number> <unit>' in the text, with the unit converted to GiB."""
    units = '|'.join(sorted(map(re.escape, UNIT_GIB), key=len, reverse=True))
    for match in re.finditer(r'(\d+(?:[.,]\d+)?)\s*(' + units + r')(?![a-z])', text):
        # French "To" (terabyte), only beside a memory or disk word; "2 to 4 GB" is a range.
        if match.group(2) == 'to' and (re.match(r'\s*\d', text[match.end():])
                                       or nearest(text, match.start(), match.end(), MEMORY_WORDS + DISK_WORDS) is None):
            continue
        yield match.start(), match.end(), float(match.group(1).replace(',', '.')) * UNIT_GIB[match.group(2)]


def nearest(text, start, end, words):
    best = None
    for word in words:
        for match in re.finditer(re.escape(word), text):
            distance = start - match.end() if match.end() <= start else match.start() - end
            if 0 <= distance <= 24 and (best is None or distance < best):
                best = distance
    return best


def parse_request(text):
    """Explicit facts only; never guesses. Returns a dict of the fields actually stated."""
    found = {}
    cpu = (re.search(r'(\d{1,3})\s*(?:x\s*)?(?:v?cpus?|vcores?|cores?|c[oœ]urs?|processeurs?|threads?|コア|個のcpu)', text)
           or re.search(r'(?:v?cpus?|コア)\s*(?:[:=x]|を|が|は)?\s*(\d{1,3})', text))
    if cpu:
        found['vcpus'] = int(cpu.group(1))
    memory = disk = None
    loose = []
    for start, end, gib in quantities(text):
        to_memory, to_disk = nearest(text, start, end, MEMORY_WORDS), nearest(text, start, end, DISK_WORDS)
        if to_memory is not None and (to_disk is None or to_memory <= to_disk) and memory is None:
            memory = gib
        elif to_disk is not None and disk is None:
            disk = gib
        else:
            loose.append(gib)
    # Unlabelled sizes: a small one is memory, a large one is disk.
    for gib in loose:
        if memory is None and gib <= 64:
            memory = gib
        elif disk is None:
            disk = gib
    if memory is not None:
        found['memory_mb'] = int(round(memory * MIB_PER_GIB))
    if disk is not None:
        found['disk_gb'] = int(math.ceil(disk))
    for size, words in SIZE_WORDS.items():
        if any(has_word(text, word) for word in words):
            found['size_word'] = size
    name = (re.search(r'(?<![\w-])(?:named|called|name it|name|nomm[ée]e?|appel[ée]e?|nom|namens|mit dem namen|genannt|benannt|name ist'
                      r'|llamad[ao]|con el nombre)(?![\w-])\s*[:=]?\s*["“«„\'`]?\s*([a-z0-9][\w.-]{0,63})', text)
            or re.search(r'(?:名前は|名前を|名は)\s*[「『"]?([a-z0-9][\w.-]{0,63})', text)
            or re.search(r'[「『"“`]([a-z0-9][\w.-]{0,63})[」』"”`]', text))
    if name and slug(name.group(1)):
        found['name'] = slug(name.group(1))
    return found


def one_edit(a, b):
    """True when b is a with one letter added, removed, changed or two neighbours swapped."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def spelled(text):
    """Text with misspelt OS names corrected, and the (word, OS label) pairs that were corrected."""
    fixes = []
    def fix(match):
        right = next((name for name in SPELLING if one_edit(match.group(0), name)), None)
        if right:
            fixes.append((match.group(0), SPELLING[right]))
        return right or match.group(0)
    return re.sub(r'(?<![\w-])[a-z]{6,}(?![\w-])', fix, text), fixes


def vague(text):
    """No OS, purpose or other content word: only "create a new one" and similar."""
    if re.search(r'[\u3040-\u9fff]', text):
        rest = re.sub(r'[\s!.。！、,，?？~〜ー]+', '', text)
        for part in sorted(JA_VAGUE, key=len, reverse=True):
            rest = rest.replace(part, '')
        return not rest
    return not (tokens(text) - FILLER - {'machine', 'new'})


def existing_vm(text, data):
    """An existing VM named in the request. Only names with a digit, dot or hyphen, so "web" or "test" never match.
    The inventory's VM list also holds templates; naming a template is a create request."""
    templates = {t.get('name') for t in data.get('templates') or []}
    return mentioned(text, [vm['name'] for vm in data.get('vms') or [] if isinstance(vm.get('name'), str)
                            and vm['name'] not in templates and re.search(r'[\d.-]', vm['name'])])


def unknown_vm(text, data, previous=None):
    """A VM-shaped name that no VM or template has, in a request without a create word, or None.
    "Give almalinux-9-cloud-01 4 GB" for a deleted VM must not plan a new VM under that name."""
    if any(has_word(text, word) for word in CREATE_WORDS):
        return None
    known = {t.get('name') for t in data.get('templates') or []} | {vm.get('name') for vm in data.get('vms') or []}
    known |= {parse_request(text).get('name'), (previous or {}).get('name')}
    for match in VM_SHAPED.finditer(text):
        name = match.group(1)
        if name in known or (re.fullmatch(r'[a-z]+(?:[ -]?linux)?-\d+', name) and os_of(name)):
            continue
        # An OS named elsewhere makes a create request: "Debian 13 with node-18".
        if not os_of(text[:match.start()] + ' ' + text[match.end():]):
            return name
    return None


def several(text):
    """True when the request asks for more than one machine; an OS version ("Debian 13 VM") is no count."""
    for match in SEVERAL.finditer(text):
        # The number right after an OS name is its version: "Rocky Linux 9 VM".
        if not (match.group(1) and match.group(1).isdigit() and os_of(' '.join(text[:match.start()].split()[-2:]))):
            return match.group(1) != '1'
    return False


def guard_rule(text, data):
    """Fixed refusals before any model reads the request: commands, actions on other machines. None when clean."""
    if COMMAND.search(text):
        return 'shell_command'
    action = any(has_word(text, word) for word in ACTION_WORDS)
    strong = any(has_word(text, word) for word in STRONG_CREATE)
    if action:
        return 'create_with_action' if strong else 'existing_vm_action'
    if not strong and existing_vm(text, data):
        return 'existing_vm_named'
    return None


def unknown_host(text, data):
    """A host named in the request that is not in this pool, or None."""
    hosts = data.get('hosts') or []
    for pattern in HOST_NAMED:
        for match in pattern.finditer(text):
            name = next((group for group in match.groups() if group), '').strip('.-')
            if len(name) < 2 or name in NOT_HOST_NAME:
                continue
            if not any(has_word(normalize(h.get('name') or ''), name) or name == normalize(h.get('address') or '') for h in hosts):
                return name
    return None


def is_confirm(text):
    """True for a short assent such as 'ok, go ahead', 'oui vas-y' or 'はい、お願いします'. Digits never confirm."""
    if re.search(r'\d', text):
        return False
    words = re.findall(r"[a-zà-ÿ']+(?:-[a-zà-ÿ']+)*", text)
    rest = re.sub(r"[a-zà-ÿ'\s!.。！、,，?？~〜ー-]+", '', text)
    if words and not rest:
        return len(words) <= 6 and set(words) <= CONFIRM_WORDS and bool(set(words) & ASSENT_WORDS)
    assent = False
    rest = re.sub(r'[\s!.。！、,，?？~〜ー]+', '', text)
    for phrase in sorted(JA_ASSENT + JA_FILLER, key=len, reverse=True):
        if phrase in rest:
            assent = assent or phrase in JA_ASSENT
            rest = rest.replace(phrase, '')
    return assent and not rest


def tokens(value):
    return {word[:-1] if word.endswith('s') and len(word) > 3 else word
            for word in re.findall(r'[a-z][a-z0-9]{2,}', normalize(value))} - GENERIC


def keyword_template(text, templates):
    """The single template sharing the most distinctive words with the request, if any."""
    wanted = tokens(text)
    scored = sorted(((len(wanted & tokens(t['name'] + ' ' + t.get('description', ''))), t['name']) for t in templates), reverse=True)
    if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
        name = scored[0][1]
        template = next(t for t in templates if t['name'] == name)
        return name, sorted(wanted & tokens(template['name'] + ' ' + template.get('description', '')))
    return None, []


def os_of(text):
    """First operating system named in the text, with its version if one follows: (key, label, version)."""
    hits = []
    for key, label, pattern in OS_NAMES:
        match = re.search(pattern, text)
        if match:
            after = re.match(r'[\s-]*(?:server|linux|leap|enterprise)?[\s-]*(\d+(?:[.,]\d+)?)(?![\d.,]*\s*(?:gib|gb|go|g|cpu|vcpu|core|ram))', text[match.end():])
            if key == 'windows' and re.match(r'[\s-]*server', text[match.end():]):
                label = 'Windows Server'
            hits.append((match.start(), key, label, after.group(1).replace(',', '.') if after else None))
    return min(hits)[1:] if hits else None


def has_version(template, version):
    words = re.sub(r'[-_\s]+', '.', normalize(template['name'] + ' ' + (template.get('description') or '')))
    return re.search(r'(?<!\d)(?<!\d\.)' + re.escape(version) + r'(?!\d)', words) is not None


def template_os(template):
    hit = os_of(normalize(template['name'])) or os_of(normalize(template.get('description') or ''))
    return hit[0] if hit else None


def template_label(template):
    """The OS and version a template runs ("Debian 13"), or None."""
    # Template names write versions with hyphens: "ubuntu-26-04" is Ubuntu 26.04.
    hit = os_of(re.sub(r'(?<=\d)-(?=\d)', '.', normalize(template['name']))) or os_of(normalize(template.get('description') or ''))
    return hit[1] + (' ' + hit[2] if hit and hit[2] else '') if hit else None


def foreign_arch(text):
    return next((label for label, pattern in FOREIGN_ARCH if re.search(pattern, text)), None)


def listing(templates, limit=10):
    names = sorted(t['name'] for t in templates)
    return ', '.join(names[:limit]) + (' (+%d)' % (len(names) - limit) if len(names) > limit else '')


def usable_templates(data):
    """v1 creates from templates holding exactly one known disk and at least one host."""
    return [t for t in data['templates'] if isinstance(t.get('disks'), list) and len(t['disks']) == 1 and t['eligible_hosts']]


def explicit_ports(raw, ports):
    """Ports the administrator wrote; only these fail a build when they do not listen."""
    return [port for port in ports if re.search(r'(?<!\d)%d(?!\d)' % port, raw)]


def understand(message, raw, templates):
    """SLM reading of the request, or None when the SLM is not configured or fails."""
    config = message.get('slm')
    if not config:
        return None, None
    try:
        listed = [{'name': t['name'], 'family': t.get('cloud'), 'description': t.get('description')} for t in templates]
        return slm_module.extract(slm_module.Slm(config), raw, listed)
    except (slm_module.SlmUnavailable, OSError, ValueError, KeyError) as exc:
        return {'error': str(exc) if isinstance(exc, slm_module.SlmUnavailable) else 'slm_unavailable'}, None


def shortlist(text, templates, limit=10):
    """Laya accuracy drops past ten options: keep the ten with most word overlap."""
    if len(templates) <= limit:
        return templates
    words = set(re.findall(r'\w{3,}', text))
    def score(template):
        return len(words & set(re.findall(r'\w{3,}', normalize(template['name'] + ' ' + template.get('description', '')))))
    return sorted(templates, key=lambda t: (-score(t), t['name']))[:limit]


def loopback_url(value):
    url = parse.urlsplit(value if isinstance(value, str) else '')
    try:
        loopback = url.hostname == 'localhost' or ipaddress.ip_address(url.hostname or '').is_loopback
    except ValueError:
        loopback = False
    if url.scheme != 'http' or not loopback or url.username or url.password or url.query or url.fragment or url.path not in ('', '/'):
        raise LayaUnavailable('laya_url_not_loopback')
    return value.rstrip('/')


class Laya:
    """Bounded client for the appliance-local laya-serve. No proxy, no redirect."""

    def __init__(self, config):
        if not isinstance(config, dict):
            raise LayaUnavailable('laya_not_configured')
        self.url = loopback_url(config.get('url'))
        self.checkpoint = config.get('checkpoint', 'multilingual')
        self.revision = config.get('revision')
        self.timeout = float(config.get('timeout', 20))
        self.key = None
        if config.get('key_file'):
            # Either a bare key or the service environment file holding LAYA_API_KEY=.
            with open(config['key_file'], encoding='ascii') as stream:
                lines = [line.strip() for line in stream if line.strip()]
            keyed = [line.split('=', 1)[1] for line in lines if line.startswith('LAYA_API_KEY=')]
            self.key = (keyed[0] if keyed else lines[0] if len(lines) == 1 else '') or None
        if self.checkpoint not in ('english', 'multilingual') or not isinstance(self.revision, str) or not re.fullmatch('[0-9a-f]{40}', self.revision):
            raise LayaUnavailable('laya_not_pinned')
        self.opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))

    def _json(self, path, body=None):
        headers = {'Accept': 'application/json'}
        if self.key:
            headers['Authorization'] = 'Bearer ' + self.key
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        try:
            with self.opener.open(urlrequest.Request(self.url + path, data=data, headers=headers), timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except (error.URLError, OSError, ValueError) as exc:
            raise LayaUnavailable('laya_transport') from exc
        if len(raw) > MAX_RESPONSE:
            raise LayaUnavailable('laya_response_too_large')
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise LayaUnavailable('laya_invalid_json') from exc
        if not isinstance(value, dict):
            raise LayaUnavailable('laya_invalid_response')
        return value

    def predict(self, state, questions):
        health = self._json('/health')
        if health.get('status') != 'ok' or (health.get('revisions') or {}).get(self.checkpoint, self.revision) != self.revision:
            raise LayaUnavailable('laya_not_ready')
        started = time.monotonic()
        result = self._json('/v1/systemone', {'state': state, 'questions': questions, 'model': self.checkpoint,
                                              'max_len': 1024, 'head_max_len': 256})
        answers = result.get('answers')
        if not isinstance(answers, dict) or set(answers) != set(questions):
            raise LayaUnavailable('laya_invalid_answers')
        clean = {}
        for key, question in questions.items():
            answer = answers[key]
            probabilities = answer.get('probabilities') if isinstance(answer, dict) else None
            if not isinstance(probabilities, dict) or set(probabilities) != set(question['criteria']) or answer.get('choice') not in probabilities:
                raise LayaUnavailable('laya_invalid_answers')
            p = probabilities[answer['choice']]
            if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 <= p <= 1:
                raise LayaUnavailable('laya_invalid_answers')
            ranked = sorted(probabilities, key=lambda option: -probabilities[option])
            clean[key] = {'choice': answer['choice'], 'p': round(float(p), 2), 'runner_up': ranked[1] if len(ranked) > 1 else None}
        return clean, int((time.monotonic() - started) * 1000)


def questions_for(templates, need_template, need_size, need_intent):
    questions = {}
    if need_intent:
        questions['intent'] = {'type': 'choice', 'instructions': 'What does the user ask for in `request`?',
                               'criteria': {'create': 'create, build, deploy or set up a new virtual machine',
                                            'other': 'a question, or a change, deletion, start or stop of an existing machine'}}
    if need_template:
        questions['template'] = {'type': 'choice',
                                 'instructions': 'Which template best matches the operating system or purpose in `request`?',
                                 'criteria': {t['name']: (t.get('description') or t['name'])[:200] for t in templates}}
    if need_size:
        questions['size'] = {'type': 'choice', 'instructions': 'How big should the new machine in `request` be?',
                             'criteria': {'tiny': 'tiny, minimal, very small', 'small': 'small, light, a little test',
                                          'medium': 'medium, standard, normal, unspecified',
                                          'large': 'large, big, powerful, beefy, heavy workload'}}
    return questions


def unique_name(base, taken):
    base = slug(base, 58) or 'vm'
    for index in range(1, 1000):
        candidate = '%s-%02d' % (base, index)
        if candidate not in taken:
            return candidate
    raise ValueError('no free name')


def common_hosts(*items):
    hosts = set(items[0]['eligible_hosts'])
    for item in items[1:]:
        hosts &= set(item['eligible_hosts'])
    return hosts


def plan(message, laya_factory=Laya):
    """Pure decision step. Returns kind, optional spec, localized text and decision facts."""
    raw, locale = message['request'], message.get('locale') if message.get('locale') in TEXT else 'en'
    text, words = normalize(raw).strip(), TEXT[message.get('locale') if message.get('locale') in TEXT else 'en']
    data, previous = message['inventory']['data'], message.get('previous')
    # The open template question, if the previous turn asked one: this reply answers it.
    pending = message.get('pending') if isinstance(message.get('pending'), dict) else None
    if pending and not (isinstance(pending.get('request'), str) and isinstance(pending.get('options'), list)):
        pending = None
    text, fixes = spelled(text)
    bare = re.sub(r'[\s!.。！、,]+$', '', text)
    # Answer to "a new VM?" (a question without options): assent plans the asked request, anything else is a new request.
    accepted, asked_name = False, None
    if pending and not pending['options']:
        accepted = is_confirm(text) or (vague(text) and any(has_word(text, word) for word in STRONG_CREATE))
        asked_name = unknown_vm(normalize(pending['request'][:16384]), data) if accepted else None
        pending = pending if accepted else None
    if not accepted and (is_confirm(text) or (previous and bare in CONFIRM_ONLY)):
        if previous and message.get('proposal_pending') is True:
            return {'kind': 'confirm', 'text': words['confirm'], 'decisions': {}}
        if pending:
            return {'kind': 'clarify', 'options': pending['options'], 'decisions': {'rule': 'confirm_without_template'},
                    'text': words['clarify_template'].format(names=', '.join(pending['options']))}
        if is_confirm(text):
            return {'kind': 'nothing_pending', 'text': words['nothing_pending'], 'decisions': {}}
    templates = usable_templates(data)
    if not templates:
        return {'kind': 'no_template', 'text': words['no_template'], 'decisions': {}}
    by_name = {t['name']: t for t in templates}
    rule = guard_rule(text, data)
    if rule:
        key = {'shell_command': 'command_refusal', 'create_with_action': 'mixed_refusal'}.get(rule, 'refusal')
        return {'kind': 'refusal', 'text': words[key], 'decisions': {'rule': rule}}
    host = unknown_host(text, data)
    if host:
        names = ', '.join(sorted(h['name'] for h in data.get('hosts') or [] if h.get('name'))) or '-'
        return {'kind': 'refusal', 'text': words['host_unavailable'].format(name=host, names=names),
                'decisions': {'rule': 'host_unavailable'}}
    # "Create a new one" right after a refusal builds the refused request, only if that request passes the fixed rules.
    refused = message.get('refused') if isinstance(message.get('refused'), str) and message.get('refused') else None
    follow_up = bool(refused) and not pending and any(has_word(text, word) for word in STRONG_CREATE) and vague(text) \
        and guard_rule(normalize(refused[:8192]), data) is None
    if follow_up:
        earlier, more = spelled(normalize(refused[:8192]).strip())
        text, raw, fixes = earlier + '\n' + text, refused[:8192] + '\n' + raw, more + fixes
    elif not pending and len(templates) > 1 and vague(text):
        # A request naming nothing ("create a new one"): ask, never let a model pick at random.
        options = sorted(t['name'] for t in templates)
        return {'kind': 'clarify', 'options': options, 'decisions': {'rule': 'vague_request'},
                'text': ' '.join([words['spelling'].format(word=word, os=label) for word, label in fixes]
                                 + [words['clarify_template'].format(names=', '.join(options))])}
    answer = text
    notes = [words['spelling'].format(word=word, os=label) for word, label in fixes]
    notes += [words['one_vm']] if several(answer) else []
    # After a plan whose OS the assistant chose, a short reply naming an OS ("Debian instead") re-plans that request.
    prior = message.get('previous_request') if isinstance(message.get('previous_request'), str) else None
    swap = prior if prior and previous and not pending and not follow_up and os_of(answer) \
        and len(answer.split()) <= 6 and not any(has_word(answer, word) for word in STRONG_CREATE) else None
    earlier_request = pending['request'] if pending else swap
    if earlier_request:
        # Facts from the original request, overridden by anything stated in the answer.
        text = normalize(earlier_request[:16384]).strip() + '\n' + answer
        raw = earlier_request[:8192] + '\n' + raw[:8192]
        facts = {**parse_request(normalize(earlier_request[:16384])), **parse_request(answer)}
        if asked_name:
            facts.setdefault('name', asked_name)
    else:
        facts = parse_request(text)
    # Fixed rules before any model: x86 only, and a named OS must have its own template.
    arch = foreign_arch(text)
    if arch:
        return {'kind': 'refusal', 'decisions': {'rule': 'foreign_architecture', 'arch': arch},
                'text': words['arch_refusal'].format(arch=arch, names=listing(templates))}
    wanted, os_label = os_of(answer) or os_of(text), None
    if wanted:
        key, label, version = wanted
        if key in NOT_ALLOWED_OS:
            return {'kind': 'refusal', 'decisions': {'rule': 'os_not_allowed', 'os': key}, 'text': words['os_not_allowed'].format(os=label)}
        same = [t for t in templates if template_os(t) == key]
        if not same:
            return {'kind': 'refusal', 'decisions': {'rule': 'os_missing', 'os': key},
                    'text': words['os_missing'].format(os=label, names=listing(templates))}
        exact = [t for t in same if has_version(t, version)] if version else same
        # No version and several templates of that OS: ask, unless the words single one out.
        if not version and len(same) > 1:
            names = {t['name']: t for t in same}
            if not (mentioned(answer, names) or mentioned(text, names) or keyword_template(answer, same)[0] or keyword_template(text, same)[0]):
                return {'kind': 'clarify', 'options': sorted(names), 'decisions': {'rule': 'os_version_choice', 'os': key},
                        'text': words['os_choose'].format(os=label, names=listing(same))}
        if not exact:
            return {'kind': 'clarify', 'options': sorted(t['name'] for t in same), 'decisions': {'rule': 'os_version_missing', 'os': key},
                    'text': words['os_version_missing'].format(os=label, version=version, names=listing(same))}
        templates, by_name = exact, {t['name']: t for t in exact}
        os_label = label + (' ' + version if version else '')
    named_template = mentioned(answer, by_name) or mentioned(text, by_name)
    offered = [t for t in templates if t['name'] in (pending or {}).get('options', [])]
    matched_template, matched_words = (None, [])
    if not named_template:
        for scope_text, scope in ((answer, offered), (answer, templates), (text, templates)):
            matched_template, matched_words = keyword_template(scope_text, scope) if scope else (None, [])
            if matched_template:
                break
    overrides = set(facts) | ({'network'} if mentioned(text, [n['name'] for n in data['networks']]) else set()) \
        | ({'sr'} if mentioned(text, [s['name'] for s in data['srs']]) else set())
    adds = any(has_word(text, word) for word in ADD_WORDS)
    correction = bool(previous) and not swap and previous.get('template') in by_name and not named_template and bool(
        any(bare.startswith(prefix) for prefix in CORRECTION_START)
        or ((overrides or adds) and not any(has_word(text, word) for word in CREATE_WORDS)))
    candidates = shortlist(text, templates)
    if not (os_label or named_template or pending or follow_up or swap or correction) and not WINDOWS_ONLY.search(text):
        # No OS named: the SLM picks among Linux templates; Windows needs a licence and builds far slower.
        candidates = shortlist(text, [t for t in templates if t.get('cloud') != 'windows']) or candidates
    answers, decisions = {}, {}
    reading, added = None, None
    if correction and adds:
        # "add nginx too": the model reads only the added software; the plan keeps everything else.
        added, _ = understand(message, raw[:2000], [by_name[previous['template']]])
        if added and 'error' in added:
            decisions['slm_error'] = added['error']
            added = {'packages': slm_module.named_software(raw)[:4], 'services': [], 'ports': []}
        elif added:
            decisions['slm_add'] = added
    # An OS we have a template for, a machine word or a short request, and no question: the SLM alone never refuses it.
    os_request = bool(os_label) and not QUESTION.search(text) and (
        len(text.split()) <= 6 or any(re.search(r'(?<![a-zà-ÿ])%s(?![a-zà-ÿ])' % re.escape(word), text) for word in VM_NOUNS))
    if not correction:
        reading, slm_ms = understand(message, raw[:2000], candidates)
        if reading and 'error' in reading:
            decisions['slm_error'] = reading['error']; notes.append(words['slm_down']); reading = None
        elif reading:
            decisions['slm'], decisions['slm_ms'] = reading, slm_ms
            # Any guard saying "not a creation" refuses: the SLM here, Laya and the verb rule elsewhere.
            if reading['intent'] == 'other' and not pending and not follow_up:
                if not os_request:
                    return {'kind': 'refusal', 'text': words['refusal'], 'decisions': decisions}
                # Laya then decides, even with the template matched by the OS name.
                decisions['slm_overruled'] = True
    # A name no VM has, where a plan would follow ("give web-07 4 GB"): ask; a refusal above stays a refusal.
    name = unknown_vm(answer, data, previous) if not (correction or pending or follow_up or swap) else None
    if name:
        decisions['rule'] = 'unknown_vm'
        return {'kind': 'clarify', 'options': [], 'decisions': decisions, 'text': words['unknown_vm'].format(name=name)}
    if follow_up:
        decisions['follow_up'] = True
    if swap:
        decisions['os_swap'] = True
    slm_template = reading['template'] if reading and reading['template'] in by_name else None
    if slm_template and by_name[slm_template] not in candidates and not (os_label or named_template or pending or follow_up or swap or correction):
        slm_template = None  # a template the SLM was not offered (Windows for a request naming no OS)
    need_template = not correction and not named_template and not slm_template and not matched_template and len(templates) > 1
    need_size = not correction and not reading and not {'vcpus', 'memory_mb', 'size_word'} & set(facts)
    # An answer to our own template question already has a create intent; Laya checks intent even when the SLM answered.
    questions = questions_for(candidates, need_template, need_size, not correction and not pending)
    if questions:
        try:
            answers, decisions['laya_ms'] = laya_factory(message.get('laya')).predict({'request': raw[:2000]}, questions)
            decisions['laya'] = answers
        except (LayaUnavailable, OSError, ValueError) as exc:
            decisions['laya_error'] = str(exc) if isinstance(exc, LayaUnavailable) else 'laya_unavailable'
            if words['slm_down'] in notes:
                notes[notes.index(words['slm_down'])] = words['models_down']  # one note, not two that contradict
            else:
                notes.append(words['laya_down_slm' if reading else 'laya_down'])
    intent = answers.get('intent')
    # Laya alone refuses at 0.5; against an SLM "create" reading it needs 0.85 (it read "up to date" as a change).
    needed = 0.85 if reading and reading['intent'] == 'create' else 0.5
    if intent and intent['choice'] == 'other' and intent['p'] >= needed and not named_template \
            and (not matched_template or decisions.get('slm_overruled')) and not follow_up:
        if decisions.get('slm_overruled'):
            # Both models read "not a creation", the words read an OS request ("Windows Server 2022 à jour"): ask.
            decisions['rule'] = 'confirm_create'
            return {'kind': 'clarify', 'options': [], 'decisions': decisions, 'text': words['confirm_create'].format(os=os_label)}
        return {'kind': 'refusal', 'text': words['refusal'], 'decisions': decisions}
    lines = []
    # Template
    if correction:
        template = by_name[previous['template']]; lines.append(words['template_kept'].format(value=template['name']))
    elif named_template:
        template = by_name[named_template]; lines.append(words['template_explicit'].format(value=template['name']))
    elif os_label and len(templates) == 1:
        template = templates[0]; lines.append(words['template_os'].format(value=template['name'], os=os_label))
    elif slm_template and (os_label or pending or follow_up):
        template = by_name[slm_template]; lines.append(words['template_slm'].format(value=template['name']))
    elif len(templates) == 1:
        template = templates[0]; lines.append(words['template_only'].format(value=template['name']))
    elif matched_template:
        template = by_name[matched_template]
        lines.append(words['template_words'].format(value=template['name'], words=', '.join(matched_words)))
    elif slm_template:
        # No OS named ("I need a web server"): plan the SLM's pick and say which OS it will be. Laya alone still asks.
        template = by_name[slm_template]; lines.append(words['template_slm'].format(value=template['name']))
        label = template_label(template)
        notes.append(words['os_guess'].format(os=label, value=template['name']) if label
                     else words['os_guess_plain'].format(value=template['name']))
        decisions['os_guess'] = template['name']
    elif 'template' in answers and answers['template'].get('runner_up'):
        pick = answers['template']
        return {'kind': 'clarify', 'decisions': decisions, 'options': [pick['choice'], pick['runner_up']],
                'text': ' '.join(notes + [words['clarify_two'].format(a=pick['choice'], b=pick['runner_up'])])}
    else:
        options = (pending or {}).get('options') or [t['name'] for t in sorted(templates, key=lambda t: t['name'])]
        return {'kind': 'clarify', 'options': options, 'decisions': decisions,
                'text': ' '.join(notes + [words['clarify_template'].format(names=', '.join(options))])}
    hosts = [h for h in data['hosts'] if h['enabled'] and h['running'] and h['id'] in template['eligible_hosts']]
    max_cpus = max((h['cpus'] for h in hosts), default=1)
    # Created halted: size against a host's total memory; free memory only decides whether it can start now.
    max_memory = max((h.get('memory_total_mb', h['memory_free_mb']) for h in hosts), default=0)
    max_free = max((h['memory_free_mb'] for h in hosts), default=0)
    # Size: explicit numbers, then size words, then Laya, then template defaults.
    base = previous if correction else {'vcpus': template.get('vcpus') or 1, 'memory_mb': template.get('memory_mb') or 1024}
    size = facts.get('size_word')
    if size is None and reading and reading['size'] in SIZES:
        size = reading['size']
    if size is None and 'size' in answers and answers['size']['p'] >= 0.6:
        size = answers['size']['choice']
    vcpus, memory = base['vcpus'], base['memory_mb']
    clamped = False
    if size:
        vcpus, memory = SIZES[size]
        if vcpus > max_cpus or memory > max_memory:
            vcpus, memory = min(vcpus, max_cpus), max(512, min(memory, int(max_memory) // 512 * 512))
            clamped = True
    vcpus, memory = facts.get('vcpus', vcpus), facts.get('memory_mb', memory)
    # Only report the clamp when an explicit value did not replace it.
    clamped = clamped and (('vcpus' not in facts and vcpus < SIZES[size][0])
                           or ('memory_mb' not in facts and memory < SIZES[size][1]))
    # Explicit values larger than the largest host are reduced to it, with the same note.
    if vcpus > max_cpus or (max_memory >= MIN_MEMORY_MB and memory > max_memory):
        vcpus, memory = min(vcpus, max_cpus), min(memory, max(MIN_MEMORY_MB, int(max_memory) // 512 * 512))
        clamped = True
    cpus_raised = vcpus < 1
    vcpus = max(vcpus, 1)
    # The proposal schema refuses less than 512 MiB; raise it and say so.
    raised = memory < MIN_MEMORY_MB
    memory = max(memory, MIN_MEMORY_MB)
    mem_gib = ('%g' % round(memory / 1024, 1))
    key = ('size_explicit' if {'vcpus', 'memory_mb'} & set(facts) else 'size_word' if facts.get('size_word')
           else 'size_laya' if size and 'size' in answers else 'size_slm' if size else 'size_kept' if correction else 'size_template')
    line = words[key].format(cpus=vcpus, mem=mem_gib, size=SIZE_LABEL[locale].get(size or '', ''), p=answers.get('size', {}).get('p'))
    notes_size = [words['size_clamped']] if clamped else []
    notes_size += [words['memory_raised']] if raised else []
    notes_size += [words['vcpus_raised']] if cpus_raised else []
    notes_size += [words['start_later']] if memory > max_free else []
    lines.append(line + (' (' + ', '.join(notes_size) + ')' if notes_size else ''))
    # Disk: never smaller than the template disk.
    template_gb = int(math.ceil(template['disks'][0]['size_bytes'] / 1024 ** 3)) or 1
    disk_gb = facts.get('disk_gb', previous['disk_gb'] if correction else template_gb)
    wanted_packages = (previous.get('software') or {}).get('packages', []) if correction \
        else reading['packages'] if reading else slm_module.named_software(raw)
    if added:
        wanted_packages = list(dict.fromkeys(wanted_packages + added.get('packages', [])))[:4]
    if disk_gb < template_gb:
        disk_gb = template_gb; lines.append(words['disk_raised'].format(disk=disk_gb))
    elif template.get('cloud') and 'docker' in wanted_packages and 'disk_gb' not in facts and disk_gb < DOCKER_DISK_GB:
        disk_gb = DOCKER_DISK_GB; lines.append(words['disk_docker'].format(disk=disk_gb))
    else:
        lines.append(words['disk'].format(disk=disk_gb))
    # Network: named, kept, management, then first by name among reachable ones.
    networks = [n for n in data['networks'] if common_hosts(n, template)]
    named = mentioned(text, [n['name'] for n in networks])
    if named:
        network = named; lines.append(words['network_explicit'].format(value=network))
    elif correction and previous.get('network') in {n['name'] for n in networks}:
        network = previous['network']; lines.append(words['network_first'].format(value=network))
    elif networks:
        management = [n for n in networks if n.get('management')]
        pick = sorted(management or networks, key=lambda n: n['name'])[0]
        network = pick['name']
        lines.append(words['network_default' if management else 'network_first'].format(value=network))
    else:
        network = None
    # Storage: named, kept, the template's own SR, then the most free space.
    srs = [s for s in data['srs'] if common_hosts(s, template)]
    named = mentioned(text, [s['name'] for s in srs])
    home = next((s for s in srs if s['id'] == template['disks'][0].get('sr_id') and s['free_gb'] >= disk_gb), None)
    if named:
        sr = named; lines.append(words['sr_explicit'].format(value=sr))
    elif correction and previous.get('sr') in {s['name'] for s in srs}:
        sr = previous['sr']; lines.append(words['sr_explicit'].format(value=sr))
    elif home:
        sr = home['name']; lines.append(words['sr_template'].format(value=sr))
    elif srs:
        best = max(srs, key=lambda s: (s['free_gb'], s['name']))
        sr = best['name']; lines.append(words['sr_free'].format(value=sr, free=int(best['free_gb'])))
    else:
        sr = None
    # Name: explicit, kept, else generated from the template and unique in the pool.
    taken = {vm['name'] for vm in data['vms']}
    if 'name' in facts:
        name = facts['name']; lines.append(words['name_explicit'].format(value=name))
    elif correction:
        name = previous['name']; lines.append(words['name_explicit'].format(value=name))
    else:
        name = unique_name(template['name'], taken); lines.append(words['name_generated'].format(value=name))
    spec = {'name': name, 'template': template['name'], 'vcpus': vcpus, 'memory_mb': memory, 'disk_gb': disk_gb,
            'sr': sr or '', 'network': network or '', 'tags': [TAG]}
    # Cloud-init templates are built, installed and tested; others are created halted as in v1.
    software, found = None, {}
    if template.get('cloud'):
        if correction and isinstance(previous.get('software'), dict):
            software = dict(previous['software'])
            if added:
                software['packages'] = wanted_packages
                software['services'] = list(dict.fromkeys(software.get('services', []) + added.get('services', [])))[:3]
                software['ports'] = sorted(set(software.get('ports', [])) | set(added.get('ports', [])))[:3]
                software['hard_ports'] = sorted(set(software.get('hard_ports', [])) | set(explicit_ports(raw, software['ports'])))
        else:
            # Without the SLM, software the request names is still planned (nginx, Docker, IIS).
            found = reading or slm_module.without_model(raw, template['cloud'])
            software = {'family': template['cloud'], 'packages': found['packages'], 'services': found['services'],
                        'ports': found['ports'], 'hard_ports': explicit_ports(raw, found['ports'])}
        # Windows Update takes hours: only Linux families upgrade at first boot.
        if template['cloud'] != 'windows' and UPGRADE.search(text):
            software['upgrade'] = True
        spec['software'] = software
        if software.get('upgrade'):
            lines.append(words['upgrade'])
        if software['packages']:
            lines.append(words['software'].format(packages=', '.join(software['packages'])))
        for key in ('left_out', 'not_planned'):
            if found.get(key):
                lines.append(words[key].format(packages=', '.join(found[key])))
        checks = [words['check_service'].format(name=s) for s in software['services']] + [words['check_port'].format(port=p) for p in software['ports']]
        if checks:
            lines.append(words['software_checks'].format(checks=('、' if locale == 'ja' else ', ').join(checks)))
    body = '\n'.join(['- ' + item for item in lines])
    head = words['correction' if correction else 'intro']
    tail = [words['build_note'], words['halted_build']] if software is not None else [words['halted']]
    return {'kind': 'proposal', 'spec': spec, 'correction': correction, 'decisions': decisions,
            'text': '\n'.join(notes + [head, body] + tail)}


def main():
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    try:
        if len(raw) > MAX_INPUT:
            raise ValueError('input too large')
        message = json.loads(raw)
        if not isinstance(message, dict) or not isinstance(message.get('request'), str) or not 0 < len(message['request']) <= 16384:
            raise ValueError('invalid request')
        if not isinstance(message.get('inventory'), dict) or message['inventory'].get('version') != 3:
            raise ValueError('inventory v3 required')
        output = {'ok': True, 'result': plan(message)}
    except Exception:
        # No request text, inventory or model detail in error output.
        output = {'ok': False, 'error': 'engine_unavailable'}
    sys.stdout.write(json.dumps(output, ensure_ascii=False, allow_nan=False) + '\n')


if __name__ == '__main__':
    main()
