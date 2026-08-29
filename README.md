# model-based

A small model-based systems engineering core: a typed element/relation model,
requirement traceability, and the consistency checks worth running over the
pair.

No third-party dependencies. Python >= 3.11.

## Quick start

```sh
PYTHONPATH=src python3 -m model_based.cli example.json
```

```
WARNING: unsatisfied: R2: no element satisfies it and it has no children to inherit from
WARNING: untraced-element: bus: interface satisfies no requirement
WARNING: untraced-element: spare: component satisfies no requirement
WARNING: unverified: R1.2: nothing verifies it
WARNING: unverified: R2: nothing verifies it

5 elements, 4 requirements: 0 error(s), 5 warning(s)
```

Note what is *not* reported: `R1` has no satisfying element of its own, but its
children do, so it is covered.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -t tests
```

The suite is stdlib `unittest`, so it runs with nothing installed. `pytest`
executes the same files unchanged if you prefer it (`pip install -e '.[dev]'`).

## Layout

| module | what it holds |
|---|---|
| `model.py` | the system structure: typed `Element`s joined by typed `Relation`s |
| `requirements.py` | `Requirement`s, their hierarchy, and `Trace` links into the model |
| `validate.py` | the consistency checks, returning `Finding`s |
| `io.py` | load/save one JSON document holding both halves |
| `cli.py` | the `mbse` command |

## Design decisions

These are the choices most likely to be questioned later, so they are stated
rather than left to be inferred.

**Structure and intent are separate, joined only by explicit links.** Nothing
infers that an element satisfies a requirement from naming, containment or any
other heuristic. A trace link is a claim someone made. The whole point of the
discipline is that an unsatisfied requirement is *visible*, and a tool that
guesses at satisfaction hides exactly the gap you built it to find.

**The metamodel is open.** An element's `kind` is free text, not a closed enum.
A fixed vocabulary is the thing most likely to be wrong on day one, and
widening one later breaks every stored model. `validate` reads `kind` and a
project can be as strict as it likes without the core committing to a
vocabulary.

**Errors are refused at insertion; gaps are reported.** A duplicate id or a
relation naming a missing element is refused by `Model` immediately — the first
makes load order significant, the second makes every traversal through it
wrong. Neither belongs in a findings list nobody reads. What `validate` reports
is the softer class: things that are true but incomplete.

**Two severities, and incompleteness is not breakage.** `ERROR` means some
claim in the model is false (a trace naming an element nobody defined).
`WARNING` means the model is coherent but incomplete — the normal state of a
system under design, which must not fail a build by default. `--strict` is
there for a gate that wants otherwise.

**Findings are sorted deterministically.** Two runs over the same input produce
identical output, because a report you cannot diff is one nobody notices a
regression in.

**A parent requirement is covered by its children.** Reporting every parent as
unsatisfied would make any hierarchical model noisy, and noisy reports get
muted. This is the single most load-bearing behaviour in `validate`, and it has
its own test.

## Document schema

One file holds both halves — a model and the requirements it satisfies are only
meaningful together, and splitting them makes a half-loaded state
representable.

```json
{
  "elements":     [{"id": "..", "kind": "..", "name": "?", "attrs": {}}],
  "relations":    [{"source": "..", "kind": "..", "target": ".."}],
  "requirements": [{"id": "..", "text": "..", "parent": "?", "attrs": {}}],
  "traces":       [{"source": "..", "kind": "satisfies|verifies|refines",
                    "requirement": ".."}]
}
```

Load order is fixed: elements before relations, requirements before traces,
because each later kind checks the earlier one's endpoints.

## Status

Early. The core, traceability and validation work and are tested; there is no
diagram export, no query language, and no incremental/merge story for models
assembled from several files.
