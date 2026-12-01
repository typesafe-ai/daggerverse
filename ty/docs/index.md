---
icon: lucide/rocket
title: Type check uv workspaces
description: Type check the uv workspaces that install ty, one Dagger check per workspace.
---

# Type check uv workspaces with ty

The `ty` Dagger module runs [ty](https://docs.astral.sh/ty/) on each uv
workspace that installs ty. It builds each workspace's environment with the
[`uv`](https://daggerverse.docs.typesafe.ai/uv/) module first, so ty resolves
the workspace's imports.

## Install the module

```console
$ dagger install github.com/typesafe-ai/daggerverse/ty
```

## Add ty to your uv workspace

The module checks the uv workspaces whose `uv.lock` locks ty. The environment
must install ty, so add it to a dependency group that the environment installs,
such as `dev`:

```console
$ uv add --group dev 'ty>=1'
```

The module needs ty 1.0.0 or later, and fails on a workspace that locks an
older ty.

To install ty from another group, add that group to the `groups` setting. See
the [module settings](reference.md#module-settings).

## Run the checks

Each uv workspace gets its own `ty/workspaces/check`, a generator that runs
`ty check --fix` in the workspace's root directory. Dagger runs it as the check
`ty/workspaces/check/stale`, which fails on an error ty can't fix and while a
fix is left to apply. Run every workspace's check:

```console
$ dagger check --ty
```

The checks run in parallel. To check one workspace, pass its path relative to
the workspace root:

```console
$ dagger check --ty --ty-workspace=services/api
```

## Apply ty's fixes

ty fixes some diagnostics itself, such as unused `ty: ignore` comments. To
write its fixes into your working tree:

```console
$ dagger generate --ty -y
```

The generator fails, and applies no fix, while an error ty can't fix remains.
Fix that error, or record it in a baseline, and run it again.

## Adopt ty in an existing codebase

A [baseline](https://docs.astral.sh/ty/reference/configuration/#baseline)
records the diagnostics a codebase already has, and the check then fails only
on new ones. Name the baseline file in the workspace's ty configuration:

```toml title="pyproject.toml"
[tool.ty]
baseline = "ty-baseline.json"
```

Then record the current diagnostics. This runs ty in the same environment the
check uses and writes the baseline file into your working tree:

```console
$ dagger -c 'ty | workspaces | get . | update-baseline | export --path .'
```

Run it again after fixing errors to drop their entries from the baseline. ty's
baselines are in preview, so the file format may change between ty releases.

The Dagger docs explain [how to select collection items](https://docs.dagger.io/using/checking/#select-collection-items).
