# clowder-client

Pull and push datasets with [Clowder](https://clowderframework.org/) v1 and v2 servers.
This is not an official Clowder project.

- `src/clowder_client`: the `clowder` command.
- `panel`: `jupyterlab-clowder`, a JupyterLab panel that runs the command.

```sh
clowder profile add lab --url https://clowder.example.org --api-key-stdin
clowder ls datasets
clowder pull DATASET_ID ./data
clowder push ./results --dataset DATASET_ID
```

Profiles are saved in `~/.config/clowder`. Ctrl-C or a cancelled transfer removes unfinished files;
run the same command again to fetch the rest.

The panel looks for `clowder` on `PATH`. Set `CLOWDER_COMMAND` to run it another way, such as
from a container.

## Development

`build.sh` needs [uv](https://docs.astral.sh/uv/) and Node, and builds both packages into `dist/`.

```sh
uv run --no-project --with-editable . python -m unittest discover tests   # the command
./build.sh && panel/tests/run.sh                    # the panel, on a JupyterLab server
```

To release, set the new version in `src/clowder_client/__init__.py` and `panel/pyproject.toml`,
merge, then push a matching tag such as `v0.1.0`. The packages are attached to the GitHub release.
