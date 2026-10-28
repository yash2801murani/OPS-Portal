# Standard Operating Procedure: Deployment Request Process
**Arya FinGroup-Ops Portal**
Owner: DevOps Team | Applies to: Dev, DevOps, Admin, and any requesting stakeholder
Confidential - Internal Use Only

---

## 1. Purpose

This SOP defines the standard process for requesting, reviewing, and executing any deployment to the trading servers, using the Deployment Requests feature in the Arya FinGroup-Ops Portal. It exists so that every deployment — regardless of who originally asked for it — is raised, reviewed, and recorded the same way, keeping every server's history accurate and auditable.

## 2. Scope

Applies to every deployment of AdminUI, TraderUI, Gateway, or Backend components to any server in the Server Inventory, and to every person who can trigger such a request: Dev, DevOps, and Admin roles in the Portal, as well as any deployment need raised by management or other stakeholders outside these teams (see Section 5).

## 3. Roles and Responsibilities

| Role | Responsibility in this process |
|---|---|
| **Dev** | Raises the Deployment Request with complete, accurate information whenever a deployment is needed — whether it's their own work or on behalf of someone else (see Section 5). |
| **DevOps** | Reviews every incoming request, Accepts or Rejects it, performs the actual deployment once accepted, and marks it Done in the Portal so it is recorded against the correct server(s). |
| **Admin** | Has the same capabilities as both Dev and DevOps for this process, and owns the Server Inventory and user access that the process depends on. |

## 4. Standard Procedure

Every deployment — big or small, planned or urgent — follows these steps. No deployment should be carried out by directly SSHing into a server without a corresponding request on record, except where Section 6 applies.

**Step 1: A deployment need is identified**
This can come from a dev's own work, a sprint/release plan, a bug fix, or a request from outside the Dev/DevOps team (see Section 5 if so).

**Step 2: Dev raises a Deployment Request in the Portal**
Under Deployment Requests → New Request, the dev fills in all of the following before submitting (see Section 5.1 for the exact field-by-field checklist):
- One or more target servers
- A single Deployment Date & Time for the whole request
- Every component being deployed (AdminUI / TraderUI / Gateway / Backend), each with its own version or branch/commit details
- Whether the deployment includes a configuration file change, and if so, the exact file(s) and their full new content
- A clear comment per component, plus one overall comment explaining the purpose of the deployment

**Step 3: DevOps reviews the request**
DevOps checks the request on the Deployment Requests page and either Accepts it, or Rejects it with a reason if something is missing, unclear, or not appropriate to run yet. A rejected request should be corrected and resubmitted by the requesting dev, not worked around outside the Portal.

**Step 4: DevOps performs the deployment**
Once accepted, DevOps carries out the actual deployment — using the Run Deployment console for a live SSH session where applicable, or following the request's instructions manually. Any deviation from what was requested (different branch, different server, etc.) should be reflected back into the request/records, not left undocumented.

**Step 5: DevOps marks the request as Done**
This is the final step and must not be skipped: marking a request Done is what writes the real Deployment record(s) for every server/component involved, so it shows up correctly on the Deployments and Deployment History pages. A deployment that was carried out but never marked Done is, as far as the Portal and anyone checking history is concerned, undocumented.

## 5. Special Case: Requests From Outside Dev/DevOps

Deployment needs do not only come from within the Dev/DevOps team — they can be raised directly by higher management, business stakeholders, or other departments (for example: a trading desk asking for a config change, or a manager asking for a version to go live by a certain time).

> **Rule:** Whenever a deployment is requested by anyone outside the Dev/DevOps team, it still must go through this same process — it is never carried out directly, and it is never skipped just because it came from a senior or external source. In that situation, a Dev team member must take ownership of creating the Deployment Request on that stakeholder's behalf, with complete and appropriate information, exactly as if it were their own request.

This exists specifically to protect the consistency and traceability of every server's state. If urgent or high-priority requests bypassed the Portal, the Deployment History for that server would silently fall out of date, and nobody reviewing it later — including the person who asked for the change — would be able to trust it. The process is the same for every request regardless of who asked for it; only the person doing the asking changes.

- The dev who takes ownership is responsible for gathering the correct details from the requester (server, component, version/branch, config changes, reason) before submitting — not guessing them.
- If the requester's instructions are incomplete, the dev should confirm with them before submitting, rather than submitting a request with missing or assumed information.
- The comment fields should note who the request originated from (e.g. "Requested by \<name\>, \<team/role\>") so DevOps and any future reviewer has that context.

