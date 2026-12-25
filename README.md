# AI Agent

[![Tests](https://github.com/mzarov/qgis-ai-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/mzarov/qgis-ai-agent/actions/workflows/tests.yml)
[![Documentation](https://github.com/mzarov/qgis-ai-agent/actions/workflows/docs.yml/badge.svg)](https://github.com/mzarov/qgis-ai-agent/actions/workflows/docs.yml)
[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue.svg)](LICENSE)
[![QGIS 4.0+](https://img.shields.io/badge/QGIS-4.0%2B-589632.svg)](https://qgis.org/)

AI Agent is an open-source QGIS 4 plugin that works on your project from
plain-language requests, with any model you choose, cloud or local. It reads
the project, calls tools, looks at the results and decides the next step.
Changes wait in a plan until you press Apply.

![A request becomes a plan, Apply runs it, and the map shows the districts coloured by population with school buffers](docs/assets/screens/run.gif)

*A real run on a made-up town; the waits are shortened.*

It inspects and styles layers, runs Processing, downloads OpenStreetMap and
open data, edits attributes, answers with SQL and charts, and builds print
layouts: nineteen domains, 101 tools.

| The plan waits for Apply | A question answered with a chart |
| --- | --- |
| ![A plan card with two steps and the Apply and Cancel buttons](docs/assets/screens/plan.png) | ![A bar chart of population by district in the chat](docs/assets/screens/chart.png) |

| A print layout made by the agent | The model is your choice |
| --- | --- |
| ![An A4 map with a title, a legend and a scale bar](docs/assets/screens/layout.png) | ![The provider list: Ollama, LM Studio, OpenAI, OpenRouter, Anthropic, Google Gemini or a custom address](docs/assets/screens/providers.png) |

Documentation: <https://mzarov.github.io/qgis-ai-agent/> (in Russian:
<https://mzarov.github.io/qgis-ai-agent/ru/>).

## Install

QGIS 4.0 or newer is required. Install **AI Agent** from **Plugins → Manage
and Install Plugins**, or download `ai_agent-<version>.zip` from the
[latest release](https://github.com/mzarov/qgis-ai-agent/releases/latest) and
use **Install from ZIP**. The plugin needs no extra Python packages.

## Connect a model

Click the settings button on the panel. Pick a provider or enter the address
of any OpenAI-compatible endpoint; the Anthropic API works too. Enter the
model name and the API key. Local servers such as Ollama and LM Studio need no
key, but small local models often get tool calls wrong. Keys are stored in the
QGIS authentication database.

Everything the agent reads goes to the model you configure; see
[Data and privacy](https://mzarov.github.io/qgis-ai-agent/privacy/).

## Development

```bash
poetry install
poetry run pre-commit install
python3 -m unittest discover -s tests -t .
poetry run ruff check . && poetry run ruff format --check . && poetry run mypy
python3 tools/build_plugin.py
```

The rules for the code are in [CLAUDE.md](CLAUDE.md). See
[CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## License

GPL-3.0. See [LICENSE](LICENSE).
