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
OS_NAMES = [
    ('windows', 'Windows', r'windows|\bwin ?(?:10|11|server|20(?:16|19|22|25))\b|ウィンドウズ'),
    ('ubuntu', 'Ubuntu', r'[kx]?ubuntu|ウブンツ|ウブントゥ'),
    ('debian', 'Debian', r'debian|デビアン'),
    ('almalinux', 'AlmaLinux', r'alma ?linux|\balma\b'),
    ('rocky', 'Rocky Linux', r'rocky'),
    ('centos', 'CentOS', r'centos'),
    ('rhel', 'Red Hat Enterprise Linux', r'\brhel\b|red ?hat'),
    ('oracle', 'Oracle Linux', r'oracle ?linux'),
    ('fedora', 'Fedora', r'fedora|フェドラ'),
    ('opensuse', 'openSUSE', r'open ?suse|\bleap\b|tumbleweed'),
    ('sles', 'SUSE Linux Enterprise', r'\bsles\b|suse linux enterprise'),
    ('arch', 'Arch Linux', r'arch ?linux|\ban arch\b|\barch (?:vm|server|machine)\b'),
    ('alpine', 'Alpine Linux', r'alpine'),
    ('gentoo', 'Gentoo', r'gentoo'), ('nixos', 'NixOS', r'\bnix ?os\b'), ('kali', 'Kali Linux', r'\bkali\b'),
    ('mint', 'Linux Mint', r'linux ?mint'), ('manjaro', 'Manjaro', r'manjaro'), ('amazon', 'Amazon Linux', r'amazon ?linux'),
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
                     r'|à jour|最新|アップデート済')
# Words that say "make a VM" without saying which one; a request of only these names no template.
FILLER = {'create', 'one', 'please', 'want', 'need', 'another', 'build', 'make', 'deploy', 'spin', 'provision', 'setup',
          'set', 'give', 'some', 'can', 'you', 'could', 'would', 'like', 'now', 'ahead', 'okay', 'yes', 'sure', 'then',
          'virtual', 'thanks', 'just', 'créer', 'crée', 'cree', 'creer', 'une', 'nouvelle', 'nouveau', 'virtuelle', 'veux',
          'voudrais', 'besoin', 'oui', 'merci', 'autre', 'peux', 'pour', 'moi'}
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
    'tiny': ['tiny', 'minimal', 'minimum', 'micro', 'minuscule', '極小', '最小'],
    'small': ['small', 'smaller', 'little', 'light', 'lightweight', 'petit', 'petite', 'léger', 'légère',
              '小さ', '小型', '軽量', '軽い'],
    'medium': ['medium', 'standard', 'normal', 'normale', 'moyen', 'moyenne', '普通', '標準', '中くらい', '中程度'],
    'large': ['large', 'big', 'bigger', 'beefy', 'powerful', 'heavy', 'huge', 'grand', 'grande', 'gros', 'grosse',
              'puissant', 'puissante', 'costaud', '大き', '大型', '強力', '高性能', 'パワフル'],
}
MEMORY_WORDS = ['ram', 'memory', 'mem', 'mémoire', 'memoire', 'メモリ']
DISK_WORDS = ['disk', 'disque', 'storage', 'stockage', 'hdd', 'ssd', 'ディスク', 'ストレージ', '容量']
CREATE_WORDS = ['create', 'build', 'deploy', 'spin up', 'set up', 'setup', 'provision', 'new', 'make',
                'crée', 'créer', 'creer', 'cree', 'déploie', 'déployer', 'monte', 'nouvelle', 'nouveau',
                '作', '構築', '用意', '立て', 'デプロイ', '新しい']
ACTION_WORDS = ['stop', 'shut down', 'shutdown', 'restart', 'reboot', 'delete', 'remove', 'destroy', 'migrate', 'snapshot',
                'resize', 'arrête', 'arrêter', 'éteins', 'éteindre', 'redémarre', 'redémarrer', 'supprime', 'supprimer',
                'détruis', 'détruire', '停止', '止め', '削除', '消し', '再起動', 'シャットダウン']
