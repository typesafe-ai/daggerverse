---
icon: lucide/book-open
title: Reference
description: The checks, discovery, environment, and settings of the ty Dagger module.
---

# Reference

## Checks and generators

| Function | Kind | What it runs |
| --- | --- | --- |
| `ty/workspaces/check` | Generator | `ty check --fix` in the root directory of one uv workspace. It fails on an error ty can't fix. |
| `ty/workspaces/check/stale` | Check | The generator. It fails when the generator fails or has a fix left to apply. |
| `update-baseline` | Function | `ty check --update-baseline`. It writes the workspace's baseline file. |

The module creates one generator, and so one check, for each uv workspace. To select one, pass
`--ty-workspace=<path>`, where `<path>` is the workspace's root relative to the
Dagger workspace root. The root itself is `.`.

## Discovery

The module checks a uv workspace when both of these are true:

- The workspace's `uv.lock` locks the `ty` package.
- The workspace's path matches no `exclude` pattern.

## Environment

The [`uv`](https://daggerverse.docs.typesafe.ai/uv/) module builds the
environment that the check runs in:

- It installs every member of the workspace, so ty resolves the imports of all
  of them.
- It installs the default dependency groups, which are `dev` unless
  `[tool.uv] default-groups` says otherwise, and the groups in `groups`.
- It installs every extra unless `allExtras` is off. Then it installs the
  extras in `extras`.
- It leaves out the packages in `noInstallPackages`.

The environment must provide ty 1.0.0 or later. The check runs the ty that the
environment installs from `uv.lock`, and fails when that ty is older.

## Caching

The `uv` module installs packages from its `uv-cache` cache volume. Dagger
reuses the environment's layers until a dependency manifest changes, so an
edit to source code reruns `ty check` alone.

## Module settings

Set the module's settings in `dagger.toml`, under `[modules.ty.settings]`:

| Setting | Default | Description |
| --- | --- | --- |
| `exclude` | No patterns | Glob patterns of workspace paths to leave out, such as `**/tests/_packages/**`. |
| `groups` | No groups | Dependency groups to install on top of the default groups. |
| `allExtras` | `true` | Install every extra. |
| `extras` | No extras | Extras to install when `allExtras` is `false`. |
| `noInstallPackages` | No packages | Packages to leave out of the environment. Their imports don't resolve. |
| `args` | No arguments | Extra arguments for `ty check`. |
| `baseContainer` | The `uv` module's Debian uv image | The container that the environment is built on, such as one with credentials for a private index. |
| `uvCache` | The `uv` module's `uv-cache` | The cache volume for uv's cache, such as one that another module shares. |

```toml title="dagger.toml"
[modules.ty.settings]
exclude = ["**/tests/_packages/**"]
groups = ["typing"]
allExtras = false
extras = ["api"]
noInstallPackages = ["my-gpu-kernels"]
args = ["--error-on-warning"]
```

## Workspace settings

A uv workspace can override `groups`, `allExtras`, `extras`,
`noInstallPackages`, and `args` in the `[tool.typesafe_daggerverse.ty]` table
of its `pyproject.toml`. The keys are in kebab-case:

```toml title="pyproject.toml"
[tool.typesafe_daggerverse.ty]
all-extras = false
extras = ["cpu"]
no-install-packages = ["my-gpu-kernels"]
```

A key that the table leaves out keeps the module's value. A key that names no
setting fails the module's discovery. `exclude`, `baseContainer`, and `uvCache`
apply to the whole repository, so a workspace can't override them.
