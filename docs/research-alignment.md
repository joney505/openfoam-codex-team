# Agent Literature Alignment

This note records the evidence used for the reliability changes in the OpenFOAM
Codex Team workflow. The papers consistently separate executable completion from
mesh, numerical, post-processing, and physical validation; they also use retrieval
and review history to prevent repeated failed repairs. The local workflow already
has those role boundaries and evidence gates, so this update strengthens their
contracts instead of adding another agent or a large RAG dependency.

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

- MinerU tool envelopes, cache entries, and selected output files are validated
  before reader evidence is accepted. This prevents a transport error, stale
  parse, image, or parsed-file citation from becoming authoritative evidence.
- All reader inputs are processed across bounded batches; the batch size limits
  request granularity and no longer silently drops documents.
- The lifecycle and watcher use one identity-checked process-group termination
  implementation, reducing drift in long-running run cleanup.
- Solver exit remains only execution evidence. Physical correctness still needs
  convergence, conservation, independence, benchmark, or human acceptance data.
