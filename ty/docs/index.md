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
$ uv add --group dev ty
```

To install ty from another group, add that group to the `groups` setting. See
the [module settings](reference.md#module-settings).

## Run the checks

Each uv workspace gets its own `ty/workspaces/check`. Run every workspace's
check:

```console
$ dagger check --ty
```

The checks run in parallel. Each one runs `ty check` in the workspace's root
directory.

To check one workspace, pass its path relative to the workspace root:

```console
$ dagger check --ty --ty-workspace=services/api
```

## Fixing errors

ty can fix some diagnostics itself, such as unused `ty: ignore` comments. The
`fix` generator runs `ty check --fix` in the same environment `check` uses and
writes the fixes into your working tree:

```console
$ dagger generate --ty -y
```

It applies every fix ty has even while other errors remain, and leaves those
for `check` to report. Its stale check, `fix/stale`, fails while a fix is left
to apply.

The Dagger docs explain [how to select collection items](https://docs.dagger.io/using/checking/#select-collection-items).
