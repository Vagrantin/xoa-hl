# VM assistant with Laya (xcp-hl#80)

The assistant turns a plain-language request into a VM proposal, and creates the
VM only after an administrator approves it. Everything runs on the XOA-HL
appliance: no hosted model, no outside call at request time.

v2 (2026-12-14, branch only) adds a CPU language model, software installation
and a build, test and repair loop: see [assistant-slm.md](assistant-slm.md).

## Why Laya and not a chat model

Laya is a decision model, not a text generator. It answers typed questions
(`choice`, `score`, `noul`) about a piece of text. The assistant only asks it to
**pick from lists built from the live inventory**: the intent, the template, a
size class. Laya cannot invent a template, a network or a name, so a wrong
answer is a wrong pick from real options, which the store then revalidates.

Everything that can be stated explicitly is parsed without a model: numbers
with units, vCPU counts, the VM name, template, network and storage names
written in the request, and size words, in English, French and Japanese.

goose is not used on this path. It needs a generative model; the goose
packaging and read-only lab entry point stay as they were for that option.

## One turn

```mermaid
sequenceDiagram
  participant B as Browser (assistant page)
  participant X as xo-server (xoaAssistant API)
  participant E as Engine (Python, stdlib)
  participant L as laya-serve (127.0.0.1:8765)
  participant S as Proposal store (SQLite)
  B->>X: xoaAssistant.send(text, locale)
  X->>S: begin turn (revokes the previous one)
  X->>X: read inventory v3 through XO's XAPI connections
  X->>E: request, locale, inventory, previous proposal
  E->>L: intent / template / size questions
  L-->>E: picks with probabilities
  E-->>X: spec + explanation text
  X->>S: propose (schema, capacity, collisions, template disk rules)
  S-->>X: proposal or rejection reason
  X-->>B: text + proposal card
  B->>X: decideProposal(id, approve), or send("ok")
  X->>X: fresh inventory, store re-checks the frozen spec
  X->>X: vm.create on the approver's own XO connection (live mode only)
  X->>S: record created VM id or failure
```

Decision order in the engine (`SOURCES/xoa-hl-laya-engine.py`):

| Field | Source, first match wins |
|---|---|
| Template | named in the request; distinctive words shared with one template's name or description ("rpm", "alpine"); the only usable template; otherwise **ask**, listing Laya's top two first |
| vCPU, RAM | explicit numbers; size words; Laya size (0.6 or more); the template's own values. Size classes are clamped to the largest host's total memory; if no host has that much free now, the plan says the VM cannot start yet |
| Disk | explicit size, never below the template disk (raised, and said so) |
| Network | named in the request; the management network; first reachable |
| Storage | named in the request; the template disk's SR (fast clone); most free space |
| Name | `named X`, `appelée X`, `名前はX`, or quoted; otherwise `<template>-NN`, unique in the pool |

### The conversation (changed 2026-12-07)

```mermaid
stateDiagram-v2
  [*] --> Question: request without a usable template
  [*] --> Plan: request complete
  Question --> Plan: answer names or matches a template ("alpine mini")
  Question --> Question: "ok" alone, the choices are repeated
  Plan --> Plan: change ("yes but 16 GB of RAM")
  Plan --> Built: "ok", "go ahead", "oui vas-y", "はい" or the Build button
  Plan --> [*]: any other message revokes the plan
  Built --> [*]
```

- An answer to the assistant's own template question completes the original
  request: "create a small linux VM", then "alpine mini", gives a small Alpine VM.
  The answer is not re-checked for intent.
- A short assent with no digits builds the plan shown, through the same path as
  the **Build** button: fresh inventory, store re-check, `vm.create` as the
  administrator who typed it. "yes but 16 GB" or "yes 16" never builds.
- A template matched by its words ("alpine mini") is never refused as off-topic.
Requests that are not about creating a VM get a fixed refusal. Stop, shut down,
restart, delete and similar verbs (EN/FR/JA) are refused without a model call
unless a strong creation word (create, new, crée, 作) is present.

### What zero-shot Laya is good at here (measured 2026-12-05)

| Question | Result |
|---|---|
| Intent, create or other | 9 of 10 right; the miss ("shut down the build VM") is now caught by the verb rule |
| Template when the OS or template is named | 11 of 11 right |
| Template from a purpose only ("building RPMs" to an AlmaLinux build template) | 3 of 7, with confidence up to 0.97 when wrong, whatever the option wording |
| Size class from vague words | 8 of 10 |

So Laya never chooses the template silently: it only orders the question. The
same answers came from stock fp32 loading and from the low-memory launcher, so
the loader does not change decisions.

### Out of scope for v1: choosing a template from a purpose

A request that gives only a purpose ("a VM for building RPMs") does not get a
template picked for it. The assistant asks which template to use, with Laya's
two best guesses first, and the administrator names one. This was decided on
2026-12-06 after the 3 of 7 result above.

What does work without asking: a template named in the request, distinctive
words shared with exactly one template's name or description (so a description
such as "RPM build host" lets "rpm" match), or a pool with one usable template.
Template descriptions are therefore the way to make purpose words match today.

Doing better later needs either a tuned Laya head (`laya-typed-decisions`,
fine-tuning on template choices) or a small local generative model. Neither is
part of v1.

v1 supports templates with **exactly one disk**. Stock templates without a disk
are not offered (no install media in the schema yet).

## Safety properties

