---
icon: lucide/rocket
title: Run every Python check
description: Run the checks of the ruff, uv, deptry, pyrefly, ty, tach and zensical Dagger modules from one module.
---

# Run every Python check

The `python` Dagger module runs the checks of the Python modules in this
daggerverse from one install:

| Tool | Checks |
| --- | --- |
| [ruff](../ruff/) | `python/ruff/check`, `python/ruff/format` |
| [uv](../uv/) | `python/uv/audit`, one per uv workspace |
| [deptry](../deptry/) | `python/deptry/check`, one per Python project |
| [pyrefly](../pyrefly/) | `python/pyrefly/check`, one per uv workspace that installs pyrefly |
| [ty](../ty/) | `python/ty/check`, one per uv workspace that installs ty |
| [tach](../tach/) | `python/tach/check`, one per project with a `tach.toml` |
| [zensical](../zensical/) | `python/zensical/check`, one per `zensical.toml` |

Each check runs the module it names, which finds its projects and reads their
settings as its own docs describe. A tool with nothing to check, such as ty in
a repository that doesn't install it, adds no checks.

## Install the module

```console
$ dagger install github.com/typesafe-ai/daggerverse/python
```

Install `python` instead of the modules it runs, not next to them: each of
their checks would run twice.

## Run the checks

```console
$ dagger check --python
```

The ruff, uv `audit` and ty checks are generators: `dagger generate --python`
applies their fixes, and their checks fail while a fix is left to apply.

To check one project, pass its path relative to the workspace root, such as
`--python-deptry-project=packages/core`. The Dagger docs explain
[how to select collection items](https://docs.dagger.io/using/checking/#select-collection-items).

## Skip a tool

List the tools to skip under `[modules.python.check]` in `dagger.toml`:

```toml title="dagger.toml"
[modules.python.check]
skip = ["tach", "zensical"]
```

## Change the settings

Each tool's module settings are settings of `python`, prefixed with the
tool's name. See the [reference](reference.md#module-settings).
