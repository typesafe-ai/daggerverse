---
icon: lucide/rocket
title: Check module boundaries
description: Check the module boundaries of Python projects with tach, one Dagger check per project.
---

# Check module boundaries with tach

The `tach` Dagger module runs [tach](https://docs.gauge.sh) on each Python
project that has a `tach.toml`. A check fails when a module imports from a
layer above its own, or from a module that its `depends_on` list doesn't name.

## Install the module

```console
$ dagger install github.com/typesafe-ai/daggerverse/tach
```

## Lock tach in your uv workspace

The check runs the tach version that your uv workspace locks in `uv.lock`. It
reads the `dev` dependency group of the workspace's root project. Add tach to
that group:

```console
$ uv add --group dev tach
```

To lock tach in another group, set `group` in `dagger.toml`. See the
[module settings](reference.md#module-settings).

## Run the checks

Each project with a `tach.toml` next to its `pyproject.toml` gets its own
`tach/projects/check`. Run every project's check:

```console
$ dagger check --tach
```

The checks run in parallel. Each one runs `tach check` in the project's root
directory, so tach reads the project's `tach.toml`.

To check one project, pass its path relative to the workspace root:

```console
$ dagger check --tach --tach-project=packages/core
```

The Dagger docs explain [how to select collection items](https://docs.dagger.io/using/checking/#select-collection-items).

## Fix a failed check

The error of a failed check carries tach's report.

- If the report names an import that a layer forbids, move the code or change
  the import.
- If the report names a dependency that `depends_on` lacks, and you want that
  dependency, run `tach sync` in the project. It adds the dependencies that
  your code already uses to `tach.toml`.
- If the error says that `uv.lock` locks no tach, add tach to the group that
  the error names. Then run `uv lock`.
