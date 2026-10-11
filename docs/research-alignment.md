# Agent Literature Alignment

This note records the evidence used for the reliability changes in the OpenFOAM
 Codex Team workflow. The papers consistently separate executable completion from
mesh, numerical, post-processing, and physical validation; they also use retrieval
and review history to prevent repeated failed repairs. Document extraction is an
input stage, not the validation authority. The local workflow keeps its configured
MinerU integration and fallback behavior: parsed output is the reader's primary
full-text input, while the original PDF or other source is reserved for precise
evidence verification.

## More suitable ideas for this workflow

| Source | Useful idea | Fit in the current project |
|---|---|---|
| Foam-Agent / 2.0 | Dependency-ordered case generation and repeated-error fingerprints | Strong fit: reinforce writer handoff and stop repeated repairs without adding an agent. |
| MetaOpenFOAM 2.0 | Task decomposition plus Linux/Python post-processing and final numerical/physical review | Strong fit: align evidence packages and analyzer gates; keep execution under watcher. |
| OpenFOAMGPT | Tutorial retrieval and iterative correction for solver/dictionary choices | Moderate fit: use authorized references and solver registry; avoid a mandatory new vector database. |
| OpenFOAMGPT 2.0 | Mesh quality checks, parameter studies, reproducible environments, and post-processing | Strong fit: expand validation contracts and explicit parameter-study workflows incrementally. |

The common limitation is also relevant: benchmark execution success does not
prove physical fidelity, and human oversight remains necessary for complex
geometry, boundary conditions, and acceptance decisions.

## Sources

- Foam-Agent, *A Large Language Model-Based Multi-Agent Framework for Automating Computational Fluid Dynamics Workflows*, arXiv:2505.04997.
- Foam-Agent 2.0, *An End-to-End Composable Multi-Agent Framework for Automating CFD Simulation in OpenFOAM*, arXiv:2509.18178.
- Foam-Agent source: <https://github.com/csml-rpi/Foam-Agent> (MIT; reviewed at commit `ed8db9415eb7941e47a0a319b6112f29e747087f5`).
- MetaOpenFOAM, *an LLM-based multi-agent framework for CFD*, arXiv:2407.21320.
- MetaOpenFOAM 2.0, *Large Language Model Driven Chain of Thought for Automating CFD Simulation and Post-Processing*, arXiv:2502.00498.
- MetaOpenFOAM source: <https://github.com/Terry-cyx/MetaOpenFOAM> (deprecated upstream; reviewed at commit `1b6365760b1325d81ff0d0e25c9a5ae9acd6ae9a`).
- OpenFOAMGPT, *A RAG-Augmented LLM Agent for OpenFOAM-Based Computational Fluid Dynamics*, arXiv:2501.06327, DOI:10.1063/5.0257555.
- OpenFOAMGPT 2.0, *End-to-end, trustworthy automation for computational fluid dynamics*, arXiv:2504.19338.

The OpenFOAMGPT papers did not provide a verified official repository in the
reviewed material, so no repository is attributed to them here.

## Local changes justified by the sources

- Configured document-parser envelopes, cache entries, and selected output files
  are validated before reader evidence is accepted. This prevents a transport
  error, stale parse, image, or parsed-file citation from becoming authoritative
  evidence. MinerU remains the configured parsing adapter, while the evidence
  model still requires the original source for verification.
- All reader inputs are processed across bounded batches; the batch size limits
  request granularity and no longer silently drops documents.
- The lifecycle and watcher use one identity-checked process-group termination
  implementation, reducing drift in long-running run cleanup.
- Solver exit remains only execution evidence. Physical correctness still needs
  convergence, conservation, independence, benchmark, or human acceptance data.
