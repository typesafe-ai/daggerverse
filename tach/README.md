# tach

A Dagger module that checks Python module boundaries with
[tach](https://docs.gauge.sh). Each project with a `tach.toml` gets its own
check, `tach/projects/check`.

## Install the module

```sh
dagger install github.com/typesafe-ai/daggerverse/tach
```

## Run the checks

```sh
dagger check --tach
```

The [module docs](https://daggerverse.docs.typesafe.ai/tach) explain how to
lock tach, check one project, and change the settings.
