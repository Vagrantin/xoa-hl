# Authoritative inventory contract

The proposal component in `SOURCES/xoa-hl-proposals.py` accepts version 2 and
version 3 snapshots. The XO adapter produces version 3, which adds per template
`disks` (`userdevice`, `size_bytes`, `sr_id`, or `null` when unknown), `vcpus`,
`memory_mb` and `description`, and per network `management`. With version 3 the
store rejects templates without exactly one known disk, and disks smaller than
the template disk, before anything can be approved. This contract supersedes the original
history-only fixture in the initial propose-only PR (#57).

A trusted adapter supplies `version: 2`, `complete: true`, `observed_at` in Unix
seconds, and `data` containing these arrays:

| Array | Required fields |
| --- | --- |
| `hosts` | `id`, `name`, integer `cpus`, finite nonnegative `memory_free_mb`, boolean `enabled`, boolean `running`; v3 adds `memory_total_mb` (0 when not running) |
| `srs` | `id`, `name`, finite nonnegative `free_gb`, `eligible_hosts` |
| `networks` | `id`, `name`, `eligible_hosts` |
| `templates` | `id`, `name`, `eligible_hosts` |
| `vms` | `name` for **every VM**, including old/halted VMs |

`eligible_hosts` contains host IDs, resolved by the adapter from pool, network,
attachment and template constraints. A shared SR is not available on every host
by implication. Missing placement information fails closed. Duplicate resource
names are ambiguous and rejected; IDs must be unique within each collection.
Resource names are bounded, and tags are bounded and unique.

Set completeness only after all authorized reads succeed. Stamp observation time
before the read sequence, so its duration counts toward the 30-second freshness
window. A paginated/truncated read, authorization error or missing capacity is an
error, never an empty list or zero. Do not construct this object from model/browser
input or ask a model to assert its completeness. `recent_vms` may separately enrich
history but cannot establish name uniqueness.

Preflight resolves an omitted host and stores the immutable specification plus
the selected resources' IDs. Approval rechecks freshness, complete inventory,
placement, capacity, collisions and IDs. Recreating an SR/network/template under
the same name invalidates the proposal. Upgraded databases acquire a nullable ID
column; an older pending proposal has no bindings and cannot pass approval.

The trusted conversation supervisor calls `begin_turn(owner, session, request)`
before each new request, and `revoke_turn(owner, session, turn_id, reason)` on
cancellation, disconnect or disable. Revocation is committed before acknowledging
cancellation or starting process cleanup. Every proposal carries the private
turn ID and checks it again when committing, so a late inventory read cannot
create a pending proposal after cancellation. Cleanup for a superseded turn cannot
revoke the new turn. These operations affect only that authenticated conversation.
The private token never comes from the browser or model. See
[the MCP lifecycle contract](assistant-create-mcp.md).

An adapter against the actual pinned XO, the goose approval exchange and the
human-approved live acceptance remain requirements of xcp-hl#86. Unit fixtures
validate this contract; they do not establish real appliance compatibility.
