# User guide

The console is a single page served by the API at the root URL. It has no build step and no
external dependencies, so it works on an air-gapped LAN.

---

## Roles

| Permission | viewer | operator | approver | admin |
|---|---|---|---|---|
| read hosts, patches, repositories, audit | ✓ | ✓ | ✓ | ✓ |
| enrol hosts, edit groups, refresh inventory | — | ✓ | — | ✓ |
| request a patch run (plan) | — | ✓ | ✓ | ✓ |
| approve or reject a run | — | — | ✓ | ✓ |
| sync repositories | — | ✓ | ✓ | ✓ |
| add/edit/delete repositories, purge cache | — | — | — | ✓ |
| manage users, instance settings | — | — | — | ✓ |

Buttons you do not have permission for are disabled with a tooltip naming the missing
permission and your role — the API would refuse the same action with `403 missing permission`.

A **production** group adds the two-person rule on top: a run requested by one person must be
approved by another. Both steps are audited.

---

## Dashboard

Fleet counts (hosts, needing updates, pending approvals, live snapshots), hosts by state,
the approval queue, runs in flight with their live log, and recent activity from the audit
trail. Everything links through to the object it describes.

---

## Hosts

| Action | Where | Notes |
|---|---|---|
| Open details | click the hostname | inventory, agent version, last report, package health |
| **Plan patch** | row button | plans a run for this host; needs `patch:request` |
| **Refresh inventory** | drawer | the agent refreshes package metadata (`apt-get update`) and reports within 60 s |
| **Rename** | drawer | display alias only — the agent keeps reporting the real hostname |
| **Move to group** | drawer | group decides the two-person rule |
| **Put on hold** | drawer | freezes patching for this host; plans and schedules skip it |
| **Re-enrol agent** | drawer | issues a new single-use token; the old key stops working |
| **Delete host** | drawer | refuses while runs are open; `force` cancels them first |

Badges worth knowing:

- **awaiting report** — enrolled but the agent has never checked in
- **needs repair** — the agent reports a dirty package database (`dpkg --audit`); runs will
  refuse until it is fixed
- **on hold** — patching is frozen for this host

Hosts only report what their own package metadata knows. If *Updates* looks stale, press
**Refresh inventory**: the agent runs `apt-get update` first, then reports.

---

## Planning and approving a run

1. **Hosts → Plan patch**. The console asks whether to plan security updates only or all
   pending updates. Security-only is the right first run: fewer packages, shorter transaction,
   smaller blast radius.
2. The job appears in the **approval queue** with its package list. Nothing has been applied.
3. An approver opens **Details**, reads the plan, and approves or rejects. Rejection cancels
   the job; both decisions are audited.
4. On approval the agent picks the job up at its next poll (≤60 s) and streams output to
   **In flight → Live log**.
5. The result (`succeeded` / `failed` with exit code and message) replaces the stream.

A plan is **materialised once and frozen**: what you approved is what runs, even if upstream
publishes new versions in between. A version that vanishes upstream causes a loud failure, not
a silent substitution.

### When something goes wrong

| Symptom | Meaning |
|---|---|
| `failed · exit 100` | apt/dnf refused (lock, dirty dpkg, unmet dependency) — open the log |
| `failed — cannot roll back … no longer offered` | the older build has been superseded upstream |
| `running` with an empty log for 15 min | watchdog marks it failed with the reason; check the agent on the host |
| `blocked` items in the plan | the pinned snapshot does not contain that version — they are skipped, not installed |

### Rollback

**Patches → a completed run → Rollback** creates a *new* job that installs exactly the versions
that run replaced, pinned to the previous snapshot when one exists. It still needs approval.

Rollback is honest about its limits: if the repositories no longer offer the older build it
fails with `no longer offered` rather than installing something close. Put the host **on hold**
after a rollback, or the next scheduled run will simply re-apply the patches.

---

## Schedules

Settings → **Schedules** (requires `patch:write`-level access, i.e. operator or admin).

