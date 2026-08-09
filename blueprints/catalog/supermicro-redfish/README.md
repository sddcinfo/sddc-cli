# supermicro-redfish blueprint

Drive any Supermicro (or other vendor-neutral DMTF Redfish 1.4+) BMC
through the Dell Automation Platform (DAP) orchestrator. Uses the
installed `ansible-plugin` to run `community.general.redfish_*`
modules directly against the BMC's standard Redfish endpoints.
Verified end-to-end against console-node1 (10.10.1.11) on 2026-05-20 -
returned full Supermicro SYS-E200-8D inventory + power state.

## Why this exists

DAP's stock Compute onboarding wizard validates a Dell-format service
tag client-side and refuses non-Dell hardware. The orchestrator's
`/api/v2/endpoints` enum is `{storage, vcenter, kubernetes, cluster,
compute, dellPrivateCloudCluster, ai, switch}` with no
generic-Redfish or BMC type. Supermicro BMCs can't go in there.

Every Redfish 1.4+ BMC speaks the same DMTF endpoints. The installed
`ansible-plugin` can run any Ansible content; the `community.general`
collection ships vendor-neutral Redfish modules. This blueprint
composes those two facts.

## Files

- `1.0.0/service-template.yaml` - DAP blueprint (DSL 1.5)
- `1.0.0/redfish-playbook.yaml` - the Ansible playbook the plugin runs
- `1.0.0/inputs.example.yaml` - sample inputs

## One-shot onboarding (the supported path)

```
sddc dapo bootstrap-customer-admin-client # one-time
sddc dapo blueprint onboard-bmc \
    --host 10.10.1.11 \
    --deployment-id console-node1
```

This:

1. Mints a customer-org Bearer using the API client credentials from
   the encrypted age store (`DAPO_API_CLIENT_ID`, `_SECRET`, `_ORG_ID`).
2. Upserts the BMC password (`DAPO_BMC_PASSWORD` in the age store) as
   an encrypted DAP Secret named `dapo_bmc_password`. The plaintext
   value never crosses the deployment-input boundary.
3. Tars + uploads `1.0.0/` to the orchestrator if not already there.
4. Creates a deployment whose inputs contain only the secret KEY name
   (`bmc_password_secret_key: dapo_bmc_password`), never the value.
5. Runs the `install` workflow, which drives the Ansible playbook
   inside the orchestrator's mgmtworker pod against the BMC's Redfish
   root.
6. Polls until the execution terminates and prints the captured
   Redfish facts (Manufacturer, Model, BIOS version, PowerState, etc.)
   with substring-matched secret keys redacted at the CLI layer.

A fresh deployment provisions an ansible-core venv + `community.general`
collection inside mgmtworker on first run (8-15 min cold);
subsequent runs reuse the venv and finish in 30-90s.

## Run individual ops after onboarding

```
sddc dapo blueprint deploy \
    --deployment-id console-node1 \
    --workflow reload_ansible_playbook \
    --inputs '{"action":"power_on"}'
```

Action values supported by the playbook: `get_systems`, `get_managers`,
`get_chassis`, `power_on`, `power_off`, `power_forceoff`,
`power_restart`, `graceful_restart`, `set_boot_dev_pxe`,
`set_boot_dev_hdd`, `set_boot_dev_cd`.

## Secrets contract

The whole flow keeps secrets in encrypted-at-rest channels end-to-end:

| Secret | Stored in | Travels via |
|--------|-----------|-------------|
| `DAPO_API_CLIENT_SECRET` (customer-org admin) | age-encrypted `.credentials.env.age` | httpx body to portal `/api/v1/oidc/token` (not in argv) |
| `DAPO_BMC_PASSWORD` (BMC console password) | age-encrypted `.credentials.env.age` | httpx body to orchestrator `/api/v3.1/secrets/dapo_bmc_password` (not in argv) |
| Bearer JWT | in-memory (httpx Client cookie jar) | `Cookie: session.id=<jwt>` header |
| BMC password (deployment-time) | DAP Secret store (encrypted server-side) | `{ get_secret: ... }` evaluated at execution |

No secret is ever passed on the command line. No secret is ever echoed
to stdout. Cleanup is automatic: dropping the deployment removes the
secret reference; rotating `DAPO_BMC_PASSWORD` and re-running
`onboard-bmc` updates the encrypted DAP Secret in place.

## DAP API contract notes

Auth gotchas codified by the CLI so an operator doesn't trip them:

- **Bearer tokens MUST be sent via `Cookie: session.id=<jwt>`**, NOT
  `Authorization: Bearer <jwt>`. The orchestrator session-svc
  base64-decodes the raw Authorization header value and trips at the
  space inside `Bearer `.
- **Blueprint upload is multipart** - `params` (JSON form field with
  `{"application_file_name", "visibility"}`) + `blueprint_archive`
  (file). Anything else 422s with "Validation error on field: params"
  or 400s with "Either blueprint revision archive as a request body..."
- **The plaintext client_secret** returned by `generate-secret`
  contains `+` / `/` / `=`; mint requests must URL-encode the body
  (httpx handles this when the body is a dict).

## Blueprint authoring notes

- The DAP ansible-plugin's `dell.nodes.ansible.Executor` derives from
  `dell.nodes.Root`, but the plugin yaml does NOT declare that base
  type - every consuming blueprint must declare it inline:

  ```yaml
  node_types:
    dell.nodes.Root: {}
  ```

- Its lifecycle operations are bound to `dell.interfaces.lifecycle`
  (precreate / start / poststart / delete), so a blueprint that wants
  the standard `install` / `uninstall` workflows to drive the playbook
  must wire bindings on the standard lifecycle interface with the full
  playbook-inputs map passed via `{get_property: [SELF, ...]}`. The
  blueprint here is the reference.
- `tosca_definitions_version: cloudify_dsl_1_5` is the DSL token name
  baked into the DAP orchestrator parser. The wider product surface is
  DAP / NEO, but the DSL identifier itself cannot be renamed.
- Blueprint YAML must be ASCII-only. The DAP parser rejects non-ASCII
  bytes with "illegal characters in line: N, column: M".
