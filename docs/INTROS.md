# Warm-intro kit — labs, agent platforms and acquisition

**Status: Draft. No intro has been sent.** This kit exists so one person with
the right contact can send it in five minutes. Do not invent names or addresses.

## The one-line ask

> Can you introduce me to the infra or memory lead at [Company]? I want to show
> them a deletion proof that survives a backup restore, with an independent
> verifier and a public challenge.

## Who to ask

Ask one person at a time for one named introduction. Good roles:

- Agent platform or inference infrastructure lead at a top AI lab.
- Memory, retrieval or evaluation lead at an agent company.
- CTO or co-founder at a support, coding or workflow agent startup.
- Corporate development or technical M&A lead at an AI infrastructure company.
- Partner at a seed fund that already backed an agent-data company.

Do not ask a venture partner for a "general intro". Ask for a named person and
say why them.

## Intro email (for the mutual contact)

Subject: Intro request: verifiable deletion for agent memory

Hi [Name],

I am building InfinityDB, an agent memory store with a deletion proof that
survives a backup restore. It ships a receipt that verifies offline without a
key, a conformance suite, and a public "forget me, then try to get it back"
challenge. No external attacker has broken it yet, and I say that plainly.

Could you introduce me to [Person] at [Company]? I will send a two-page summary
and a link to the challenge. No pitch deck.

Thank you,
[Your name]

## Forwardable note (for the new contact)

Subject: Deletion proof for memory that survives restore

Hi [Name],

[Contact] suggested I reach out. InfinityDB is a dependency-free agent memory
store built around one idea: a deletion you can prove. It writes a hash-chained
revocation before it deletes rows or keys, so restoring an old database or
keyring does not bring the person back. A third party checks the receipt with no
key, no database and no `cryptography` install.

Attached:
- `docs/PAPER.md` — design and mapping to GDPR Art. 17 and EU AI Act Art. 12.
- `docs/RECEIPT-SPEC.md` — the receipt format, with an independent verifier.
- `conformance/` — 17 test vectors and the adversarial deletion suite.
- Deletion challenge link: [insert deployed URL once live].

Status: the core deletion and receipt are shipped and tested here. No customer
and no external attacker result exist yet. If this is useful, I can run an
adversarial review with your team.

[Your name]
InfinityDB

## Attachments checklist

- [ ] `docs/PAPER.md`
- [ ] `docs/RECEIPT-SPEC.md`
- [ ] `docs/DELETION-SPEC.md`
- [ ] Link to `conformance/` and the challenge page
- [ ] Deployed challenge URL (needed before sending)

## Rules

- Never write a number you did not measure. Label **Measured**, **Shipped** or
  **Thesis**.
- Do not claim a valuation, an acquisition offer or a revenue figure.
- Do not send the same note to 50 people. One named intro is worth more.
- If the answer is no, stop.
