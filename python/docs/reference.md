---
icon: lucide/book-open
title: Reference
description: The checks and settings of the python Dagger module.
---

# Reference

## Checks

| Check | Runs | One per |
| --- | --- | --- |
| `python/ruff/check` | The [ruff](../ruff/) module's `check` generator | Workspace |
| `python/ruff/format` | The [ruff](../ruff/) module's `format` generator | Workspace |
| `python/uv/audit` | The [uv](../uv/) module's `audit` generator | uv workspace |
| `python/deptry/check` | The [deptry](../deptry/) module's check | Python project |
| `python/pyrefly/check` | The [pyrefly](../pyrefly/) module's check | uv workspace that installs pyrefly |
| `python/ty/check` | The [ty](../ty/) module's `check` generator | uv workspace that installs ty |
| `python/tach/check` | The [tach](../tach/) module's check | Project with a `tach.toml` |
| `python/zensical/check` | The [zensical](../zensical/) module's check | `zensical.toml` |

Each collection takes a selection flag, named after the module and the item:

| Flag | Selects |
| --- | --- |
| `--python-uv-workspace=<path>` | A uv workspace, by the directory of its `uv.lock` |
| `--python-deptry-project=<path>` | A Python project, by the directory of its `pyproject.toml` |
| `--python-pyrefly-workspace=<path>` | A uv workspace |
| `--python-ty-workspace=<path>` | A uv workspace |
| `--python-tach-project=<path>` | A project, by the directory of its `tach.toml` |
| `--python-zensical-project=<path>` | A docs site, by the directory of its `zensical.toml` |

Paths are relative to the workspace root. The workspace root itself is `.`.

## Skip checks

`[modules.python.check]` in `dagger.toml` takes a `skip` list of checks to
leave out. A tool's name skips all of its checks:

```toml title="dagger.toml"
[modules.python.check]
skip = ["tach", "ruff/format"]
```

## Project settings

Each tool reads its project settings itself, from its
`[tool.typesafe_daggerverse.<tool>]` table in the project's `pyproject.toml`.
See each module's docs.

## Module settings

Set the module's settings in `dagger.toml`, under `[modules.python.settings]`.
`exclude` applies to every tool. Each other setting is a setting of one
tool's module, prefixed with the tool's name: `deptryArgs` is the deptry
module's `args`. Its default and meaning are that module's.

| Setting | Module setting |
| --- | --- |
| `exclude` | Every tool's `exclude`. The tool's own `<tool>Exclude` adds to it. |
| `ruffCtr`, `ruffVersion`, `ruffExclude` | [ruff](../ruff/): `ctr`, `version`, `exclude` |
| `uvExclude`, `uvUpgradeStrategy`, `uvAuditCooldown`, `uvAuditConcurrency`, `uvAuditExclude`, `uvAuditBaseContainer` | [uv](../uv/): `exclude`, `upgradeStrategy`, `auditCooldown`, `auditConcurrency`, `auditExclude`, `auditBaseContainer` |
| `uvCache` | The `uvCache` of [uv](../uv/), [pyrefly](../pyrefly/) and [ty](../ty/) |
| `deptryExclude`, `deptryGroup`, `deptryArgs`, `deptryBaseContainer` | [deptry](../deptry/): `exclude`, `group`, `args`, `baseContainer` |
| `pyreflyExclude`, `pyreflyGroups`, `pyreflyExtras`, `pyreflyAllExtras`, `pyreflyNoInstallPackages`, `pyreflyArgs`, `pyreflyBaseContainer` | [pyrefly](../pyrefly/): `exclude`, `groups`, `extras`, `allExtras`, `noInstallPackages`, `args`, `baseContainer` |
| `tyExclude`, `tyGroups`, `tyExtras`, `tyAllExtras`, `tyNoInstallPackages`, `tyArgs`, `tyBaseContainer` | [ty](../ty/): `exclude`, `groups`, `extras`, `allExtras`, `noInstallPackages`, `args`, `baseContainer` |
| `tachExclude`, `tachGroup`, `tachArgs`, `tachBaseContainer` | [tach](../tach/): `exclude`, `group`, `args`, `baseContainer` |
| `zensicalExclude`, `zensicalGroups`, `zensicalExtras`, `zensicalStrict`, `zensicalBaseContainer` | [zensical](../zensical/): `exclude`, `groups`, `extras`, `strict`, `baseContainer` |

ruff and zensical always leave out `**/.git`, as their modules do by default.

```toml title="dagger.toml"
[modules.python.settings]
exclude = ["**/tests/_packages/**"]
deptryArgs = ["--per-rule-ignores", "DEP002=uvicorn"]
pyreflyAllExtras = false
```
