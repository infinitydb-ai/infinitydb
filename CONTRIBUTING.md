# Contributing

Thanks for taking the time. This repository has one unusual rule, and it comes
before everything else.

## Every claim needs an artifact

Any performance, quality or comparison sentence in a doc, README, commit or PR
description must be backed by something a reader can run or read: a committed
result file, a script, or a test. If a number is not in an artifact, it does not
ship.

That applies in both directions. A negative result is a result: several features
here are off by default because the measurement said they lose, and
[`docs/DILIGENCE.md`](docs/DILIGENCE.md) lists the weakest claims first. Please
do not soften or delete a recorded negative result to make a change look better.

## Getting set up

```bash
git clone https://github.com/infinitydb-ai/infinitydb.git
cd infinitydb
pip install -e ".[dev]"
pytest -q
./scripts/verify.sh
```

Python 3.10+ is required. The default install has no runtime dependencies and
that must stay true for the core read and write paths — anything needing a
model, a network call or a third-party package belongs behind an optional extra.

## Before you open a pull request

- **Discuss design changes first.** Open an issue describing the problem, not
  the patch. Recall behaviour, the on-disk format and the ranking are load-bearing.
- **Add a test.** Bug fixes get a regression test that fails before the fix.
- **Do not move published numbers.** If your change alters a benchmark, add a new
  measured row and explain the delta; never edit an existing measurement.
- **Keep the default path dependency-free.**
- **Run the checks locally**: `pytest -q` and `./scripts/verify.sh`.

## Style

Ruff is configured in `pyproject.toml`; the `format` workflow enforces it. Match
the surrounding code — small functions, explicit names, no clever one-liners, and
docstrings that state limits as well as behaviour.

## Commit messages

Say why the change was made, not only what changed. The `CHANGELOG.md` convention
is a short phrase naming the surface (`feat(engine)`, `fix(mcp)`, `docs(bench)`).

## What is welcome

- Reproductions of the arena harness on other hardware or datasets
- Adapter packages for agent frameworks
- Documentation fixes, especially where this repo's claims are unclear
- Portability: Windows, ARM, and Python 3.13 test runs

## What needs an issue first

- Changes to the storage format or the L6 proof chain
- New runtime dependencies
- Ranking changes that alter published retrieval numbers
- Anything that calls a model on the default write or read path

## License

Contributions are accepted under Apache 2.0. By opening a pull request you agree
to license your contribution under those terms.

## Sign-off (DCO) and why it exists here

Every commit needs a `Signed-off-by` line, added for you by `git commit -s`:

```
Signed-off-by: Your Name <you@example.com>
```

The [Developer Certificate of Origin 1.1](https://developercertificate.org/) is a
one-sentence statement that you wrote the change, or have the right to submit it,
and that it may be distributed under this project's licence. It is not a copyright
assignment and it changes nothing about how you use your own work.

The reason is narrow and practical: this repository is offered to companies who
run technical and legal diligence on it, and the first legal question is whether
every line has a traceable right to be here. A sign-off trail answers it; a
missing one turns into an audit of the commit history by someone being paid by
the hour. If a contribution arrives without a sign-off, a maintainer will ask for
one before merging rather than relicense it on the author's behalf.

Commits made by automation must carry the sign-off of the person responsible for
the automation, not the tool's name.