# 'build' or 'make' can be nouns ('the build VM'); only these override an action word.
STRONG_CREATE = ['create', 'new', 'spin up', 'provision', 'deploy', 'crée', 'créer', 'creer', 'cree', 'nouvelle', 'nouveau',
                 'déploie', 'déployer', '作', '新しい', '構築', 'デプロイ']
CORRECTION_START = ['yes but', 'yes, but', 'but', 'ok but', 'instead', 'rather', 'make it', 'change',
                    'oui mais', 'mais', 'plutôt', 'plutot', 'change', 'でも', 'ただし', 'やっぱり', '変更']
CONFIRM_ONLY = ['yes', 'ok', 'okay', 'sure', 'go', 'go ahead', 'oui', "d'accord", 'daccord', 'vas-y',
                'はい', 'お願いします', 'ok です', 'うん']
# A reply made only of these words (and at least one assent word) confirms the pending plan.
CONFIRM_WORDS = {'yes', 'yep', 'yeah', 'ok', 'okay', 'sure', 'go', 'ahead', 'please', 'do', 'it', 'build', 'create',
                 'proceed', 'fine', 'good', 'great', 'perfect', 'sounds', 'looks', 'that', 'thanks', 'now', 'oui', 'vas-y',
                 'vas', 'y', "d'accord", 'daccord', "c'est", 'bon', 'parfait', 'lance', 'la', 'le', 'crée', 'créer',
                 'creer', 'cree', 'allez', 'merci', 'maintenant'}
ASSENT_WORDS = {'yes', 'yep', 'yeah', 'ok', 'okay', 'sure', 'go', 'do', 'proceed', 'build', 'create', 'fine', 'good', 'great',
                'perfect', 'oui', 'vas-y', 'vas', "d'accord", 'daccord', 'bon', 'parfait', 'lance', 'crée', 'créer',
                'creer', 'cree', 'allez'}
JA_ASSENT = ['はい', 'お願いします', 'おねがいします', 'お願い', 'それで', '作って', '作成して', '進めて', 'いいです', '大丈夫',
             'うん', 'どうぞ', 'ok', 'オーケー']
