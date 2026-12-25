# AI Agent

AI Agent is an open-source QGIS 4 plugin that works on your project from
plain-language requests, with any model you choose, cloud or local. It reads
the project, calls tools, looks at the results and decides the next step.
Changes wait in a plan until you press **Apply**.

![A request becomes a plan, Apply runs it, and the map shows the districts coloured by population with school buffers](assets/screens/run.gif)

*A real run on a made-up town; the waits are shortened.*

## What it does

Nineteen domains, 101 tools:

| Domain | Example request |
| --- | --- |
| `inspect` | what layers do I have? |
| `project` | add an OSM basemap |
| `style` | colour the districts by population |
| `processing` | build a 500 m buffer around the schools |
| `osm` | download the cafes in Tver |
| `data` | find a cloud-free Sentinel-2 image of this area |
| `draw` | put a point at 55.75, 37.62 |
| `edit` | delete the features I selected |
| `fields` | add a virtual field with the area in hectares |
| `layout` | make an A4 map with a legend and export it to PDF |
| `python` | runs a PyQGIS snippet you read and approve first |
| `web` | read this documentation page |
| `annotations` | add a note to the map |
| `three_d` | show the relief in 3D and raise the buildings by floors |
| `tables` | join this CSV to the districts by code |
| `sql` | how many schools are in each district? |
| `charts` | chart population by district |
| `plugins` | which plugin can make a web map? |
| `quality` | check my data for errors |

![A bar chart of population by district in the chat](assets/screens/chart.png)

*Chart the population by district.*

![An A4 map with a title, a legend and a scale bar](assets/screens/layout.png)

*Make an A4 landscape print layout with the map, a legend and a scale bar.*

On a model that accepts images, the agent also looks at the rendered map.
After you press Apply it checks the result and proposes fixes when something
did not work.

## How changes are applied

- Tools that only read the project run at once.
- Tools that change the project wait in a plan card until you press
  **Apply**. **Cancel** drops the whole plan.
- Tools that contact a web service ask before each call.
- Steps that edit or delete data in place, run Python or run another
  plugin's code ask once more.

![A plan card with two steps and the Apply and Cancel buttons](assets/screens/plan.png)

In Auto mode the plan applies itself, except when it holds one of those
steps.

## What you need

- QGIS 4.0 or newer.
- A language model: any OpenAI-compatible endpoint or the Anthropic API.
  Local servers such as Ollama and LM Studio need no key, but small local
  models often get tool calls wrong.

![The provider list: Ollama, LM Studio, OpenAI, OpenRouter, Anthropic, Google Gemini or a custom address](assets/screens/providers.png)

Everything the agent reads goes to the model you configure. Read
[Data and privacy](privacy.md) before you connect a remote provider.

Start with [Setup](SETUP.md), then see [Usage](usage.md). The interface is in
English and Russian and follows the QGIS language.
