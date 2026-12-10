# python

A Dagger module that runs every Python check of this daggerverse from one
install: [ruff](../ruff), [uv](../uv) `audit`, [deptry](../deptry),
[pyrefly](../pyrefly), [ty](../ty), [tach](../tach) and
[zensical](../zensical).

## Install the module

```sh
dagger install github.com/typesafe-ai/daggerverse/python
```

## Run the checks

```sh
dagger check --python
```

The [module docs](https://daggerverse.docs.typesafe.ai/python) explain how to
skip a tool and change the settings.