JA_FILLER = ['ください', 'します', 'です', 'ね', 'よ', 'で', 'じゃあ']
UNIT_GIB = {'tib': 1024, 'tb': 1024, 'テラ': 1024, 'gib': 1, 'gb': 1, 'go': 1, 'g': 1, 'ギガ': 1,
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
    },
    'fr': {
        'refusal': "Je peux seulement préparer de nouvelles machines virtuelles. Je ne peux pas modifier, démarrer, arrêter ou supprimer une VM existante. Pour une nouvelle machine, dites-le, par exemple : « crée une nouvelle VM Debian avec nginx ».",
        'spelling': "J'ai lu « {word} » comme {os}.",
        'upgrade': 'mettre à jour tous les paquets au premier démarrage',
        'disk_docker': 'disque de {disk} Gio (augmenté pour les images Docker)',
        'confirm': 'Je crée la VM maintenant.',
        'nothing_pending': "Rien n'attend d'être créé. Décrivez la VM dont vous avez besoin.",
        'start_later': "aucun hôte n'a autant de mémoire libre pour l'instant, elle ne pourra pas encore démarrer",
        'no_template': "Aucun modèle utilisable : l'assistant a besoin d'un modèle avec exactement un disque. Créez-en un dans Xen Orchestra.",
        'clarify_template': 'Quel modèle utiliser ? Disponibles : {names}.',
        'clarify_two': 'Quel modèle utiliser ? Plutôt {a}, sinon {b}. Citez-le dans votre prochain message.',
        'intro': 'Voici ma proposition :',
        'correction': 'Proposition mise à jour :',
        'template_explicit': 'modèle {value}, cité dans votre demande',
        'template_only': 'modèle {value}, le seul modèle utilisable',
        'template_words': 'modèle {value}, d\'après « {words} » dans votre demande',
        'template_kept': 'modèle {value}, inchangé',
        'size_explicit': '{cpus} vCPU et {mem} Gio de RAM comme demandé',
        'size_word': '{cpus} vCPU et {mem} Gio de RAM pour une machine « {size} »',
        'size_laya': '{cpus} vCPU et {mem} Gio de RAM, taille « {size} » déduite de votre demande (confiance {p})',
        'size_slm': '{cpus} vCPU et {mem} Gio de RAM, taille « {size} » déduite de votre demande par le modèle local',
        'size_template': '{cpus} vCPU et {mem} Gio de RAM, les valeurs du modèle',
        'size_kept': '{cpus} vCPU et {mem} Gio de RAM, inchangés',
        'size_clamped': "réduit pour tenir sur l'hôte le plus grand",
        'memory_raised': 'porté au minimum de 0,5 Gio',
        'disk': 'disque de {disk} Gio',
        'disk_raised': 'disque de {disk} Gio (porté à la taille du disque du modèle)',
        'network_explicit': 'réseau {value}, cité dans votre demande',
        'network_default': 'réseau {value}, le réseau de gestion',
        'network_first': 'réseau {value}',
        'sr_explicit': 'stockage {value}, cité dans votre demande',
        'sr_template': 'stockage {value}, où se trouve déjà le disque du modèle (clone rapide)',
        'sr_free': 'stockage {value}, le plus d\'espace libre ({free} Gio)',
        'name_explicit': 'nom {value}',
        'name_generated': 'nom {value} (généré, dites-moi si vous en voulez un autre)',
        'laya_down': "Le modèle de décision local n'a pas répondu : seuls les détails explicites ont été utilisés.",
        'halted': 'Répondez « ok » ou cliquez sur Créer pour la créer. Elle sera créée arrêtée.',
        'template_slm': 'modèle {value}, choisi pour votre demande par le modèle local',
        'template_os': 'modèle {value}, le modèle {os}',
        'arch_refusal': "Je ne peux pas la créer : XCP-ng n'exécute que des machines virtuelles x86-64 (Intel ou AMD 64 bits), et cette demande exige un processeur {arch}. Modèles utilisables : {names}.",
        'os_missing': "Je ne peux pas la créer : il n'y a pas de modèle {os} dans ce pool. Modèles utilisables : {names}. Un administrateur peut d'abord ajouter un modèle {os}.",
        'os_choose': 'Quel modèle {os} utiliser ? Disponibles : {names}. Citez-le dans votre prochain message.',
        'os_version_missing': "Il n'y a pas de modèle {os} {version}. Modèles {os} utilisables : {names}. Nommez-en un, ou demandez à un administrateur d'ajouter {os} {version}.",
        'os_not_allowed': "Je ne peux pas créer {os} : sa licence ne l'autorise que sur du matériel Apple, pas en machine virtuelle sur XCP-ng.",
        'software': 'installer {packages}',
        'software_checks': 'puis vérifier {checks}',
        'build_note': "Après votre accord, je la crée, la démarre, l'installe et la teste jusqu'à ce qu'elle fonctionne, ou je m'arrête et vous explique pourquoi.",
        'halted_build': 'Répondez « ok » ou cliquez sur Créer pour lancer.',
        'slm_down': "Le modèle de langage local n'a pas répondu : j'ai utilisé les détails explicites et le modèle de décision seulement.",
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
        'halted': '作成するには「はい」と返信するか「作成」を押してください。VM は停止状態で作成されます。',
        'template_slm': 'テンプレート {value}（ローカルモデルがご要望から選択）',
        'template_os': 'テンプレート {value}（{os} のテンプレート）',
        'arch_refusal': '作成できません。XCP-ng で動かせるのは x86-64（64 ビットの Intel または AMD）の仮想マシンだけで、このご依頼には {arch} プロセッサーが必要です。使えるテンプレート: {names}。',
        'os_missing': '作成できません。このプールには {os} のテンプレートがありません。使えるテンプレート: {names}。先に管理者が {os} のテンプレートを追加できます。',
        'os_choose': 'どの {os} テンプレートを使いますか？候補: {names}。次のメッセージでテンプレート名を指定してください。',
        'os_version_missing': '{os} {version} のテンプレートはありません。使える {os} のテンプレート: {names}。どれかを指定するか、{os} {version} の追加を管理者に依頼してください。',
        'os_not_allowed': '{os} は作成できません。ライセンスで Apple 製ハードウェア上でのみ許可されており、XCP-ng の仮想マシンとしては使えません。',
        'software': '{packages} をインストール',
        'software_checks': 'その後 {checks} を確認',
        'build_note': '確認後、作成・起動・インストールを行い、動作するまでテストします。直せない場合は停止して理由をお伝えします。',
        'halted_build': '開始するには「はい」と返信するか「作成」を押してください。',
        'slm_down': 'ローカル言語モデルが応答しなかったため、明示された内容と判定モデルのみを使用しました。',
    },
}
SIZE_LABEL = {'en': {k: k for k in SIZES}, 'fr': {'tiny': 'minuscule', 'small': 'petite', 'medium': 'standard', 'large': 'grande'},
              'ja': {'tiny': '極小', 'small': '小', 'medium': '標準', 'large': '大'}}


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
    name = (re.search(r'(?<![\w-])(?:named|called|name it|name|nomm[ée]e?|appel[ée]e?|nom)(?![\w-])\s*[:=]?\s*["“«\'`]?\s*([a-z0-9][\w.-]{0,63})', text)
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
        return False
    return not (tokens(text) - FILLER - {'machine', 'new'})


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
    if is_confirm(text) or (previous and bare in CONFIRM_ONLY):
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
    # "Create a new one" right after a refusal: the refused request says what to build.
    refused = message.get('refused') if isinstance(message.get('refused'), str) and message.get('refused') else None
    follow_up = bool(refused) and not pending and any(has_word(text, word) for word in STRONG_CREATE) \
        and not any(has_word(text, word) for word in ACTION_WORDS) and vague(text)
    if follow_up:
        earlier, more = spelled(normalize(refused[:8192]).strip())
        text, raw, fixes = earlier + '\n' + text, refused[:8192] + '\n' + raw, more + fixes
    if not follow_up and any(has_word(text, word) for word in ACTION_WORDS) and not any(has_word(text, word) for word in STRONG_CREATE):
        return {'kind': 'refusal', 'text': words['refusal'], 'decisions': {'rule': 'existing_vm_action'}}
    answer = text
    notes = [words['spelling'].format(word=word, os=label) for word, label in fixes]
    if pending:
        # Facts from the original request, overridden by anything stated in the answer.
        text = normalize(pending['request'][:16384]).strip() + '\n' + answer
        raw = pending['request'][:8192] + '\n' + raw[:8192]
        facts = {**parse_request(normalize(pending['request'][:16384])), **parse_request(answer)}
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
    correction = bool(previous) and previous.get('template') in by_name and not named_template and (
        any(bare.startswith(prefix) for prefix in CORRECTION_START)
        or (overrides and not any(has_word(text, word) for word in CREATE_WORDS)))
    candidates = shortlist(text, templates)
    answers, decisions = {}, {}
    reading = None
    if not correction:
        reading, slm_ms = understand(message, raw[:2000], candidates)
        if reading and 'error' in reading:
            decisions['slm_error'] = reading['error']; notes.append(words['slm_down']); reading = None
        elif reading:
            decisions['slm'], decisions['slm_ms'] = reading, slm_ms
            # Any guard saying "not a creation" refuses: the SLM here, Laya and the verb rule elsewhere.
            if reading['intent'] == 'other' and not pending and not follow_up:
                return {'kind': 'refusal', 'text': words['refusal'], 'decisions': decisions}
    if follow_up:
        decisions['follow_up'] = True
    slm_template = reading['template'] if reading and reading['template'] in by_name else None
    # A request naming nothing ("create a new one"): ask, never let the model pick at random.
    if slm_template and not wanted and not named_template and not matched_template and len(templates) > 1 \
            and not (reading.get('packages')) and vague(text):
        decisions['rule'] = 'vague_request'
        options = sorted(t['name'] for t in templates)
        return {'kind': 'clarify', 'options': options, 'decisions': decisions,
                'text': ' '.join(notes + [words['clarify_template'].format(names=', '.join(options))])}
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
            notes.append(words['laya_down'])
    intent = answers.get('intent')
    # Laya alone refuses at 0.5; against an SLM "create" reading it needs 0.85 (it read "up to date" as a change).
    needed = 0.85 if reading and reading['intent'] == 'create' else 0.5
    if intent and intent['choice'] == 'other' and intent['p'] >= needed and not named_template and not matched_template and not follow_up:
        return {'kind': 'refusal', 'text': words['refusal'], 'decisions': decisions}
    lines = []
    # Template
    if correction:
        template = by_name[previous['template']]; lines.append(words['template_kept'].format(value=template['name']))
    elif named_template:
        template = by_name[named_template]; lines.append(words['template_explicit'].format(value=template['name']))
    elif os_label and len(templates) == 1:
        template = templates[0]; lines.append(words['template_os'].format(value=template['name'], os=os_label))
    elif slm_template:
        template = by_name[slm_template]; lines.append(words['template_slm'].format(value=template['name']))
    elif len(templates) == 1:
        template = templates[0]; lines.append(words['template_only'].format(value=template['name']))
    elif matched_template:
        template = by_name[matched_template]
        lines.append(words['template_words'].format(value=template['name'], words=', '.join(matched_words)))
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
    # The proposal schema refuses less than 512 MiB; raise it and say so.
    raised = memory < MIN_MEMORY_MB
    memory = max(memory, MIN_MEMORY_MB)
    mem_gib = ('%g' % round(memory / 1024, 1))
    key = ('size_explicit' if {'vcpus', 'memory_mb'} & set(facts) else 'size_word' if facts.get('size_word')
           else 'size_laya' if size and 'size' in answers else 'size_slm' if size else 'size_kept' if correction else 'size_template')
    line = words[key].format(cpus=vcpus, mem=mem_gib, size=SIZE_LABEL[locale].get(size or '', ''), p=answers.get('size', {}).get('p'))
    notes_size = [words['size_clamped']] if clamped else []
    notes_size += [words['memory_raised']] if raised else []
    notes_size += [words['start_later']] if memory > max_free else []
    lines.append(line + (' (' + ', '.join(notes_size) + ')' if notes_size else ''))
    # Disk: never smaller than the template disk.
    template_gb = int(math.ceil(template['disks'][0]['size_bytes'] / 1024 ** 3)) or 1
    disk_gb = facts.get('disk_gb', previous['disk_gb'] if correction else template_gb)
    wanted_packages = (previous.get('software') or {}).get('packages', []) if correction else (reading or {}).get('packages') or []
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
    software = None
    if template.get('cloud'):
        if correction and isinstance(previous.get('software'), dict):
            software = dict(previous['software'])
        else:
            found = reading or {'packages': [], 'services': [], 'ports': []}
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
        checks = ['service ' + s for s in software['services']] + ['port %d' % p for p in software['ports']]
        if checks:
            lines.append(words['software_checks'].format(checks=', '.join(checks)))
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