| Field | Notes |
|---|---|
| Cron | five fields, **server local time** — `0 2 * * 6` is 02:00 Saturday |
| Scope | all hosts, or one group |
| Security only | plan only security updates |
| Require approval | keep the gate; unchecking auto-approves at run time |
| Reboot policy | never / if required / always |
| Maintenance window | start and end `HH:MM`; the operator's intent, shown in the table |
| Enabled | disabled schedules keep their history and never fire |

**Run now** executes a schedule immediately through the same code path as the scheduler, which
is the honest way to test one without waiting for Saturday. Schedules that already produced runs
cannot be deleted — disable them instead, so the audit trail stays intact.

The scheduler ticks every 60 s and recomputes each cron, so an edit takes effect without a
restart. If the server is powered off during a schedule's window, that run simply does not
happen — the next tick after it comes back evaluates the next matching time.

---

## Repository plane

**Repositories → Add repository** creates one of two kinds:

| Mode | What it does | Use when |
|---|---|---|
| `proxy-cache` | serves `/repo/<slug>/`, fetching from upstream on demand, storing what it serves, evicting LRU at `PF_CACHE_MAX_BYTES` | default: saves bandwidth and disk without pre-downloading a distro |
| `mirror` | pulls a full snapshot of the suite | you need offline capability (currently unproven end to end) |

Both modes publish at the same path, so switching never changes a host's `sources.list`.

**Point a host at it.** Add the generated `deb` line. To make PatchForge the only source (no
internet dependency for patching), move the distribution's own sources aside:

```bash
mkdir -p /root/apt-backup
mv /etc/apt/sources.list.d/ubuntu.sources /root/apt-backup/ 2>/dev/null
cat > /etc/apt/sources.list.d/00-patchforge.list <<'EOF'
deb http://192.168.1.20:8080/repo/ubuntu-noble/ noble main restricted universe
deb http://192.168.1.20:8080/repo/ubuntu-noble-updates/ noble-updates main restricted universe
deb http://192.168.1.20:8080/repo/ubuntu-noble-security/ noble-security main restricted universe
EOF
apt-get clean && apt-get update
```

Rollback of the source change is the reverse `mv`.

Why the `00-` prefix matters: apt picks the **first** source that carries a version when
several do, and files load in name order. Pinning (`Pin: origin`) decides the *version*, not
the *source* — a pin showing priority 1001 in `apt-cache policy` does not prove bytes came from
the cache.

**Purge cache** empties one cache (audited; every byte is re-fetchable). Each card shows size,
ceiling, oldest entry, hits/misses and *upstream traffic avoided*.

---

## Settings

| Tab | Contents |
|---|---|
| **General** | instance name, public base URL (what generated commands point at) |
| **Users** | accounts, roles, disable, **reset password**, change your own |
| **Groups & enrolment** | create/edit/delete groups, arm the two-person rule, per-group *Add host*, outstanding enrolment tokens |
| **Schedules** | cron editor, windows, reboot policy |
| **Repository defaults** | placeholders for future global defaults; per-repository settings live on the repository |

Deleting a group is refused while any host or schedule refers to it — the message names the
counts. That is deliberate: silently orphaning either changes what a schedule patches.

---

## Audit trail

Every mutation is appended to a hash-chained log: `entry_hash = sha256(prev_hash + canonical(entry))`.
Deleting, editing or reordering a row breaks every later hash, and **Verify hash chain** names
the first bad entry.

Each row answers who / what / where: actor email and role, severity, a human summary, the
affected entity by name, HTTP method and path, client IP, and the before/after diff. Click a row
to expand the detail; **Export CSV** gives you the current filtered view.

Filters: severity, action prefix (`patch.job`, `repo.`, `host.`), free text across summary,
entity, path and the JSON payloads.

---

## Keyboard and other conveniences

- `Esc` closes a dialog; clicking the backdrop does too
- the console is served from the API, so it survives a refresh mid-run; the job keeps going
- copy buttons fall back to `document.execCommand` because `navigator.clipboard` requires a
  secure context, and internal deployments are often plain HTTP
