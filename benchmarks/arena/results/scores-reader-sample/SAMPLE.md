# Local reader sample (generated)

Model `qwen2.5:1.5b` via Ollama, CPU only; conv-26, one conversation, 15 sampled
questions for InfinityDB (default settings). Real generations from the committed
`summary.json` and `infinitydb-conv-26-answers.jsonl`; no projection.

| system | questions answered | F1 | gold string in answer |
|---|---|---|---|
| infinitydb | 15 | 0.3899 | 0.2667 |

Retrieval for the same run: answer-in-context 0.4, evidence recall@10 0.7333,
median context 739 tokens, p50 10.12 ms. Sample size is n=15 on one conversation:
this shows the reader path works, it does not rank systems.

## Verbatim answers

```
Q: When did Caroline go to the LGBTQ support group?
  gold   : 7 May 2023
  infinitydb      : '08 May 2023'   F1=0.67
Q: When did Melanie paint a sunrise?
  gold   : 2022
  infinitydb      : 'Last year.'   F1=0.00
```

An earlier draft quoted a `llama3.2:3b` run with 14/14/18 questions per system.
No raw artifact for that run is committed, so it is not quoted here.