- Only XO administrators reach any assistant method. The browser sends text and
  an opaque proposal ID, never identity, inventory or a specification.
- The store validates every proposal against inventory read by xo-server, and
  validates again at approval with a fresh read. Quotas and expiry apply.
- Creation calls XO's own `vm.create` with the approver's connection, so XO's
  permission checks and API log apply. The VM is created halted.
- Creation is on by default (`"live_creation": true`, decided 2026-12-07). Set it
  to `false` for dry runs only. Turning it off blocks building plans that were
  proposed live, from the button or from chat.
- The VM is created halted, so the store checks that a host could hold it
  (total memory), not that the memory is free right now.
- The audit table records the request, the approved spec, the approver and the
  created VM ID or the failure reason.
- Laya listens on loopback only, with a bearer key readable by root and the
  service user. The engine refuses any non-loopback URL.

## Installing on an appliance

```bash
# The appliance VM needs 3 GiB of memory first.
dnf install python3.12 ./xoa-hl-assistant-*.rpm
/usr/libexec/xoa-hl/assistant/xoa-hl-laya-setup      # venv from the hash lock, checkpoint, key, unit
systemctl enable --now xoa-hl-laya
systemctl restart xo-server                          # loads the /xoa-hl-assistant mount
```

The setup downloads about 1.9 GB once (PyPI, download.pytorch.org, Hugging
Face), verifies every file against `SOURCES/laya/requirements.lock` and
`SOURCES/laya/checkpoint.sha256`, and installs the unit. The package itself
installs no active service. Then, in XO: **New > VM assistant**, turn it on.
The assistant builds VMs once you confirm. For dry runs only, set
`"live_creation": false` in `/etc/xoa-hl/assistant.json`. An appliance that
already has that file keeps its own value on upgrade.

## Memory: the appliance needs 3 GiB

An appliance that runs the assistant must have **3 GiB** of memory (decided
2026-12-06). The default 2 GiB appliance is not supported with Laya:
`xoa-hl-laya-setup` stops if the guest reports less than about 2.5 GiB, unless
`XOA_HL_LAYA_ALLOW_LOW_MEMORY=1` is set. Without the assistant, 2 GiB is still
enough.

Measured 2026-12-05 on a Dev host twin: XOA-HL image
`xoa-image-20261125-e32e480`, 2 vCPU (i7-2720QM, AVX only), xo-server running,
multilingual checkpoint at revision `55cf4c4e`.

| Loading | Resident | Per request | Result on 2 GiB |
|---|---|---|---|
| Stock laya-serve (fp32) | over 1.37 GB while loading | n/a | OOM-killed, restart loop. xo-server survived (Laya has OOMScoreAdjust=800) |
| bf16 weights everywhere | about 1.0 GB | 45 to 53 s | fits, too slow (bf16 matmul on AVX-only CPU) |
| **Mapped bf16 embedding + fp32 encoder** (`xoa-hl-laya-serve.py`) | 925 MB anonymous + 305 MB file-backed | **1.6 s warm** (engine turn 1.8 s) | fits, about 330 MB left for the rest |

The shipped launcher is the third row. It is the stock `laya-serve` with a
different weight loader: the 256k-token embedding table stays bf16 and mapped
from the verified checkpoint file, everything else is fp32. Laya still checks
the checkpoint digests before loading.

On 2 GiB that leaves too little for xo-server under load, hence 3 GiB. If
memory still runs short, the kernel kills Laya first; the engine then reports
that the decision model did not answer and uses explicit details only.

## CPU instruction sets

In a Xen guest on a CPU without AVX-512 (the Dev host's i7-2720QM, AVX only),
MKL inside torch still picked its AVX-512 cosine kernel and laya-serve died on
SIGILL on its first request (found 2026-12-06). torch's own dispatch was right
(`DEFAULT`). The launcher now sets `MKL_ENABLE_INSTRUCTIONS` from the flags the
kernel reports in `/proc/cpuinfo` (AVX512, AVX2, AVX or SSE4_2) before torch
loads, unless the variable is already set.

## Live creation test (2026-12-06, Dev host)

Appliance at 3 GiB, Dev host registered in XO, `live_creation` on for the test:

| Step | Result |
|---|---|
| "Create an alpine VM named epic80-live-1 with 1 vCPU and 512 MB of RAM" | proposal in 1.2 s, mode `live` |
| Approve | VM created in 1.6 s through XO `vm.create`: halted, 1 vCPU, 512 MiB, 1 GiB disk cloned on the template SR, management network, tag `xoa-hl-assistant`, XO creation record with the approver |
| Audit table | `approved` then `created` events with the approver, the request and the VM ID |
| Same request again | refused before approval: `name_collision` |
| Approve the same proposal again | refused, still one VM |
| French purpose request ("compiler des RPM") | template `almalinux-9-build` from the word "rpm" in its description, Laya size "tiny" at 0.74 |
| Full host (about 37 MB free) | refused before approval: `no_feasible_host` |

The test VM was deleted afterwards and `live_creation` set back to off.

## Tests

`tests/test-assistant-laya-engine.py` (parsing in three languages, decisions,
fallbacks, Laya client limits, live store lifecycle), `test-assistant-bridge.mjs`,
`test-assistant-page.mjs`, `test-assistant-ui.mjs`. No model is needed: Laya is
faked. `.github/workflows/dev-assistant-artifact.yml` builds unsigned test RPMs
on the epic branch when a commit message contains `[artifact]`; it never
releases or publishes.
