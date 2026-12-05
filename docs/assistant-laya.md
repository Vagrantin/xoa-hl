# VM assistant with Laya (xcp-hl#80)

The assistant turns a plain-language request into a VM proposal, and creates the
VM only after an administrator approves it. Everything runs on the XOA-HL
appliance: no hosted model, no outside call at request time.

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
  B->>X: decideProposal(id, approve)
  X->>X: fresh inventory, store re-checks the frozen spec
  X->>X: vm.create on the approver's own XO connection (live mode only)
  X->>S: record created VM id or failure
```

Decision order in the engine (`SOURCES/xoa-hl-laya-engine.py`):

| Field | Source, first match wins |
|---|---|
| Template | named in the request; distinctive words shared with one template's name or description ("rpm", "alpine"); the only usable template; otherwise **ask**, listing Laya's top two first |
| vCPU, RAM | explicit numbers; size words; Laya size (0.6 or more); the template's own values. Size classes are clamped to the largest host |
| Disk | explicit size, never below the template disk (raised, and said so) |
| Network | named in the request; the management network; first reachable |
| Storage | named in the request; the template disk's SR (fast clone); most free space |
| Name | `named X`, `appelée X`, `名前はX`, or quoted; otherwise `<template>-NN`, unique in the pool |

Follow-ups such as "yes but 16 GB of RAM" change the previous proposal. A bare
"yes" points to the Approve button: approval is never taken from chat text.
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
the loader does not change decisions. Purpose matching needs either a tuned
Laya head (`laya-typed-decisions`, fine-tuning) or a small generative model.

v1 supports templates with **exactly one disk**. Stock templates without a disk
are not offered (no install media in the schema yet).

## Safety properties

- Only XO administrators reach any assistant method. The browser sends text and
  an opaque proposal ID, never identity, inventory or a specification.
- The store validates every proposal against inventory read by xo-server, and
  validates again at approval with a fresh read. Quotas and expiry apply.
- Creation calls XO's own `vm.create` with the approver's connection, so XO's
  permission checks and API log apply. The VM is created halted.
- Live creation is a separate setting (`live_creation`). With it off, approval
  records a dry run, as before. Turning it off blocks approval of plans that
  were proposed live.
- The audit table records the request, the approved spec, the approver and the
  created VM ID or the failure reason.
- Laya listens on loopback only, with a bearer key readable by root and the
  service user. The engine refuses any non-loopback URL.

## Installing on an appliance

```bash
dnf install python3.12 ./xoa-hl-assistant-*.rpm
/usr/libexec/xoa-hl/assistant/xoa-hl-laya-setup      # venv from the hash lock, checkpoint, key, unit
systemctl enable --now xoa-hl-laya
systemctl restart xo-server                          # loads the /xoa-hl-assistant mount
```

The setup downloads about 1.9 GB once (PyPI, download.pytorch.org, Hugging
Face), verifies every file against `SOURCES/laya/requirements.lock` and
`SOURCES/laya/checkpoint.sha256`, and installs the unit. The package itself
installs no active service. Then, in XO: **New > VM assistant**, turn it on.
Set `"live_creation": true` in `/etc/xoa-hl/assistant.json` to let approval
create the VM.

## Memory on the 2 GiB appliance (measured 2026-12-05)

Dev host twin: XOA-HL image `xoa-image-20261125-e32e480`, 2 vCPU (i7-2720QM,
AVX only), 2 GiB, xo-server running. Multilingual checkpoint at revision
`55cf4c4e`.

| Loading | Resident | Per request | Result |
|---|---|---|---|
| Stock laya-serve (fp32) | over 1.37 GB while loading | n/a | OOM-killed, restart loop. xo-server survived (Laya has OOMScoreAdjust=800) |
| bf16 weights everywhere | about 1.0 GB | 45 to 53 s | fits, too slow (bf16 matmul on AVX-only CPU) |
| **Mapped bf16 embedding + fp32 encoder** (`xoa-hl-laya-serve.py`) | 925 MB anonymous + 305 MB file-backed | **1.6 s warm** (engine turn 1.8 s) | fits, about 330 MB left for the rest |

The shipped launcher is the third row. It is the stock `laya-serve` with a
different weight loader: the 256k-token embedding table stays bf16 and mapped
from the verified checkpoint file, everything else is fp32. Laya still checks
the checkpoint digests before loading.

It is tight. If xo-server needs the memory, the kernel kills Laya first; the
engine then reports that the decision model did not answer and uses explicit
details only. A 3 GiB appliance removes the pressure.

## Tests

`tests/test-assistant-laya-engine.py` (parsing in three languages, decisions,
fallbacks, Laya client limits, live store lifecycle), `test-assistant-bridge.mjs`,
`test-assistant-page.mjs`, `test-assistant-ui.mjs`. No model is needed: Laya is
faked. `.github/workflows/dev-assistant-artifact.yml` builds unsigned test RPMs
on the epic branch when a commit message contains `[artifact]`; it never
releases or publishes.
