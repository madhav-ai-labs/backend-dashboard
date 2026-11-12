# Compliance records

What the product does about each item in the risk register
(`Madhav_AI_India_Software_Legal_Regulatory_Penalty_Risk_Register.md`, which belongs in the workspace root but **is not currently on disk** — the register below is therefore rebuilt from the cached extraction in `controls.json` and says so in its own header), and the
records that register asks to exist.

None of this is legal advice, and none of it decides what the law requires. It records what the code
does, where, and how that is checked, so that the people who do decide have facts to decide from.

## Start here

| File | What it is |
|---|---|
| `CONTROL_REGISTER.md` | One line for each of the register's 727 controls: classification, state, where it lives, which suite proves it. Its first two tables are the gaps and the half-done items with nobody named. **Generated.** |
| `controls.json` | The same, for tools. **Generated.** |
| `rules.json`, `overrides.json` | What the two above are generated from: a default per section, and an entry per control. **These are what you edit.** |

## The records

| File | What it answers |
|---|---|
| `data_map.json` | Every table and file store: what it holds, why, for how long, how it is removed. |
| `processors.json` | Every outside service the code can send data to, and what each receives. |
| `retention_matrix.md` | How long each kind of data is kept today, and which setting changes it. |
| `incident/RUNBOOK.md`, `incident/playbooks.md` | What to do when a control fails, using the switches that exist. |
| `credential_rotation.md` | How to rotate the database password, who else needs the new one, and how to recover if it goes wrong. |
| `policies/` | The published notices (none yet) and how acceptance of them is recorded. |
| `claims_register.md` | Statements the product makes about itself, and what would have to be true. |
| `regulatory_watch.md` | Sources to watch and the record to keep for each. |
| `corpus_sources.md` | Where the judgments come from and under what terms. To be filled by the corpus's owner. |
| `model_licences.md` | The models in use and the licence each is published under. |
| `sbom/` | Bill of materials and licence inventory for both repositories. **Generated.** |
| `feature_review_template.md` | Fifteen questions to answer before a feature ships. |
| `definition_of_done.md` | When a security-sensitive change is finished. |

## Keeping it true

    python Backend/compliance/tools/build_register.py     # after editing rules.json or overrides.json
    python Backend/compliance/tools/build_sbom.py         # after changing a dependency
    python Backend/scratchpad/compliance_check.py         # fails if any of it has drifted
    python Backend/scripts/check_secrets.py               # before a commit

`compliance_check.py` fails when a control has no entry, when an entry points at a file that is not
there, when a table is added to `schema/` without a line in the data map, when a suite cites a control id
that does not exist, or when the generated files are behind their sources. It runs with the rest of the
battery.

When a change makes a control's entry wrong — a gap closed, a feature added that makes a "not applicable"
control apply — edit `overrides.json` in the same change.

## What the states mean

| State | Meaning |
|---|---|
| implemented | The control exists in the code, at the place named. |
| partial | Part of it exists. The note says exactly what does not. |
| gap | It applies to the product as built, and nothing does it. |
| not_in_repo | It applies, but lives in infrastructure, a contract, a policy or another project. |
| not_applicable | The feature it governs does not exist. The note says when it would. |

`unassigned` as an owner is deliberate. Nobody was invented to fill a blank.

## Classification

The register's own six words (its section 56): APPLIES NOW, CONDITIONAL, NOT CURRENTLY APPLICABLE,
DRAFT-WATCH, CONTRACTUAL, BEST-PRACTICE. Here they record an engineering reading of whether the product
does the thing a control is about. Whether a statute applies, and from what date, is for counsel.
