# ty

A Dagger module that type checks Python with [ty](https://docs.astral.sh/ty/).
Each uv workspace that installs ty gets its own check, `ty/workspaces/check`.

## Install the module

```sh
dagger install github.com/typesafe-ai/daggerverse/ty
```

## Run the checks

```sh
dagger check --ty
```

The [module docs](https://daggerverse.docs.typesafe.ai/ty) explain how to add
ty to a workspace, check one workspace, and change the settings.