### 5.1 Required Information Checklist

This applies to every request, regardless of who raised it or why:

| Field | Required for |
|---|---|
| Server(s) | Every request — at least one. |
| Deployment Date & Time | Every request — applies to the whole request. |
| Version | AdminUI, TraderUI, and Gateway components. |
| Branch Name, Last Commit Username, Last Commit Date/Time | Backend component. |
| Configuration Changes (file name(s) + full new content) | Only when the deployment includes a config file change — for any component. More than one file can be added per component. |
| Comment (per component) | Every component included in the request. |
| Comment (overall) | Every request — should state the reason for the deployment, and who requested it if not the submitter. |

## 6. Standard Deployment Method and Responsibility Boundaries

Deployments should normally be carried out using the standard, script-based automation flow documented on Confluence (see Section 9 — References). This keeps every deployment repeatable and consistent across servers.

> **All deployments must be executed by DevOps only.** Regardless of who raises the request (see Section 5), the actual execution of a deployment on any server must always be carried out by the DevOps team. If any other stakeholder — Dev, management, or otherwise — performs a deployment or makes a change directly on a production server outside of DevOps, and that results in an issue or a major problem on that server, DevOps is not responsible for the outcome.

> **Deployments outside the standard automation flow.** Sometimes a requirement falls outside the standard automated deployment scripts — for example, a "build only" request, or a special manual deployment needed because something is broken in a dev environment. DevOps may still choose to carry these out (exceptions are always acceptable), but DevOps is not responsible for the outcome of any deployment performed outside the standard automation script.

## 7. Local Changes on Production Servers

> **Strictly prohibited.** Leaving local (uncommitted) changes directly on a production server is strictly prohibited. Production servers must only reflect what has gone through a proper Deployment Request.

If DevOps finds local changes already present on a server while carrying out a deployment:
- DevOps may stash those changes so they do not block the regular deployment flow from proceeding as requested.
- Restoring them afterward — popping the stash and running the manual build — is **not DevOps's responsibility**. That step must be performed only by the dev who made the local changes, or another member of the Dev team.

## 8. Deployment Timing and Communication

- Deployments should be planned ahead of time, not raised at the last minute.
- Any planned deployment's request must be raised on the Arya FinGroup-Ops Portal **before 3:30 PM** on the day it is needed.
- Immediately after raising the request, a message must be sent in the **"Deployment_Arya"** WhatsApp group.
- All deployment-related queries, responses, and acknowledgements must happen only within that WhatsApp group — not through other channels.

> **Exception:** Hotfix deployments are an exceptional case and are not bound by the 3:30 PM cutoff, given their urgent nature. A request should still be raised on the Portal and communicated in the WhatsApp group as soon as possible.

## 9. References

The standard automation scripts this process relies on are documented on Confluence:

- **Backend Deployment automation script**
  https://tvishft.atlassian.net/wiki/spaces/~712020bb1d161fe09348e194eb064bf3819778/pages/605093906/Backend+Deployment+automation+script.

- **Gateway deployment using script**
  https://tvishft.atlassian.net/wiki/spaces/~712020bb1d161fe09348e194eb064bf3819778/pages/609484838/Gateway+deployment+using+script

## 10. Guiding Principles

- **One process, no exceptions** — every deployment goes through a request, review, and completion step, regardless of urgency or who asked for it.
- **Complete information over speed** — an incomplete request that has to be rejected and resubmitted costs more time than getting the details right the first time.
- **Traceability protects everyone** — a clear comment trail means anyone (including the original requester) can later see exactly what was deployed, when, why, and by whom.
- **DevOps has the final say on execution** — being accepted does not remove DevOps's judgement on timing or manner of execution; concerns should be raised via Reject rather than silently deprioritized.
- **"Done" means recorded** — a deployment is not complete, for the purposes of this process, until it is marked Done in the Portal.
- **Production stays clean** — no local changes live on a production server outside of what a deployment put there, and restoring any that are found is Dev's job, not DevOps's.
- **Plan ahead and communicate in one place** — deployments are scheduled before 3:30 PM and tracked in the Deployment_Arya WhatsApp group, except for hotfixes.
