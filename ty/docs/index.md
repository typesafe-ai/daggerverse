---
icon: lucide/rocket
title: Overview
description: A Dagger module that type checks Python with ty, one check per uv workspace.
---

# ty

A [Dagger](https://dagger.io) module that type checks Python with
[ty](https://docs.astral.sh/ty/).

It runs over the uv workspaces that install `ty`, each in its own environment,
with the ty version its `uv.lock` pins. This module uses the
[`uv`](https://daggerverse.docs.typesafe.ai/uv/) module to build the Python
environment for ty.

## Installation

```console
$ dagger install github.com/typesafe-ai/daggerverse/ty
```

!!! hint

    The module discovers workspaces on its own. It runs over every uv workspace
    that installs `ty` and skips the rest, so a workspace that already uses ty
    needs no setup.

## Usage

Every workspace gets its own check, called `check`. The checks run in parallel:

```console
$ dagger check --ty
```

`check` runs `ty check` from the workspace root, so ty picks up the workspace's
own configuration (`ty.toml` or `[tool.ty]`). It fails on any error-level
diagnostic.

Check a single workspace by its path (see
[Select collection items](https://docs.dagger.io/using/checking/#select-collection-items)):

```console
$ dagger check --ty --ty-workspace=services/api
```

## Configuration

The module's settings go in `dagger.toml`:

```toml title="dagger.toml"
[modules.ty.settings]
# Workspace paths to leave out of workspaces.
exclude = ["**/tests/_packages/**"]
# uv dependency groups to install on top of the default ones.
groups = ["typing"]
# Every extra is installed by default. Turn that off to install only `extras`.
allExtras = false
extras = ["api"]
# Packages to leave out of the environment. Their imports don't resolve.
noInstallPackages = ["my-gpu-kernels"]
# Additional arguments to pass to `ty check`.
args = ["--error-on-warning"]
```

`baseContainer` sets the container the environment is built on. Use it when the
build needs something the default image lacks, such as credentials for a
private index.

### Per-workspace settings

A workspace can override these settings in its own `pyproject.toml`. The keys
are the same ones in kebab-case, and any key you leave out keeps the module's
value:

```toml title="pyproject.toml"
[tool.typesafe_daggerverse.ty]
# This workspace's `cpu` and `gpu` extras conflict, so it can't install every extra.
all-extras = false
extras = ["cpu"]
no-install-packages = ["my-gpu-kernels"]
```

Every setting can be overridden this way except `exclude`, `baseContainer` and
`uvCache`. Those three apply to the whole repository.

## Caching

ty has no on-disk cache, so every run checks the workspace from scratch. The
environment is cached, though. The `uv` module installs packages from its
`uv-cache` volume, and Dagger reuses the environment's layers until a
dependency manifest changes. Editing source code therefore only reruns
`ty check`. To use a different cache volume, for example one shared with
another module, set `uvCache`.
