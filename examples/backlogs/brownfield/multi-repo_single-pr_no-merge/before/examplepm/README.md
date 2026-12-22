# `examplepm/` -- target repo placeholder

In a live run of this example, this directory is a **symlink** to a checkout of
`example-org/examplepm` (the open-source examplepm CLI). DevBench reads
`backlog/config/devbench.yaml`, sees `example-org/examplepm` in the `repos:`
map with `checkout_directory: examplepm`, and operates against this path.

The example ships an empty placeholder directory so the backlog and the spec
can be reviewed without cloning the underlying repo. To actually execute the
backlog against the real repo:

```bash
cd <your-workspace-root>
rm -rf examplepm
git clone git@github.com:example-org/examplepm.git examplepm
# or, if the repo is already cloned elsewhere as a sibling:
# ln -s ../examplepm examplepm
```

Then launch DevBench with the commands in `devbench-commands.txt`.
