---
icon: lucide/book-open
title: Reference
description: The checks, discovery, tach version, and settings of the tach Dagger module.
---

# Reference

## Checks

| Check | What it runs |
| --- | --- |
| `tach/projects/check` | `tach check` in the root directory of one project. |

The module creates one check for each project. To select one, pass
`--tach-project=<path>`, where `<path>` is the project's root relative to the
workspace root. The workspace root itself is `.`.

## Discovery

The module checks a project when all of these are true:

- The project's root holds a `pyproject.toml` and a `tach.toml`.
- Dagger didn't generate the project. A generated project sets
  `generated = true` in its `[tool.dagger]` table.
- The project's path matches no `exclude` pattern.

The check sees the project's own files. It leaves out the projects nested in
the project, caches, virtual environments, build output, and gitignored files.

## tach version

The check installs one package, tach, into the base container with
`uv tool install`. tach reads the source without importing it, so the check
doesn't install the project's dependencies.

The version comes from the `uv.lock` of the project's uv workspace. It is the
tach that the `group` dependency group of the workspace's root project locks.

The check fails in these cases:

- The project belongs to no uv workspace.
- The uv workspace has no `uv.lock`.
- The `group` group of the root project doesn't lock tach.

## Module settings

Set the module's settings in `dagger.toml`, under `[modules.tach.settings]`:

| Setting | Default | Description |
| --- | --- | --- |
| `exclude` | No patterns | Glob patterns of project paths to leave out, such as `**/tests/_packages/**`. |
| `group` | `dev` | The dependency group of each uv workspace's root project that locks tach. |
| `args` | No arguments | Extra arguments for `tach check`. |
| `baseContainer` | The `ghcr.io/astral-sh/uv` image | The container that tach is installed into. The container must provide `uv`. |

```toml title="dagger.toml"
[modules.tach.settings]
exclude = ["**/tests/_packages/**"]
group = "tach"
args = ["--exact"]
```

## Project settings

A project can override `group` and `args` in the
`[tool.typesafe_daggerverse.tach]` table of its `pyproject.toml`:

```toml title="pyproject.toml"
[tool.typesafe_daggerverse.tach]
group = "lint"
```

A key that the table leaves out keeps the module's value. A key that names no
setting fails the module's discovery. `exclude` and `baseContainer` apply to
the whole repository, so a project can't override them.
