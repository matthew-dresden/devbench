# devbench/infra

Per-developer remote-EC2 provisioning for the devbench toolchain.

- **Architecture:** [`docs/architecture.md`](docs/architecture.md)
- **Operator runbook:** [`docs/operator-runbook.md`](docs/operator-runbook.md)
- **Make targets:** see `devbench/Makefile` (`ec2-*`)

## Subtree layout

```
infra/
├── terraform/modules/         # network, ec2-dev-instance, state-bucket
├── terragrunt/                # root + _env + network singleton + instances/<owner>
├── ansible/                   # bootstrap.yml + 9 roles (base, languages, infra-tools,
│                              # docker, git-auth, claude-cli, kanon-cli, workspace,
│                              # devbench-sessions)
├── ssh/config.template        # operator's local ~/.ssh/config snippet for SSM tunnel
└── docs/                      # architecture + runbook
```

## Quickstart (existing operator)

```bash
export DEVBENCH_OWNER_EMAIL=<your-email>
export DEVBENCH_LINUX_USER=<your-linux-username>
export DEVBENCH_KEY_NAME=<your-aws-keypair-name>
export DEVBENCH_SSH_KEY=$HOME/.ssh/<your-aws-keypair-private-key>
export DEVBENCH_GITHUB_SSH_KEY=$HOME/.ssh/<your-github-private-key>
source shell.env                  # exports GH_TOKEN
aws sso login --profile devbench-remote

make ec2-secrets-sync             # one-time: upload GH_TOKEN + SSH key to AWS Secrets Manager
make ec2-init
make ec2-apply                    # provisions VM; cloud-init only does minimal user setup
make ec2-bootstrap                # SSH-over-SSM: scp playbook + run ansible (~3 min)
make ec2-ssh                      # connect
```

The split between `ec2-apply` (terraform) and `ec2-bootstrap` (ansible push)
keeps cloud-init minimal so the playbook can stay in a private repo and pull
operator-specific secrets via the EC2's IAM instance role.

## Terraform provider pin

Providers are pinned to versions published before 2026-12-05 until the owner
lifts the pin (decision of 2026-12-11 after HashiCorp advisory HCSEC-2026-64).

- Every directory under `terraform/modules/` is initialised by the
  `infra-validate` workflow, so each one declares an exact `version = "= X.Y.Z"`
  for every provider and commits a `.terraform.lock.hcl` beside it. The
  `network` and `ec2-dev-instance` modules are also consumed by Terragrunt
  units. The units (`terragrunt/network`, `terragrunt/instances/_template`)
  commit their own lock file; Terragrunt copies it into its working directory on
  `init`. An operator leaf, in repo (`terragrunt/instances/<slug>`, gitignored)
  or out of repo (`$DEVBENCH_INSTANCES_DIR/<slug>`), needs a copy of the
  template's lock file next to its `terragrunt.hcl`.
- Lock files hold `h1:` and `zh:` hashes for linux_amd64, linux_arm64,
  darwin_arm64 and darwin_amd64. Generate them without cloud credentials and
  without running a provider, with a Terraform CLI that predates the advisory:
  `terraform providers lock -platform=linux_amd64 -platform=linux_arm64
  -platform=darwin_arm64 -platform=darwin_amd64` in a scratch copy of the
  directory, then copy the `.terraform.lock.hcl` back. Do not commit
  `.terraform/`.
- `terraform/provider-checksums.json` records the registry publish time and the
  official `SHA256SUMS` entries of every pinned version. After changing a pin
  or a lock file, run `python3 tools/tf_provider_pin_guard.py --refresh`
  (online) to rebuild it, then `python3 tools/tf_provider_pin_guard.py`
  (offline) to check the repository. The same check runs in
  `tests/unit/test_tf_provider_pin_guard.py` as part of `make test`.
- To change a pin, edit the constraint in every module that declares it,
  regenerate the lock files, refresh the table, and review the new version's
  publish time. The guard fails if a lock names a version published on or after
  the cutoff stored in the table.
- To lift the pin, the owner changes the `cutoff` in
  `terraform/provider-checksums.json` (or retires the guard and its test), then
  moves the constraints and locks to the wanted versions as above.
