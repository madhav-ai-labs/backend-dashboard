# Model licences

The models this code can load or call, and the licence each is published under. Risk register: AI-014,
AI-016, IP-007, section 34.

**Nobody has reviewed these licences for this product.** The licence column records what the publisher
states; it has to be confirmed at the source by a named person, and whether a licence's conditions are
met is for counsel. Owner: UNASSIGNED.

## Models

| Model | Used for | Chosen by | Runs | Licence, as published | Confirmed at source by / on |
|---|---|---|---|---|---|
| `llama3.1:8b` | Text generation. The default in `config.py` and `.env.example`. | `OLLAMA_MODEL` | Locally, in Ollama | Llama 3.1 Community License Agreement, with Meta's Acceptable Use Policy. It is the publisher's own licence, not an open-source one, and it carries conditions. | UNASSIGNED / never |
| `qwen3:8b` | Text generation. What the development machine is set to. | `OLLAMA_MODEL` | Locally, in Ollama | Apache License 2.0 | UNASSIGNED / never |
| `sentence-transformers/all-MiniLM-L6-v2` | Embeddings for semantic search, when `ENABLE_EMBEDDINGS` is on. | See the note below | In the API process | Apache License 2.0 | UNASSIGNED / never |
| Any further local model | Fallback order for generation. | `LLM_LOCAL_MODELS` (empty by default) | Locally, in Ollama | Not recorded: none is configured. | — |
| An outside provider's model | Generation, only when the platform switch and the workspace's own authorization both allow it. | `EXTERNAL_LLM_ENABLED`, `LLM_FALLBACK_PROVIDER`, `LLM_FALLBACK_MODEL` (off by default) | At the provider | The provider's terms of service, not a model licence. See `processors.json`. | — |

The model that will run in production is whatever `OLLAMA_MODEL` is set to there. That value is not in
these repositories, so this table cannot say which licence applies to the deployed product.

## What to record before a model is used with customers

| Question | Why |
|---|---|
| Does the licence allow commercial use? | Some weights are published for research only. |
| Does it restrict the field of use? | An acceptable-use policy may restrict legal or professional advice, or require a person to review output. |
| Does it require a notice or an attribution? | Some require one in the product or its documentation. |
| Does it place conditions on output? | For example, on using output to train another model. |
| Does it depend on the size of the business? | Some licences change terms above a number of users. |
| What was the model trained on, as far as the publisher says? | For the register's questions about corpus and copyright. |
| Which exact build is deployed? | A tag such as `:8b` can be re-pointed by the publisher. See below. |

## What the code records about the model

- Every generation is recorded with the provider and model that produced it, in the job's version
  snapshot and in `ai_provenance` (`orchestration/versions.py`, `llm/adapter.py`). So for any stored
  answer or draft, the model that wrote it can be named.
- The snapshot carries the policy for the operation: purpose, class of data, and `training_allowed:
  false`. Nothing in these repositories trains or fine-tunes a model on any data.

## Known weaknesses

- **The model's build is not pinned.** `OLLAMA_MODEL` is a tag. The record names the tag, not a digest,
  so two answers recorded under the same name may have come from different weights (AI-016, partial).
- **The embedding setting is not honoured.** `EMBEDDING_MODEL` exists in `config.py`, but
  `retrieval/embedder.py` loads `all-MiniLM-L6-v2` by name. Changing the setting changes nothing for
  query embeddings. The corpus's own vectors are built by the separate corpus project, with a model this
  repository does not choose.
- **Model weights are not in the bill of materials.** `sbom/` lists software packages. The weights are
  downloaded by Ollama and by `sentence-transformers` at run time, from their publishers, and are not
  verified against a recorded hash.
