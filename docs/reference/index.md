# Reference

The exact interfaces of Konstruct: every command, class, tool, endpoint, setting and output, and
what Konstruct measures and does not cover. The guide pages explain how to use each feature; these
pages are for looking things up.

- [Command line](cli.md): every command, grouped by task, with its options and exit statuses.
- [Python API](python-api.md): the `konstruct.Project` class and the typed results it returns.
- [MCP server](mcp.md): the tools, prompts, resources and views a coding agent uses.
- [HTTP API](http-api.md): the read-only endpoints `konstruct serve` answers, and their errors.
- [Configuration](configuration.md): every `konstruct.toml` setting, dbt vars, trust and environment
  variables.
- [Outputs and the graph format](outputs.md): the files in `konstruct-out/`, the attributes of
  `graph.json`, and which outputs stay stable between releases.
- [Limitations](limitations.md): what Konstruct does not read, or reads only in part.
- [Performance](../performance.md): measured times and sizes, each with the command that
  reproduces it.

```{toctree}
:maxdepth: 1

cli
python-api
mcp
http-api
configuration
outputs
limitations
../performance
```
