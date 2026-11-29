---
icon: lucide/rocket
title: Overview
description: A Dagger module that checks Python module boundaries with tach, one check per project.
---

# tach

A [Dagger](https://dagger.io) module that checks Python module boundaries with
[tach](https://docs.gauge.sh).

It runs over the Python projects whose root holds a `tach.toml`, each with the
tach version its uv workspace's `uv.lock` locks. tach reads the source without
importing it, so the check installs tach alone, not the project's dependencies.

## Installation

```console
$ dagger install github.com/typesafe-ai/daggerverse/tach
```

!!! hint

    The module discovers projects on its own. It runs over every project
    (`pyproject.toml`) with a `tach.toml` next to it and skips the rest, so a
    project that already uses tach needs only tach locked in its uv workspace.

## Usage

Every project gets its own check, called `check`. The checks run in parallel:

```console
$ dagger check --tach
```

`check` runs `tach check` from the project root, so tach reads the project's
`tach.toml`. It fails on an import that the modules' layers or declared
dependencies don't allow.

Check a single project by its path (see
[Select collection items](https://docs.dagger.io/using/checking/#select-collection-items)):

```console
$ dagger check --tach --tach-project=packages/core
```

## The tach version

The check runs the tach that the project's uv workspace locks in its root
project's `dev` dependency group, so it always matches the version the team
runs locally:

```console
$ uv add --group dev tach
```

A project outside a uv workspace, or whose workspace locks no tach in that
group, fails with a message saying so. To use another group, set `group`.

## Configuration

The module's settings go in `dagger.toml`:

```toml title="dagger.toml"
[modules.tach.settings]
# Project paths to leave out of projects.
exclude = ["**/tests/_packages/**"]
# The dependency group of each uv workspace's root project that locks tach.
group = "tach"
# Additional arguments to pass to `tach check`.
args = ["--exact"]
```

`baseContainer` sets the container tach is installed into. It needs `uv`; the
default is the official `ghcr.io/astral-sh/uv` image.

### Per-project settings

A project can override `group` and `args` in its own `pyproject.toml`. Any
key you leave out keeps the module's value:

```toml title="pyproject.toml"
[tool.typesafe_daggerverse.tach]
group = "lint"
```

`exclude` and `baseContainer` apply to the whole repository.
